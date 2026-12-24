"""Short-lived foreground family cache. Never walk a full process tree."""
import threading
import time

import psutil

CACHE_EXPIRATION_SECONDS = 15.0
MAX_CLUSTER_SIZE = 32
MAX_CACHE_ENTRIES = 96
MAX_PARENT_HOPS = 8
MAX_CHECKED_CHILDREN = 64
SYSTEM_PROCESSES = {"explorer.exe", "system", "svchost.exe", "services.exe", "csrss.exe", "wininit.exe", "lsass.exe", "smss.exe", "dwm.exe"}


class ProcessTreeGraph:
    def __init__(self):
        self.cache = {}
        self._lock = threading.Lock()

    def resolve_cluster(self, pid: int) -> set:
        """Observe the focused image and direct siblings. No descendants of unrelated images."""
        now = time.monotonic()
        try:
            process = psutil.Process(pid)
            created = process.create_time()
            with self._lock:
                cached = self.cache.get(pid)
                if cached and cached[0] == created and now - cached[2] < CACHE_EXPIRATION_SECONDS:
                    return set(cached[1])
            name = process.name().lower()
            if name in SYSTEM_PROCESSES:
                return {pid}
            root = process
            for _ in range(MAX_PARENT_HOPS):
                parent = root.parent()
                if not parent or parent.name().lower() != name or parent.pid == root.pid:
                    break
                root = parent
            cluster = {pid, root.pid}
            for child in root.children(recursive=False)[:MAX_CHECKED_CHILDREN]:
                if len(cluster) >= MAX_CLUSTER_SIZE:
                    break
                try:
                    if child.name().lower() == name:
                        cluster.add(child.pid)
                except (psutil.Error, OSError):
                    continue
        except (psutil.Error, OSError):
            with self._lock:
                self.cache.pop(pid, None)
            return {pid}
        with self._lock:
            if pid not in self.cache and len(self.cache) >= MAX_CACHE_ENTRIES:
                self.cache.pop(next(iter(self.cache)))
            self.cache[pid] = created, frozenset(cluster), now
        return cluster

    def prune(self, *, pressure=False):
        now = time.monotonic()
        with self._lock:
            before = len(self.cache)
            if pressure:
                self.cache.clear()
            else:
                for pid, (_, _, stamp) in list(self.cache.items()):
                    if now - stamp >= CACHE_EXPIRATION_SECONDS:
                        del self.cache[pid]
            return before - len(self.cache)

    def clear(self):
        self.prune(pressure=True)
