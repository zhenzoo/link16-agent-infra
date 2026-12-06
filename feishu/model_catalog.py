"""Cross-platform dynamic model/effort catalog, per-bot overrides, and picker state."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import tomllib
import uuid

import tomlkit
from bridge_injection import ProcessFileLock


PENDING_TTL_SEC = 300
EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max", "ultra")
KNOWN_EFFORTS = frozenset(EFFORT_ORDER)
CLAUDE_CLI_EFFORTS = ("low", "medium", "high", "xhigh", "max")
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_AGY_EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+?)\s*\((?P<effort>Low|Medium|High|Extra\s+High|XHigh|Max)\)$", re.I)
_AGY_ID_EFFORT_RE = re.compile(r"^(?P<base>.+?)-(?P<effort>low|medium|high|xhigh|max)$", re.I)
_AGY_FOOTER_RE = re.compile(
    r"(?:^|·)\s*(?P<model>(?:Gemini|Claude|Orchestrator)[^·\r\n]+?)\s*·\s*(?P<effort>low|medium|high|xhigh|max)\b",
    re.I,
)
_PAIR_REPLY_RE = re.compile(r"^\s*(\d{1,2})(?:\s+|\s*\.\s*)(\d{1,2})\s*$")
_SINGLE_REPLY_RE = re.compile(r"^\s*(\d{1,2})\s*$")


class SelectionError(ValueError):
    pass


def normalize_effort(value: str | None) -> str:
    raw = str(value or "").strip().lower().replace("_", "").replace("-", "").replace(" ", "")
    if raw in {"extrahigh", "xhigh"}:
        return "xhigh"
    if raw in KNOWN_EFFORTS:
        return raw
    raise SelectionError(f"不识别的 effort 档位：{value}")


def _sort_efforts(efforts: list[str]) -> list[str]:
    rank = {name: idx for idx, name in enumerate(EFFORT_ORDER)}
    seen: list[str] = []
    for item in efforts:
        try:
            norm = normalize_effort(item)
        except SelectionError:
            norm = str(item or "").strip().lower()
        if norm and norm not in seen:
            seen.append(norm)
    return sorted(seen, key=lambda x: (rank.get(x, 99), x))


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def resolve_agy_binary(explicit: str | Path | None = None) -> str:
    if explicit:
        return str(explicit)
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidate = Path(local_app) / "agy" / "bin" / "agy.exe"
            if candidate.is_file():
                return str(candidate)
    found = shutil.which("agy.exe") or shutil.which("agy")
    if found:
        return found
    raise RuntimeError("未找到 agy 可执行文件")


def _agy_settings_path(profile_home: Path) -> Path:
    return Path(profile_home).expanduser() / "antigravity-cli" / "settings.json"


def _parse_agy_models_output(stdout: str, settings_model: str | None = None) -> dict:
    families: dict[str, dict] = {}
    order: list[str] = []
    default_family = None
    default_effort = None
    for raw_line in (stdout or "").splitlines():
        line = _ANSI_RE.sub("", raw_line).strip()
        if not line or "\t" not in line:
            continue
        model_id, display = [part.strip() for part in line.split("\t", 1)]
        if not model_id or not display:
            continue
        disp_m = _AGY_EFFORT_SUFFIX_RE.match(display)
        id_m = _AGY_ID_EFFORT_RE.match(model_id)
        if disp_m:
            base_display = disp_m.group("base").strip()
            effort = normalize_effort(disp_m.group("effort"))
            base_id = id_m.group("base") if id_m else re.sub(r"\s+", "-", base_display.lower())
        else:
            base_display = display
            effort = None
            base_id = model_id
        entry = families.get(base_id)
        if entry is None:
            entry = {
                "id": base_id,
                "display_name": base_display,
                "efforts": [],
                "default_effort": None,
                "variant_ids": {},
                "variant_displays": {},
            }
            families[base_id] = entry
            order.append(base_id)
        if effort:
            if effort not in entry["efforts"]:
                entry["efforts"].append(effort)
            entry["variant_ids"][effort] = model_id
            entry["variant_displays"][effort] = display
        if settings_model and settings_model.casefold() in {display.casefold(), model_id.casefold()}:
            default_family = base_id
            default_effort = effort
    models = []
    for idx, key in enumerate(order, 1):
        entry = families[key]
        entry["efforts"] = _sort_efforts(entry["efforts"])
        if entry["efforts"]:
            entry["default_effort"] = "high" if "high" in entry["efforts"] else entry["efforts"][0]
        models.append({"index": idx, **entry})
    return {
        "runtime": "agy",
        "source": "agy models",
        "default_model": default_family or (settings_model or ""),
        "default_effort": default_effort,
        "default_display": settings_model or "",
        "models": models,
    }


def _fetch_agy_catalog(profile_home: Path, *, agy_exe: str | Path | None = None) -> dict:
    settings_path = _agy_settings_path(profile_home)
    settings_model = None
    if settings_path.is_file():
        try:
            settings = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(settings, dict) and isinstance(settings.get("model"), str):
                settings_model = settings["model"].strip()
        except (OSError, ValueError):
            pass
    binary = resolve_agy_binary(agy_exe)
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    completed = subprocess.run(
        [binary, "models"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        creationflags=no_window,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or f"exit={completed.returncode}").strip()
        raise RuntimeError(f"agy models 获取失败：{detail[:200]}")
    catalog = _parse_agy_models_output(completed.stdout, settings_model=settings_model)
    if not catalog["models"]:
        raise RuntimeError("agy models 未返回任何可用模型")
    return catalog


def _fetch_codex_catalog(profile_home: Path) -> dict:
    home = Path(profile_home).expanduser()
    cfg_path = home / "config.toml"
    cache_path = home / "models_cache.json"
    default_model = ""
    default_effort = None
    if cfg_path.is_file():
        saved = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        default_model = str(saved.get("model") or "").strip()
        default_effort = str(saved.get("model_reasoning_effort") or "").strip() or None
    if not cache_path.is_file():
        raise RuntimeError(f"未找到 Codex 模型缓存：{cache_path}")
    cache = json.loads(cache_path.read_text(encoding="utf-8"))
    raw_models = cache.get("models") or []
    visible = [m for m in raw_models if isinstance(m, dict) and m.get("visibility") != "hide"]
    chosen = visible or [m for m in raw_models if isinstance(m, dict)]
    models = []
    for idx, item in enumerate(chosen, 1):
        slug = str(item.get("slug") or "").strip()
        if not slug:
            continue
        levels = [
            str(lv.get("effort") or "").strip()
            for lv in (item.get("supported_reasoning_levels") or [])
            if isinstance(lv, dict) and lv.get("effort")
        ]
        models.append({
            "index": idx,
            "id": slug,
            "display_name": str(item.get("display_name") or slug).strip(),
            "efforts": _sort_efforts(levels),
            "default_effort": str(item.get("default_reasoning_level") or "").strip() or None,
            "variant_ids": {},
            "variant_displays": {},
        })
    if not models:
        raise RuntimeError(f"Codex 模型缓存为空：{cache_path}")
    return {
        "runtime": "codex",
        "source": str(cache_path),
        "fetched_at": cache.get("fetched_at"),
        "default_model": default_model,
        "default_effort": default_effort,
        "default_display": default_model,
        "models": models,
    }


def _fetch_kimi_catalog(profile_home: Path) -> dict:
    cfg_path = Path(profile_home).expanduser() / "config.toml"
    if not cfg_path.is_file():
        raise RuntimeError(f"未找到 Kimi 配置：{cfg_path}")
    saved = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    default_model = str(saved.get("default_model") or "").strip()
    raw_models = saved.get("models") or {}
    models = []
    default_effort = None
    for idx, (alias, meta) in enumerate(raw_models.items(), 1):
        if not isinstance(meta, dict):
            continue
        efforts = _sort_efforts(list(meta.get("support_efforts") or []))
        def_eff = str(meta.get("default_effort") or "").strip() or None
        if alias == default_model:
            default_effort = def_eff
        models.append({
            "index": idx,
            "id": str(alias),
            "display_name": str(meta.get("display_name") or alias).strip(),
            "efforts": efforts,
            "default_effort": def_eff,
            "variant_ids": {},
            "variant_displays": {},
        })
    if not models:
        raise RuntimeError(f"Kimi 配置中未发现可用模型：{cfg_path}")
    return {
        "runtime": "kimi",
        "source": str(cfg_path),
        "default_model": default_model,
        "default_effort": default_effort,
        "default_display": default_model,
        "models": models,
    }


def _fetch_claude_catalog(profile_home: Path) -> dict:
    home = Path(profile_home).expanduser()
    settings_path = home / "settings.json"
    claude_json_path = home / ".claude.json"
    if not claude_json_path.is_file():
        fallback = Path.home() / ".claude.json"
        if fallback.is_file():
            claude_json_path = fallback
    settings = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                settings = loaded
        except (OSError, ValueError):
            pass
    default_model = str(settings.get("model") or "").strip()
    default_effort = str(settings.get("effortLevel") or "").strip() or None
    model_settings = settings.get("modelSettings") if isinstance(settings.get("modelSettings"), dict) else {}
    entries: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(model_id: str, display: str) -> None:
        key = model_id.strip().casefold()
        if not key or key in seen:
            return
        seen.add(key)
        entries.append((model_id.strip(), display.strip() or model_id.strip()))

    if claude_json_path.is_file():
        try:
            cache = json.loads(claude_json_path.read_text(encoding="utf-8"))
            for item in cache.get("additionalModelOptionsCache") or []:
                if isinstance(item, dict) and not item.get("disabled") and item.get("value"):
                    _add(str(item["value"]), str(item.get("label") or item["value"]))
        except (OSError, ValueError):
            pass
    if default_model:
        _add(default_model, default_model)
    for model_id in model_settings:
        if isinstance(model_id, str):
            _add(model_id, model_id)
    for alias, label in (("opus", "Opus (alias)"), ("sonnet", "Sonnet (alias)"), ("haiku", "Haiku (alias)")):
        _add(alias, label)

    models = []
    for idx, (model_id, display) in enumerate(entries, 1):
        per_model_eff = None
        ms = model_settings.get(model_id)
        if isinstance(ms, dict) and isinstance(ms.get("effortLevel"), str):
            per_model_eff = ms["effortLevel"].strip()
        models.append({
            "index": idx,
            "id": model_id,
            "display_name": display,
            "efforts": list(CLAUDE_CLI_EFFORTS),
            "default_effort": per_model_eff or default_effort,
            "variant_ids": {},
            "variant_displays": {},
        })
    return {
        "runtime": "claude",
        "source": str(claude_json_path if claude_json_path.is_file() else settings_path),
        "default_model": default_model or "sonnet",
        "default_effort": default_effort,
        "default_display": default_model or "sonnet",
        "models": models,
    }


def fetch_catalog(runtime: str, profile_home: str | Path, *, agy_exe: str | Path | None = None) -> dict:
    rt = str(runtime or "").strip().lower()
    home = Path(profile_home).expanduser()
    if rt == "agy":
        return _fetch_agy_catalog(home, agy_exe=agy_exe)
    if rt == "codex":
        return _fetch_codex_catalog(home)
    if rt == "kimi":
        return _fetch_kimi_catalog(home)
    if rt == "claude":
        return _fetch_claude_catalog(home)
    raise RuntimeError(f"不支持的运行平台：{runtime}")


def _find_model_entry(catalog: dict, query: str) -> tuple[dict | None, str | None]:
    raw = str(query or "").strip()
    if not raw:
        return None, None
    models = catalog.get("models") or []
    if raw.isdigit():
        idx = int(raw)
        if 1 <= idx <= len(models):
            return models[idx - 1], None
        return None, None
    folded = raw.casefold()
    for entry in models:
        for effort, vid in (entry.get("variant_ids") or {}).items():
            if vid.casefold() == folded:
                return entry, effort
        for effort, vdisp in (entry.get("variant_displays") or {}).items():
            if vdisp.casefold() == folded:
                return entry, effort
    for entry in models:
        if entry["id"].casefold() == folded or entry["display_name"].casefold() == folded:
            return entry, None
    return None, None


def _resolve_effort_for_entry(entry: dict, effort_query: str) -> str:
    efforts = list(entry.get("efforts") or [])
    if not efforts:
        raise SelectionError(f"模型 {entry['display_name']} 不支持自定义 effort 档位")
    raw = str(effort_query or "").strip()
    if raw.isdigit():
        idx = int(raw)
        if 1 <= idx <= len(efforts):
            return efforts[idx - 1]
        raise SelectionError(f"档位编号超出范围（1–{len(efforts)}）：{raw}")
    norm = normalize_effort(raw)
    if norm not in efforts:
        raise SelectionError(
            f"模型 {entry['display_name']} 不支持 effort={norm}；仅允许：{' / '.join(efforts)}"
        )
    return norm


def resolve_selection(
    catalog: dict,
    model_query: str,
    effort_query: str | None = None,
    *,
    allow_partial: bool = False,
) -> dict:
    entry, encoded_effort = _find_model_entry(catalog, model_query)
    if entry is None:
        raise SelectionError(f"模型「{model_query}」不在当前账号允许列表中")
    efforts = list(entry.get("efforts") or [])
    if effort_query is not None and str(effort_query).strip() != "":
        chosen_effort = _resolve_effort_for_entry(entry, effort_query)
    elif encoded_effort is not None:
        chosen_effort = encoded_effort
    elif not efforts:
        chosen_effort = None
    elif len(efforts) == 1:
        chosen_effort = efforts[0]
    elif allow_partial:
        return {"complete": False, "model_entry": entry}
    else:
        chosen_effort = entry.get("default_effort") or efforts[0]
    variant_ids = entry.get("variant_ids") or {}
    variant_displays = entry.get("variant_displays") or {}
    launch_model = variant_ids.get(chosen_effort, entry["id"]) if chosen_effort else entry["id"]
    display_name = variant_displays.get(chosen_effort, entry["display_name"]) if chosen_effort else entry["display_name"]
    return {
        "complete": True,
        "model_entry": entry,
        "family_id": entry["id"],
        "model": launch_model,
        "effort": chosen_effort,
        "display_name": display_name,
    }


def resolve_effort_only(catalog: dict, current_model: str, effort_query: str) -> dict:
    entry, _ = _find_model_entry(catalog, current_model)
    if entry is None:
        raise SelectionError(f"当前模型「{current_model or '未知'}」不在动态目录中，请先用 /model 选择模型")
    chosen_effort = _resolve_effort_for_entry(entry, effort_query)
    variant_ids = entry.get("variant_ids") or {}
    variant_displays = entry.get("variant_displays") or {}
    launch_model = variant_ids.get(chosen_effort, entry["id"])
    display_name = variant_displays.get(chosen_effort, entry["display_name"])
    return {
        "complete": True,
        "model_entry": entry,
        "family_id": entry["id"],
        "model": launch_model,
        "effort": chosen_effort,
        "display_name": display_name,
    }


def parse_picker_reply(text: str | None) -> tuple[str, int | None, int | None] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.casefold() in {"0", "取消", "cancel"}:
        return ("cancel", None, None)
    pair = _PAIR_REPLY_RE.match(raw)
    if pair:
        return ("pair", int(pair.group(1)), int(pair.group(2)))
    single = _SINGLE_REPLY_RE.match(raw)
    if single:
        return ("single", int(single.group(1)), None)
    return None


def parse_command_args(raw_arg: str | None) -> dict:
    raw = str(raw_arg or "").strip()
    scope = "bot"
    want_json = False
    want_reset = False
    tokens: list[str] = []
    for tok in re.split(r"\s+", raw) if raw else []:
        low = tok.lower()
        if low == "--global":
            scope = "global"
        elif low == "--json":
            want_json = True
        elif low in {"--reset", "--clear", "reset"}:
            want_reset = True
        elif tok:
            tokens.append(tok)
    return {
        "scope": scope,
        "json": want_json,
        "reset": want_reset,
        "tokens": tokens,
        "text": " ".join(tokens),
    }


def resolve_command_tokens(catalog: dict, tokens: list[str], *, allow_partial: bool = True) -> dict:
    if not tokens:
        raise SelectionError("缺少模型参数")
    joined = " ".join(tokens).strip()
    pair = _PAIR_REPLY_RE.match(joined)
    if pair:
        return resolve_selection(catalog, pair.group(1), pair.group(2), allow_partial=False)
    try:
        return resolve_selection(catalog, joined, None, allow_partial=allow_partial)
    except SelectionError:
        if len(tokens) >= 3 and " ".join(tokens[-2:]).casefold() == "extra high":
            head = " ".join(tokens[:-2]).strip()
            return resolve_selection(catalog, head, "extra high", allow_partial=False)
        if len(tokens) >= 2:
            head = " ".join(tokens[:-1]).strip()
            tail = tokens[-1].strip()
            return resolve_selection(catalog, head, tail, allow_partial=False)
        raise


def bot_override_path(state_dir: str | Path, bot: str) -> Path:
    return Path(state_dir) / f"bridge-model-{bot}.json"


def load_bot_override(
    state_dir: str | Path,
    bot: str,
    *,
    runtime: str | None = None,
    profile: str | None = None,
) -> dict | None:
    path = bot_override_path(state_dir, bot)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("model"):
        return None
    if runtime and str(data.get("runtime") or "").lower() != runtime.lower():
        return None
    if profile and str(data.get("profile") or "") != profile:
        return None
    return data


def save_bot_override(
    state_dir: str | Path,
    bot: str,
    *,
    runtime: str,
    profile: str,
    model: str,
    effort: str | None = None,
    family_id: str | None = None,
    display_name: str | None = None,
) -> dict:
    path = bot_override_path(state_dir, bot)
    payload = {
        "bot": bot,
        "runtime": runtime,
        "profile": profile,
        "family_id": family_id or model,
        "model": model,
        "effort": effort,
        "display_name": display_name or model,
        "scope": "bot",
        "updated_at": time.time(),
    }
    with ProcessFileLock(path.with_suffix(".lck")):
        _atomic_write_json(path, payload)
    return payload


def clear_bot_override(state_dir: str | Path, bot: str) -> None:
    path = bot_override_path(state_dir, bot)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def bot_launch_args(state_dir: str | Path, bot: str, runtime: str, profile: str) -> list[str]:
    override = load_bot_override(state_dir, bot, runtime=runtime, profile=profile)
    if not override:
        return []
    model = str(override.get("model") or "").strip()
    effort = str(override.get("effort") or "").strip() or None
    if not model:
        return []
    rt = runtime.lower()
    if rt == "agy":
        args = ["--model", model]
        if effort and not _AGY_ID_EFFORT_RE.match(model):
            args.extend(["--effort", effort])
        return args
    if rt == "codex":
        args = ["-c", f"model={json.dumps(model)}"]
        if effort:
            args.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
        return args
    if rt == "claude":
        args = ["--model", model]
        if effort:
            args.extend(["--effort", effort])
        return args
    if rt == "kimi":
        return ["-m", model]
    return []


def save_global_default(
    runtime: str,
    profile_home: str | Path,
    *,
    model: str,
    effort: str | None = None,
    display_name: str | None = None,
) -> dict:
    rt = str(runtime or "").strip().lower()
    home = Path(profile_home).expanduser()
    if rt == "agy":
        target = _agy_settings_path(home)
        target.parent.mkdir(parents=True, exist_ok=True)
        with ProcessFileLock(target.with_name(".settings.json.link16.lck")):
            data = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
            if not isinstance(data, dict):
                data = {}
            data["model"] = display_name or model
            _atomic_write_json(target, data)
        return {"path": str(target), "model": display_name or model, "effort": effort}
    if rt == "codex":
        target = home / "config.toml"
        with ProcessFileLock(target.with_name(".config.toml.link16-effort.lck")):
            original = target.read_text(encoding="utf-8") if target.is_file() else ""
            doc = tomlkit.parse(original)
            doc["model"] = model
            if effort:
                doc["model_reasoning_effort"] = effort
            tmp = target.with_name(f".config.toml.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_text(tomlkit.dumps(doc), encoding="utf-8")
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        return {"path": str(target), "model": model, "effort": effort}
    if rt == "kimi":
        target = home / "config.toml"
        with ProcessFileLock(target.with_name(".config.toml.link16-model.lck")):
            original = target.read_text(encoding="utf-8")
            doc = tomlkit.parse(original)
            doc["default_model"] = model
            tmp = target.with_name(f".config.toml.{uuid.uuid4().hex}.tmp")
            try:
                tmp.write_text(tomlkit.dumps(doc), encoding="utf-8")
                os.replace(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        return {"path": str(target), "model": model, "effort": effort}
    if rt == "claude":
        target = home / "settings.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        with ProcessFileLock(target.with_name(".settings.json.link16-model.lck")):
            data = json.loads(target.read_text(encoding="utf-8")) if target.is_file() else {}
            if not isinstance(data, dict):
                data = {}
            data["model"] = model
            if effort:
                data["effortLevel"] = effort
            _atomic_write_json(target, data)
        return {"path": str(target), "model": model, "effort": effort}
    raise RuntimeError(f"不支持保存全局默认：{runtime}")


def pending_path(state_dir: str | Path, bot: str) -> Path:
    return Path(state_dir) / f"bridge-model-pending-{bot}.json"


def save_pending(state_dir: str | Path, bot: str, payload: dict) -> None:
    record = {**payload, "ts": time.time()}
    _atomic_write_json(pending_path(state_dir, bot), record)


def load_pending(
    state_dir: str | Path,
    bot: str,
    *,
    chat_id: str | None = None,
    sender: str | None = None,
    max_age: float = PENDING_TTL_SEC,
) -> dict | None:
    path = pending_path(state_dir, bot)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if time.time() - float(data.get("ts") or 0) > max_age:
        clear_pending(state_dir, bot)
        return None
    if chat_id and data.get("chat_id") and data.get("chat_id") != chat_id:
        return None
    if sender and data.get("sender") and data.get("sender") != sender:
        return None
    return data


def clear_pending(state_dir: str | Path, bot: str) -> None:
    try:
        pending_path(state_dir, bot).unlink(missing_ok=True)
    except OSError:
        pass


def live_footer_for_runtime(runtime: str, screen: str | None) -> tuple[str, str] | None:
    if not screen:
        return None
    rt = str(runtime or "").strip().lower()
    if rt == "codex":
        import bridge_effort_control
        return bridge_effort_control.live_footer(screen)
    if rt == "agy":
        tail = "\n".join(screen.splitlines()[-8:])
        matches = list(_AGY_FOOTER_RE.finditer(tail))
        if matches:
            last = matches[-1]
            return (last.group("model").strip(), normalize_effort(last.group("effort")))
    return None


def current_effective_model(catalog: dict, override: dict | None) -> tuple[str, str | None, str]:
    if override and override.get("model"):
        return (
            str(override.get("model")),
            override.get("effort"),
            "bot",
        )
    return (
        str(catalog.get("default_model") or ""),
        catalog.get("default_effort"),
        "profile",
    )


def format_model_menu(
    *,
    bot: str,
    profile: str,
    catalog: dict,
    override: dict | None = None,
    live: tuple[str, str] | None = None,
    scope: str = "bot",
) -> str:
    cur_model, cur_effort, cur_scope = current_effective_model(catalog, override)
    scope_label = "单 bot 覆盖" if cur_scope == "bot" else f"profile {profile} 默认"
    eff_label = f" / {cur_effort}" if cur_effort else ""
    lines = [
        f"🎛️ **{bot}**（{catalog['runtime']} · profile `{profile}`）当前配置：`{cur_model}`{eff_label}（{scope_label}）",
    ]
    if live:
        lines.append(f"实时底栏：`{live[0]}` / `{live[1]}`")
    if scope == "global":
        lines.append("本次操作范围：**--global（改整个账号默认）**")
    lines.append("")
    for item in catalog.get("models") or []:
        efforts = item.get("efforts") or []
        if efforts:
            eff_str = " / ".join(f"{i} {lv}" for i, lv in enumerate(efforts, 1))
            lines.append(f"{item['index']}. **{item['display_name']}** (`{item['id']}`) · 档位：{eff_str}")
        else:
            lines.append(f"{item['index']}. **{item['display_name']}** (`{item['id']}`)")
    lines.append("")
    lines.append("回复编号即可切换：如 `1 3`、换行 `1` + `3` 或 `1.3`；也可先回模型号（如 `1`）再选档位；回 `0` 取消（5 分钟有效）。")
    return "\n".join(lines)


def format_effort_menu(
    *,
    bot: str,
    profile: str,
    entry: dict,
    current_effort: str | None = None,
    live: tuple[str, str] | None = None,
    scope: str = "bot",
) -> str:
    efforts = entry.get("efforts") or []
    lines = [
        f"🧠 **{bot}**（profile `{profile}`）模型 **{entry['display_name']}** 可选 effort（当前：`{current_effort or '默认'}`）：",
    ]
    if live:
        lines.append(f"实时底栏：`{live[0]}` / `{live[1]}`")
    if scope == "global":
        lines.append("本次操作范围：**--global（改整个账号默认）**")
    lines.append("")
    for idx, lv in enumerate(efforts, 1):
        mark = "（当前）" if current_effort and lv == current_effort else ""
        lines.append(f"{idx}. `{lv}`{mark}")
    lines.append("")
    lines.append("回复编号即可切换（如 `2`），回 `0` 取消（5 分钟有效）。")
    return "\n".join(lines)
