import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import agy_events  # noqa: E402
import agy_media_guard  # noqa: E402
import install_agy_bridge_hooks as agy_hooks  # noqa: E402


def _make_file(path: Path, size_bytes: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as fh:
        if size_bytes > 0:
            fh.seek(size_bytes - 1)
            fh.write(b"\x00")
    return path


class AgyMediaGuardTests(unittest.TestCase):
    def _run_hook(self, payload: dict, *, bridge_bot: str | None, state_dir: Path) -> dict:
        script = ROOT / "feishu" / "hooks" / "bridge_agy_hook.py"
        env = os.environ.copy()
        env.pop("FEISHU_BRIDGE_SESSION", None)
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(state_dir)
        env["LINK16_WORKLINE_GATE"] = "0"
        if bridge_bot:
            env["FEISHU_BRIDGE_SESSION"] = bridge_bot
        done = subprocess.run(
            [sys.executable, str(script)],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=15,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_main_session_blocks_large_video_and_allows_small_video_or_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir()
            tp = root / "transcript.jsonl"
            tp.write_text("", encoding="utf-8")
            big_mp4 = _make_file(root / "ora-roma-9b.mp4", 11_943_897)
            small_mp4 = _make_file(root / "microduck.mp4", 1_806_947)
            code_file = _make_file(root / "script.py", 4_000_000)

            res_text = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-main",
                    "transcriptPath": str(tp),
                    "toolCall": {"name": "read_file", "args": {"Path": str(code_file)}},
                },
                bridge_bot="tb25-lab",
                state_dir=state_dir,
            )
            self.assertEqual(res_text["decision"], "allow")

            res_small = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-main",
                    "transcriptPath": str(tp),
                    "toolCall": {"name": "read_file", "args": {"Path": str(small_mp4)}},
                },
                bridge_bot="tb25-lab",
                state_dir=state_dir,
            )
            self.assertEqual(res_small["decision"], "allow")

            res_big = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-main",
                    "transcriptPath": str(tp),
                    "toolCall": {"name": "read_file", "args": {"Path": str(big_mp4)}},
                },
                bridge_bot="tb25-lab",
                state_dir=state_dir,
            )
            self.assertEqual(res_big["decision"], "deny")
            self.assertIn("invoke_subagent", res_big["reason"])
            self.assertIn("24 MiB", res_big["reason"])

    def test_subagent_allows_single_11mb_video_and_blocks_second_8mb_video(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_dir = root / "state"
            state_dir.mkdir()
            tp = root / "transcript.jsonl"
            tp.write_text("", encoding="utf-8")
            ora = _make_file(root / "media" / "step_1_media_0.mp4", 11_943_897)
            nemo = _make_file(root / "nemotron.mp4", 8_610_263)
            huge = _make_file(root / "source-physics.mp4", 23_233_848)

            res_first = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-sub",
                    "parentConversationId": "conv-main",
                    "transcriptPath": str(tp),
                    "toolCall": {"name": "read_file", "args": {"Path": str(ora)}},
                },
                bridge_bot="tb25-lab",
                state_dir=state_dir,
            )
            self.assertEqual(res_first["decision"], "allow")

            tp.write_text(
                json.dumps(
                    {
                        "step_index": 1,
                        "type": "GENERIC",
                        "media": [{"mime_type": "video/mp4", "uri": ora.as_uri()}],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            res_second = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-sub",
                    "parentConversationId": "conv-main",
                    "transcriptPath": str(tp),
                    "toolCall": {"name": "read_file", "args": {"Path": str(nemo)}},
                },
                bridge_bot="tb25-lab",
                state_dir=state_dir,
            )
            self.assertEqual(res_second["decision"], "deny")
            self.assertIn("invoke_subagent", res_second["reason"])

            tp.write_text("", encoding="utf-8")
            res_huge = self._run_hook(
                {
                    "hookEventName": "PreToolUse",
                    "conversationId": "conv-sub-2",
                    "parentConversationId": "conv-main",
                    "transcriptPath": str(tp),
                    "toolCall": {"name": "read_file", "args": {"Path": str(huge)}},
                },
                bridge_bot="tb25-lab",
                state_dir=state_dir,
            )
            self.assertEqual(res_huge["decision"], "deny")
            self.assertIn("ffmpeg", res_huge["reason"])

    def test_checkpoint_resets_prior_media_usage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old_mp4 = _make_file(root / "old.mp4", 12_000_000)
            new_img = _make_file(root / "new.jpg", 500_000)
            tp = root / "transcript.jsonl"
            tp.write_text(
                "\n".join(
                    [
                        json.dumps(
                            {
                                "step_index": 1,
                                "type": "GENERIC",
                                "media": [{"mime_type": "video/mp4", "uri": old_mp4.as_uri()}],
                            }
                        ),
                        json.dumps({"step_index": 2, "type": "CHECKPOINT", "content": "summary"}),
                        json.dumps(
                            {
                                "step_index": 3,
                                "type": "GENERIC",
                                "media": [{"mime_type": "image/jpeg", "uri": new_img.as_uri()}],
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            raw_bytes, b64_bytes, count = agy_media_guard.active_media_usage({"transcriptPath": str(tp)})
            self.assertEqual(count, 1)
            self.assertEqual(raw_bytes, 500_000)
            self.assertEqual(b64_bytes, agy_media_guard.b64_encoded_size(500_000))

    def test_hooks_spec_registers_read_file_and_error_classifier_matches_mediaresolve(self):
        spec = agy_hooks.bridge_hook_spec(ROOT)
        matchers = [entry["matcher"] for entry in spec["PreToolUse"]]
        self.assertIn("ask_question", matchers)
        self.assertIn("read_file", matchers)

        err_msg = (
            "agent executor error: generating and executing: resolving message[42] media: "
            "mediaresolve: request inline media budget exceeded: request media exceeds limit 25165824"
        )
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp) / "transcript.jsonl"
            tp.write_text(
                "\n".join(
                    [
                        json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "hi"}),
                        json.dumps({"step_index": 1, "type": "ERROR_MESSAGE", "error": err_msg}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cls = agy_events.classify_error(transcript_path=tp)
            self.assertEqual(cls["kind"], "hard_error")
            self.assertFalse(cls["recoverable"])
            self.assertEqual(cls["code"], "inline_media_budget")
            self.assertIn("24 MiB", cls["summary"])
