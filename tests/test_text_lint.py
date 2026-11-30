from pathlib import Path
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
from text_lint import inspect
from user_text import file_feedback, require_text


SAMPLES = json.loads((Path(__file__).parent / "fixtures" / "text_lint_samples.json").read_text("utf-8"))


@pytest.mark.parametrize("sample", SAMPLES, ids=[item["name"] for item in SAMPLES])
def test_shared_samples_at_delivery_boundaries(sample, tmp_path):
    engine = Path(__file__).resolve().parents[1] / "feishu"
    # A public checkout has no personal policy directory.
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    for key in ("FEISHU_BRIDGE_SESSION", "FEISHU_CODEX_EVENT_STREAM"):
        env.pop(key, None)
    raw = sample["text"].encode()
    cli = subprocess.run([sys.executable, str(engine / "text_lint.py"), "--emit", "--review"],
                         input=raw, capture_output=True, env=env)
    assert cli.returncode == int(bool(sample["error"]))
    assert cli.stdout == (b"" if sample["error"] else raw)
    diagnostic = (sample["error"] or sample["review"]).encode()
    assert diagnostic in cli.stderr if diagnostic else not cli.stderr
    payload = json.dumps({"last_assistant_message": sample["text"]}).encode()
    hook = subprocess.run([sys.executable, str(engine / "hooks" / "codex_bridge_stop.py")],
                          input=payload, capture_output=True, env=env, check=True)
    decision = json.loads(hook.stdout or b"{}")
    assert (decision.get("decision") == "block") == bool(sample["error"])
    if diagnostic:
        assert diagnostic in hook.stdout
    if sample["error"]:
        with pytest.raises(ValueError, match=sample["error"]):
            require_text(sample["text"])
    else:
        require_text(sample["text"])
    (tmp_path / "draft.md").write_bytes(raw)
    result = file_feedback("apply_patch", "*** Update File: draft.md", str(tmp_path))
    assert (result.get("decision") == "block") == bool(sample["error"])
    assert bool(result.get("hookSpecificOutput")) == bool(sample["review"])


@pytest.mark.parametrize("value,expected", [
    ("¥840–1,165", False), ("[¥840](https://example.org)", False),
    ("补购 $35", False), ("1,003", False), ("¥1,003", True), ("$0", True), ("", True),
])
def test_cost(value, expected):
    assert (not inspect(f"|配件|单件预估成本|\n|---|---|\n|支架|{value}|")) == expected


def test_matrix_units_and_valid_tolerance():
    assert not inspect("|对比项|A|\n|---|---|\n|单品标价（元）|599|\n|量程|2–8 mm|")
    assert inspect("|对比项|A|\n|---|---|\n|单品标价（元）|USD 599|")
    assert inspect("|型号|售价∶成本|\n|---|---|\n|A|2.55∶1|")


def test_caption_and_documentation_examples():
    assert not inspect("> 报销已完成\n\n" + chr(96)*3 + "\n报销已完成\n" + chr(96)*3)
    assert inspect("报销已完成")
    assert not inspect("审批草稿已保存并重开。")
    assert inspect("<figure><img src='a'></figure>", "html")
    assert not inspect("<figure><img src='a'><figcaption>虚线为折叠位置</figcaption></figure>", "html")
    assert inspect("![折叠位置](tripod.png)")
    assert not inspect("![折叠位置](tripod.png)\n\n图注：虚线为折叠位置。")


def test_list_and_redundant_table_note():
    assert inspect("- 验收原稿\n- 验收原稿")
    assert not inspect("- 验收原稿\n- 重开预览")
    assert inspect("<p>1）保存；2）退出</p>", "html")
    assert inspect("<table><tr><th>产品</th></tr><tr><td>支架</td></tr></table><p>说明：支架。</p>", "html")


def test_style_suggestion_does_not_reject_meaningful_text_or_quote():
    review = []
    assert not inspect("经办人对出差日期进行了核对工作。\n\n> 进行了核对工作。", review=review)
    assert len(review) == 1 and "经办人" not in review[0]


def test_cli_keeps_existing_file_and_emits_no_rejected_text(tmp_path):
    cli = [sys.executable, str(Path(__file__).resolve().parents[1] / "feishu" / "text_lint.py")]
    dest = tmp_path / "价格.md"
    good = "|对比项|A|\r\n|---|---|\r\n|标价（元）|599|\r\n".encode()
    bad = good.replace(b"599", b"500-599")
    assert subprocess.run([*cli, "--write", str(dest)], input=good).returncode == 0
    for args in (["--write", str(dest)], ["--emit"]):
        result = subprocess.run([*cli, *args], input=bad, capture_output=True)
        assert result.returncode == 1 and not result.stdout and b"TABLE.VALUE" in result.stderr
        assert dest.read_bytes() == good
    assert subprocess.check_output([*cli, "--emit"], input=good) == good
