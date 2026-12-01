import json
import sys
from pathlib import Path

from bs4 import BeautifulSoup

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
from file_verification import heading_issues, local_checks, online_checks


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
