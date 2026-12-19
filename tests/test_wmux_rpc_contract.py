import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path


RPC_PATH = Path(__file__).resolve().parents[1] / "wmux" / "wmux-rpc.js"
sys.path.insert(0, str(RPC_PATH.parents[1] / "feishu"))

import wmux_identity  # noqa: E402
import wmux_session  # noqa: E402

# Fake wmux pipe: answers one request with RESPONSE (env JSON) and prints what it received.
FAKE_PIPE = r"""
const net = require("net"), { spawnSync } = require("child_process");
const addr = process.platform === "win32" ? `\\\\.\\pipe\\link16-test-${process.pid}` : `${process.env.TMPDIR_FAKE}/s.sock`;
let received = null;
const server = net.createServer((sock) => {
  let buf = "";
  sock.on("data", (c) => {
    buf += c; const i = buf.indexOf("\n"); if (i < 0) return;
    received = JSON.parse(buf.slice(0, i));
    sock.end(JSON.stringify({ id: received.id, ...JSON.parse(process.env.RESPONSE) }) + "\n");
  });
});
server.listen(addr, () => {
  require("child_process").execFile(process.execPath, [process.env.RPC, ...JSON.parse(process.env.ARGS)],
    { env: { ...process.env, WMUX_SOCKET_PATH: addr, WMUX_AUTH_TOKEN: "tok" } },
    (err, stdout, stderr) => { console.log(JSON.stringify({ received, code: err ? err.code : 0, stdout, stderr })); server.close(); });
});
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class WmuxRpcIdentityBehaviour(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "fake_pipe.js").write_text(FAKE_PIPE, encoding="utf-8")

    def via_pipe(self, args, response):
        env = {**os.environ, "RPC": str(RPC_PATH), "ARGS": json.dumps(args),
               "RESPONSE": json.dumps(response), "TMPDIR_FAKE": str(self.tmp)}
        out = subprocess.run(["node", str(self.tmp / "fake_pipe.js")], env=env, capture_output=True,
                             text=True, encoding="utf-8", timeout=30)
        return json.loads(out.stdout)

    def fake_cli(self, body_win, body_posix):
        if os.name == "nt":
            cli = self.tmp / "fake-wmux.cmd"
            cli.write_text("@echo off\r\n" + body_win, encoding="utf-8")
        else:
            cli = self.tmp / "fake-wmux"
            cli.write_text("#!/bin/sh\n" + body_posix, encoding="utf-8")
            cli.chmod(0o755)
        return cli

    def test_every_pipe_request_names_link16(self):
        got = self.via_pipe(["rpc", "pane.list", "{}"], {"ok": True, "result": []})
        self.assertEqual(got["code"], 0, got["stderr"])
        self.assertEqual(got["received"]["clientName"], wmux_identity.CLIENT_NAME)
        self.assertEqual(got["received"]["token"], "tok")

    def test_identity_rejection_names_the_fix(self):
        got = self.via_pipe(["rpc", "pane.list", "{}"], {"ok": False, "error": "pane.list: plugin is unconfirmed",
                                                          "rejection": {"reason": "identity-status", "status": "unconfirmed"}})
        self.assertNotEqual(got["code"], 0)
        self.assertIn("wmux_identity.py --apply", got["stderr"])

    def test_workspace_lifecycle_goes_through_official_cli_not_pipe(self):
        cli = self.fake_cli('>"%~dp0args.txt" echo [%*][%WMUX_PTY_ID%]\r\necho {"id":"ws-cli","name":"probe"}\r\n',
                            'echo "[$*][$WMUX_PTY_ID]" > "$(dirname "$0")/args.txt"\necho \'{"id":"ws-cli","name":"probe"}\'\n')
        env = {**os.environ, "WMUX_CLI": str(cli), "WMUX_PTY_ID": "caller-pane",
               "WMUX_SOCKET_PATH": str(self.tmp / "no-such-pipe")}
        out = subprocess.run(["node", str(RPC_PATH), "rpc", "workspace.new", json.dumps({"name": "probe"})],
                             env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["id"], "ws-cli")
        args = (self.tmp / "args.txt").read_text(encoding="utf-8").strip()
        self.assertIn("new-workspace", args)
        self.assertIn("--name", args)
        self.assertIn("--json", args)
        self.assertTrue(args.endswith("[]"), f"caller pane leaked to CLI: {args}")

    def test_cli_failure_surfaces_its_error(self):
        cli = self.fake_cli("echo Error: workspace not found 1>&2\r\nexit /b 1\r\n",
                            "echo 'Error: workspace not found' >&2\nexit 1\n")
        env = {**os.environ, "WMUX_CLI": str(cli)}
        out = subprocess.run(["node", str(RPC_PATH), "rpc", "workspace.close", json.dumps({"id": "ws-x"})],
                             env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("workspace not found", out.stderr)

    def test_only_explicit_force_reaches_close_cli(self):
        cli = self.fake_cli('>"%~dp0args.txt" echo %*\r\necho {"closed":true}\r\n',
                            'echo "$*" > "$(dirname "$0")/args.txt"\necho \'{"closed":true}\'\n')
        for force in (None, False, "true", True):
            with self.subTest(force=force):
                params = {"id": "ws-target"}
                if force is not None:
                    params["force"] = force
                out = subprocess.run(["node", str(RPC_PATH), "rpc", "workspace.close", json.dumps(params)],
                                     env={**os.environ, "WMUX_CLI": str(cli)}, capture_output=True,
                                     text=True, encoding="utf-8", timeout=30)
                self.assertEqual(out.returncode, 0, out.stderr)
                args = (self.tmp / "args.txt").read_text(encoding="utf-8")
                self.assertIn("ws-target", args)
                self.assertEqual("--force" in args, force is True)


FAKE_PASTE_PIPE = r"""
const net = require("net"), { spawn } = require("child_process");
const addr = process.platform === "win32" ? `\\\\.\\pipe\\link16-paste-test-${process.pid}` : `${process.env.TMPDIR_FAKE}/paste.sock`;
const requests = [], keys = [], screens = [];
let sent = "";
let initial = process.env.FAKE_INITIAL || "";
const concurrent = process.env.FAKE_CONCURRENT === "1";
const inserted = process.env.FAKE_INSERT === "1";
function visibleText() {
  const own = sent.replaceAll("\x1b[200~", "").replaceAll("\x1b[201~", "");
  return initial + (inserted && own ? "BEFORE-" : "") + own + (concurrent && own ? " USER-INPUT" : "");
}
function screen() {
  const visible = visibleText();
  if (!sent && process.env.FAKE_SCREEN) return process.env.FAKE_SCREEN;
  if (initial.startsWith("UNFRAMED:")) return `──────────\n❯ ${visible.slice(9)}\n──────────`;
  if (!visible) return "╭───╮\n│ > │\n╰───╯\nAsk When Needed";
  const lines = visible.split("\n");
  return ["╭───╮", ...lines.map((line, i) => `│ ${i === 0 ? "> " : ""}${line} │`), "╰───╯", "Ask When Needed"].join("\n");
}
const server = net.createServer((sock) => {
  let buf = "";
  sock.on("data", (chunk) => {
    buf += chunk;
    let at;
    while ((at = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, at); buf = buf.slice(at + 1);
      if (!line.trim()) continue;
      const req = JSON.parse(line); requests.push(req);
      let result = {};
      if (req.method === "workspace.list") result = [{ id: "ws-test", name: "test", ptyIds: ["daemon-test"] }];
      else if (req.method === "surface.list") result = [{ paneId: "pane-test", ptyId: "daemon-test" }];
      else if (req.method === "input.readScreen") {
        const text = screen(); screens.push(text); result = { ptyId: req.params.ptyId, text };
      }
      else if (req.method === "input.sendKey") {
        if (process.env.FAKE_APPROVAL === "1") {
          sock.write(JSON.stringify({ id: req.id, ok: false, error: "input.sendKey: pending approval" }) + "\n");
          continue;
        }
        keys.push(req.params.key);
      }
      else if (req.method === "input.send" && process.env.FAKE_APPROVAL === "1") {
        sock.write(JSON.stringify({ id: req.id, ok: false, error: "input.send: pending approval" }) + "\n");
        continue;
      }
      else if (req.method === "input.send" && req.params.text.includes("DROP-RESPONSE")) {
        sent += req.params.text; sock.end(); continue;
      }
      else if (req.method === "input.send" && req.params.text.includes("FAIL")) {
        sock.write(JSON.stringify({ id: req.id, ok: false, error: "input.send: approval prompt" }) + "\n");
        continue;
      } else if (req.method === "input.send") sent += req.params.text;
      sock.write(JSON.stringify({ id: req.id, ok: true, result }) + "\n");
    }
  });
});
server.listen(addr, () => {
  const useStdin = process.env.FAKE_STDIN === "1";
  const pasteArgs = [process.env.RPC, "paste", "daemon-test",
    ...(useStdin ? ["--stdin"] : [process.env.PROMPT]),
    "--allow-ws", "ws-test",
    ...(process.env.FAKE_REPLACE === "1" ? ["--replace-draft"] : []),
    ...(process.env.FAKE_WIN32 === "1" ? ["--win32-input"] : []),
    ...(process.env.FAKE_CR === "1" ? ["--cr-paste"] : []),
    ...(process.env.FAKE_CR_CHUNK ? ["--cr-chunk", process.env.FAKE_CR_CHUNK] : [])];
  const child = process.env.TEST_LAUNCHER ? spawn(process.env.TEST_PYTHON, ["-c",
    "import sys, os; sys.path.insert(0, os.environ['TEST_FEISHU']); import wmux_session as w; w.send_command('daemon-test', 'ws-test', os.environ['PROMPT'])"],
    {env: {...process.env, WMUX_SOCKET_PATH: addr, WMUX_AUTH_TOKEN: "tok", WMUX_RPC_PATH: process.env.RPC}}) :
    spawn(process.execPath, pasteArgs,
    { env: { ...process.env, WMUX_SOCKET_PATH: addr, WMUX_AUTH_TOKEN: "tok" } });
  if (useStdin && !process.env.TEST_LAUNCHER) {
    child.stdin.end(process.env.PROMPT, "utf8");
  }
  let stdout = "", stderr = "";
  child.stdout.on("data", (c) => stdout += c); child.stderr.on("data", (c) => stderr += c);
  child.on("exit", (code) => {
    console.log(JSON.stringify({ code, stdout, stderr, requests, keys, screens, finalScreen: screen() }));
    server.close();
  });
});
"""


@unittest.skipUnless(shutil.which("node"), "node not installed")
class WmuxRpcPasteRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "fake_paste_pipe.js").write_text(FAKE_PASTE_PIPE, encoding="utf-8")

    def via_paste(self, prompt, *, initial="", concurrent=False, inserted=False, screen="",
                  replace=False, approval=False, win32_input=False, cr_paste=False, launcher=False, stdin=False, cr_chunk=0):
        env = {**os.environ, "RPC": str(RPC_PATH), "PROMPT": prompt,
               "TEST_LAUNCHER": "1" if launcher else "", "TEST_PYTHON": sys.executable,
               "TEST_FEISHU": str(RPC_PATH.parents[1] / "feishu"),
               "FAKE_INITIAL": initial, "FAKE_CONCURRENT": "1" if concurrent else "0",
               "FAKE_INSERT": "1" if inserted else "0", "FAKE_SCREEN": screen,
               "FAKE_REPLACE": "1" if replace else "0",
               "FAKE_APPROVAL": "1" if approval else "0",
               "FAKE_WIN32": "1" if win32_input else "0",
               "FAKE_CR": "1" if cr_paste else "0",
               "FAKE_STDIN": "1" if stdin else "0",
               "FAKE_CR_CHUNK": str(cr_chunk) if cr_chunk else "",
               "TMPDIR_FAKE": str(self.tmp)}
        out = subprocess.run(["node", str(self.tmp / "fake_paste_pipe.js")], env=env,
                             capture_output=True, text=True, encoding="utf-8", timeout=30)
        got = json.loads(out.stdout)
        if not launcher:
            self.assertEqual(got["keys"], [], "paste must never clear, interrupt, or submit input")
        self.assertEqual(got["screens"], [], "paste must not infer draft state from rendered text")
        return got

    def test_shell_line_wire_bytes_and_rejected_input(self):
        good = 'bash "D:/space 名/launcher.sh"'
        got = self.via_paste(good, launcher=True)
        self.assertEqual(got["code"], 0, got["stderr"])
        self.assertEqual(got["keys"], ["enter"])
        writes = [r["params"] for r in got["requests"] if r["method"] == "input.send"]
        self.assertEqual(writes, [{"text": good, "raw": True, "ptyId": "daemon-test", "workspaceId": "ws-test"}])
        for bad in ("[200~" + good, "\x1b[200~" + good, good + "\nwhoami"):
            with self.subTest(bad=bad):
                got = self.via_paste(bad, launcher=True)
                self.assertNotEqual(got["code"], 0)
                self.assertEqual(got["keys"], [])
                self.assertFalse(any(r["method"] == "input.send" for r in got["requests"]))

    def test_mid_paste_failure_preserves_partial_input_without_retry_proof(self):
        got = self.via_paste("a" * 150 + "FAIL" + "b" * 100)
        self.assertNotEqual(got["code"], 0)
        self.assertIn("a" * 100, got["finalScreen"])
        self.assertNotIn("USER-INPUT", got["finalScreen"])
        self.assertNotIn("LINK16_HANDOFF", got["stderr"])
        sends = [r["params"]["text"] for r in got["requests"] if r["method"] == "input.send"]
        self.assertEqual(sends[-1], "\x1b[201~")

    def test_paste_preserves_existing_input_and_appends_new_text(self):
        got = self.via_paste("new text", initial="existing draft")
        self.assertEqual(got["code"], 0, got["stderr"])
        self.assertIn("existing draftnew text", got["finalScreen"])

    def test_codex_placeholder_and_padding_do_not_change_paste(self):
        for hint in ("Ask Codex to do anything", "Ask Codex to do anything   "):
            with self.subTest(hint=hint):
                got = self.via_paste("new text", screen=f"OpenAI Codex\n› {hint}\n GPT-6-Astra xhigh",
                                     replace=True)
                self.assertEqual(got["code"], 0, got["stderr"])
                self.assertIn("new text", got["finalScreen"])

    def test_chunks_preserve_unicode_and_use_one_raw_paste_envelope(self):
        text = 'a' * 99 + '📎\n6. 编号正文 • ± ° “引号”\n' + 'b' * 120
        got = self.via_paste(text)
        self.assertEqual(got['code'], 0, got['stderr'])
        sends = [r['params'] for r in got['requests'] if r['method'] == 'input.send']
        self.assertTrue(all(p.get('raw') is True for p in sends))
        self.assertEqual(''.join(p['text'] for p in sends), '\x1b[200~' + text + '\x1b[201~')
        for p in sends:
            p['text'].encode('utf-8')  # an isolated UTF-16 surrogate would fail

    def test_cr_paste_normalizes_newlines_to_cr_in_one_atomic_rpc(self):
        text = '第一行\r\n\n> 第二行引用\n• 第三行😀' + ('长正文' * 120)
        got = self.via_paste(text, cr_paste=True)
        self.assertEqual(got['code'], 0, got['stderr'])
        sends = [r['params'] for r in got['requests'] if r['method'] == 'input.send']
        self.assertEqual(len(sends), 1)
        self.assertIs(sends[0].get('raw'), True)
        self.assertEqual(sends[0]['text'], '\x1b[200~' + text.replace('\r\n', '\r').replace('\n', '\r') + '\x1b[201~')
        self.assertNotIn('\n', sends[0]['text'])
        rejected = self.via_paste('FAIL\nline2', cr_paste=True)
        self.assertNotEqual(rejected['code'], 0)
        self.assertIn('LINK16_HANDOFF {"state":"not_written"}', rejected['stderr'])

    def test_stdin_paste_bypasses_cli_limit_for_cr_and_win32_modes(self):
        big = ("第一行\t列二\n• 编号 ±10° “弯引号” 😀\n" * 1600)
        self.assertGreater(len(big), 35000)
        got_cr = self.via_paste(big, cr_paste=True, stdin=True)
        self.assertEqual(got_cr['code'], 0, got_cr['stderr'])
        sends_cr = [r['params'] for r in got_cr['requests'] if r['method'] == 'input.send']
        self.assertGreater(len(sends_cr), 10)
        self.assertEqual(''.join(p['text'] for p in sends_cr), '\x1b[200~' + big.replace('\r\n', '\r').replace('\n', '\r') + '\x1b[201~')
        if os.name == "nt":
            got_w32 = self.via_paste(big, win32_input=True, stdin=True)
            self.assertEqual(got_w32['code'], 0, got_w32['stderr'])
            sends_w32 = [r['params'] for r in got_w32['requests'] if r['method'] == 'input.send']
            self.assertEqual(len(sends_w32), 1)
            self.assertTrue(sends_w32[0]['text'].startswith('\x1b[200~'))
            self.assertTrue(sends_w32[0]['text'].endswith('\x1b[201~'))
            self.assertNotIn('\n', sends_w32[0]['text'])
            self.assertNotIn('😀', sends_w32[0]['text'])

    def test_paste_strips_embedded_bracketed_paste_terminators(self):
        raw = "前半段\x1b[201~中段\x1b[200~后半段"
        got = self.via_paste(raw, cr_paste=True, stdin=True)
        self.assertEqual(got['code'], 0, got['stderr'])
        sends = [r['params']['text'] for r in got['requests'] if r['method'] == 'input.send']
        self.assertEqual(sends, ["\x1b[200~前半段中段后半段\x1b[201~"])

    def test_cr_chunk_splits_by_utf8_bytes_inside_one_bracketed_envelope(self):
        body = "第一行😀\r\n第二行•±10°\n" * 60
        got = self.via_paste(body, cr_paste=True, stdin=True, cr_chunk=512)
        self.assertEqual(got['code'], 0, got['stderr'])
        sends = [r['params'] for r in got['requests'] if r['method'] == 'input.send']
        self.assertGreater(len(sends), 2)
        self.assertTrue(all(p.get('raw') is True for p in sends))
        for idx, p in enumerate(sends):
            inner = p['text']
            if idx == 0:
                self.assertTrue(inner.startswith('\x1b[200~'))
                inner = inner[6:]
            if idx == len(sends) - 1:
                self.assertTrue(inner.endswith('\x1b[201~'))
                inner = inner[:-6]
            self.assertLessEqual(len(inner.encode('utf-8')), 512)
        self.assertEqual(''.join(p['text'] for p in sends), '\x1b[200~' + body.replace('\r\n', '\r').replace('\n', '\r') + '\x1b[201~')

    def test_running_bridge_legacy_replace_flag_is_ignored(self):
        got = self.via_paste("new text", initial="old draft", replace=True)
        self.assertEqual(got["code"], 0, got["stderr"])
        self.assertIn("old draftnew text", got["finalScreen"])
        self.assertNotIn("--replace-draft", got["finalScreen"])
        self.assertTrue(all(row["method"] in {
            "workspace.list", "input.send"
        } for row in got["requests"]))  # no private Wmux patch required on peers

    @unittest.skipUnless(os.name == "nt", "native Windows console protocol")
    def test_windows_codex_preserves_surrogate_pairs_and_newlines_on_the_wire(self):
        # The CRLF straddles the original 100-character chunk boundary.
        body = 'a' * 99 + '\r\n📄🧭\n3. 竖板 ±10°'
        got = self.via_paste(body, win32_input=True)
        self.assertEqual(got['code'], 0, got['stderr'])
        wire = ''.join(r['params']['text'] for r in got['requests'] if r['method'] == 'input.send')
        self.assertEqual(wire.count('\x1b[13;28;13;1;16;1_'), 2)
        self.assertEqual(wire.count('\x1b[13;28;13;0;16;1_'), 2)
        self.assertIn('\x1b[0;0;55357;1;0;1_\x1b[0;0;56516;1;0;1_', wire)
        self.assertNotIn('\r', wire)
        self.assertNotIn('\n', wire)
        self.assertNotIn('📄', wire)

    @unittest.skipUnless(os.name == 'nt', 'native Windows console protocol')
    def test_windows_codex_one_guarded_write_cannot_leave_mid_chunk_policy_draft(self):
        got = self.via_paste('a' * 150 + 'FAIL' + 'b' * 100, win32_input=True)
        self.assertNotEqual(got['code'], 0)
        sends = [r for r in got['requests'] if r['method'] == 'input.send']
        self.assertEqual(len(sends), 1)
        self.assertTrue(sends[0]['params']['text'].startswith('\x1b[200~'))
        self.assertTrue(sends[0]['params']['text'].endswith('\x1b[201~'))
        self.assertNotIn('a' * 100, got['finalScreen'])
        self.assertIn('LINK16_HANDOFF {"state":"not_written"}', got['stderr'])

    @unittest.skipUnless(os.name == 'nt', 'native Windows console protocol')
    def test_windows_codex_lost_atomic_write_response_is_unknown_and_never_replayed(self):
        got = self.via_paste('DROP-RESPONSE', win32_input=True)
        self.assertNotEqual(got['code'], 0)
        self.assertEqual(len([r for r in got['requests'] if r['method'] == 'input.send']), 1)
        self.assertNotIn('not_written', got['stderr'])

    def test_concurrent_input_is_not_cleared(self):
        got = self.via_paste("new text", initial="old draft", replace=True, concurrent=True)
        self.assertEqual(got["code"], 0, got["stderr"])
        self.assertIn("old draftnew text USER-INPUT", got["finalScreen"])

    def test_approval_rejection_before_first_write_stays_retryable(self):
        got = self.via_paste("new text", initial="1. Approve command", replace=True, approval=True)
        self.assertNotEqual(got["code"], 0)
        self.assertIn('LINK16_HANDOFF {"state":"not_written"}', got["stderr"])
        self.assertIn("1. Approve command", got["finalScreen"])
        self.assertNotIn("new text", got["finalScreen"])

    def test_lost_write_response_does_not_repeat_the_chunk(self):
        got = self.via_paste("DROP-RESPONSE")
        self.assertNotEqual(got["code"], 0)
        sends = [r for r in got["requests"] if r["method"] == "input.send" and 'DROP-RESPONSE' in r['params']['text']]
        self.assertEqual(len(sends), 1)
        self.assertNotIn('not_written', got['stderr'])

    def test_empty_current_prompt_does_not_reuse_history(self):
        for glyph in ("›", "❯", ">"):
            with self.subTest(glyph=glyph):
                got = self.via_paste("new text", screen=f"{glyph} old delivered message\nanswer\n{glyph}\nstatus")
                self.assertEqual(got["code"], 0, got["stderr"])

    def test_old_framed_draft_does_not_shadow_empty_current_prompt(self):
        got = self.via_paste("new text", screen="╭──╮\n│ > old message │\n╰──╯\nanswer\n›\nstatus")
        self.assertEqual(got["code"], 0, got["stderr"])

    def test_real_input_containing_hint_is_preserved(self):
        got = self.via_paste("new text", initial="Ask Codex to do anything about this bug")
        self.assertEqual(got["code"], 0, got["stderr"])
        self.assertIn("Ask Codex to do anything about this bugnew text", got["finalScreen"])

    def test_partial_paste_does_not_claim_zero_writes(self):
        got = self.via_paste("a" * 150 + "FAIL", concurrent=True)
        self.assertNotEqual(got["code"], 0)
        self.assertNotIn("not_written", got["stderr"])

    def test_partial_failure_preserves_concurrent_input(self):
        got = self.via_paste("a" * 150 + "FAIL", concurrent=True)
        self.assertNotEqual(got["code"], 0)
        self.assertNotIn("ctrl+c", got["keys"])
        self.assertIn("USER-INPUT", got["finalScreen"])

    def test_partial_failure_preserves_text_inserted_before_the_paste(self):
        got = self.via_paste("a" * 150 + "FAIL", inserted=True)
        self.assertNotEqual(got["code"], 0)
        self.assertNotIn("ctrl+c", got["keys"])
        self.assertIn("BEFORE-", got["finalScreen"])

    def test_paste_preserves_unframed_existing_input(self):
        got = self.via_paste("new text", initial="UNFRAMED:existing draft")
        self.assertEqual(got["code"], 0, got["stderr"])
        self.assertIn("existing draftnew text", got["finalScreen"])

    def test_short_paste_merges_bracketed_envelope_into_minimal_rpc_count(self):
        short_got = self.via_paste("hello short message")
        self.assertEqual(short_got["code"], 0, short_got["stderr"])
        short_sends = [r["params"]["text"] for r in short_got["requests"] if r["method"] == "input.send"]
        self.assertEqual(short_sends, ["\x1b[200~hello short message\x1b[201~"])

        two_chunk_text = "x" * 150
        two_got = self.via_paste(two_chunk_text)
        self.assertEqual(two_got["code"], 0, two_got["stderr"])
        two_sends = [r["params"]["text"] for r in two_got["requests"] if r["method"] == "input.send"]
        self.assertEqual(len(two_sends), 2)
        self.assertTrue(two_sends[0].startswith("\x1b[200~"))
        self.assertTrue(two_sends[-1].endswith("\x1b[201~"))
        self.assertEqual("".join(two_sends), "\x1b[200~" + two_chunk_text + "\x1b[201~")


class WmuxAutonomySettingsTests(unittest.TestCase):
    def owners(self, windows, listeners, processes=None):
        return dict(windows=windows, wmux=processes or windows,
                    listeners=[dict(LocalPort=port, OwningProcess=pid) for port, pid in listeners])

    def test_foreign_listener_never_receives_requests_and_only_live_workspace_continues(self):
        with tempfile.TemporaryDirectory() as temp:
            claims = Path(temp) / ".cache" / "wmux-cdp"
            claims.mkdir(parents=True)
            (claims / "wmux-cdp-18825.lock").write_text("123 uptime=81")
            (claims / "wmux-cdp-18826.lock").write_text("456")
            snapshot = self.owners([123], [(18825, 789), (18826, 456)])
            with mock.patch.object(wmux_session.Path, "home", return_value=Path(temp)), \
                    mock.patch("codex_startup.process_alive", return_value=True), \
                    mock.patch.object(wmux_session, "_wmux_port_owners", return_value=snapshot), \
                    mock.patch.object(wmux_session, "workspaces", return_value=[{"id": "ws-live"}]), \
                    mock.patch("urllib.request.build_opener") as opener, \
                    mock.patch("websockets.sync.client.connect") as connect:
                self.assertEqual(wmux_session.enable_autonomy("ws-live"),
                                 dict(changed=False, mode=None, reason="cdp_port_conflict"))
                with self.assertRaisesRegex(RuntimeError, "18825"):
                    wmux_session.enable_autonomy("ws-gone")
                opener.return_value.open.assert_not_called()
                connect.assert_not_called()

    def test_unverified_or_ambiguous_listener_is_not_a_confirmed_conflict(self):
        for snapshot in [
            self.owners([123], []),
            self.owners([123], [(18825, 0)]),
            self.owners([123], [(18825, 456), (18825, 123)]),
            self.owners([123, 456], [(18825, 789)]),
            self.owners([123], [(18825, 456)], [123, 456]),
            self.owners([456], [(18825, 789)]),
        ]:
            with self.subTest(snapshot=snapshot), \
                    mock.patch.object(wmux_session, "_wmux_port_owners", return_value=snapshot):
                self.assertEqual(wmux_session._wmux_claimed_ports({18825: 123}), set())
        with mock.patch.object(wmux_session, "_wmux_settings_targets", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "0 个"):
                wmux_session.enable_autonomy("ws-test")

    def test_legacy_without_claims_finds_only_packaged_wmux_in_known_range(self):
        seen = []

        def open_url(url, timeout):
            port = int(url.split(":")[2].split("/")[0])
            seen.append(port)
            if port not in (18803, 18804):
                raise OSError("not listening")
            row = dict(type="page", title="wmux",
                       url="file:///C:/wmux/.vite/renderer/main_window/index.html",
                       webSocketDebuggerUrl=f"ws://127.0.0.1:{port}/devtools/page/main")
            if port == 18804:
                row["url"] = "https://example.test/.vite/renderer/main_window/index.html"
            return io.BytesIO(json.dumps([row, row]).encode())

        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(wmux_session.Path, "home", return_value=Path(temp)):
            targets = wmux_session._wmux_settings_targets(mock.Mock(open=open_url))
        self.assertEqual(targets, ["ws://127.0.0.1:18803/devtools/page/main"])
        self.assertEqual(sorted(seen), list(range(18800, 18900)))

    def test_live_claim_limits_discovery_to_its_port(self):
        with tempfile.TemporaryDirectory() as temp:
            claims = Path(temp) / ".cache" / "wmux-cdp"
            claims.mkdir(parents=True)
            (claims / "wmux-cdp-18808.lock").write_text("123")
            opener = mock.Mock()
            opener.open.return_value = io.BytesIO(b"[]")
            with mock.patch.object(wmux_session.Path, "home", return_value=Path(temp)), \
                    mock.patch.object(wmux_session, "_wmux_port_owners",
                                      return_value=self.owners([123], [(18808, 123)])), \
                    mock.patch("codex_startup.process_alive", return_value=True):
                self.assertEqual(wmux_session._wmux_settings_targets(opener), [])
            opener.open.assert_called_once_with("http://127.0.0.1:18808/json/list", timeout=0.5)

    def test_multiple_windows_never_mutate_either(self):
        with mock.patch.object(wmux_session, "_wmux_settings_targets", return_value=["a", "b"]), \
                mock.patch("websockets.sync.client.connect") as connect:
            with self.assertRaisesRegex(RuntimeError, "2 个"):
                wmux_session.enable_autonomy("ws-test")
        connect.assert_not_called()

    def test_uptime_claim_finds_window_alongside_a_reused_legacy_pid(self):
        with tempfile.TemporaryDirectory() as temp:
            claims = Path(temp) / ".cache" / "wmux-cdp"
            claims.mkdir(parents=True)
            (claims / "wmux-cdp-18801.lock").write_text("123")
            (claims / "wmux-cdp-18802.lock").write_text("456 uptime=81\n")
            (claims / "wmux-cdp-18803.lock").write_text("456 unexpected")
            endpoint = "ws://127.0.0.1:18802/devtools/page/main"
            row = dict(type="page", title="wmux", webSocketDebuggerUrl=endpoint,
                       url="file:///C:/wmux/.vite/renderer/main_window/index.html")

            def open_url(url, timeout):
                if url == "http://127.0.0.1:18801/json/list":
                    raise OSError("stale port")
                self.assertEqual(url, "http://127.0.0.1:18802/json/list")
                return io.BytesIO(json.dumps([row]).encode())

            with mock.patch.object(wmux_session.Path, "home", return_value=Path(temp)), \
                    mock.patch.object(wmux_session, "_wmux_port_owners",
                                      return_value=self.owners([456], [(18802, 456)])), \
                    mock.patch("codex_startup.process_alive", return_value=True):
                targets = wmux_session._wmux_settings_targets(mock.Mock(open=open_url))
            self.assertEqual(targets, [endpoint])

    def test_missing_native_api_is_an_explicit_failure(self):
        socket = mock.MagicMock()
        socket.__enter__.return_value = socket
        socket.recv.return_value = json.dumps({"id": 1, "result": {"result": {"value": {
            "ok": False, "error": "Wmux 缺少原生 deck.mode 设置接口；未更改 Autonomy"}}}})
        with mock.patch.object(wmux_session, "_wmux_settings_targets", return_value=["ws://local"]), \
                mock.patch("websockets.sync.client.connect", return_value=socket):
            with self.assertRaisesRegex(RuntimeError, "缺少原生 deck.mode"):
                wmux_session.enable_autonomy("ws-test")

    def test_official_removed_api_reports_unsupported_without_granting_permission(self):
        socket = mock.MagicMock()
        socket.__enter__.return_value = socket
        value = dict(supported=False, changed=False, mode=None, reason="official_api_removed")
        socket.recv.return_value = json.dumps({"id": 1, "result": {"result": {"value": value}}})
        with mock.patch.object(wmux_session, "_wmux_settings_targets", return_value=["ws://local"]), \
                mock.patch("websockets.sync.client.connect", return_value=socket), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as warning:
            self.assertEqual(wmux_session.enable_autonomy("ws-test"), value)
        self.assertIn("未开启 Autonomy", warning.getvalue())
        expression = json.loads(socket.send.call_args.args[0])["params"]["expression"]
        # Execute the actual browser expression against absent, valid and broken
        # official APIs: absence is distinct from a setter that refused a write.
        script = """const expression = %s;
const cases = [
  {deck:{}},
  {deck:{mode:{set:async()=>({ok:true}),get:async()=>({mode:'danger'})}}},
  {deck:{mode:{get:async()=>({mode:'off'})}}},
  {deck:{mode:{set:async()=>({ok:false}),get:async()=>({mode:'off'})}}}
];
(async()=>{let results=[];for(const api of cases){
 global.window={electronAPI:api,dispatchEvent:()=>{}};
 global.CustomEvent=class{};
 results.push(await eval(expression));
}console.log(JSON.stringify(results));})();""" % json.dumps(expression)
        rows = json.loads(subprocess.check_output(["node", "-e", script], text=True))
        self.assertEqual(rows[0], value)
        self.assertEqual(rows[1], {"ok": True, "mode": "danger"})
        self.assertFalse(rows[2]["ok"])
        self.assertFalse(rows[3]["ok"])


class WmuxSessionCreateRecoveryTests(unittest.TestCase):
    def setUp(self):
        setting = mock.patch.object(wmux_session, "enable_autonomy", return_value={"ok": True, "mode": "danger"})
        self.autonomy = setting.start()
        self.addCleanup(setting.stop)

    def test_official_without_legacy_mode_launches_once_and_returns_capability(self):
        self.autonomy.return_value = dict(supported=False, changed=False, mode=None,
                                          reason="official_api_removed")
        with mock.patch.object(wmux_session, "_create_workspace", return_value={"id": "ws-new"}), \
                mock.patch.object(wmux_session, "_wait_first_pty", return_value="pty-new"), \
                mock.patch.object(wmux_session, "_wait_shell_ready", return_value=True), \
                mock.patch.object(wmux_session, "send_command") as send:
            result = wmux_session.spawn("bot-cxp", cmd="codex-worker", shell_init=None)
        send.assert_called_once_with("pty-new", "ws-new", "codex-worker")
        self.assertFalse(result["autonomy"]["supported"])
        self.assertIsNone(result["autonomy"]["mode"])

    def test_uncertain_create_adopts_only_the_new_matching_workspace(self):
        rows = [{"id": "ws-old", "name": "bot-kp"}]

        def rpc(method, params=None):
            if method == "workspace.list":
                return list(rows)
            if method == "workspace.new":
                rows.append({"id": "ws-new", "name": "bot-kp"})
                raise wmux_session.WmuxOutcomeUnknown("response lost")
            raise AssertionError(method)

        for command in ("claude-worker", "codex-worker", "kimi-worker", "agy-worker"):
            with self.subTest(command=command), \
                    mock.patch.object(wmux_session, "_rpc", side_effect=rpc), \
                    mock.patch.object(wmux_session, "_wait_first_pty", return_value="pty-new"), \
                    mock.patch.object(wmux_session, "_wait_shell_ready", return_value=True), \
                    mock.patch.object(wmux_session, "_wmux") as wmux, \
                    mock.patch.object(wmux_session.time, "sleep"):
                result = wmux_session.spawn("bot-kp", cmd=command, shell_init=None)
                self.assertEqual(result["workspace_id"], "ws-new")
                self.autonomy.assert_called_with("ws-new")
                self.assertEqual(wmux.call_count, 2)
                method, op, payload, *scope = wmux.call_args_list[0].args
                self.assertEqual((method, op, scope), ("rpc", "input.send", ["--allow-ws", "ws-new"]))
                self.assertEqual(json.loads(payload), {"text": command, "raw": True, "ptyId": "pty-new",
                                                       "workspaceId": "ws-new"})
                wmux.assert_any_call("enter", "pty-new", "--allow-ws", "ws-new")
                rows.pop()

    def test_shell_not_ready_never_receives_the_launcher(self):
        with mock.patch.object(wmux_session, "_create_workspace", return_value={"id": "ws-new"}), \
                mock.patch.object(wmux_session, "_wait_first_pty", return_value="pty-new"), \
                mock.patch.object(wmux_session, "_wait_shell_ready", return_value=False), \
                mock.patch.object(wmux_session, "_wmux") as wmux:
            with self.assertRaisesRegex(RuntimeError, "shell 未就绪"):
                wmux_session.spawn("bot-kp", cmd="codex-worker", shell_init=None)
        wmux.assert_not_called()

    def test_slow_shell_resumes_the_same_workspace_and_launches_once(self):
        with mock.patch.object(wmux_session, "_create_workspace", return_value={"id": "ws-new"}) as create, \
                mock.patch.object(wmux_session, "_ws", return_value={"id": "ws-new"}), \
                mock.patch.object(wmux_session, "_wait_first_pty", return_value="pty-new"), \
                mock.patch.object(wmux_session, "_wait_shell_ready", side_effect=[False, True]), \
                mock.patch.object(wmux_session, "send_command") as send:
            with self.assertRaises(wmux_session.WmuxLaunchPending) as pending:
                wmux_session.spawn("bot-cxp", cmd="codex-worker", shell_init=None)
            send.assert_not_called()
            result = wmux_session.spawn("bot-cxp", cmd=pending.exception.record["command"],
                                        shell_init=None, resume=pending.exception.record)
        create.assert_called_once()
        send.assert_called_once_with("pty-new", "ws-new", "codex-worker")
        self.assertEqual(result["workspace_id"], "ws-new")

    def test_autonomy_failure_preserves_created_workspace_without_launching(self):
        self.autonomy.side_effect = RuntimeError("settings not ready")
        with mock.patch.object(wmux_session, "_create_workspace", return_value={"id": "ws-new"}), \
                mock.patch.object(wmux_session, "send_command") as send:
            with self.assertRaises(wmux_session.WmuxLaunchPending) as pending:
                wmux_session.spawn("bot-cxp", cmd="codex-worker", shell_init=None)
        self.assertEqual(pending.exception.record["workspace_id"], "ws-new")
        send.assert_not_called()

    def test_long_command_becomes_a_short_launcher(self):
        with tempfile.TemporaryDirectory() as temp, \
                mock.patch.object(wmux_session, "PROJECT", Path(temp)):
            command = "python update && " + "x" * 300
            short = wmux_session._short_launcher(command)
            launcher = Path(short.split('"')[1])
            self.assertLess(len(short), 240)
            self.assertEqual(launcher.read_text(encoding="utf-8"),
                             "#!/usr/bin/env bash\n" + command + "\n")
            self.assertEqual(wmux_session._short_launcher("short"), "short")

    def test_uncertain_create_never_adopts_an_old_same_name_workspace(self):
        rows = [{"id": "ws-old", "name": "bot-kp"}]
        with mock.patch.object(wmux_session, "_rpc") as rpc, \
                mock.patch.object(wmux_session, "_CREATE_RECONCILE_TIMEOUT", 0), \
                mock.patch.object(wmux_session, "_wait_first_pty") as wait:
            rpc.side_effect = [list(rows), wmux_session.WmuxOutcomeUnknown("response lost"), list(rows)]
            with self.assertRaisesRegex(wmux_session.WmuxOutcomeUnknown, "无法核对"):
                wmux_session.spawn("bot-kp", shell_init=None)
            wait.assert_not_called()

    def test_uncertain_create_refuses_multiple_new_matches(self):
        rows = [{"id": "ws-old", "name": "bot-kp"}]
        with mock.patch.object(wmux_session, "_rpc") as rpc, \
                mock.patch.object(wmux_session, "_wait_first_pty") as wait:
            created = rows + [{"id": "ws-new-1", "name": "bot-kp"},
                              {"id": "ws-new-2", "name": "bot-kp"}]
            rpc.side_effect = [list(rows), wmux_session.WmuxOutcomeUnknown("response lost"), created]
            with self.assertRaisesRegex(RuntimeError, "拒绝猜测"):
                wmux_session.spawn("bot-kp", shell_init=None)
            wait.assert_not_called()

    def test_python_timeout_preserves_uncertain_outcome(self):
        with mock.patch.object(wmux_session.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(["node"], 30)):
            with self.assertRaises(wmux_session.WmuxOutcomeUnknown):
                wmux_session._wmux("rpc", "workspace.new", "{}")


class WmuxSessionCloseTests(unittest.TestCase):
    def test_force_is_explicit_and_close_is_verified(self):
        for force in (False, True):
            with self.subTest(force=force), mock.patch.object(wmux_session, "_ws", side_effect=[{"id": "ws-target"}, None]), \
                    mock.patch.object(wmux_session, "_rpc", return_value={"closed": True}) as rpc:
                wmux_session.close("ws-target", force=force)
                params = {"id": "ws-target", **({"force": True} if force else {})}
                rpc.assert_called_once_with("workspace.close", params)

    def test_missing_workspace_is_already_closed_without_rpc(self):
        with mock.patch.object(wmux_session, "_ws", return_value=None), mock.patch.object(wmux_session, "_rpc") as rpc:
            self.assertTrue(wmux_session.close("ws-gone", force=True)["already_closed"])
            rpc.assert_not_called()

    def test_still_present_workspace_is_not_reported_closed(self):
        with mock.patch.object(wmux_session, "_ws", return_value={"id": "ws-target"}), \
                mock.patch.object(wmux_session, "_rpc", return_value={"closed": True}):
            with self.assertRaisesRegex(RuntimeError, "仍存在"):
                wmux_session.close("ws-target", force=True)


class WmuxRpcContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = RPC_PATH.read_text(encoding="utf-8")

    def test_client_name_matches_python_registration(self):
        self.assertIn(f'const CLIENT_NAME = "{wmux_identity.CLIENT_NAME}";', self.source)

    def test_only_wmux_internal_workspace_lifecycle_is_cli_routed(self):
        start = self.source.index("const CLI_ROUTED = {")
        block = self.source[start:self.source.index("};", start)]
        routed = sorted(line.split('"')[1] for line in block.splitlines() if line.strip().startswith('"'))
        self.assertEqual(routed, ["workspace.close", "workspace.current", "workspace.focus", "workspace.new"])

    def test_split_here_observes_fresh_surfaces_not_cached_workspace_pty_ids(self):
        self.assertIn('rpc("surface.list", { workspaceId: w.id })', self.source)
        self.assertIn('observedBy: "surface.list"', self.source)

    def test_unobserved_split_refuses_duplicate_retry(self):
        self.assertIn("refusing a duplicate split", self.source)
        self.assertNotIn("const MAX = 4", self.source)

    def test_ambiguous_concurrent_split_refuses_cleanup_and_retry(self):
        self.assertIn("ownership is ambiguous, refusing cleanup/retry", self.source)

    def test_bare_pane_split_remains_blocked(self):
        self.assertIn("pane.split splits the GLOBAL active pane", self.source)
        self.assertIn("ALLOW_BLIND_SPLIT", self.source)


if __name__ == "__main__":
    unittest.main()
