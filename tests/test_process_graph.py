import unittest
from unittest.mock import patch

from core.process_graph import MAX_CLUSTER_SIZE, ProcessTreeGraph


class FakeProcess:
    def __init__(self, pid, name, children=(), parent=None):
        self.pid = pid
        self._name = name
        self._children = list(children)
        self._parent = parent

    def name(self):
        return self._name

    def create_time(self):
        return float(self.pid)

    def parent(self):
        return self._parent

    def children(self, recursive=False):
        return self._children


class ProcessGraphTests(unittest.TestCase):
    def test_explorer_is_never_expanded(self):
        root = FakeProcess(1, "explorer.exe", [FakeProcess(2, "chrome.exe")])
        with patch("core.process_graph.psutil.Process", lambda _pid: root):
            self.assertEqual(ProcessTreeGraph().resolve_cluster(1), {1})

    def test_family_contains_only_same_executable_and_is_bounded(self):
        children = [FakeProcess(pid, "app.exe") for pid in range(2, 60)]
        children.insert(0, FakeProcess(99, "renderer.exe"))
        root = FakeProcess(1, "app.exe", children)
        process = lambda pid: root if pid == 1 else FakeProcess(pid, "app.exe")
        with patch("core.process_graph.psutil.Process", process), \
                patch("core.process_graph.psutil.pid_exists", return_value=True):
            result = ProcessTreeGraph().resolve_cluster(1)
        self.assertNotIn(99, result)
        self.assertLessEqual(len(result), MAX_CLUSTER_SIZE)


if __name__ == "__main__":
    unittest.main()
