"""Run the installed writing checker and the owning project's document contract."""
import argparse
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup
from user_text import problems


def visible(node):
    return re.sub(r"\s+", "", node.get_text(" ", strip=True))


def anchor(number):
    return "feature-" + number.replace(".", "-")


def heading_issues(source, fmt):
    if fmt == "text":
        return []
    from markdown_it import MarkdownIt
    html = MarkdownIt().render(source) if fmt == "markdown" else source
    headings = BeautifulSoup(html, "html.parser").select("h1,h2,h3,h4,h5,h6")
    previous = {}
    issues = []
    for heading in headings:
        match = re.match(r"^(\d+(?:\.\d+)+)(?:\s|[、　])", heading.get_text(" ", strip=True))
        if not match:
            continue
        parent, _, n = match[1].rpartition(".")
        key = heading.name, parent
        if key in previous and int(n) != previous[key] + 1:
            issues.append(f"{parent} 同级标题从 {previous[key]} 跳到 {n}")
        previous[key] = int(n)
    return issues


def numbered_rows(table):
    """One logical feature can span several physical table rows."""
    groups = []
    for tr in table.select("tr"):
        if tr.find_parent("table") is not table:
            continue
        cells = tr.find_all("td", recursive=False)
        if not cells:
            continue
        text = cells[0].get_text(" ", strip=True)
        match = re.fullmatch(r"(\d+\.\d+\.\d+)\s+(.+)", text, re.S)
        if match:
            groups.append((match[1], match[2].strip(), cells[0], []))
        if groups:
            groups[-1][3].append([visible(c) for c in cells])
    return groups


def local_checks(dom, spec, issues):
    rows, selectors = {}, []
    for group in spec["groups"]:
        section, table_id = group["chapter"], group["table"]
        tables = dom.select(f"#{section} table#{table_id}")
        if len(tables) != 1:
            issues.append(f"{section} 须唯一定位完整规格表 {table_id}")
            continue
        actual = numbered_rows(tables[0])
        expected = [(f'{group["prefix"]}.{i}', label) for i, label in enumerate(group["labels"], 1)]
        if [(n, name) for n, name, _, _ in actual] != expected:
            issues.append(f"{table_id} 同级编号、顺序或功能名称不符：" + "、".join(n+" "+name for n,name,_,_ in actual))
        for number, label, cell, data in actual:
            ident = anchor(number)
            if cell.get("id") != ident or len(dom.find_all(id=ident)) != 1:
                issues.append(number+" 行锚点缺失、重号或指向其他章")
            rows[number] = (label, data)
            selectors.append("#"+ident)
        for cell in dom.select("section[id^=chapter] table td:first-child"):
            if cell.find_parent("table") is not tables[0] and re.match(re.escape(group["prefix"])+r"\.\d+\s", cell.get_text(" ",strip=True)):
                issues.append(section+" 的同级编号出现在其他规格表：" + cell.get_text(" ",strip=True)[:32])
    for number in spec.get("extra", []):
        hits = dom.find_all(id=anchor(number))
        table = hits[0].find_parent("table") if len(hits)==1 else None
        for n, label, cell, data in numbered_rows(table) if table else ():
            if n == number and cell is hits[0]:
                rows[n] = (label, data)
        if number not in rows:
            issues.append("缺少对应正文 "+number)
    history = dom.select(spec["history"])
    if len(history) != 1:
        issues.append("缺少唯一的本轮变更记录")
    for number, terms in spec["changes"].items():
        row = rows.get(number)
        if not row:
            issues.append("缺少本版功能 "+number)
            continue
        body = "".join(v for r in row[1] for v in r)
        if any(re.sub(r"\s+", "", term) not in body for term in terms):
            issues.append(number+" 的原功能格缺少已确认定义")
        target = anchor(number)
        links = history[0].find_all("a", href="#"+target) if len(history)==1 else []
        if len(links)!=1 or visible(links[0]) != re.sub(r"\s+","",number+row[0]):
            issues.append(number+" 的可见变更记录与正文不符")
        if len(links)==1:
            note = links[0].find_parent("li")
            if not note or any(re.sub(r"\s+", "", term) not in visible(note) for term in spec.get("history_terms", {}).get(number, [])):
                issues.append(number+" 的变更记录缺少对应改动")
            selectors.append(spec["history"]+f' a[href="#{target}"]')
    prefixes = tuple("feature-"+g["prefix"].replace(".","-")+"-" for g in spec["groups"])
    for a in dom.select("a[href]"):
        target = urlsplit(a["href"])
        fragment = unquote(target.fragment)
        if target.netloc or (target.path and target.path != spec.get("filename")):
            continue
        if fragment in spec.get("retired_ids", []):
            issues.append("链接仍指向旧提案行 #"+fragment)
        if not fragment.startswith(prefixes):
            continue
        if len(dom.find_all(id=fragment)) != 1:
            issues.append("失效的正文引用 #"+fragment)
        number = re.match(r"\d+\.\d+\.\d+", a.get_text(" ",strip=True))
        if number and anchor(number[0]) != fragment:
            issues.append("链接文字与正文编号不符 #"+fragment)
        if number and number[0] in rows:
            caption = a.get_text(" ", strip=True)[number.end():].strip()
            if any(caption == other[0] for n, other in rows.items() if n != number[0] and other[0] != rows[number[0]][0]):
                issues.append("重编号后链接仍显示其他功能名称 #"+fragment)
    for retired in spec.get("retired", []):
        if dom.find(id=anchor(retired)) or dom.find("a",href="#"+anchor(retired)):
            issues.append("已撤销编号仍有锚点或引用 "+retired)
    return rows, selectors


def rendered_checks(path, spec, rows, selectors, issues):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as api:
        browser = api.chromium.launch()
        page = browser.new_page()
        page.route(re.compile(r"^https?://"), lambda route: route.abort())
        page.goto(path.resolve().as_uri(), wait_until="domcontentloaded")
        rendered, _ = local_checks(BeautifulSoup(page.content(), "html.parser"), spec, issues)
        if rendered != rows:
            issues.append("浏览器实际渲染的表格与源文件不同")
        for selector in selectors:
            node = page.locator(selector)
            if node.count() != 1 or not node.is_visible() or not node.inner_text().strip():
                issues.append("浏览器中不可见或不唯一 "+selector)
        browser.close()


def local_sheet_checks(dom, spec, issues):
    meta_spec = spec.get("metadata")
    if isinstance(meta_spec, dict):
        meta_node = dom.select_one("script#document-metadata")
        if meta_node is None:
            issues.append("缺少 script#document-metadata 文档元数据")
        else:
            try:
                meta = json.loads(meta_node.get_text())
            except ValueError:
                issues.append("script#document-metadata JSON 解析失败")
                meta = {}
            expected_id = meta_spec.get("doc_id")
            if expected_id and meta.get("doc_id") != expected_id:
                issues.append(f"document-metadata doc_id 不符：期望 {expected_id}，实为 {meta.get('doc_id')}")
            if meta_spec.get("require_url") and not str(meta.get("url") or "").strip():
                issues.append("document-metadata 缺少在线入口 url")
    tables_summary = {}
    for sheet in spec.get("sheets", []):
        panel_sel = sheet["panel"]
        table_sel = sheet["table"]
        panels = dom.select(panel_sel)
        if len(panels) != 1:
            issues.append(f"缺少唯一分表容器 {panel_sel}")
            continue
        tables = panels[0].select(table_sel)
        if len(tables) != 1:
            issues.append(f"{panel_sel} 内缺少唯一数据表 {table_sel}")
            continue
        table = tables[0]
        trs = [tr for tr in table.find_all("tr") if tr.find_parent("table") is table]
        min_rows = int(sheet.get("min_rows") or 1)
        if len(trs) < min_rows:
            issues.append(f"{table_sel} 行数异常（实有 {len(trs)} 行，至少应有 {min_rows} 行）")
        headers = [visible(c) for c in trs[0].find_all(["th", "td"], recursive=False)] if trs else []
        for idx, expected_hdr in enumerate(sheet.get("required_headers", [])):
            exp_norm = re.sub(r"\s+", "", expected_hdr)
            if idx >= len(headers) or exp_norm not in headers[idx]:
                issues.append(f"{table_sel} 第 {idx + 1} 列表头缺少「{expected_hdr}」")
        for req_id in sheet.get("required_ids", []):
            if len(dom.find_all(id=req_id)) != 1:
                issues.append(f"{table_sel} 缺少唯一锚点 #{req_id}")
        tables_summary[table_sel] = (len(trs), headers)
    for nav_sel in spec.get("anchor_containers", []):
        for container in dom.select(nav_sel):
            for a in container.select("a[href^='#']"):
                frag = unquote(urlsplit(a["href"]).fragment)
                if not frag:
                    continue
                if len(dom.find_all(id=frag)) != 1:
                    issues.append(f"{nav_sel} 内部锚点失效或重号 #{frag}")
    return tables_summary


def rendered_sheet_checks(path, spec, summary, issues):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as api:
        browser = api.chromium.launch()
        page = browser.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.route(re.compile(r"^https?://"), lambda route: route.abort())
        page.goto(path.resolve().as_uri(), wait_until="domcontentloaded")
        rendered_summary = local_sheet_checks(BeautifulSoup(page.content(), "html.parser"), spec, issues)
        if rendered_summary != summary:
            issues.append("浏览器实际渲染的分表结构与源文件不同")
        for sheet in spec.get("sheets", []):
            tab_sel = sheet.get("tab_selector")
            if tab_sel:
                tab = page.locator(tab_sel)
                if tab.count() != 1:
                    issues.append(f"浏览器中未找到唯一切页按钮 {tab_sel}")
                    continue
                tab.click()
            node = page.locator(f"{sheet['panel']} {sheet['table']}")
            if node.count() != 1 or not node.is_visible() or not node.inner_text().strip():
                issues.append(f"浏览器中分表不可见或为空 {sheet['panel']} {sheet['table']}")
        if page_errors:
            issues.append(f"浏览器渲染存在脚本错误：{page_errors[0][:120]}")
        browser.close()


def online_checks(spec, folder, local, issues):
    revisions = {}
    for name, doc in spec["online"].items():
        path = folder / doc["readback"]
        if not path.is_file():
            issues.append(name+" 缺少发布后原文回读")
            continue
        envelope = json.loads(path.read_bytes())
        data = envelope["doc"]
        if (data.get("document_id") != doc["token"] or not data.get("revision_id")
                or data["revision_id"] != envelope["revision"]):
            issues.append(name+" 回读文档或版本不符")
            continue
        revisions[name] = data["revision_id"]
        dom = BeautifulSoup(data["content"], "html.parser")
        for block, selected in doc["tables"].items():
            tables = dom.find_all("table", id=block)
            if len(tables)!=1:
                issues.append(name+" 缺少原表块 "+block)
                continue
            rows = numbered_rows(tables[0])
            group = next((g for g in spec["groups"] if g["prefix"]==selected), None)
            numbers = [f"{selected}.{i}" for i in range(1,len(group["labels"])+1)] if group else [selected]
            if group and [n for n, _, _, _ in rows] != numbers:
                issues.append(name+" "+selected+" 整组编号与本版不符")
            for n in numbers:
                matches = [(label, data) for no,label,_,data in rows if no==n]
                if len(matches)!=1 or n not in local or local[n][0] != matches[0][0]:
                    issues.append(name+" "+n+" 功能标题或数量不符")
                elif (n in spec["changes"] or n in spec.get("compare", [])) and local[n][1] != matches[0][1]:
                    issues.append(name+" "+n+" 原功能格与本地正式版不同")
    return revisions


def verify_file(path, contract=None, baseline=None, online=None, local_only=False):
    suffix = path.suffix.lower()
    from file_annotation_lint import CODE_EXTENSIONS, check_code_comments, check_document_annotations

    if suffix in CODE_EXTENSIONS:
        if contract or online or local_only:
            raise ValueError("章节表合同仅适用于有编号的正式 HTML")
        source = path.read_text("utf-8-sig")
        code_res = check_code_comments(source, ext=suffix, source_label=str(path))
        return {
            "file": str(path),
            "issues": list(dict.fromkeys(code_res["issues"])),
            "existing": [],
            "code_comment_lint": {"ok": code_res["ok"], "stats": code_res["stats"]},
            "scope": "代码文件禁注释校验",
        }
    fmt = {".md":"markdown", ".markdown":"markdown", ".txt":"text", ".html":"html", ".htm":"html"}.get(suffix)
    if not fmt:
        raise ValueError("请选择 Markdown、HTML、TXT 或受支持的代码文件，其他格式使用所属项目检查器")
    source = path.read_text("utf-8-sig")
    issues = problems(source, fmt)
    inherited = []
    if contract is None:
        contract = next((p for parent in path.resolve().parents
                         if (p:=parent/"scripts"/"verification"/(path.stem+".json")).is_file()), None)
    result = dict(file=str(path), issues=issues, existing=inherited)
    if fmt == "html":
        from table_review_lint import check_html as check_review_html, has_review_diff_markers
        from text_lint import check_html_table_cells
        cell_res = check_html_table_cells(source, source_label=str(path))
        result["html_cell_lint"] = {
            "ok": cell_res["ok"],
            "stats": cell_res["stats"],
            "covers": cell_res["covers"],
            "caught": cell_res["caught"],
            "judge": cell_res["judge"],
        }
        if has_review_diff_markers(source):
            review_res = check_review_html(source, require=False, source_label=str(path))
            issues.extend(review_res["issues"])
            result["table_review_lint"] = {"ok": review_res["ok"], "stats": review_res["stats"]}
        else:
            doc_res = check_document_annotations(source, fmt="html", source_label=str(path), include_tables=True)
            issues.extend(doc_res["issues"])
            result["file_annotation_lint"] = {"ok": doc_res["ok"], "stats": doc_res["stats"]}
    elif fmt == "markdown":
        doc_res = check_document_annotations(source, fmt="markdown", source_label=str(path), include_tables=True)
        issues.extend(doc_res["issues"])
        result["file_annotation_lint"] = {"ok": doc_res["ok"], "stats": doc_res["stats"]}
    if not contract:
        if online or local_only:
            raise ValueError("此文件缺少登记的章节验收合同")
        issues.extend(heading_issues(source, fmt))
        result["issues"] = list(dict.fromkeys(issues))
        result["scope"] = "文字与显式编号标题" + ("＋评审改动样式" if "table_review_lint" in result else "")
        return result
    if fmt != "html":
        raise ValueError("章节表合同须使用有编号的正式 HTML")
    spec = json.loads(contract.read_bytes())
    dom = BeautifulSoup(source, "html.parser")
    if baseline:
        prior = baseline.read_text("utf-8-sig")
        old = BeautifulSoup(prior, "html.parser")
        previous_issues = problems(prior, fmt)
        for issue in list(issues):
            match = re.match(r"FIGURE\.CAPTION 图(\d+) ", issue)
            if match and issue in previous_issues:
                i = int(match[1])-1
                before, after = old.select("figure"), dom.select("figure")
                if 0 <= i < min(len(before), len(after)) and before[i] == after[i]:
                    issues.remove(issue)
                    inherited.append(issue)
    if spec.get("kind") == "sheet_table" or ("sheets" in spec and "groups" not in spec):
        summary = local_sheet_checks(dom, spec, issues)
        rendered_sheet_checks(path, spec, summary, issues)
        result["issues"] = list(dict.fromkeys(issues))
        result["scope"] = "本地（多表合同）"
        return result
    rows, selectors = local_checks(dom, spec, issues)
    rendered_checks(path, spec, rows, selectors, issues)
    if online:
        result["online_revisions"] = online_checks(spec, online, rows, issues)
    elif not local_only and spec.get("online"):
        issues.append("缺少对应在线原章回读目录；本地点验可指定 --local-only")
    result["issues"] = list(dict.fromkeys(issues))
    result["scope"] = "本地及在线回读" if online else "本地"
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("file", type=Path)
    cli.add_argument("--contract", type=Path)
    cli.add_argument("--baseline", type=Path)
    scope = cli.add_mutually_exclusive_group()
    scope.add_argument("--online", type=Path)
    scope.add_argument("--local-only", action="store_true")
    args = cli.parse_args()
    try:
        result = verify_file(args.file, args.contract, args.baseline, args.online, args.local_only)
        print(json.dumps(result,ensure_ascii=False))
        return int(bool(result["issues"]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        cli.exit(2, str(exc)+"\n")


if __name__ == "__main__":
    sys.exit(main())
