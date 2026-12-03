import json
import sys
from pathlib import Path

import pytest
from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
from file_verification import heading_issues, local_checks, local_sheet_checks, online_checks, verify_file


def test_scope_and_online_identity(tmp_path):
    source = ('<section id="changes"><ul><li><a href="#feature-3-1-1">3.1.1 收音</a>提高增益</li></ul></section>'
              '<section id="chapter3"><table id="sound"><tr><td id="feature-3-1-1">3.1.1 收音</td>'
              '<td>正常</td><td>提高增益</td></tr></table></section>')
    spec = {"history":"#changes", "changes":{"3.1.1":["提高增益"]}, "history_terms":{"3.1.1":["提高增益"]},
            "groups":[{"prefix":"3.1","chapter":"chapter3","table":"sound","labels":["收音"]}],
            "online":{"音频":{"token":"original","readback":"data.json","tables":{"sound":"3.1"}}}}
    issues = []
    dom = BeautifulSoup(source,"html.parser")
    rows, _ = local_checks(dom,spec,issues)
    assert not issues
    envelope = {"revision":3,"doc":{"document_id":"original","revision_id":3,"content":source}}
    path = tmp_path/"data.json"
    path.write_text(json.dumps(envelope),encoding="utf8")
    assert online_checks(spec,tmp_path,rows,issues) == {"音频":3} and not issues
    envelope["doc"]["document_id"] = "other-chapter"
    path.write_text(json.dumps(envelope),encoding="utf8")
    assert online_checks(spec,tmp_path,rows,issues) == {} and issues
    dom.select_one("#chapter3").attrs["id"] = "chapter7"
    issues.clear()
    local_checks(dom,spec,issues)
    assert any("chapter3" in i for i in issues)


def test_heading_numbers_ignore_code_and_compare_siblings():
    source = "## 3.1 正文\n\n```\n## 3.9 示例\n```\n\n## 3.2 结论\n"
    assert not heading_issues(source,"markdown")
    assert heading_issues(source.replace("3.2 结论","3.4 结论"),"markdown")


def test_sheet_table_contract_local_only_positive_and_counterexamples(tmp_path):
    html_dir = tmp_path / "docs" / "mockups"
    html_dir.mkdir(parents=True)
    ver_dir = tmp_path / "scripts" / "verification"
    ver_dir.mkdir(parents=True)
    html_path = html_dir / "sample-acceptance.html"
    contract_path = ver_dir / "sample-acceptance.json"
    sample_html = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <script id="document-metadata" type="application/json">{"doc_id":"SAMPLE-ACC","url":"https://example.test/sheet"}</script>
    </head><body>
    <nav id="sidebar"><a href="#m-1">模块1</a></nav>
    <button class="sheet-tab" data-tab="01">Sheet 01</button>
    <button class="sheet-tab" data-tab="02">Sheet 02</button>
    <section id="panel-01"><table id="tbl-01">
      <tr><th>模块</th><th>功能点</th><th>验收方式</th></tr>
      <tr><td>硬件</td><td>开机</td><td>整机上电测试</td></tr>
      <tr><td>硬件</td><td>按键</td><td>实体按键触发</td></tr>
    </table></section>
    <section id="panel-02" hidden><table id="tbl-02">
      <tr><th>模块</th><th>功能点</th><th>验收方式</th></tr>
      <tr id="m-1"><td>流媒体</td><td>推流</td><td>连续推流 30 分钟</td></tr>
      <tr><td>流媒体</td><td>断网重连</td><td>自动恢复推流</td></tr>
    </table></section>
    <script>
      document.querySelectorAll('.sheet-tab').forEach(btn => {
        btn.addEventListener('click', () => {
          document.getElementById('panel-01').hidden = btn.dataset.tab !== '01';
          document.getElementById('panel-02').hidden = btn.dataset.tab !== '02';
        });
      });
    </script></body></html>"""
    contract = {
        "kind": "sheet_table",
        "filename": "sample-acceptance.html",
        "metadata": {"doc_id": "SAMPLE-ACC", "require_url": True},
        "anchor_containers": ["#sidebar"],
        "sheets": [
            {
                "panel": "#panel-01",
                "table": "#tbl-01",
                "tab_selector": ".sheet-tab[data-tab=\"01\"]",
                "min_rows": 3,
                "required_headers": ["模块", "功能点", "验收方式"],
            },
            {
                "panel": "#panel-02",
                "table": "#tbl-02",
                "tab_selector": ".sheet-tab[data-tab=\"02\"]",
                "min_rows": 3,
                "required_headers": ["模块", "功能点", "验收方式"],
                "required_ids": ["m-1"],
            },
        ],
    }
    html_path.write_text(sample_html, encoding="utf-8")
    contract_path.write_text(json.dumps(contract, ensure_ascii=False, indent=2), encoding="utf-8")

    ok_res = verify_file(html_path, local_only=True)
    assert ok_res["issues"] == [], ok_res["issues"]
    assert ok_res["scope"] == "本地（多表合同）"

    bad_issues = []
    local_sheet_checks(
        BeautifulSoup(sample_html.replace('href="#m-1"', 'href="#m-999"'), "html.parser"),
        contract,
        bad_issues,
    )
    assert any("#m-999" in x for x in bad_issues)

    bad_hdr_issues = []
    local_sheet_checks(
        BeautifulSoup(sample_html.replace("<th>验收方式</th>", "<th>备注栏</th>", 1), "html.parser"),
        contract,
        bad_hdr_issues,
    )
    assert any("表头缺少" in x for x in bad_hdr_issues)

    bad_meta_issues = []
    local_sheet_checks(
        BeautifulSoup(sample_html.replace('"SAMPLE-ACC"', '"WRONG-ID"'), "html.parser"),
        contract,
        bad_meta_issues,
    )
    assert any("doc_id" in x for x in bad_meta_issues)


def test_real_tc101s_acceptance_contract_local_only_when_available():
    acc = Path(r"C:\410_VibeCoding\OBSBOT\OBSBOT-baseball\docs\mockups\tc101s-december-acceptance.html")
    if not acc.is_file():
        pytest.skip("local tc101s acceptance table not present on this machine")
    res = verify_file(acc, local_only=True)
    assert res["issues"] == [], res["issues"]
    assert res["scope"] == "本地（多表合同）"
