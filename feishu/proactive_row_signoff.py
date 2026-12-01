"""Bind changes on the registered board to its business writers and to both published copies."""
import argparse
from datetime import datetime
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

import proactive_draft_navigation as draft_navigation
from bot_names import normalize as normalize_agent
from bridge_injection import atomic_write_json, injection_lock
from proactive_business_contract import validate_html
from proactive_outcomes import validate_closed_entry, validate_dropped_entry, validate_lifecycle


PRIVATE = Path(__file__).resolve().parent / "_state" / "proactive"
TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")


def same_agent(left, right):
    a, b = normalize_agent(left), normalize_agent(right)
    return bool(a and b and a == b)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def rows(page):
    specs = json.loads(page.select_one("#workbench-outcomes").get_text())["rows"]
    fields = json.loads(page.select_one("#workbench-round-checks").get_text())
    if [s["id"] for s in specs] != [f["id"] for f in fields]:
        raise ValueError("工作台成果与原行登记不符")
    return {s["id"]: (s, f) for s, f in zip(specs, fields)}


def parse_online_board(html_source):
    """Extract active rows, lifecycle ledgers and timeline tracks directly from online workbench HTML."""
    dom = html_source if isinstance(html_source, BeautifulSoup) else BeautifulSoup(html_source, "html.parser")
    marker = dom.select_one("#workbench-outcomes")
    if not marker:
        raise ValueError("在线工作台缺少逐行成果登记（#workbench-outcomes）")
    registry = json.loads(marker.get_text())
    active = rows(dom)
    tracks = [r.get("data-track") for r in dom.select("#closed .track-row[data-track]") if r.get("data-track")]
    return {
        "url": registry.get("url", ""),
        "rows": {key: {"spec": spec, "author": field["agent"], "field": field} for key, (spec, field) in active.items()},
        "closed_outcomes": registry.get("closed_outcomes") or [],
        "dropped_outcomes": registry.get("dropped_outcomes") or [],
        "tracks": tracks,
    }


def fingerprint(row):
    return digest(json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())


def binding_path(plan):
    bot = plan.get("dispatch_bot", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", bot):
        raise ValueError("缺少原工作台登记主号")
    return PRIVATE / bot / "online-target.json"


def freeze_registration(folder, version, plan):
    # Keep the private evidence out of the deployable site and retain the original on retries.
    path = folder / (version + ".round.json")
    with injection_lock(folder, "workbench-round", version):
        if not path.exists():
            atomic_write_json(path, plan)
        elif read(path) != plan:
            # The same content-addressed page may be repacked after bookkeeping fields change.
            # Its first registration remains the evidence for confirming this exact site.
            validate_html((folder / version / "index.html").read_text("utf-8"), read(path))


def release_plan(plan, version):
    if not re.fullmatch(r"[a-f0-9]{20}", version):
        raise ValueError("手机工作台版本无效")
    frozen = binding_path(plan).parent / "mobile" / (version + ".round.json")
    return read(frozen) if frozen.is_file() else plan


class Board:
    def __init__(self, plan, *, verifying_release=None):
        path = binding_path(plan)
        self.root = path.parent
        self.binding = read(path)
        self.bot = self.binding["bot"]
        if self.bot != plan["dispatch_bot"] or self.binding["official_url"] != plan["workbench_url"]:
            raise ValueError("工作台地址或主号与原登记不一致")
        self.plan = plan
        accepted = self.binding["last_accepted_workbench"]
        if accepted["release_id"] != self.binding["accepted_release"]:
            raise ValueError("原工作台发布编号与验收原件不符")
        if verifying_release == accepted["release_id"]:
            accepted = self.binding["previous_accepted"]
        self.version = accepted["mobile_version"]
        self.release = accepted["release_id"]
        receipt_file = self.root / "mobile" / (self.version + ".receipt.json")
        if digest(receipt_file.read_bytes()) != accepted["receipt_sha256"]:
            raise ValueError("工作台上次验收版本的回执不符")
        base = self.package(self.version)
        self.original = rows(base)
        base_registry = json.loads(base.select_one("#workbench-outcomes").get_text())
        self.base_closed = {c["id"]: c for c in (base_registry.get("closed_outcomes") or []) if isinstance(c, dict) and c.get("id")}
        self.base_dropped = {d["id"]: d for d in (base_registry.get("dropped_outcomes") or []) if isinstance(d, dict) and d.get("id")}
        pointer = base.select_one("code[data-workbench-path]")
        self.desktop = Path(pointer.get_text()).resolve(strict=False) if pointer else None

    def package(self, version):
        if not re.fullmatch(r"[a-f0-9]{20}", version):
            raise ValueError("手机工作台版本无效")
        directory = self.root / "mobile" / version
        receipt = read(directory.with_suffix(".receipt.json"))
        page = (directory / "index.html").read_bytes()
        if (receipt["version"] != version or [f["sha256"] for f in receipt["files"] if f["path"] == "index.html"] != [digest(page)]):
            raise ValueError("手机工作台首页与版本清单不符")
        return BeautifulSoup(page, "html.parser")

    def changes(self, page, *, only=None):
        validate_lifecycle(page, self.plan)
        candidate = rows(page)
        closed_by_id = {c["id"]: c for c in (self.plan.get("closed_outcomes") or [])}
        dropped_by_id = {d["id"]: d for d in (self.plan.get("dropped_outcomes") or [])}
        if self.base_closed.keys() - closed_by_id.keys():
            raise ValueError("不得静默删除已归档的闭环记录")
        if self.base_dropped.keys() - dropped_by_id.keys():
            raise ValueError("不得静默删除已作废剔除记录")
        changed = {}
        for key in sorted(self.original.keys() - candidate.keys()):
            prior_spec, prior_sig = self.original[key]
            prior_author = prior_sig["agent"]
            if key in closed_by_id:
                entry = validate_closed_entry(closed_by_id[key])
                if entry["parent"] != prior_spec["parent"]:
                    raise ValueError("闭环行所属业务与已验原行不同：" + key)
                if not same_agent(entry["author"], prior_author):
                    raise ValueError("只有原行登记作者可闭环该业务行：" + key)
                if same_agent(prior_author, self.bot):
                    raise ValueError("主号不能代闭环业务行：" + key)
                if only is None or only == key:
                    changed[key] = {
                        "row": key,
                        "action": "close",
                        "author": prior_author,
                        "board": self.binding["official_url"],
                        "base": self.release,
                        "content": fingerprint({"action": "close", "closed": entry}),
                    }
            elif key in dropped_by_id:
                entry = validate_dropped_entry(dropped_by_id[key])
                if entry["parent"] != prior_spec["parent"]:
                    raise ValueError("作废行所属业务与已验原行不同：" + key)
                actor = entry.get("dropped_by") or self.bot
                if only is None or only == key:
                    changed[key] = {
                        "row": key,
                        "action": "drop",
                        "author": actor,
                        "owner_directive_mid": entry["owner_directive_mid"],
                        "board": self.binding["official_url"],
                        "base": self.release,
                        "content": fingerprint({"action": "drop", "dropped": entry}),
                    }
            else:
                raise ValueError("业务更新缺少原工作台已有的行：" + key)
        for key, row in candidate.items():
            prior = self.original.get(key)
            if prior == row or (only is not None and key != only):
                continue
            spec, signature = row
            author = signature["agent"]
            if prior:
                if not same_agent(author, prior[1]["agent"]) or spec["parent"] != prior[0]["parent"]:
                    raise ValueError("该行作者或所属业务与已验原行不同：" + key)
                if prior[0]["kind"] == "approval" and spec["kind"] != "approval":
                    raise ValueError("审批行须按原单类型验收：" + key)
            else:
                peers = {f["agent"] for s, f in self.original.values() if s["parent"] == spec["parent"]}
                if not peers or any(not same_agent(p, author) for p in peers):
                    from proactive_followup import Followup
                    batch = self.plan.get("publication_batch", {})
                    tasks = Followup(self.bot).read()["tasks"]
                    assigned = [t for task_id, t in tasks.items() if key in batch.get("rows", {}).get(task_id, [task_id])
                                and same_agent(t.get("peer"), author) and t.get("request_mid") and not t.get("retired_to")]
                    if len(assigned) != 1:
                        raise ValueError("新增行缺少指给该作者的原单：" + key)
            if same_agent(author, self.bot):
                raise ValueError("主号不能代填业务行：" + key)
            if draft_navigation.navigation(spec):
                draft_navigation.validate_spec(spec)
            elif spec["kind"] == "approval" and not spec.get("empty"):
                # New approval results always need the native journey, including opaque share links.
                from approval_draft_check import check_delivery
                relative = self.plan["approval_receipts"][key]
                root = (self.root / "runs").resolve()
                proof = (root / relative).resolve(strict=True)
                if not proof.is_relative_to(root) or digest(proof.read_bytes()) != spec["approval_open"]["receipt_sha256"]:
                    raise ValueError("审批行与原单点验凭据不符：" + key)
                evidence = read(proof)
                checked = check_delivery(evidence)
                actual = evidence["delivery"]
                intent = {"view": "view_instance", "submit": "draft_review", "current_task": "handle_instance"}
                if (not checked["business_direct"] or not checked["delivery_verified"]
                        or checked["intent"] != intent.get(spec["approval_open"]["action"])
                        or actual["expected"]["object_id"] != spec["approval_id"] or actual["expected"]["href"] != spec["href"]
                        or actual["journey"]["row"].removeprefix("#").removeprefix("business-") != key):
                    raise ValueError("审批入口未从该行直达登记的单据：" + key)
            changed[key] = {"row": key, "author": author, "board": self.binding["official_url"],
                            "base": self.release, "content": fingerprint(row)}
        return changed

    @staticmethod
    def _validate_remote_proof(proof, expected_author, board_bot, *, allow_board_bot=False):
        if (not isinstance(proof, dict) or proof.get("verified") is not True
                or not re.fullmatch(r"om_[A-Za-z0-9]+", str(proof.get("remote_mid") or ""))
                or not re.fullmatch(r"cli_[A-Za-z0-9]+", str(proof.get("sender_app_id") or ""))
                or not re.fullmatch(r"[0-9a-f]{64}", str(proof.get("payload_sha256") or ""))):
            raise ValueError("远端签收凭据格式无效")
        if not same_agent(proof.get("author"), expected_author):
            raise ValueError("远端签收凭据作者与原行作者不符")
        if not allow_board_bot and same_agent(proof.get("author"), board_bot):
            raise ValueError("主号不能通过远端通道代签业务行")

    def receipts(self, changes, phase, *, sign=None, delivery=None, remote_proof=None):
        if sign is not None and sign not in changes:
            raise ValueError("签回行未在本次原工作台变更中：" + sign)
        for key, change in changes.items():
            record = {**change, "phase": phase}
            if delivery:
                record.update(delivery)
            path = self.root / "runs" / "row-signoffs" / (fingerprint(record) + ".json")
            legacy_path, legacy_record = path, record
            if phase == "原稿":
                # Unrelated rows can be published while this writer is preparing a change.
                # Bind the submission to the predecessor of this row, keeping its signing release for audit.
                record = {k: v for k, v in record.items() if k != "base"}
                record["previous_content"] = fingerprint(self.original.get(key))
                path = path.with_name(fingerprint(record) + ".json")
            is_drop = change.get("action") == "drop"
            if sign is None:
                if path.is_file():
                    stored = read(path)
                    if phase == "原稿":
                        if not stored.pop("base", None):
                            raise ValueError("原稿缺签回时的发布编号：" + key)
                    stored_remote = stored.pop("remote_proof", None)
                    if stored_remote is not None:
                        self._validate_remote_proof(stored_remote, change["author"], self.bot, allow_board_bot=is_drop)
                    if stored == record:
                        continue
                if phase == "原稿" and legacy_path.is_file() and read(legacy_path) == legacy_record:
                    continue
                raise ValueError(f"{key} 缺少 {change['author']} 的{phase}签回")
            elif key == sign:
                if remote_proof is not None:
                    self._validate_remote_proof(remote_proof, change["author"], self.bot, allow_board_bot=is_drop)
                else:
                    session = os.environ.get("FEISHU_BRIDGE_SESSION")
                    allowed = same_agent(session, change["author"]) or (is_drop and phase == "双端" and same_agent(session, self.bot))
                    if not allowed or (not is_drop and same_agent(session, self.bot)):
                        raise ValueError("须由原行登记作者在自己的桥会话签回：" + key)
                with injection_lock(self.root, "row-signoff", key):
                    if read(self.root / "online-target.json")["accepted_release"] != self.binding["accepted_release"]:
                        raise ValueError("原工作台已发布新版本，请从当前版本重读本行")
                    if path.exists():
                        stored = read(path)
                        if phase == "原稿" and not stored.pop("base", None):
                            raise ValueError("原稿缺签回时的发布编号：" + key)
                        stored_remote = stored.pop("remote_proof", None)
                        if stored_remote is not None:
                            self._validate_remote_proof(stored_remote, change["author"], self.bot, allow_board_bot=is_drop)
                        if stored != record:
                            raise ValueError("原签回记录与本行不符：" + key)
                        continue
                    to_write = dict(record)
                    if phase == "原稿":
                        to_write["base"] = self.release
                    if remote_proof is not None:
                        to_write["remote_proof"] = dict(remote_proof)
                    atomic_write_json(path, to_write)

    def released(self, release, version, *, sign=None, require_local=True, remote_proof=None):
        if not re.fullmatch(r"[0-9]+", release):
            raise ValueError("须提供实际线上发布编号")
        page = self.package(version)
        validate_html(page, self.plan)
        mobile = self.root / "mobile" / version
        receipt = read(mobile.with_suffix(".receipt.json"))
        # Online-first verification: online deployed bytes are the primary truth across TB26/TX26.
        evidence = Path(__file__).resolve().parents[1] / self.binding["private_evidence_relative_to_link16"]
        live = read(evidence / f"private-live-{release}-all-files.json")
        url = self.binding["official_url"]
        prefix = urlsplit(url).path.rstrip("/") + "/"
        index = (mobile / "index.html").read_bytes()
        deployed = index.replace(b"<head>", ('<head><base href="' + prefix + '">').encode(), 1)
        if (live["app_id"] != self.binding["app_id"] or live["url"] != url or live["release_id"] != release
                or live["version"] != version or live["html"]["status"] != 200 or live["html"]["sha256"] != digest(deployed)):
            raise ValueError("原在线工作台回读未命中本次发布的首页")
        if require_local:
            if not self.desktop or not self.desktop.is_file():
                raise ValueError("本地原工作台镜像缺失")
            local_bytes = self.desktop.read_bytes()
            local_page = BeautifulSoup(local_bytes, "html.parser")
            validate_html(local_page, self.plan)
            if (digest(local_bytes) != receipt["source_sha256"] or rows(page) != rows(local_page)
                    or Path(page.select_one("code[data-workbench-path]").get_text()).resolve() != self.desktop.resolve()):
                raise ValueError("本地原工作台与同版手机包不一致")
        changes = self.changes(page, only=sign)
        self.receipts(changes, "原稿")
        if sign is not None and sign not in changes:
            raise ValueError("签回行未在本次原工作台变更中：" + sign)
        released_rows = rows(page)
        for key, change in changes.items():
            delivery = {"release": release, "version": version, "desktop": receipt["source_sha256"],
                        "online": live["html"]["sha256"]}
            if change.get("action") in {"close", "drop"}:
                # Online bytes, validate_lifecycle (#business removal + #closed landing) and author 原稿 receipt
                # are already verified above; do not block release acceptance on a second post-release round-trip.
                if sign is not None:
                    self.receipts({key: change}, "双端", sign=sign, delivery=delivery, remote_proof=remote_proof)
                continue
            spec = released_rows[key][0]
            if draft_navigation.navigation(spec):
                from feishu_bridge import load_owner_record
                owner = load_owner_record(change["author"])
                viewer = owner.get("open_id") if not owner.get("provisional") else None
                path = self.root / "runs" / "draft-navigation" / release / (key + ".json")
                if not path.is_file():
                    raise ValueError("该行尚缺草稿箱双端实点回执：" + key)
                raw = path.read_bytes()
                rendered_at = draft_navigation.timestamp(page.select_one("aside time")["datetime"])
                draft_navigation.check_observations(json.loads(raw), spec, release, version, viewer, self.desktop, url,
                                                    rendered_at)
                delivery["draft_navigation_sha256"] = digest(raw)
            self.receipts({key: change}, "双端", sign=sign, delivery=delivery, remote_proof=remote_proof)
        return list(changes)


def check_candidate(page, plan, *, sign=None):
    board = Board(plan)
    changes = board.changes(page, only=sign)
    board.receipts(changes, "原稿", sign=sign)
    return list(changes)


def _registered_plan_author(plan, key, parent):
    items = plan.get("items") or []
    matched = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        aliases = item.get("aliases") or []
        if item_id in {key, parent} or key in aliases or parent in aliases:
            agent = str(item.get("agent") or "").strip()
            norm = normalize_agent(agent)
            if norm:
                matched[norm] = agent
    if len(matched) != 1:
        return None
    return next(iter(matched.values()))


def write_row(plan_path, patch, render_candidate, *, remote_proof=None):
    """Apply a single author's edit under the original publisher's existing serialization lock."""
    plan = read(plan_path)
    board = Board(plan)
    before, after = patch["before"], patch["after"]
    key = before["id"]
    if (set(patch) - {"before", "after", "approval_receipt"} or key != after["id"]
            or before["parent"] != after["parent"] or before["kind"] != after["kind"]):
        raise ValueError("只可原位更新同一业务行及其凭据")
    index = next((i for i, s in enumerate(plan["outcomes"]) if s["id"] == key), None)
    original = board.original.get(key)
    if original:
        original_author = original[1]["agent"]
    else:
        if index is None or plan["outcomes"][index].get("parent") != before["parent"]:
            raise ValueError("只有原行的业务作者可回填：" + key)
        original_author = _registered_plan_author(plan, key, before["parent"])
        if not original_author:
            raise ValueError("只有原行的业务作者可回填：" + key)
    if same_agent(original_author, board.bot):
        raise ValueError("主号不能代填业务行：" + key)
    if remote_proof is not None:
        Board._validate_remote_proof(remote_proof, original_author, board.bot)
    elif not same_agent(os.environ.get("FEISHU_BRIDGE_SESSION"), original_author):
        raise ValueError("只有原行的业务作者可回填：" + key)
    if index is None or plan["outcomes"][index] not in (before, after):
        raise ValueError("该行在读取后已变化，请重读后再签回：" + key)
    if (original is not None and original[0] == after == plan["outcomes"][index] and
            ("approval_receipt" not in patch or plan.get("approval_receipts", {}).get(key) == patch["approval_receipt"])):
        return
    plan["outcomes"][index] = after
    if "approval_receipt" in patch:
        if after["kind"] != "approval":
            raise ValueError("仅审批行可绑定原生点验凭据")
        plan.setdefault("approval_receipts", {})[key] = patch["approval_receipt"]
    page = BeautifulSoup(render_candidate(plan), "html.parser")
    validate_html(page, plan)
    changes = board.changes(page, only=key)
    board.receipts(changes, "原稿", sign=key, remote_proof=remote_proof)
    atomic_write_json(plan_path, plan)


def close_row(plan_path, request, render_candidate, *, remote_proof=None):
    """Author-protected close: remove row from #business and land verified node in #closed timeline."""
    plan = read(plan_path)
    board = Board(plan)
    key = request.get("id") or request.get("row")
    if not isinstance(key, str) or not key:
        raise ValueError("闭环请求缺少行编号（id/row）")
    original = board.original.get(key)
    if not original:
        raise ValueError("原工作台不存在待闭环的业务行：" + key)
    original_spec, original_sig = original
    original_author = original_sig["agent"]
    if same_agent(original_author, board.bot):
        raise ValueError("主号不能代闭环业务行：" + key)
    if remote_proof is not None:
        Board._validate_remote_proof(remote_proof, original_author, board.bot)
    elif not same_agent(os.environ.get("FEISHU_BRIDGE_SESSION"), original_author):
        raise ValueError("只有原行登记作者可闭环该业务行：" + key)

    index = next((i for i, s in enumerate(plan["outcomes"]) if s["id"] == key), None)
    existing_closed = next((c for c in (plan.get("closed_outcomes") or []) if c.get("id") == key), None)
    if index is None and existing_closed is None:
        raise ValueError("该行在当前计划中已不存在，请重读后再闭环：" + key)

    spec_before = plan["outcomes"][index] if index is not None else original_spec
    closed_entry = {
        "id": key,
        "parent": original_spec["parent"],
        "name": spec_before.get("name") or original_spec.get("name") or key,
        "author": original_author,
        "closed_at": request.get("closed_at") or datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
        "deliverable": request.get("deliverable"),
        "counterparty": request.get("counterparty"),
        "timeline_node": request.get("timeline_node"),
    }
    if spec_before.get("recipient"):
        closed_entry["recipient"] = spec_before["recipient"]
    validate_closed_entry(closed_entry)

    if index is not None:
        plan["outcomes"] = [s for s in plan["outcomes"] if s["id"] != key]
    closed_list = [c for c in (plan.get("closed_outcomes") or []) if c.get("id") != key]
    closed_list.append(closed_entry)
    plan["closed_outcomes"] = closed_list

    page = BeautifulSoup(render_candidate(plan), "html.parser")
    validate_html(page, plan)
    changes = board.changes(page, only=key)
    board.receipts(changes, "原稿", sign=key, remote_proof=remote_proof)
    atomic_write_json(plan_path, plan)
    return closed_entry


def drop_row(plan_path, request, render_candidate, *, verify_owner_message=None):
    """Owner-directive-protected drop: remove mistaken row from #business without adding to #closed timeline."""
    plan = read(plan_path)
    board = Board(plan)
    key = request.get("id") or request.get("row")
    if not isinstance(key, str) or not key:
        raise ValueError("作废请求缺少行编号（id/row）")
    original = board.original.get(key)
    if not original:
        raise ValueError("原工作台不存在待作废的业务行：" + key)
    original_spec, _ = original
    actor = request.get("dropped_by") or os.environ.get("FEISHU_BRIDGE_SESSION") or ""
    if not actor or not same_agent(os.environ.get("FEISHU_BRIDGE_SESSION"), actor):
        raise ValueError("作废剔除须由当前登记桥会话执行：" + key)
    mid = request.get("owner_directive_mid")
    if not isinstance(mid, str) or not re.fullmatch(r"om_[A-Za-z0-9]+", mid):
        raise ValueError("作废剔除项缺少主人明确指令原消息编号：" + key)
    if verify_owner_message is not None:
        verify_owner_message(board.bot, mid)

    index = next((i for i, s in enumerate(plan["outcomes"]) if s["id"] == key), None)
    existing_dropped = next((d for d in (plan.get("dropped_outcomes") or []) if d.get("id") == key), None)
    if index is None and existing_dropped is None:
        raise ValueError("该行在当前计划中已不存在，请重读后再作废：" + key)

    spec_before = plan["outcomes"][index] if index is not None else original_spec
    dropped_entry = {
        "id": key,
        "parent": original_spec["parent"],
        "name": spec_before.get("name") or original_spec.get("name") or key,
        "owner_directive_mid": mid,
        "reason": request.get("reason"),
        "dropped_by": actor,
        "dropped_at": request.get("dropped_at") or datetime.now(TZ_SHANGHAI).isoformat(timespec="seconds"),
    }
    if spec_before.get("recipient"):
        dropped_entry["recipient"] = spec_before["recipient"]
    validate_dropped_entry(dropped_entry)

    if index is not None:
        plan["outcomes"] = [s for s in plan["outcomes"] if s["id"] != key]
    dropped_list = [d for d in (plan.get("dropped_outcomes") or []) if d.get("id") != key]
    dropped_list.append(dropped_entry)
    plan["dropped_outcomes"] = dropped_list

    page = BeautifulSoup(render_candidate(plan), "html.parser")
    validate_html(page, plan)
    changes = board.changes(page, only=key)
    board.receipts(changes, "原稿", sign=key)
    atomic_write_json(plan_path, plan)
    return dropped_entry


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["sign", "confirm", "verify"])
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--row")
    parser.add_argument("--html", type=Path)
    parser.add_argument("--release")
    parser.add_argument("--version")
    parser.add_argument("--online-only", action="store_true", help="仅按在线发布回读验签（跨机无本地镜像时使用）")
    args = parser.parse_args()
    plan = read(args.plan)
    plan = plan.get("business_round", plan)
    try:
        if args.action == "sign" and args.html and args.row:
            page = BeautifulSoup(args.html.read_bytes(), "html.parser")
            validate_html(page, plan)
            check_candidate(page, plan, sign=args.row)
        elif args.action in {"confirm", "verify"} and args.release and args.version and bool(args.row) == (args.action == "confirm"):
            frozen = release_plan(plan, args.version)
            Board(frozen, verifying_release=args.release).released(
                args.release, args.version, sign=args.row, require_local=not args.online_only
            )
        else:
            parser.error("sign 需要 --row 和 --html，confirm 需要 --row，双端回读需要 --release 和 --version")
    except (OSError, AttributeError, ValueError, KeyError, TypeError) as exc:
        parser.exit(1, f"工作台签回未通过：{exc}\n")
    print("工作台行签回检查通过")


if __name__ == "__main__":
    main()
