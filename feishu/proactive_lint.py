"""Validate a workbench entry against its registered round before publishing."""
import argparse
import json
from pathlib import Path
from bs4 import BeautifulSoup

from proactive_business_contract import validate_html


def validate_file(entry, round_json=None):
    plan=json.loads(round_json.read_text("utf-8-sig")) if round_json else None
    if plan:
        plan = plan.get("business_round", plan)
    page = BeautifulSoup(entry.read_text("utf-8-sig"), "html.parser")
    validate_html(page,plan)
    if page.select_one("#workbench-outcomes") or (round_json and (round_json.parent / "online-target.json").is_file()):
        if not plan or "outcomes" not in plan or not page.select_one("#workbench-outcomes"):
            raise ValueError("正式发布需要原工作台逐行登记")
        from proactive_row_signoff import binding_path, check_candidate
        registered = round_json.parent / "online-target.json"
        if registered.exists() and registered.resolve() != binding_path(plan).resolve():
            raise ValueError("发布应用与原工作台登记不符")
        check_candidate(page, plan)


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--html",type=Path,required=True)
    parser.add_argument("--round-json",type=Path,required=True)
    args=parser.parse_args()
    try:
        validate_file(args.html,args.round_json)
    except (ValueError,KeyError,TypeError,OSError) as exc:
        parser.exit(1,f"工作台校验失败：{exc}\n")
    print("工作台校验通过")
