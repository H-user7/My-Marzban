"""Run with: python -m unittest discover -s tests -p test_node_fanout.py -v

Load the real xray operations and core health check with fake nodes, without app startup, Xray or a database.
"""

from pathlib import Path
import runpy
import sys
from threading import Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SLOW = 0.5


class NodeAPIError(Exception):
    pass


class XrayError(Exception):
    pass


class FakeNode:
    def __init__(self, address, connected=True, started=True, slow=False, started_error=False, stats_error=False):
        self.address = address
        self._connected, self._started = connected, started
        self.slow, self.started_error, self.stats_error = slow, started_error, stats_error
        self.api = Mock()
        if stats_error:
            self.api.get_sys_stats.side_effect = XrayError("stats down")

    @property
    def connected(self):
        if self.slow:
            time.sleep(SLOW)  # a node that answers its HTTP ping slowly
        return self._connected

    @property
    def started(self):
        if self.started_error:
            raise NodeAPIError("node went away")
        return self._started


class NodeFanoutTests(unittest.TestCase):
    def setUp(self):
        self.threads = []

        def threaded_function(func):
            def wrapper(*args, **kwargs):
                t = Thread(target=func, args=args, kwargs=kwargs, daemon=True)
                self.threads.append(t)
                t.start()
            return wrapper

        self.nodes = {
            1: FakeNode("good"),
            2: FakeNode("slow", slow=True),
            3: FakeNode("broken", started_error=True),
            4: FakeNode("stopped", started=False),
            5: FakeNode("down", connected=False),
            6: FakeNode("stats", stats_error=True),
        }
        self.xray = SimpleNamespace(
            api=Mock(), nodes=self.nodes,
            config=SimpleNamespace(inbounds_by_tag={"vless": {}, "vmess": {}}, include_db_users=Mock(return_value="cfg")),
            core=SimpleNamespace(started=True, restart=Mock()),
            exc=SimpleNamespace(EmailNotFoundError=KeyError, EmailExistsError=KeyError, ConnectionError=ConnectionError),
            operations=SimpleNamespace(restart_node=Mock(), connect_node=Mock()),
        )
        self.logger = Mock()
        self.modules = {
            "app": SimpleNamespace(logger=self.logger, xray=self.xray, app=Mock(), scheduler=Mock()),
            "app.db": SimpleNamespace(GetDB=Mock(), crud=Mock()),
            "app.models.node": SimpleNamespace(NodeStatus=Mock()),
            "app.models.user": SimpleNamespace(UserResponse=Mock()),
            "app.utils.concurrency": SimpleNamespace(threaded_function=threaded_function),
            "app.xray.node": SimpleNamespace(XRayNode=Mock(), NodeAPIError=NodeAPIError),
            "xray_api": SimpleNamespace(XRay=Mock(), exc=SimpleNamespace(XrayError=XrayError)),
            "xray_api.types.account": SimpleNamespace(Account=Mock(), XTLSFlows=Mock()),
            "config": SimpleNamespace(JOB_CORE_HEALTH_CHECK_INTERVAL=10),
        }

    def load(self, path):
        with patch.dict(sys.modules, self.modules):
            return runpy.run_path(str(ROOT / path))

    def test_user_change_does_not_wait_on_nodes_and_skips_bad_ones(self):
        ops = self.load("app/xray/operations.py")

        start = time.monotonic()
        ops["remove_user"](SimpleNamespace(id=7, username="alice"))
        self.assertLess(time.monotonic() - start, SLOW / 2, "caller waited on a node check")

        self.drain(ops)
        calls = lambda api: sorted(c.kwargs["tag"] for c in api.remove_inbound_user.call_args_list)
        self.assertEqual(calls(self.xray.api), ["vless", "vmess"])
        self.assertEqual(calls(self.nodes[1].api), ["vless", "vmess"])
        self.assertEqual(calls(self.nodes[2].api), ["vless", "vmess"])
        for n in (3, 4, 5):
            self.nodes[n].api.remove_inbound_user.assert_not_called()
        self.assertEqual(self.logger.warning.call_count, 2)  # broken node, once per inbound

    def drain(self, ops):
        for executor in ops["_core_executors"].values():
            executor.shutdown(wait=True)

    def test_burst_of_changes_is_capped_per_node(self):
        busy = {"now": 0, "max": 0}
        lock = __import__("threading").Lock()

        class CountingNode(FakeNode):
            @property
            def connected(self):
                with lock:
                    busy["now"] += 1
                    busy["max"] = max(busy["max"], busy["now"])
                time.sleep(0.02)
                with lock:
                    busy["now"] -= 1
                return True

        self.xray.nodes = {1: CountingNode("busy")}
        ops = self.load("app/xray/operations.py")
        for i in range(50):
            ops["remove_user"](SimpleNamespace(id=i, username=f"u{i}"))
        self.drain(ops)

        self.assertEqual(self.xray.nodes[1].api.remove_inbound_user.call_count, 100)  # 50 users x 2 inbounds
        self.assertLessEqual(busy["max"], 4)

    def test_health_check_runs_nodes_in_parallel_and_builds_config_once(self):
        for node in self.nodes.values():
            node.slow = True
        job = self.load("app/jobs/0_xray_core.py")

        start = time.monotonic()
        job["core_health_check"]()
        self.assertLess(time.monotonic() - start, SLOW * 2, "nodes were checked one by one")

        restarted = sorted(c.args[0] for c in self.xray.operations.restart_node.call_args_list)
        connected = [c.args[0] for c in self.xray.operations.connect_node.call_args_list]
        self.assertEqual(restarted, [3, 4, 6])
        self.assertEqual(connected, [5])
        self.xray.config.include_db_users.assert_called_once()

    def test_healthy_nodes_build_no_config(self):
        self.xray.nodes = {1: FakeNode("good")}
        self.load("app/jobs/0_xray_core.py")["core_health_check"]()
        self.xray.config.include_db_users.assert_not_called()
        self.xray.operations.restart_node.assert_not_called()


if __name__ == "__main__":
    unittest.main()
