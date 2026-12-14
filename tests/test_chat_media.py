import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import chat_media as chat
import proactive_report
import send_feishu_media as cli


class ChatMediaTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.image = self.root / "相机.JPG"
        self.image.write_bytes(b"\xff\xd8image\xff\xd9")
        self.film = self.root / "motion.mp4"
        self.film.write_bytes(b"movie")
        self.receipt = self.root / "receipt.json"
        self.stack.enter_context(patch.object(chat, "STATE", self.root))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
        self.guard = self.fake(cli, "assert_sender_identity")
        self.creds = self.fake(cli, "_bot_creds", ("fixture-app", "fixture-secret"))
        self.fake(proactive_report, "owner_dm", ("ou_user", "oc_owner"))
        self.fake(chat.feishu_rest, "tenant_token", "test")
        self.fetch = self.fake(proactive_report, "read_message")
        self.call = self.fake(chat.feishu_rest, "api")
        self.publish = self.fake(cli.feishu_docs, "publish_media_as_doc")
        self.upload = self.fake(chat, "upload")
        self.upload.side_effect = ["picture", "poster", "movie"]
        self.probe = self.fake(chat.subprocess, "check_output")
        self.probe.side_effect = lambda cmd: (
            json.dumps({"streams": [{"codec_type": "video", "codec_name": "h264"},
                                    {"codec_type": "audio", "codec_name": "aac"}],
                        "format": {"duration": "12.345"}}) if cmd[0] == "ffprobe" else b"\xff\xd8cover")
        self.messages = {}
        self.call.side_effect = self.send
        self.fetch.side_effect = lambda token, mid: self.messages[mid]

    def fake(self, module, name, value=None):
        return self.stack.enter_context(patch.object(module, name, return_value=value))

    def send(self, method, url, token, body):
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/messages?receive_id_type=chat_id"))
        self.assertEqual(body["receive_id"], "oc_owner")
        self.assertEqual(token, "test")
        content = json.loads(body["content"])
        if body["msg_type"] == "media":
            self.assertEqual(set(content), {"file_key", "image_key"})
            content.update(file_name=self.film.name, duration=12345)
        else:
            self.assertEqual(body["msg_type"], "image")
            self.assertEqual(set(content), {"image_key"})
        mid = f"om_{len(self.messages)}"
        self.messages[mid] = dict(message_id=mid, msg_type=body["msg_type"], chat_id="oc_owner",
                                  sender={"id": "fixture-app", "sender_type": "app"},
                                  body={"content": json.dumps(content)})
        return {"code": 0, "data": {"message_id": mid, "chat_id": "oc_owner"}}

    def invoke(self, *paths, flags=()):
        args = ["media", "--bot", "fixture", "--receipt", str(self.receipt), "--json"]
        for path in paths:
            args.extend(["--media", str(path)])
        with patch.object(sys, "argv", args + list(flags)):
            cli.main()

    def test_native_order_poster_duration_and_read_only_recovery(self):
        self.invoke(self.image, self.film)
        self.assertEqual([m["msg_type"] for m in self.messages.values()], ["image", "media"])
        self.assertEqual(self.upload.call_args_list[1].args, ("test", "cover.jpg", b"\xff\xd8cover"))
        self.assertEqual(self.upload.call_args_list[2].args, ("test", "motion.mp4", b"movie", 12345))
        saved = json.loads(self.receipt.read_text("utf8"))
        self.assertTrue(saved["sent"])
        self.assertTrue(all(item["history_recorded"] for item in saved["items"]))
        self.invoke(self.image, self.film, flags=["--check-receipt"])
        self.assertEqual(self.fetch.call_count, 4)
        self.assertEqual(self.call.call_count, 2)
        self.assertEqual(self.upload.call_count, 3)
        self.publish.assert_not_called()
        self.guard.assert_called_with("fixture")

    def test_exact_ceilings(self):
        for file, expected in [(self.image, 10_000_000), (self.film, 30_000_000)]:
            for size, reason in [(0, "empty"), (expected - 1, "ok"), (expected, "ok"),
                                 (expected + 1, "over_limit")]:
                with self.subTest(file=file.name, size=size):
                    with file.open("wb") as f:
                        f.truncate(size)
                    report = chat.size_report([file])
                    self.assertEqual(report["ok"], reason == "ok")
                    self.assertEqual(report["items"][0]["status"], reason)
                    self.assertEqual(report["items"][0]["bytes"], size)
                    self.assertEqual(report["items"][0]["max_bytes"], expected)

    def test_last_item_oversize_blocks_whole_batch(self):
        with self.film.open("wb") as f:
            f.truncate(30_000_001)
        for args in [[], ["--check-size"]]:
            with self.assertRaises(SystemExit) as error:
                self.invoke(self.image, self.film, flags=args)
            self.assertNotEqual(error.exception.code, 0)
        self.creds.assert_not_called()
        self.upload.assert_not_called()
        self.call.assert_not_called()
        self.publish.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_dry_and_incompatible_input_never_publish(self):
        self.invoke(self.image, self.film, flags=["--dry"])
        for args in [(self.image, self.root / "bad.pdf"), (self.root / "missing.mp4",)]:
            with self.assertRaises(SystemExit):
                self.invoke(*args)
        self.creds.assert_not_called()
        self.publish.assert_not_called()
        self.upload.assert_not_called()

    def test_missing_confirmation_refuses_resend(self):
        self.call.side_effect = TimeoutError("response lost")
        with self.assertRaises(SystemExit):
            self.invoke(self.image)
        with self.assertRaisesRegex(SystemExit, "已经存在"):
            self.invoke(self.image)
        with self.assertRaises(SystemExit):
            self.invoke(self.image, flags=["--check-receipt"])
        self.assertEqual(self.call.call_count, 1)
        saved = json.loads(self.receipt.read_text("utf8"))
        self.assertEqual(saved["items"][0]["status"], "attempted")
        self.assertFalse(saved["sent"])

    def test_rejects_mismatched_chat_missing_cover_or_wrong_kind(self):
        self.invoke(self.image, self.film)
        original = self.messages["om_1"]
        for fault in [{"chat_id": "oc_group"}, {"deleted": True}, {"msg_type": "file"},
                      {"sender": {"id": "other", "sender_type": "app"}},
                      {"body": {"content": json.dumps(dict(file_key="movie", duration=12345,
                                                           file_name=self.film.name))}}]:
            self.messages["om_1"] = {**original, **fault}
            with self.assertRaises(SystemExit):
                self.invoke(self.image, self.film, flags=["--check-receipt"])
        self.assertEqual(self.call.call_count, 2)

    def test_identity_and_upload_failure_dont_switch_routes(self):
        self.guard.side_effect = SystemExit("wrong identity")
        with self.assertRaisesRegex(SystemExit, "wrong identity"):
            self.invoke(self.image)
        self.creds.assert_not_called()
        self.guard.side_effect = None
        self.upload.side_effect = RuntimeError("rejected")
        with self.assertRaises(SystemExit):
            self.invoke(self.image)
        self.call.assert_not_called()
        self.publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
