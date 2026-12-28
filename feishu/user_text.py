"""Apply Link16's shared text checks at delivery and product boundaries."""
from pathlib import Path
import re

from text_lint import PARSERS, inspect


def problems(text, fmt="markdown"):
    return inspect(text, fmt)


def zero_seat_report_problems(text, *, bot=None, route=None, require_report=False):
    import a2a_anti_loop
    cleaned = a2a_anti_loop.strip_bridge_footer(text)
    if not bot or not cleaned:
        return []
    if isinstance(route, dict) and route.get("kind") and route.get("kind") != "p2a":
        return []
    import zero_seat_guard
    if not zero_seat_guard.is_zero_seat(bot):
        return []
    import check_zero_seat_report_fv
    res = check_zero_seat_report_fv.check_report(cleaned, bot=str(bot), require_report=require_report)
    return list(res.get("issues") or [])


def stop_feedback(text, *, bot=None, route=None):
    import a2a_anti_loop
    cleaned = a2a_anti_loop.strip_bridge_footer(text)
    review = []
    errors = inspect(cleaned, review=review)
    if bot:
        errors = list(errors) + zero_seat_report_problems(cleaned, bot=bot, route=route, require_report=False)
    if errors:
        return {"decision": "block", "reason": "text-lint\n" + "\n".join(errors[:12])}
    if review:
        return {"systemMessage": "\n".join(review[:4])}
    return {}


_FILE_WRITE_TOOLS = frozenset({
    "apply_patch",
    "edit",
    "write",
    "multiedit",
    "write_file",
    "write_to_file",
    "edit_file",
    "replace_file_content",
    "multi_replace_file_content",
    "writefile",
    "strreplacefile",
})


def file_feedback(tool, args, cwd):
    if str(tool or "").strip().lower() not in _FILE_WRITE_TOOLS:
        return {}
    if isinstance(args, str) and args.lstrip().startswith("{"):
        import json as _json
        try:
            parsed = _json.loads(args)
            if isinstance(parsed, dict):
                args = parsed
        except ValueError:
            pass
    paths = []
    if isinstance(args, dict):
        paths.extend(args.get(k) for k in ("path", "file_path", "Path", "TargetFile"))
        patch = args.get("patch") or args.get("input") or args.get("command") or ""
    else:
        patch = args
    if isinstance(patch, str):
        paths.extend(re.findall(r"^\*\*\* (?:Update File|Add File|Move to): (.+)$", patch, re.M))
    errors, review = [], []
    for name in dict.fromkeys(p.strip() for p in paths if isinstance(p, str) and p.strip()):
        raw_path = Path(name)
        path = raw_path if raw_path.is_absolute() else (Path(cwd or ".") / raw_path)
        fmt = PARSERS.get(path.suffix.lower())
        if not fmt or not path.is_file():
            continue
        notes = []
        try:
            issues = inspect(path.read_text(encoding="utf-8-sig"), fmt, review=notes, file_mode=True)
        except (OSError, UnicodeError):
            issues = ["无法读取刚写入的文本，请检查编码和路径。"]
        errors.extend(f"{path.name} · {issue}" for issue in issues)
        review.extend(f"{path.name} · {note}" for note in notes)
    if errors:
        return {"decision": "block", "reason": "text-lint · 文件已写入，请修订。\n" + "\n".join(errors[:12])}
    if review:
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "\n".join(review[:4])}}
    return {}


def require_text(text, fmt="markdown"):
    issues = problems(text, fmt)
    if issues:
        raise ValueError("text-lint\n" + "\n".join(issues[:12]))


def proposal(name, source):
    """Apply shared wording rules, then let the product check its approved meanings."""
    from proposal_wording import Proposal
    return Proposal(name, source, [f"{name} {issue}" for issue in problems(source, "html")])
