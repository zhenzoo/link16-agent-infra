"""Executable rules for registered workbench deliverables and human-facing drafts."""
import argparse
import json
import re
from text_lint import prose_findings
from pathlib import Path
from urllib.parse import unquote, urlsplit


def check_reference_request(body, policy):
    """Check that the colleague is asked to supply the named original artifact."""
    originals = policy.get("artifact_names")
    if not isinstance(originals, list) or not originals or not all(isinstance(n, str) and n.strip() for n in originals):
        raise ValueError("索件消息须登记对方能提供的具体原件")
    if policy.get("comparison") is not True and re.search(r"(?im)<table\b|^\s*\|? *:?-{3,}:? *\|", body):
        raise ValueError("这条索件消息没有比较项，请用自然句或列表")
    artifact = ("(?:" + "|".join(map(re.escape, originals)) + ")"
                + r"(?!(?:的)?(?:号|编号|截图|摘要|字段名|填写说明|文字说明))")
    verb = r"(?:转发|转给|发给|提供|分享|发来|转来|发|转)"
    ask = r"(?:请|麻烦|方便|劳烦|能否|能不能|可否|可以|能请|帮忙|帮我)"
    for clause in re.split(r"[，,。；;？?!！\n]", body):
        if re.search(r"不用|无需|不要|不必|不方便|别发|别转|如何|怎么(?:转|发)|(?:转发|发|转|提供|分享)过", clause):
            continue
        if (re.search(ask + r".{0,12}?" + verb + r".{0,20}?" + artifact, clause)
                or re.search(r"(?:把|将).{0,18}?" + artifact + r".{0,8}?" + verb + r"(?:我|给我|一份|过来|一下|来)", clause)
                or re.search(r"^(?:也)?(?:转给我|发给我|给我发|给我转|转一份|发一份).{0,18}?" + artifact, clause)
                or re.search(artifact + r".{0,6}?" + ask + r".{0,5}?" + verb + r"(?:我|给我|一份|过来|一下|来)", clause)):
            return
    raise ValueError("请明确让对方转发或提供可用于办理的原件：" + "、".join(originals))


def check_message(body, policy, recipient=None, *, business=None, receipt=None):
    if not isinstance(body, str) or not body.strip():
        raise ValueError("消息正文为空")
    if not policy:
        return
    form = policy["kind"]
    if form not in {"procurement", "procurement_full", "reference_request"}:
        raise ValueError("未登记的消息类别")
    if form == "procurement_full" and not policy.get("directory"):
        raise ValueError("正式采购全文缺少通讯录核名回执")
    if policy.get("directory"):
        from proactive_contacts import check_names
        person = check_names(policy["directory"], recipient or "", body)
    else:
        person = None
    lines = body.strip().splitlines()
    greeting = lines[0].strip().rstrip("，,：:！!。")
    if form == "reference_request":
        if policy.get("recipient", recipient) != recipient:
            raise ValueError("索件规则与拟收件人不符")
        check_reference_request(body, policy)
    elif form == "procurement_full":
        from purchase_terms import message_policy
        policy = message_policy(body, policy, recipient, business, receipt)
        salutation = policy["salutation"]
        if not re.match(re.escape(salutation) + r"(?:你好|您好)?(?:[，,：:！!。]|$)", lines[0].strip()):
            raise ValueError("采购全文开头与已登记的称呼不符")
    else:
        salutation = policy["salutation"]
        if greeting not in (salutation, salutation + "你好"):
            raise ValueError("采购草稿第一行单列约定称呼")
        points = [line.strip() for line in lines[1:] if line.strip()]
        if not 2 <= len(points) <= 6:
            raise ValueError("采购草稿须分成 2–6 行信息点")
        measured = [re.sub(r"https://[^\s]+", "〔链接〕", line) for line in points]
        if max(map(len, measured)) > 52 or sum(map(len, measured)) > 160:
            raise ValueError("采购草稿每行最多 52 字，信息点合计最多 160 字")
    normalized = re.sub(r"[ \t]+", "", body)
    for pattern in policy.get("required_patterns", []):
        if not re.search(pattern, normalized):
            raise ValueError("草稿缺少原单要求核对的信息" if form == "reference_request" else "草稿中的数量、日期或指标与原单不符")
    for pattern in policy.get("forbidden_patterns", []):
        if re.search(pattern, normalized):
            raise ValueError("草稿含本单要求留给经办人的细节" if form == "reference_request" else "草稿包含其他业务的数量或指标")
    for alternatives in policy.get("required", []):
        if not any(term in body for term in alternatives):
            raise ValueError("草稿缺原单信息点：" + " / ".join(alternatives))
    return person


def check_outgoing(bot, recipient, body, business=None, *, chat_id=None, policy_file=None):
    """Route human sends/replies by the registered business and recipient."""
    check_message(body, None)
    from user_text import require_text
    require_text(body)
    if policy_file:
        policy = json.loads(Path(policy_file).read_text("utf-8-sig"))
        if not isinstance(policy, dict) or policy.get("kind") != "reference_request":
            raise ValueError("请使用本单 reference_request 索件规则")
        check_message(body, policy, recipient)
    state = Path(__file__).resolve().parent / "_state" / "proactive"
    matched = False
    for path in state.glob("*/morning-business.json"):
        plan = json.loads(path.read_text("utf-8-sig"))
        for key, targets in plan.get("message_policies", {}).items():
            policy = targets.get(recipient)
            if not policy or bot not in (path.parent.name, policy.get("author")):
                continue
            if business and key != business:
                continue
            if not business and not any(tag in body for tag in policy.get("subjects", [])):
                continue
            person = check_message(body, policy, recipient, business=key)
            if chat_id is not None and person:
                from proactive_contacts import lookup
                ids = {recipient: person["open_id"]} if bot == policy["directory"]["profile"] else {}
                if not chat_id or lookup(bot, [recipient], {}, ids)[recipient]["dm"] != chat_id:
                    raise ValueError("发送应用通讯录中的实际私聊与收件人不符：" + recipient)
            matched = True
    if business and not matched:
        raise ValueError("指定业务与收件人没有已登记的消息规则")




def artifact_links(pair):
    local, online = urlsplit(pair["local"]), urlsplit(pair["online"])
    path = unquote(local.path)
    if (local.scheme or local.netloc or path.startswith(("/", "\\")) or "\\" in path
            or ":" in path or ".." in Path(path).parts or Path(path).suffix.lower() not in {".htm", ".html"}):
        raise ValueError("本地成品须指向工作台目录中的原 HTML")
    if online.scheme != "https" or not online.hostname or online.username or online.password:
        raise ValueError("线上成品须为登记的 HTTPS 演示")
    if pair.get("hosted_local"):
        mirror=urlsplit(pair["hosted_local"])
        prefix = online.path.rstrip("/")
        if (mirror.scheme != online.scheme or mirror.netloc!=online.netloc or mirror.query != online.query
                or not (mirror.path==prefix or mirror.path.startswith(prefix+"/"))
                or ".." in Path(unquote(mirror.path)).parts or not local.fragment or mirror.fragment != local.fragment):
            raise ValueError("本地稿的在线直达须打开同一登记应用及原章节")
    title = pair["title"].strip()
    if not title:
        raise ValueError("成品缺少名称")
    return [{"label": side + " · " + title, "url": pair[name]} for side, name in (("本地", "local"), ("在线", "online"))]


def check_pair_row(row, key, pair):
    expected = artifact_links(pair)
    result = row.select_one("td.outcomes")
    anchors = row.select("a[href]")
    if (result is None or len(anchors) != 2 or anchors != result.select(":scope > .result-links > a")
            or [a.get_text() for a in anchors] != [r["label"] for r in expected]
            or anchors[1]["href"] != pair["online"] or row.select(".attachments img,.attachments video")
            or row.select_one(".attachments") is None or row.select_one(".attachments").get_text(strip=True)):
        raise ValueError("成品行只展示本地、在线两个对应入口")
    path_id = "local-" + key
    visible = "".join(a.get_text() for a in anchors)
    document = row.find_parent("html")
    if document and document.has_attr("data-hosted-workbench") and pair.get("hosted_local"):
        if anchors[0]["href"]!=pair["hosted_local"] or anchors[0].has_attr("data-show-local-path"):
            raise ValueError("训练本地稿须直接打开可读的同版 HTML")
    elif anchors[0]["href"] == "#" + path_id:
        pointer = result.find("code", id=path_id)
        if not pointer or not Path(pointer.get_text()).as_posix().endswith("/" + unquote(urlsplit(pair["local"]).path)):
            raise ValueError("手机工作台缺少登记的本地原件路径")
        visible += pointer.get_text()
    elif anchors[0]["href"] != pair["local"] or anchors[0].has_attr("data-show-local-path"):
        raise ValueError("本地成品链接与登记原件不符")
    if result.get_text(strip=True) != visible:
        raise ValueError("成品结果只展示本地与在线原件")


def check_registered_board(html, plan):
    from bs4 import BeautifulSoup
    from user_text import require_text
    require_text(html, "html")
    page = BeautifulSoup(html, "html.parser")
    if "publication_batch" in plan or page.select_one("#business[data-publication-batch]"):
        from proactive_business_contract import validate_html
        validate_html(page, plan)
    if "outcomes" in plan or page.select_one("#workbench-outcomes"):
        from proactive_outcomes import validate
        return validate(page, plan)
    for key in set(plan.get("artifact_pairs", {})) | set(plan.get("message_policies", {})):
        rows = page.find_all("tr", attrs={"data-business-id": key})
        if len(rows) != 1:
            raise ValueError("成品缺少唯一的已登记业务行：" + key)
        if key in plan.get("artifact_pairs", {}):
            check_pair_row(rows[0], key, plan["artifact_pairs"][key])
        policies = plan.get("message_policies", {}).get(key, {})
        expected = {r["recipient"]: r["text"] for r in plan.get("receipts", {}).get(key, {}).get("results", []) if r["type"] == "draft_message"}
        if policies:
            actual = {}
            for draft in rows[0].select(".draft-message"):
                name = draft.summary.get_text().removeprefix("拟发给 ")
                if name not in policies or name in actual:
                    raise ValueError("草稿收件人未登记或重复")
                actual[name] = draft.blockquote.get_text()
                check_message(actual[name], policies[name], name, business=key, receipt=plan.get("receipts", {}).get(key))
            if actual != expected:
                raise ValueError("采购草稿与登记原文不符")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    message = commands.add_parser("message", help="Validate an outgoing business draft without sending")
    for name in ("bot", "recipient", "text-file"):
        message.add_argument("--" + name, required=True)
    message.add_argument("--business", help="本应用登记的业务 ID")
    message.add_argument("--policy-file", type=Path, help="原单的索件规则，可用于尚未上架的草稿")
    board = commands.add_parser("workbench", help="Check the rendered workbench against its private business register")
    board.add_argument("--plan", required=True, type=Path)
    board.add_argument("--html", required=True, type=Path)
    row = commands.add_parser("definition-row", help="按指定的示范表行点验列、层级和长度")
    for key in ("reference", "candidate"):
        row.add_argument("--" + key, required=True, type=Path)
        row.add_argument("--" + key + "-id", required=True)
    card = commands.add_parser("purchase-card", help="点验采购卡的规格、年销量、百元成本上限或已签历史原件")
    card.add_argument("--file", type=Path, required=True)
    card.add_argument("--bot", help="原单登记主号")
    for option in ("drafts", "media-manifest", "prd-manifest"):
        card.add_argument("--" + option, type=Path)
    build = commands.add_parser("purchase-build", help="从作者同版采购稿和回读凭据生成原生卡")
    for field in ("bot", "recipient"):
        build.add_argument("--" + field, required=True)
    for field in ("drafts", "media-manifest", "prd-manifest", "output"):
        build.add_argument("--" + field, type=Path, required=field in ("drafts", "output"))
    batch = commands.add_parser("batch", help="检查该批原作者成果是否齐件")
    batch.add_argument("--plan", type=Path, required=True)
    prose = commands.add_parser("prose", help="检查 SOP/TASTE 正文；逐处标行，写法建议不阻止交付")
    prose.add_argument("files", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "prose":
            failed = False
            for path in args.files:
                for level, line, message in prose_findings(path.read_text("utf-8-sig")):
                    print(f"{path}:{line} {level} {message}")
                    failed |= level == "error"
            return int(failed)
        if args.command == "definition-row":
            from proactive_styles import check_definition_card, check_definition_row
            reference = args.reference.read_text("utf-8-sig")
            candidate = args.candidate.read_text("utf-8-sig")
            if args.candidate.suffix.lower() == ".json":
                check_definition_card(reference, args.reference_id, json.loads(candidate), args.candidate_id)
            else:
                check_definition_row(reference, args.reference_id, candidate, args.candidate_id)
        elif args.command == "purchase-card":
            from purchase_terms import check_registered_card
            print(check_registered_card(json.loads(args.file.read_bytes()), args.bot, args.drafts,
                                        args.media_manifest, args.prd_manifest))
        elif args.command == "purchase-build":
            from purchase_terms import build_card
            sources = [d for d in json.loads(args.drafts.read_bytes())["drafts"] if d["to"] == args.recipient]
            if len(sources) != 1:
                raise ValueError("拟收件人须对应唯一作者原稿")
            card = build_card(args.bot, sources[0], media_manifest=args.media_manifest, prd_manifest=args.prd_manifest)
            from bridge_injection import atomic_write_json, injection_lock
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with injection_lock(args.output.parent, "purchase-card", args.output.name):
                if args.output.exists():
                    if json.loads(args.output.read_bytes()) != card:
                        raise ValueError("目标已含另一版本的原生卡，请使用本次批次的输出位置")
                else:
                    atomic_write_json(args.output, card)
        elif args.command == "batch":
            from proactive_business_contract import check_publication_batch
            plan = json.loads(args.plan.read_text("utf-8-sig"))
            if "publication_batch" not in plan:
                raise ValueError("未登记本批原派单清单 publication_batch")
            check_publication_batch(plan)
        elif args.command == "workbench":
            check_registered_board(args.html.read_text("utf-8-sig"), json.loads(args.plan.read_text("utf-8-sig")))
        else:
            if not (args.business or args.policy_file):
                raise ValueError("须指定登记业务或本单索件规则")
            check_outgoing(args.bot, args.recipient, Path(args.text_file).read_text("utf-8-sig"), args.business,
                           policy_file=args.policy_file)
    except (OSError, ValueError, KeyError, StopIteration) as error:
        parser.exit(1, str(error) + "\n")
    print("OK")


if __name__ == "__main__":
    raise SystemExit(main())
