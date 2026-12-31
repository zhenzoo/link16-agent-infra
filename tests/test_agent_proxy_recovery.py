"""Local proxy recovery must be bounded, verified, and independent of a model."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import network_route as nr
import bridge_process
import wmux_session


class AgentProxyRecoveryTests(unittest.TestCase):
    EXPECTED = "http://127.0.0.1:7897"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.client = self.root / "CATVPN.exe"
        self.client.write_bytes(b"fixture")
        self.port = 7890
        self.rows = [
            {"ProcessId": 10, "Name": "CATVPN.exe", "ExecutablePath": str(self.client), "ListenPorts": []},
            {"ProcessId": 11, "ParentProcessId": 10, "Name": "CATVPNCore.exe", "CreationDate": "one",
             "ListenPorts": [7890, 8426]},
        ]

        def request(core, method="GET", payload=None):
            if method == "PATCH":
                self.port = payload["mixed-port"]
                return {}
            return {"mixed-port": self.port, "allow-lan": False}

        self.patches = [
            patch.object(nr, "os", SimpleNamespace(name="nt")),
            patch.object(bridge_process, "LOCK_DIR", self.root),
            patch.object(nr, "_proxy_processes", side_effect=lambda **kw: self.rows),
            patch.object(nr, "_core_config", side_effect=lambda row: {"url": "http://127.0.0.1:8426", "secret": "hidden"}
                         if row["Name"] == "CATVPNCore.exe" else None),
            patch.object(nr, "_core_request", side_effect=request),
            patch.object(nr, "_listening", side_effect=lambda url: url.endswith(":" + str(self.port))),
            patch.object(nr, "probe_route", side_effect=lambda *a, **k: nr.ProbeResult("proxy", True, 10, 200)),
            patch.object(nr, "_sync_system_proxy"),
            patch.object(wmux_session, "_windows_shutting_down", return_value=False),
            patch.object(nr.subprocess, "STARTUPINFO", create=True,
                         side_effect=lambda: SimpleNamespace(dwFlags=0, wShowWindow=0)),
            patch.object(nr.subprocess, "STARTF_USESHOWWINDOW", 1, create=True),
            patch.object(nr.subprocess, "Popen"),
            patch.object(nr.urllib.request, "getproxies_registry", return_value={}, create=True),
        ]
        mocks = [p.start() for p in self.patches]
        for p in self.patches:
            self.addCleanup(p.stop)
        self.query, self.request, self.probe, self.sync = mocks[2], mocks[4], mocks[6], mocks[7]
        self.shutdown, self.launch = mocks[8], mocks[11]
        self.listening = mocks[5]

    def test_socket_timeout_reports_live_vpn_port_without_trying_a_repair(self):
        self.rows[0]["ListenPorts"] = [11539]
        self.listening.side_effect = TimeoutError
        with self.assertRaises(nr.AgentProxyUnavailable) as failure:
            self.run_repair()
        message = failure.exception.user_message
        self.assertIn("当前 VPN 监听端口 **7890**", message)
        self.assertIn("手动把本地代理端口（Mixed Port）改成 **7897**", message)
        self.assertNotIn("11539", message)
        self.request.assert_not_called()
        self.sync.assert_not_called()
        self.launch.assert_not_called()
        self.assertFalse((self.root / "agent-proxy-recovery.json").exists())

    def test_inaccessible_proxy_core_still_reports_current_port_for_manual_fix(self):
        with patch.object(nr, "_core_config", return_value=None):
            with self.assertRaises(nr.AgentProxyUnavailable) as failure:
                self.run_repair()
        self.assertIn("当前 VPN 监听端口 **7890**", failure.exception.user_message)
        self.assertIn("改成 **7897**", failure.exception.user_message)
        self.request.assert_not_called()

    def test_ambiguous_live_ports_report_unknown_and_keep_configured_target(self):
        self.rows[1]["ListenPorts"] = [7890, 10808]
        self.listening.side_effect = TimeoutError
        with self.assertRaises(nr.AgentProxyUnavailable) as failure:
            nr.ensure_agent_proxy(apply=True, expected="http://127.0.0.1:18080")
        self.assertIn("当前 VPN 端口未能确认", failure.exception.user_message)
        self.assertIn("设为 **18080**", failure.exception.user_message)
        self.assertNotIn("7890", failure.exception.user_message)

    def run_repair(self, apply=True):
        return nr.ensure_agent_proxy(apply=apply, expected=self.EXPECTED)

    def saved(self):
        return json.loads((self.root / "agent-proxy-recovery.json").read_text(encoding="utf-8"))

    def test_kimi_never_requires_or_repairs_a_local_proxy(self):
        result = nr.ensure_agent_proxy(apply=True, expected=self.EXPECTED, runtime="kimi")
        self.assertEqual(result, {"status": "not_required", "runtime": "kimi"})
        self.listening.assert_not_called()
        self.query.assert_not_called()
        self.request.assert_not_called()
        self.sync.assert_not_called()
        self.launch.assert_not_called()
        self.assertFalse((self.root / "agent-proxy-recovery.json").exists())

    def test_kimi_bypass_is_stable_under_concurrent_proxy_outages(self):
        from concurrent.futures import ThreadPoolExecutor

        self.port = 0
        self.rows = []
        self.listening.side_effect = TimeoutError
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(
                lambda _: nr.ensure_agent_proxy(
                    apply=True, expected=self.EXPECTED, runtime="kimi"
                ),
                range(256),
            ))
        self.assertTrue(all(row == {"status": "not_required", "runtime": "kimi"} for row in results))
        self.listening.assert_not_called()
        self.query.assert_not_called()
        self.request.assert_not_called()
        self.sync.assert_not_called()
        self.launch.assert_not_called()

    def test_overseas_runtimes_keep_the_historical_port_repair_path(self):
        for runtime in ("claude", "codex", "agy"):
            with self.subTest(runtime=runtime):
                result = nr.ensure_agent_proxy(
                    apply=False, expected=self.EXPECTED, runtime=runtime
                )
                self.assertEqual(result["status"], "would_align")
                self.assertEqual(self.port, 7890)
        self.sync.assert_not_called()
        self.launch.assert_not_called()

    def test_dry_run_does_not_mutate_port_or_launch(self):
        self.assertEqual(self.run_repair(False)["status"], "would_align")
        self.assertEqual(self.port, 7890)
        self.assertFalse((self.root / "agent-proxy-recovery.json").exists())
        self.sync.assert_not_called()
        self.launch.assert_not_called()

    def test_verified_hot_port_repair_keeps_client_alive_and_secret_out_of_state(self):
        self.assertEqual(self.run_repair()["status"], "recovered")
        self.assertEqual(self.port, 7897)
        self.sync.assert_called_once_with(7890, 7897)
        self.launch.assert_not_called()
        self.assertEqual(self.saved()["client"], str(self.client))
        self.assertNotIn("hidden", json.dumps(self.saved()))

    def test_same_core_cannot_be_changed_repeatedly_even_after_success(self):
        self.run_repair()
        self.port = 7890
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "停止重复"):
            self.run_repair()
        self.assertEqual(self.port, 7890)

    def test_failed_exit_verification_rolls_back_once_and_stops(self):
        self.probe.side_effect = lambda url, route, proxy, **kw: nr.ProbeResult("proxy", proxy.endswith(":7890"), 10)
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "回退"):
            self.run_repair()
        self.assertEqual(self.port, 7890)
        self.sync.assert_not_called()
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "停止重复"):
            self.run_repair()

    def test_broken_exit_is_not_misdiagnosed_as_port_mismatch(self):
        self.probe.side_effect = lambda *a, **k: nr.ProbeResult("proxy", False, 10)
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "出口验证失败"):
            self.run_repair()
        self.assertEqual(self.port, 7890)
        self.assertFalse((self.root / "agent-proxy-recovery.json").exists())

    def test_absent_verified_client_launches_only_once_until_port_recovers(self):
        self.port = 7897
        self.rows[1]["ListenPorts"] = [7897, 8426]
        self.assertEqual(self.run_repair()["status"], "listening")
        self.port, self.rows = 0, []
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "发起一次启动"):
            self.run_repair()
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "停止自动启动"):
            self.run_repair()
        self.launch.assert_called_once()
        self.assertEqual(self.launch.call_args.args[0], [str(self.client)])
        self.assertEqual(self.launch.call_args.kwargs["startupinfo"].wShowWindow, 0)

    def test_unknown_or_multiple_cores_do_not_change_anything(self):
        self.query.side_effect = RuntimeError("inventory unavailable")
        with self.assertRaises(RuntimeError):
            self.run_repair()
        self.query.side_effect = lambda: self.rows
        self.rows.append({**self.rows[1], "ProcessId": 12})
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "无法唯一"):
            self.run_repair()
        self.assertEqual(self.port, 7890)
        self.launch.assert_not_called()

    def test_running_gui_without_core_is_not_restarted(self):
        self.rows = self.rows[:1]
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "无法唯一"):
            self.run_repair()
        self.launch.assert_not_called()

    def test_shutdown_does_not_change_port(self):
        self.shutdown.return_value = True
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "正在关机"):
            self.run_repair()
        self.assertEqual(self.port, 7890)

    def test_nonlocal_or_authenticated_proxy_is_not_rewritten(self):
        for proxy in ["http://corp.example:8080", "http://user:password@127.0.0.1:7897"]:
            self.assertEqual(nr.ensure_agent_proxy(apply=True, expected=proxy)["status"], "unmanaged")
        self.query.assert_not_called()

    def test_healthy_new_client_replaces_old_launch_target(self):
        self.port = 7897
        self.rows[1]["ListenPorts"] = [7897, 8426]
        self.run_repair()
        replacement = self.root / "clash-verge.exe"
        replacement.write_bytes(b"fixture")
        self.rows[0].update(Name="clash-verge.exe", ExecutablePath=str(replacement))
        with patch.object(nr.time, "time", return_value=self.saved()["observed_at"] + 301):
            self.run_repair()
        self.assertEqual(self.saved()["client"], str(replacement))
        self.rows = []
        with patch.object(nr.time, "time", return_value=self.saved()["observed_at"] + 301):
            self.run_repair()
        self.assertNotIn("client", self.saved())

    def test_healthy_socket_inventory_timeout_does_not_block_or_reuse_stale_client(self):
        self.port = 7897
        self.rows[1]["ListenPorts"] = [7897, 8426]
        self.run_repair()
        observed = self.saved()["observed_at"]
        self.query.side_effect = nr.subprocess.TimeoutExpired("inventory", 2)
        with patch.object(nr.time, "time", return_value=observed + 301):
            self.assertEqual(self.run_repair()["status"], "listening")
        self.assertNotIn("client", self.saved())
        self.query.assert_called_with(timeout=2)
        self.query.reset_mock()
        with patch.object(nr.time, "time", return_value=observed + 302):
            self.assertEqual(self.run_repair()["status"], "listening")
        self.query.assert_not_called()
        self.port, self.rows = 0, []
        self.query.side_effect = lambda **kw: self.rows
        with self.assertRaisesRegex(nr.AgentProxyUnavailable, "没有已验证"):
            self.run_repair()
        self.launch.assert_not_called()

    def test_registry_proxy_not_hidden_by_stale_terminal_environment(self):
        with patch.object(nr.urllib.request, "getproxies", return_value={"https": self.EXPECTED}), \
             patch.object(nr.urllib.request, "getproxies_registry", create=True,
                          return_value={"https": "http://127.0.0.1:7890"}):
            rows = nr.discover_proxy_candidates(self.EXPECTED, common_ports=())
        self.assertEqual([r.url for r in rows], [self.EXPECTED, "http://127.0.0.1:7890"])

    def test_diagnose_proxy_egress_distinguishes_ok_port_down_egress_down_and_unmanaged(self):
        self.assertEqual(nr.diagnose_proxy_egress("")["kind"], "unmanaged")
        self.assertTrue(nr.diagnose_proxy_egress("http://corp.example:8080")["ok"])

        self.port = 7890
        down = nr.diagnose_proxy_egress(self.EXPECTED)
        self.assertFalse(down["ok"])
        self.assertEqual(down["kind"], "port_down")
        self.assertIn("网络/代理故障", down["detail"])
        self.assertIn("127.0.0.1:7897", down["detail"])

        self.port = 7897
        self.probe.side_effect = lambda *a, **k: nr.ProbeResult(
            "proxy", False, 3000, error="TimeoutError: timed out"
        )
        egress = nr.diagnose_proxy_egress(self.EXPECTED)
        self.assertFalse(egress["ok"])
        self.assertEqual(egress["kind"], "egress_down")
        self.assertIn("网络/代理故障", egress["detail"])
        self.assertIn("上游 VPN 节点断流", egress["detail"])
        self.assertIn("TimeoutError", egress["detail"])

        self.probe.side_effect = lambda *a, **k: nr.ProbeResult("proxy", True, 120, status=204)
        healthy = nr.diagnose_proxy_egress(self.EXPECTED)
        self.assertTrue(healthy["ok"])
        self.assertEqual(healthy["kind"], "ok")


if __name__ == "__main__":
    unittest.main()
