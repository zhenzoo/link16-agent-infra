#!/usr/bin/env python3
from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import unquote, urlparse

HARD_REQUEST_LIMIT_B64 = 25_165_824
SAFE_SESSION_LIMIT_B64 = 18 * 1024 * 1024
MAIN_SESSION_LIMIT_B64 = 12 * 1024 * 1024
MAIN_VIDEO_AUDIO_SINGLE_LIMIT_RAW = 3 * 1024 * 1024

VIDEO_AUDIO_EXTS = frozenset({
    ".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".mpeg", ".mpg", ".3gp",
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac",
})
IMAGE_DOC_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".pdf",
})
INLINE_MEDIA_EXTS = VIDEO_AUDIO_EXTS | IMAGE_DOC_EXTS
READ_MEDIA_TOOLS = frozenset({"read_file", "view_file"})
PATH_ARG_KEYS = ("Path", "path", "TargetFile", "File", "file_path")


def b64_encoded_size(raw_bytes: int) -> int:
    if raw_bytes <= 0:
        return 0
    return ((raw_bytes + 2) // 3) * 4


def _unquote(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded
        except ValueError:
            pass
    return text


def _extract_tool_call(inp: dict) -> tuple[str, dict]:
    tc = inp.get("toolCall") if isinstance(inp.get("toolCall"), dict) else {}
    name = str(tc.get("name") or "")
    raw_args = tc.get("args") if tc.get("args") is not None else tc.get("arguments")
    if isinstance(raw_args, str):
        try:
            raw_args = json.loads(raw_args)
        except ValueError:
            raw_args = {}
    return name, (raw_args if isinstance(raw_args, dict) else {})


def _resolve_target_path(args: dict, inp: dict) -> Path | None:
    raw = ""
    for key in PATH_ARG_KEYS:
        val = _unquote(args.get(key))
        if val:
            raw = val
            break
    if not raw:
        return None
    candidate = Path(os.path.expanduser(raw))
    if not candidate.is_absolute():
        ws = inp.get("cwd") or ((inp.get("workspacePaths") or [None])[0]) or ""
        if ws:
            candidate = Path(ws) / candidate
    try:
        return candidate.resolve() if candidate.exists() else None
    except OSError:
        return None


def _uri_to_path(uri: object) -> Path | None:
    text = str(uri or "").strip()
    if not text:
        return None
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        p = unquote(parsed.path or "")
        if len(p) >= 3 and p[0] == "/" and p[2] == ":":
            p = p[1:]
        return Path(p) if p else None
    return Path(text)


def _resolve_transcript_path(inp: dict) -> Path | None:
    tp = str(inp.get("transcriptPath") or "").strip()
    if tp:
        path = Path(tp)
        if path.is_file():
            return path
    cid = str(inp.get("conversationId") or "").strip()
    if cid:
        candidate = (
            Path.home()
            / ".gemini"
            / "antigravity-cli"
            / "brain"
            / cid
            / ".system_generated"
            / "logs"
            / "transcript.jsonl"
        )
        if candidate.is_file():
            return candidate
    return None


def active_media_usage(inp: dict) -> tuple[int, int, int]:
    tp = _resolve_transcript_path(inp)
    if tp is not None:
        try:
            lines = tp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        records: list[dict] = []
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            if isinstance(rec, dict):
                records.append(rec)
        start_idx = 0
        for idx, rec in enumerate(records):
            if rec.get("type") == "CHECKPOINT":
                start_idx = idx + 1
        total_raw = 0
        total_b64 = 0
        count = 0
        for rec in records[start_idx:]:
            media_items = rec.get("media")
            if not isinstance(media_items, list):
                continue
            seen_step: set[str] = set()
            for item in media_items:
                if not isinstance(item, dict):
                    continue
                path = _uri_to_path(item.get("uri"))
                if path is None:
                    continue
                key = str(path).casefold()
                if key in seen_step:
                    continue
                seen_step.add(key)
                try:
                    if path.is_file():
                        sz = path.stat().st_size
                        total_raw += sz
                        total_b64 += b64_encoded_size(sz)
                        count += 1
                except OSError:
                    continue
        return total_raw, total_b64, count
    cid = str(inp.get("conversationId") or "").strip()
    if not cid:
        return 0, 0, 0
    media_dir = (
        Path.home()
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / cid
        / ".system_generated"
        / "logs"
        / "media"
    )
    if not media_dir.is_dir():
        return 0, 0, 0
    total_raw = 0
    total_b64 = 0
    count = 0
    try:
        for entry in media_dir.iterdir():
            if entry.is_file():
                sz = entry.stat().st_size
                total_raw += sz
                total_b64 += b64_encoded_size(sz)
                count += 1
    except OSError:
        pass
    return total_raw, total_b64, count


def _fmt_mib(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MiB"


def check_pre_tool_use(inp: dict, *, is_subagent: bool = False) -> dict | None:
    tool_name, args = _extract_tool_call(inp)
    if tool_name not in READ_MEDIA_TOOLS:
        return None
    target = _resolve_target_path(args, inp)
    if target is None or not target.is_file():
        return None
    ext = target.suffix.lower()
    if ext not in INLINE_MEDIA_EXTS:
        return None
    try:
        incoming_raw = target.stat().st_size
    except OSError:
        return None
    incoming_b64 = b64_encoded_size(incoming_raw)
    existing_raw, existing_b64, existing_count = active_media_usage(inp)
    projected_b64 = existing_b64 + incoming_b64

    if incoming_b64 > SAFE_SESSION_LIMIT_B64:
        return {
            "decision": "deny",
            "reason": (
                f"已拦截 read_file（单文件 {target.name} 达 {_fmt_mib(incoming_raw)}，"
                f"Base64 编码约 {_fmt_mib(incoming_b64)}），直接读入将逼近或超过 "
                "Antigravity 24 MiB（25,165,824 字节）单请求内联媒体硬上限并永久锁死会话。"
                "请先用 ffmpeg 转出 <= 6 MiB 的轻量审片副本"
                "（示例：ffmpeg -y -i <原片> -vf \"scale='min(640,iw)':-2,fps=12\" "
                "-c:v libx264 -crf 30 -preset veryfast -c:a aac -b:a 64k -ac 1 <review.mp4>），"
                "再交由一次性 invoke_subagent 审看；发布仍使用未改动的原片。"
            ),
        }

    if not is_subagent and ext in VIDEO_AUDIO_EXTS and incoming_raw > MAIN_VIDEO_AUDIO_SINGLE_LIMIT_RAW:
        return {
            "decision": "deny",
            "reason": (
                f"已拦截主会话直接 read_file 大视频/音频（{target.name}，{_fmt_mib(incoming_raw)}，"
                f"Base64 约 {_fmt_mib(incoming_b64)}；主会话当前已累计 {existing_count} 个媒体 "
                f"{_fmt_mib(existing_b64)}）。Antigravity 会将主会话读过的媒体永久留在后续请求里，"
                "累计超 24 MiB（原始约 18 MiB）即永久锁死整个会话。"
                "请改用以下任一安全路径（发布仍用原片）："
                "1) 调用 invoke_subagent（TypeName='self' 或 'research'，每个子代理只审 1 条视频）"
                "在隔离一次性子会话中原生 read_file 审片并只回传结构化文字结论，主会话保持零视频字节；"
                "2) 或先用 ffmpeg 压缩为 <= 2.5 MiB 的轻量审片副本再读。"
            ),
        }

    limit_b64 = SAFE_SESSION_LIMIT_B64 if is_subagent else MAIN_SESSION_LIMIT_B64
    if projected_b64 > limit_b64:
        role = "子会话" if is_subagent else "主会话"
        if ext in VIDEO_AUDIO_EXTS:
            guidance = (
                "请改为给每条视频各开一个新的一次性 invoke_subagent 单独审看并只带回文字结论，"
                "或用 ffmpeg 压缩为 <= 2.5 MiB 审片副本后再读。"
            )
        else:
            guidance = (
                "请先把图片缩放压缩为宽 <= 720px 的 JPG（单张 <= 80 KB）再 read_file，"
                "或将大媒体审看委派给新的一次性 invoke_subagent。"
            )
        return {
            "decision": "deny",
            "reason": (
                f"已拦截 read_file（{target.name}，{_fmt_mib(incoming_raw)} / Base64 {_fmt_mib(incoming_b64)}）："
                f"{role}当前已累计 {existing_count} 个内联媒体（Base64 {_fmt_mib(existing_b64)}），"
                f"读入后将达 {_fmt_mib(projected_b64)}，超出安全预算 {_fmt_mib(limit_b64)}"
                "（逼近 Antigravity 24 MiB 硬上限，超限会永久锁死会话）。"
                f"{guidance}"
            ),
        }
    return None
