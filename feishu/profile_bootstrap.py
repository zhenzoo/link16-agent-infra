#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按用户选择建立本机账号目录与 Shell 函数，不安装维护者个人配置或复制认证。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import agent_runtime
import install_agy_bridge_hooks
import install_codex_bridge_hooks
import install_kimi_bridge_hooks
import profile_wrappers

BASH_BEGIN = profile_wrappers.MARKER_BEGIN
BASH_END = profile_wrappers.MARKER_END
PS_BEGIN = BASH_BEGIN
PS_END = BASH_END
DEFAULT_PROFILES = ()
PROJECT_ROOT = Path(__file__).resolve().parents[1]
FEISHU_SKILL_SOURCE = PROJECT_ROOT / ".agents" / "skills" / "feishu"
WORKLINE_SKILL_SOURCE = PROJECT_ROOT / ".agents" / "skills" / "feishu-workline"
PLATFORMS_SKILL_SOURCE = PROJECT_ROOT / ".agents" / "skills" / "link16-platforms"
PROACTIVE_SKILL_SOURCE = PROJECT_ROOT / ".agents" / "skills" / "link16-proactive"
BROWSER_AUTH_SKILL_SOURCE = PROJECT_ROOT / ".agents" / "skills" / "link16-browser-auth"
MANAGED_SKILL_SOURCES = (
    FEISHU_SKILL_SOURCE,
    WORKLINE_SKILL_SOURCE,
    PLATFORMS_SKILL_SOURCE,
    PROACTIVE_SKILL_SOURCE,
    BROWSER_AUTH_SKILL_SOURCE,
    PROJECT_ROOT / ".agents" / "skills" / "link16-file-check",
    PROJECT_ROOT / ".agents" / "skills" / "link16-table-review",
)
SKILL_MANIFEST = ".link16-skill-install.json"
SKILL_MANAGED_BY = "link16-agent-infra"
LEGACY_CODEX_ADAPTER = "claude-compat-feishu"
LEGACY_ADAPTER_MARKER = "<!-- link16-codex-compat-adapter -->"
# `lark-cli update` reinstalls every official lark-* skill into each runtime's
# skill dir (and junctions them into Claude homes). The document-reading ones
# compete with the feishu skill for routing (ARCH-130 薄层原则); their manuals
# stay available through `lark-cli skills read <name>`.
RETIRED_VENDOR_SKILLS = ("lark-doc", "lark-drive", "lark-sheets", "lark-wiki", "lark-base")


def _normalized(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n"


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(_normalized(text))
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _bash_block(profiles=DEFAULT_PROFILES) -> str:
    # ``profiles`` remains accepted for backward-compatible imports; the
    # canonical wrapper always discovers registered names from the registry.
    return profile_wrappers.bash_block()


def _powershell_block(profiles=DEFAULT_PROFILES) -> str:
    return profile_wrappers.powershell_block()


def target_plan(home: Path, profiles=DEFAULT_PROFILES):
    return profile_wrappers.target_plan(home)


def _skill_name(path: Path) -> str | None:
    try:
        head = path.read_text(encoding="utf-8", errors="replace")[:16384]
    except OSError:
        return None
    match = re.match(r"^---\s*\r?\n(.*?)\r?\n---", head, re.S)
    if not match:
        return path.parent.name
    field = re.search(r"(?m)^name:\s*['\"]?([^'\"\r\n]+)['\"]?\s*$", match.group(1))
    return field.group(1).strip() if field else path.parent.name


def _tree_files(root: Path, expected_name=None):
    expected_name = expected_name or root.name
    if not root.is_dir():
        raise ValueError(f"Link16 {expected_name} skill 真源不存在：{root}")
    rows = []
    for path in sorted(root.rglob("*"), key=lambda item: item.as_posix().casefold()):
        if path.is_file() and path.name != SKILL_MANIFEST:
            rows.append((path.relative_to(root).as_posix(), path))
    skill = root / "SKILL.md"
    if not skill.is_file() or _skill_name(skill) != expected_name:
        raise ValueError(f"Link16 {expected_name} skill 真源无效：{skill}")
    return rows


def _tree_hash(root: Path) -> tuple[str, dict[str, str]]:
    digest = hashlib.sha256()
    files = {}
    for relative, path in _tree_files(root):
        payload = path.read_bytes()
        file_hash = hashlib.sha256(payload).hexdigest()
        files[relative] = file_hash
        digest.update(relative.encode("utf-8") + b"\0" + payload + b"\0")
    return digest.hexdigest(), files


def _manifest(path: Path) -> dict | None:
    try:
        raw = json.loads((path / SKILL_MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _named_skill_conflicts(target: Path, skill_name=None) -> list[str]:
    skill_name = skill_name or target.name
    parent = target.parent
    if not parent.is_dir():
        return []
    target_key = target.resolve().as_posix().casefold()
    conflicts = []
    for skill_file in parent.glob("*/SKILL.md"):
        if skill_file.parent.resolve().as_posix().casefold() == target_key:
            continue
        if (_skill_name(skill_file) or "").casefold() == skill_name.casefold():
            conflicts.append(str(skill_file.parent))
    return sorted(set(conflicts), key=str.casefold)


def _skill_status(source: Path, target: Path) -> dict:
    skill_name = source.name
    source_hash, source_files = _tree_hash(source)
    conflicts = _named_skill_conflicts(target, skill_name)
    base = {
        "kind": "skill", "name": skill_name, "path": str(target),
        "source": str(source), "source_sha256": source_hash,
    }
    if conflicts:
        return {**base, "status": "name-conflict", "conflicts": conflicts}
    if not target.exists():
        return {**base, "status": "missing"}
    if target.is_dir() and not (target / "SKILL.md").is_file() and not any(target.iterdir()):
        return {**base, "status": "missing"}
    if not target.is_dir() or not (target / "SKILL.md").is_file():
        return {**base, "status": "conflict"}
    actual_hash, _actual_files = _tree_hash(target)
    manifest = _manifest(target)
    if manifest is None:
        return {**base, "status": "adoptable" if actual_hash == source_hash else "conflict",
                "actual_sha256": actual_hash}
    if manifest.get("managed_by") != SKILL_MANAGED_BY:
        return {**base, "status": "conflict", "actual_sha256": actual_hash}
    installed_hash = str(manifest.get("installed_sha256") or "")
    if actual_hash != installed_hash:
        return {**base, "status": "drift", "actual_sha256": actual_hash,
                "installed_sha256": installed_hash}
    if source_hash != str(manifest.get("source_sha256") or ""):
        return {**base, "status": "outdated", "actual_sha256": actual_hash}
    if manifest.get("files") != source_files:
        return {**base, "status": "manifest-drift", "actual_sha256": actual_hash}
    return {**base, "status": "ok", "actual_sha256": actual_hash}


def _skill_targets(home: Path, profiles, *, registry_path=None, skill_name="feishu"):
    targets, seen = [], set()
    for name in profiles:
        spec = agent_runtime.profile_spec(name, registry_path)
        adapter = agent_runtime.runtime_adapter_spec(spec.runtime)
        if adapter.skill_scope == "profile-home":
            target = _home_relative_target(home, spec.home) / "skills" / skill_name
        elif adapter.skill_scope == "shared-agents":
            target = home / ".agents" / "skills" / skill_name
        else:
            raise ValueError(f"runtime {spec.runtime} 没有可安装的 skill scope")
        key = (target.parent.resolve() / target.name).as_posix().casefold()
        if key in seen:
            continue
        seen.add(key)
        targets.append(target)
    return targets


def _apply_skill(source: Path, target: Path) -> None:
    skill_name = source.name
    row = _skill_status(source, target)
    if row["status"] not in {"missing", "adoptable", "outdated"}:
        raise ValueError(f"{skill_name} skill 不能安全安装：{target}：{row['status']}")
    if row["status"] != "adoptable":
        target.mkdir(parents=True, exist_ok=True)
        for relative, path in _tree_files(source):
            _atomic_write_bytes(target / Path(relative), path.read_bytes())
    source_hash, files = _tree_hash(source)
    actual_hash, _ = _tree_hash(target)
    if actual_hash != source_hash:
        raise ValueError(f"{skill_name} skill 安装后 hash 不一致：{target}")
    _atomic_write(target / SKILL_MANIFEST, json.dumps({
        "version": 1,
        "managed_by": SKILL_MANAGED_BY,
        "source": f".agents/skills/{skill_name}",
        "source_sha256": source_hash,
        "installed_sha256": actual_hash,
        "files": files,
    }, ensure_ascii=False, indent=2))


def legacy_adapter_plan(home: Path) -> dict:
    source = home / ".agents" / "skills" / LEGACY_CODEX_ADAPTER
    backup = home / ".agents" / "link16-disabled-skills" / LEGACY_CODEX_ADAPTER
    if not source.exists():
        return {"kind": "legacy-skill-adapter", "path": str(source),
                "backup": str(backup), "status": "migrated" if backup.exists() else "absent"}
    skill = source / "SKILL.md"
    try:
        text = skill.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    marker_owned = LEGACY_ADAPTER_MARKER in text and (_skill_name(skill) or "").casefold() == "feishu"
    return {"kind": "legacy-skill-adapter", "path": str(source), "backup": str(backup),
            "status": "ready-to-migrate" if marker_owned and not backup.exists() else "conflict"}


def migrate_legacy_adapter(home: Path) -> dict:
    row = legacy_adapter_plan(home)
    if row["status"] in {"absent", "migrated"}:
        return row
    if row["status"] != "ready-to-migrate":
        raise ValueError(f"旧 feishu adapter 不是可安全迁移的 Link16 生成物：{row['path']}")
    source, backup = Path(row["path"]), Path(row["backup"])
    backup.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, backup)
    return legacy_adapter_plan(home)


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(path, "is_junction", None)
    if is_junction is not None:
        return bool(is_junction())
    # Path.is_junction only exists from Python 3.12 (TB25 runs 3.11); on
    # Windows a junction is the other entry os.readlink resolves.
    try:
        os.readlink(path)
    except (OSError, ValueError):
        return False
    return True


def retired_vendor_skill_rows(home: Path, skill_dirs, *, apply=False) -> list[dict]:
    """Keep the document-reading lark-* skills out of every runtime skill dir."""
    rows = []
    for parent in skill_dirs:
        for name in RETIRED_VENDOR_SKILLS:
            path = parent / name
            if not (path.exists() or _is_link(path)):
                continue
            skill = path / "SKILL.md"
            try:
                text = skill.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            # lark-cli junctions Claude homes to the shared copy; once that copy is
            # retired the pointer dangles, and a pointer to the same name is ours to drop.
            dangling = _is_link(path) and not path.exists() and Path(os.readlink(path)).name == name
            if not dangling and (_skill_name(skill) != name or "lark-cli" not in text):
                rows.append({"kind": "retired-vendor-skill", "path": str(path), "status": "conflict"})
                continue
            if apply:
                if _is_link(path):
                    # A junction/symlink is only a pointer; remove the pointer, never its target.
                    (os.rmdir if not path.is_symlink() else os.unlink)(path)
                else:
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    tag = hashlib.sha256(str(parent).encode("utf-8")).hexdigest()[:8]
                    backup = home / ".agents" / "link16-disabled-skills" / f"{name}-{tag}-{stamp}"
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(path), str(backup))
            gone = not (path.exists() or _is_link(path))
            rows.append({"kind": "retired-vendor-skill", "path": str(path),
                         "status": "retired" if gone else "ready-to-retire", "before": "ready-to-retire"})
    return rows


def _normalized_profile_home(value: str) -> str:
    home = str(value or "").strip().replace("\\", "/").rstrip("/")
    if not home.startswith("~/") or home == "~":
        raise ValueError("profile home 必须是 HOME-relative（例如 ~/.claude-work）")
    if home.casefold() in {"~/.claude", "~/.codex", "~/.kimi-code"}:
        raise ValueError("新 profile 禁止使用 ~/.claude、~/.codex 或 ~/.kimi-code；请选择隔离名称")
    return home


def _new_profile(name, runtime, home, launcher="direct", label="") -> dict:
    name = str(name or "").strip().lower()
    runtime = str(runtime or "").strip().lower()
    launcher = str(launcher or "").strip().lower()
    if not agent_runtime._PROFILE_NAME_RE.fullmatch(name):
        raise ValueError(f"非法 profile 名：{name!r}")
    if runtime not in agent_runtime._PROFILE_RUNTIMES:
        raise ValueError(f"非法 runtime：{runtime!r}")
    if launcher not in agent_runtime._PROFILE_LAUNCHERS:
        raise ValueError(f"非法 launcher：{launcher!r}")
    return {"name": name, "runtime": runtime, "home": _normalized_profile_home(home),
            "launcher": launcher, "label": str(label or name)}


def initialize_registry(target: Path, specs, *, apply=False) -> dict:
    rows = [_new_profile(**spec) for spec in specs]
    if not rows:
        raise ValueError("新 registry 首次建立必须至少提供一个 Claude、Codex 或 Kimi profile")
    names = [row["name"] for row in rows]
    homes = [row["home"].casefold() for row in rows]
    if len(names) != len(set(names)) or len(homes) != len(set(homes)):
        raise ValueError("profile 名和 home 都必须唯一")
    document = {
        "version": 1,
        "default_profiles": {
            runtime: next(row["name"] for row in rows if row["runtime"] == runtime)
            for runtime in sorted({row["runtime"] for row in rows})
        },
        "entry_documents": {"managed_profiles": names},
        "profiles": {
            row["name"]: {key: row[key] for key in ("runtime", "home", "launcher", "label")}
            for row in rows
        },
    }
    status = "missing" if not target.exists() else "ok" if json.loads(target.read_text(encoding="utf-8")) == document else "conflict"
    if apply and status == "missing":
        _atomic_write(target, json.dumps(document, ensure_ascii=False, indent=2))
        agent_runtime._profile_document(target)
        status = "ok"
    return {"kind": "profile-registry", "path": str(target), "status": status,
            "profiles": names, "defaults": document["default_profiles"]}


def _validate_roster_profiles(registry: Path, roster: Path | None = None) -> None:
    roster = roster or (agent_runtime.ROSTER_LOCAL_PATH if agent_runtime.ROSTER_LOCAL_PATH.is_file()
                        else agent_runtime.ROSTER_COMMITTED_PATH)
    try:
        data = json.loads(roster.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    refs = []
    for runtime, name in ((data.get("defaults") or {}).get("profiles") or {}).items():
        refs.append((str(name), str(runtime)))
    for bot in data.get("bots") or []:
        if isinstance(bot, dict) and bot.get("profile"):
            refs.append((str(bot["profile"]), None))
    for name, runtime in refs:
        spec = agent_runtime.profile_spec(name, registry)
        if runtime and spec.runtime != runtime:
            raise ValueError(f"roster default {runtime} 指向错误 runtime profile：{name}")


def migrate_registry(source: Path, target: Path, *, roster=None, apply=False) -> dict:
    source = Path(source)
    target = Path(target)
    document = agent_runtime._profile_document(source)
    _validate_roster_profiles(source, Path(roster) if roster else None)
    if target.exists():
        current = agent_runtime._profile_document(target)
        status = "ok" if current == document else "conflict"
    else:
        status = "missing"
    if apply and status == "missing":
        _atomic_write(target, json.dumps(document, ensure_ascii=False, indent=2))
        if agent_runtime._profile_document(target) != document:
            raise ValueError("profile registry 写后回读不一致")
        _validate_roster_profiles(target, Path(roster) if roster else None)
        status = "ok"
    return {"kind": "profile-registry-migration", "source": str(source),
            "path": str(target), "status": status,
            "profiles": list(document["profiles"]), "defaults": document["default_profiles"]}


def register_profile(target: Path, *, name, runtime, profile_home, launcher="direct",
                     label="", set_default=False, apply=False) -> dict:
    target = Path(target)
    if not target.is_file():
        raise ValueError("本机 profile registry 尚未建立；先 init 或 migrate")
    document = agent_runtime._profile_document(target)
    row = _new_profile(name=name, runtime=runtime, home=profile_home,
                       launcher=launcher, label=label)
    if row["name"] in document["profiles"]:
        raise ValueError(f"profile 已存在：{row['name']}")
    used_homes = {str(raw.get("home") or "").replace("\\", "/").rstrip("/").casefold()
                  for raw in document["profiles"].values() if isinstance(raw, dict)}
    if row["home"].casefold() in used_homes:
        raise ValueError(f"profile home 已被使用：{row['home']}")
    document["profiles"][row["name"]] = {
        key: row[key] for key in ("runtime", "home", "launcher", "label")
    }
    managed = document.setdefault("entry_documents", {}).setdefault("managed_profiles", [])
    if row["name"] not in managed:
        managed.append(row["name"])
    if set_default:
        document["default_profiles"][row["runtime"]] = row["name"]
    status = "planned"
    if apply:
        _atomic_write(target, json.dumps(document, ensure_ascii=False, indent=2))
        agent_runtime._profile_document(target)
        status = "ok"
    return {"kind": "profile-register", "path": str(target), "status": status, **row,
            "set_default": bool(set_default)}


def _selected_specs(profiles, registry_path=None):
    if profiles is not None:
        return [agent_runtime.profile_spec(name, registry_path) for name in profiles]
    available = agent_runtime.profile_specs(registry_path)
    return available


def account_choices(registry_path=None, home=None):
    """Existing registry accounts first; offer unused personal/work slots for each runtime."""
    registry = Path(registry_path) if registry_path else agent_runtime.profile_registry_path()
    home = Path(home) if home else Path.home()
    registered = {}
    specs = []
    if registry.is_file():
        document = agent_runtime._profile_document(registry)
        specs, _ = agent_runtime._registry_specs(document)
        registered = document["profiles"]
    def label(spec):
        match = re.fullmatch(r"~/\." + re.escape(spec.runtime) + r"-(work|personal)(\d*)", spec.home)
        if match:
            return f"{spec.runtime.capitalize()}-{match[1]}" + (f" {match[2]}" if match[2] else "")
        return f"{spec.runtime.capitalize()} · {spec.label or spec.name}"
    rows = [{"name": s.name, "runtime": s.runtime, "home": s.home,
             "label": label(s), "existing": True} for s in specs]
    names = set(registered)
    homes = {str(raw.get("home") or "").replace('\\', '/').rstrip('/').casefold()
             for raw in registered.values()}
    for runtime in agent_runtime._RUNTIME_ADAPTER_SPECS:
        if runtime == "agy":
            if "agy" not in names and "~/.gemini" not in homes:
                rows.append({"name": "agy", "runtime": "agy", "home": "~/.gemini",
                             "label": "Antigravity CLI", "existing": False})
            continue
        for kind in ("work", "personal"):
            number = 1
            while True:
                suffix = "" if number == 1 else str(number)
                name = f"{runtime}-{kind}{suffix}"
                profile_home = f"~/.{name}"
                if (name not in names and profile_home.casefold() not in homes
                        and not (home / profile_home[2:]).exists()):
                    break
                number += 1
            rows.append({"name": name, "runtime": runtime, "home": profile_home,
                         "label": f"{runtime.capitalize()}-{kind}" + (f" {number}" if number > 1 else ""),
                         "existing": False})
    return rows


def select_account(name, *, home=None, registry_path=None, apply=False):
    """Selection authorizes only the selected account, preserving every existing identity."""
    home = Path(home) if home else Path.home()
    registry = Path(registry_path) if registry_path else agent_runtime.profile_registry_path()
    # The distributed empty registry is never a writable account store.
    if registry.resolve() == agent_runtime.PROFILE_REGISTRY_PATH.resolve():
        if agent_runtime._profile_document(registry)["profiles"]:
            raise ValueError("检测到旧 registry；先迁入 local，避免覆盖已有账号")
        registry = agent_runtime.PROFILE_REGISTRY_LOCAL_PATH
    choices = account_choices(registry, home)
    selected = next((row for row in choices if row["name"] == name.lower()), None)
    if selected is None:
        raise ValueError("账号选项已变化或不存在，请重新读取 --choices")
    if not apply:
        return selected, []
    if not selected["existing"]:
        if registry.is_file():
            document = agent_runtime._profile_document(registry)
            register_profile(registry, name=selected["name"], runtime=selected["runtime"],
                             profile_home=selected["home"], label=selected["label"],
                             set_default=selected["runtime"] not in document["default_profiles"], apply=True)
        else:
            initialize_registry(registry, [{"name": selected["name"], "runtime": selected["runtime"],
                                           "home": selected["home"], "label": selected["label"]}], apply=True)
    rows = bootstrap(home, apply=True, profiles=[selected["name"]], registry_path=registry)
    bad = [row for row in rows if row["status"] not in {"ok", "retired"}]
    if bad:
        raise ValueError("账号安装存在冲突：" + "；".join(str(row.get("path")) for row in bad))
    selected["registry"] = str(registry)
    return selected, rows


def sync_installed_platforms(*, home=None, registry_path=None, apply=False) -> list[dict]:
    """Discover supported platforms installed locally with zero registered profiles.

    Single-slot platforms (e.g. ``agy``) have an unambiguous default profile and
    can be registered + bootstrapped directly on ``apply=True``.  Multi-slot
    platforms (Claude/Codex/Kimi work vs personal) are reported with exact
    ``--select`` choices so existing-machine upgrades never guess account identity.
    """
    home = Path(home) if home else Path.home()
    registry = Path(registry_path) if registry_path else agent_runtime.profile_registry_path()
    pending = agent_runtime.unregistered_installed_platforms(registry)
    if not pending:
        return []
    choices = [row for row in account_choices(registry, home) if not row["existing"]]
    rows = []
    for platform in pending:
        runtime = platform["runtime"]
        opts = [row for row in choices if row["runtime"] == runtime]
        if len(opts) == 1:
            choice = opts[0]
            cmd = f"python feishu/profile_bootstrap.py --select {choice['name']} --apply"
            if apply:
                select_account(choice["name"], home=home, registry_path=registry, apply=True)
                status = "ok"
            else:
                status = "planned"
            rows.append({
                "kind": "installed-platform",
                "runtime": runtime,
                "name": choice["name"],
                "path": choice["home"],
                "status": status,
                "command": cmd,
            })
        else:
            names = [row["name"] for row in opts]
            cmd = (
                f"python feishu/profile_bootstrap.py --select {names[0]} --apply --login"
                if names else "python feishu/profile_bootstrap.py --choices"
            )
            rows.append({
                "kind": "installed-platform",
                "runtime": runtime,
                "name": runtime,
                "path": ", ".join(names) or runtime,
                "choices": names,
                "status": "needs-choice",
                "command": cmd,
            })
    return rows


def onboard_account_if_available(alias: str, *, home=None, registry_path=None) -> dict:
    """Explicit owner `/account <alias>` onboarding for newly pulled platforms.

    Runs only when the owner explicitly requests a supported platform or an exact
    unregistered choice from ``account_choices()`` whose CLI is already installed
    on this machine.  Never guesses work/personal slots and fails closed on any
    registry/hook/skill conflict.
    """
    key = str(alias or "").strip().lower()
    if not key:
        return {"status": "unknown"}
    home = Path(home) if home else Path.home()
    registry = Path(registry_path) if registry_path else agent_runtime.profile_registry_path()
    try:
        inventory = agent_runtime.platform_inventory(registry, include_version=False)
    except ValueError:
        return {"status": "unknown"}
    by_runtime = {row["runtime"]: row for row in inventory}
    new_choices = [row for row in account_choices(registry, home) if not row["existing"]]
    matched = next((row for row in new_choices if row["name"] == key), None)
    if matched is not None:
        info = by_runtime.get(matched["runtime"])
        if not info or not info["installed"]:
            return {
                "status": "not_installed",
                "runtime": matched["runtime"],
                "display_name": (info or {}).get("display_name") or matched["runtime"],
            }
        if registry.resolve() == agent_runtime.PROFILE_REGISTRY_PATH.resolve():
            return {
                "status": "error",
                "message": "当前仍是旧 committed registry；请先运行 python feishu/profile_bootstrap.py --migrate-registry --apply",
            }
        try:
            select_account(key, home=home, registry_path=registry, apply=True)
        except (ValueError, OSError) as exc:
            return {"status": "error", "message": str(exc)}
        return {
            "status": "onboarded",
            "profile": key,
            "runtime": matched["runtime"],
            "home": matched["home"],
        }
    if key in by_runtime:
        info = by_runtime[key]
        if not info["installed"]:
            return {"status": "not_installed", "runtime": key, "display_name": info["display_name"]}
        if info["profiles"]:
            return {
                "status": "choose_existing",
                "runtime": key,
                "display_name": info["display_name"],
                "profiles": list(info["profiles"]),
            }
        opts = [row["name"] for row in new_choices if row["runtime"] == key]
        if opts:
            return {
                "status": "needs_choice",
                "runtime": key,
                "display_name": info["display_name"],
                "choices": opts,
            }
    return {"status": "unknown"}


def login_account(selected):
    """The selected native login opens the browser itself; no second profile confirmation.

    Antigravity CLI (agy) shares one OS keyring login slot and has no ``login``
    subcommand; never auto-wake the browser during bootstrap — instruct the user
    to run ``agy`` manually when unauthenticated, then run selftest.
    """
    env = dict(os.environ, **{agent_runtime.PROFILE_REGISTRY_ENV: selected["registry"]})
    # Keep the human's interactive stdin/terminal; never impose a short OAuth timeout.
    cli = str(PROJECT_ROOT / "feishu" / "agent_profile_cli.py")
    spec = agent_runtime.profile_spec(selected["name"], selected["registry"])
    if agent_runtime.profile_login_state(spec).get("status") != "ok":
        if selected["runtime"] == "agy":
            print(
                "Antigravity CLI (agy) 不自动唤醒浏览器登录；请在终端手动运行 `agy` 完成 Google 登录。",
                flush=True,
            )
            return subprocess.call([sys.executable, cli, "selftest", "--profile", selected["name"]], env=env)
        args = ["auth", "login"] if selected["runtime"] == "claude" else ["login"]
        result = subprocess.call([sys.executable, cli, "run", "--profile", selected["name"], "--", *args], env=env)
        if result:
            return result
    else:
        print("所选账号已有本机登录记录，复用并检查启动入口。", flush=True)
    # Same executable environment as the bridge; success is not a model/DM roundtrip.
    return subprocess.call([sys.executable, cli, "selftest", "--profile", selected["name"]], env=env)


def _home_relative_target(home: Path, profile_home: str) -> Path:
    value = str(profile_home or "").replace("\\", "/").rstrip("/")
    if value == "~":
        return Path(home)
    if not value.startswith("~/"):
        raise ValueError(f"profile home 必须是 HOME-relative：{profile_home!r}")
    return Path(home) / Path(value[2:])


def _profile_target(home: Path, spec) -> Path:
    """Resolve a registry home under the user selected by ``--home``.

    Using the caller's home keeps blank-user previews and tests away from the
    operator's live profiles while preserving the registry basename contract.
    """
    return _home_relative_target(home, spec.home)


def sync_managed_skills(home: Path, profile_names, *, apply=False, registry_path=None):
    rows = []
    for source in MANAGED_SKILL_SOURCES:
        for target in _skill_targets(
                home, profile_names, registry_path=registry_path, skill_name=source.name):
            before = _skill_status(source, target)
            if apply and before["status"] in {"missing", "adoptable", "outdated"}:
                _apply_skill(source, target)
            after = _skill_status(source, target) if apply else before
            rows.append({**after, "before": before["status"]})
    return rows


def bootstrap(home: Path, *, apply=False, profiles=None, registry_path=None,
              migrate_legacy_feishu_adapter=False):
    specs = _selected_specs(profiles, registry_path)
    profile_names = tuple(spec.name for spec in specs)
    rows = []
    profile_targets = {}
    if migrate_legacy_feishu_adapter:
        rows.append(migrate_legacy_adapter(home) if apply else legacy_adapter_plan(home))
    for spec in specs:
        name = spec.name
        target = _profile_target(home, spec)
        profile_targets[name] = target
        existed = target.is_dir()
        if apply:
            target.mkdir(parents=True, exist_ok=True)
        rows.append({"kind": "profile-home", "name": name, "path": str(target),
                     "status": "ok" if target.is_dir() else "missing",
                     "before": "ok" if existed else "missing"})
        if spec.launcher == "launch-sh":
            launch = target / "launch.sh"
            launch_existed = launch.is_file()
            if apply and not launch_existed:
                config_relative = str(spec.home)[2:].replace("\\", "/")
                _atomic_write(launch, f"""#!/usr/bin/env bash
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL CLAUDE_CODE_CHILD_SESSION
export CLAUDE_CONFIG_DIR="${{CLAUDE_CONFIG_DIR:-$HOME/{config_relative}}}"
""")
            rows.append({"kind": "launcher", "name": name, "path": str(launch),
                         "status": "ok" if launch.is_file() else "missing",
                         "before": "ok" if launch_existed else "missing"})
    for row in target_plan(home):
        before = row["status"]
        if apply and before != "ok":
            _atomic_write(row["path"], row["desired"])
        after = "ok" if row["path"].is_file() and _normalized(
            row["path"].read_text(encoding="utf-8", errors="replace")
        ) == _normalized(row["desired"]) else before
        rows.append({"kind": "shell-function", "path": str(row["path"]),
                     "status": after, "before": before})
    rows.extend(sync_managed_skills(home, profile_names, apply=apply, registry_path=registry_path))
    skill_dirs = {target.parent for target in _skill_targets(home, profile_names, registry_path=registry_path)}
    rows.extend(retired_vendor_skill_rows(home, sorted(skill_dirs), apply=apply))
    for spec in specs:
        profile_home = profile_targets[spec.name]
        installer_name = agent_runtime.runtime_adapter_spec(
            spec.runtime
        ).bootstrap_hook_installer
        if installer_name is None:
            continue
        installer = {
            "codex": install_codex_bridge_hooks,
            "kimi": install_kimi_bridge_hooks,
            "agy": install_agy_bridge_hooks,
        }.get(installer_name)
        if installer is None:
            raise ValueError(f"runtime {spec.runtime} hook installer 未实现：{installer_name}")
        before, _desired = installer.hooks_plan(profile_home, PROJECT_ROOT)
        if apply and before["status"] in {"missing", "outdated"}:
            installer.apply_hooks(profile_home, PROJECT_ROOT)
        after, _desired = installer.hooks_plan(profile_home, PROJECT_ROOT)
        rows.append({**after, "name": spec.name, "before": before["status"]})
        if installer_name == "agy":
            shared_skills = home / ".agents" / "skills"
            s_before, _s_desired = installer.skills_manifest_plan(profile_home, shared_skills)
            if apply and s_before["status"] in {"missing", "outdated"}:
                installer.apply_skills_manifest(profile_home, shared_skills)
            s_after, _s_desired = installer.skills_manifest_plan(profile_home, shared_skills)
            rows.append({**s_after, "name": spec.name, "before": s_before["status"]})
    return rows


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="建立隔离 agent profiles、Shell 入口与 Link16 skills")
    parser.add_argument("--apply", action="store_true", help="实际写入；默认只预览")
    parser.add_argument("--doctor", action="store_true", help="只检查；任何 missing/drift/conflict 返回非 0")
    parser.add_argument("--home", help="测试/特殊用户目录；默认当前用户 home")
    parser.add_argument("--json", action="store_true")
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--skills-only", action="store_true",
                           help="仅核对或安装 Link16 受管技能，保留账号、登录、Shell 和 hooks")
    operation.add_argument("--migrate-registry", action="store_true",
                           help="把 legacy committed registry 无损迁入本机 local registry")
    operation.add_argument("--init-registry", action="store_true",
                           help="为新用户用所选 Claude/Codex/Kimi 名称与 home 建 local registry")
    operation.add_argument("--register-profile", metavar="NAME",
                           help="向已存在的 local registry 新增一个隔离 profile")
    operation.add_argument("--choices", action="store_true", help="列出全部已有账号及可新增的工作/个人账号")
    operation.add_argument("--select", metavar="NAME", help="使用 --choices 的选项自动建立内部 profile；配 --apply")
    operation.add_argument("--sync-installed", action="store_true",
                           help="检测本机已装但未登记的 Link16 新平台；单账号平台配 --apply 自动接入")
    operation.add_argument("--interactive", action="store_true", help="在 wmux 终端选择一次，然后自动配置并登录")
    parser.add_argument("--login", action="store_true", help="--select --apply 后直接启动官方浏览器登录")
    parser.add_argument("--profile", action="append", default=[],
                        help="install/doctor 只处理指定 profile（可重复）")
    parser.add_argument("--runtime", choices=sorted(agent_runtime._PROFILE_RUNTIMES))
    parser.add_argument("--profile-home", help="register-profile 的 HOME-relative 目录")
    parser.add_argument("--launcher", choices=sorted(agent_runtime._PROFILE_LAUNCHERS), default="direct")
    parser.add_argument("--label", default="")
    parser.add_argument("--set-default", action="store_true")
    parser.add_argument("--claude-profile")
    parser.add_argument("--claude-home")
    parser.add_argument("--codex-profile")
    parser.add_argument("--codex-home")
    parser.add_argument("--kimi-profile")
    parser.add_argument("--kimi-home")
    parser.add_argument("--agy-profile")
    parser.add_argument("--agy-home")
    parser.add_argument("--migrate-legacy-feishu-adapter", action="store_true",
                        help="把 marker-owned 旧 Codex feishu adapter 移到可恢复备份目录")
    args = parser.parse_args(argv)
    if args.login and not (args.select or args.interactive):
        parser.error("--login 需要 --select 或 --interactive")
    if args.apply and args.doctor:
        parser.error("--apply 与 --doctor 不能同时使用")
    if args.skills_only and args.migrate_legacy_feishu_adapter:
        parser.error("--skills-only 不执行旧版迁移")
    home = Path(args.home).resolve() if args.home else Path.home()
    if args.choices or args.select or args.interactive:
        choices = account_choices(home=home)
        if args.choices:
            if args.json:
                print(json.dumps(choices, ensure_ascii=False, indent=2))
            else:
                for row in choices:
                    print(f"{row['name']} · {row['label']} · {'已有账号' if row['existing'] else '新增账号'}")
            return 0
        if args.interactive:
            for index, row in enumerate(choices, 1):
                print(f"{index}. {row['label']} · {'已有' if row['existing'] else '新增'} ({row['name']})")
            try:
                number = int(input("选择账号编号（选择后自动配置并打开官方登录）："))
                if not 1 <= number <= len(choices):
                    raise ValueError()
                args.select = choices[number - 1]["name"]
            except (ValueError, EOFError):
                parser.error("未选择有效账号，未修改配置")
            args.apply = args.login = True
        if args.login and not args.apply:
            parser.error("--login 需要 --select --apply")
        if args.home and args.login:
            parser.error("测试 --home 不允许启动真实登录")
        try:
            selected, rows = select_account(args.select, home=home, apply=args.apply)
            print(json.dumps({"selected": selected, "applied": args.apply, "rows": rows}, ensure_ascii=False, indent=2))
            if args.login:
                return login_account(selected)
            return 0
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    local_registry = agent_runtime.PROFILE_REGISTRY_LOCAL_PATH
    if args.migrate_registry:
        rows = [migrate_registry(agent_runtime.PROFILE_REGISTRY_PATH, local_registry,
                                 apply=args.apply)]
    elif args.init_registry:
        pairs = {
            "claude": (args.claude_profile, args.claude_home),
            "codex": (args.codex_profile, args.codex_home),
            "kimi": (args.kimi_profile, args.kimi_home),
            "agy": (args.agy_profile, args.agy_home),
        }
        incomplete = [runtime for runtime, pair in pairs.items() if bool(pair[0]) != bool(pair[1])]
        if incomplete:
            parser.error("每个选择的 runtime 必须同时提供 profile 名与 home：" + ", ".join(incomplete))
        specs = [
            {"name": name, "runtime": runtime, "home": profile_home,
             "launcher": "direct", "label": name}
            for runtime, (name, profile_home) in pairs.items() if name
        ]
        if not specs:
            parser.error("--init-registry 至少需要一组 --claude-profile/--claude-home、--codex-profile/--codex-home、--kimi-profile/--kimi-home 或 --agy-profile/--agy-home")
        rows = [initialize_registry(local_registry, specs, apply=args.apply)]
    elif args.register_profile:
        if not args.runtime or not args.profile_home:
            parser.error("--register-profile 需要 --runtime 和 --profile-home")
        rows = [register_profile(
            local_registry, name=args.register_profile, runtime=args.runtime,
            profile_home=args.profile_home, launcher=args.launcher, label=args.label,
            set_default=args.set_default, apply=args.apply,
        )]
    elif args.sync_installed:
        rows = sync_installed_platforms(home=home, apply=args.apply)
    elif args.skills_only:
        names = tuple(spec.name for spec in _selected_specs(args.profile or None))
        if not names:
            parser.error("本机尚未登记 profile，请先按 SOP-100 初始化")
        rows = sync_managed_skills(home, names, apply=args.apply)
    else:
        selected = tuple(args.profile) if args.profile else None
        rows = bootstrap(
            home, apply=args.apply, profiles=selected,
            migrate_legacy_feishu_adapter=args.migrate_legacy_feishu_adapter,
        )
    if args.json:
        print(json.dumps({"applied": args.apply, "rows": rows}, ensure_ascii=False, indent=2))
    else:
        action = "已应用" if args.apply else ("体检" if args.doctor else "只预览")
        scope = "Link16 " if args.skills_only else "Link16 profiles / Shell 函数 / "
        print(f"{action}：{scope}" + " + ".join(p.name for p in MANAGED_SKILL_SOURCES) + " skills")
        status_text = {
            "ok": "✅ 已对齐",
            "missing": "⏳ 缺失",
            "outdated": "⚠️ 版本旧",
            "drift": "⚠️ 与真源不一致",
            "manifest-drift": "⚠️ 清单不一致",
            "conflict": "🔴 冲突",
            "name-conflict": "🔴 同名冲突",
            "planned": "⏳ 待应用",
            "needs-choice": "💡 需选账号",
            "ready-to-migrate": "⏳ 可迁移",
            "adoptable": "⏳ 可纳管",
            "ready-to-retire": "⏳ 待移出",
            "retired": "✅ 已移出",
        }
        for row in rows:
            label = status_text.get(row["status"], row["status"])
            print(f"  {label:<18} {row['kind']:<24} {row['path']}")
        if args.sync_installed and not rows:
            print("  ✅ 本机已安装的 Link16 平台均已登记 profile")
        if not (args.migrate_registry or args.init_registry or args.register_profile or args.sync_installed or args.skills_only):
            unregistered = agent_runtime.unregistered_installed_platforms()
            if unregistered:
                names = " / ".join(row["runtime"] for row in unregistered)
                print(
                    f"💡 发现本机已安装但尚未登记的 Link16 平台：{names} → "
                    "运行 python feishu/profile_bootstrap.py --sync-installed --apply"
                )
            print("下一步：重开 Git Bash，用所选 profile 函数启动并在各自浏览器页面登录。")
    if args.skills_only and (args.doctor or args.apply):
        return 0 if rows and all(row["status"] == "ok" for row in rows) else 2
    bad = {"missing", "outdated", "conflict", "drift", "manifest-drift", "name-conflict", "planned", "ready-to-migrate", "ready-to-retire"}
    return 2 if args.doctor and any(row.get("status") in bad for row in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
