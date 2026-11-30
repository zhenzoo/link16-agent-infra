import hashlib
import json
import sys
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import purchase_terms as terms
from proactive_business import checked_draft_source, draft_markup


@pytest.fixture
def bag(tmp_path):
    url = "https://example.test/docx/prd"
    title = "PRD-210 · 四轮运动大包"
    rule = dict(prd_url=url, prd_title=title, bottom_mesh=True, offers=[["四轮运动大包", 2400, "个", 1600]])
    media = []
    assets = []
    for n, name in enumerate(["设备收纳", "通风排水", "底部网面静图", "底部网面动图", "推行"]):
        animated = n != 2
        path = tmp_path / (str(n) + (".gif" if animated else ".png"))
        source = Image.new("RGB", (8, 8), (n * 40, 0, 0))
        if animated:
            source.save(path, save_all=True, append_images=[Image.new("RGB", source.size, "white")], duration=100)
        else:
            source.save(path)
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        media.append(dict(title=name, function=name, path=str(path), sha256=sha, url=url+"#block"+str(n)))
        assets.append(dict(token="tok"+str(n), sha256=sha, path=path.name))
    def link(i):
        return "[" + media[i]["title"] + "](" + media[i]["url"] + ")"
    rows = [["功能", "简要规格"], ["设备收纳", "≤1,300 mm · " + link(0)],
            ["通风排水底板", "筒底透气网 · " + "、".join(link(i) for i in (1, 2, 3))], ["推行", link(4)]]
    offers = [terms.FIELDS, ["四轮运动大包", "2,400 个", "¥1,600"]]
    def table(matrix):
        return "\n".join("| " + " | ".join(r) + " |" for r in [matrix[0], ["---"] * len(matrix[0]), *matrix[1:]])
    def native(matrix):
        keys = ["c"+str(i) for i in range(len(matrix[0]))]
        return dict(tag="table", columns=[dict(name=k, display_name=h) for k, h in zip(keys, matrix[0])],
                    rows=[dict(zip(keys, r)) for r in matrix[1:]])
    source = "请参阅 **[" + title + "](" + url + ")**。\n\n" + table(rows) + "\n\n" + table(offers)
    previous = dict(to="采购甲", inline_gifs=[media[i] for i in (0, 1, 4)], native_tables=[native(rows)])
    draft = dict(to=previous["to"], text=source, native_tables=[native(rows), native(offers)], inline_media=media)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(dict(title=title, url=url, revision=63, missing=[],
                                        resources={"images":{"assets":assets}})), "utf8")
    (tmp_path/"content.html").write_text("<table><tr><td>通风排水底板</td><td>三脚架筒底网面" +
        "".join(f'<img id="block{i}" src="tok{i}">' for i in range(5)) + "</td></tr></table>", "utf8")
    return draft, rule, previous, manifest


def test_bound_media_and_finance(bag):
    draft, rule, old, manifest = bag
    media = terms.validate_draft(draft, rule, old)
    terms.check_prd(manifest, rule, media, old)
    visuals = [dict(href=m["url"], sha256=m["sha256"], label=m["title"], suffix=Path(m["path"]).suffix,
                    url=m["sha256"]+Path(m["path"]).suffix) for m in media]
    quote = BeautifulSoup("<blockquote>"+draft_markup(draft["text"], visuals)+"</blockquote>", "html.parser").blockquote
    quote["data-draft-source"] = draft["text"]
    assert checked_draft_source(quote, list(reversed(visuals))) == draft["text"]


def test_prd_title_must_match_registration_in_full(bag):
    draft, rule, old, manifest = bag
    data = json.loads(manifest.read_bytes())
    for title in ("PRD-210 · TC101S 四轮运动大包", rule["prd_title"] + "（旧稿）"):
        manifest.write_text(json.dumps(dict(data, title=title)), "utf8")
        with pytest.raises(ValueError, match="PRD 回读"):
            terms.check_prd(manifest, rule, draft["inline_media"], old)


def test_web_mget_requires_native_bold_destination_and_complete_table():
    url = "https://example.test/docx/p"
    name = "PRD-114 配件"
    label = f"[{name}]({url}#a)"
    text = f"请阅读 **{label}**，再核 **数量**。"
    table = dict(tag="table", columns=[dict(name="q", display_name="数量")], rows=[{"q":"500 套"}])
    card = dict(header={"title":{"content":"寻源"}}, body={"elements":[dict(tag="markdown", content=text), table]})
    link = dict(content=name, url={"url":url+"#a"}, textStyle={"attributes":["bold"]})
    cells = dict(columns=[dict(name="q", displayName="数量")], rows=[{"q":{"data":"500 套"}}])
    elements = [dict(tag="markdown", property={"elements":[dict(tag="link", property=link)]}),
                dict(tag="table", property=cells)]
    native = {"body":{"property":{"elements":elements}}}
    rule = dict(prd_title=name, prd_url=url)
    compact = terms.readback_text(card).replace("**"+label+"**", label)
    terms.check_web_source(card, native, compact, rule)
    with pytest.raises(ValueError):
        terms.check_web_source(card, native, compact.replace("**数量**", "数量"), rule)
    link["url"]["url"] = url + "#elsewhere"
    with pytest.raises(ValueError):
        terms.check_web_source(card, native, compact, rule)
    link["url"]["url"] = url + "#a"
    link["textStyle"]["attributes"] = []
    with pytest.raises(ValueError):
        terms.check_web_source(card, native, compact, rule)
    link["textStyle"]["attributes"] = ["bold"]
    cells["rows"][0]["q"]["data"] = "50 套"
    with pytest.raises(ValueError):
        terms.check_web_source(card, native, compact, rule)


def test_web_table_matches_ordered_rich_text_and_link_targets():
    first = "https://example.test/prd#still"
    second = "https://example.test/prd#motion"
    spec = f"排水网 · [底网]({first})、[底网]({second})"
    table = dict(tag="table", columns=[dict(name="spec", display_name="规格", data_type="lark_md")], rows=[{"spec": spec}])
    card = dict(header={"title": {"content": "采购"}}, body={"elements": [table]})
    content = terms.readback_text(card)
    def plain(text):
        return dict(tag="plain_text", property={"content": text})
    def link(href):
        return dict(tag="link", property={"content": "底网", "url": {"url": href}})

    runs = [plain("排水"), plain("网 · "), link(first), plain("、"), link(second)]
    props = {"elements": runs}
    value = dict(tag="markdown", property=props)
    native_table = dict(columns=[dict(name="spec", displayName="规格", dataType="lark_md")], rows=[{"spec": {"data": value}}])
    native = {"body": {"property": {"elements": [dict(tag="table", property=native_table)]}}}
    terms.check_web_source(card, native, content, {})
    for incorrect in (
        [plain("排冰"), *runs[1:]],
        [*runs[:2], link(first + "-wrong"), *runs[3:]],
        [*runs[:2], runs[4], runs[3], runs[2]],
        [*runs[:2], plain("底网"), runs[3], runs[4]],
        [*runs, dict(tag="unknown", property={"content": ""})],
    ):
        props["elements"] = incorrect
        with pytest.raises(ValueError, match="单元格"):
            terms.check_web_source(card, native, content, {})
    native_table["rows"][0]["spec"]["data"] = spec
    with pytest.raises(ValueError, match="单元格"):
        terms.check_web_source(card, native, content, {})

    # Same visible text, label and URL, attached to the wrong occurrence.
    props["elements"] = [plain("底网"), link(first)]
    assert not terms.web_cell_matches(value, f"[底网]({first})底网", "lark_md")


def test_native_source_binds_displayed_picture_to_the_signed_image_key():
    picture = dict(tag="img", img_key="img_signed", alt={"content": "底网"})
    card = dict(header={"title": {"content": "采购"}}, body={"elements": [picture]})
    props = {"imageID": "slot", "alt": {"property": {"content": "底网"}}}
    raw = {"body": {"property": {"elements": [dict(tag="img", property=props)]}}}
    content = terms.readback_text(card)
    images = {"slot": {"origin_key": "img_signed"}}
    terms.check_web_source(card, raw, content, {}, images)
    for bad_images in ({}, {"slot": {"origin_key": "img_other"}}):
        with pytest.raises(ValueError, match="图片"):
            terms.check_web_source(card, raw, content, {}, bad_images)
    props["alt"]["property"]["content"] = "侧面"
    with pytest.raises(ValueError, match="图片"):
        terms.check_web_source(card, raw, content, {}, images)


@pytest.mark.parametrize("before,after", [
    ("¥1,600","¥1,608"), ("¥1,600","¥1,500"), ("2,400 个","2400"), ("≤1,300 mm","≤1,000 mm"),
    ("预计年销量","预计年产量"), ("最大可接受成本","零售价"), ("**[PRD-210","[PRD-210"),
    ("请参阅 ",""), ("PRD-210","PRD-999"), ("四轮运动大包","运动收纳大包"),
])
def test_current_terms_reject_changed_facts(bag, before, after):
    draft, rule, old, _ = bag
    with pytest.raises(ValueError):
        terms.check_body(draft["text"].replace(before, after), rule, old)


def test_fail_closed_on_media_and_different_native_links(bag):
    draft, rule, old, manifest = bag
    with pytest.raises(ValueError, match="独立 GIF"):
        terms.validate_draft(dict(draft, inline_media=old["inline_gifs"]), rule, old)
    original = manifest.with_name("content.html").read_text("utf8")
    manifest.with_name("content.html").write_text(original.replace('src="tok2"', 'src="tok1"'), "utf8")
    with pytest.raises(ValueError, match="图块"):
        terms.check_prd(manifest, rule, draft["inline_media"], old)
    row = draft["native_tables"][0]["rows"][0]
    row["c1"] = row["c1"].replace("#block0", "#wrong")
    with pytest.raises(ValueError, match="链接"):
        terms.validate_draft(draft, rule, old)


def test_historical_publication_binds_receipt_and_bytes(tmp_path, monkeypatch):
    import proactive_contacts
    from proactive_outcomes import check_authored_drafts
    monkeypatch.setattr(proactive_contacts, "PRIVATE", tmp_path)
    folder = tmp_path / "main"
    runs = folder / "runs"
    runs.mkdir(parents=True)
    who, parent, mid = "采购甲", "purchase", "om_signed"
    previous = dict(to=who, text="旧批已经签收")
    blob = json.dumps({"drafts":[previous]}).encode()
    (runs/"signed.json").write_bytes(blob)
    (runs/"live.json").write_text(json.dumps({"drafts":[dict(to=who, text="新版正在编辑")]}), "utf8")
    rule = dict(version=terms.CURRENT, business=parent, author="author", signed_receipt=mid,
                recipients={who:{"attachment_hashes":[]}}, baseline="runs/signed.json", baseline_sha256=terms.digest(blob))
    (folder/"purchase-terms.json").write_text(json.dumps(rule), "utf8")
    receipt = dict(agent="author", source=mid, results=[dict(recipient=who, text=previous["text"])])
    plan = dict(dispatch_bot="main", draft_sources={parent:"runs/live.json"}, receipts={parent:receipt},
                outcomes=[dict(parent=parent, recipient=who, text_sha256=terms.digest(previous["text"].encode()))])
    check_authored_drafts(plan)
    receipt["results"][0]["text"] += "替换原文"
    with pytest.raises(ValueError, match="签收稿"):
        check_authored_drafts(plan)
    receipt["results"][0]["text"] = previous["text"]
    (runs/"signed.json").write_bytes(blob + b" ")
    with pytest.raises(ValueError, match="指纹"):
        check_authored_drafts(plan)


def test_review_identity_cannot_be_reused_as_delivery_or_for_other_text(tmp_path, monkeypatch):
    import proactive_contacts
    from proactive_outcomes import check_review_receipts
    monkeypatch.setattr(proactive_contacts, "PRIVATE", tmp_path)
    folder = tmp_path / "main"
    (folder/"runs").mkdir(parents=True)
    rule = dict(version=terms.CURRENT, business="purchase", author="author", signed_receipt="om_signed")
    (folder/"purchase-terms.json").write_text(json.dumps(rule), "utf8")
    row = dict(id="bag", parent="purchase", recipient="采购甲", text_sha256="a"*64,
               review_message=dict(reviewer="审核乙", mid="om_review", url="https://example.test/chat", source_mid="om_card"))
    proof = dict(profile="main", recipient="采购甲", delivered_to="审核乙", verified=True, stage="review",
                 msg_type="interactive", message_id="om_review", message_app_link="https://example.test/chat",
                 source_mid="om_card", draft_sha256="a"*64)
    plan = dict(dispatch_bot="main", outcomes=[row], review_receipts={"bag":"runs/review.json"})
    path = folder/"runs/review.json"
    path.write_text(json.dumps(proof), "utf8")
    check_review_receipts(plan)
    for field, value in (("delivered_to","采购甲"), ("stage","delivery"), ("draft_sha256","b"*64)):
        path.write_text(json.dumps(dict(proof, **{field:value})), "utf8")
        with pytest.raises(ValueError):
            check_review_receipts(plan)
