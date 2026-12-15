"""Unit tests for four-platform 0-seat anti-self-execution guard & PreToolUse hook."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import zero_seat_guard as zsg  # noqa: E402

ZERO_SEATS = {"tb26-baseball", "tx26-3d-model"}
HOOK_SCRIPT = ROOT / "feishu" / "hooks" / "bridge_zero_seat_pretool.py"


def test_non_zero_seat_bots_are_never_restricted():
    for bot in ("tb26-link16", "tb26-baseball-4", "tx26-link16", ""):
        res = zsg.evaluate_tool_call(
            bot, "run_command", {"CommandLine": "git log -n 5"}, zero_seats=ZERO_SEATS, mode="enforce"
        )
        assert res["allow"] is True
        assert res["zero_seat"] is False


def test_zero_seat_allows_all_legitimate_coordination_commands_and_files():
    allowed_cmds = [
        'python "C:/410_VibeCoding/Post/link16-agent-infra/feishu/session_work.py" decide --turn-key k --action keep',
        'python feishu/send_feishu_msg.py --bot tb26-baseball --to-agent tb26-link16 --text "阶段1；核对 | 回报"',
        'python feishu/send_feishu_media.py --bot tb26-baseball --media "C:/tmp/fig1.png" --media "C:/tmp/fig2.png" --check-size --json',
        'python feishu/send_feishu_media.py --bot tb26-baseball --media "C:/tmp/fig1.png" --receipt "C:/tmp/scratch/media-receipt.json"',
        'python feishu/bot_control.py inspect --target tb26-baseball-4',
        'python feishu/bridge_history.py --bot tb26-baseball-8 --recent 10',
        'python feishu/proactive_workbench_sync.py status --bot tb26-baseball',
        'cd C:/410_VibeCoding/Post/link16-agent-infra; python feishu/_state/proactive/tb26-baseball/runs/20261125-evening-workbench/refresh-board.py',
        'python feishu/text_lint.py C:/tmp/scratch/draft.md --review',
        'python feishu/agent_profile_cli.py platforms',
    ]
    for cmd in allowed_cmds:
        res = zsg.evaluate_tool_call(
            "tb26-baseball", "run_command", {"CommandLine": cmd}, zero_seats=ZERO_SEATS, mode="enforce"
        )
        assert res["allow"] is True, f"expected allow for: {cmd} -> {res}"

    allowed_writes = [
        "C:/410_VibeCoding/OBSBOT/OBSBOT-baseball/docs/PLAN-890-proactive.md",
        "C:/Users/remo/.gemini/antigravity-cli/brain/cid/scratch/brief_link16_1840.md",
        "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/proactive/tb26-baseball/workbench.json",
    ]
    for path in allowed_writes:
        res = zsg.evaluate_tool_call(
            "tb26-baseball", "write_file", {"Path": path}, zero_seats=ZERO_SEATS, mode="enforce"
        )
        assert res["allow"] is True, f"expected allow write for: {path}"

    allowed_reads = [
        "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/bridge-inbox-tb26-baseball-abc123.txt",
        "C:/410_VibeCoding/Post/link16-agent-infra/docs/SOP-150-proactive-agent-loop.md",
        "C:/Users/remo/.gemini/antigravity-cli/brain/cid/scratch/brief.md",
    ]
    for path in allowed_reads:
        res = zsg.evaluate_tool_call(
            "tb26-baseball", "read_file", {"Path": path}, zero_seats=ZERO_SEATS, mode="enforce"
        )
        assert res["allow"] is True, f"expected allow read for: {path}"


def test_zero_seat_blocks_self_research_code_edit_history_and_chained_smuggling():
    blocked_cases = [
        ("search_web", {"query": "antigravity sandbox"}),
        ("WebSearch", {"query": "feishu api"}),
        ("Grep", {"pattern": "TODO", "path": "feishu/"}),
        ("Glob", {"pattern": "**/*.py"}),
        ("read_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/feishu_bridge.py"}),
        ("Read", {"file_path": "C:/410_VibeCoding/OBSBOT/OBSBOT-baseball/docs/PRD-124.html"}),
        ("edit_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/feishu_bridge.py"}),
        ("Write", {"file_path": "C:/Users/remo/scratch/exploit.py"}),
        ("apply_patch", {"input": "*** Begin Patch\n*** Update File: feishu/feishu_bridge.py\n@@\n*** End Patch"}),
        ("run_command", {"CommandLine": "git log -n 20"}),
        ("Bash", {"command": "python -c 'import pathlib; print(list(pathlib.Path().iterdir()))'"}),
        ("exec_command", {"cmd": "python feishu/session_work.py show && git diff"}),
        ("run_command", {"CommandLine": "python feishu/text_lint.py $(whoami)"}),
        ("run_command", {"CommandLine": "python feishu/feishu_bridge.py status"}),
        ("run_command", {"CommandLine": 'python feishu/send_feishu_media.py --bot tb26-baseball --media "C:/tmp/fig1.png" --check-size && git status'}),
        ("run_command", {"CommandLine": "python scripts/business_job.py --run"}),
    ]
    for tool, args in blocked_cases:
        res = zsg.evaluate_tool_call(
            "tb26-baseball", tool, args, zero_seats=ZERO_SEATS, mode="enforce"
        )
        assert res["allow"] is False, f"expected deny for {tool} {args}"
        assert res["action"] == "deny"
        assert "0号位防自做约束" in res["reason"]


def test_warn_and_off_modes():
    warn_res = zsg.evaluate_tool_call(
        "tx26-3d-model", "Grep", {"pattern": "x"}, zero_seats=ZERO_SEATS, mode="warn"
    )
    assert warn_res["allow"] is True
    assert warn_res["action"] == "warn"

    off_res = zsg.evaluate_tool_call(
        "tx26-3d-model", "Grep", {"pattern": "x"}, zero_seats=ZERO_SEATS, mode="off"
    )
    assert off_res["allow"] is True
    assert off_res["action"] == "allow"


@pytest.mark.parametrize(
    "runtime,payload,expect_rc,expect_key",
    [
        ("agy", {"toolCall": {"name": "search_web", "args": {"query": "x"}}}, 0, '"decision": "deny"'),
        ("agy", {"toolCall": {"name": "run_command", "args": {"CommandLine": "git diff"}}}, 0, '"decision": "deny"'),
        ("claude", {"tool_name": "Grep", "tool_input": {"pattern": "x"}}, 0, '"permissionDecision": "deny"'),
        ("codex", {"tool_name": "PowerShell", "tool_input": {"command": "git status"}}, 2, '"decision": "block"'),
        ("kimi", {"client_type": "kimi_code_cli", "tool_name": "ReadFile", "tool_input": {"path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/feishu_bridge.py"}}, 2, ""),
        ("kimi", {"client_type": "kimi_code_cli", "tool_name": "StrReplaceFile", "tool_input": {"path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/feishu_bridge.py"}}, 2, ""),
    ],
)
def test_unified_pretool_hook_enforces_across_all_4_platforms(tmp_path, runtime, payload, expect_rc, expect_key):
    env = os.environ.copy()
    env["FEISHU_BRIDGE_SESSION"] = "tb26-baseball"
    env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(tmp_path)
    env["LINK16_ZERO_SEAT_GUARD"] = "enforce"
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT), "--runtime", runtime],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert proc.returncode == expect_rc
    if expect_key:
        assert expect_key in proc.stdout
    if runtime == "kimi":
        assert "0号位防自做约束" in proc.stderr
    audit = tmp_path / "zero-seat-audit-tb26-baseball.jsonl"
    assert audit.is_file()
    lines = [json.loads(ln) for ln in audit.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    assert lines[0]["runtime"] == runtime
    assert lines[0]["action"] == "deny"


def test_unified_pretool_hook_allows_agy_coord_command_with_real_args_key(tmp_path):
    env = os.environ.copy()
    env["FEISHU_BRIDGE_SESSION"] = "tb26-baseball"
    env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT), "--runtime", "agy"],
        input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": "python feishu/proactive_dispatch.py status"}}}),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {"decision": "allow"}
    assert not (tmp_path / "zero-seat-audit-tb26-baseball.jsonl").exists()


def test_unified_pretool_hook_allows_non_zero_seat_on_agy(tmp_path):
    env = os.environ.copy()
    env["FEISHU_BRIDGE_SESSION"] = "tb26-link16"
    env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT), "--runtime", "agy"],
        input=json.dumps({"toolCall": {"name": "search_web", "args": {"query": "ok"}}}),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout) == {"decision": "allow"}
    assert not (tmp_path / "zero-seat-audit-tb26-link16.jsonl").exists()


def test_tb25_zero_seat_allows_content_workbench_and_blocks_self_execution():
    seats = {"tb25-lab-0"}
    assert zsg.evaluate_tool_call(
        "tb25-lab-0",
        "run_command",
        {"CommandLine": 'python "D:/410_VibeCoding/Post/tools/refresh_content_workbench.py"'},
        zero_seats=seats,
        mode="enforce",
    )["allow"] is True
    assert zsg.evaluate_tool_call(
        "tb25-lab-0",
        "write_file",
        {"Path": "D:/410_VibeCoding/Post/tools/link16-agent-infra/feishu/_state/proactive/tb25-content/workbench.json"},
        zero_seats=seats,
        mode="enforce",
    )["allow"] is True
    assert zsg.evaluate_tool_call(
        "tb25-lab-0",
        "run_command",
        {"CommandLine": "git log -n 5"},
        zero_seats=seats,
        mode="enforce",
    )["allow"] is False


def test_zero_seat_allows_own_inbox_attachments_readonly_and_blocks_other_bots_or_traversal(tmp_path):
    allowed_own_inbox = [
        ("read_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball/20260826/img_v3_0213_abc.jpg"}),
        ("read_file", {"Path": r"C:\410_VibeCoding\Post\link16-agent-infra\feishu\_state\inbox\tb26-baseball\20260826\photo.png"}),
        ("Read", {"file_path": "feishu/_state/inbox/tb26-baseball/20260826/spec.pdf"}),
        ("ReadFile", {"path": "./feishu/_state/inbox/tb26-baseball/20260826/note.txt"}),
        ("ReadMediaFile", {"path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball/20260826/img.webp"}),
        ("view_image", {"path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/TB26-BASEBALL/20260826/shot.png"}),
    ]
    for tool, args in allowed_own_inbox:
        res = zsg.evaluate_tool_call("tb26-baseball", tool, args, zero_seats=ZERO_SEATS, mode="enforce")
        assert res["allow"] is True, f"expected allow for own inbox read {tool} {args} -> {res}"

    blocked_cases = [
        ("read_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball-4/20260826/img.jpg"}),
        ("read_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball-zhen/20260826/img.jpg"}),
        ("read_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-link16/20260826/img.png"}),
        ("view_image", {"path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-link16/20260826/img.png"}),
        ("ReadMediaFile", {"path": "feishu/_state/inbox/tb26-baseball-2/20260826/a.jpg"}),
        ("read_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball/../tb26-link16/20260826/secret.jpg"}),
        ("read_file", {"Path": r"C:\410_VibeCoding\Post\link16-agent-infra\feishu\_state\inbox\tb26-baseball\20260826\..\..\tb26-baseball-4\a.jpg"}),
        ("read_file", {"Path": "feishu/_state/inbox/tb26-baseball/../../../feishu_bridge.py"}),
        ("read_file", {"Path": "../feishu/_state/inbox/tb26-baseball/20260826/img.jpg"}),
        ("read_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball"}),
        ("write_file", {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball/20260826/note.txt"}),
        ("edit_file", {"Path": "feishu/_state/inbox/tb26-baseball/20260826/note.md"}),
        ("Write", {"file_path": "feishu/_state/inbox/tb26-baseball/20260826/inject.json"}),
        ("apply_patch", {"input": "*** Begin Patch\n*** Add File: feishu/_state/inbox/tb26-baseball/20260826/x.txt\n+hi\n*** End Patch"}),
    ]
    for tool, args in blocked_cases:
        res = zsg.evaluate_tool_call("tb26-baseball", tool, args, zero_seats=ZERO_SEATS, mode="enforce")
        assert res["allow"] is False, f"expected deny for {tool} {args} -> {res}"
        assert res["action"] == "deny"

    env = os.environ.copy()
    env["FEISHU_BRIDGE_SESSION"] = "tb26-baseball"
    env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(tmp_path)
    env["LINK16_ZERO_SEAT_GUARD"] = "enforce"
    allow_proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT), "--runtime", "agy"],
        input=json.dumps({
            "toolCall": {
                "name": "read_file",
                "args": {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball/20260826/img_v3_demo.jpg"},
            }
        }),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert allow_proc.returncode == 0
    assert json.loads(allow_proc.stdout) == {"decision": "allow"}
    assert not (tmp_path / "zero-seat-audit-tb26-baseball.jsonl").exists()

    deny_proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT), "--runtime", "agy"],
        input=json.dumps({
            "toolCall": {
                "name": "read_file",
                "args": {"Path": "C:/410_VibeCoding/Post/link16-agent-infra/feishu/_state/inbox/tb26-baseball-4/20260826/img_v3_other.jpg"},
            }
        }),
        capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
    )
    assert deny_proc.returncode == 0
    assert json.loads(deny_proc.stdout)["decision"] == "deny"
    assert (tmp_path / "zero-seat-audit-tb26-baseball.jsonl").is_file()


@pytest.mark.parametrize(
    "runtime,tool_key,tool_name,arg_key",
    [
        ("agy", "toolCall", "run_command", "CommandLine"),
        ("claude", "flat", "Bash", "command"),
        ("codex", "flat", "PowerShell", "command"),
        ("kimi", "kimi", "Shell", "command"),
    ],
)
def test_unified_pretool_hook_allows_send_feishu_media_across_all_4_platforms(
    tmp_path, runtime, tool_key, tool_name, arg_key
):
    env = os.environ.copy()
    env["FEISHU_BRIDGE_SESSION"] = "tb26-baseball"
    env["FEISHU_BRIDGE_OUTBOX_DIR"] = str(tmp_path)
    env["LINK16_ZERO_SEAT_GUARD"] = "enforce"
    cmds = [
        'python feishu/send_feishu_media.py --bot tb26-baseball --media "C:/tmp/a.png" --media "C:/tmp/b.png" --check-size --json',
        'python "C:/410_VibeCoding/Post/link16-agent-infra/feishu/send_feishu_media.py" --bot tb26-baseball --media "C:/tmp/a.png" --receipt "C:/tmp/scratch/r.json"',
    ]
    for cmd in cmds:
        if tool_key == "toolCall":
            payload = {"toolCall": {"name": tool_name, "args": {arg_key: cmd}}}
        elif tool_key == "kimi":
            payload = {"client_type": "kimi_code_cli", "tool_name": tool_name, "tool_input": {arg_key: cmd}}
        else:
            payload = {"tool_name": tool_name, "tool_input": {arg_key: cmd}}
        proc = subprocess.run(
            [sys.executable, str(HOOK_SCRIPT), "--runtime", runtime],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=15,
        )
        assert proc.returncode == 0, f"{runtime} failed: {proc.stdout} {proc.stderr}"
        if runtime == "agy":
            assert json.loads(proc.stdout) == {"decision": "allow"}
        else:
            assert proc.stdout.strip() == ""
            assert proc.stderr.strip() == ""
    assert not (tmp_path / "zero-seat-audit-tb26-baseball.jsonl").exists()


def test_send_feishu_media_preserves_plan920_cross_bot_identity_isolation(tmp_path):
    media_script = ROOT / "feishu" / "send_feishu_media.py"
    img = tmp_path / "sample.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    for caller, target_bot in (
        ("tb26-baseball-8", "tb26-baseball"),
        ("tb26-baseball", "tb26-baseball-8"),
    ):
        env = os.environ.copy()
        env["FEISHU_BRIDGE_SESSION"] = caller
        env["PYTHONIOENCODING"] = "utf-8"
        blocked = subprocess.run(
            [sys.executable, str(media_script), "--bot", target_bot, "--media", str(img), "--check-size", "--json"],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=30,
        )
        blob = (blocked.stdout or "") + (blocked.stderr or "")
        assert blocked.returncode != 0
        assert "身份越界" in blob

    self_env = os.environ.copy()
    self_env["FEISHU_BRIDGE_SESSION"] = "tb26-baseball"
    self_env["PYTHONIOENCODING"] = "utf-8"
    allowed = subprocess.run(
        [sys.executable, str(media_script), "--bot", "tb26-baseball", "--media", str(img), "--check-size", "--json"],
        capture_output=True, text=True, encoding="utf-8", env=self_env, timeout=30,
    )
    assert allowed.returncode == 0, f"expected self check-size pass: {allowed.stdout} {allowed.stderr}"
    data = json.loads(allowed.stdout)
    assert data["ok"] is True
    assert data["items"][0]["msg_type"] == "image"
    assert data["items"][0]["status"] == "ok"
