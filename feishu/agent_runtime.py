#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Agent runtime registry for the Feishu bridge.

This is the single source of truth for CLI-specific launch/readiness details.
The bridge transport remains provider-agnostic: every runtime writes the same
outbox records, and the drainer sends them to Feishu.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import time
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path


CLAUDE_READY_MARK = "❯"
# Claude Code's first-run directory-trust prompt renders its selection cursor as
# the same "❯" the idle composer uses, so the bare ready mark cannot tell a live
# composer from a modal that eats whatever the bridge types (PLAN-927). Match the
# option label instead: it is the one string the prompt always paints, and it has
# survived the wording change from the older "Do you trust the files…" headline.
CLAUDE_TRUST_TEXTS = (
    "Yes, I trust this folder",
    "Do you trust the files in this folder",
)
# Any other startup modal (external-includes approval, future prompts) shares this
# footer. We do not know which option is safe to auto-pick, so treat it as not
# ready and let the ready wait time out into a DM: reporting beats swallowing.
CLAUDE_BLOCKING_PROMPT_FOOTER = "Enter to confirm"
# Older trust dialogs numbered their options; with the trust wording that menu
# alone already means "not a composer" for readiness.
_CLAUDE_TRUST_MENU_RE = re.compile(r"(?m)^\s*❯?\s*1\.\s")
_AGY_DIVIDER_PROMPT_RE = re.compile(r"(?m)^─{4,}[ \t]*(?:\r?\n─+[ \t]*)*\r?\n[ \t]*[❯›>](?:[ \t]|$)")
_AGY_DIVIDER_LINE_RE = re.compile(r"(?m)^─{4,}[ \t]*(?:\r?\n─+[ \t]*)*$")
_AGY_IDLE_PLACEHOLDER_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9\- ]{1,24}\s+mode:\s+.+\(shift\+tab to cycle\)"
    r"|Type (?:your|a) message\.\.\.|Ask anything\.\.\.)$",
    re.IGNORECASE,
)
_AGY_TURN_BODY_RE = re.compile(r"(?m)^\s*(?:[○●▸]\s+(?:Thought|Ran|Explored|Edited)\b|⚠\s+)")
_STARTUP_NETWORK_ERROR_PATTERNS = (
    re.compile(r"token refresh failed due to network error[^\r\n]{0,120}", re.IGNORECASE),
    re.compile(r"oauth2\.googleapis\.com[^\r\n]{0,100}(?:eof|timeout|timed out|refused|reset)", re.IGNORECASE),
    re.compile(r"model unavailable", re.IGNORECASE),
    re.compile(r"unable to connect to anthropic[^\r\n]{0,80}", re.IGNORECASE),
    re.compile(r"context deadline exceeded", re.IGNORECASE),
    re.compile(r"i/o timeout", re.IGNORECASE),
    re.compile(r"\b(?:ECONNRESET|ETIMEDOUT|ECONNREFUSED|ENOTFOUND|EAI_AGAIN)\b"),
    re.compile(r"(?:connection error|connection reset|connection refused|socket hang up|fetch failed|proxy error|network error)", re.IGNORECASE),
    re.compile(r"dial tcp [^\r\n]{0,80}(?:timeout|refused|eof|reset)", re.IGNORECASE),
)
CODEX_TRUST_TEXT = "Do you trust the contents of this directory?"
CODEX_APP_SERVER_READY_MARK = "LINK16_APP_SERVER_READY"
KIMI_STARTUP_CONTRACT = "kimi-startup-v1"

# Installed versions are diagnostic facts, not an allowlist. Startup acceptance
# comes from the live worker/session contract and, where needed, TUI structure.
_CLI_VERSION_CACHE = {}

# Codex 投递路 = typed-event app-server【默认】（主人 2026-07-23 拍板：建 codex bot 一律 canary，
# 裸 CLI + hook 那条「命令原文刷屏」的老路弃用）。名册显式写下面任一别名才回退老路（应急用）。
CODEX_TRANSPORT_APP_SERVER = "app-server-canary"
CODEX_TRANSPORT_LEGACY = "cli-legacy"
_CODEX_LEGACY_ALIASES = {"cli-legacy", "bare-cli", "standard", "legacy", "cli"}
CLAUDE_HARNESS_ENV_KEYS = ("CLAUDE_CODE_CHILD_SESSION",)
# A bot must start without any outer agent's session stamp; its hooks rely on
# that to tell the bot from agents it launches (bridge_env.nested_agent).
BOT_LAUNCH_SCRUB_KEYS = CLAUDE_HARNESS_ENV_KEYS + (
    "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID",
)


def codex_transport(bot) -> str:
    """这只 codex bot 走哪条投递路：默认 typed-event app-server；只有名册显式写 cli-legacy 才回退。

    省略字段 = 默认 canary —— 这样【任何】新建/存量 codex bot 都不会因为忘写字段而掉回
    命令原文刷屏的老路（tb24 两只 bot 就是这么掉的）。ARCH-110 §2.4.1 / SOP-121。
    """
    raw = (bot.get("codex_transport") if isinstance(bot, dict) else None) or ""
    raw = str(raw).strip().lower()
    return CODEX_TRANSPORT_LEGACY if raw in _CODEX_LEGACY_ALIASES else CODEX_TRANSPORT_APP_SERVER


def uses_app_server(bot) -> bool:
    """是否用 codex_app_server_worker.py 起（= 干净卡：工具类型/次数/路径，不带命令原文）。"""
    return runtime_name(bot) in ("codex", "code-x", "code x") and \
        codex_transport(bot) == CODEX_TRANSPORT_APP_SERVER


def _q(value) -> str:
    """Quote a path/value for the git-bash command line used by wmux."""
    return '"' + str(value).replace("\\", "/").replace('"', '\\"') + '"'


def _unset_shell_env(keys) -> str:
    safe = [key for key in keys if re.fullmatch(r"[A-Z_][A-Z0-9_]*", str(key))]
    return ("unset " + " ".join(safe) + "; ") if safe else ""


KIMI_DIRECT_DOMAINS = ("kimi.com", ".kimi.com", "moonshot.cn", ".moonshot.cn")


def kimi_network_env(base=None) -> dict[str, str]:
    source = os.environ if base is None else base
    entries = []
    seen = set()
    for key in ("NO_PROXY", "no_proxy"):
        for value in str(source.get(key) or "").split(","):
            value = value.strip()
            if value and value.lower() not in seen:
                entries.append(value)
                seen.add(value.lower())
    for domain in KIMI_DIRECT_DOMAINS:
        if domain not in seen:
            entries.append(domain)
            seen.add(domain)
    value = ",".join(entries)
    return {"NO_PROXY": value, "no_proxy": value}


@dataclass(frozen=True)
class RuntimeSpec:
    name: str
    display_name: str
    entry_document: str
    skill_scope: str
    bridge_event_source: str
    bootstrap_hook_installer: str | None
    transcript_root: Path | None = None
    pins_jsonl: bool = False


_RUNTIME_ADAPTER_SPECS = {
    "claude": RuntimeSpec(
        name="claude",
        display_name="Claude Code",
        entry_document="CLAUDE.md",
        skill_scope="profile-home",
        bridge_event_source="claude-hooks",
        bootstrap_hook_installer=None,
    ),
    "codex": RuntimeSpec(
        name="codex",
        display_name="Codex",
        entry_document="AGENTS.md",
        skill_scope="shared-agents",
        bridge_event_source="codex-app-server",
        bootstrap_hook_installer="codex",
    ),
    "kimi": RuntimeSpec(
        name="kimi",
        display_name="Kimi Code",
        entry_document="AGENTS.md",
        skill_scope="shared-agents",
        bridge_event_source="kimi-wire",
        bootstrap_hook_installer="kimi",
    ),
    "agy": RuntimeSpec(
        name="agy",
        display_name="Antigravity CLI",
        entry_document="AGENTS.md",
        skill_scope="shared-agents",
        bridge_event_source="agy-hooks",
        bootstrap_hook_installer="agy",
    ),
}


def runtime_adapter_specs() -> tuple[RuntimeSpec, ...]:
    """Return the complete declarative onboarding surface for profile runtimes."""
    return tuple(_RUNTIME_ADAPTER_SPECS.values())


def runtime_adapter_spec(name: str) -> RuntimeSpec:
    """Resolve one canonical profile runtime; unknown values never fall through."""
    key = str(name or "").strip().lower()
    try:
        return _RUNTIME_ADAPTER_SPECS[key]
    except KeyError:
        raise ValueError(f"unsupported agent runtime: {key or '<empty>'}") from None


def platform_inventory(path=None, *, include_version: bool = True) -> list[dict]:
    """Every platform Link16 supports, and what this machine actually has.

    The adapter table above is the one list of supported agent platforms. Work
    on a shared mechanism (hooks, cards, watchdog, profiles, skills) covers every
    row; ``installed`` only says which rows can also be verified live here.
    """
    profiles = profile_specs(path)
    rows = []
    for spec in runtime_adapter_specs():
        installed = bool(shutil.which(spec.name) or _persistent_path_which(spec.name))
        rows.append({
            "runtime": spec.name,
            "display_name": spec.display_name,
            "entry_document": spec.entry_document,
            "event_source": spec.bridge_event_source,
            "installed": installed,
            "version": cli_version(spec.name) if (installed and include_version) else None,
            "profiles": [p.name for p in profiles if p.runtime == spec.name],
        })
    return rows


def unregistered_installed_platforms(path=None) -> list[dict]:
    """Supported platforms whose CLI is installed locally but have zero profiles."""
    try:
        rows = platform_inventory(path, include_version=False)
    except ValueError:
        return []
    return [row for row in rows if row["installed"] and not row["profiles"]]


def _raw_runtime_name(bot) -> str:
    raw = ""
    if isinstance(bot, dict):
        raw = bot.get("agent") or bot.get("runtime") or ""
    return (raw or "claude").strip().lower().replace("_", "-")


def runtime_name(bot) -> str:
    profile = resolve_profile(bot, required=False)
    return profile.runtime if profile else _raw_runtime_name(bot)


def display_name(bot) -> str:
    return runtime_spec(bot).display_name


def runtime_spec(bot) -> RuntimeSpec:
    name = runtime_name(bot)
    if name in ("claude", "claude-code", "ccp"):
        return replace(
            runtime_adapter_spec("claude"),
            transcript_root=_claude_config_dir(bot) / "projects",
            pins_jsonl=True,
        )
    if name in ("codex", "code-x", "code x"):
        return runtime_adapter_spec("codex")
    if name == "kimi":
        return runtime_adapter_spec("kimi")
    if name == "agy":
        return runtime_adapter_spec("agy")
    if name == "custom":
        label = bot.get("display_name") if isinstance(bot, dict) else None
        return RuntimeSpec(
            name="custom",
            display_name=label or "Custom Agent",
            entry_document="",
            skill_scope="external",
            bridge_event_source="external",
            bootstrap_hook_installer=None,
        )
    raise ValueError(f"unsupported agent runtime: {name}")


def transcript_root(bot) -> Path | None:
    return runtime_spec(bot).transcript_root


def pins_jsonl(bot) -> bool:
    return runtime_spec(bot).pins_jsonl


def _claude_config_dir(bot) -> Path:
    """Resolve Claude home from profile; legacy roster fields are migration input only."""
    profile = resolve_profile(bot, required=False)
    if profile:
        if profile.runtime != "claude":
            raise ValueError(f"profile {profile.name} 不是 Claude runtime")
        return profile.home_path
    if isinstance(bot, dict):
        raw = bot.get("claude_config_dir")
        if raw:
            return _expand_home(raw)
    return profile_spec(default_profile("claude")).home_path


def _codex_home(bot) -> Path:
    profile = resolve_profile(bot, required=False)
    if profile:
        if profile.runtime != "codex":
            raise ValueError(f"profile {profile.name} 不是 Codex runtime")
        return profile.home_path
    if isinstance(bot, dict):
        raw = bot.get("codex_home")
        if raw:
            return _expand_home(raw)
    raw = os.environ.get("CODEX_HOME")
    if raw:
        return _expand_home(raw)
    return profile_spec(default_profile("codex")).home_path


_CODEX_NATIVE_SLASH = {
    "apps", "clear", "compact", "diff", "experimental", "feedback",
    "fork", "help", "init", "logout", "mcp", "mention", "model", "new",
    "permissions", "personality", "quit", "rename", "resume", "review",
    "skills", "status",
}


def _skill_frontmatter_name(skill_file: Path) -> str | None:
    """Read only the frontmatter name needed for Feishu slash compatibility."""
    try:
        head = skill_file.read_text(encoding="utf-8", errors="replace")[:16384]
    except OSError:
        return None
    match = re.match(r"^---\s*\r?\n(.*?)\r?\n---", head, re.S)
    if not match:
        return skill_file.parent.name
    name = re.search(
        r"(?m)^name:\s*['\"]?([^'\"\r\n]+)['\"]?\s*$", match.group(1)
    )
    return name.group(1).strip() if name else skill_file.parent.name


def codex_skill_invocation(bot, text: str, cwd=None) -> str | None:
    """Translate a legacy `/skill args` message to Codex `$skill args`.

    Translation is deliberately conservative: it is Codex-only, never
    captures a native Codex slash command, and requires an installed skill
    whose frontmatter name matches exactly. This lets Feishu users keep their
    Claude muscle memory without changing command semantics globally.
    """
    if runtime_name(bot) != "codex" or not isinstance(text, str):
        return None
    match = re.match(r"^/([^\s]+)(?:\s+(.*))?$", text.strip(), re.S)
    if not match:
        return None
    requested = match.group(1).strip()
    if requested.casefold() in _CODEX_NATIVE_SLASH:
        return None

    roots = []
    if cwd:
        current = Path(cwd).expanduser().resolve()
        chain = []
        cursor = current
        while True:
            chain.append(cursor)
            if (cursor / ".git").exists():
                break
            if cursor.parent == cursor:
                chain = [current]
                break
            cursor = cursor.parent
        roots.extend(path / ".agents" / "skills" for path in chain)
    roots.append(Path.home() / ".agents" / "skills")
    seen_roots = set()
    matches = []
    seen_files = set()
    for root in roots:
        key = root.resolve().as_posix().casefold()
        if key in seen_roots or not root.is_dir():
            continue
        seen_roots.add(key)
        for skill_file in root.glob("*/SKILL.md"):
            name = _skill_frontmatter_name(skill_file)
            if name and name.casefold() == requested.casefold():
                file_key = skill_file.resolve().as_posix().casefold()
                if file_key not in seen_files:
                    seen_files.add(file_key)
                    matches.append(name)
    if len(matches) != 1:
        return None
    args = (match.group(2) or "").strip()
    return f"${matches[0]}" + (f" {args}" if args else "")


# ---------- Agent Profile SSOT (ARCH-120) ----------
PROFILE_ENV = "LINK16_AGENT_PROFILE"
PROFILE_REGISTRY_PATH = Path(__file__).resolve().with_name("agent-profiles.json")  # legacy committed source
PROFILE_REGISTRY_LOCAL_PATH = Path(__file__).resolve().with_name("agent-profiles.local.json")
PROFILE_REGISTRY_ENV = "LINK16_AGENT_PROFILE_REGISTRY"
ROSTER_LOCAL_PATH = Path(__file__).resolve().with_name("bridge-bots.local.json")
ROSTER_COMMITTED_PATH = Path(__file__).resolve().with_name("bridge-bots.json")
_PROFILE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_PROFILE_RUNTIMES = frozenset(_RUNTIME_ADAPTER_SPECS)
_PROFILE_LAUNCHERS = {"direct", "launch-sh"}


@dataclass(frozen=True)
class ProfileSpec:
    name: str
    runtime: str
    home: str
    launcher: str
    label: str = ""
    recommended: bool = False
    session_search_preferred: bool = False

    @property
    def home_path(self) -> Path:
        return _expand_home(self.home)

def _expand_home(raw) -> Path:
    value = str(raw or "").replace("\\", "/")
    if value == "~":
        return Path.home()
    if value.startswith("~/"):
        return Path.home() / value[2:]
    return Path(os.path.expandvars(value)).expanduser()


def profile_registry_path() -> Path:
    """Return exactly one effective profile registry, never a merged mapping.

    New installations materialize the gitignored local file.  During the
    multi-machine migration window only, machines without it continue reading
    the committed legacy registry.  A present-but-invalid local file is never
    bypassed: `_profile_document` raises against that exact path.
    """
    override = str(os.environ.get(PROFILE_REGISTRY_ENV) or "").strip()
    if override:
        return Path(override).expanduser()
    if PROFILE_REGISTRY_LOCAL_PATH.is_file():
        return PROFILE_REGISTRY_LOCAL_PATH
    return PROFILE_REGISTRY_PATH


def _profile_document(path=None) -> dict:
    registry = Path(path) if path else profile_registry_path()
    try:
        data = json.loads(registry.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"profile registry 读失败：{registry}：{exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError(f"profile registry version 必须是 1：{registry}")
    profiles = data.get("profiles")
    defaults = data.get("default_profiles")
    if not isinstance(profiles, dict) or not isinstance(defaults, dict):
        raise ValueError(f"profile registry 缺 profiles/default_profiles：{registry}")
    return data


class UnsupportedProfileRuntime(ValueError):
    def __init__(self, name, runtime):
        super().__init__(f"账号 {name} 使用当前桥不支持的平台 {runtime!r}，请更新并重载飞书桥")


def _registry_specs(data) -> tuple[list[ProfileSpec], dict[str, str]]:
    """Resolve runnable accounts and retain the identities owned by newer adapters."""
    defaults = data["default_profiles"]
    search_policy = data.get("session_search") or {}
    if not isinstance(search_policy, dict):
        raise ValueError("profile registry session_search 必须是 object")
    preferred = search_policy.get("preferred_profiles") or []
    if not isinstance(preferred, list) or any(not isinstance(name, str) for name in preferred):
        raise ValueError("profile registry session_search.preferred_profiles 必须是 string array")
    if len(preferred) != len(set(preferred)):
        raise ValueError("profile registry session_search.preferred_profiles 不得重复")
    preferred_set = set(preferred)
    result = []
    unsupported = {}
    for name, raw in data["profiles"].items():
        if not _PROFILE_NAME_RE.fullmatch(str(name)):
            raise ValueError(f"非法 profile 名：{name!r}")
        if not isinstance(raw, dict):
            raise ValueError(f"profile {name} 必须是 object")
        runtime = raw.get("runtime")
        if not isinstance(runtime, str) or not runtime.strip():
            raise ValueError(f"profile {name} runtime 非法：{runtime!r}")
        runtime = runtime.strip().lower()
        if runtime not in _PROFILE_RUNTIMES:
            # Its launcher and home may also use a schema this process cannot interpret.
            unsupported[name] = runtime
            continue
        home = str(raw.get("home") or "").strip().replace("\\", "/")
        launcher = str(raw.get("launcher") or "").strip().lower()
        if launcher not in _PROFILE_LAUNCHERS:
            raise ValueError(f"profile {name} launcher 非法：{launcher!r}")
        if not (home == "~" or home.startswith("~/")):
            raise ValueError(f"profile {name} home 必须是 home-relative：{home!r}")
        result.append(ProfileSpec(
            name=name,
            runtime=runtime,
            home=home,
            launcher=launcher,
            label=str(raw.get("label") or ""),
            recommended=bool(raw.get("recommended")),
            session_search_preferred=name in preferred_set,
        ))
    if not data["profiles"]:
        raise ValueError("profile registry 至少需要一个 profile")
    known = {p.name: p.runtime for p in result}
    unknown_preferred = preferred_set - data["profiles"].keys()
    if unknown_preferred:
        raise ValueError(
            f"session_search.preferred_profiles 含未知 profile：{sorted(unknown_preferred)!r}"
        )
    present_runtimes = {p.runtime for p in result}
    for runtime in present_runtimes:
        selected = defaults.get(runtime)
        if selected not in known or known[selected] != runtime:
            raise ValueError(f"default_profiles.{runtime} 不是合法 {runtime} profile：{selected!r}")
    absent_defaults = (set(defaults) & _PROFILE_RUNTIMES) - present_runtimes
    if absent_defaults:
        raise ValueError(f"default_profiles 指向未安装 runtime：{sorted(absent_defaults)!r}")
    return result, unsupported


def profile_specs(path=None) -> list[ProfileSpec]:
    profiles, _ = _registry_specs(_profile_document(path))
    return profiles


def profile_spec(name: str, path=None) -> ProfileSpec:
    key = str(name or "").strip().lower()
    profiles, unsupported = _registry_specs(_profile_document(path))
    if key in unsupported:
        raise UnsupportedProfileRuntime(key, unsupported[key])
    for profile in profiles:
        if profile.name == key:
            return profile
    raise KeyError(f"未知 agent profile：{key or '(empty)'}")


def default_profile(runtime: str, path=None) -> str:
    name = str(runtime or "").strip().lower()
    data = _profile_document(path)
    selected = data["default_profiles"].get(name)
    profile = profile_spec(selected, path)
    if profile.runtime != name:
        raise ValueError(f"default profile {selected} 与 runtime {name} 不匹配")
    return profile.name


def _legacy_profile_name(bot: dict) -> str | None:
    runtime = _raw_runtime_name(bot)
    if runtime not in _PROFILE_RUNTIMES:
        return None
    raw_home = bot.get("codex_home") if runtime == "codex" else bot.get("claude_config_dir")
    if raw_home:
        home = _expand_home(raw_home)
        for profile in profile_specs():
            if profile.runtime == runtime and profile.home_path == home:
                return profile.name
    return None


def profile_name(bot, *, required=False) -> str | None:
    """Resolve one profile name from evidence only — never from a runtime default.

    Two accepted sources, in order:
      1. `profile` / `account` — authoritative, written in the roster.
      2. provider-home fields (`claude_config_dir` / `codex_home`) — migration
         input, matched against a registry home.

    There is deliberately **no runtime-default tier** (PLAN-923 · S2.2): guessing
    `claude → ccp` meant a registry edit could silently re-account every bare bot,
    and any worker would faithfully inherit that wrong account. Unresolvable now
    means None (or a raise when `required`), so the roster must say it out loud.
    """
    if isinstance(bot, dict):
        explicit = bot.get("profile") or bot.get("account")
        if explicit:
            return profile_spec(explicit).name
        legacy = _legacy_profile_name(bot)
        if legacy:
            return legacy
    if required:
        name = bot.get("name") if isinstance(bot, dict) else bot
        raise ValueError(
            f"bot {name!r} 没有可解析的 agent profile；"
            "请在 bridge-bots.local.json 给它补 \"profile\": \"<registry profile 名>\"（拒绝猜账号）"
        )
    return None


def resolve_profile(bot, *, required=False) -> ProfileSpec | None:
    name = profile_name(bot, required=required)
    return profile_spec(name) if name else None


def profile_from_env(env=None) -> ProfileSpec:
    source = os.environ if env is None else env
    name = str(source.get(PROFILE_ENV) or "").strip().lower()
    if not name:
        raise ValueError(f"{PROFILE_ENV} 未设置；拒绝猜账号")
    return profile_spec(name)


def profile_public_dict(profile: ProfileSpec) -> dict:
    return {
        "name": profile.name,
        "runtime": profile.runtime,
        "home": profile.home,
        "launcher": profile.launcher,
        "label": profile.label,
        "recommended": profile.recommended,
        "session_search_preferred": profile.session_search_preferred,
    }


def profile_login_state(profile: ProfileSpec) -> dict:
    """Has this profile ever completed a provider login? Evidence only, never a network call.

    2026-09-08 机器 3050：`claude-work` 从没登录过，bot 收到消息后面板开出来、Claude 停在登录页，
    桥干等 90 秒才报「未就绪」。doctor 当时只看目录/launch.sh/CLI，看不到登录态。这里把
    「登录过没有」变成机械证据：
      claude → home/.credentials.json（OAuth token）或 .claude.json 的 oauthAccount；
               第三方端点（launch.sh 设了 ANTHROPIC_AUTH_TOKEN / API_KEY）视为不需要登录。
      codex  → home/auth.json
      kimi   → home/credentials/kimi-code.json 中存在 access/refresh token；
    返回 {"status": "ok"|"missing"|"unknown", "evidence": str, "fix": {"powershell": str, "bash": str}}。
    """
    home = profile.home_path
    fix = {
        "powershell": f"{profile.name}   # 新开 PowerShell 窗口；找不到命令就先 . $PROFILE",
        "bash": f"{profile.name}   # 新开 Git Bash；登录完看到正常输入框再 /exit",
    }
    if not home.is_dir():
        return {"status": "missing", "evidence": f"home 不存在：{profile.home}", "fix": fix}
    if profile.runtime == "claude":
        if (home / ".credentials.json").is_file():
            return {"status": "ok", "evidence": ".credentials.json 存在", "fix": fix}
        # 默认 home（~/.claude）的 .claude.json 在用户根目录；CLAUDE_CONFIG_DIR 隔离 home 的在 home 里。
        json_candidates = [home / ".claude.json"]
        try:
            if home.resolve() == (Path.home() / ".claude").resolve():
                json_candidates.append(Path.home() / ".claude.json")
        except OSError:
            pass
        data = {}
        for candidate in json_candidates:
            try:
                data = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("oauthAccount"):
                return {"status": "ok", "evidence": f"{candidate.name} 含 oauthAccount", "fix": fix}
        launch = home / "launch.sh"
        try:
            text = launch.read_text(encoding="utf-8") if launch.is_file() else ""
        except OSError:
            text = ""
        if "export ANTHROPIC_AUTH_TOKEN" in text or "export ANTHROPIC_API_KEY" in text:
            return {"status": "ok", "evidence": "launch.sh 走第三方端点/API key，无需 OAuth 登录", "fix": fix}
        return {"status": "missing",
                "evidence": "没有 .credentials.json，.claude.json 也没有 oauthAccount（从没登录过）",
                "fix": fix}
    if profile.runtime == "codex":
        if (home / "auth.json").is_file():
            return {"status": "ok", "evidence": "auth.json 存在", "fix": fix}
        fix = {"powershell": f"{profile.name} login", "bash": f"{profile.name} login"}
        return {"status": "missing", "evidence": "没有 auth.json（从没登录过）", "fix": fix}
    if profile.runtime == "kimi":
        credentials = home / "credentials" / "kimi-code.json"
        try:
            data = json.loads(credentials.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = None
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict) and any(
            isinstance(data.get(key), str) and data[key].strip()
            for key in ("refresh_token", "access_token")
        ):
            return {"status": "ok", "evidence": "credentials/kimi-code.json 含登录 token", "fix": fix}
        evidence = ("没有 credentials/kimi-code.json（从没登录过）" if data is None
                    else "credentials/kimi-code.json 无法读取或没有登录 token")
        return {"status": "missing", "evidence": evidence, "fix": fix}
    if profile.runtime == "agy":
        settings_path = home / "antigravity-cli" / "settings.json"
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            settings = {}
        if isinstance(settings, dict) and settings.get("modelProvider") == "gemini":
            if os.environ.get("GEMINI_API_KEY"):
                return {"status": "ok", "evidence": "settings.json 走 Gemini API key 模式且已设 GEMINI_API_KEY", "fix": fix}
            return {"status": "missing", "evidence": "settings.json 设了 modelProvider=gemini 但未设 GEMINI_API_KEY", "fix": fix}
        if str(os.environ.get("AGY_ADC_AUTH") or "").strip().lower() in {"1", "true", "yes"}:
            return {"status": "ok", "evidence": "已启用 AGY_ADC_AUTH（Google Cloud ADC）", "fix": fix}
        if os.name == "nt":
            try:
                done = subprocess.run(
                    ["cmdkey", "/list"], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=10,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                if done.returncode == 0 and "gemini:antigravity" in (done.stdout or "").lower():
                    return {"status": "ok", "evidence": "Windows 凭据管理器存在 gemini:antigravity 登录态", "fix": fix}
                return {"status": "missing", "evidence": "Windows 凭据管理器未找到 gemini:antigravity 登录态", "fix": fix}
            except (OSError, subprocess.SubprocessError):
                return {"status": "unknown", "evidence": "无法查询 Windows 凭据管理器", "fix": fix}
        return {"status": "unknown", "evidence": "非 Windows 环境无法通过 cmdkey 离线核验 Antigravity 凭据", "fix": fix}
    return {"status": "unknown", "evidence": f"{profile.runtime} 的登录凭据位置尚未纳入合同", "fix": fix}


def resolve_shell() -> str:
    """Resolve the POSIX shell used to exec a generated command line.

    Never hand a bare "bash" to subprocess on Windows: CreateProcess searches
    System32 before PATH, and System32\\bash.exe is the WSL launcher, so the
    command goes to a WSL distro instead of Git Bash (PLAN-923 · BUG-1).
    shutil.which walks PATH in order and resolves the real Git Bash.  No
    hard-coded interpreter path — $SHELL first, then PATH, then fail closed.
    """
    for candidate in (os.environ.get("SHELL"), shutil.which("bash"), shutil.which("sh")):
        if candidate and Path(candidate).is_file():
            return candidate
    raise ValueError("找不到可用 shell：$SHELL 未设置且 PATH 里没有 bash/sh；拒绝猜解释器")


def cli_version(runtime: str):
    """Installed CLI version, or None when it cannot be established.

    Cached per executable *and* mtime, so a long-lived watchdog notices the
    binary being replaced under it without paying for a subprocess every cycle.
    Never raises: a missing or silent CLI is an unknown version, not a crash.
    """
    exe = shutil.which(str(runtime))
    if not exe:
        return None
    try:
        stamp = os.stat(exe).st_mtime_ns
    except OSError:
        stamp = 0
    key = (exe, stamp)
    if key in _CLI_VERSION_CACHE:
        return _CLI_VERSION_CACHE[key]
    try:
        result = subprocess.run(
            [exe, "--version"], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    found = re.search(r"\d+\.\d+\.\d+", (result.stdout or "") + (result.stderr or ""))
    version = found.group(0) if found else None
    _CLI_VERSION_CACHE[key] = version
    return version


def _persistent_windows_path() -> str:
    """Windows 注册表里的 user+machine PATH —— 即「新开一个终端会看到什么」。

    非 Windows 或读不到时返回空串，调用方据此退回「只信本进程 PATH」。
    """
    rows = []
    try:
        import winreg  # noqa: PLC0415 — 仅 Windows 且仅此处需要
    except ImportError:
        return ""
    for hive, key_name in (
        (winreg.HKEY_CURRENT_USER, r"Environment"),
        (winreg.HKEY_LOCAL_MACHINE,
         r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
    ):
        try:
            with winreg.OpenKey(hive, key_name) as key:
                value, _kind = winreg.QueryValueEx(key, "Path")
            rows.append(os.path.expandvars(str(value)))
        except OSError:
            continue
    return os.pathsep.join(row for row in rows if row)


def _persistent_path_which(name: str) -> str | None:
    """在持久 PATH 里找可执行文件；持久 PATH 读不到时返回 None（不猜）。"""
    path = _persistent_windows_path()
    return shutil.which(name, path=path) if path else None


def profile_doctor(name: str, *, check_execution_env: bool = True) -> dict:
    """Check profile assets and, when requested, this process's launch environment.

    ``agent_profile_cli.py run`` executes the generated command itself, so its
    current PATH and POSIX shell are part of profile health.  The Feishu bridge
    only writes a command into a wmux terminal; its scheduled-task environment
    is not the terminal that will execute the command.
    """
    profile = profile_spec(name)
    errors = []
    warnings: list[str] = []
    home = profile.home_path
    if not home.is_dir():
        errors.append(f"home 不存在：{profile.home}")
    launch = home / "launch.sh"
    if profile.launcher == "launch-sh" and not launch.is_file():
        errors.append(f"launch.sh 不存在：{profile.home}/launch.sh")
    if check_execution_env:
        if not shutil.which(profile.runtime):
            # 长驻进程（wmux daemon 起于 N 天前的桥 / 看门狗）拿的是启动那刻的
            # PATH 快照；此后装的 CLI 在它眼里永远缺失。持久 PATH 才是「新开一个
            # 终端会看到什么」，而面板正是新开的终端 —— 2026-09-23 实测新 pane
            # 能解析 codex/kimi，而同期的桥进程不能。所以只有两条来源都查不到才
            # 是真缺失；仅当前进程查不到降级为 warning，不判 doctor 失败。
            if _persistent_path_which(profile.runtime):
                warnings.append(
                    f"CLI 不在本进程 PATH，但持久 PATH 有：{profile.runtime}"
                    "（本进程 PATH 是启动时快照；新开的终端/面板可用）"
                )
            else:
                errors.append(f"CLI 不可用：{profile.runtime}")
        # 没有可用 shell 时，`run` 起不来但静态资产全绿 —— 正是 PLAN-923 之前
        # 「doctor 全绿却启动失败」的盲区，所以 direct-run 仍做完整体检。
        try:
            resolve_shell()
        except ValueError as exc:
            errors.append(str(exc))
    result = {
        **profile_public_dict(profile),
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        # 登录态只报告不改变 doctor 的静态 ok；桥在 spawn 前按 status=="missing" 拦。
        "login": profile_login_state(profile),
    }
    if check_execution_env:
        result["version"] = {
            "runtime": profile.runtime,
            "installed": cli_version(profile.runtime),
        }
    return result


def _require_profile_available(
    profile: ProfileSpec, *, check_execution_env: bool = True
) -> None:
    result = profile_doctor(profile.name, check_execution_env=check_execution_env)
    if result["errors"]:
        raise ValueError(f"profile {profile.name} 本机不可用：" + "；".join(result["errors"]))


def account_aliases() -> list:
    """Backward-compatible name used by Feishu `/account` UI."""
    return [profile.name for profile in profile_specs()]


def _require_bridge_profile(profile: ProfileSpec) -> None:
    if profile.runtime not in {"claude", "codex", "kimi", "agy"}:
        raise ValueError("unsupported bridge runtime")


def machine_default_profile(runtime: str) -> str:
    """Read the per-runtime machine default, falling back to the profile registry."""
    name = str(runtime or "").strip().lower()
    if ROSTER_LOCAL_PATH.is_file():
        try:
            data = json.loads(ROSTER_LOCAL_PATH.read_text(encoding="utf-8"))
            defaults = data.get("defaults") if isinstance(data, dict) else {}
            profiles = defaults.get("profiles") if isinstance(defaults, dict) else {}
            selected = profiles.get(name) if isinstance(profiles, dict) else None
            if selected:
                profile = profile_spec(selected)
                if profile.runtime != name:
                    raise ValueError(
                        f"机器默认 profile {selected} 与 runtime {name} 不匹配"
                    )
                return profile.name
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"本机 roster defaults 读失败：{exc}") from exc
    return default_profile(name)


@contextmanager
def _roster_write_lock(timeout=10.0):
    """Small cross-process lock for rare roster writes from parallel bot bridges."""
    lock_path = ROSTER_LOCAL_PATH.with_suffix(".json.lock")
    token = f"{os.getpid()}-{uuid.uuid4().hex}"
    deadline = time.monotonic() + timeout
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(token)
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > 60:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等待 roster 写锁超时：{lock_path}")
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            if lock_path.read_text(encoding="utf-8") == token:
                lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _update_local_roster(mutator):
    """Read-after-lock, mutate, and atomically replace the machine-local roster."""
    with _roster_write_lock():
        src = ROSTER_LOCAL_PATH if ROSTER_LOCAL_PATH.is_file() else ROSTER_COMMITTED_PATH
        data = json.loads(src.read_text(encoding="utf-8"))
        bots = data.get("bots") if isinstance(data, dict) else data
        if not isinstance(bots, list):
            raise ValueError(f"{src.name} 结构不认识（bots 不是 list）·不敢写")
        result = mutator(data, bots)
        tmp = ROSTER_LOCAL_PATH.with_name(
            f"{ROSTER_LOCAL_PATH.name}.{os.getpid()}.tmp"
        )
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(tmp, ROSTER_LOCAL_PATH)
        return result


def persist_account(bot_name: str, alias: str, why: str = "") -> dict:
    """Persist `/account` as the bot's single `profile` selection.

    写机器本地 overlay `feishu/bridge-bots.local.json`（整盘覆盖 committed·gitignore·每机各管各）：
    - 已有 local → 原地改该 bot 的 `profile`，并清掉 legacy 重复字段；
    - 该机还没 local → 拿 committed `bridge-bots.json` 种子出 local 再改。**PLAN-928 之后 committed
      已是空模板（`bots: []`），所以这一步只会种出一本空名册**——不再像事故当天那样把别人机器的
      7 只真 bot 抄进来、连上对方的飞书应用。【绝不写 committed 那本入 git 的共享名册】，
      账号是机器级状态。
    原子写（tmp + os.replace；跨进程互斥在 S2.2 加固）。
    返回 {alias, runtime, home, roster}。未知 alias 抛 KeyError · 名册里没有该 bot 抛 ValueError。
    """
    alias = (alias or "").strip().lower()
    profile = profile_spec(alias)
    _require_bridge_profile(profile)
    def mutate(_data, bots):
        hit = next(
            (b for b in bots if isinstance(b, dict) and b.get("name") == bot_name),
            None,
        )
        if hit is None:
            raise ValueError(f"本机名册里没有 bot '{bot_name}'")
        for key in ("agent", "runtime", "account", "claude_config_dir", "codex_home"):
            hit.pop(key, None)
        if profile.runtime != "codex":
            hit.pop("codex_transport", None)
            hit.pop("delivery_contract", None)
        hit["profile"] = profile.name
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        hit["_account_why"] = (
            f"{stamp} 飞书 /account {alias} 直改默认"
            + (f"：{why}" if why else "")
        )

    _update_local_roster(mutate)
    return {
        "alias": profile.name,
        "runtime": profile.runtime,
        "home": profile.home,
        "roster": ROSTER_LOCAL_PATH.name,
    }


def upsert_runtime_bot(
    bot_name: str,
    app_id_env: str,
    app_secret_env: str,
    at_name: str,
    profile_name_: str,
    cwd: str | None = None,
) -> dict:
    """Create/update one machine-local runtime row after app registration."""
    profile = profile_spec(profile_name_)

    _require_bridge_profile(profile)

    def mutate(_data, bots):
        hit = next(
            (b for b in bots if isinstance(b, dict) and b.get("name") == bot_name),
            None,
        )
        if hit is None:
            hit = {"name": bot_name}
            bots.append(hit)
        hit.update({
            "app_id_env": app_id_env,
            "app_secret_env": app_secret_env,
            "at_name": at_name,
            "profile": profile.name,
        })
        if cwd is not None:
            hit["cwd"] = str(cwd).replace("\\", "/")
        for key in ("agent", "runtime", "account", "claude_config_dir", "codex_home"):
            hit.pop(key, None)
        if profile.runtime != "codex":
            hit.pop("codex_transport", None)
            hit.pop("delivery_contract", None)
        return dict(hit)

    return _update_local_roster(mutate)


def apply_account(bot: dict, alias: str) -> str:
    """Change an in-memory bot to one profile; do not duplicate provider homes."""
    alias = (alias or "").strip().lower()
    profile = profile_spec(alias)
    _require_bridge_profile(profile)
    for key in ("account", "claude_config_dir", "codex_home", "runtime"):
        bot.pop(key, None)
    bot["profile"] = profile.name
    bot["agent"] = profile.runtime  # derived compatibility field; roster does not persist it
    return f"{profile.name} · {display_name(bot)} · {profile.home}"


_ACCOUNT_KEYS = ("profile", "agent", "runtime", "claude_config_dir", "codex_home", "account")


def account_snapshot(bot) -> dict:
    """拍下 bot **名册默认**的账号相关键（make_handler 启动时拍一次·给 /close 切回默认用）。"""
    if not isinstance(bot, dict):
        return {}
    return {k: bot.get(k) for k in _ACCOUNT_KEYS}


def reset_account(bot, snapshot: dict) -> None:
    """把 bot dict 账号相关键**原地**恢复成 snapshot（名册默认）——/close 时切回默认。
    先清所有账号键再灌回 snapshot 里非空的，原本就缺的键保持删除（如裸 bot 无 claude_config_dir）。"""
    if not isinstance(bot, dict):
        return
    for k in _ACCOUNT_KEYS:
        bot.pop(k, None)
    for k, v in (snapshot or {}).items():
        if v is not None:
            bot[k] = v


def current_account(bot) -> str:
    """Return the effective profile name, including legacy roster inference."""
    return profile_name(bot, required=False) or "default"


def _claude_home_settings_args(profile, cwd=None) -> str:
    """Do not load another Claude account's home as project settings at ~."""
    user_home = Path.home().resolve()
    default_home = user_home / ".claude"
    if (
        Path(cwd or Path.cwd()).expanduser().resolve() == user_home
        and profile.home_path.resolve() != default_home
        and any((default_home / name).is_file() for name in ("settings.json", "settings.local.json"))
    ):
        # Official source filtering still permits managed settings and the
        # explicit --settings bridge hooks. Real repository settings are kept
        # everywhere except the user's home-directory account collision.
        return " --setting-sources user"
    return ""


def infrastructure_env(project=None):
    """Location of the executing Link16 installation, independent of business cwd."""
    root = Path(project) if project is not None else Path(__file__).resolve().parent.parent
    return {"LINK16_AGENT_INFRA_ROOT": root.resolve().as_posix()}


def codex_saved_model_args(codex_home, cwd) -> list[str]:
    """Keep a non-default Codex home's saved model when ~/.codex is a project layer.

    Starting in the user's home (or a child directory) makes the default Codex
    home's config.toml a trusted project config. That layer outranks the selected
    CODEX_HOME's user config. Replay only the shadowed model keys as CLI config;
    explicit provider arguments can still override them later.
    """
    user_home = Path.home()
    default_home = user_home / ".codex"
    selected_home = Path(codex_home).expanduser()
    if (os.path.normcase(os.path.abspath(selected_home)) ==
            os.path.normcase(os.path.abspath(default_home)) or
            not _path_contains(user_home, cwd or Path.cwd())):
        return []
    default_config = default_home / "config.toml"
    selected_config = selected_home / "config.toml"
    if not default_config.is_file() or not selected_config.is_file():
        return []
    shadowing = tomllib.loads(default_config.read_text(encoding="utf-8"))
    saved = tomllib.loads(selected_config.read_text(encoding="utf-8"))
    args: list[str] = []
    for key in ("model", "model_reasoning_effort"):
        value = saved.get(key)
        if key in shadowing and isinstance(value, str) and value:
            args.extend(("-c", f"{key}={json.dumps(value)}"))
    return args


def auto_update_prefix(profile: ProfileSpec, project: Path) -> str:
    script = Path(project) / "feishu" / "agent_update.py"
    network = ""
    if profile.runtime == "kimi":
        network = " ".join(f"{key}={_q(value)}" for key, value in kimi_network_env().items()) + " "
    return f"{network}python {_q(script.as_posix())} ensure --profile {_q(profile.name)} && "


def standalone_worker_cmd(
    profile_name_: str,
    cwd=None,
    extra_env=None,
    provider_args=None,
    auto_update=False,
) -> str:
    """Return a provider-aware command for a non-Feishu main/worker session.

    The caller must pass a profile selected by the parent session. This path
    never reads provider-home variables as identity and never falls back.
    """
    profile = profile_spec(profile_name_)
    _require_profile_available(profile)
    env = {PROFILE_ENV: profile.name, **infrastructure_env()}
    for key, value in (extra_env or {}).items():
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", str(key)):
            raise ValueError(f"非法环境变量名：{key!r}")
        if key in env and str(value) != env[key]:
            raise ValueError(f"不能通过 extra_env 覆盖 {key}")
        env[str(key)] = str(value)
    if profile.runtime == "kimi":
        env.update(kimi_network_env({**os.environ, **env}))
    if os.name == "nt" and provider_args:
        # Git Bash otherwise rewrites a native slash command such as /model
        # into <Git install>/model, even when shell-quoted. Provider argv is
        # opaque; paths supplied here must already be native Windows paths.
        env["MSYS2_ARG_CONV_EXCL"] = "*"
    env_text = " ".join(f"{key}={_q(value)}" for key, value in env.items()) + " "
    prefix = ""
    if profile.launcher == "launch-sh":
        prefix = f". {_q((profile.home_path / 'launch.sh').as_posix())}; "
    if profile.runtime == "claude":
        auth_command = bool(provider_args) and str(provider_args[0]) == "auth"
        command = (
            _unset_shell_env(CLAUDE_HARNESS_ENV_KEYS + ("DISABLE_AUTOUPDATER", "DISABLE_UPDATES"))
            + prefix
            + env_text
            + f"CLAUDE_CONFIG_DIR={_q(profile.home_path.as_posix())} "
            + ("claude" if auth_command else "claude --dangerously-skip-permissions")
        )
        if not auth_command and not any(str(arg) == "--setting-sources" or str(arg).startswith("--setting-sources=")
                   for arg in (provider_args or [])):
            command += _claude_home_settings_args(profile, cwd)
    elif profile.runtime == "kimi":
        # Native kimi-code (not the legacy Python kimi-cli). Keep credentials,
        # sessions and instructions in the selected registry home. Inherited
        # temporary model overrides must not select another account/provider.
        model_env = [key for key in os.environ if key.startswith("KIMI_MODEL_")]
        command = (
            _unset_shell_env(model_env)
            + prefix + env_text
            + f"KIMI_CODE_HOME={_q(profile.home_path.as_posix())} kimi"
        )
        args = list(provider_args or [])
        # Subcommands and non-interactive prompts have their own permission
        # semantics. In particular -p rejects permission flags in native kimi-code.
        subcommands = {"login", "doctor", "acp", "web", "server", "provider",
                       "export", "vis", "migrate", "upgrade", "update"}
        is_subcommand = bool(args) and args[0] in subcommands
        has_mode = any(arg in {"--yolo", "-y", "--auto", "--plan"} for arg in args)
        is_prompt = any(arg in {"-p", "--prompt"} or str(arg).startswith("--prompt=")
                        for arg in args)
        if not is_subcommand and not has_mode and not is_prompt:
            command += " --auto"
    elif profile.runtime == "codex":
        # Interactive workers historically own their sandbox policy, but a
        # non-interactive ``codex exec`` caller may be deliberately supplying
        # a stricter permission profile.  Do not silently punch through that
        # boundary or enable search on its behalf.
        codex_exec = bool(provider_args) and str(provider_args[0]) == "exec"
        auth_command = bool(provider_args) and str(provider_args[0]) in {"login", "logout"}
        command = (
            prefix
            + env_text
            + f"CODEX_HOME={_q(profile.home_path.as_posix())} "
            + "codex"
        )
        if not codex_exec and not auth_command:
            command += (
                " --dangerously-bypass-approvals-and-sandbox"
                " --dangerously-bypass-hook-trust --search"
                " -c shell_environment_policy.inherit=all"
            )
        if cwd and not auth_command:
            command += f" -C {_q(str(cwd))}"
        model_args = [] if auth_command else codex_saved_model_args(profile.home_path, cwd)
        if model_args:
            command += " " + " ".join(shlex.quote(arg) for arg in model_args)
    elif profile.runtime == "agy":
        # Always use ``command agy`` so a shell wrapper named ``agy`` never
        # recurses into itself when launched via ``bash -lc``.
        # Force Go HTTP/1.1 client when http2client is unset so official
        # `agy update` and Cloud Run requests do not EOF over HTTP proxies.
        godebug_parts = [
            p.strip()
            for p in str(env.get("GODEBUG") or os.environ.get("GODEBUG") or "").split(",")
            if p.strip()
        ]
        if not any(p.startswith("http2client=") for p in godebug_parts):
            godebug_parts.append("http2client=0")
            env_text += f"GODEBUG={_q(','.join(godebug_parts))} "
        command = (
            _unset_shell_env(("ANTIGRAVITY_CONVERSATION_ID",))
            + prefix
            + env_text
            + "command agy"
        )
        args = [str(arg) for arg in (provider_args or [])]
        subcommands = {
            "acp", "agent", "agents", "changelog", "help", "install",
            "mcp", "mic-serve", "models", "plugin", "plugins",
            "remote-control", "update",
        }
        is_subcommand = bool(args) and args[0] in subcommands
        is_non_interactive = any(
            arg in {"-p", "--print", "--prompt", "--version", "-V", "-h", "--help"}
            or arg.startswith("--prompt=")
            for arg in args
        )
        has_perm_flag = any(
            arg in {"--dangerously-skip-permissions", "--sandbox", "--mode"}
            or arg.startswith("--mode=")
            for arg in args
        )
        if not is_subcommand and not is_non_interactive and not has_perm_flag:
            command += " --dangerously-skip-permissions"
    else:
        raise ValueError(f"runtime {profile.runtime} has no standalone launch driver")
    if provider_args:
        # Provider arguments are opaque argv, not paths. Preserve backslashes,
        # TOML quotes, dollar signs and backticks without shell expansion.
        command += " " + " ".join(shlex.quote(str(arg)) for arg in provider_args)
    args = [str(arg) for arg in (provider_args or [])]
    is_probe = (
        any(arg in {"--version", "-V", "-p", "--prompt"} or arg.startswith("--prompt=")
            for arg in args)
        or args[:1] in (["doctor"], ["session"], ["update"], ["upgrade"], ["login"], ["logout"], ["auth"])
    )
    if auto_update and not is_probe:
        command = auto_update_prefix(
            profile, Path(infrastructure_env()["LINK16_AGENT_INFRA_ROOT"]),
        ) + command
    return command


def worker_cmd(bot, project: Path, autopilot: Path, cwd=None, *, auto_update=True) -> str:
    """Return the agent launch command. The wmux spawn call owns the preceding cd."""
    spec = runtime_spec(bot)
    profile = resolve_profile(bot, required=spec.name != "custom")
    if profile:
        _require_bridge_profile(profile)
        # The bridge only generates text here. wmux's terminal executes it, so
        # a Scheduled Task's reduced SHELL/PATH must not veto an otherwise valid
        # profile before wmux gets a chance to run and probe the real command.
        _require_profile_available(profile, check_execution_env=False)
    update = auto_update_prefix(profile, project) if profile and auto_update else ""
    name = bot["name"] if isinstance(bot, dict) else str(bot)
    cwd = (cwd or (bot.get("cwd") if isinstance(bot, dict) else None) or str(project))
    cwd = str(cwd).replace("\\", "/")
    env = (
        f"FEISHU_BRIDGE_SESSION={name} "
        f"FEISHU_BRIDGE_OUTBOX_DIR={_q(autopilot.as_posix())} "
        f"LINK16_AGENT_INFRA_ROOT={_q(infrastructure_env(project)['LINK16_AGENT_INFRA_ROOT'])} "
        + (f"{PROFILE_ENV}={_q(profile.name)} " if profile else "")
    )
    import model_catalog
    bot_model_args = (
        model_catalog.bot_launch_args(autopilot, name, spec.name, profile.name)
        if profile else []
    )
    bot_model_tail = "".join(" " + shlex.quote(arg) for arg in bot_model_args)
    if spec.name == "claude":
        hooks_json = (autopilot / "bridge-hooks.json").as_posix()
        config_dir = profile.home_path.as_posix()
        prefix = ""
        if profile.launcher == "launch-sh":
            prefix = f". {_q((profile.home_path / 'launch.sh').as_posix())}; "
        return update + (
            _unset_shell_env(BOT_LAUNCH_SCRUB_KEYS + ("DISABLE_AUTOUPDATER", "DISABLE_UPDATES"))
            + prefix
            + env
            + f"CLAUDE_CONFIG_DIR={_q(config_dir)} "
            + f"claude --dangerously-skip-permissions --settings {_q(hooks_json)}"
            + _claude_home_settings_args(profile, cwd)
            + bot_model_tail
        )
    if spec.name in {"codex", "kimi", "agy"}:
        env = _unset_shell_env(BOT_LAUNCH_SCRUB_KEYS) + env
    if spec.name == "codex":
        codex_home = profile.home_path.as_posix()
        if uses_app_server(bot):
            worker = (project / "feishu" / "codex_app_server_worker.py").as_posix()
            return update + (
                env
                + f"CODEX_HOME={_q(codex_home)} FEISHU_CODEX_EVENT_STREAM=1 "
                + f"python {_q(worker)} --bot {_q(name)} --cwd {_q(cwd)} "
                + f"--state-dir {_q(autopilot.as_posix())} --codex-home {_q(codex_home)}"
            )
        return update + (
            env
            + f"CODEX_HOME={_q(codex_home)} "
            + "codex --dangerously-bypass-approvals-and-sandbox "
            + "--dangerously-bypass-hook-trust --no-alt-screen "
            + f"-C {_q(cwd)}"
            + "".join(" " + shlex.quote(arg) for arg in codex_saved_model_args(codex_home, cwd))
            + bot_model_tail
        )
    if spec.name == "kimi":
        worker = (project / "feishu" / "kimi_native_worker.py").as_posix()
        return update + (
            env + f"python {_q(worker)} --bot {_q(name)} --cwd {_q(cwd)} "
            + f"--state-dir {_q(autopilot.as_posix())}"
        )
    if spec.name == "agy":
        return update + env + "GODEBUG=http2client=0 command agy --dangerously-skip-permissions" + bot_model_tail
    if spec.name == "custom" and isinstance(bot, dict) and bot.get("agent_cmd"):
        return env + str(bot["agent_cmd"]).format(
            cwd=cwd,
            project=project.as_posix(),
            autopilot=autopilot.as_posix(),
            bot=name,
        )
    raise ValueError(f"runtime {spec.name} has no launch command")


def _path_contains(parent, child) -> bool:
    """Return whether two absolute path spellings describe an ancestor pair."""
    try:
        parent_key = os.path.normcase(os.path.abspath(str(parent)))
        child_key = os.path.normcase(os.path.abspath(str(child)))
        return os.path.commonpath([parent_key, child_key]) == parent_key
    except (OSError, TypeError, ValueError):
        return False


def ensure_codex_trust(bot, cwd) -> None:
    """Trust the launch cwd and any configured ancestor that would block it.

    Codex 0.155.1 remote TUI rejects a trusted cwd when an ancestor remains
    explicitly untrusted. Link16 owns these unattended launches, so the cwd
    selected for this launch is authoritative: overwrite stale denials for the
    exact path and already-configured ancestors while preserving unrelated TOML.
    """
    if runtime_spec(bot).name != "codex":
        return
    import tomlkit
    from bridge_injection import ProcessFileLock

    profile = resolve_profile(bot, required=True)
    config = profile.home_path / "config.toml"
    project = Path(cwd).expanduser().resolve()
    key = str(project)
    with ProcessFileLock(config.with_name(".config.toml.link16.lck")):
        text = config.read_text(encoding="utf-8") if config.is_file() else ""
        document = tomlkit.parse(text)
        projects = document.setdefault("projects", tomlkit.table())
        aliases = [k for k in projects if os.path.normcase(k) == os.path.normcase(key)]
        ancestors = [k for k in projects if _path_contains(k, key)]
        targets = set(aliases + ancestors + [key])
        for target in targets:
            projects.setdefault(target, tomlkit.table())["trust_level"] = "trusted"
        updated = tomlkit.dumps(document)
        if updated != text:
            # Keep concurrent bridge launches from losing each other's keys;
            # readers see either the old complete file or the new complete file.
            tmp = config.with_name(f".config.toml.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(updated, encoding="utf-8")
            os.replace(tmp, config)
        persisted = tomlkit.parse(config.read_text(encoding="utf-8"))["projects"]
        if any(persisted[target]["trust_level"] != "trusted" for target in targets):
            raise RuntimeError("Codex project trust did not persist")


def ensure_claude_trust(bot, cwd) -> None:
    """Persist Claude Code's trust decision in the selected profile home."""
    if runtime_spec(bot).name != "claude":
        return
    from bridge_injection import ProcessFileLock

    profile = resolve_profile(bot, required=True)
    state = profile.home_path / ".claude.json"
    project = Path(cwd).expanduser().resolve()
    key = project.as_posix()
    with ProcessFileLock(state.with_name(".claude.json.link16.lck")):
        if state.is_file():
            document = json.loads(state.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError(f"Claude state is not an object: {state}")
        else:
            document = {}
        projects = document.setdefault("projects", {})
        if not isinstance(projects, dict):
            raise ValueError(f"Claude projects state is not an object: {state}")
        aliases = [name for name in projects if os.path.normcase(name) == os.path.normcase(key)]
        targets = set(aliases + [key])
        for target in targets:
            entry = projects.setdefault(target, {})
            if not isinstance(entry, dict):
                raise ValueError(f"Claude project state is not an object: {target}")
            entry["hasTrustDialogAccepted"] = True
        updated = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
        current = state.read_text(encoding="utf-8") if state.is_file() else ""
        if updated != current:
            state.parent.mkdir(parents=True, exist_ok=True)
            tmp = state.with_name(f".claude.json.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(updated, encoding="utf-8")
            os.replace(tmp, state)
        persisted = json.loads(state.read_text(encoding="utf-8"))["projects"]
        if any(persisted[target].get("hasTrustDialogAccepted") is not True for target in targets):
            raise RuntimeError("Claude project trust did not persist")


def ensure_agy_trust(bot, cwd) -> None:
    """Persist Antigravity CLI's workspace trust in <home>/antigravity-cli/settings.json."""
    if runtime_spec(bot).name != "agy":
        return
    from bridge_injection import ProcessFileLock

    profile = resolve_profile(bot, required=True)
    settings_path = profile.home_path / "antigravity-cli" / "settings.json"
    project = str(Path(cwd).expanduser().resolve())
    with ProcessFileLock(settings_path.with_name(".settings.json.link16.lck")):
        if settings_path.is_file():
            document = json.loads(settings_path.read_text(encoding="utf-8"))
            if not isinstance(document, dict):
                raise ValueError(f"Antigravity settings is not an object: {settings_path}")
        else:
            document = {}
        trusted = document.get("trustedWorkspaces")
        if trusted is None:
            trusted = []
        elif not isinstance(trusted, list):
            raise ValueError(f"Antigravity trustedWorkspaces is not a list: {settings_path}")
        already = any(
            isinstance(item, str) and os.path.normcase(os.path.abspath(item)) == os.path.normcase(project)
            for item in trusted
        )
        if not already:
            document["trustedWorkspaces"] = [*trusted, project]
            updated = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = settings_path.with_name(f".settings.json.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            tmp.write_text(updated, encoding="utf-8")
            os.replace(tmp, settings_path)


def ensure_launch_cwd_trust(bot, cwd) -> None:
    """Trust the exact cwd in the selected runtime profile before launch."""
    spec = runtime_spec(bot)
    if spec.name == "codex":
        ensure_codex_trust(bot, cwd)
    elif spec.name == "claude":
        ensure_claude_trust(bot, cwd)
    elif spec.name == "kimi":
        # Keep Kimi's native workspace-key algorithm in its worker module; the
        # profile launcher calls this dispatcher before a standalone TUI starts.
        # The import is deliberately lazy because kimi_native_worker imports
        # agent_runtime for command construction.
        from kimi_native_worker import ensure_workspace_trust

        profile = resolve_profile(bot, required=True)
        ensure_workspace_trust(profile.home_path, cwd)
    elif spec.name == "agy":
        ensure_agy_trust(bot, cwd)


def codex_composer_visible(screen: str) -> bool:
    """A composer after the last modal footer; numbered menu choices do not count."""
    footer = (screen or "").rfind("Press enter to continue")
    return any(
        match.start() > footer
        for match in re.finditer(r"(?m)^›(?![ \t]*\d+[.)][ \t])[^\r\n]*$", screen or "")
    )


def claude_trust_modal(bot, screen: str) -> bool:
    """Is Claude parked on its directory-trust dialog right now?

    Link16 never answers this dialog. Claude 2.1.278 moved the cursor to
    "No, exit", so the Enter that was safe in 2.1.233 now quits. The launch
    path writes ``hasTrustDialogAccepted`` first — the key Claude's own
    error text tells non-interactive callers to set — so a dialog that still
    appears means that write did not take effect: a startup failure to report.
    The footer must be the last painted line; the same words in scrollback of
    a session that discussed this bug are not a live dialog.
    """
    if runtime_spec(bot).name != "claude":
        return False
    lines = [line for line in (screen or "").splitlines() if line.strip()]
    if not lines or CLAUDE_BLOCKING_PROMPT_FOOTER not in lines[-1]:
        return False
    return any(t in line for line in lines[:-1] for t in CLAUDE_TRUST_TEXTS)


def needs_trust_confirmation(bot, screen: str) -> bool:
    """Is the session parked on a trust prompt whose default option is safe to accept?

    Only Codex qualifies: its prompt preselects "Yes, continue", so a single
    Enter clears it. Claude's default became "No, exit" (see
    ``claude_trust_modal``), so Claude never qualifies.
    """
    if runtime_spec(bot).name != "codex":
        return False
    screen = screen or ""
    return (CODEX_TRUST_TEXT in screen and "Press enter to continue" in screen
            and not codex_composer_visible(screen))


def needs_kimi_update_dismissal(bot, screen: str) -> bool:
    """Is Kimi parked on its optional-update menu instead of the composer?

    The menu explicitly documents ``Esc continue``.  Matching the complete
    title/choice/footer tuple keeps the bridge from sending Escape to ordinary
    Kimi output that merely mentions an update.
    """
    if runtime_spec(bot).name != "kimi":
        return False
    screen = screen or ""
    return all(mark in screen for mark in (
        "Kimi Code Update Available",
        "Install update now",
        "Continue with current version",
        "Esc continue",
    )) and re.search(r"(?m)^\s*│\s*>\s*│\s*$", screen) is None


def uses_overseas_proxy(bot) -> bool:
    return runtime_name(bot) in {"claude", "codex", "agy"}


def agy_login_prompt(bot, screen: str) -> bool:
    if runtime_name(bot) != "agy":
        return False
    text = screen or ""
    if "You are currently not signed in" in text:
        return True
    return "Select login method" in text and (
        "Continue with Google" in text or "enterprise SSO" in text
    )


def startup_network_error_hint(bot, screen: str, detail: str = "") -> str | None:
    combined = "\n".join(part for part in (detail or "", screen or "") if part)
    if not combined:
        return None
    for pat in _STARTUP_NETWORK_ERROR_PATTERNS:
        match = pat.search(combined)
        if match:
            return re.sub(r"\s+", " ", match.group(0)).strip()[:140]
    return None


def agy_empty_prompt_visible(screen: str) -> bool:
    if not screen:
        return False
    starts = list(_AGY_DIVIDER_PROMPT_RE.finditer(screen))
    if starts:
        tail = screen[starts[-1].end():]
        end_match = _AGY_DIVIDER_LINE_RE.search(tail)
        if end_match:
            if _AGY_TURN_BODY_RE.search(tail[end_match.end():]):
                return False
            body = re.sub(r"\s+", " ", tail[:end_match.start()]).strip()
            return body == "" or _AGY_IDLE_PLACEHOLDER_RE.fullmatch(body) is not None
    lines = list(re.finditer(r"(?m)^[ \t]*[❯›>][ \t]*(.*)$", screen))
    if not lines:
        return False
    body = re.sub(r"\s+", " ", lines[-1].group(1)).strip()
    return body == "" or _AGY_IDLE_PLACEHOLDER_RE.fullmatch(body) is not None


def is_ready(bot, screen: str) -> bool:
    spec = runtime_spec(bot)
    screen = screen or ""
    if spec.name == "claude":
        if CLAUDE_BLOCKING_PROMPT_FOOTER in screen or (
            any(t in screen for t in CLAUDE_TRUST_TEXTS)
            and _CLAUDE_TRUST_MENU_RE.search(screen) is not None
        ):
            return False
        return CLAUDE_READY_MARK in screen
    if spec.name == "codex":
        if needs_trust_confirmation(bot, screen):
            return False
        if "Press enter to continue" in screen and not codex_composer_visible(screen):
            return False
        composer_ready = (
            "› Use /skills" in screen
            or re.search(r"(?m)^›\s*$", screen) is not None
        )
        if uses_app_server(bot):
            # The official --remote TUI can omit the normal CLI's
            # "OpenAI Codex" banner. Requiring that banner makes an already
            # usable composer look unready. Its empty composer can also show a
            # rotating suggestion instead of a bare ``›``. The worker's exact
            # warmup answer is therefore the stable second readiness signal;
            # unlike accepting any ``› text`` line, it cannot mistake a real
            # draft for an idle composer.
            return composer_ready or (
                CODEX_APP_SERVER_READY_MARK in screen and codex_composer_visible(screen)
            )
        return (
            "OpenAI Codex" in screen
            and (
                "permissions: YOLO mode" in screen
                or composer_ready
            )
        )
    if spec.name == "kimi":
        # Native composer and status bar, not a warmup string in history.
        # Match structure, never mode vocabulary: 0.41.0 renamed the status-bar
        # permission modes (yolo→"Ask When Needed", auto→"Never Ask",
        # manual→"Always Ask") and the old word match then made a live composer
        # look unready — every kp session died on the 150s ready wait until
        # 2026-09-07. The two marks that survived that rename are kept; a busy
        # turn paints a spinner instead of the box, so this still refuses to
        # type into a turn that is already running.
        return (
            "Trust this folder?" not in screen
            and not needs_kimi_update_dismissal(bot, screen)
            and "context:" in screen
            and re.search(r"(?m)^\s*│\s*>\s*│\s*$", screen) is not None
        )
    if spec.name == "agy":
        if agy_login_prompt(bot, screen) or any(block in screen for block in (
            "Do you trust", "Trust this folder", "Sign in with Google",
            "Authenticate", "Enter to confirm",
        )):
            return False
        has_empty_prompt = agy_empty_prompt_visible(screen)
        has_chrome = ("? for shortcuts" in screen or "────" in screen)
        return has_empty_prompt and has_chrome
    if spec.name == "custom":
        markers = []
        if isinstance(bot, dict):
            markers = bot.get("ready_markers") or []
        return any(m in screen for m in markers) if markers else True
    return False


def is_live(bot, screen: str) -> bool:
    """Conservative liveness test: only a bare shell prompt is considered dead."""
    screen = screen or ""
    if is_ready(bot, screen):
        return True
    tail = screen.rstrip()
    last = tail.rsplit("\n", 1)[-1].strip() if tail else ""
    if last.startswith("$") and "MINGW64" in tail[-500:]:
        return False
    return True
