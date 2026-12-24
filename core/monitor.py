import ctypes
from ctypes import wintypes
import threading
import time
import psutil
import win32gui
import win32process

from core.auto_purge import AutoPurgeWorker
from core.observability import get_logger

# Win32 Event Hook Constants
WINEVENT_OUTOFCONTEXT = 0x0000
WM_REFRESH = 0x8001
EVENT_SYSTEM_FOREGROUND = 0x0003

# Win32 Callback Type
WinEventProcType = ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD
)

# Processos críticos do sistema ignorados pelo monitor de foco
IGNORE_PROCESSES = {
    'svchost.exe', 'conhost.exe', 'csrss.exe', 'wininit.exe',
    'services.exe', 'lsass.exe', 'smss.exe', 'dwm.exe', 'system',
    'fontdrvhost.exe', 'audiodg.exe', 'sihost.exe', 'ctfmon.exe'
}

# Processos do Shell / Desktop que são observados como Modo Silencioso, mas nunca sofrem boost
SHELL_PROCESSES = {
    'explorer.exe', 'shellexperiencehost.exe', 'searchhost.exe', 'searchapp.exe',
    'shellhost.exe', 'applicationframehost.exe', 'startmenuexperiencehost.exe',
    'textinputhost.exe', 'lockapp.exe', 'taskmgr.exe'
}

# Categorias para classificação inteligente de perfis contextuais
GAME_PATTERNS = {
    'steam.exe', 'epicgameslauncher.exe', 'csgo.exe', 'cs2.exe', 'valorant.exe',
    'gta5.exe', 'rdr2.exe', 'fortniteclient-win64-shipping.exe', 'dota2.exe',
    'league of legends.exe', 'minecraft.exe', 'javaw.exe', 'unrealengine.exe',
    'unity.exe', 'blender.exe', 'obs64.exe', 'retroarch.exe', 'rpcs3.exe', 'yuzu.exe'
}

WORK_PATTERNS = {
    'code.exe', 'devenv.exe', 'pycharm64.exe', 'idea64.exe', 'chrome.exe',
    'msedge.exe', 'firefox.exe', 'brave.exe', 'opera.exe', 'excel.exe',
    'winword.exe', 'powerpnt.exe', 'notion.exe', 'slack.exe', 'teams.exe',
    'figma.exe', 'photoshop.exe', 'illustrator.exe', 'premiere.exe', 'acrobat.exe',
    'antigravity.exe', 'codex.exe', 'chatgpt.exe'
}

CACHE_TTL_SECONDS = 30.0
ERROR_LOG_COOLDOWN_SECONDS = 60.0
logger = get_logger("monitor")


class ProcessMonitor:
    """One foreground controller. No Tk calls from workers and no OS calls from the event hook."""

    def __init__(
        self, optimizer, get_fixed_list_callback=None, priority_enabled_callback=None,
        hardware_boost_enabled_callback=None,
    ):
        self.optimizer = optimizer
        self.get_fixed_list_callback = get_fixed_list_callback
        self.priority_enabled_callback = priority_enabled_callback or (lambda: False)
        self.hardware_boost_enabled_callback = hardware_boost_enabled_callback or (lambda: False)
        self.running = False
        self.monitor_thread = None
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._native_thread_id = None
        self._last_error_log_time = 0.0
        self._pressure = False
        self._disk_busy = False
        self._panel_visible = True
        self._last_prune = 0.0
        self._cleanup_requested = False
        self._refresh = self._refresh_graph = False
        self._priority_pid = None
        self._hardware_boost_pid = None
        self.current_foreground_pid = None
        self.current_foreground_identity = None
        self.current_cluster = set()
        self.update_callback = self.stats_callback = self.memory_callback = None
        self.current_profile = "Modo geral"
        self.power_plan = "Plano atual preservado"
        self.auto_boost_status = "Aguardando foco"
        self.auto_purge_status = "Aguardando medição de memória"
        self.pid_cache = {}
        self.auto_purge_worker = AutoPurgeWorker(
            self.optimizer, notify_callback=self._on_auto_purge_notify,
            maintenance_callback=self._schedule_maintenance,
            pressure_callback=self._on_pressure, disk_callback=self._on_disk,
        )

    def _on_auto_purge_notify(self, message):
        if self.running and self.memory_callback:
            self.memory_callback(None, message)

    def _on_pressure(self, state, ram, commit, headroom):
        if not self.running:
            return
        self.auto_purge_status = f"RAM {ram:.1f}%   •   Comprometida "
        self.auto_purge_status += f"{commit:.1f}%" if commit is not None else "indisponível"
        if headroom is not None:
            self.auto_purge_status += f"   •   Margem {headroom:.0f} MiB"
        if self.memory_callback:
            self.memory_callback(state, self.auto_purge_status)

    @property
    def disk_busy(self):
        return self._disk_busy

    @property
    def restricted(self):
        return self._pressure or self._disk_busy

    def _on_disk(self, active):
        # Called by the PDH thread. Only the focus controller may restore other processes.
        with self._lock:
            if not self.running or self._disk_busy == active:
                return
            self._disk_busy = active
            self._refresh = True
        self._signal()

    def set_panel_visible(self, visible):
        with self._lock:
            self._panel_visible = visible
            if not visible or not self.running:
                return
            self._refresh_graph = True
        self._signal()

    def _schedule_maintenance(self, state):
        # Only send a request. Sampling cannot wait on process enumeration or a GUI lock.
        if not self.running:
            return
        with self._lock:
            if state.active != self._pressure:
                self._pressure = state.active
                self._refresh = True
            self._cleanup_requested |= state.cleanup
        self._signal()

    def _prune(self, pressure):
        now = time.monotonic()
        if not pressure and now - self._last_prune < 15:
            return
        self._last_prune = now
        before = len(self.pid_cache)
        if pressure:
            self.pid_cache.clear()
        else:
            for pid, (_, _, stamp) in list(self.pid_cache.items()):
                if now - stamp >= CACHE_TTL_SECONDS:
                    del self.pid_cache[pid]
        removed = self.optimizer.graph.prune(pressure=pressure)
        if pressure:
            logger.info("memory_cleanup scope=own_caches pid_entries=%d graph_entries=%d",
                        before - len(self.pid_cache), removed)

    def _resolve_process_identity(self, pid):
        now = time.monotonic()
        try:
            proc = psutil.Process(pid)
            created = proc.create_time()
            cached = self.pid_cache.get(pid)
            if cached and cached[1] == created and now - cached[2] < CACHE_TTL_SECONDS:
                return (pid, created), cached[0]
            name = (proc.name() or "").lower()
            if not self.restricted:
                if pid not in self.pid_cache and len(self.pid_cache) >= 128:
                    self.pid_cache.pop(next(iter(self.pid_cache)))
                self.pid_cache[pid] = (name, created, now)
            return (pid, created), name
        except (psutil.Error, OSError):
            self.pid_cache.pop(pid, None)
            return None, None

    def get_process_name(self, pid):
        return self._resolve_process_identity(pid)[1]

    @staticmethod
    def _foreground_pid():
        hwnd = win32gui.GetForegroundWindow()
        if hwnd:
            return win32process.GetWindowThreadProcessId(hwnd)[1]
        return None

    def _determine_profile(self, name, is_vip):
        if name in SHELL_PROCESSES:
            return "🔋 Modo Silencioso (Desktop)"
        if is_vip or name in GAME_PATTERNS:
            return "🎮 Modo Jogo (Classificado)"
        if name in WORK_PATTERNS:
            return "💻 Modo Trabalho (Multitarefa)"
        return "💻 Modo Geral (Observado)"

    def _signal(self):
        self._wake.set()
        tid = self._native_thread_id
        if tid:
            ctypes.windll.user32.PostThreadMessageW(tid, WM_REFRESH, 0, 0)

    def _settings_changed(self):
        # The UI owns the preferences. Only the controller touches other processes.
        if self.running:
            with self._lock:
                self._refresh = True
            self._signal()
        elif self.current_foreground_pid and not self._stop.is_set():
            self._on_foreground_changed(self.current_foreground_pid, "", force=True)

    def set_priority_enabled(self, enabled):
        self._settings_changed()
        logger.info("foreground_priority_controller_updated enabled=%s", enabled)

    def set_hardware_boost_enabled(self, enabled):
        self._settings_changed()
        logger.info("foreground_hardware_boost_controller_updated enabled=%s", enabled)

    def _on_foreground_changed(self, pid, title="", *, force=False, refresh_graph=False):
        identity, name = self._resolve_process_identity(pid) if pid else (None, None)
        eligible = bool(name and name not in IGNORE_PROCESSES and name not in SHELL_PROCESSES)
        if not force and identity and identity == self.current_foreground_identity:
            if refresh_graph and self._panel_visible and eligible and not self.restricted:
                self.current_cluster = self.optimizer.graph.resolve_cluster(pid)
                self._publish_focus(name, pid, eligible)
            return
        self.optimizer.restore_cluster()
        self._priority_pid = self._hardware_boost_pid = None
        self.current_foreground_pid = pid
        self.current_foreground_identity = identity
        self.current_cluster = {pid} if pid else set()
        if eligible and self._panel_visible and not self.restricted:
            self.current_cluster = self.optimizer.graph.resolve_cluster(pid)

        hardware = bool(self.hardware_boost_enabled_callback()) and not self.restricted
        priority = bool(self.priority_enabled_callback()) and not self.restricted
        self.optimizer.set_hardware_boost_opt_in(hardware)
        if eligible and (priority or hardware) and not self._stop.is_set():
            # Resolve again after a potentially slow family lookup. Never change stale focus.
            if self.running and (self.restricted or self._foreground_pid() != pid):
                self.current_foreground_identity = None
                return
            if priority:
                self.optimizer.set_priority(pid, self.optimizer.BOOST_PRIORITY_CLASS, expected=identity)
            elif hardware:
                self.optimizer.apply_hardware_boost(pid, expected=identity)
            if self.optimizer.has_priority_snapshot(identity):
                self._priority_pid = pid
            if self.optimizer.has_hardware_snapshot(identity):
                self._hardware_boost_pid = pid

        self._publish_focus(name, pid, eligible)

    def _publish_focus(self, name, pid, eligible):
        count = len(self.current_cluster)
        status = []
        if self._priority_pid:
            status.append("prioridade")
        if self._hardware_boost_pid:
            status.append("hardware")
        if self.optimizer.has_pending_restore():
            self.auto_boost_status = "Restauração pendente • novos ajustes pausados"
        elif self._disk_busy:
            self.auto_boost_status = "Disco lento • ajustes e varreduras automáticas pausados"
        elif self._pressure:
            self.auto_boost_status = "Pressão de memória • ajustes e grafo pausados"
        elif status:
            self.auto_boost_status = "Ajustes no foco • " + " + ".join(status)
        else:
            self.auto_boost_status = f"Família observada • {count} processo(s)"

        is_vip = bool(eligible and self.get_fixed_list_callback and name in self.get_fixed_list_callback())
        profile = self._determine_profile(name, is_vip)
        if profile != self.current_profile:
            logger.info("foreground_profile_changed process=%s cluster_size=%s profile=%s vip=%s",
                        name, count, profile, is_vip)
            self.current_profile = profile
        if self.update_callback:
            self.update_callback(name or "Indisponível", pid, count)
        if self.stats_callback:
            self.stats_callback(self.power_plan, self.auto_boost_status, profile, self.auto_purge_status)

    def _monitor_loop(self):
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.SetWinEventHook.restype = wintypes.HANDLE
        user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        msg = wintypes.MSG()
        # Create the thread message queue before publishing the ID.
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._native_thread_id = ctypes.windll.kernel32.GetCurrentThreadId()

        @WinEventProcType
        def event_received(_hook, _event, _hwnd, _object, _child, _thread, _time):
            if not self._wake.is_set():
                self._signal()

        hook = user32.SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND,
                                      None, event_received, 0, 0, WINEVENT_OUTOFCONTEXT)
        if not hook:
            logger.warning("focus_hook_unavailable fallback=poll")
        try:
            while not self._stop.is_set():
                self._wake.clear()
                with self._lock:
                    force, clean, graph = self._refresh, self._cleanup_requested, self._refresh_graph
                    self._refresh = self._cleanup_requested = self._refresh_graph = False
                try:
                    self._prune(clean and self._pressure)
                    if self.optimizer.has_pending_restore():
                        force = True
                    self._on_foreground_changed(self._foreground_pid(), force=force, refresh_graph=graph)
                except Exception:
                    now = time.monotonic()
                    if now - self._last_error_log_time >= ERROR_LOG_COOLDOWN_SECONDS:
                        logger.exception("monitor_loop_error")
                        self._last_error_log_time = now
                if self._stop.is_set():
                    break
                if not hook:
                    self._wake.wait(1)
                    continue
                # Out-of-context callbacks execute on this thread during GetMessage.
                result = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if result <= 0:
                    break
                if msg.message != WM_REFRESH:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._native_thread_id = None
            if hook:
                user32.UnhookWinEvent(hook)
            self.optimizer.restore_cluster(final=True)
            self._priority_pid = self._hardware_boost_pid = None
            self.current_foreground_pid = self.current_foreground_identity = None
            self.current_cluster.clear()
            self.pid_cache.clear()
            self.optimizer.graph.clear()
            logger.info("monitor_stopped pending_restore=%s", self.optimizer.has_tracked_mutations())

    def start(self, update_callback=None, stats_callback=None, memory_callback=None):
        if self.running:
            return True
        if self.monitor_thread and self.monitor_thread.is_alive():
            return False
        self.update_callback = update_callback
        self.stats_callback = stats_callback
        self.memory_callback = memory_callback
        self._pressure = self._disk_busy = self._cleanup_requested = False
        self._refresh = self._refresh_graph = False
        self._stop.clear()
        self.running = True
        if not self.auto_purge_worker.start():
            self.running = False
            return False
        self.monitor_thread = threading.Thread(target=self._monitor_loop, name="focus-monitor", daemon=True)
        self.monitor_thread.start()
        logger.info("monitor_started event_hook_requested=true")
        return True

    def stop(self, *, wait=True):
        self.running = False
        self._stop.set()
        self._signal()
        self.auto_purge_worker.stop(wait=wait)
        if not wait:
            return
        if self.monitor_thread:
            self.monitor_thread.join(timeout=0.35)
            if self.monitor_thread.is_alive():
                logger.warning("monitor_stop_pending")
        else:
            self.optimizer.restore_cluster(final=True)
