import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))
sys.path.insert(0, str(ROOT / "feishu" / "hooks"))

import agy_auto_continue  # noqa: E402
import agy_events  # noqa: E402
import bridge_activity  # noqa: E402
import bridge_inbox  # noqa: E402
import feishu_bridge  # noqa: E402
import turn_delivery_guard  # noqa: E402


REAL_1144_TLS_ERR = (
    'API error (attempt 4): request failed: '
    'Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": '
    'net/http: TLS handshake timeout'
)
REAL_1144_EOF_ERR = (
    'API error (attempt 8): request failed: '
    'Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF'
)
REAL_ELIGIBILITY_EOF_ERR = (
    'Eligibility check failed: Get "https://www.googleapis.com/oauth2/v2/userinfo": EOF'
)


class AgyErrorClassificationTests(unittest.TestCase):
    def test_transient_network_errors_are_recoverable(self):
        samples = [
            REAL_1144_TLS_ERR,
            REAL_1144_EOF_ERR,
            "⚠ There was a network issue connecting to the server, please try again.",
            "503 Service Unavailable from upstream gateway",
            "read tcp 127.0.0.1:1234: connection reset by peer",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                info = agy_events.classify_error(sample)
                self.assertEqual(info["kind"], "transient_network")
                self.assertTrue(info["recoverable"])

    def test_hard_errors_are_never_auto_retried(self):
        samples = [
            REAL_ELIGIBILITY_EOF_ERR,
            "401 Unauthorized: OAuth token expired",
            "403 Forbidden: permission denied on resource",
            "Not logged in to Antigravity CLI, please Sign in with Google",
            "429 Too Many Requests: RESOURCE_EXHAUSTED quota exceeded",
            "invalid_prompt: policy violation detected",
            "panic: runtime error: invalid memory address",
            "FAILED_PRECONDITION (code 400): User location is not supported for the API use",
            "404 NOT_FOUND: Requested entity was not found",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                info = agy_events.classify_error(sample)
                self.assertEqual(info["kind"], "hard_error")
                self.assertFalse(info["recoverable"])

        geo_info = agy_events.classify_error(
            "FAILED_PRECONDITION (code 400): User location is not supported for the API use"
        )
        self.assertEqual(geo_info["code"], "region_or_precondition")
        self.assertIn("400 FAILED_PRECONDITION", geo_info["summary"])

        nf_info = agy_events.classify_error("404 NOT_FOUND: Requested entity was not found")
        self.assertEqual(nf_info["code"], "model_or_endpoint_not_found")
        self.assertIn("404 NOT_FOUND", nf_info["summary"])

    def test_unknown_or_empty_error_fails_closed_and_never_leaks_raw_text(self):
        self.assertFalse(agy_events.classify_error("")["recoverable"])
        self.assertFalse(agy_events.classify_error("some mysterious local error")["recoverable"])
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "transcript.jsonl"
            tp.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "hi"},
                    {"step_index": 1, "type": "ERROR_MESSAGE", "status": "DONE",
                     "error": REAL_1144_EOF_ERR + " bearer=SUPER_SECRET_TOKEN"},
                ]) + "\n",
                encoding="utf-8",
            )
            _step, rec = agy_events.build_answer_record(
                tp,
                conversation_id="conv-priv",
                termination_reason="ERROR",
                retry_summary="上游流式接口瞬时断连（EOF/超时）；已自动原位续跑 2/2 次仍未恢复",
            )
            self.assertEqual(rec["error_kind"], "transient_network")
            self.assertTrue(rec["recoverable_network"])
            self.assertNotIn("SUPER_SECRET_TOKEN", rec["text"])
            self.assertNotIn("daily-cloudcode-pa", rec["text"])
            self.assertIn("已自动原位续跑 2/2 次仍未恢复", rec["text"])


class AgyAutoContinueStateMachineTests(unittest.TestCase):
    def test_bounded_retry_budget_backoff_dedup_and_exhaustion(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            route = {"kind": "a2a", "peer": "tb26-baseball", "dest": "oc_grp", "mid": "om_req_1"}

            d1 = agy_auto_continue.on_transient_error(
                sd, "bot4", conversation_id="cid-1", user_step=10,
                route=route, turn_key="tk-1", error_code="stream_transport_eof",
                error_summary="上游流式接口瞬时断连", now=1000.0,
            )
            self.assertEqual(d1["action"], "retry")
            self.assertEqual(d1["attempt"], 1)
            self.assertEqual(d1["delay_sec"], 5.0)
            self.assertTrue(agy_auto_continue.has_active_retry(sd, "bot4", now=1003.0))

            # Duplicate Stop on same user_step must not consume attempt 2.
            dup = agy_auto_continue.on_transient_error(
                sd, "bot4", conversation_id="cid-1", user_step=10,
                route=route, turn_key="tk-1", now=1001.0,
            )
            self.assertEqual(dup["action"], "duplicate")
            self.assertEqual(dup["attempt"], 1)

            # Not due before 1005.0, due at 1005.0.
            self.assertIsNone(agy_auto_continue.peek_due_retry(sd, "bot4", now=1004.9))
            due1 = agy_auto_continue.claim_due_retry(sd, "bot4", now=1005.0)
            self.assertEqual(due1["kind"], "due")
            self.assertEqual(due1["attempts"], 1)

            # Bare `继续` restores pinned A2A route.
            restored = agy_auto_continue.on_new_user_turn(
                sd, "bot4", conversation_id="cid-1", prompt="继续", has_explicit_route=False, now=1006.0,
            )
            self.assertEqual(restored, route)

            # Second transient error -> attempt 2 with 15s backoff.
            d2 = agy_auto_continue.on_transient_error(
                sd, "bot4", conversation_id="cid-1", user_step=12,
                route=route, turn_key="tk-2", error_code="tls_handshake_timeout",
                error_summary="上游连接 TLS 握手超时", now=1020.0,
            )
            self.assertEqual(d2["action"], "retry")
            self.assertEqual(d2["attempt"], 2)
            self.assertEqual(d2["delay_sec"], 15.0)

            due2 = agy_auto_continue.claim_due_retry(sd, "bot4", now=1035.0)
            self.assertEqual(due2["kind"], "due")
            self.assertEqual(due2["attempts"], 2)

            # Third transient error -> exhausted!
            d3 = agy_auto_continue.on_transient_error(
                sd, "bot4", conversation_id="cid-1", user_step=14,
                route=route, turn_key="tk-3", error_code="stream_transport_eof",
                error_summary="上游流式接口瞬时断连", now=1050.0,
            )
            self.assertEqual(d3["action"], "exhausted")
            self.assertEqual(d3["attempts"], 2)
            self.assertEqual(d3["route"], route)
            self.assertIsNone(agy_auto_continue.read_state(sd, "bot4"))

            audit_lines = [
                json.loads(ln)
                for ln in agy_auto_continue.audit_path(sd, "bot4").read_text(encoding="utf-8").splitlines()
            ]
            events = [row["event"] for row in audit_lines]
            self.assertIn("scheduled", events)
            self.assertIn("dispatched", events)
            self.assertIn("claimed_auto_continue", events)
            self.assertIn("exhausted", events)

    def test_manual_continue_during_backoff_cancels_auto_inject_and_preserves_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            route = {"kind": "a2a", "peer": "tb26-baseball", "mid": "om_manual"}
            agy_auto_continue.on_transient_error(
                sd, "bot4", conversation_id="cid-m", user_step=5, route=route, now=2000.0,
            )
            restored = agy_auto_continue.on_new_user_turn(
                sd, "bot4", conversation_id="cid-m", prompt="继续", has_explicit_route=False, now=2002.0,
            )
            self.assertEqual(restored, route)
            # Timer must NOT fire a duplicate `继续`.
            self.assertIsNone(agy_auto_continue.claim_due_retry(sd, "bot4", now=2010.0))

    def test_clear_command_and_new_turn_reset_retry_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            agy_auto_continue.on_transient_error(
                sd, "bot4", conversation_id="cid-c", user_step=1, route={"kind": "p2a"}, now=3000.0,
            )
            self.assertTrue(agy_auto_continue.clear(sd, "bot4", reason="/stop"))
            self.assertIsNone(agy_auto_continue.read_state(sd, "bot4"))

            agy_auto_continue.on_transient_error(
                sd, "bot4", conversation_id="cid-c", user_step=2, route={"kind": "p2a"}, now=3010.0,
            )
            self.assertIsNone(
                agy_auto_continue.on_new_user_turn(
                    sd, "bot4", conversation_id="cid-c", prompt="帮我改另一个文件", now=3012.0,
                )
            )
            self.assertIsNone(agy_auto_continue.read_state(sd, "bot4"))


class AgyHookEndToEndAutoContinueTests(unittest.TestCase):
    def _run_hook(self, state_dir: Path, payload: dict, *, bot: str = "bot4") -> dict:
        script = ROOT / "feishu" / "hooks" / "bridge_agy_hook.py"
        env = os.environ.copy()
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        env["FEISHU_BRIDGE_SESSION"] = bot
        env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(state_dir)
        env["LINK16_WORK_LINE"] = "off"
        done = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def _read_outbox(self, state_dir: Path, bot: str = "bot4") -> list[dict]:
        p = state_dir / f"bridge-outbox-{bot}.jsonl"
        if not p.is_file():
            return []
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_hook_suppresses_transient_error_keeps_route_and_resumes_to_a2a_peer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sd = root / "state"
            sd.mkdir()
            tp = root / "transcript.jsonl"
            agy_auto_continue.touch_bridge_capability(sd, "bot4")

            # Turn 1: A2A request arrives -> hits real 11:44 EOF error.
            rows = [
                {"step_index": 10, "type": "USER_INPUT", "status": "DONE",
                 "content": "<USER_REQUEST>\n检查文件 [飞书 from=tb26-baseball to=bot4 via=群 · route=a2a dest=oc_g at=ou_p peer=tb26-baseball mid=om_t1]\n</USER_REQUEST>"},
                {"step_index": 11, "type": "ERROR_MESSAGE", "status": "DONE", "error": REAL_1144_EOF_ERR},
            ]
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

            self._run_hook(sd, {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "cid-live",
                "transcriptPath": str(tp),
                "lastUserInput": "检查文件 [飞书 from=tb26-baseball to=bot4 via=群 · route=a2a dest=oc_g at=ou_p peer=tb26-baseball mid=om_t1]",
            })
            out = self._run_hook(sd, {
                "hookEventName": "Stop",
                "conversationId": "cid-live",
                "transcriptPath": str(tp),
                "terminationReason": "ERROR",
            })
            self.assertEqual(out, {"decision": "stop"})
            # Premature error answer suppressed; retry scheduled; activity accurately idle!
            self.assertEqual(self._read_outbox(sd), [])
            st = agy_auto_continue.read_state(sd, "bot4")
            self.assertIsNotNone(st)
            self.assertEqual(st["attempts"], 1)
            self.assertEqual(st["route"]["peer"], "tb26-baseball")
            act = bridge_activity.read_activity(sd, {"name": "bot4", "agent": "agy"})
            self.assertEqual(act["state"], "idle")

            # Bridge dispatches `继续` -> PreInvocation restores A2A route -> Turn finishes cleanly!
            due = agy_auto_continue.claim_due_retry(sd, "bot4", now=time.time() + 10.0)
            self.assertEqual(due["kind"], "due")
            rows.extend([
                {"step_index": 12, "type": "USER_INPUT", "status": "DONE",
                 "content": "<USER_REQUEST>\n继续\n</USER_REQUEST>"},
                {"step_index": 13, "type": "PLANNER_RESPONSE", "status": "DONE",
                 "content": "已完成文件检查，结果通过。"},
            ])
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

            self._run_hook(sd, {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "cid-live",
                "transcriptPath": str(tp),
                "lastUserInput": "继续",
            })
            self._run_hook(sd, {
                "hookEventName": "Stop",
                "conversationId": "cid-live",
                "transcriptPath": str(tp),
                "terminationReason": "NO_TOOL_CALL",
            })
            outbox = self._read_outbox(sd)
            self.assertEqual(len(outbox), 1)
            self.assertEqual(outbox[0]["route"]["kind"], "a2a")
            self.assertEqual(outbox[0]["route"]["peer"], "tb26-baseball")
            self.assertIn("已完成文件检查", outbox[0]["text"])
            self.assertIsNone(agy_auto_continue.read_state(sd, "bot4"))

    def test_hook_emits_exhausted_notice_to_original_a2a_route_after_two_retries(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sd = root / "state"
            sd.mkdir()
            tp = root / "transcript.jsonl"
            agy_auto_continue.touch_bridge_capability(sd, "bot4")

            rows = [
                {"step_index": 20, "type": "USER_INPUT", "status": "DONE",
                 "content": "<USER_REQUEST>\n检查 [飞书 from=tb26-baseball to=bot4 via=群 · route=a2a dest=oc_g at=ou_p peer=tb26-baseball mid=om_t2]\n</USER_REQUEST>"},
                {"step_index": 21, "type": "ERROR_MESSAGE", "status": "DONE", "error": REAL_1144_TLS_ERR},
            ]
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

            # Initial failure -> schedules attempt 1 (no error outbox yet).
            self._run_hook(sd, {
                "hookEventName": "PreInvocation", "invocationNum": 0, "conversationId": "cid-ex",
                "transcriptPath": str(tp),
                "lastUserInput": "检查 [飞书 from=tb26-baseball to=bot4 via=群 · route=a2a dest=oc_g at=ou_p peer=tb26-baseball mid=om_t2]",
            })
            self._run_hook(sd, {
                "hookEventName": "Stop", "conversationId": "cid-ex",
                "transcriptPath": str(tp), "terminationReason": "ERROR",
            })
            self.assertEqual(self._read_outbox(sd), [])

            # Attempt 1 fails -> schedules attempt 2 (still no error outbox).
            agy_auto_continue.claim_due_retry(sd, "bot4", now=time.time() + 10.0)
            rows.extend([
                {"step_index": 22, "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n继续\n</USER_REQUEST>"},
                {"step_index": 23, "type": "ERROR_MESSAGE", "status": "DONE", "error": REAL_1144_EOF_ERR},
            ])
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
            self._run_hook(sd, {
                "hookEventName": "PreInvocation", "invocationNum": 0, "conversationId": "cid-ex",
                "transcriptPath": str(tp), "lastUserInput": "继续",
            })
            self._run_hook(sd, {
                "hookEventName": "Stop", "conversationId": "cid-ex",
                "transcriptPath": str(tp), "terminationReason": "ERROR",
            })
            self.assertEqual(self._read_outbox(sd), [])
            self.assertEqual(agy_auto_continue.read_state(sd, "bot4")["attempts"], 2)

            # Attempt 2 fails -> exhausted! Emits notice to original a2a route and clears active route.
            agy_auto_continue.claim_due_retry(sd, "bot4", now=time.time() + 30.0)
            rows.extend([
                {"step_index": 24, "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n继续\n</USER_REQUEST>"},
                {"step_index": 25, "type": "ERROR_MESSAGE", "status": "DONE", "error": REAL_1144_EOF_ERR},
            ])
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
            self._run_hook(sd, {
                "hookEventName": "PreInvocation", "invocationNum": 0, "conversationId": "cid-ex",
                "transcriptPath": str(tp), "lastUserInput": "继续",
            })
            self._run_hook(sd, {
                "hookEventName": "Stop", "conversationId": "cid-ex",
                "transcriptPath": str(tp), "terminationReason": "ERROR",
            })
            outbox = self._read_outbox(sd)
            self.assertEqual(len(outbox), 1)
            self.assertEqual(outbox[0]["route"]["kind"], "a2a")
            self.assertEqual(outbox[0]["route"]["peer"], "tb26-baseball")
            self.assertIn("已自动原位续跑 2/2 次仍未恢复", outbox[0]["text"])
            self.assertIsNone(agy_auto_continue.read_state(sd, "bot4"))

    def test_hook_never_retries_hard_error_and_respects_old_bridge_without_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sd = root / "state"
            sd.mkdir()
            tp = root / "transcript.jsonl"
            agy_auto_continue.touch_bridge_capability(sd, "bot4")

            rows = [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "hi"},
                {"step_index": 1, "type": "ERROR_MESSAGE", "status": "DONE", "error": REAL_ELIGIBILITY_EOF_ERR},
            ]
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

            self._run_hook(sd, {
                "hookEventName": "PreInvocation", "invocationNum": 0,
                "conversationId": "cid-hard", "transcriptPath": str(tp), "lastUserInput": "hi",
            })
            self._run_hook(sd, {
                "hookEventName": "Stop", "conversationId": "cid-hard",
                "transcriptPath": str(tp), "terminationReason": "ERROR",
            })
            outbox = self._read_outbox(sd)
            self.assertEqual(len(outbox), 1)
            self.assertIn("不自动续跑", outbox[0]["text"])
            self.assertIsNone(agy_auto_continue.read_state(sd, "bot4"))

            # Without capability heartbeat (pre-restart old bridge), transient error must NOT hang silently.
            agy_auto_continue.clear_bridge_capability(sd, "bot4")
            rows2 = [
                {"step_index": 2, "type": "USER_INPUT", "status": "DONE", "content": "hi2"},
                {"step_index": 3, "type": "ERROR_MESSAGE", "status": "DONE", "error": REAL_1144_TLS_ERR},
            ]
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows2) + "\n", encoding="utf-8")
            self._run_hook(sd, {
                "hookEventName": "PreInvocation", "invocationNum": 0,
                "conversationId": "cid-hard", "transcriptPath": str(tp), "lastUserInput": "hi2",
            })
            self._run_hook(sd, {
                "hookEventName": "Stop", "conversationId": "cid-hard",
                "transcriptPath": str(tp), "terminationReason": "ERROR",
            })
            outbox = self._read_outbox(sd)
            self.assertEqual(len(outbox), 2)
            self.assertIn("可原位发「继续」续跑", outbox[1]["text"])


class BridgeAutoContinueExecutorTests(unittest.TestCase):
    def test_executor_dispatches_skips_active_and_notifies_on_dead_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp)
            bot = {"name": "bot4", "agent": "agy"}
            route = {"kind": "a2a", "peer": "tb26-baseball", "mid": "om_1"}

            with mock.patch.object(feishu_bridge, "STATE_DIR", sd), \
                 mock.patch.object(feishu_bridge.agent_runtime, "runtime_name", return_value="agy"), \
                 mock.patch.object(feishu_bridge, "load_session", return_value={"pty": "pty-1", "workspace_id": "ws-1"}), \
                 mock.patch.object(feishu_bridge, "blog"):

                # 1. Happy path -> injects `继续` once.
                agy_auto_continue.on_transient_error(
                    sd, "bot4", conversation_id="cid-x", user_step=1, route=route,
                    turn_key="tk-x", now=time.time() - 20.0,
                )
                with mock.patch.object(feishu_bridge, "_reuse_check", return_value=(True, True, "")), \
                     mock.patch.object(feishu_bridge.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                     mock.patch.object(feishu_bridge, "_inject", return_value=True) as mock_inject:
                    res = asyncio.run(
                        feishu_bridge._execute_agy_auto_continue_once(
                            bot, "bot4", asyncio.Lock(), lambda r: ("oc_g", "ou_p"),
                        )
                    )
                self.assertEqual(res, "dispatched")
                mock_inject.assert_called_once_with("pty-1", "ws-1", "继续", runtime_bot=bot)

                # 2. Already active -> superseded without double inject.
                agy_auto_continue.clear(sd, "bot4", reason="test")
                agy_auto_continue.on_transient_error(
                    sd, "bot4", conversation_id="cid-x2", user_step=2, route=route,
                    turn_key="tk-x2", now=time.time() - 20.0,
                )
                with mock.patch.object(feishu_bridge, "_reuse_check", return_value=(True, True, "")), \
                     mock.patch.object(feishu_bridge.bridge_activity, "read_activity", return_value={"state": "active"}), \
                     mock.patch.object(feishu_bridge, "_inject", return_value=True) as mock_inject:
                    res = asyncio.run(
                        feishu_bridge._execute_agy_auto_continue_once(
                            bot, "bot4", asyncio.Lock(), lambda r: ("oc_g", "ou_p"),
                        )
                    )
                self.assertEqual(res, "superseded")
                mock_inject.assert_not_called()

                # 3. Surface busy -> requeues cleanly without burning model retry.
                agy_auto_continue.clear(sd, "bot4", reason="test")
                agy_auto_continue.on_transient_error(
                    sd, "bot4", conversation_id="cid-x3", user_step=3, route=route,
                    turn_key="tk-x3", now=time.time() - 20.0,
                )
                with mock.patch.object(feishu_bridge, "_reuse_check", return_value=(True, True, "")), \
                     mock.patch.object(feishu_bridge.bridge_activity, "read_activity", return_value={"state": "idle"}), \
                     mock.patch.object(feishu_bridge, "_inject", side_effect=bridge_inbox.InputSurfaceUnavailable("redraw")):
                    res = asyncio.run(
                        feishu_bridge._execute_agy_auto_continue_once(
                            bot, "bot4", asyncio.Lock(), lambda r: ("oc_g", "ou_p"),
                        )
                    )
                self.assertEqual(res, "requeued")
                st = agy_auto_continue.read_state(sd, "bot4")
                self.assertEqual(st["status"], "pending")
                self.assertEqual(st["attempts"], 1)
                self.assertEqual(st["surface_waits"], 1)

                # 4. Dead session -> delivers honest error notice to pinned A2A route & clears route.
                agy_auto_continue.clear(sd, "bot4", reason="test")
                turn_delivery_guard.activate(sd, "bot4", route, session="cid-x4")
                active = turn_delivery_guard.read_route(sd, "bot4")
                agy_auto_continue.on_transient_error(
                    sd, "bot4", conversation_id="cid-x4", user_step=4, route=route,
                    turn_key=active["turn_key"], now=time.time() - 20.0,
                )
                delivered = []

                async def fake_deliver(_bot, _bname, text, r, purpose, _frag, _r2d):
                    delivered.append((text, r, purpose))
                    return {"ok": True, "message_id": "om_err"}

                with mock.patch.object(feishu_bridge, "_reuse_check", return_value=(False, False, "pty 已不在")), \
                     mock.patch.object(feishu_bridge, "_deliver_routed_new", side_effect=fake_deliver):
                    res = asyncio.run(
                        feishu_bridge._execute_agy_auto_continue_once(
                            bot, "bot4", asyncio.Lock(), lambda r: ("oc_g", "ou_p"),
                        )
                    )
                self.assertEqual(res, "session_dead")
                self.assertEqual(len(delivered), 1)
                self.assertEqual(delivered[0][1], route)
                self.assertIn("自动原位续跑未成功", delivered[0][0])

    def test_activity_from_transcript_resets_pending_drift_on_subsequent_planner_and_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "transcript_full.jsonl"
            lines = [
                json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "check"}),
                json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                            "tool_calls": [{"name": "run_command"}]}),
                '{"step_index":2,"type":"GENERIC","status":"DONE","content":"unterminated',
                'raw wrapped html line"}',
                json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE",
                            "tool_calls": [{"name": "read_file"}]}),
            ]
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            running = agy_events.activity_from_transcript(tp)
            self.assertEqual(running["state"], "active")
            self.assertTrue(running["tool_running"])
            self.assertEqual(running["reason"], "工具尚未结束")

            lines.append(json.dumps({"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "ok"}))
            lines.append(json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE",
                                     "content": "all done"}))
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            done = agy_events.activity_from_transcript(tp)
            self.assertEqual(done["state"], "idle")
            self.assertEqual(done["reason"], "回合已结束，等待下一步指令")

    def test_agy_subagent_hooks_never_hijack_parent_route_or_workline_gate(self):
        import bridge_agy_hook
        import session_work
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp) / "state"
            sd.mkdir(parents=True)
            bot = "unit-agy-sub"
            parent_cid = "f1ff2e75-b140-4195-842c-e20fb7708f1a"
            sub_cid = "702ad5ed-b4ad-4a99-bce3-5b307eb4686d"
            new_parent_cid = "99999999-aaaa-4bbb-8ccc-dddddddddddd"
            parent_tp = Path(tmp) / "parent.jsonl"
            sub_tp = Path(tmp) / "sub.jsonl"
            new_tp = Path(tmp) / "new_parent.jsonl"

            parent_tp.write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE",
                                "content": "<USER_REQUEST>do deploy [飞书 from=leader to=unit-agy-sub via=群:test route=a2a dest=oc_g at=ou_p peer=leader mid=om_req1]</USER_REQUEST>"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                                "tool_calls": [{"name": "invoke_subagent"}]}),
                ]) + "\n",
                encoding="utf-8",
            )
            sub_tp.write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "SYSTEM_MESSAGE", "status": "DONE",
                                "content": f"[Message] sender={parent_cid} content=generate image"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                                "content": "saved img.png"}),
                ]) + "\n",
                encoding="utf-8",
            )

            bridge_agy_hook._save_session_binding(
                sd, bot, {"conversationId": parent_cid, "transcriptPath": str(parent_tp), "cwd": tmp}
            )
            parent_route = {"kind": "a2a", "dest": "oc_g", "at": "ou_p", "peer": "leader", "mid": "om_req1"}
            active = turn_delivery_guard.activate(sd, bot, parent_route, session=parent_cid)
            session_work.begin_turn(bot, active["turn_key"], session=parent_cid, runtime="agy", state_dir=sd)

            for ev in ("SessionStart", "PreInvocation", "PreToolUse", "PostToolUse", "Stop"):
                sub_inp = {
                    "hookEventName": ev,
                    "conversationId": sub_cid,
                    "transcriptPath": str(sub_tp),
                    "lastUserInput": "",
                    "invocationNum": 0,
                }
                self.assertTrue(bridge_agy_hook._is_agy_subagent(sd, bot, sub_inp, ev), msg=ev)

            self.assertFalse(bridge_agy_hook._is_agy_subagent(
                sd, bot, {"conversationId": parent_cid, "transcriptPath": str(parent_tp), "lastUserInput": ""}, "Stop"
            ))

            turn_delivery_guard.compare_and_clear(sd, bot, active["turn_key"])
            self.assertTrue(bridge_agy_hook._is_agy_subagent(
                sd, bot, {"conversationId": sub_cid, "transcriptPath": str(sub_tp), "lastUserInput": ""}, "Stop"
            ))
            self.assertTrue(bridge_agy_hook._is_agy_subagent(
                sd, bot, {"conversationId": sub_cid, "transcriptPath": str(sub_tp), "lastUserInput": ""}, "PreInvocation"
            ))

            new_tp.write_text(
                json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "fresh prompt"}) + "\n",
                encoding="utf-8",
            )
            self.assertFalse(bridge_agy_hook._is_agy_subagent(
                sd, bot, {"conversationId": new_parent_cid, "transcriptPath": str(new_tp), "lastUserInput": "fresh prompt"},
                "PreInvocation",
            ))

    def test_new_agy_session_after_stale_cross_runtime_active_route_is_not_misclassified(self):
        from unittest.mock import patch
        import bridge_agy_hook
        import feishu_bridge
        with tempfile.TemporaryDirectory() as tmp:
            sd = Path(tmp) / "state"
            sd.mkdir(parents=True)
            bot = "unit-agy-cross"
            codex_sid = "01a27076-33b3-7353-87db-75e04c92f0b8"
            agy_cid = "90de2434-45d9-40ea-b14b-3b0d40c3f44b"
            tp = Path(tmp) / "agy.jsonl"
            tp.write_text(
                "\n".join([
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE",
                                "content": "<USER_REQUEST>check bridge [飞书 from=host to=unit-agy-cross via=DM · route=p2a mid=om_x1]</USER_REQUEST>"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                                "content": "桥已恢复正常。"}),
                ]) + "\n",
                encoding="utf-8",
            )

            turn_delivery_guard.activate(sd, bot, {"kind": "p2a"}, session=codex_sid)
            (sd / f"bridge-agy-session-{bot}.json").write_text(json.dumps({"closed": True}), encoding="utf-8")

            self.assertFalse(bridge_agy_hook._is_agy_subagent(
                sd, bot, {"conversationId": agy_cid, "transcriptPath": str(tp), "lastUserInput": ""}, "SessionStart",
            ))
            self.assertFalse(bridge_agy_hook._is_agy_subagent(
                sd, bot,
                {"conversationId": agy_cid, "transcriptPath": str(tp),
                 "lastUserInput": "check bridge [飞书 from=host to=unit-agy-cross via=DM · route=p2a mid=om_x1]"},
                "PreInvocation",
            ))

            (sd / f"bridge-agy-session-{bot}.json").unlink()
            self.assertFalse(bridge_agy_hook._is_agy_subagent(
                sd, bot, {"conversationId": agy_cid, "transcriptPath": str(tp), "lastUserInput": ""}, "SessionStart",
            ))
            self.assertFalse(bridge_agy_hook._is_agy_subagent(
                sd, bot,
                {"conversationId": agy_cid, "transcriptPath": str(tp),
                 "lastUserInput": "check bridge [飞书 from=host to=unit-agy-cross via=DM · route=p2a mid=om_x1]"},
                "PreInvocation",
            ))

            script = ROOT / "feishu" / "hooks" / "bridge_agy_hook.py"
            env = os.environ.copy()
            env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            env["FEISHU_BRIDGE_SESSION"] = bot
            env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(sd)
            env["LINK16_WORK_LINE"] = "off"
            for payload in (
                {"hookEventName": "SessionStart", "conversationId": agy_cid, "transcriptPath": str(tp), "cwd": tmp},
                {"hookEventName": "PreInvocation", "invocationNum": 0, "conversationId": agy_cid,
                 "transcriptPath": str(tp), "cwd": tmp,
                 "lastUserInput": "check bridge [飞书 from=host to=unit-agy-cross via=DM · route=p2a mid=om_x1]"},
                {"hookEventName": "Stop", "conversationId": agy_cid, "transcriptPath": str(tp),
                 "cwd": tmp, "terminationReason": "NO_TOOL_CALL", "continuationActive": False},
            ):
                done = subprocess.run(
                    [sys.executable, str(script)],
                    input=json.dumps(payload, ensure_ascii=False),
                    capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
                )
                self.assertEqual(done.returncode, 0, done.stderr)

            outbox_rows = [
                json.loads(line)
                for line in (sd / f"bridge-outbox-{bot}.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual([r["kind"] for r in outbox_rows], ["answer"])
            self.assertIn("桥已恢复正常", outbox_rows[0]["text"])
            route_after = turn_delivery_guard.read_route(sd, bot)
            self.assertEqual(route_after["session"], agy_cid)
            self.assertFalse(route_after["active"])

            turn_delivery_guard.activate(sd, bot, {"kind": "p2a"}, session=codex_sid)
            with patch.object(feishu_bridge, "STATE_DIR", sd):
                feishu_bridge.clear_codex_thread(bot)
            cleared = turn_delivery_guard.read_route(sd, bot)
            self.assertIsNotNone(cleared)
            self.assertFalse(cleared.get("active"))


class MidSession404RecoveryTests(unittest.TestCase):
    REAL_1653_404_ERR = (
        "transport error (NotFound, HTTP 404): Requested entity was not found.: "
        "NOT_FOUND (code 404): Requested entity was not found."
    )

    def _run_hook(self, state_dir: Path, payload: dict, *, bot: str = "bot-b1") -> dict:
        script = ROOT / "feishu" / "hooks" / "bridge_agy_hook.py"
        env = os.environ.copy()
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        env["FEISHU_BRIDGE_SESSION"] = bot
        env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(state_dir)
        env["LINK16_WORK_LINE"] = "off"
        done = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def _read_outbox(self, state_dir: Path, bot: str = "bot-b1") -> list[dict]:
        p = state_dir / f"bridge-outbox-{bot}.jsonl"
        if not p.is_file():
            return []
        return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]

    def test_classify_error_distinguishes_mid_session_404_from_cold_start_and_missing_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            cold_tp = Path(tmp) / "cold.jsonl"
            cold_tp.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "hi"},
                    {"step_index": 1, "type": "ERROR_MESSAGE", "status": "DONE", "error": self.REAL_1653_404_ERR},
                ]) + "\n",
                encoding="utf-8",
            )
            cold_info = agy_events.classify_error(self.REAL_1653_404_ERR, transcript_path=cold_tp)
            self.assertEqual(cold_info["kind"], "hard_error")
            self.assertFalse(cold_info["recoverable"])
            self.assertEqual(cold_info["code"], "model_or_endpoint_not_found")

            mid_tp = Path(tmp) / "mid.jsonl"
            mid_tp.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in [
                    {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "turn 1"},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "ok"},
                    {"step_index": 717, "type": "USER_INPUT", "status": "DONE", "content": "turn 2"},
                    {"step_index": 723, "type": "ERROR_MESSAGE", "status": "DONE", "error": self.REAL_1653_404_ERR},
                ]) + "\n",
                encoding="utf-8",
            )
            mid_info = agy_events.classify_error(self.REAL_1653_404_ERR, transcript_path=mid_tp)
            self.assertEqual(mid_info["kind"], "transient_upstream_404")
            self.assertTrue(mid_info["recoverable"])
            self.assertEqual(mid_info["code"], "transient_entity_not_found_404")
            self.assertEqual(mid_info["max_retries"], 1)

            explicit_missing_model = agy_events.classify_error(
                "404 NOT_FOUND: model not found: gemini-99", transcript_path=mid_tp,
            )
            self.assertEqual(explicit_missing_model["kind"], "hard_error")
            self.assertFalse(explicit_missing_model["recoverable"])

    def test_hook_mid_session_404_retries_once_and_exhausts_on_repeat_404(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sd = root / "state"
            sd.mkdir()
            tp = root / "transcript.jsonl"
            agy_auto_continue.touch_bridge_capability(sd, "bot-b1")

            rows = [
                {"step_index": 1, "type": "USER_INPUT", "status": "DONE", "content": "prev"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "prev ok"},
                {"step_index": 717, "type": "USER_INPUT", "status": "DONE",
                 "content": "<USER_REQUEST>\n检查状态 [飞书 from=host to=bot-b1 via=DM route=p2a mid=om_1]\n</USER_REQUEST>"},
                {"step_index": 723, "type": "ERROR_MESSAGE", "status": "DONE", "error": self.REAL_1653_404_ERR},
            ]
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

            self._run_hook(sd, {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "cid-404",
                "transcriptPath": str(tp),
                "lastUserInput": "检查状态 [飞书 from=host to=bot-b1 via=DM route=p2a mid=om_1]",
            })
            out1 = self._run_hook(sd, {
                "hookEventName": "Stop",
                "conversationId": "cid-404",
                "transcriptPath": str(tp),
                "terminationReason": "ERROR",
            })
            self.assertEqual(out1, {"decision": "stop"})
            self.assertEqual(self._read_outbox(sd), [])
            st = agy_auto_continue.read_state(sd, "bot-b1")
            self.assertIsNotNone(st)
            self.assertEqual(st["attempts"], 1)
            self.assertEqual(st["max_retries"], 1)

            due = agy_auto_continue.claim_due_retry(sd, "bot-b1", now=time.time() + 10.0)
            self.assertEqual(due["kind"], "due")
            rows.extend([
                {"step_index": 724, "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n继续\n</USER_REQUEST>"},
                {"step_index": 725, "type": "ERROR_MESSAGE", "status": "DONE", "error": self.REAL_1653_404_ERR},
            ])
            tp.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
            self._run_hook(sd, {
                "hookEventName": "PreInvocation",
                "invocationNum": 0,
                "conversationId": "cid-404",
                "transcriptPath": str(tp),
                "lastUserInput": "继续",
            })
            self._run_hook(sd, {
                "hookEventName": "Stop",
                "conversationId": "cid-404",
                "transcriptPath": str(tp),
                "terminationReason": "ERROR",
            })
            outbox = self._read_outbox(sd)
            self.assertEqual(len(outbox), 1)
            self.assertIn("1/1 次仍未恢复", outbox[0]["text"])
            self.assertIsNone(agy_auto_continue.read_state(sd, "bot-b1"))


if __name__ == "__main__":
    unittest.main()
