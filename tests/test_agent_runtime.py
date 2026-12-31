import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "feishu"))

import agent_runtime  # noqa: E402
import codex_app_server_worker  # noqa: E402
import feishu_bridge  # noqa: E402


class CodexSkillInvocationTests(unittest.TestCase):
    def test_translates_installed_skill_and_preserves_arguments(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            skill = home / ".agents" / "skills" / "claude-compat-envsync"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: envsync\ndescription: test\n---\n", encoding="utf-8"
            )
            with patch.object(Path, "home", return_value=home):
                actual = agent_runtime.codex_skill_invocation(
                    {"agent": "codex", "codex_home": str(home / ".codex-personal")},
                    "/envsync dry-run only",
                )
        self.assertEqual(actual, "$envsync dry-run only")

    def test_does_not_capture_native_or_missing_or_claude_commands(self):
        bot = {"agent": "codex", "codex_home": "~/.codex-personal"}
        self.assertIsNone(agent_runtime.codex_skill_invocation(bot, "/model gpt-5.6-sol"))
        self.assertIsNone(agent_runtime.codex_skill_invocation(bot, "/not-installed"))
        self.assertIsNone(agent_runtime.codex_skill_invocation({"agent": "claude"}, "/envsync"))

    def test_discovers_repo_skill_from_nested_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            repo = Path(tmp) / "repo"
            nested = repo / "src" / "feature"
            skill = repo / ".agents" / "skills" / "feishu"
            nested.mkdir(parents=True)
            (repo / ".git").mkdir()
            skill.mkdir(parents=True)
            (skill / "SKILL.md").write_text(
                "---\nname: feishu\ndescription: test\n---\n", encoding="utf-8"
            )
            with patch.object(Path, "home", return_value=home):
                actual = agent_runtime.codex_skill_invocation(
                    {"agent": "codex", "codex_home": str(home / ".codex-work")},
                    "/feishu status", cwd=nested,
                )
        self.assertEqual(actual, "$feishu status")

    def test_duplicate_skill_names_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for folder in ("feishu", "claude-compat-feishu"):
                skill = home / ".agents" / "skills" / folder
                skill.mkdir(parents=True)
                (skill / "SKILL.md").write_text(
                    "---\nname: feishu\ndescription: test\n---\n", encoding="utf-8"
                )
            with patch.object(Path, "home", return_value=home):
                self.assertIsNone(agent_runtime.codex_skill_invocation(
                    {"agent": "codex", "codex_home": str(home / ".codex-work")},
                    "/feishu status",
                ))


class AgentProfileTests(unittest.TestCase):
    def setUp(self):
        # Legacy-account fixtures must not depend on the operator's local roster.
        fixture = patch.object(agent_runtime, "PROFILE_REGISTRY_LOCAL_PATH",
                               ROOT / "tests" / "absent-profile-registry.json")
        fixture.start()
        self.addCleanup(fixture.stop)

    def test_runtime_adapter_catalog_is_complete_and_unknown_is_rejected(self):
        specs = {spec.name: spec for spec in agent_runtime.runtime_adapter_specs()}
        self.assertEqual(set(specs), {"claude", "codex", "kimi", "agy"})
        self.assertEqual(specs["claude"].entry_document, "CLAUDE.md")
        self.assertEqual(specs["claude"].skill_scope, "profile-home")
        self.assertEqual(specs["codex"].bridge_event_source, "codex-app-server")
        self.assertEqual(specs["kimi"].bridge_event_source, "kimi-wire")
        self.assertEqual(specs["kimi"].bootstrap_hook_installer, "kimi")
        self.assertEqual(specs["agy"].entry_document, "AGENTS.md")
        self.assertEqual(specs["agy"].skill_scope, "shared-agents")
        self.assertEqual(specs["agy"].bridge_event_source, "agy-hooks")
        self.assertEqual(specs["agy"].bootstrap_hook_installer, "agy")
        self.assertEqual(agent_runtime._PROFILE_RUNTIMES, frozenset(specs))
        with self.assertRaisesRegex(ValueError, "unsupported agent runtime"):
            agent_runtime.runtime_adapter_spec("qwen")

    def test_registry_has_eleven_profiles_and_runtime_defaults(self):
        profiles = agent_runtime.profile_specs()
        self.assertEqual(len(profiles), 11)
        self.assertEqual(agent_runtime.default_profile("codex"), "cxp")
        self.assertEqual(agent_runtime.default_profile("kimi"), "kp")
        self.assertEqual(agent_runtime.profile_spec("cxp").home, "~/.codex-personal")
        self.assertEqual(agent_runtime.profile_spec("cxp2").home, "~/.codex-personal2")
        self.assertEqual(agent_runtime.profile_spec("cck").launcher, "launch-sh")
        preferred = {profile.name for profile in profiles if profile.session_search_preferred}
        self.assertEqual(preferred, {"cc", "ccp", "ccp2", "cx", "cxp"})
        self.assertTrue(agent_runtime.profile_public_dict(agent_runtime.profile_spec("cxp"))["session_search_preferred"])
        self.assertFalse(agent_runtime.profile_public_dict(agent_runtime.profile_spec("ccw"))["session_search_preferred"])

    def test_session_search_policy_rejects_unknown_or_duplicate_profiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "agent-profiles.local.json"
            base = {
                "version": 1,
                "default_profiles": {"claude": "cc", "codex": "cx"},
                "profiles": {
                    "cc": {"runtime": "claude", "home": "~/.claude", "launcher": "direct"},
                    "cx": {"runtime": "codex", "home": "~/.codex", "launcher": "direct"},
                },
            }
            for preferred, error in ((["cc", "missing"], "未知 profile"), (["cc", "cc"], "不得重复")):
                document = dict(base)
                document["session_search"] = {"preferred_profiles": preferred}
                registry.write_text(json.dumps(document), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, error):
                    agent_runtime.profile_specs(registry)

    def test_local_registry_wins_and_invalid_local_never_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            committed = root / "agent-profiles.json"
            local = root / "agent-profiles.local.json"
            committed.write_text((ROOT / "tests" / "fixtures" / "agent-profiles.legacy.json").read_text(encoding="utf-8"),
                                 encoding="utf-8")
            local.write_text(json.dumps({
                "version": 1,
                "default_profiles": {"claude": "claude-work", "codex": "codex-work"},
                "profiles": {
                    "claude-work": {"runtime": "claude", "home": "~/.claude-work", "launcher": "direct"},
                    "codex-work": {"runtime": "codex", "home": "~/.codex-work", "launcher": "direct"},
                },
            }), encoding="utf-8")
            with patch.object(agent_runtime, "PROFILE_REGISTRY_PATH", committed), \
                 patch.object(agent_runtime, "PROFILE_REGISTRY_LOCAL_PATH", local):
                self.assertEqual(agent_runtime.profile_registry_path(), local)
                self.assertEqual([p.name for p in agent_runtime.profile_specs()],
                                 ["claude-work", "codex-work"])
                local.write_text("not-json", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "读失败"):
                    agent_runtime.profile_specs()

    def test_missing_local_uses_explicit_legacy_transition_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            committed = root / "agent-profiles.json"
            local = root / "agent-profiles.local.json"
            committed.write_text((ROOT / "tests" / "fixtures" / "agent-profiles.legacy.json").read_text(encoding="utf-8"),
                                 encoding="utf-8")
            with patch.object(agent_runtime, "PROFILE_REGISTRY_PATH", committed), \
                 patch.object(agent_runtime, "PROFILE_REGISTRY_LOCAL_PATH", local):
                self.assertEqual(agent_runtime.profile_registry_path(), committed)
                self.assertEqual(agent_runtime.default_profile("codex"), "cxp")

    def test_single_runtime_registry_is_valid_and_other_default_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as tmp:
            registry = Path(tmp) / "agent-profiles.local.json"
            registry.write_text(json.dumps({
                "version": 1,
                "default_profiles": {"claude": "claude-work"},
                "profiles": {
                    "claude-work": {
                        "runtime": "claude", "home": "~/.claude-work", "launcher": "direct",
                    },
                },
            }), encoding="utf-8")
            self.assertEqual([p.name for p in agent_runtime.profile_specs(registry)], ["claude-work"])
            self.assertEqual(agent_runtime.default_profile("claude", registry), "claude-work")
            with self.assertRaises(KeyError):
                agent_runtime.default_profile("codex", registry)

    def test_profile_wins_over_conflicting_legacy_runtime(self):
        bot = {
            "profile": "cxp",
            "agent": "claude",
            "claude_config_dir": "~/.claude-kimi",
        }
        self.assertEqual(agent_runtime.runtime_name(bot), "codex")
        self.assertEqual(agent_runtime.current_account(bot), "cxp")

    def test_standalone_commands_cover_claude_backend_and_codex_home(self):
        with patch.object(agent_runtime, "_require_profile_available"):
            kimi = agent_runtime.standalone_worker_cmd(
                "cck", extra_env={"XHS_AUTOPILOT": "1"}
            )
            codex = agent_runtime.standalone_worker_cmd(
                "cxp", cwd=ROOT, provider_args=["resume", "abc 123"]
            )
        self.assertIn(".claude-kimi/launch.sh", kimi)
        self.assertIn('LINK16_AGENT_PROFILE="cck"', kimi)
        self.assertIn('CLAUDE_CONFIG_DIR=', kimi)
        self.assertIn('XHS_AUTOPILOT="1"', kimi)
        self.assertIn("unset CLAUDE_CODE_CHILD_SESSION DISABLE_AUTOUPDATER DISABLE_UPDATES;", kimi)
        self.assertNotIn("API_KEY", kimi)
        self.assertIn('LINK16_AGENT_PROFILE="cxp"', codex)
        self.assertIn(".codex-personal", codex)
        self.assertIn("CODEX_HOME=", codex)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", codex)
        self.assertIn("--dangerously-bypass-hook-trust", codex)
        self.assertEqual(shlex.split(codex)[-2:], ["resume", "abc 123"])
        self.assertNotIn("CLAUDE_CONFIG_DIR", codex)
        self.assertNotIn("CLAUDE_CODE_CHILD_SESSION", codex)

    def test_kimi_launch_and_update_bypass_proxy_only_for_official_domains(self):
        with patch.object(agent_runtime, "_require_profile_available"), \
                patch.dict(agent_runtime.os.environ, {"NO_PROXY": "localhost,internal.example"}, clear=False):
            kimi = agent_runtime.standalone_worker_cmd("kp", auto_update=True)
            codex = agent_runtime.standalone_worker_cmd("cxp", auto_update=True)
        expected = "localhost,internal.example,kimi.com,.kimi.com,moonshot.cn,.moonshot.cn"
        self.assertEqual(kimi.count(f'NO_PROXY="{expected}"'), 2)
        self.assertEqual(kimi.count(f'no_proxy="{expected}"'), 2)
        self.assertNotIn("NO_PROXY=", codex)
        self.assertNotIn("no_proxy=", codex)

    def test_kimi_no_proxy_matrix_is_idempotent_and_preserves_existing_routes(self):
        cases = (
            {},
            {"NO_PROXY": "localhost,internal.example"},
            {"no_proxy": "127.0.0.1,.kimi.com"},
            {
                "NO_PROXY": "localhost,KIMI.COM,internal.example",
                "no_proxy": "127.0.0.1,kimi.com,.moonshot.cn",
            },
        )
        for base in cases:
            with self.subTest(base=base):
                first = agent_runtime.kimi_network_env(base)
                second = agent_runtime.kimi_network_env(first)
                self.assertEqual(first, second)
                entries = first["NO_PROXY"].split(",")
                self.assertEqual(len(entries), len({item.lower() for item in entries}))
                lowered = {item.lower() for item in entries}
                for domain in agent_runtime.KIMI_DIRECT_DOMAINS:
                    self.assertIn(domain, lowered)
                for existing in ("localhost", "127.0.0.1", "internal.example"):
                    if any(existing in value for value in base.values()):
                        self.assertIn(existing, entries)

    def test_only_interactive_launch_commands_run_the_update_entry(self):
        for profile in ("ccp", "cxp", "kp"):
            with self.subTest(profile=profile), \
                    patch.object(agent_runtime, "_require_profile_available"):
                interactive = agent_runtime.standalone_worker_cmd(profile, auto_update=True)
                probe = agent_runtime.standalone_worker_cmd(
                    profile, provider_args=["--version"], auto_update=True,
                )
                bridge = agent_runtime.worker_cmd(
                    {"name": "update-test", "profile": profile}, ROOT, ROOT / "feishu" / "_state",
                )
                prepared = agent_runtime.worker_cmd(
                    {"name": "update-test", "profile": profile}, ROOT, ROOT / "feishu" / "_state",
                    auto_update=False,
                )
            self.assertEqual(interactive.count("agent_update.py"), 1)
            self.assertIn(f'ensure --profile "{profile}"', interactive)
            self.assertNotIn("agent_update.py", probe)
            self.assertEqual(bridge.count("agent_update.py"), 1)
            self.assertNotIn("agent_update.py", prepared)

    def test_cxp_saved_model_wins_when_default_home_is_a_project_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            default_home = home / ".codex"
            selected_home = home / ".codex-personal"
            default_home.mkdir()
            selected_home.mkdir()
            (default_home / "config.toml").write_text(
                'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n', encoding="utf-8"
            )
            saved_config = selected_home / "config.toml"
            saved_config.write_text(
                'model = "gpt-5.6-sol"\nmodel_reasoning_effort = "xhigh"\n', encoding="utf-8"
            )
            spec = agent_runtime.ProfileSpec("cxp", "codex", str(selected_home), "direct")
            with patch.object(agent_runtime.Path, "home", return_value=home), \
                    patch.object(agent_runtime, "profile_spec", return_value=spec), \
                    patch.object(agent_runtime, "_require_profile_available"):
                command = agent_runtime.standalone_worker_cmd("cxp", cwd=home / "project")
                args = shlex.split(command)
                self.assertIn('model="gpt-5.6-sol"', args)
                self.assertIn('model_reasoning_effort="xhigh"', args)
                self.assertEqual(agent_runtime.codex_saved_model_args(default_home, home), [])
                self.assertEqual(agent_runtime.codex_saved_model_args(selected_home, ROOT), [])
                saved_config.write_text(
                    'model = "gpt-6-sol"\nmodel_reasoning_effort = "high"\n', encoding="utf-8"
                )
                updated = shlex.split(agent_runtime.standalone_worker_cmd("cxp", cwd=home))
                self.assertIn('model="gpt-6-sol"', updated)
                self.assertIn('model_reasoning_effort="high"', updated)

    def test_cx_and_cxp2_keep_independent_saved_model_choices(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            default_home = home / ".codex"
            personal2_home = home / ".codex-personal2"
            default_home.mkdir()
            personal2_home.mkdir()
            default_config = default_home / "config.toml"
            personal2_config = personal2_home / "config.toml"
            default_config.write_text(
                'model = "gpt-6-astra"\nmodel_reasoning_effort = "medium"\n', encoding="utf-8"
            )
            personal2_config.write_text(
                'model = "gpt-5.6-sol"\nmodel_reasoning_effort = "xhigh"\n', encoding="utf-8"
            )
            specs = {
                "cx": agent_runtime.ProfileSpec("cx", "codex", str(default_home), "direct"),
                "cxp2": agent_runtime.ProfileSpec("cxp2", "codex", str(personal2_home), "direct"),
            }
            with patch.object(agent_runtime.Path, "home", return_value=home), \
                    patch.object(agent_runtime, "profile_spec", side_effect=specs.__getitem__), \
                    patch.object(agent_runtime, "_require_profile_available"):
                cx = shlex.split(agent_runtime.standalone_worker_cmd("cx", cwd=home))
                cxp2 = shlex.split(agent_runtime.standalone_worker_cmd("cxp2", cwd=home))
                self.assertNotIn('model="gpt-5.6-sol"', cx)
                self.assertIn('model="gpt-5.6-sol"', cxp2)
                self.assertIn('model_reasoning_effort="xhigh"', cxp2)
                default_config.write_text(
                    'model = "gpt-6-sol"\nmodel_reasoning_effort = "high"\n', encoding="utf-8"
                )
                unchanged = shlex.split(agent_runtime.standalone_worker_cmd("cxp2", cwd=home))
                self.assertIn('model="gpt-5.6-sol"', unchanged)
                personal2_config.write_text(
                    'model = "gpt-6-luna"\nmodel_reasoning_effort = "low"\n', encoding="utf-8"
                )
                changed = shlex.split(agent_runtime.standalone_worker_cmd("cxp2", cwd=home))
                self.assertIn('model="gpt-6-luna"', changed)
                self.assertIn('model_reasoning_effort="low"', changed)

    def test_public_command_preserves_explicit_provider_arguments(self):
        import agent_profile_cli
        import io
        from contextlib import redirect_stdout
        supplied = ["--model", "gpt-5.3-codex-spark", "-c", 'model_reasoning_effort="low"',
                    "-c", 'service_tier="fast"', r'literal $NOT_A_SECRET `text` C:\path']
        output = io.StringIO()
        with patch.object(agent_runtime, "_require_profile_available"), redirect_stdout(output):
            rc = agent_profile_cli.main(["command", "--profile", "cxp", "--json", "--", *supplied])
        self.assertEqual(rc, 0)
        command = json.loads(output.getvalue())["command"]
        self.assertEqual(shlex.split(command)[-len(supplied):], supplied)

    def test_platform_inventory_lists_every_supported_platform_with_local_presence(self):
        from types import SimpleNamespace
        profiles = [SimpleNamespace(name="ccp", runtime="claude"), SimpleNamespace(name="cxp", runtime="codex")]
        with patch.object(agent_runtime, "profile_specs", return_value=profiles), \
                patch.object(agent_runtime.shutil, "which", side_effect=lambda n, **_: None if n == "kimi" else f"/bin/{n}"), \
                patch.object(agent_runtime, "_persistent_path_which", return_value=None), \
                patch.object(agent_runtime, "cli_version", return_value="1.0.0"):
            rows = {r["runtime"]: r for r in agent_runtime.platform_inventory()}
        self.assertEqual(set(rows), {s.name for s in agent_runtime.runtime_adapter_specs()})
        self.assertEqual((rows["claude"]["installed"], rows["claude"]["profiles"]), (True, ["ccp"]))
        self.assertEqual((rows["kimi"]["installed"], rows["kimi"]["version"], rows["kimi"]["profiles"]),
                         (False, None, []))

    def test_unregistered_installed_platforms_skips_version_probes(self):
        from types import SimpleNamespace
        profiles = [SimpleNamespace(name="ccp", runtime="claude")]
        with patch.object(agent_runtime, "profile_specs", return_value=profiles), \
                patch.object(agent_runtime.shutil, "which",
                             side_effect=lambda n, **_: f"/bin/{n}" if n in {"claude", "agy"} else None), \
                patch.object(agent_runtime, "_persistent_path_which", return_value=None), \
                patch.object(agent_runtime, "cli_version") as version_probe:
            pending = agent_runtime.unregistered_installed_platforms()
        version_probe.assert_not_called()
        self.assertEqual([row["runtime"] for row in pending], ["agy"])

    def test_bridge_worker_of_every_runtime_starts_without_outer_agent_stamps(self):
        # The bot's hooks tell it from agents it launches by these stamps
        # (bridge_env.nested_agent); a stale one from the pane must not survive.
        scrub = "unset CLAUDE_CODE_CHILD_SESSION CLAUDE_CODE_SESSION_ID CODEX_THREAD_ID"
        for profile in ("ccp", "cxp", "kp"):
            bot = {"name": f"{profile}-bot", "profile": profile}
            with self.subTest(profile=profile), patch.object(agent_runtime, "_require_profile_available"):
                command = agent_runtime.worker_cmd(bot, ROOT, ROOT / "feishu" / "_state")
                launch = command.split(" && ", 1)[1]
                self.assertTrue(launch.startswith(scrub), launch[:120])

    @unittest.skipUnless(os.name == "nt", "requires Git Bash/native Windows boundary")
    def test_git_bash_does_not_rewrite_native_provider_slash_arguments(self):
        supplied = ["-p", "/model", "--model", "sonnet", "--effort", "low"]
        with patch.object(agent_runtime, "_require_profile_available"):
            command = agent_runtime.standalone_worker_cmd("ccp", cwd=ROOT, provider_args=supplied)
        # Replace only the native program with an argv recorder: no agent turn.
        recorder = shlex.quote(sys.executable) + " -c " + shlex.quote(
            "import json,sys; print(json.dumps(sys.argv[1:]))")
        command = command.replace("claude --dangerously-skip-permissions", recorder, 1)
        # Argument conversion is a shell/native boundary, not a test of the
        # contributor's personal login scripts or terminal integrations.
        probe_env = {key: os.environ[key] for key in (
            "SYSTEMROOT", "WINDIR", "COMSPEC", "SYSTEMDRIVE", "TEMP", "TMP",
            "USERPROFILE", "HOME", "PATH", "MSYSTEM") if key in os.environ}
        done = subprocess.run([agent_runtime.resolve_shell(), "--noprofile", "--norc", "-c", command], cwd=ROOT,
                              env=probe_env, stdin=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                              capture_output=True, text=True, encoding="utf-8", timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), supplied)

    def test_standalone_profile_is_fail_closed(self):
        with self.assertRaisesRegex(ValueError, "LINK16_AGENT_PROFILE 未设置"):
            agent_runtime.profile_from_env({})
        with self.assertRaises(KeyError):
            agent_runtime.profile_spec("does-not-exist")

    def test_native_login_has_only_selected_home_and_native_auth_arguments(self):
        for name, args, expected in (("ccp", ["auth", "login"], "claude auth login"),
                                     ("cxp", ["login"], "codex login"),
                                     ("kp", ["login"], "kimi login")):
            with self.subTest(profile=name), patch.object(agent_runtime, "_require_profile_available"):
                command = agent_runtime.standalone_worker_cmd(name, cwd=ROOT, provider_args=args, auto_update=True)
                self.assertTrue(command.endswith(expected), command)
                self.assertNotIn("agent_update.py", command)
                self.assertNotIn("--dangerously", command)
                self.assertNotIn("--setting-sources", command)

    def test_public_ready_probe_supports_claude_and_codex(self):
        cli = ROOT / "feishu" / "agent_profile_cli.py"
        # 屏幕样本带 `❯` / `›`：子进程按本机 locale 解 stdin（tuf19 是 GBK）会直接崩，
        # 探针看起来「判未就绪」其实是根本没读到屏。钉死编码，这条测试才跨机器成立。
        utf8_env = {**os.environ, "PYTHONIOENCODING": "utf-8",
                    agent_runtime.PROFILE_REGISTRY_ENV:
                    str(ROOT / "tests" / "fixtures" / "agent-profiles.legacy.json")}
        samples = {
            "cck": "Claude Code\n❯",
            "cxp": "OpenAI Codex\npermissions: YOLO mode\n›",
        }
        for profile, screen in samples.items():
            result = subprocess.run(
                [sys.executable, str(cli), "ready", "--profile", profile],
                input=screen,
                text=True,
                capture_output=True,
                encoding="utf-8",
                env=utf8_env,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        not_ready = subprocess.run(
            [sys.executable, str(cli), "ready", "--profile", "cxp"],
            env=utf8_env,
            input="Do you trust the contents of this directory?\nPress enter to continue",
            text=True,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(not_ready.returncode, 1)
        trust = subprocess.run(
            [sys.executable, str(cli), "needs-trust", "--profile", "cxp"],
            env=utf8_env,
            input="Do you trust the contents of this directory?\nPress enter to continue",
            text=True,
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual(trust.returncode, 0, trust.stderr)

    def test_machine_defaults_are_per_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "bridge-bots.local.json"
            committed = Path(tmp) / "bridge-bots.json"
            local.write_text(json.dumps({
                "defaults": {"profiles": {"claude": "ccp2", "codex": "cxp"}},
                "bots": [],
            }), encoding="utf-8")
            committed.write_text('{"bots":[]}', encoding="utf-8")
            with (
                patch.object(agent_runtime, "ROSTER_LOCAL_PATH", local),
                patch.object(agent_runtime, "ROSTER_COMMITTED_PATH", committed),
            ):
                self.assertEqual(agent_runtime.machine_default_profile("claude"), "ccp2")
                self.assertEqual(agent_runtime.machine_default_profile("codex"), "cxp")

    def test_roster_default_profile_does_not_override_bot_profile(self):
        defaults = {"profiles": {"claude": "ccp2", "codex": "cxp"}}
        self.assertEqual(
            feishu_bridge._apply_roster_defaults(
                {"name": "claude-bot", "agent": "claude"}, defaults
            )["profile"],
            "ccp2",
        )
        self.assertEqual(
            feishu_bridge._apply_roster_defaults(
                {"name": "codex-bot", "agent": "codex"}, defaults
            )["profile"],
            "cxp",
        )
        explicit = feishu_bridge._apply_roster_defaults(
            {"name": "codex-bot", "profile": "cx"}, defaults
        )
        self.assertEqual(explicit["profile"], "cx")

    def test_parallel_profile_writes_preserve_both_bots_and_remove_legacy_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "bridge-bots.local.json"
            committed = Path(tmp) / "bridge-bots.json"
            committed.write_text(json.dumps({
                "defaults": {"profiles": {"claude": "ccp2", "codex": "cxp"}},
                "bots": [
                    {
                        "name": "one",
                        "agent": "claude",
                        "account": "ccp",
                        "claude_config_dir": "~/.claude-personal",
                    },
                    {
                        "name": "two",
                        "agent": "codex",
                        "account": "cx",
                        "codex_home": "~/.codex",
                    },
                ],
            }), encoding="utf-8")
            with (
                patch.object(agent_runtime, "ROSTER_LOCAL_PATH", local),
                patch.object(agent_runtime, "ROSTER_COMMITTED_PATH", committed),
                ThreadPoolExecutor(max_workers=2) as pool,
            ):
                futures = [
                    pool.submit(agent_runtime.persist_account, "one", "cck"),
                    pool.submit(agent_runtime.persist_account, "two", "cxp"),
                ]
                for future in futures:
                    future.result()
                data = json.loads(local.read_text(encoding="utf-8"))

            bots = {row["name"]: row for row in data["bots"]}
            self.assertEqual(bots["one"]["profile"], "cck")
            self.assertEqual(bots["two"]["profile"], "cxp")
            for row in bots.values():
                for legacy in (
                    "agent", "runtime", "account", "claude_config_dir", "codex_home"
                ):
                    self.assertNotIn(legacy, row)
            self.assertFalse(local.with_suffix(".json.lock").exists())
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_registration_upsert_uses_profile_as_only_runtime_identity(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "bridge-bots.local.json"
            committed = Path(tmp) / "bridge-bots.json"
            committed.write_text(json.dumps({"bots": []}), encoding="utf-8")
            with (
                patch.object(agent_runtime, "ROSTER_LOCAL_PATH", local),
                patch.object(agent_runtime, "ROSTER_COMMITTED_PATH", committed),
            ):
                row = agent_runtime.upsert_runtime_bot(
                    "new-bot",
                    "FEISHU_BRIDGE_NEW_APP_ID",
                    "FEISHU_BRIDGE_NEW_APP_SECRET",
                    "@new-bot",
                    "cxp",
                    cwd="C:\\work\\new-bot",
                )
            self.assertEqual(row["profile"], "cxp")
            self.assertEqual(row["cwd"], "C:/work/new-bot")
            self.assertNotIn("agent", row)
            self.assertNotIn("codex_home", row)
            persisted = json.loads(local.read_text(encoding="utf-8"))["bots"][0]
            self.assertEqual(persisted, row)

    def test_switching_to_claude_removes_stale_codex_transport_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "bridge-bots.local.json"
            committed = Path(tmp) / "bridge-bots.json"
            local.write_text(json.dumps({"bots": [{
                "name": "baseball",
                "profile": "cxp",
                "codex_transport": "app-server-canary",
                "delivery_contract": "milestone-v1",
            }]}), encoding="utf-8")
            committed.write_text('{"bots":[]}', encoding="utf-8")
            with (
                patch.object(agent_runtime, "ROSTER_LOCAL_PATH", local),
                patch.object(agent_runtime, "ROSTER_COMMITTED_PATH", committed),
            ):
                agent_runtime.persist_account("baseball", "ccp2")
            row = json.loads(local.read_text(encoding="utf-8"))["bots"][0]
            self.assertEqual(row["profile"], "ccp2")
            self.assertNotIn("codex_transport", row)
            self.assertNotIn("delivery_contract", row)

    def test_session_reuse_requires_exact_recorded_profile(self):
        bot = {"name": "codex-bot", "profile": "cxp"}
        base = {
            "workspace_id": "ws-1",
            "pty": "pty-1",
            "daemon_fp": "daemon-1",
        }
        with (
            patch.object(
                feishu_bridge.wmux_session,
                "pty_state",
                return_value=(True, "codex"),
            ),
            patch.object(
                feishu_bridge.wmux_session,
                "daemon_fingerprint",
                return_value="daemon-1",
            ),
        ):
            reusable, present, why = feishu_bridge._reuse_check(
                bot, {**base, "profile": "cxp"}
            )
            self.assertTrue(reusable)
            self.assertTrue(present)
            self.assertEqual(why, "")

            for recorded in (None, "cx"):
                rec = dict(base)
                if recorded:
                    rec["profile"] = recorded
                reusable, present, why = feishu_bridge._reuse_check(bot, rec)
                self.assertFalse(reusable)
                self.assertTrue(present)
                self.assertIn("profile 不一致", why)
                self.assertIn("cxp", why)


class ProfileLaunchIntegrityTests(unittest.TestCase):
    """PLAN-923 回归闸：账号解析不许猜，命令不许交给 WSL 的 bash。

    BUG-1/BUG-2 本身是 Windows 平台行为（CreateProcess 的 System32 优先、
    text-mode 的 \\r\\n 翻译），别的机器复现不了 —— 所以这里测的是**可移植的
    那一层逻辑**：解析顺序、fail closed、输出契约。
    """

    # Resolve before pytest installs its per-test compatibility registry. The
    # real local roster test must pair two files from the same installation.
    machine_registry = agent_runtime.profile_registry_path()

    def setUp(self):
        fixture = patch.object(agent_runtime, "PROFILE_REGISTRY_LOCAL_PATH",
                               ROOT / "tests" / "absent-profile-registry.json")
        fixture.start()
        self.addCleanup(fixture.stop)

    def test_bridge_worker_carries_infra_root_outside_link16(self):
        import shlex

        with tempfile.TemporaryDirectory(prefix="link16 root ") as tmp:
            project = Path(tmp) / "infra"
            media = Path(tmp) / "media"
            for profile in ("cxp", "ccp"):
                with self.subTest(profile=profile), patch.object(
                    agent_runtime, "_require_profile_available"
                ):
                    command = agent_runtime.worker_cmd(
                        {"name": "media-test", "profile": profile},
                        project, project / "feishu" / "_state", cwd=str(media),
                    )
                self.assertIn(
                    "LINK16_AGENT_INFRA_ROOT=" + project.resolve().as_posix(),
                    shlex.split(command),
                )

    def test_shell_prefers_env_then_path_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "my-bash.exe"
            fake.write_text("", encoding="utf-8")

            # $SHELL 指向真实文件时优先它，不去碰 PATH（PATH 上第一个 bash 在
            # Windows 可能是 System32 的 WSL 存根）。
            with patch.dict("os.environ", {"SHELL": str(fake)}, clear=False):
                self.assertEqual(agent_runtime.resolve_shell(), str(fake))

            # $SHELL 缺失或指向不存在的文件 → 退回 PATH 查找（按 PATH 顺序，
            # 不是 CreateProcess 的 System32 优先）。
            env_without_shell = {k: v for k, v in os.environ.items() if k != "SHELL"}
            with patch.dict("os.environ", env_without_shell, clear=True):
                with patch.object(agent_runtime.shutil, "which",
                                  side_effect=lambda n: str(fake) if n == "bash" else None):
                    self.assertEqual(agent_runtime.resolve_shell(), str(fake))

                # 两条来源都没有 → 拒绝猜解释器，而不是退回裸名 "bash"。
                with patch.object(agent_runtime.shutil, "which", return_value=None):
                    with self.assertRaisesRegex(ValueError, "拒绝猜解释器"):
                        agent_runtime.resolve_shell()

    def test_doctor_flags_missing_shell(self):
        with patch.object(agent_runtime, "resolve_shell",
                          side_effect=ValueError("找不到可用 shell：测试")):
            result = agent_runtime.profile_doctor("cxp")
        self.assertFalse(result["ok"])
        self.assertTrue(any("找不到可用 shell" in e for e in result["errors"]))

    def test_bridge_worker_command_ignores_bridge_process_execution_env(self):
        """Scheduled Task env must not veto a command executed inside wmux."""
        bot = {
            "name": "test-codex-bot",
            "agent": "codex",
            "profile": "cxp",
        }
        with patch.object(agent_runtime.shutil, "which", return_value=None), \
             patch.object(agent_runtime, "resolve_shell",
                          side_effect=AssertionError("bridge must not resolve its own shell")):
            command = agent_runtime.worker_cmd(bot, ROOT, ROOT / "feishu" / "_state")

        self.assertIn('LINK16_AGENT_PROFILE="cxp"', command)
        self.assertIn("CODEX_HOME=", command)
        self.assertIn("codex_app_server_worker.py", command)

    def test_bridge_worker_command_still_rejects_missing_profile_assets(self):
        """Skipping bridge env checks must not skip registry/home validation."""
        bot = {"name": "test-codex-bot", "agent": "codex", "profile": "cxp"}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(Path, "home", return_value=Path(tmp)):
            with self.assertRaisesRegex(ValueError, "home 不存在"):
                agent_runtime.worker_cmd(bot, ROOT, ROOT / "feishu" / "_state")

    def test_doctor_static_only_survives_scheduled_task_env(self):
        """开机计划任务那份精简环境里，只查静态资产的体检必须仍然放行。

        这是 `/account` 闸和 `worker_cmd()` 共用的判据（PLAN-924）：桥不执行命令，
        所以「桥自己找不到 bash / CLI」不该判一个资产完好的 profile 死刑；
        而 direct-run 那条路（自己 exec）必须继续 fail closed。
        """
        with patch.object(agent_runtime.shutil, "which", return_value=None), \
             patch.object(agent_runtime, "resolve_shell",
                          side_effect=ValueError("找不到可用 shell：测试")):
            static_only = agent_runtime.profile_doctor("cxp", check_execution_env=False)
            direct_run = agent_runtime.profile_doctor("cxp")
        self.assertEqual(static_only["errors"], [])
        self.assertTrue(static_only["ok"])
        self.assertFalse(direct_run["ok"], "direct-run 那条路必须仍然 fail closed")

    def test_bridge_never_gates_on_its_own_execution_env(self):
        """桥里每一处 profile_doctor 都必须显式 check_execution_env=False。

        2026-08-06 tb24 实证：PLAN-924 修好了 `worker_cmd()`，却漏了 `/account` 的闸
        —— 同一个桥进程两条路一个放行一个卡死，主人 `/account ccp` 报「找不到可用
        shell」切不了账号。tb25 的桥碰巧起在有 bash 的环境里，所以一直看不出来。

        用 AST 扫调用点而不是驱动 `handle_slash`：它是嵌套闭包、无法单独导入。
        `asyncio.to_thread(profile_doctor, ...)` 这种转手形态也要认，否则等于没测。
        """
        import ast

        def _name(node):
            return node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", "")

        source = (ROOT / "feishu" / "feishu_bridge.py").read_text(encoding="utf-8")
        seen, offenders = 0, []
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            # 直接调 profile_doctor(...)，或把它当参数转手给 to_thread / partial。
            if not any(_name(t) == "profile_doctor" for t in [node.func, *node.args]):
                continue
            seen += 1
            flag = next((k for k in node.keywords if k.arg == "check_execution_env"), None)
            if flag is None or not (
                isinstance(flag.value, ast.Constant) and flag.value.value is False
            ):
                offenders.append(node.lineno)
        self.assertTrue(seen, "扫不到任何 profile_doctor 调用 —— 这条闸失效了，先修测试")
        self.assertEqual(
            offenders, [],
            f"feishu_bridge.py 第 {offenders} 行拿桥自己的 SHELL/PATH 当判据；"
            "桥只把命令写进 wmux 终端，不该用自己的执行环境否决 profile")

    def test_standalone_worker_still_requires_current_process_shell(self):
        """Direct launch keeps PLAN-923's fail-closed shell guarantee."""
        with patch.object(agent_runtime, "resolve_shell",
                          side_effect=ValueError("找不到可用 shell：测试")):
            with self.assertRaisesRegex(ValueError, "找不到可用 shell"):
                agent_runtime.standalone_worker_cmd("cxp", cwd=str(ROOT))

    def test_standalone_worker_carries_root_and_rejects_override(self):
        import shlex
        with patch.object(agent_runtime, "_require_profile_available"):
            for profile in ("cxp", "ccp"):
                command = agent_runtime.standalone_worker_cmd(profile, cwd="/unrelated/media path")
                self.assertIn("LINK16_AGENT_INFRA_ROOT=" + ROOT.as_posix(), shlex.split(command))
            with self.assertRaisesRegex(ValueError, "LINK16_AGENT_INFRA_ROOT"):
                agent_runtime.standalone_worker_cmd("cxp", extra_env={"LINK16_AGENT_INFRA_ROOT": "/wrong"})

    def test_generated_launcher_delivers_root_to_real_child_outside_repo(self):
        import json
        import os
        import subprocess
        code = "import json,os; print(json.dumps({k:os.environ.get(k) for k in ['LINK16_AGENT_INFRA_ROOT','LINK16_AGENT_PROFILE']}))"
        fake_provider = ("codex() { " + agent_runtime._q(Path(sys.executable).as_posix())
                         + " -c " + agent_runtime._q(code) + "; }; ")
        with tempfile.TemporaryDirectory(prefix="media business ") as tmp, \
             patch.object(agent_runtime, "_require_profile_available"):
            command = agent_runtime.standalone_worker_cmd("cxp", cwd=tmp)
            env = os.environ.copy()
            env.pop("LINK16_AGENT_INFRA_ROOT", None)
            result = subprocess.run([agent_runtime.resolve_shell(), "-c", fake_provider + command],
                                    cwd=tmp, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = json.loads(result.stdout)
        self.assertEqual(observed, {"LINK16_AGENT_INFRA_ROOT": ROOT.as_posix(), "LINK16_AGENT_PROFILE": "cxp"})

    def test_profile_name_has_no_runtime_default_tier(self):
        # 显式 profile / provider-home 反推 —— 两条有据可依的路仍然通。
        self.assertEqual(agent_runtime.profile_name({"profile": "cxp"}), "cxp")
        self.assertEqual(
            agent_runtime.profile_name({"agent": "claude", "claude_config_dir": "~/.claude-kimi"}),
            "cck",
        )
        # 只有 runtime、无任何账号证据 —— 以前会猜成 registry 的运行时默认号，
        # 现在必须交白卷（required 时报错并指名要补哪个字段）。
        bare = {"name": "tb25-bare", "agent": "claude"}
        self.assertIsNone(agent_runtime.profile_name(bare))
        with self.assertRaises(ValueError) as caught:
            agent_runtime.profile_name(bare, required=True)
        self.assertIn("tb25-bare", str(caught.exception))
        self.assertIn("profile", str(caught.exception))

    def test_local_roster_records_every_profile_explicitly(self):
        """本机名册不许再有『靠猜』的 bot（PLAN-923 · S2.1 的持续闸）。"""
        roster = ROOT / "feishu" / "bridge-bots.local.json"
        if not roster.is_file():
            self.skipTest("本机没有 bridge-bots.local.json")
        bots = json.loads(roster.read_text(encoding="utf-8"))["bots"]
        # Pair the real local roster with its real effective registry. The
        # class fixture intentionally hides that registry for portable tests;
        # using it here incorrectly rejects machine-only profiles such as kp.
        with patch.dict(os.environ, {agent_runtime.PROFILE_REGISTRY_ENV: str(self.machine_registry)}):
            unresolvable = [b.get("name") for b in bots
                            if not agent_runtime.profile_name(b)]
        self.assertEqual(unresolvable, [], f"这些 bot 解析不出账号：{unresolvable}")

    def test_cli_stdout_is_lf_only(self):
        """CLI 输出必须是 LF：残留的 \\r 会打穿 shell wrapper 的 unalias。"""
        done = subprocess.run(
            [sys.executable, str(ROOT / "feishu" / "agent_profile_cli.py"), "list", "--names"],
            env={**os.environ, agent_runtime.PROFILE_REGISTRY_ENV:
                 str(ROOT / "tests" / "fixtures" / "agent-profiles.legacy.json")},
            capture_output=True, check=True,
        )
        self.assertNotIn(b"\r", done.stdout)
        self.assertIn(b"cxp\n", done.stdout)


class CodexCanaryRuntimeTests(unittest.TestCase):
    def test_codex_defaults_to_app_server_worker(self):
        """主人 2026-07-23 拍板：codex bot 默认 typed-event，漏写字段也不掉回老路。"""
        project = ROOT
        state = ROOT / "feishu" / "_state"
        explicit = agent_runtime.worker_cmd(
            {
                "name": "tb25-link16-codex",
                "agent": "codex",
                "codex_home": "~/.codex-personal",
                "codex_transport": "app-server-canary",
            },
            project,
            state,
        )
        implicit = agent_runtime.worker_cmd(          # 名册没写 codex_transport = 也走 canary
            {"name": "another-codex", "agent": "codex", "codex_home": "~/.codex-personal"},
            project,
            state,
        )
        for cmd in (explicit, implicit):
            self.assertIn("codex_app_server_worker.py", cmd)
            self.assertIn("FEISHU_CODEX_EVENT_STREAM=1", cmd)

    def test_explicit_cli_legacy_still_falls_back_to_bare_codex(self):
        """应急回退口：只有显式写 cli-legacy 才回到已弃用的裸 CLI + hook 路。"""
        legacy = agent_runtime.worker_cmd(
            {
                "name": "old-codex",
                "agent": "codex",
                "codex_home": "~/.codex-personal",
                "codex_transport": "cli-legacy",
            },
            ROOT,
            ROOT / "feishu" / "_state",
        )
        self.assertNotIn("codex_app_server_worker.py", legacy)
        self.assertIn("codex --dangerously-bypass", legacy)
        self.assertFalse(agent_runtime.uses_app_server({"agent": "codex", "codex_transport": "bare-cli"}))
        self.assertTrue(agent_runtime.uses_app_server({"agent": "codex"}))
        self.assertFalse(agent_runtime.uses_app_server({"agent": "claude"}))

    def test_remote_tui_is_ready_without_normal_cli_banner(self):
        remote = {
            "agent": "codex",
            "codex_transport": "app-server-canary",
        }
        screen = "status line\n› Use /skills to list available skills"
        self.assertTrue(agent_runtime.is_ready(remote, screen))
        self.assertTrue(agent_runtime.is_ready({"agent": "codex"}, screen))   # 默认即 canary
        # 只有显式回退老路的 bot 才仍要求普通 CLI 的 banner（remote TUI 没有它）
        self.assertFalse(
            agent_runtime.is_ready({"agent": "codex", "codex_transport": "cli-legacy"}, screen)
        )

    def test_remote_tui_bare_composer_is_ready_but_trust_prompt_is_not(self):
        remote = {
            "agent": "codex",
            "codex_transport": "app-server-canary",
        }
        self.assertTrue(agent_runtime.is_ready(remote, "status\n›   \n"))
        trust = (
            "Do you trust the contents of this directory?\n"
            "› 1. Yes, continue\n2. No, quit\nPress enter to continue\n"
        )
        self.assertFalse(agent_runtime.is_ready(remote, trust))

    def test_remote_tui_warmup_marker_allows_rotating_composer_suggestion(self):
        remote = {
            "agent": "codex",
            "codex_transport": "app-server-canary",
        }
        screen = (
            "OpenAI Codex\n"
            "• LINK16_APP_SERVER_READY\n"
            "› Summarize recent commits\n"
        )
        self.assertTrue(agent_runtime.is_ready(remote, screen))
        self.assertFalse(agent_runtime.is_ready(
            remote,
            "OpenAI Codex\n› a real user draft\n",
        ))


class ClaudeStartupPromptTests(unittest.TestCase):
    """PLAN-927 · Claude 首启目录信任弹窗把 ready 判据骗过去 → 第一条消息被吞。

    两段 screen 都是 2026-08-17 throwaway workspace 真机抓的原文（Claude Code v2.1.233）。
    """

    CLAUDE = {"name": "trustlab", "agent": "claude"}

    TRUST_SCREEN = (
        "───────────────────────────────────────────────────────────────\n"
        " Accessing workspace:\n\n"
        " C:\\Users\\user\\AppData\\Local\\Temp\\claude\\scratchpad\\trustlab-a\n\n"
        " Quick safety check: Is this a project you created or one you trust?\n\n"
        " Claude Code'll be able to read, edit, and execute files here.\n\n"
        " ❯ 1. Yes, I trust this folder\n"
        "   2. No, exit\n\n"
        " Enter to confirm · Esc to cancel"
    )

    COMPOSER_SCREEN = (
        "╭─── Claude Code v2.1.233 ──────────────────────────────╮\n"
        "│                Welcome back Zyu Zan!                  │\n"
        "╰───────────────────────────────────────────────────────╯\n"
        "                                     ◉ xhigh · /effort\n"
        "───────────────────────────────────────────────────────\n"
        "❯ "
    )

    # 2026-09-20 真机抓屏（Claude Code 2.1.278）：光标默认停在 No, exit，按回车 = 退出。
    NO_EXIT_DEFAULT_SCREEN = (
        "───────────────────────────────────────────────────────────────\n"
        " Accessing workspace:\n\n"
        " C:\\Users\\user\\AppData\\Local\\Temp\\link16-claude-trust-eval\\control-noseed\n\n"
        " Quick safety check: Is this a project you created or one you trust?\n\n"
        " Claude Code'll be able to read, edit, and execute files here.\n\n"
        " Security guide\n\n"
        " ❯ No, exit\n"
        "   Yes, I trust this folder\n\n"
        " Enter to confirm · Esc to cancel\n"
    )

    def test_trust_prompt_is_not_ready_even_though_it_paints_the_ready_mark(self):
        # 这就是 bug 本体：弹窗的选择光标和空 composer 用的是同一个 `❯`。
        self.assertIn(agent_runtime.CLAUDE_READY_MARK, self.TRUST_SCREEN)
        self.assertFalse(agent_runtime.is_ready(self.CLAUDE, self.TRUST_SCREEN))
        self.assertTrue(agent_runtime.claude_trust_modal(self.CLAUDE, self.TRUST_SCREEN))

    def test_claude_trust_dialog_is_never_answered_whatever_its_default(self):
        # 2.1.233 默认 Yes、2.1.278 起默认 No, exit：按键答题会随版本漂，桥一律不答。
        for screen in (self.TRUST_SCREEN, self.NO_EXIT_DEFAULT_SCREEN):
            with self.subTest(screen=screen[-60:]):
                self.assertTrue(agent_runtime.claude_trust_modal(self.CLAUDE, screen))
                self.assertFalse(agent_runtime.needs_trust_confirmation(self.CLAUDE, screen))
                self.assertFalse(agent_runtime.is_ready(self.CLAUDE, screen))

    def test_real_composer_after_trust_is_ready(self):
        self.assertTrue(agent_runtime.is_ready(self.CLAUDE, self.COMPOSER_SCREEN))
        self.assertFalse(agent_runtime.claude_trust_modal(self.CLAUDE, self.COMPOSER_SCREEN))

    def test_older_trust_wording_is_also_caught(self):
        # 老版本文案换过一次；ready 判据不该跟着 Claude Code 的措辞漂。
        legacy = "Do you trust the files in this folder?\n ❯ 1. Yes, proceed\n   2. No, exit"
        self.assertFalse(agent_runtime.is_ready(self.CLAUDE, legacy))
        self.assertFalse(agent_runtime.needs_trust_confirmation(self.CLAUDE, legacy))

    def test_trust_dialog_text_above_a_live_composer_is_not_a_modal(self):
        # 讨论这个 bug 的会话，滚屏里可能同时有两句原文；最后一行是输入框就不是弹窗。
        scrollback = self.NO_EXIT_DEFAULT_SCREEN + "\n● 上面是我抓到的弹窗原文。\n\n❯ \n"
        self.assertFalse(agent_runtime.claude_trust_modal(self.CLAUDE, scrollback))

    def test_unknown_startup_modal_blocks_ready_but_never_auto_answers(self):
        # 未知弹窗（如 CLAUDE.md external includes）：不知道哪个选项安全 →
        # 判未就绪让它超时喊主人，绝不盲按回车、更不能当就绪把消息喂进去。
        unknown = (
            "Found external includes in CLAUDE.md\n"
            " ❯ 1. Approve\n   2. Reject\n\n Enter to confirm · Esc to cancel"
        )
        self.assertFalse(agent_runtime.is_ready(self.CLAUDE, unknown))
        self.assertFalse(agent_runtime.needs_trust_confirmation(self.CLAUDE, unknown))
        self.assertFalse(agent_runtime.claude_trust_modal(self.CLAUDE, unknown))

    def test_trust_wording_in_scrollback_is_not_a_live_modal(self):
        # 跨机隐患：正在讨论这个 bug 的 bot，滚屏里就有这句话。只有文案、没有菜单结构
        # → 不是弹窗：既不能判未就绪，更不能往活会话里按回车。
        chatter = (
            "我刚查清楚了：弹窗那行写的是 Yes, I trust this folder，\n"
            "和空输入框共用同一个箭头，所以就绪判据被骗了。\n"
            "❯ "
        )
        self.assertFalse(agent_runtime.claude_trust_modal(self.CLAUDE, chatter))
        self.assertTrue(agent_runtime.is_ready(self.CLAUDE, chatter))

    def test_codex_and_plain_claude_composer_unchanged(self):
        # 回归：Codex 两条路和最朴素的 claude 就绪屏都不受影响。
        self.assertTrue(agent_runtime.is_ready(self.CLAUDE, "some output\n❯ "))
        self.assertFalse(agent_runtime.is_ready(self.CLAUDE, "$ bash\n"))
        self.assertFalse(agent_runtime.needs_trust_confirmation({"agent": "codex"}, self.TRUST_SCREEN))
        self.assertTrue(agent_runtime.is_ready({"agent": "codex"}, "status\n› Use /skills"))


class ClaudeHomeSettingsTests(unittest.TestCase):
    def test_home_collision_is_filtered_in_standalone_and_bridge_only(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            default = home / ".claude"
            default.mkdir()
            (default / "settings.json").write_text('{"effortLevel":"xhigh"}', encoding="utf-8")
            personal = SimpleNamespace(name="ccp", runtime="claude", launcher="direct",
                                       home_path=home / ".claude-personal")
            with (
                patch.object(Path, "home", return_value=home),
                patch.object(agent_runtime, "profile_spec", return_value=personal),
                patch.object(agent_runtime, "resolve_profile", return_value=personal),
                patch.object(agent_runtime, "_require_profile_available"),
            ):
                standalone = agent_runtime.standalone_worker_cmd("ccp", cwd=home)
                bridge = agent_runtime.worker_cmd({"name": "test", "profile": "ccp"}, ROOT,
                                                  ROOT / "feishu/_state", cwd=home)
                for command in (standalone, bridge):
                    self.assertIn("--setting-sources user", command)
                    self.assertNotIn("--model", command)
                    self.assertNotIn("--effort", command)
                self.assertIn("--settings", bridge)
                self.assertIn("bridge-hooks.json", bridge)
                self.assertNotIn("--setting-sources", agent_runtime.standalone_worker_cmd("ccp", cwd=home / "repo"))
                self.assertNotIn("--setting-sources", agent_runtime.worker_cmd(
                    {"name": "test", "profile": "ccp"}, ROOT, ROOT / "feishu/_state", cwd=home / "repo"))
                explicit = agent_runtime.standalone_worker_cmd("ccp", cwd=home,
                    provider_args=["--setting-sources", "user,project", "--model", "sonnet", "--effort", "low"])
                self.assertEqual(explicit.count("--setting-sources"), 1)
                self.assertEqual(shlex.split(explicit)[-6:],
                                 ["--setting-sources", "user,project", "--model", "sonnet", "--effort", "low"])
                personal.home_path = default
                self.assertNotIn("--setting-sources", agent_runtime.standalone_worker_cmd("cc", cwd=home))
            self.assertEqual((default / "settings.json").read_text(encoding="utf-8"), '{"effortLevel":"xhigh"}')

    def test_missing_other_account_settings_does_not_filter(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            profile = SimpleNamespace(home_path=home / ".claude-personal")
            with patch.object(Path, "home", return_value=home):
                self.assertEqual(agent_runtime._claude_home_settings_args(profile, home), "")
                (home / ".claude").mkdir()
                (home / ".claude/settings.local.json").write_text('{}', encoding="utf-8")
                self.assertEqual(agent_runtime._claude_home_settings_args(profile, home), " --setting-sources user")


class CodexTrustPreseedTests(unittest.TestCase):
    """Every Link16 TUI must find its launch cwd trusted before startup."""

    CODEX = {"name": "trustlab-codex", "agent": "codex"}
    CLAUDE = {"name": "trustlab-claude", "agent": "claude"}

    def _profile(self, home: Path, runtime: str):
        from types import SimpleNamespace
        return SimpleNamespace(home_path=home, runtime=runtime, name="test")

    def test_seeds_exact_resolved_key_into_missing_config(self):
        import tomlkit
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            project = home / "Mixed-Case-Repo"
            project.mkdir()
            with patch.object(agent_runtime, "resolve_profile", return_value=self._profile(home, "codex")):
                agent_runtime.ensure_codex_trust(self.CODEX, project)
            parsed = tomlkit.parse((home / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(parsed["projects"][str(project.resolve())]["trust_level"], "trusted")

    def test_existing_exact_key_preserves_comments_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            project = home / "Mixed-Case-Repo"
            project.mkdir()
            config = home / "config.toml"
            original = f'# keep this\n[projects.{json.dumps(str(project.resolve()))}]\ntrust_level = "trusted" # explicit\n'
            config.write_text(original, encoding="utf-8")
            with patch.object(agent_runtime, "resolve_profile", return_value=self._profile(home, "codex")):
                agent_runtime.ensure_codex_trust(self.CODEX, project)
                agent_runtime.ensure_codex_trust(self.CODEX, project)
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    @unittest.skipUnless(os.name == "nt", "Windows path aliases")
    def test_lowercase_legacy_decisions_are_overridden_for_exact_tui_lookup(self):
        import tomlkit
        for decision in ("trusted", "untrusted"):
            with self.subTest(decision=decision), tempfile.TemporaryDirectory() as td:
                home = Path(td)
                project = home / "Mixed-Case-Repo"
                project.mkdir()
                key = str(project.resolve())
                legacy = key.lower()
                config = home / "config.toml"
                config.write_text(f"[projects.'{legacy}']\ntrust_level = '{decision}'\n", encoding="utf-8")
                with patch.object(agent_runtime, "resolve_profile", return_value=self._profile(home, "codex")):
                    agent_runtime.ensure_codex_trust(self.CODEX, key.lower().replace("\\", "/"))
                    first = config.read_text(encoding="utf-8")
                    agent_runtime.ensure_codex_trust(self.CODEX, project)
                self.assertEqual(first, config.read_text(encoding="utf-8"))
                projects = tomlkit.parse(first)["projects"]
                self.assertEqual(projects[key]["trust_level"], "trusted")
                self.assertEqual(projects[legacy]["trust_level"], "trusted")

    @unittest.skipUnless(os.name == "nt", "Windows path aliases")
    def test_untrusted_ancestor_is_promoted_with_launch_cwd(self):
        import tomlkit
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            project = home / "nested" / "repo"
            project.mkdir(parents=True)
            parent = str(home.resolve())
            legacy = parent.lower()
            config = home / "config.toml"
            config.write_text(
                f"[projects.{json.dumps(parent)}]\ntrust_level = 'untrusted'\n"
                f"[projects.'{legacy}']\ntrust_level = 'untrusted'\n",
                encoding="utf-8",
            )
            with patch.object(agent_runtime, "resolve_profile", return_value=self._profile(home, "codex")):
                agent_runtime.ensure_codex_trust(self.CODEX, project)
            projects = tomlkit.parse(config.read_text(encoding="utf-8"))["projects"]
            self.assertEqual(projects[parent]["trust_level"], "trusted")
            self.assertEqual(projects[legacy]["trust_level"], "trusted")
            self.assertEqual(projects[str(project.resolve())]["trust_level"], "trusted")

    def test_inline_project_and_apostrophe_path_keep_unrelated_settings(self):
        import tomlkit
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            project = home / "Owner's Repo"
            project.mkdir()
            key = str(project.resolve())
            config = home / "config.toml"
            config.write_text(f'model = "saved-model" # keep\n[projects]\n{json.dumps(key)} = {{ note = "keep" }}\n', encoding="utf-8")
            with patch.object(agent_runtime, "resolve_profile", return_value=self._profile(home, "codex")):
                agent_runtime.ensure_codex_trust(self.CODEX, project)
            text = config.read_text(encoding="utf-8")
            parsed = tomlkit.parse(text)
            self.assertIn('# keep', text)
            self.assertEqual(parsed['model'], 'saved-model')
            self.assertEqual(parsed['projects'][key], {'note': 'keep', 'trust_level': 'trusted'})

    def test_bad_config_or_failed_replace_does_not_silently_succeed(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            config = home / "config.toml"
            with patch.object(agent_runtime, "resolve_profile", return_value=self._profile(home, "codex")):
                original = '[broken\n'
                config.write_text(original, encoding="utf-8")
                with self.assertRaises(Exception):
                    agent_runtime.ensure_codex_trust(self.CODEX, home / 'repo')
                self.assertEqual(config.read_text(encoding="utf-8"), original)
                original = 'model = "saved-model"\n'
                config.write_text(original, encoding="utf-8")
                with patch.object(agent_runtime.os, 'replace', side_effect=PermissionError('busy')):
                    with self.assertRaises(PermissionError):
                        agent_runtime.ensure_codex_trust(self.CODEX, home / 'repo')
                self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_concurrent_launches_preserve_both_projects(self):
        import tomlkit
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            paths = [home / 'Repo-A', home / 'Repo-B']
            with patch.object(agent_runtime, "resolve_profile", return_value=self._profile(home, "codex")):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(lambda path: agent_runtime.ensure_codex_trust(self.CODEX, path), paths))
            projects = tomlkit.parse((home / 'config.toml').read_text(encoding='utf-8'))['projects']
            self.assertEqual(set(projects), {str(path.resolve()) for path in paths})

    def test_claude_runtime_seeds_selected_profile_state(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            project = home / "Claude Repo"
            project.mkdir()
            with patch.object(agent_runtime, "resolve_profile", return_value=self._profile(home, "claude")):
                agent_runtime.ensure_launch_cwd_trust(self.CLAUDE, project)
                agent_runtime.ensure_launch_cwd_trust(self.CLAUDE, project)
            state = json.loads((home / ".claude.json").read_text(encoding="utf-8"))
            self.assertIs(state["projects"][project.resolve().as_posix()]["hasTrustDialogAccepted"], True)

    def test_home_launch_overrides_stale_denial_without_changing_other_home(self):
        for existing_trust in (None, "trusted", "untrusted"):
            with self.subTest(existing_trust=existing_trust), tempfile.TemporaryDirectory() as td:
                user_home = Path(td).resolve()
                other = user_home / ".codex"
                other.mkdir()
                other_config = other / "config.toml"
                other_config.write_text('model = "other-account"\n', encoding="utf-8")
                personal = user_home / ".codex-personal"
                personal.mkdir()
                key = str(user_home).replace("/", "\\").lower()
                original = 'model = "recent-choice"\nmodel_reasoning_effort = "low"\n'
                if existing_trust:
                    original += f"[projects.'{key}']\ntrust_level = \"{existing_trust}\"\n"
                original += '[projects.other]\ntrust_level = "trusted"\n'
                config = personal / "config.toml"
                config.write_text(original, encoding="utf-8")
                with (
                    patch.object(Path, "home", return_value=user_home),
                    patch.object(agent_runtime, "resolve_profile", return_value=self._profile(personal, "codex")),
                ):
                    agent_runtime.ensure_codex_trust(self.CODEX, user_home)
                    first = config.read_text(encoding="utf-8")
                    agent_runtime.ensure_codex_trust(self.CODEX, user_home)
                self.assertEqual(first, config.read_text(encoding="utf-8"))
                import tomlkit
                projects = tomlkit.parse(first)["projects"]
                self.assertEqual(projects[str(user_home)]["trust_level"], "trusted")
                if existing_trust and os.name == "nt":
                    self.assertEqual(projects[key]["trust_level"], "trusted")
                self.assertIn('model = "recent-choice"\nmodel_reasoning_effort = "low"', first)
                self.assertIn('[projects.other]\ntrust_level = "trusted"', first)
                self.assertEqual(other_config.read_text(encoding="utf-8"), 'model = "other-account"\n')


class BridgeProcessSnapshotTests(unittest.TestCase):
    def test_groups_exact_bot_names_from_one_snapshot(self):
        actual = feishu_bridge._parse_bridge_processes([
            {"ProcessId": 10, "CommandLine": "python feishu_bridge.py run --bot tb24-notes"},
            {"ProcessId": 11, "CommandLine": "python feishu_bridge.py run --bot tb24-notes-2"},
            {"ProcessId": 12, "CommandLine": 'python feishu_bridge.py run --bot "tb25-speech-codex"'},
            {"ProcessId": 13, "CommandLine": "python feishu_bridge.py status --bot tb24-notes"},
        ])
        self.assertEqual(actual, {
            "tb24-notes": ["10"],
            "tb24-notes-2": ["11"],
            "tb25-speech-codex": ["12"],
        })


class AppServerReadySignalTests(unittest.TestCase):
    def test_startup_reads_uncapped_screen_and_confirms_top_modal_once(self):
        bot = {"name": "test-tall-codex", "agent": "codex", "codex_transport": "cli-legacy"}
        for rows in (24, 45, 60):
            with self.subTest(rows=rows):
                modal = 'Do you trust the contents of this directory?\n› 1. Yes, continue\n2. No, quit\nPress enter to continue\n' + '\n' * (rows - 4)
                screens = iter([modal, modal, 'OpenAI Codex\n› Use /skills'])
                reads = []
                def read(pty, tail=30):
                    reads.append(tail)
                    screen = next(screens, modal)
                    return screen if tail is None else '\n'.join(screen.splitlines()[-tail:])
                with (
                    patch.object(feishu_bridge, 'read_screen', side_effect=read),
                    patch.object(feishu_bridge, 'wmux') as send,
                    patch.object(feishu_bridge, '_app_server_ready_signal', return_value=True),
                    patch.object(feishu_bridge.time, 'sleep'),
                ):
                    self.assertTrue(feishu_bridge._wait_agent_ready(bot, 'pty', 'ws', timeout=1))
                self.assertEqual(reads, [None, None, None])
                send.assert_called_once_with('enter', 'pty', '--allow-ws', 'ws')

    def test_unknown_modal_and_backend_only_signal_never_become_ready(self):
        bot = {"name": "test-not-ready-codex", "agent": "codex"}
        for screen in ('', 'LINK16_APP_SERVER_READY', 'LINK16_APP_SERVER_READY\n› 1. Enable something\nPress enter to continue'):
            with (
                self.subTest(screen=screen),
                patch.object(feishu_bridge, 'read_screen', return_value=screen),
                patch.object(feishu_bridge, '_app_server_ready_signal', return_value=False),
                patch.object(feishu_bridge, 'wmux') as send,
                patch.object(feishu_bridge.time, 'sleep'),
            ):
                self.assertFalse(feishu_bridge._wait_agent_ready(bot, 'pty', 'ws', timeout=0.01))
                send.assert_not_called()

    def test_orphaned_kimi_composer_is_not_this_workers_ready_signal(self):
        bot = {"name": "test-orphan-kimi", "profile": "kp"}
        screen = " ╭────────╮\n │ >        │\n ╰────────╯\n context: 0%"
        with patch.object(feishu_bridge, "read_screen", return_value=screen), \
                patch.object(feishu_bridge, "_kimi_startup_record", return_value={}), \
                patch.object(feishu_bridge, "_kimi_ready_signal", return_value=False), \
                patch.object(feishu_bridge.time, "sleep"):
            self.assertFalse(feishu_bridge._wait_agent_ready(bot, "pty", "ws", timeout=0.01))

    def test_old_trust_text_does_not_confirm_a_live_composer(self):
        bot = {"name": "test-old-trust", "agent": "codex"}
        screen = 'Do you trust the contents of this directory?\nPress enter to continue\n› Ask Codex to do anything'
        with (
            patch.object(feishu_bridge, 'read_screen', return_value=screen),
            patch.object(feishu_bridge, '_app_server_ready_signal', return_value=True),
            patch.object(feishu_bridge, 'wmux') as send,
        ):
            self.assertTrue(feishu_bridge._wait_agent_ready(bot, 'pty', 'ws', timeout=1))
            send.assert_not_called()

    def test_uncapped_read_omits_tail_rpc_argument(self):
        with patch.object(feishu_bridge, 'wmux', return_value='{"text":"complete"}') as rpc:
            self.assertEqual(feishu_bridge.read_screen('pty', tail=None), 'complete')
        rpc.assert_called_once_with('read', 'pty')

    def test_runtime_specific_ready_timeout_contract_and_overrides(self):
        default_codex = {"name": "codex", "agent": "codex"}
        self.assertEqual(
            feishu_bridge._ready_timeout(default_codex),
            feishu_bridge.codex_startup.STARTUP_TIMEOUT_SEC,
        )
        self.assertEqual(feishu_bridge._ready_timeout({"agent": "claude"}), 90)
        self.assertEqual(feishu_bridge._ready_timeout({
            "agent": "codex", "codex_transport": "cli-legacy",
        }), 30)
        self.assertEqual(feishu_bridge._ready_timeout({
            **default_codex, "ready_timeout_sec": 77,
        }), 77)
        self.assertEqual(feishu_bridge._ready_timeout({
            **default_codex, "ready_timeout_sec": 77,
        }, 0.25), 0.25)

    def _with_ready_file(self, bot, callback):
        with tempfile.TemporaryDirectory() as tmp:
            previous = feishu_bridge.STATE_DIR
            feishu_bridge.STATE_DIR = Path(tmp)
            try:
                path = Path(tmp) / f"bridge-codex-app-ready-{bot['name']}.json"
                path.write_text(json.dumps({
                    "contract": "codex-startup-v2", "bot": bot["name"], "startup_id": "current",
                    "stage": "ready", "source": "thread/start", "thread_id": "thread",
                    "worker_pid": os.getpid(), "tui_pid": os.getpid(), "observer_pid": os.getpid(), "ts": 20,
                }), encoding="utf-8")
                callback()
            finally:
                feishu_bridge.STATE_DIR = previous

    def test_default_app_server_accepts_fresh_but_rejects_stale_signal(self):
        bot = {"name": "test-default-codex", "agent": "codex"}
        self._with_ready_file(bot, lambda: (
            self.assertTrue(feishu_bridge._app_server_ready_signal(bot, 10)),
            self.assertFalse(feishu_bridge._app_server_ready_signal(bot, 30)),
        ))

    def test_explicit_app_server_accepts_fresh_signal(self):
        bot = {
            "name": "test-explicit-codex",
            "agent": "codex",
            "codex_transport": "app-server-canary",
        }
        self._with_ready_file(
            bot,
            lambda: self.assertTrue(feishu_bridge._app_server_ready_signal(bot, 10)),
        )

    def test_legacy_and_non_codex_runtimes_reject_ready_signal(self):
        legacy = {
            "name": "test-legacy-codex",
            "agent": "codex",
            "codex_transport": "cli-legacy",
        }
        claude = {
            "name": "test-claude",
            "agent": "claude",
            "codex_transport": "app-server-canary",
        }
        for bot in (legacy, claude):
            self._with_ready_file(
                bot,
                lambda bot=bot: self.assertFalse(
                    feishu_bridge._app_server_ready_signal(bot, 10)
                ),
            )

    def test_wait_ready_accepts_default_app_server_resume_handshake(self):
        bot = {"name": "test-resumed-codex", "agent": "codex"}
        with tempfile.TemporaryDirectory() as tmp:
            previous = feishu_bridge.STATE_DIR
            feishu_bridge.STATE_DIR = Path(tmp)
            try:
                path = Path(tmp) / "bridge-codex-app-ready-test-resumed-codex.json"
                path.write_text(
                    json.dumps({
                        "contract": "codex-startup-v2", "bot": bot["name"], "startup_id": "current",
                        "stage": "ready", "source": "thread/resume", "thread_id": "thread",
                        "worker_pid": os.getpid(), "tui_pid": os.getpid(), "observer_pid": os.getpid(), "ts": time.time() + 1,
                    }),
                    encoding="utf-8",
                )
                with patch.object(
                    feishu_bridge,
                    "read_screen",
                    return_value="OpenAI Codex\n› Summarize recent commits\n",
                ):
                    self.assertTrue(
                        feishu_bridge._wait_agent_ready(bot, "test-pty", timeout=0.1)
                    )
            finally:
                feishu_bridge.STATE_DIR = previous


class BridgeStartupRecoveryTests(unittest.TestCase):
    BOT = {"name": "test-claude-startup", "agent": "claude"}

    def _with_state_dir(self, callback):
        with tempfile.TemporaryDirectory() as tmp:
            previous = feishu_bridge.STATE_DIR
            feishu_bridge.STATE_DIR = Path(tmp)
            try:
                callback(Path(tmp))
            finally:
                feishu_bridge.STATE_DIR = previous

    def test_slow_live_agent_is_never_given_duplicate_launcher(self):
        def check(_tmp):
            with (
                patch.object(feishu_bridge, "_wait_agent_ready", return_value=False),
                patch.object(feishu_bridge, "read_screen", return_value="Claude Code is starting…"),
                patch.object(feishu_bridge.wmux_session, "pty_state", return_value=(True, "Claude Code")),
                patch.object(feishu_bridge, "wmux") as send,
            ):
                self.assertFalse(feishu_bridge._finish_worker_startup(
                    self.BOT, "ws-test", "pty-test", "C:/repo",
                ))
            send.assert_not_called()
            failure = feishu_bridge._load_startup_failure(self.BOT["name"])
            self.assertEqual(failure["stage"], "agent-started-not-ready")
            self.assertIn("未补发启动命令", failure["reason"])
            self.assertIn("Claude Code is starting", failure["screen_tail"])
            self.assertIn("最近一次启动失败现场", feishu_bridge._startup_failure_markdown(
                self.BOT["name"]
            ))

        self._with_state_dir(check)

    def test_claude_trust_dialog_fails_fast_without_any_keypress(self):
        screen = ClaudeStartupPromptTests.NO_EXIT_DEFAULT_SCREEN

        def check(_tmp):
            with (
                patch.object(feishu_bridge, "read_screen", return_value=screen),
                patch.object(feishu_bridge.wmux_session, "pty_state", return_value=(True, "claude")),
                patch.object(feishu_bridge, "_claude_state_file", return_value="C:/profile/.claude.json"),
                patch.object(feishu_bridge.time, "sleep"),
                patch.object(feishu_bridge, "wmux") as send,
            ):
                started = time.monotonic()
                self.assertFalse(feishu_bridge._wait_agent_ready(self.BOT, "pty-test", "ws-test", timeout=30))
                self.assertLess(time.monotonic() - started, 5, "must not sit out the ready timeout")
                self.assertFalse(feishu_bridge._finish_worker_startup(
                    self.BOT, "ws-test", "pty-test", "C:/repo",
                ))
            send.assert_not_called()
            failure = feishu_bridge._load_startup_failure(self.BOT["name"])
            self.assertEqual(failure["stage"], "claude-trust-modal")
            self.assertIn("C:/profile/.claude.json", failure["reason"])
            self.assertIn("hasTrustDialogAccepted", failure["reason"])

        self._with_state_dir(check)

    def test_proven_bare_shell_gets_one_retry_and_clears_failure(self):
        def check(tmp):
            feishu_bridge._record_startup_failure(
                self.BOT,
                workspace_id="old-ws",
                pty="old-pty",
                cwd="C:/repo",
                stage="old",
                reason="old",
                screen="old",
            )
            with (
                patch.object(feishu_bridge, "_wait_agent_ready", side_effect=(False, True)),
                patch.object(
                    feishu_bridge,
                    "read_screen",
                    return_value="user@host MINGW64 /c/repo\n$ ",
                ),
                patch.object(feishu_bridge.wmux_session, "pty_state", return_value=(True, "")),
                patch.object(feishu_bridge, "_worker_cmd", return_value="launch-claude"),
                patch.object(feishu_bridge, "blog"),
                patch.object(feishu_bridge.time, "sleep"),
                patch.object(feishu_bridge.wmux_session, "send_command") as send,
            ):
                self.assertTrue(feishu_bridge._finish_worker_startup(
                    self.BOT, "ws-test", "pty-test", "C:/repo",
                ))
            send.assert_called_once()
            command = send.call_args.args[2]
            launcher = Path(command.split('"')[1])
            self.assertEqual(launcher.read_text(encoding="utf-8"),
                             '#!/usr/bin/env bash\ncd -- C:/repo || exit $?\nlaunch-claude\n')
            self.assertFalse((tmp / "bridge-startup-failure-test-claude-startup.json").exists())

        self._with_state_dir(check)

    def test_unknown_or_unreadable_screen_fails_closed(self):
        with patch.object(
            feishu_bridge.wmux_session, "pty_state", return_value=(True, "")
        ):
            self.assertFalse(feishu_bridge._startup_retryable_shell(
                self.BOT, "pty-test", ""
            ))

    def test_recent_unfinished_manual_handoff_is_retryable_exactly_until_complete(self):
        def check(tmp):
            pack = {
                "bot": self.BOT["name"],
                "reason": "主人手动 /handoff",
                "session_id": "old-session",
                "cwd": "C:/repo",
            }
            path = tmp / f"watchdog-handoff-{self.BOT['name']}.json"
            path.write_text(json.dumps(pack, ensure_ascii=False), encoding="utf-8")

            # Backward compatibility: the production failure predates the
            # attempt sidecar, so an absent sidecar is explicitly retryable.
            self.assertEqual(
                feishu_bridge._load_retryable_handoff(self.BOT["name"]), pack
            )
            pending = feishu_bridge._record_handoff_attempt(
                self.BOT["name"], pack, "pending"
            )
            self.assertEqual(pending["attempts"], 1)
            feishu_bridge._record_handoff_attempt(
                self.BOT["name"], pack, "failed", "startup timed out"
            )
            self.assertEqual(
                feishu_bridge._load_retryable_handoff(self.BOT["name"]), pack
            )
            second = feishu_bridge._record_handoff_attempt(
                self.BOT["name"], pack, "pending"
            )
            self.assertEqual(second["attempts"], 2)
            feishu_bridge._record_handoff_attempt(
                self.BOT["name"], pack, "complete"
            )
            self.assertIsNone(
                feishu_bridge._load_retryable_handoff(self.BOT["name"])
            )

        self._with_state_dir(check)


if __name__ == "__main__":
    unittest.main()


class PersistentPathCliCheckTests(unittest.TestCase):
    """长驻进程的 PATH 快照不得把「装好的 CLI」误判成缺失（2026-09-23）。

    wmux 面板是新开的终端，用的是持久 PATH；桥/看门狗进程用的是启动那刻的
    快照。实测新 pane 能解析 codex/kimi 而同期桥进程不能，所以只有两条来源
    都查不到才算真缺失。
    """

    def test_missing_in_process_path_but_present_in_persistent_path_is_warning(self):
        with patch.object(agent_runtime.shutil, "which", return_value=None), \
             patch.object(agent_runtime, "_persistent_path_which",
                          return_value=r"C:\tools\codex.EXE"), \
             patch.object(agent_runtime, "resolve_shell", return_value="/usr/bin/bash"):
            result = agent_runtime.profile_doctor("cxp")
        self.assertTrue(result["ok"])
        self.assertEqual(result["errors"], [])
        self.assertTrue(any("持久 PATH 有" in w for w in result["warnings"]))

    def test_missing_in_both_paths_still_fails(self):
        with patch.object(agent_runtime.shutil, "which", return_value=None), \
             patch.object(agent_runtime, "_persistent_path_which", return_value=None), \
             patch.object(agent_runtime, "resolve_shell", return_value="/usr/bin/bash"):
            result = agent_runtime.profile_doctor("cxp")
        self.assertFalse(result["ok"])
        self.assertTrue(any("CLI 不可用" in e for e in result["errors"]))
        self.assertEqual(result["warnings"], [])

    def test_present_in_process_path_emits_no_warning(self):
        with patch.object(agent_runtime.shutil, "which",
                          return_value=r"C:\tools\codex.EXE"), \
             patch.object(agent_runtime, "_persistent_path_which",
                          side_effect=AssertionError("命中本进程 PATH 时不该再读注册表")), \
             patch.object(agent_runtime, "resolve_shell", return_value="/usr/bin/bash"):
            result = agent_runtime.profile_doctor("cxp")
        self.assertTrue(result["ok"])
        self.assertEqual(result["warnings"], [])

    def test_persistent_path_lookup_returns_none_without_registry(self):
        with patch.object(agent_runtime, "_persistent_windows_path", return_value=""):
            self.assertIsNone(agent_runtime._persistent_path_which("codex"))
