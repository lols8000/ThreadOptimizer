import ctypes
from ctypes import wintypes
import os
import platform
import subprocess
import threading
import time
import psutil
import win32process

from core.observability import get_logger
from core.process_graph import ProcessTreeGraph

# Win32 Constants
PROCESS_SET_INFORMATION = 0x0200
PROCESS_QUERY_INFORMATION = 0x0400
ProcessMemoryPriority = 0
ProcessPowerThrottling = 4
MEMORY_PRIORITY_NORMAL = 5
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1

# Processos críticos do Windows e do Shell que nunca devem sofrer mutação de prioridade ou afinidade
SYSTEM_EXCLUDE = {
    'conhost.exe', 'system', 'smss.exe', 'csrss.exe', 'wininit.exe', 'services.exe',
    'lsass.exe', 'svchost.exe', 'dwm.exe', 'explorer.exe', 'fontdrvhost.exe',
    'shellexperiencehost.exe', 'searchhost.exe', 'searchapp.exe', 'shellhost.exe',
    'applicationframehost.exe', 'startmenuexperiencehost.exe', 'textinputhost.exe',
    'lockapp.exe', 'taskmgr.exe', 'audiodg.exe', 'sihost.exe', 'ctfmon.exe'
}

PRIORITY_RANK = {
    0x00000040: 0,  # IDLE_PRIORITY_CLASS
    0x00004000: 1,  # BELOW_NORMAL_PRIORITY_CLASS
    0x00000020: 2,  # NORMAL_PRIORITY_CLASS
    0x00008000: 3,  # ABOVE_NORMAL_PRIORITY_CLASS
    0x00000080: 4,  # HIGH_PRIORITY_CLASS
    0x00000100: 5,  # REALTIME_PRIORITY_CLASS
}

MAX_RESTORE_ATTEMPTS = 3
LOG_COOLDOWN_SECONDS = 30.0

logger = get_logger("optimizer")


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


class MEMORY_PRIORITY_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("MemoryPriority", wintypes.ULONG),
    ]


class ThreadOptimizer:
    def __init__(self):
        self.logical_cores = psutil.cpu_count(logical=True) or 1
        self.physical_cores = psutil.cpu_count(logical=False) or 1
        self.cpu_name = platform.processor() or "Processador Windows"
        self.all_core_indices = list(range(self.logical_cores))
        logger.info(
            "optimizer_initializing cpu=%s logical_cores=%s physical_cores=%s",
            self.cpu_name,
            self.logical_cores,
            self.physical_cores,
        )

        self.BOOST_PRIORITY_CLASS = win32process.ABOVE_NORMAL_PRIORITY_CLASS
        self.NORMAL_PRIORITY_CLASS = win32process.NORMAL_PRIORITY_CLASS
        self.BELOW_NORMAL_PRIORITY_CLASS = win32process.BELOW_NORMAL_PRIORITY_CLASS
        self.HIGH_PRIORITY_CLASS = getattr(win32process, "HIGH_PRIORITY_CLASS", 0x00000080)
        self.REALTIME_PRIORITY_CLASS = getattr(win32process, "REALTIME_PRIORITY_CLASS", 0x00000100)

        # Grafo de processos em memória RAM com proteção de concorrência
        self.graph = ProcessTreeGraph()
        self.current_boosted_cluster = set()
        self._original_priorities = {}
        self._hardware = {}
        self._restore_failures = {}
        self._lock = threading.RLock()
        self.hardware_boost_opt_in = False
        logger.info("optimizer_initialized system_settings=unchanged")

    def get_cpu_info(self):
        return {"name": self.cpu_name, "logical_cores": self.logical_cores, "physical_cores": self.physical_cores}

    def has_tracked_mutations(self, pid=None):
        with self._lock:
            return any(pid is None or k[0] == pid for k in self._original_priorities.keys() | self._hardware.keys())

    def has_priority_snapshot(self, identity):
        with self._lock:
            return identity in self._original_priorities

    def has_hardware_snapshot(self, identity):
        with self._lock:
            return identity in self._hardware

    def has_pending_restore(self):
        with self._lock:
            return bool(self._restore_failures)

    def get_optimization_preview(self):
        with self._lock:
            return {
                "priority_opt_in_preview": "Eleva o foco elegível para acima do normal, preservando prioridades superiores.",
                "hardware_boost_preview": (
                    "Quando permitido, amplia a afinidade, habilita o ajuste dinâmico, "
                    "desativa EcoQoS e normaliza a prioridade de memória no foco."
                ),
                "rollback_guarantee": (
                    "Registra valores anteriores. Tenta restaurá-los na troca de foco, na pressão de memória, "
                    "ao desmarcar ou sair. Falhas bloqueiam novos ajustes."
                ),
                "active_boosted_pids": sorted(self.current_boosted_cluster),
                "tracked_priority_snapshots": len(self._original_priorities),
                "tracked_hardware_snapshots": len(self._hardware),
                "tracked_snapshots": len(self._original_priorities.keys() | self._hardware.keys()),
                "pending_restore_retries": len(self._restore_failures),
                "hardware_boost_opt_in": self.hardware_boost_opt_in,
            }

    def set_hardware_boost_opt_in(self, enabled):
        with self._lock:
            if self.hardware_boost_opt_in and not enabled:
                self.restore_all_hardware_boosts()
            self.hardware_boost_opt_in = bool(enabled)

    def _target(self, pid, expected):
        if pid == os.getpid():
            return None
        try:
            proc = psutil.Process(pid)
            identity = pid, proc.create_time()
            if expected and identity != expected:
                return None
            name = (proc.name() or "").lower()
            if not name or name in SYSTEM_EXCLUDE:
                return None
            for previous in list(self._restore_failures):
                if self._restore_failures[previous] < MAX_RESTORE_ATTEMPTS:
                    self._restore(previous)
            if self._restore_failures or any(
                key != identity for key in self._original_priorities.keys() | self._hardware.keys()
            ):
                return None
            return proc, identity
        except (psutil.Error, OSError):
            return None

    def apply_hardware_boost(self, pid, *, expected=None):
        with self._lock:
            if not self.hardware_boost_opt_in:
                return False
            target = self._target(pid, expected)
            return bool(target and self._apply_hardware_boost(*target))

    def _apply_hardware_boost(self, proc, identity):
        if not self.hardware_boost_opt_in or identity in self._hardware:
            return False
        saved = {}
        try:
            affinity = proc.cpu_affinity()
            if affinity and len(affinity) < self.logical_cores:
                proc.cpu_affinity(self.all_core_indices)
                saved["affinity"] = list(affinity)
        except (psutil.Error, OSError, ValueError):
            pass
        self._native_settings(proc, saved, restore=False)
        if saved:
            self._hardware[identity] = saved
            self.current_boosted_cluster.add(identity[0])
        return bool(saved)

    @staticmethod
    def _native_settings(proc, saved, *, restore):
        """Mutate only settings whose original value was read. Keep failed restores pending."""
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(PROCESS_SET_INFORMATION | PROCESS_QUERY_INFORMATION, False, proc.pid)
        if not handle:
            return
        try:
            # The handle pins the process, so the verified PID cannot be recycled under us.
            if not proc.is_running():
                return
            h = wintypes.HANDLE(handle)
            if restore:
                if "boost" in saved and kernel.SetProcessPriorityBoost(h, saved["boost"]):
                    del saved["boost"]
                for key, kind in (("eco", ProcessPowerThrottling), ("mem", ProcessMemoryPriority)):
                    if key in saved:
                        old = saved[key]
                        if kernel.SetProcessInformation(h, kind, ctypes.byref(old), ctypes.sizeof(old)):
                            del saved[key]
                return

            disabled = wintypes.BOOL()
            if kernel.GetProcessPriorityBoost(h, ctypes.byref(disabled)) and disabled.value:
                if kernel.SetProcessPriorityBoost(h, False):
                    saved["boost"] = True

            old = PROCESS_POWER_THROTTLING_STATE(Version=PROCESS_POWER_THROTTLING_CURRENT_VERSION)
            if kernel.GetProcessInformation(h, ProcessPowerThrottling, ctypes.byref(old), ctypes.sizeof(old)):
                bit = PROCESS_POWER_THROTTLING_EXECUTION_SPEED
                if old.StateMask & bit:
                    target = PROCESS_POWER_THROTTLING_STATE(old.Version, old.ControlMask | bit, old.StateMask & ~bit)
                    if kernel.SetProcessInformation(h, ProcessPowerThrottling, ctypes.byref(target), ctypes.sizeof(target)):
                        saved["eco"] = old

            memory = MEMORY_PRIORITY_INFORMATION()
            if kernel.GetProcessInformation(h, ProcessMemoryPriority, ctypes.byref(memory), ctypes.sizeof(memory)):
                if 0 < memory.MemoryPriority < MEMORY_PRIORITY_NORMAL:
                    normal = MEMORY_PRIORITY_INFORMATION(MEMORY_PRIORITY_NORMAL)
                    if kernel.SetProcessInformation(h, ProcessMemoryPriority, ctypes.byref(normal), ctypes.sizeof(normal)):
                        saved["mem"] = memory
        except (OSError, psutil.Error, AttributeError) as exc:
            logger.warning("hardware_setting_unavailable error=%s", type(exc).__name__)
        finally:
            kernel.CloseHandle(handle)

    def _forget(self, identity):
        self._original_priorities.pop(identity, None)
        self._hardware.pop(identity, None)
        self._restore_failures.pop(identity, None)
        self.current_boosted_cluster.discard(identity[0])

    def _restore(self, identity, *, hardware_only=False, final=False):
        pid, created = identity
        attempts = self._restore_failures.get(identity, 0)
        try:
            process = psutil.Process(pid)
            if process.create_time() != created:
                self._forget(identity)
                return True
            if attempts >= MAX_RESTORE_ATTEMPTS and not final:
                # Retain the original state for shutdown, while still detecting PID reuse.
                return False
            if not hardware_only and identity in self._original_priorities:
                try:
                    if process.nice() == self.BOOST_PRIORITY_CLASS:
                        process.nice(self._original_priorities[identity])
                    del self._original_priorities[identity]
                except (psutil.AccessDenied, OSError):
                    pass
            saved = self._hardware.get(identity)
            if saved:
                if "affinity" in saved:
                    try:
                        process.cpu_affinity(saved["affinity"])
                        del saved["affinity"]
                    except (psutil.AccessDenied, OSError, ValueError):
                        pass
                if saved.keys() - {"affinity"}:
                    self._native_settings(process, saved, restore=True)
                if not saved:
                    del self._hardware[identity]
        except psutil.NoSuchProcess:
            self._forget(identity)
            return True
        except (psutil.Error, OSError):
            pass
        if identity not in self._hardware and identity not in self._original_priorities:
            self._forget(identity)
            return True
        if hardware_only and identity not in self._hardware:
            return True
        if attempts >= MAX_RESTORE_ATTEMPTS and not final:
            return False
        self._restore_failures[identity] = attempts + 1
        logger.warning("focus_restore_pending pid=%d attempts=%d final=%s", pid, attempts + 1, final)
        return False

    def restore_hardware_boost(self, pid):
        with self._lock:
            return all(self._restore(k, hardware_only=True) for k in list(self._hardware) if k[0] == pid)

    def restore_all_hardware_boosts(self):
        with self._lock:
            for identity in list(self._hardware):
                self._restore(identity, hardware_only=True)

    def set_priority(self, pid, priority_class, *, expected=None):
        with self._lock:
            if priority_class == self.NORMAL_PRIORITY_CLASS:
                keys = self._original_priorities.keys() | self._hardware.keys()
                return all(self._restore(k) for k in keys if k[0] == pid)
            if priority_class != self.BOOST_PRIORITY_CLASS:
                return False
            target = self._target(pid, expected)
            if not target:
                return False
            proc, identity = target
            try:
                original = proc.nice()
                if PRIORITY_RANK.get(original, 6) > PRIORITY_RANK[self.BOOST_PRIORITY_CLASS]:
                    return False
                if original != self.BOOST_PRIORITY_CLASS:
                    proc.nice(self.BOOST_PRIORITY_CLASS)
                    self._original_priorities.setdefault(identity, original)
                    self.current_boosted_cluster.add(pid)
                self._apply_hardware_boost(proc, identity)
                return True
            except (psutil.Error, OSError):
                return False

    def restore_cluster(self, *, final=False):
        with self._lock:
            for identity in self._original_priorities.keys() | self._hardware.keys():
                self._restore(identity, final=final)

    def restore_timer_resolution(self):
        """Deprecated safety guard; timer resolution is never changed by this app."""
        logger.warning("system_mutation_rejected setting=timer_resolution")
        return False

    def isolate_self(self):
        """Compatibility no-op: the monitor must not change its own scheduling."""
        return False

    def enable_privilege(self, privilege_name="SeProfileSingleProcessPrivilege"):
        """Deprecated: the monitor no longer requests process privileges."""
        logger.warning("privilege_request_rejected privilege=%s", privilege_name)
        return False

    def clean_standby_cache(self):
        """Deprecated destructive action; retained only as a safe compatibility API."""
        logger.warning("system_mutation_rejected setting=standby_memory_purge")
        return False

    def boost_gpu_priority(self, pid, high=True):
        """Deprecated: I/O priority is not modified by this application."""
        logger.warning("process_mutation_rejected operation=io_priority pid=%s", pid)
        return False

    def boost_cluster(self, pids: set):
        """Legacy-safe API: never boost a process family; caller must opt in separately."""
        logger.warning("cluster_boost_rejected requested_count=%s reason=process_family_mutation_disabled", len(pids))
        self.restore_cluster()

    def get_current_power_plan(self):
        """Read-only query of the active Windows power scheme GUID."""
        try:
            output = subprocess.check_output(
                ["powercfg", "/GETACTIVESCHEME"],
                stderr=subprocess.DEVNULL,
                timeout=2.0,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            ).decode("utf-8", errors="ignore")
            parts = output.split()
            if len(parts) >= 4:
                return parts[3]
        except Exception:
            pass
        return None

    def set_high_performance_plan(self):
        """Compatibility no-op; power plans are never changed automatically."""
        return False

    def restore_power_plan(self):
        """Compatibility no-op; no system-wide power plan was changed."""
        return False
