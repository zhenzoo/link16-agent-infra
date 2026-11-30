"""Expense form navigation and the original writer's observations from a released board."""
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import url2pathname


KIND = "draft_box_navigation"
LABEL = "到费用报销页，再点草稿箱"
APPROVAL_APP = "cli_9cb844403dbb9108"
# Registered expense form from SOP-151, distinct from purchase and other approval definitions.
EXPENSE_DEFINITION = "7572909218064695297"


def navigation(row):
    proof = row.get("approval_open")
    return isinstance(proof, dict) and proof.get("kind") == KIND


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError("草稿箱记录缺少带时区的时间")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("草稿箱记录须使用带时区的时间")
    return parsed


def locators(drafts):
    if not isinstance(drafts, list) or not drafts:
        raise ValueError("该行须登记要查找的草稿名称和实际保存时间")
    keys = set()
    for draft in drafts:
        if not isinstance(draft, dict) or set(draft) != {"name", "saved_at"}:
            raise ValueError("草稿箱定位只收实显名称、保存时间")
        name = draft["name"]
        if not isinstance(name, str) or not name or name != name.strip():
            raise ValueError("草稿箱实显名称为空或包含多余空格")
        key = (name, timestamp(draft["saved_at"]))
        if key in keys:
            raise ValueError("同名草稿须按实际保存时间区分")
        keys.add(key)
    return keys


def caption(draft):
    return draft["name"] + " · " + draft["saved_at"].replace("T", " ")


def expense_form(href, definition):
    target = urlsplit(href)
    if target.scheme != "https" or target.username or target.password or target.port not in {None, 443}:
        return False
    query = parse_qs(target.query)
    if target.hostname == "applink.feishu.cn" and target.path == "/client/mini_program/open":
        paths = query.get("path", [])
        if len(paths) != 1 or query.get("appId") != [APPROVAL_APP]:
            return False
        route = urlsplit(paths[0])
        params = parse_qs(route.query, keep_blank_values=True)
        return (not route.scheme and not route.netloc and not route.fragment
                and route.path == "pc/pages/create-form/index" and params.get("id") == [definition]
                and not {"draftId", "instanceId"}.intersection(params))
    if target.hostname == "applink.feishu.cn" and target.path == "/client/web_url/open":
        urls = query.get("url", [])
        if len(urls) != 1:
            return False
        target = urlsplit(urls[0])
    route = urlsplit(target.fragment)
    params = parse_qs(route.query, keep_blank_values=True)
    return (target.scheme == "https" and target.netloc in {"approval.feishu.cn", "approval.feishu.cn:443"}
            and target.path == "/desktop/web/index" and route.path == "/create-instance"
            and not {"draftId", "instanceId"}.intersection(params)
            and (params.get("id", []) + params.get("definitionId", [])) == [definition])


def validate_spec(row):
    proof = row["approval_open"]
    if (row.get("kind") != "approval" or row.get("label") != LABEL or row.get("empty")
            or set(proof) != {"kind", "definition", "drafts"}
            or any(k in row for k in ("approval_id", "draft_folder", "direct_reopen_verified"))):
        raise ValueError("草稿箱导航须使用专用标签及定义，不能登记为某笔单据直达")
    definition = proof["definition"]
    if definition != EXPENSE_DEFINITION or not expense_form(row["href"], definition):
        raise ValueError("草稿箱导航须指向所登记的飞书费用报销表")
    return locators(proof["drafts"])


def local_entry(entry, desktop):
    if not isinstance(entry, str):
        return False
    if entry.lower().startswith("file:"):
        url = urlsplit(entry)
        if url.netloc or url.query or url.fragment:
            return False
        entry = url2pathname(url.path)
    path = Path(entry)
    return path.is_absolute() and path.resolve() == desktop


def check_observations(proof, row, release, version, viewer, desktop, online, rendered_at):
    expected = validate_spec(row)
    observations = proof.get("observations")
    if (proof.get("release") != release or proof.get("version") != version or proof.get("row") != row["id"]
            or not viewer or not isinstance(observations, list) or len(observations) != 2):
        raise ValueError("草稿箱实点回执须对应本行、本版和原作者登记的本人身份")
    sides = set()
    steps = ["row_click", "expense_form", "draft_box_click", "draft_box"]
    allowed = [["row_click", *handoff, *steps[1:]] for handoff in
               ([], ["client_prompt"], ["open_client"], ["client_prompt", "open_client"])]
    for obs in observations:
        side = obs.get("side")
        if side not in {"local", "online"} or side in sides:
            raise ValueError("须从本地原页和固定在线入口各实点一遍")
        sides.add(side)
        entry = obs.get("entry")
        if not (local_entry(entry, desktop) if side == "local" else entry == online):
            raise ValueError("草稿箱实点未从本次工作台原入口开始")
        if (obs.get("href") != row["href"] or obs.get("viewer") != viewer
                or obs.get("definition") != row["approval_open"]["definition"]
                or obs.get("steps") not in allowed or obs.get("writes") != []):
            raise ValueError("须以本人身份从该行点开费用报销表，再点草稿箱，只读核对")
        clicked, observed = timestamp(obs.get("clicked_at")), timestamp(obs.get("observed_at"))
        if (not rendered_at <= clicked <= observed <= datetime.now(timezone.utc)
                or any(saved > observed for _, saved in expected)
                or locators(obs.get("drafts")) != expected):
            raise ValueError("草稿箱实点时间或实显草稿名称、保存时间与原行不符")
