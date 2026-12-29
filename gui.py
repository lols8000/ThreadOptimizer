import json
import os
from pathlib import Path
import sys
import tempfile
import threading
from tkinter import messagebox
import customtkinter as ctk
from PIL import Image, ImageDraw
import psutil
import pystray

from core import compression, file_cache
from core.memory_cleaner import Schedule
from core.recovery import recent_watchdog
from core.monitor import IGNORE_PROCESSES, SHELL_PROCESSES, ProcessMonitor
from core.observability import get_logger, log_path
from core.optimizer import SYSTEM_EXCLUDE, ThreadOptimizer
from core.session_end import SessionEnd
from core.startup import StartupRegistration
from core.version import APP_VERSION
from core.windows_memory import executable_names

CONFIG_FILE = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "ThreadOptimizer" / "config.json"
PROTECTED_VIP_EXCLUSIONS = IGNORE_PROCESSES | SHELL_PROCESSES | SYSTEM_EXCLUDE
logger = get_logger("gui")


def set_panel_polling(visible):
    """Apply only to this process. CustomTkinter 6 defaults to 30/100 ms, even in the tray."""
    for name, delay in (("AppearanceModeTracker", 300 if visible else 2000),
                        ("ScalingTracker", 100 if visible else 1000)):
        tracker = getattr(ctk, name, None)
        if isinstance(getattr(tracker, "update_loop_interval", None), int):
            tracker.update_loop_interval = delay


def memory_advice(apps):
    if not apps:
        return ""
    leader = apps[0]["name"].casefold()
    if leader in ("vmmemwsl", "vmmem"):
        return ("Confira os serviços e o cache da máquina virtual em uso, como WSL e Docker. "
                "Parte da memória pode ser reutilizada. Evite interromper tarefas em andamento.")
    if leader == "chrome.exe":
        return ("No Chrome, avalie a Economia de memória em Configurações > Desempenho. "
                "Inclua os sites essenciais nas exceções.")
    return ""


def create_image():
    image = Image.new('RGB', (64, 64), color=(0, 0, 0))
    dc = ImageDraw.Draw(image)
    dc.rectangle((16, 16, 48, 48), fill=(0, 200, 100))
    return image


def sanitize_vip_apps(apps) -> tuple[list[str], list[str]]:
    """Filter out invalid entries and Windows shell/system processes (such as explorer.exe)."""
    cleaned = []
    removed = []
    if not isinstance(apps, list):
        return cleaned, removed
    seen = set()
    for raw in apps:
        if not isinstance(raw, str):
            continue
        name = raw.strip().lower()
        if not name:
            continue
        if name in PROTECTED_VIP_EXCLUSIONS:
            removed.append(name)
            continue
        if name not in seen:
            seen.add(name)
            cleaned.append(name)
    return cleaned, removed


class App(ctk.CTk):
    def __init__(self, startup_mode=False, instance_guard=None, *, verifying=False):
        set_panel_polling(not startup_mode)
        super().__init__()

        self.instance_guard = instance_guard
        self._verifying = verifying
        watchdog = recent_watchdog()
        self._recovery = watchdog is not False
        logger.info("watchdog_history recent=%s protected=%s", watchdog, self._recovery)
        self._ui_lock = threading.Lock()
        self._ui_pending = {}
        self._deferred_labels = {}
        self._closing = False
        self._pressure_active = False
        self._critical_notified = False
        self._compression_busy = False
        self._config = {}
        (
            self.fixed_apps,
            self.last_disk_trim,
            self.priority_opt_in,
            self.hardware_boost_opt_in,
            self.detailed_diagnostic_opt_in,
        ) = ([], "", False, False, True) if verifying else self.load_config()

        self.priority_var = ctk.BooleanVar(value=self.priority_opt_in)
        self.hardware_boost_var = ctk.BooleanVar(value=self.hardware_boost_opt_in)
        self.optimizer = ThreadOptimizer()
        self.optimizer.set_hardware_boost_opt_in(self.hardware_boost_opt_in and not self._recovery)
        self.monitor = ProcessMonitor(
            self.optimizer,
            self.get_fixed_apps,
            lambda: self.priority_opt_in and not self._recovery,
            lambda: self.hardware_boost_opt_in and not self._recovery,
        )
        self.monitor.set_panel_visible(not startup_mode)
        self.monitor.auto_purge_worker.detailed_diagnostic_enabled = self.detailed_diagnostic_opt_in
        self.cleanup_var = ctk.BooleanVar(value=self._config.get("auto_cleanup", True) is True)
        self.detail_var = ctk.BooleanVar(value=self.detailed_diagnostic_opt_in)
        worker = self.monitor.auto_purge_worker
        worker.auto_cleanup_enabled = self.cleanup_var.get()
        self.trim_var = ctk.BooleanVar(value=self._config.get("trim_minimized_opt_in") is True)
        self.cleaner = worker.cleaner
        self.cleaner.excluded = lambda: {name.casefold() for name in tuple(self.fixed_apps)}
        self.cleaner.on_result = lambda data: self._post_ui("relief_" + data["action"], self._show_relief, data)
        self.schedule_vars = {
            key: ctk.BooleanVar(value=key.startswith("batch_") and self._config.get(key + "_opt_in") is True)
            for key in vars(Schedule())
        }
        worker.on_memory_sample = lambda data: self._post_ui("ram_stats", self._show_ram_stats, data)

        logger.info(
            "ui_initialized version=%s startup_mode=%s vip_apps=%d priority_opt_in=%s hardware_boost_opt_in=%s log_path=%s",
            APP_VERSION,
            startup_mode,
            len(self.fixed_apps),
            self.priority_opt_in,
            self.hardware_boost_opt_in,
            log_path(),
        )

        self.title(f"ThreadOptimizer V{APP_VERSION} - Memória e desempenho")
        self.geometry("570x780")
        self.resizable(True, True)

        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.main_frame = ctk.CTkScrollableFrame(self, corner_radius=10)
        self.main_frame.grid(row=0, column=0, padx=15, pady=15, sticky="nsew")
        self.main_frame.grid_columnconfigure(0, weight=1)

        # Header
        self.title_label = ctk.CTkLabel(
            self.main_frame,
            text=f"ThreadOptimizer V{APP_VERSION}",
            font=ctk.CTkFont(size=20, weight="bold"),
        )
        self.title_label.grid(row=0, column=0, padx=10, pady=(10, 2))

        cpu_info = self.optimizer.get_cpu_info()
        self.info_label = ctk.CTkLabel(
            self.main_frame,
            text=f"{cpu_info['name']} | {cpu_info['physical_cores']}C / {cpu_info['logical_cores']}T",
            justify="center",
            text_color="gray70",
        )
        if self._recovery:
            reason = "Tela azul 0x133 nas últimas 24 h" if watchdog else "Histórico de falhas indisponível"
            self.recovery_btn = ctk.CTkButton(
                self.main_frame, text=f"{reason} · Revisar proteção…", fg_color="#8A491F",
                command=self._resume_after_watchdog,
            )
            self.recovery_btn.grid(row=1, column=0, padx=15, pady=5, sticky="ew")
        else:
            self.info_label.grid(row=1, column=0, padx=10, pady=2)

        self.status_label = ctk.CTkLabel(
            self.main_frame,
            text="Status: Desligado",
            text_color="red",
            font=ctk.CTkFont(weight="bold"),
        )
        self.status_label.grid(row=2, column=0, padx=10, pady=2)

        self.active_app_label = ctk.CTkLabel(
            self.main_frame,
            text="App em foco: Nenhum",
            text_color="gray80",
        )
        self.active_app_label.grid(row=3, column=0, padx=10, pady=2)

        # Botão principal
        self.toggle_btn = ctk.CTkButton(
            self.main_frame,
            text="Iniciar observação",
            command=self.toggle_optimization,
            fg_color="green",
            hover_color="darkgreen",
            height=34,
        )
        self.toggle_btn.grid(row=4, column=0, padx=15, pady=(6, 4), sticky="ew")

        # Botões de Diagnóstico e Prévia de Rollback
        self.btn_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        self.btn_frame.grid(row=5, column=0, padx=15, pady=(2, 6), sticky="ew")
        self.btn_frame.grid_columnconfigure((0, 1, 2), weight=1)
        self.logs_btn = ctk.CTkButton(
            self.btn_frame,
            text="Abrir logs",
            command=self.open_logs,
            height=32,
        )
        self.logs_btn.grid(row=0, column=0, padx=(0, 4), sticky="ew")
        self.diag_btn = ctk.CTkButton(
            self.btn_frame,
            text="Diagnóstico RAM",
            command=self.run_ram_diagnostic_now,
            fg_color="#2EC4B6",
            hover_color="#1D9B8F",
            height=32,
        )
        self.diag_btn.grid(row=0, column=1, padx=4, sticky="ew")
        self.preview_btn = ctk.CTkButton(
            self.btn_frame,
            text="Prévia & Rollback",
            command=self.show_optimization_preview,
            fg_color="#3A86FF",
            hover_color="#1D68E2",
            height=32,
        )
        self.preview_btn.grid(row=0, column=2, padx=(4, 0), sticky="ew")

        # Opções de inicialização e Opt-ins com Rollback
        self.startup_registration = StartupRegistration()
        startup_state = self.startup_registration.status()
        self.startup_var = ctk.BooleanVar(value=startup_state.enabled)
        self.startup_cb = ctk.CTkCheckBox(
            self.main_frame,
            text="Iniciar observação com o Windows (usuário atual)",
            variable=self.startup_var,
            command=self.toggle_startup,
        )
        self.startup_cb.grid(row=6, column=0, padx=20, pady=(2, 4), sticky="w")

        self.priority_cb = ctk.CTkCheckBox(
            self.main_frame,
            text="Ajustar prioridade do app em foco",
            variable=self.priority_var,
            command=self.toggle_priority,
        )
        self.priority_cb.grid(row=7, column=0, padx=20, pady=(2, 4), sticky="w")

        self.hardware_boost_cb = ctk.CTkCheckBox(
            self.main_frame,
            text="Ajustar afinidade, EcoQoS e prioridade de memória no foco",
            variable=self.hardware_boost_var,
            command=self.toggle_hardware_boost,
        )
        self.hardware_boost_cb.grid(row=8, column=0, padx=20, pady=(2, 6), sticky="w")

        # Painel de Telemetria & Estado do Sistema
        self.stats_frame = ctk.CTkFrame(self.main_frame, fg_color="gray18", corner_radius=8)
        self.stats_frame.grid(row=9, column=0, padx=15, pady=6, sticky="ew")

        self.startup_status_label = ctk.CTkLabel(
            self.stats_frame,
            text=self.startup_status_text(startup_state),
            text_color="gray80",
        )
        self.startup_status_label.pack(pady=(4, 0))

        self.profile_label = ctk.CTkLabel(
            self.stats_frame,
            text="Perfil Ativo: 💻 Modo Geral (Observado)",
            text_color="#F72585",
            font=ctk.CTkFont(weight="bold"),
        )
        self.profile_label.pack(pady=(4, 0))

        self.graph_status_label = ctk.CTkLabel(self.stats_frame, text="Aguardando foco", text_color="cyan")
        self.graph_status_label.pack()
        self.auto_purge_label = ctk.CTkLabel(self.stats_frame, text="Aguardando medição de memória", text_color="#4CC9F0")
        self.auto_purge_label.pack()
        self.ram_stats_label = ctk.CTkLabel(self.stats_frame, text="", text_color="gray88")
        self.ram_stats_label.pack()
        self.ram_cache_label = ctk.CTkLabel(self.stats_frame, text="Amostras a cada 15 segundos", text_color="gray85")
        self.ram_cache_label.pack()
        self.power_label = ctk.CTkLabel(self.stats_frame, text="Energia do sistema preservada", text_color="gray75")
        self.power_label.pack(pady=(0, 4))

        memory_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        memory_frame.grid(row=10, column=0, padx=15, pady=4, sticky="ew")
        relief_frame = ctk.CTkFrame(memory_frame, fg_color="transparent")
        relief_frame.pack(fill="x", pady=(0, 2))
        relief_frame.grid_columnconfigure((0, 1), weight=1)
        self.trim_btn = ctk.CTkButton(
            relief_frame, text="Aliviar app minimizado…", command=lambda: self._preview_relief("trim"),
        )
        self.trim_btn.grid(row=0, column=0, padx=(0, 3), sticky="ew")
        self.cache_btn = ctk.CTkButton(
            relief_frame, text="Cache de arquivos…", command=lambda: self._preview_relief("file_cache"),
        )
        self.cache_btn.grid(row=0, column=1, padx=(3, 0), sticky="ew")
        self.batch_btn = ctk.CTkButton(
            relief_frame, text="Limpar processos em segundo plano…", command=lambda: self._preview_relief("batch"),
        )
        self.batch_btn.grid(row=1, column=0, columnspan=2, pady=(6, 0), sticky="ew")
        settings = ctk.CTkFrame(memory_frame)
        settings.pack(fill="x", pady=(6, 2))
        settings.grid_columnconfigure(0, weight=1)
        for col, label in enumerate(("Memory Cleaner", "RAM > 80%", "A cada 5 min")):
            ctk.CTkLabel(settings, text=label, text_color="gray80").grid(row=0, column=col, padx=8, pady=3)
        self.schedule_controls = {}
        for row, (kind, label) in enumerate((("batch", "Processos"), ("cache", "Cache do Windows")), 1):
            ctk.CTkLabel(settings, text=label).grid(row=row, column=0, padx=10, sticky="w")
            for col, suffix in enumerate(("high", "timer"), 1):
                key = f"{kind}_{suffix}"
                box = ctk.CTkCheckBox(settings, text="", width=28, variable=self.schedule_vars[key],
                                     command=lambda k=key: self._toggle_schedule(k))
                box.grid(row=row, column=col, pady=4)
                self.schedule_controls[key] = box
        self.cache_allowed = not verifying and file_cache.has_quota_privilege()
        if not self.cache_allowed:
            for key in ("cache_high", "cache_timer"):
                self.schedule_controls[key].configure(state="disabled")
        hint = ("Cache automático disponível só nesta sessão." if self.cache_allowed else
                "Cache automático exige uma sessão com permissão de administrador. "
                "Use Cache de arquivos para um pedido manual.")
        ctk.CTkLabel(settings, text=hint, wraplength=410, text_color="gray75").grid(
            row=3, column=0, columnspan=3, padx=8, pady=(2, 6))
        self.relief_label = ctk.CTkLabel(
            memory_frame, text="Alívio automático ligado." if self.trim_var.get() else "Limpeza manual com prévia.",
            wraplength=420, text_color="gray75",
        )
        self.relief_label.pack(pady=2)
        self.trim_cb = ctk.CTkCheckBox(
            memory_frame, text="Aliviar um app minimizado sob pressão de RAM (≥ 80%)",
            variable=self.trim_var, command=self._toggle_trim,
        )
        self.trim_cb.pack(anchor="w", pady=3)
        self.cleanup_cb = ctk.CTkCheckBox(
            memory_frame, text="Limpar caches do monitor sob pressão", variable=self.cleanup_var,
            command=self._memory_options,
        )
        self.cleanup_cb.pack(anchor="w", pady=3)
        self.details_cb = ctk.CTkCheckBox(
            memory_frame, text="Registrar os 5 maiores consumidores sob pressão",
            variable=self.detail_var, command=self._memory_options,
        )
        self.details_cb.pack(anchor="w", pady=3)
        self.quit_on_close_var = ctk.BooleanVar(value=self._config.get("quit_on_close") is True)
        self.quit_on_close_cb = ctk.CTkCheckBox(
            memory_frame, text="Sair ao fechar a janela em vez de manter na bandeja",
            variable=self.quit_on_close_var, command=self._change_close_behavior,
        )
        self.quit_on_close_cb.pack(anchor="w", pady=3)
        self.compression_btn = ctk.CTkButton(
            memory_frame, text="Compressão de memória do Windows…", command=self._compression_options,
        )
        self.compression_btn.pack(fill="x", pady=(5, 2))
        self.marker_btn = ctk.CTkButton(
            memory_frame, text="Marcar lentidão agora", command=self.mark_slowdown,
        )
        self.marker_btn.pack(fill="x", pady=(2, 3))

        # Lista VIP
        self.fixed_label = ctk.CTkLabel(
            self.main_frame,
            text="Aplicativos de interesse e protegidos contra limpeza:",
            font=ctk.CTkFont(weight="bold"),
        )
        self.fixed_label.grid(row=11, column=0, padx=15, pady=(2, 2), sticky="w")

        self.input_frame = ctk.CTkFrame(self.main_frame, fg_color="transparent")
        self.input_frame.grid(row=12, column=0, padx=15, pady=2, sticky="ew")
        self.input_frame.grid_columnconfigure(0, weight=1)

        self.app_combo = ctk.CTkComboBox(self.input_frame, values=["Carregando..."])
        self.app_combo.grid(row=0, column=0, padx=(0, 8), sticky="ew")

        self.refresh_combo_btn = ctk.CTkButton(
            self.input_frame,
            text="↻",
            width=30,
            command=self.start_populating_apps,
        )
        self.refresh_combo_btn.grid(row=0, column=1, padx=(0, 8))

        self.add_btn = ctk.CTkButton(
            self.input_frame,
            text="Adicionar",
            width=75,
            command=self.add_app,
        )
        self.add_btn.grid(row=0, column=2)

        self.list_frame = ctk.CTkScrollableFrame(self.main_frame, height=85)
        self.list_frame.grid(row=13, column=0, padx=15, pady=4, sticky="ew")

        self.is_running = False
        self.tray_icon = None

        self.refresh_list()
        self._apps_loaded = False
        self.after(150, self._drain_ui)
        if not startup_mode:
            self.start_populating_apps()

        self._external_controls = (
            self.priority_cb, self.hardware_boost_cb, self.compression_btn, self.trim_btn,
            self.cache_btn, self.batch_btn, self.trim_cb, *self.schedule_controls.values(),
        )
        if verifying or self._recovery:
            for control in self._external_controls:
                control.configure(state="disabled")
            self.relief_label.configure(text="Proteção ativa. Ajustes de foco e limpezas externas suspensos.")
        else:
            self._apply_schedule()
        if verifying:
            for control in (self.startup_cb, self.cleanup_cb, self.details_cb, self.add_btn, self.quit_on_close_cb):
                control.configure(state="disabled")
        if self.instance_guard is not None:
            self.after(500, self._poll_single_instance_activation)

        if startup_mode:
            self.toggle_optimization()
            self.withdraw_window()

        self.session_end = SessionEnd(self._end_session)
        self.session_end.attach(self.winfo_id())

    def _poll_single_instance_activation(self):
        if self.instance_guard is not None:
            try:
                if self.instance_guard.consume_activation_signal():
                    logger.info("single_instance_activation_received action=show_window")
                    self.show_window()
            except Exception:
                pass
            self.after(500, self._poll_single_instance_activation)

    def _post_ui(self, key, callback, *args):
        # Coalesce high-rate callbacks. Worker threads never call Tcl or wait on a modal dialog.
        with self._ui_lock:
            if not self._closing:
                self._ui_pending[key] = (callback, args)

    def _drain_ui(self):
        with self._ui_lock:
            pending, self._ui_pending = self._ui_pending, {}
        for key, (callback, args) in pending.items():
            if self._closing:
                return
            if key in ("focus", "stats", "memory", "leader", "ram_stats") and not self.is_running:
                continue
            if key in ("focus", "stats", "ram_stats") and self.state() == "withdrawn":
                self._deferred_labels[key] = (callback, args)
                continue
            try:
                callback(*args)
            except Exception:
                logger.exception("ui_update_failed key=%s", key)
        if not self._closing:
            self.after(500 if self.state() == "withdrawn" else 150, self._drain_ui)

    def _retry_start(self):
        if not self.is_running and not self._closing:
            self.toggle_optimization()

    def _memory_options(self):
        self.detailed_diagnostic_opt_in = self.detail_var.get()
        self._config["auto_cleanup"] = self.cleanup_var.get()
        worker = self.monitor.auto_purge_worker
        worker.detailed_diagnostic_enabled = self.detailed_diagnostic_opt_in
        worker.auto_cleanup_enabled = self.cleanup_var.get()
        if not self.save_config():
            messagebox.showwarning("Preferências", "A escolha vale apenas nesta sessão. Falha ao salvar.", parent=self)
        logger.info("memory_preferences cleanup=%s diagnostics=%s",
                    worker.auto_cleanup_enabled, worker.detailed_diagnostic_enabled)

    def _show_ram_stats(self, sample):
        def fmt(key, unit=" MiB"):
            value = sample.get(key)
            return "—" if value is None else f"{value:.1f}{unit}"

        self.ram_stats_label.configure(text=(
            f"Em uso {fmt('ram_used_mib')} / {fmt('ram_total_mib')}   ·   Cache {fmt('system_cache_mib')}\n"
            f"RAM   mín. {sample['ram_min_percent']:.1f}%   ·   média {sample['ram_mean_percent']:.1f}%"
            f"   ·   máx. {sample['ram_max_percent']:.1f}%\n"
            f"Disponível {fmt('ram_available_mib')}   ·   Arquivo de paginação {fmt('swap_percent', '%')}\n"
            f"Comprometida {fmt('commit_total_mib')} / {fmt('commit_limit_mib')}  ({fmt('commit_percent', '%')})\n"
            f"Picos   DPC {fmt('dpc_peak_percent', '%')}   ·   Interrupções {fmt('interrupt_peak_percent', '%')}"
        ))

    def _apply_schedule(self):
        schedule = Schedule(**{key: var.get() for key, var in self.schedule_vars.items()})
        self.cleaner.set_schedule(schedule)
        self.cleaner.set_automatic(self.trim_var.get() and not schedule.enabled)
        self.trim_cb.configure(state="disabled" if schedule.enabled else "normal")
        if schedule.enabled:
            label = "Agenda ativa. Alívio de um app suspenso. Com MemClean aberto, a agenda aguarda."
        elif self.trim_var.get():
            label = "Alívio de um app ligado, suspenso enquanto o MemClean estiver ativo."
        else:
            label = "Limpeza manual com prévia."
        self.relief_label.configure(text=label)

    def _toggle_schedule(self, key):
        variable = self.schedule_vars[key]
        cache = key.startswith("cache_")
        if self._verifying or self._recovery or (cache and not self.cache_allowed):
            variable.set(False)
            return
        if variable.get():
            operation = ("Esvaziar o cache de arquivos de todo o Windows" if cache else
                         "Reduzir a memória residente de até oito processos em segundo plano")
            trigger = ("a cada 5 minutos, mesmo com RAM livre" if key.endswith("_timer")
                       else "quando a RAM passar de 80%, no máximo a cada 5 minutos")
            scope = ("Esta opção vale só até sair do programa." if cache else
                     "Esta opção vale também nos próximos inícios. Janelas visíveis, foco, apps de "
                     "interesse e processos do Windows ficam protegidos.")
            if not messagebox.askyesno(
                "Agendar limpeza de memória",
                f"{operation} {trigger}?\n\n{scope}\n\nO modo de um app ficará suspenso. "
                "A limpeza pode gerar leituras e lentidão. Não há desfazer imediato. "
                "Desmarque para impedir novas ações. Com MemClean ativo a limpeza é bloqueada.",
                parent=self, default="no",
            ):
                variable.set(False)
                return
        self._apply_schedule()
        if not cache:
            self._config[key + "_opt_in"] = variable.get()
            if not self.save_config():
                messagebox.showwarning("Agenda", "Falha ao salvar. Confira a opção no próximo início.", parent=self)

    def _resume_after_watchdog(self):
        if self._verifying or not self._recovery:
            return
        if not messagebox.askyesno(
            "Sair da observação protegida",
            "Retomar as preferências marcadas de foco e memória nesta sessão? "
            "Mantenha a proteção enquanto investiga as telas azuis. O cache automático continuará desligado.",
            parent=self, default="no",
        ):
            return
        self._recovery = False
        self.recovery_btn.grid_remove()
        for control in self._external_controls:
            control.configure(state="normal")
        if not self.cache_allowed:
            for key in ("cache_high", "cache_timer"):
                self.schedule_controls[key].configure(state="disabled")
        self._apply_schedule()
        self.monitor.set_priority_enabled(self.priority_opt_in)
        self.monitor.set_hardware_boost_enabled(self.hardware_boost_opt_in)
        if self.is_running:
            self.status_label.configure(text=self.running_status_text())
        logger.info("watchdog_recovery_override session_only=true")

    def _toggle_trim(self):
        enabled = self.trim_var.get()
        if self._verifying or self._recovery is True:
            self.trim_var.set(False)
            return
        if enabled and not messagebox.askyesno(
            "Alívio automático de RAM",
            "Permitir reduzir a memória residente de um aplicativo minimizado e pouco ativo após "
            "três leituras com RAM a partir de 80%?\n\n"
            "Uma ação por episódio, com intervalo mínimo de 5 minutos. O app em foco e os aplicativos "
            "de interesse ficam protegidos. O cache de arquivos não será alterado.\n\n"
            "Ao reabrir o aplicativo, pode haver lentidão para recarregar páginas. Não há como "
            "desfazer uma limpeza. Desmarque para impedir novas ações. A opção vale nos próximos inícios.",
            parent=self, default="no",
        ):
            self.trim_var.set(False)
            return
        self._config["trim_minimized_opt_in"] = enabled
        self.cleaner.set_automatic(enabled)
        self.relief_label.configure(text="Alívio ligado, suspenso enquanto o MemClean estiver ativo."
                                    if enabled else "Alívio automático desligado.")
        if not self.save_config():
            messagebox.showwarning("Preferências", "Falha ao salvar. Confira a opção no próximo início.", parent=self)

    def _preview_relief(self, action):
        if self._verifying or self._closing:
            return
        if self.state() == "withdrawn":
            self._restore_window_foreground()
        if self._recovery:
            messagebox.showinfo("Observação protegida", "Limpezas suspensas. Revise a proteção no painel.", parent=self)
            return
        if not self.is_running:
            messagebox.showinfo("Limpeza de memória", "Inicie a observação e aguarde a leitura do disco.", parent=self)
            return
        self.relief_label.configure(text="Conferindo disco e aplicativos…")
        self.cleaner.preview(action, lambda item: self._post_ui("relief_preview", self._confirm_relief, item))

    def _confirm_relief(self, item):
        if not self.is_running or item.session.is_set() or self._closing or self._verifying:
            return
        if item.targets:
            listing = "\n".join(f"• {p.name} (PID {p.pid})   {p.rss / 1048576:.0f} MiB" for p in item.targets)
            prompt = ("Reduzir a memória residente dos processos abaixo?\n\n" + listing +
                      "\n\nProcessos ativos ou que mudarem de estado serão ignorados.")
        elif item.target:
            prompt = (f"Reduzir a memória residente de {item.target.name} (PID {item.target.pid})?\n"
                      f"Uso atual de {item.target.rss / 1048576:.0f} MiB. O programa continuará aberto.")
        else:
            prompt = ("Pedir ao Windows para esvaziar o cache de arquivos do sistema inteiro, uma única vez? "
                      "O Windows pedirá autorização de administrador. Nenhum arquivo será apagado.")
        confirmed = messagebox.askyesno(
            "Limpeza de memória", prompt + "\n\nIsso pode causar novas leituras e lentidão. As páginas "
            "voltam sob demanda. Não há desfazer nem garantia de ganho. A prévia vale por 30 segundos.",
            parent=self, default="no",
        )
        if confirmed:
            self.relief_label.configure(text="Aguardando o Windows…")
        self.cleaner.confirm(item, confirmed)

    def _show_relief(self, data):
        result = data["result"]
        messages = {
            "interrupts": "Atividade elevada de drivers ou interrupções. Limpeza suspensa.",
            "budget": "Limite de tempo do lote atingido.",
            "disk": "Disco ocupado. Limpeza suspensa.",
            "paging": "Paginação intensa. Limpeza suspensa.",
            "no_counters": "Aguardando medições recentes do disco e da paginação.",
            "memclean": "MemClean ativo. Limpeza suspensa para evitar ações simultâneas.",
            "no_target": "Nenhum processo elegível com pelo menos 128 MiB.",
            "busy": "Diagnóstico ou limpeza em andamento.",
            "stopped": "Observação ou permissão interrompida.",
            "changed": "O aplicativo mudou de estado. Solicite nova prévia.",
            "expired": "A prévia expirou. Solicite outra.",
            "recovered": "A pressão de RAM já passou.",
            "permission": "O Windows não concedeu a permissão necessária.",
            "failed": "Falha ao executar. Consulte o log.",
            "unknown": "O Windows não confirmou o resultado. Evite repetir a ação.",
            "cancelled": "Limpeza cancelada.",
            "cooldown": "Aguarde 5 minutos após a última limpeza.",
        }
        if result == "applied":
            text = "Cache de arquivos limpo" if data["action"] == "file_cache" else "Ação concluída"
            if "trimmed" in data:
                text = f"Processos aliviados {data['trimmed']} de {data['selected']}"
            if data.get("rss_decrease_mib") is not None:
                text += f"   ·   Redução residente {data['rss_decrease_mib']:.1f} MiB"
            if data.get("available_delta_mib") is not None:
                text += f"   ·   RAM disponível {data['available_delta_mib']:+.1f} MiB"
        else:
            text = messages.get(result, "Consulte o log de memória.")
        self.relief_label.configure(text=text)

    def _queue_memory(self, state, text):
        self._post_ui("memory" if state else "leader", self._show_memory, state, text)

    def _show_memory(self, state, text):
        if state is None:
            if self._pressure_active:
                self.ram_cache_label.configure(text=text)
            return
        changed = state.active != self._pressure_active
        self._pressure_active = state.active
        color = "#FF9255" if state.active or self.monitor.disk_busy else "#4CC9F0"
        self.auto_purge_label.configure(text=text, text_color=color)
        self.status_label.configure(text=self.running_status_text(), text_color=color)
        if changed:
            self.ram_cache_label.configure(text="Pressão detectada" if state.active else "Memória recuperada")
        if state.critical and self.tray_icon and not self._critical_notified:
            self._critical_notified = True
            try:
                self.tray_icon.notify(text + "\nSalve o trabalho. Consulte Diagnóstico RAM.", "Pouca memória disponível")
            except Exception:
                logger.warning("tray_notification_unavailable")
        if not state.active:
            self._critical_notified = False

    def _compression_options(self):
        if self._compression_busy:
            return
        answer = messagebox.askyesno(
            "Compressão de memória do Windows",
            "Consultar a compressão nativa? O Windows pedirá permissão de administrador para a consulta.\n\n"
            "A consulta é somente leitura. Uma segunda confirmação será necessária para alterar a configuração.",
            parent=self, default="no",
        )
        if answer:
            self._request_compression("query")

    def _request_compression(self, operation):
        self._compression_busy = True
        self.compression_btn.configure(state="disabled", text="Aguardando o Windows…")
        can_restore = self._config.get("compression_enabled_by_app") is True

        def perform():
            result = compression.request(operation, restore_available=can_restore)
            self._post_ui("compression", self._compression_result, operation, result)

        threading.Thread(target=perform, name="compression-request", daemon=True).start()

    def _compression_result(self, operation, result):
        self._compression_busy = False
        self.compression_btn.configure(state="normal", text="Compressão de memória do Windows…")
        title = "Compressão de memória do Windows"
        R = compression.Result
        if operation == "query" and result in (R.ENABLED, R.DISABLED):
            if result == R.ENABLED and self._config.get("compression_enabled_by_app") is not True:
                messagebox.showinfo(title, "A compressão já está ativa. Nenhuma alteração necessária.", parent=self)
                return
            enable = result == R.DISABLED
            preview = (
                "Ativar a compressão nativa? Ela está desativada. O Windows poderá comprimir páginas de "
                "memória pouco usadas. Isso consome CPU e não aumenta o limite de memória comprometida. "
                "Para desfazer, abra este botão novamente."
                if enable else
                "Restaurar a configuração anterior? A última ativação registrada pelo app será desfeita. "
                "A compressão será desabilitada e poderá haver mais paginação."
            )
            if messagebox.askyesno(title, preview + "\n\nA mudança vale para todo o computador e exige autorização. "
                                   "O app não reinicia o Windows.", parent=self, default="no"):
                self._request_compression("enable" if enable else "restore")
            return
        if result == R.CHANGED:
            enabled = operation == "enable"
            self._config["compression_enabled_by_app"] = enabled
            saved = self.save_config()
            msg = "Ativação confirmada." if enabled else "Configuração anterior restaurada."
            if not saved:
                msg += "\nFalha ao salvar a preferência. A restauração pelo app depende deste registro."
                if enabled:
                    msg += "\nPara desfazer manualmente em PowerShell administrador, use Disable-MMAgent -MemoryCompression."
            messagebox.showinfo(title, msg, parent=self)
            return
        messages = {
            R.CANCELLED: "O pedido foi cancelado.",
            R.STALE: "O estado mudou desde a consulta. Nenhuma alteração foi feita.",
            R.ROLLED_BACK: "O ajuste falhou. O estado anterior foi confirmado.",
            R.UNCERTAIN: "O estado final não pôde ser confirmado. Consulte novamente antes de repetir.",
            R.UNAVAILABLE: "Estado desconhecido. Verifique as permissões de administrador e a disponibilidade do MMAgent.",
        }
        messagebox.showwarning(title, messages.get(result, "Resultado inesperado. Consulte novamente."), parent=self)

    def load_config(self):
        self._config = {}
        vip_apps = []
        last_trim = ""
        priority_opt_in = False
        hardware_boost_opt_in = False
        detailed_diagnostic_opt_in = True
        source = CONFIG_FILE
        if not source.exists():
            if getattr(sys, "frozen", False):
                legacy_root = Path(sys.executable).resolve().parent
            else:
                legacy_root = Path(__file__).resolve().parent
            legacy_config = legacy_root / "config.json"
            if legacy_config.exists():
                source = legacy_config
                logger.info("legacy_configuration_found migration=on_next_save")
        needs_resave = False
        if source.exists():
            try:
                with source.open('r', encoding='utf-8') as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        vip_apps = data
                    elif isinstance(data, dict):
                        self._config = data
                        vip_apps = data.get("vip_apps", [])
                        last_trim = data.get("last_disk_trim", "")
                        priority_opt_in = data.get("priority_opt_in") is True
                        hardware_boost_opt_in = data.get("hardware_boost_opt_in") is True
                        detailed_diagnostic_opt_in = data.get("detailed_diagnostic_opt_in", True) is True
            except Exception as error:
                logger.error("config_load_failed path=%s detail=%s", source, error)

        vip_apps, removed = sanitize_vip_apps(vip_apps)
        if removed:
            logger.info("vip_apps_sanitized removed=%s reason=protected_shell_or_system", removed)
            needs_resave = True

        if needs_resave:
            self.fixed_apps = vip_apps
            self.last_disk_trim = last_trim
            self.priority_opt_in = priority_opt_in
            self.hardware_boost_opt_in = hardware_boost_opt_in
            self.detailed_diagnostic_opt_in = detailed_diagnostic_opt_in
            self.save_config()

        return vip_apps, last_trim, priority_opt_in, hardware_boost_opt_in, detailed_diagnostic_opt_in

    def save_config(self):
        """Persist configuration atomically via temporary file and os.replace."""
        try:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            priority_var = self.__dict__.get("priority_var")
            hardware_boost_var = self.__dict__.get("hardware_boost_var")
            data = {
                **self._config,
                "vip_apps": self.__dict__.get("fixed_apps", []),
                "last_disk_trim": self.__dict__.get("last_disk_trim", ""),
                "priority_opt_in": priority_var.get() if priority_var is not None else self.__dict__.get("priority_opt_in", False),
                "hardware_boost_opt_in": hardware_boost_var.get() if hardware_boost_var is not None else self.__dict__.get("hardware_boost_opt_in", False),
                "detailed_diagnostic_opt_in": self.__dict__.get("detailed_diagnostic_opt_in", True),
            }
            fd, tmp_name = tempfile.mkstemp(
                prefix="config_",
                suffix=".tmp",
                dir=str(CONFIG_FILE.parent),
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2, ensure_ascii=False)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, CONFIG_FILE)
                self._config = data
                return True
            except Exception:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                raise
        except Exception as error:
            logger.error("config_save_failed path=%s detail=%s", CONFIG_FILE, error)
            return False

    def toggle_startup(self):
        enabled = self.startup_var.get()
        logger.info("startup_toggle_requested enabled=%s", enabled)
        result = self.startup_registration.set_enabled(enabled)
        self.startup_var.set(result.state.enabled)
        self.startup_status_label.configure(text=self.startup_status_text(result.state))
        if not result.success:
            messagebox.showerror(
                "Inicialização com o Windows",
                f"Não foi possível salvar a inicialização.\n\n{result.error}",
                parent=self,
            )

    @staticmethod
    def startup_status_text(state):
        if state.error:
            return "Inicialização: não foi possível consultar o Windows"
        if state.enabled:
            return "Inicialização: este aplicativo cadastrado para o login"
        if state.registered:
            return "Inicialização: cadastro aponta para outra versão"
        return "Inicialização: desativada (marque para cadastrar)"

    def open_logs(self):
        path = log_path().parent
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)

    def run_ram_diagnostic_now(self):
        """Run a safe, read-only Top-5 RAM & Windows Commit diagnostic on demand."""
        self.diag_btn.configure(text="Analisando...", state="disabled")

        def worker():
            try:
                payload = self.monitor.auto_purge_worker.collect_memory_pressure_diagnostic(own_process=psutil.Process())
            except Exception:
                logger.exception("manual_diagnostic_failed")
                payload = {"failed": True}
            self._post_ui("manual", self._show_ram_diagnostic_result, payload)

        threading.Thread(target=worker, daemon=True).start()

    def _show_ram_diagnostic_result(self, payload):
        self.diag_btn.configure(text="Diagnóstico RAM", state="normal")
        if payload.get("busy") or payload.get("failed"):
            msg = "Já há uma varredura em andamento." if payload.get("busy") else "A consulta falhou. Veja o log."
            messagebox.showinfo("Diagnóstico", msg, parent=self)
            return
        lines = []
        if payload.get("scan_truncated") or payload.get("access_denied_count") or payload.get("unavailable_count"):
            lines.append("Leitura parcial. O ranking inclui apenas os processos medidos.")
        commit_pct = payload.get("commit_percent")
        commit_tot = payload.get("commit_total_mib")
        commit_lim = payload.get("commit_limit_mib")
        cache_mib = payload.get("system_cache_mib")
        lines.append(
            f"Commit Windows: {commit_tot} / {commit_lim} MiB ({commit_pct}%)"
            if commit_pct is not None
            else "Commit Windows: indisponível"
        )
        lines.append(
            f"Cache do sistema: {cache_mib} MiB"
            if cache_mib is not None
            else "Cache do sistema: indisponível"
        )
        lines.append(f"Memória privada do monitor: {payload.get('monitor_private_mib')} MiB")
        lines.append("\nAplicativos por memória privada (processos acessíveis):")
        for idx, item in enumerate(payload.get("top_apps_total", []), start=1):
            priv = item.get("total_private_mib")
            rss = item.get("total_rss_mib")
            lines.append(
                f"  {idx}. {item['name']} (x{item['process_count']}) — Privada: {priv} MiB | RSS: {rss} MiB"
            )
        lines.append("\nTop 5 processos individuais:")
        for idx, item in enumerate(payload.get("top_consumers", []), start=1):
            priv = item.get("private_mib")
            rss = item.get("rss_mib")
            lines.append(f"  {idx}. {item['name']} — Privada: {priv} MiB | RSS: {rss} MiB")
        lines.append(
            f"\nVarredura: {payload.get('processes_scanned')} processos em {payload.get('scan_duration_ms')} ms "
            f"(AccessDenied: {payload.get('access_denied_count')})"
        )
        advice = memory_advice(payload.get("top_apps_total"))
        if advice:
            lines.append("\n" + advice)
        messagebox.showinfo("Diagnóstico de Memória (Somente Leitura)", "\n".join(lines), parent=self)

    def show_optimization_preview(self):
        preview = self.optimizer.get_optimization_preview()
        msg = (
            f"1. Prioridade do Processo em Foco:\n"
            f"   {preview['priority_opt_in_preview']}\n\n"
            f"2. Maximização de Hardware ({self.optimizer.logical_cores} Threads / EcoQoS / MemPriority):\n"
            f"   {preview['hardware_boost_preview']}\n\n"
            f"3. Restauração:\n"
            f"   {preview['rollback_guarantee']}\n\n"
            f"Estado Atual:\n"
            f"• Processos ativos com boost: {preview['active_boosted_pids'] or 'Nenhum'}\n"
            f"• Snapshots de prioridade: {preview['tracked_priority_snapshots']}\n"
            f"• Snapshots de hardware (Afinidade/EcoQoS/Mem): {preview['tracked_hardware_snapshots']}\n"
            f"• Restaurações pendentes: {preview['pending_restore_retries']}"
        )
        messagebox.showinfo("Prévia & Rollback das Otimizações", msg, parent=self)

    def toggle_priority(self):
        enabled = self.priority_var.get()
        self.priority_opt_in = enabled
        self.save_config()
        self.monitor.set_priority_enabled(enabled)
        logger.info("foreground_priority_opt_in enabled=%s", enabled)
        if self.is_running:
            self.status_label.configure(text=self.running_status_text())

    def toggle_hardware_boost(self):
        enabled = self.hardware_boost_var.get()
        self.hardware_boost_opt_in = enabled
        self.save_config()
        self.monitor.set_hardware_boost_enabled(enabled)
        logger.info("foreground_hardware_boost_opt_in enabled=%s", enabled)
        if self.is_running:
            self.status_label.configure(text=self.running_status_text())

    def running_status_text(self):
        if self._recovery is True:
            return "Observação protegida • foco e limpezas suspensos"
        if self.monitor.disk_busy:
            if self._pressure_active:
                return "Disco e memória sob pressão • ajustes pausados"
            return "Disco ou interrupções • ajustes pausados"
        if self._pressure_active:
            return "Memória sob pressão • ajustes pausados"
        prio = self.priority_var.get()
        hw = self.hardware_boost_var.get()
        modes = [s for s, enabled in (("prioridade", prio), ("hardware", hw)) if enabled]
        return "Observação ativa" + (" • ajustes permitidos de " + " e ".join(modes) if modes else "")

    def start_populating_apps(self):
        self._apps_loaded = True
        self.refresh_combo_btn.configure(state="disabled")
        self.app_combo.set("Carregando...")
        threading.Thread(target=self.populate_running_apps, daemon=True).start()

    def populate_running_apps(self):
        try:
            apps = sorted(executable_names() - PROTECTED_VIP_EXCLUSIONS)
        except OSError:
            logger.exception("executable_list_failed")
            apps = []
        self._post_ui("combo", self._update_combo, apps)

    def _update_combo(self, sorted_apps):
        if "memclean.exe" in sorted_apps:
            self.relief_label.configure(text="MemClean ativo. Alívio externo suspenso para evitar duas limpezas.")
        elif not self._recovery and not self._verifying and self.relief_label.cget("text").startswith("MemClean ativo"):
            self.relief_label.configure(text="MemClean encerrado. Valem as opções de memória selecionadas.")
        self.refresh_combo_btn.configure(state='normal')
        self.app_combo.configure(values=sorted_apps or ['Nenhum processo disponível'])
        self.app_combo.set("Selecione um processo...")

    def get_fixed_apps(self):
        return self.fixed_apps

    def refresh_list(self):
        for widget in self.list_frame.winfo_children():
            widget.destroy()

        for app_name in self.fixed_apps:
            row_frame = ctk.CTkFrame(self.list_frame, fg_color="transparent")
            row_frame.pack(fill="x", pady=2)
            lbl = ctk.CTkLabel(row_frame, text=app_name)
            lbl.pack(side="left", padx=5)
            btn = ctk.CTkButton(
                row_frame,
                text="X",
                width=30,
                height=20,
                fg_color="red",
                hover_color="darkred",
                command=lambda a=app_name: self.remove_app(a),
            )
            btn.pack(side="right", padx=5)

    def add_app(self):
        app_name = self.app_combo.get().strip().lower()
        if app_name and app_name not in ["selecione um processo...", "carregando..."]:
            if not app_name.endswith('.exe'):
                app_name += '.exe'
            if app_name in PROTECTED_VIP_EXCLUSIONS:
                messagebox.showwarning(
                    "Processo Protegido",
                    f"O processo '{app_name}' pertence ao Shell/Sistema do Windows e é protegido contra alterações.",
                    parent=self,
                )
                return
            if app_name not in self.fixed_apps:
                self.fixed_apps.append(app_name)
                self.save_config()
                self.refresh_list()
                self.app_combo.set("Selecione um processo...")

    def remove_app(self, app_name):
        if app_name in self.fixed_apps:
            self.fixed_apps.remove(app_name)
            self.save_config()
            self.refresh_list()

    def update_active_app(self, window_title, pid, cluster_count=1):
        if len(window_title) > 30:
            window_title = window_title[:27] + "..."
        cluster_text = f" (Cluster: {cluster_count} processos)" if cluster_count > 1 else ""
        text = f"App em foco: {window_title}{cluster_text}"
        self._post_ui("focus", self._update_active_app_label, text)

    def _update_active_app_label(self, text):
        self.active_app_label.configure(text=text)

    def update_stats(self, power_plan, auto_boost_status, current_profile=None, auto_purge_status=None):
        self._post_ui("stats", self._update_stats_label, power_plan, auto_boost_status, current_profile, auto_purge_status)

    def _update_stats_label(self, power_plan, auto_boost_status, current_profile=None, auto_purge_status=None):
        if self.is_running:
            self.status_label.configure(text=self.running_status_text())
        self.power_label.configure(text=f"Energia: {power_plan}")
        self.graph_status_label.configure(text=f"{auto_boost_status}")
        if current_profile:
            self.profile_label.configure(text=f"Perfil Ativo: {current_profile}")


    def toggle_optimization(self):
        if not self.is_running:
            self._pressure_active = False
            self._critical_notified = False
            if not self.monitor.start(self.update_active_app, self.update_stats, self._queue_memory):
                self.after(400, self._retry_start)
                return
            self.is_running = True
            self.toggle_btn.configure(text="Parar observação", fg_color="red", hover_color="darkred")
            self.status_label.configure(text=self.running_status_text(), text_color="green")
            logger.info("optimization_state_changed active=true")
        else:
            self.is_running = False
            self.toggle_btn.configure(text="Iniciar observação", fg_color="green", hover_color="darkgreen")
            self.status_label.configure(text="Status: Desligado", text_color="red")
            self.active_app_label.configure(text="App em foco: Nenhum")
            self.monitor.stop(wait=False)
            self._deferred_labels.clear()
            self.graph_status_label.configure(text="Observação pausada")
            self.auto_purge_label.configure(text="Medições pausadas")
            self.ram_cache_label.configure(text="")
            self.ram_stats_label.configure(text="")
            logger.info("optimization_state_changed active=false")

    def mark_slowdown(self, icon=None, item=None):
        # Timestamp on the calling thread. A busy UI may drain the confirmation later.
        if self._closing:
            return
        logger.info("slowdown_marker observing=%s disk_busy=%s memory_pressure=%s",
                    self.is_running, self.is_running and self.monitor.disk_busy,
                    self.is_running and self._pressure_active)
        self._post_ui("marker", self._confirm_marker)

    def _confirm_marker(self):
        self.marker_btn.configure(text="Horário registrado no log")
        self.after(2500, lambda: self.marker_btn.configure(text="Marcar lentidão agora"))
        if self.tray_icon and self.state() == "withdrawn":
            try:
                self.tray_icon.notify("Horário registrado para a análise dos últimos minutos.", "ThreadOptimizer")
            except Exception:
                logger.warning("tray_notification_unavailable")

    def setup_tray(self):
        if self.tray_icon:
            return
        image = create_image()
        menu = pystray.Menu(
            pystray.MenuItem('Abrir Painel', self.show_window, default=True),
            pystray.MenuItem('Marcar lentidão agora', self.mark_slowdown),
            pystray.MenuItem('Limpar processos em segundo plano…',
                             lambda icon, item: self._post_ui("relief_request", self._preview_relief, "batch"),
                             enabled=not self._verifying),
            pystray.MenuItem('Aliviar app minimizado…',
                             lambda icon, item: self._post_ui("relief_request", self._preview_relief, "trim"),
                             enabled=not self._verifying),
            pystray.MenuItem('Cache de arquivos…',
                             lambda icon, item: self._post_ui("relief_request", self._preview_relief, "file_cache"),
                             enabled=not self._verifying),
            pystray.MenuItem('Pausar/Retomar', self._tray_toggle_optimization),
            pystray.MenuItem('Prévia & Rollback', lambda icon, item: self._post_ui("preview", self.show_optimization_preview)),
            pystray.MenuItem('Abrir pasta de logs', lambda icon, item: self.open_logs()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem('Sair', lambda icon, item: self._post_ui('quit', self.quit_app))
        )
        self.tray_icon = pystray.Icon("ThreadOptimizer", image, f"ThreadOptimizer V{APP_VERSION}", menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def _tray_toggle_optimization(self, icon=None, item=None):
        self._post_ui("toggle", self.toggle_optimization)

    def withdraw_window(self):
        self.monitor.set_panel_visible(False)
        set_panel_polling(False)
        self.withdraw()
        if not self.tray_icon:
            self.setup_tray()

    def show_window(self, icon=None, item=None):
        self._post_ui("show", self._restore_window_foreground)

    def _restore_window_foreground(self):
        set_panel_polling(True)
        self.deiconify()
        for callback, args in self._deferred_labels.values():
            callback(*args)
        self._deferred_labels.clear()
        self.monitor.set_panel_visible(True)
        if not self._apps_loaded:
            self.start_populating_apps()
        try:
            self.lift()
            self.focus_force()
        except Exception:
            pass

    def _end_session(self):
        # A confirmed Windows logoff must not wait for dialogs, scans, the tray or disk.
        self._closing = True
        self.is_running = False
        try:
            self.monitor.stop(wait=False)
            focus = self.monitor.monitor_thread
            if focus and focus.is_alive():
                focus.join(timeout=0.2)
            logger.info("windows_session_end focus_stopping=%s", bool(focus and focus.is_alive()))
        finally:
            self.quit()

    def quit_app(self, icon=None, item=None):
        if self._compression_busy:
            messagebox.showinfo("Compressão", "Aguarde a confirmação do Windows antes de sair.", parent=self)
            return
        if self._closing:
            return
        self._closing = True
        self.is_running = False
        self.monitor.stop(wait=False)
        self._finish_exit(30)

    def _finish_exit(self, retries):
        workers = (self.monitor.monitor_thread, self.monitor.auto_purge_worker.worker_thread)
        stopping = any(thread and thread.is_alive() for thread in workers)
        if stopping and retries > 0:
            self.after(100, self._finish_exit, retries - 1)
            return
        if stopping:
            logger.warning("exit_monitor_timeout")
        elif self.optimizer.has_tracked_mutations():
            logger.warning("exit_restore_incomplete")
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        self.after(0, self.destroy)
        logger.info("application_quit_requested")

    def _change_close_behavior(self):
        if self._verifying:
            return
        self._config["quit_on_close"] = self.quit_on_close_var.get()
        if not self.save_config():
            messagebox.showwarning("Preferências", "Não foi possível salvar o modo de fechamento.", parent=self)

    def on_closing(self):
        if self.quit_on_close_var.get():
            self.quit_app()
        else:
            self.withdraw_window()


if __name__ == "__main__":
    app = App()
    app.protocol("WM_DELETE_WINDOW", app.on_closing)
    app.mainloop()
