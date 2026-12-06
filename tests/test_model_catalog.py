import json
from pathlib import Path
import sys

import pytest

FEISHU_DIR = Path(__file__).resolve().parents[1] / "feishu"
if str(FEISHU_DIR) not in sys.path:
    sys.path.insert(0, str(FEISHU_DIR))

import agent_runtime
import bot_control
import bridge_effort
import bridge_effort_control
import model_catalog


SAMPLE_AGY_STDOUT = "\n".join([
    "gemini-4-neon-low\t\x1b[2mGemini 4 Neon (Low)\x1b[0m",
    "gemini-4-neon-medium\tGemini 4 Neon (Medium)",
    "gemini-4-neon-high\tGemini 4 Neon (High)",
    "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)",
    "gemini-4-carbon-low\tGemini 4 Carbon (Low)",
    "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)",
    "gemini-4-carbon-high\tGemini 4 Carbon (High)",
    "orchestrator-neon\tOrchestrator (Neon)",
])


def _write_codex_home(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    cache = {
        "models": [
            {
                "slug": "gpt-6.2-astra",
                "display_name": "gpt-6.2-astra",
                "visibility": "list",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "medium"},
                    {"effort": "high"},
                    {"effort": "xhigh"},
                    {"effort": "ultra"},
                ],
            },
            {
                "slug": "gpt-hidden-internal",
                "display_name": "gpt-hidden-internal",
                "visibility": "hide",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [{"effort": "medium"}],
            },
            {
                "slug": "gpt-5.4-mini",
                "display_name": "gpt-5.4-mini",
                "visibility": "list",
                "default_reasoning_level": "medium",
                "supported_reasoning_levels": [
                    {"effort": "low"},
                    {"effort": "medium"},
                    {"effort": "high"},
                ],
            },
        ]
    }
    (home / "models_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    (home / "config.toml").write_text(
        'model = "gpt-6.2-astra"\nmodel_reasoning_effort = "high"\n',
        encoding="utf-8",
    )


def _write_claude_home(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    claude_json = {
        "additionalModelOptionsCache": [
            {"value": "claude-opus-4-6", "label": "Opus 4.6", "disabled": False},
            {"value": "claude-legacy-disabled", "label": "Legacy", "disabled": True},
        ]
    }
    settings = {
        "model": "claude-opus-4-6",
        "effortLevel": "high",
        "modelSettings": {"claude-opus-4-6": {"effortLevel": "xhigh"}},
    }
    (home / ".claude.json").write_text(json.dumps(claude_json), encoding="utf-8")
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")


def _write_kimi_home(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    toml_text = (
        'default_model = "kimi-for-coding"\n\n'
        '[models."kimi-for-coding"]\n'
        'display_name = "Kimi For Coding"\n'
        'default_effort = "high"\n'
        'support_efforts = ["low", "medium", "high"]\n\n'
        '[models."kimi-lite"]\n'
        'display_name = "Kimi Lite"\n'
        'support_efforts = []\n'
    )
    (home / "config.toml").write_text(toml_text, encoding="utf-8")


def test_agy_catalog_dynamic_grouping_and_strict_allowlist(tmp_path: Path, monkeypatch):
    agy_home = tmp_path / ".gemini"
    cli_dir = agy_home / "antigravity-cli"
    cli_dir.mkdir(parents=True, exist_ok=True)
    (cli_dir / "settings.json").write_text(
        json.dumps({"model": "gemini-4-neon-medium"}), encoding="utf-8"
    )
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_text("", encoding="utf-8")

    class _Proc:
        returncode = 0
        stdout = SAMPLE_AGY_STDOUT
        stderr = ""

    monkeypatch.setattr(model_catalog.subprocess, "run", lambda *a, **k: _Proc())
    catalog = model_catalog.fetch_catalog("agy", agy_home, agy_exe=fake_exe)
    assert catalog["runtime"] == "agy"
    assert len(catalog["models"]) == 3
    neon = catalog["models"][0]
    carbon = catalog["models"][1]
    orch = catalog["models"][2]
    assert neon["display_name"] == "Gemini 4 Neon"
    assert neon["efforts"] == ["low", "medium", "high", "xhigh"]
    assert neon["variant_ids"]["xhigh"] == "gemini-4-neon-xhigh"
    assert carbon["efforts"] == ["low", "medium", "high"]
    assert orch["efforts"] == []

    sel = model_catalog.resolve_selection(catalog, "1", "4")
    assert sel["model"] == "gemini-4-neon-xhigh"
    assert sel["effort"] == "xhigh"

    sel_variant = model_catalog.resolve_command_tokens(catalog, ["gemini-4-neon-high"])
    assert sel_variant["complete"] is True
    assert sel_variant["model"] == "gemini-4-neon-high"
    assert sel_variant["effort"] == "high"

    sel_extra = model_catalog.resolve_command_tokens(catalog, ["Gemini", "4", "Neon", "extra", "high"])
    assert sel_extra["complete"] is True
    assert sel_extra["model"] == "gemini-4-neon-xhigh"

    partial = model_catalog.resolve_command_tokens(catalog, ["1"], allow_partial=True)
    assert partial["complete"] is False
    assert partial["model_entry"]["display_name"] == "Gemini 4 Neon"

    non_partial = model_catalog.resolve_command_tokens(catalog, ["1"], allow_partial=False)
    assert non_partial["complete"] is True
    assert non_partial["model"] == "gemini-4-neon-high"

    with pytest.raises(model_catalog.SelectionError):
        model_catalog.resolve_selection(catalog, "Gemini 4 Carbon", "xhigh")

    with pytest.raises(model_catalog.SelectionError):
        model_catalog.resolve_selection(catalog, "Orchestrator (Neon)", "high")

    with pytest.raises(model_catalog.SelectionError):
        model_catalog.resolve_selection(catalog, "gemini-99-typo", "high")


def test_codex_claude_kimi_dynamic_catalogs(tmp_path: Path):
    codex_home = tmp_path / "codex"
    _write_codex_home(codex_home)
    c_cat = model_catalog.fetch_catalog("codex", codex_home)
    slugs = [m["id"] for m in c_cat["models"]]
    assert slugs == ["gpt-6.2-astra", "gpt-5.4-mini"]
    assert "ultra" in c_cat["models"][0]["efforts"]
    assert c_cat["default_model"] == "gpt-6.2-astra"
    assert c_cat["default_effort"] == "high"
    with pytest.raises(model_catalog.SelectionError):
        model_catalog.resolve_selection(c_cat, "gpt-5.4-mini", "ultra")

    claude_home = tmp_path / "claude"
    _write_claude_home(claude_home)
    cl_cat = model_catalog.fetch_catalog("claude", claude_home)
    cl_ids = [m["id"] for m in cl_cat["models"]]
    assert "claude-opus-4-6" in cl_ids
    assert "claude-legacy-disabled" not in cl_ids
    assert "sonnet" in cl_ids
    assert cl_cat["default_model"] == "claude-opus-4-6"
    assert cl_cat["default_effort"] == "high"

    kimi_home = tmp_path / "kimi"
    _write_kimi_home(kimi_home)
    k_cat = model_catalog.fetch_catalog("kimi", kimi_home)
    k_ids = [m["id"] for m in k_cat["models"]]
    assert k_ids == ["kimi-for-coding", "kimi-lite"]
    assert k_cat["models"][0]["efforts"] == ["low", "medium", "high"]
    assert k_cat["models"][1]["efforts"] == []


def test_picker_reply_formats_and_autoclear():
    assert model_catalog.parse_picker_reply("1 3") == ("pair", 1, 3)
    assert model_catalog.parse_picker_reply("1\n3") == ("pair", 1, 3)
    assert model_catalog.parse_picker_reply("1.3") == ("pair", 1, 3)
    assert model_catalog.parse_picker_reply("2") == ("single", 2, None)
    assert model_catalog.parse_picker_reply("0") == ("cancel", None, None)
    assert model_catalog.parse_picker_reply("取消") == ("cancel", None, None)
    assert model_catalog.parse_picker_reply("CANCEL") == ("cancel", None, None)
    assert model_catalog.parse_picker_reply("继续跑测试吧") is None
    assert model_catalog.parse_picker_reply("3 个问题需要改") is None
    assert model_catalog.parse_picker_reply("/help") is None


def test_per_bot_isolation_launch_args_and_global_write(tmp_path: Path):
    state_dir = tmp_path / "_state"
    model_catalog.save_bot_override(
        state_dir, "tb25-lab-2",
        runtime="agy", profile="agy",
        model="gemini-4-neon-xhigh", effort="xhigh", display_name="Gemini 4 Neon (Extra High)",
    )
    assert model_catalog.bot_launch_args(state_dir, "tb25-lab-2", "agy", "agy") == [
        "--model", "gemini-4-neon-xhigh"
    ]
    assert model_catalog.bot_launch_args(state_dir, "tb25-lab-4", "agy", "agy") == []
    assert model_catalog.bot_launch_args(state_dir, "tb25-lab-2", "codex", "cxp") == []

    model_catalog.save_bot_override(
        state_dir, "tb25-codex-a",
        runtime="codex", profile="cxp",
        model="gpt-6.2-astra", effort="ultra",
    )
    assert model_catalog.bot_launch_args(state_dir, "tb25-codex-a", "codex", "cxp") == [
        "-c", 'model="gpt-6.2-astra"', "-c", 'model_reasoning_effort="ultra"'
    ]

    model_catalog.save_bot_override(
        state_dir, "tb25-claude-a",
        runtime="claude", profile="ccp",
        model="opus", effort="xhigh",
    )
    assert model_catalog.bot_launch_args(state_dir, "tb25-claude-a", "claude", "ccp") == [
        "--model", "opus", "--effort", "xhigh"
    ]

    model_catalog.save_bot_override(
        state_dir, "tb25-kimi-a",
        runtime="kimi", profile="kp",
        model="kimi-for-coding", effort="high",
    )
    assert model_catalog.bot_launch_args(state_dir, "tb25-kimi-a", "kimi", "kp") == [
        "-m", "kimi-for-coding"
    ]

    agy_home = tmp_path / "agy_home"
    model_catalog.save_global_default("agy", agy_home, model="gemini-4-neon-high", effort="high")
    agy_cfg = json.loads((agy_home / "antigravity-cli" / "settings.json").read_text(encoding="utf-8"))
    assert agy_cfg["model"] == "gemini-4-neon-high"

    codex_home = tmp_path / "codex_home"
    _write_codex_home(codex_home)
    model_catalog.save_global_default("codex", codex_home, model="gpt-6.2-astra", effort="ultra")
    assert bridge_effort.profile_defaults(codex_home)["effort"] == "ultra"
    assert 'model = "gpt-6.2-astra"' in (codex_home / "config.toml").read_text(encoding="utf-8")

    claude_home = tmp_path / "claude_home"
    _write_claude_home(claude_home)
    model_catalog.save_global_default("claude", claude_home, model="sonnet", effort="medium")
    cl_cfg = json.loads((claude_home / "settings.json").read_text(encoding="utf-8"))
    assert cl_cfg["model"] == "sonnet"
    assert cl_cfg["effortLevel"] == "medium"

    kimi_home = tmp_path / "kimi_home"
    _write_kimi_home(kimi_home)
    model_catalog.save_global_default("kimi", kimi_home, model="kimi-lite", effort=None)
    assert 'default_model = "kimi-lite"' in (kimi_home / "config.toml").read_text(encoding="utf-8")

    model_catalog.clear_bot_override(state_dir, "tb25-lab-2")
    assert model_catalog.load_bot_override(state_dir, "tb25-lab-2") is None


def test_agent_runtime_worker_cmd_isolates_sibling_bots(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "_state"
    model_catalog.save_bot_override(
        state_dir, "bot-a",
        runtime="agy", profile="agy",
        model="gemini-4-neon-xhigh", effort="xhigh",
    )

    class _FakeProfile:
        name = "agy"
        runtime = "agy"
        home = str(tmp_path / ".gemini")
        home_path = tmp_path / ".gemini"
        env = {}
        display_name = "AGY"

    monkeypatch.setattr(agent_runtime, "resolve_profile", lambda bot, **kw: _FakeProfile())
    monkeypatch.setattr(agent_runtime, "_require_bridge_profile", lambda p: None)
    monkeypatch.setattr(agent_runtime, "_require_profile_available", lambda p, **kw: None)
    bot_a = {"name": "bot-a", "profile": "agy", "cwd": str(tmp_path)}
    bot_b = {"name": "bot-b", "profile": "agy", "cwd": str(tmp_path)}
    cmd_a = agent_runtime.worker_cmd(bot_a, tmp_path, state_dir, str(tmp_path), auto_update=False)
    cmd_b = agent_runtime.worker_cmd(bot_b, tmp_path, state_dir, str(tmp_path), auto_update=False)
    assert "--model gemini-4-neon-xhigh" in cmd_a
    assert "--model" not in cmd_b


def test_bridge_effort_dynamic_codex_and_cross_model_switch(tmp_path: Path):
    codex_home = tmp_path / "codex"
    _write_codex_home(codex_home)
    assert "ultra" in bridge_effort.allowed_efforts(codex_home, model="gpt-6.2-astra")
    assert bridge_effort.save_default(codex_home, "ultra")["effort"] == "ultra"

    empty_home = tmp_path / "empty_codex"
    empty_home.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ValueError):
        bridge_effort.save_default(empty_home, "ultra")

    (codex_home / "config.toml").write_text(
        'model = "gpt-5.4-mini"\nmodel_reasoning_effort = "high"\n',
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError):
        bridge_effort_control.switch_current(
            model="gpt-6.2-astra",
            effort="ultra",
            profile_home=codex_home,
            read_screen=lambda: "› Ask Codex to do anything\n",
            send=lambda _t: None,
            key=lambda _k: None,
            allow_model_change=False,
        )

    state = {"view": "idle", "model": "gpt-5.4-mini", "effort": "high", "idx": 1, "toast": "", "status_count": 0}
    models = ["gpt-6.2-astra", "gpt-5.4-mini"]
    levels = ["Low", "Medium", "High", "Extra High", "Max", "Ultra"]
    level_keys = ["low", "medium", "high", "xhigh", "max", "ultra"]
    pending_cmd = {"text": ""}

    def _render():
        if state["view"] == "model":
            rows = []
            for i, m in enumerate(models, 1):
                mark = "› " if i == state["idx"] else "  "
                cur = " (current)" if m == state["model"] else ""
                rows.append(f"{mark}{i}. {m}{cur}")
            return "Select Model and Effort\n" + "\n".join(rows)
        if state["view"] == "level":
            rows = []
            for i, lv in enumerate(levels, 1):
                mark = "› " if i == state["idx"] else "  "
                cur = " (current)" if level_keys[i - 1] == state["effort"] else ""
                rows.append(f"{mark}{i}. {lv}{cur}")
            return f"Select Reasoning Level for {state['chosen_model']}\n" + "\n".join(rows)
        status_lines = "\n".join(
            f"Model: {state['model']} (reasoning {state['effort']})"
            for _ in range(state["status_count"])
        )
        return (
            f"{status_lines}\n{state['toast']}\n"
            f"› Ask Codex to do anything\n"
            f"{state['model']} {state['effort']} · 90% left\n"
        )

    def _send(text):
        pending_cmd["text"] = text

    def _key(k):
        if k == "down":
            state["idx"] += 1
        elif k == "up":
            state["idx"] -= 1
        elif k == "escape":
            state["view"] = "idle"
        elif k == "enter":
            if state["view"] == "idle":
                cmd = pending_cmd["text"]
                pending_cmd["text"] = ""
                if cmd == "/status":
                    state["status_count"] += 1
                elif cmd == "/model":
                    state["view"] = "model"
                    state["idx"] = 2 if state["model"] == "gpt-5.4-mini" else 1
            elif state["view"] == "model":
                state["chosen_model"] = models[state["idx"] - 1]
                state["view"] = "level"
                state["idx"] = 1
            elif state["view"] == "level":
                state["model"] = state["chosen_model"]
                state["effort"] = level_keys[state["idx"] - 1]
                state["toast"] = f"Model changed to {state['model']} {state['effort']}"
                (codex_home / "config.toml").write_text(
                    f'model = "{state["model"]}"\nmodel_reasoning_effort = "{state["effort"]}"\n',
                    encoding="utf-8",
                )
                state["view"] = "idle"

    res = bridge_effort_control.switch_current(
        model="gpt-6.2-astra",
        effort="ultra",
        profile_home=codex_home,
        read_screen=_render,
        send=_send,
        key=_key,
        allow_model_change=True,
    )
    assert res["after"] == ("gpt-6.2-astra", "ultra")
    assert res["footer_verified"] is True
    assert res["picker_verified"] is True


def test_live_footer_parser():
    agy_screen = (
        "────────────────────────────────────────────────\n"
        "> \n"
        "────────────────────────────────────────────────\n"
        "? for shortcuts                 auto · Gemini 4 Neon · xhigh\n"
    )
    assert model_catalog.live_footer_for_runtime("agy", agy_screen) == ("Gemini 4 Neon", "xhigh")

    codex_screen = "gpt-6.2-astra xhigh · 84% left · D:/repo\n"
    assert model_catalog.live_footer_for_runtime("codex", codex_screen) == ("gpt-6.2-astra", "xhigh")


def test_bot_control_models_and_set_model_reuse_channel(monkeypatch):
    calls = []

    def _fake_run_sequence(sender, target, commands, **kw):
        calls.append((sender, target, list(commands)))
        if commands == ["/model --json"]:
            payload = {
                "bot": target,
                "runtime": "agy",
                "profile": "agy",
                "current_model": "gemini-4-neon-high",
                "current_effort": "high",
                "models": [{"index": 1, "id": "gemini-4-neon", "efforts": ["low", "medium", "high", "xhigh"]}],
            }
            return {
                "ok": True,
                "target": target,
                "elapsed_sec": 1.2,
                "steps": [{"command": "/model --json", "status": "ok", "reply": "```json\n" + json.dumps(payload) + "\n```"}],
            }
        if commands == ["/screen"]:
            return {
                "ok": True,
                "target": target,
                "elapsed_sec": 0.5,
                "steps": [{"command": "/screen", "status": "ok", "reply": "⠋ Running command... esc to interrupt"}],
            }
        return {
            "ok": True,
            "target": target,
            "elapsed_sec": 0.9,
            "steps": [{"command": commands[0], "status": "ok", "reply": "✅ 已保存"}],
        }

    monkeypatch.setattr(bot_control, "run_sequence", _fake_run_sequence)
    monkeypatch.setattr(bot_control, "_resolve_target_meta", lambda t: {"canonical": t})

    res_models = bot_control.models_target("tb25-lab-0", "tb25-lab-2")
    assert res_models["ok"] is True
    assert res_models["catalog"]["runtime"] == "agy"
    assert res_models["catalog"]["current_model"] == "gemini-4-neon-high"

    res_set = bot_control.set_model_target("tb25-lab-0", "tb25-lab-2", model="Gemini 4 Neon", effort="high")
    assert res_set["ok"] is True
    assert calls[-1][2] == ["/model Gemini 4 Neon high"]

    res_eff = bot_control.set_model_target("tb25-lab-0", "tb25-lab-2", effort="xhigh", is_global=True)
    assert res_eff["ok"] is True
    assert calls[-1][2] == ["/effort xhigh --global"]

    res_reset = bot_control.set_model_target("tb25-lab-0", "tb25-lab-2", reset=True)
    assert res_reset["ok"] is True
    assert calls[-1][2] == ["/model --reset"]

    res_busy = bot_control.set_model_target("tb25-lab-0", "tb25-lab-2", model="1", effort="3", if_idle=True)
    assert res_busy["ok"] is False
    assert res_busy["session_state"] == "busy"
