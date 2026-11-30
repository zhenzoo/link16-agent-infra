"""Verify the people named in a business draft against its private Feishu directory receipt."""
import argparse
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from bridge_injection import atomic_write_json


PRIVATE = Path(__file__).resolve().parent / "_state" / "proactive"


def receipt_path(profile, relative):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", profile or ""):
        raise ValueError("通讯录回执缺少本机应用身份")
    root = (PRIVATE / profile / "runs").resolve()
    path = (root.parent / relative).resolve()
    if not path.is_relative_to(root) or path.suffix != ".json":
        raise ValueError("通讯录回执须放在本应用的私有业务目录")
    return path


def resolve_people(data, names, corrections, confirmed_ids=None):
    """Only an exact, unique, active colleague may supply a canonical name."""
    finished = {q["query"] for q in data["queries"] if q.get("has_more") is False}
    requested = set(names) | set(corrections)
    if finished != requested:
        raise ValueError("通讯录姓名搜索未返回完整结果")
    confirmed_ids = confirmed_ids or {}
    if set(confirmed_ids) - set(names):
        raise ValueError("核对账号须对应本次检索的实名")
    people = {}
    for name in names:
        matches = {u["open_id"]: u for u in data["users"] if u.get("localized_name") == name
                   and u.get("is_activated") is True and u.get("is_cross_tenant") is False}
        if name in confirmed_ids:
            matches = {uid: u for uid, u in matches.items() if uid == confirmed_ids[name]}
        if len(matches) != 1:
            raise ValueError(f"通讯录内有 {len(matches)} 个在职姓名匹配「{name}」，请用账号或部门核实")
        user = next(iter(matches.values()))
        if not re.fullmatch(r"ou_[a-zA-Z0-9]+", user["open_id"]):
            raise ValueError("通讯录缺少可定位的账号：" + name)
        people[name] = {"open_id": user["open_id"], "dm": user.get("p2p_chat_id") or ""}
    for spelling, expected in corrections.items():
        if expected not in people or any(u.get("localized_name") == spelling and
                                        u.get("is_activated") is True for u in data["users"]):
            raise ValueError(f"「{spelling}」不能自动对应到「{expected}」，请核对原会话和账号")
    return people


def lookup(profile, names, corrections, confirmed_ids=None):
    queries = list(dict.fromkeys([*names, *corrections]))
    if not names or any(not name.strip() or "," in name for name in queries):
        raise ValueError("须逐项提供待核姓名")
    from bridge_env import assert_sender_identity
    from docio_cli import run_lark
    assert_sender_identity(profile)
    command = ["contact", "+search-user",
               "--queries", ",".join(queries), "--exclude-external-users", "--as", "user", "--format", "json"]
    result = run_lark(command, profile=profile, timeout=45)
    if result.returncode:
        raise ValueError("本应用本人身份的飞书通讯录查询失败，原回执保留")
    response = json.loads(result.stdout)
    if not response.get("ok") or response.get("identity") != "user":
        raise ValueError("飞书通讯录查询未以本人身份成功")
    return resolve_people(response["data"], names, corrections, confirmed_ids)


def refresh(profile, relative, names, corrections, confirmed_ids=None):
    path = receipt_path(profile, relative)
    people = lookup(profile, names, corrections, confirmed_ids)
    atomic_write_json(path, {"profile": profile, "source": "contact +search-user", "people": people,
                             "corrections": corrections, "queried_at": datetime.now(timezone.utc).isoformat()})
    return people


def check_names(policy, recipient, body, *, chat_id=None, user_id=None):
    proof = json.loads(receipt_path(policy["profile"], policy["receipt"]).read_text("utf-8-sig"))
    if proof.get("profile") != policy["profile"] or proof.get("source") != "contact +search-user":
        raise ValueError("实名回执与登记的飞书身份不符")
    if recipient != policy["recipient"] or recipient not in proof["people"]:
        raise ValueError("收件人未对应到登记的通讯录实名：" + recipient)
    person = proof["people"][recipient]
    if chat_id is not None and (not chat_id or person["dm"] != chat_id):
        raise ValueError("私聊链接与通讯录中该收件人的聊天不符：" + recipient)
    if user_id is not None and (not user_id or person["open_id"] != user_id):
        raise ValueError("收件账号与通讯录实名不符：" + recipient)
    required = set(policy.get("required", []))
    for name in required:
        if name not in proof["people"] or name not in body:
            raise ValueError("正文缺少已核通讯录实名：" + name)
    for spelling, correct in proof["corrections"].items():
        if correct in required | {recipient} and spelling in body:
            raise ValueError(f"正文中的「{spelling}」与本单通讯录实名「{correct}」不符")
    return person


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    record = commands.add_parser("refresh", help="从本应用的真实通讯录生成私有回执")
    record.add_argument("--name", action="append", required=True)
    record.add_argument("--open-id", action="append", default=[], metavar="实名=ou_已核账号",
                        help="同名时用已从原会话确认的账号选择")
    record.add_argument("--correction", action="append", default=[], metavar="原转写=已核实名")
    check = commands.add_parser("check", help="检查收件人、私聊或账号和最终正文")
    check.add_argument("--recipient", required=True)
    check.add_argument("--require", action="append", default=[])
    check.add_argument("--text-file", required=True, type=Path)
    check.add_argument("--chat-id")
    check.add_argument("--user-id")
    for sub in (record, check):
        sub.add_argument("--profile", required=True)
        sub.add_argument("--receipt", required=True)
    args = cli.parse_args()
    try:
        if args.action == "refresh":
            corrections = dict(entry.split("=", 1) for entry in args.correction)
            confirmed_ids = dict(entry.split("=", 1) for entry in args.open_id)
            people = refresh(args.profile, args.receipt, args.name, corrections, confirmed_ids)
            print("通讯录已核：" + "、".join(people))
        else:
            if not args.chat_id and not args.user_id:
                raise ValueError("须核对实际私聊编号或收件账号")
            policy = dict(profile=args.profile, receipt=args.receipt, recipient=args.recipient, required=args.require)
            check_names(policy, args.recipient, args.text_file.read_text("utf-8-sig"),
                        chat_id=args.chat_id, user_id=args.user_id)
            print("实名及所给收件地址已核")
    except (ValueError, OSError, subprocess.TimeoutExpired, KeyError) as err:
        cli.exit(1, str(err) + "\n")


if __name__ == "__main__":
    main()

