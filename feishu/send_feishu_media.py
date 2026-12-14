#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""图片和视频默认逐条发飞书聊天预览，显式指定文档时走云文档发布与验证。"""
import argparse
import asyncio
import json
import re
import sys
import subprocess
from urllib.parse import urlparse
from pathlib import Path

ORCH = Path(__file__).resolve().parent
PROJECT = ORCH.parent
sys.path.insert(0, str(ORCH))
sys.path.insert(0, str(PROJECT / "scripts"))
from bridge_env import resolve_env_path, bots_config_path, assert_sender_identity  # noqa: E402
import artifact_delivery  # noqa: E402
import feishu_docs  # noqa: E402
from feishu_rest import api, tenant_token  # noqa: E402

ENV_PATH = resolve_env_path()
BASE = "https://open.feishu.cn/open-apis"


def _env(*keys):
    vals = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
            m = re.match(r"^([A-Z_][A-Z0-9_]*)=(.*)$", line.strip())
            if m and m.group(1) in keys:
                vals[m.group(1)] = m.group(2).strip()
    return vals


def _bot_creds(bot):
    cfg = bots_config_path(PROJECT)
    specs = json.loads(cfg.read_text(encoding="utf-8")).get("bots", []) if cfg.exists() else []
    spec = next((s for s in specs if s.get("name") == bot), None)
    if not spec:
        raise SystemExit(f"❌ bot 名册里没有 '{bot}'（{cfg}）")
    ide, sce = spec.get("app_id_env"), spec.get("app_secret_env")
    e = _env(ide, sce)
    aid, asec = e.get(ide), e.get(sce)
    if not aid or not asec:
        raise SystemExit(f"❌ bot '{bot}' 缺凭据：.env 没有 {ide}/{sce}")
    return aid, asec


def _session(bot):
    f = PROJECT / "feishu" / "_state" / f"bridge-session-{bot}.json"
    if f.exists():
        try:
            return json.loads(f.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    return {}


def _send_text(app_id, app_secret, target, text, *, bot_name=None, default_dm=False):
    """Send receipt message; owner targets always render as interactive cards."""
    import owner_card_guard
    if owner_card_guard.is_owner_target(bot_name, target, default_dm=default_dm):
        res = owner_card_guard.send_owner_card(
            app_id,
            app_secret,
            target,
            text,
            bot_name=bot_name,
            enforce_text_lint=False,
        )
        return bool(res["ok"])
    token = tenant_token(app_id, app_secret)
    rit = "open_id" if target.startswith("ou_") else "chat_id"
    d = api("POST", f"{BASE}/im/v1/messages?receive_id_type={rit}", token=token,
            body={"receive_id": target, "msg_type": "text",
                  "content": json.dumps({"text": text}, ensure_ascii=False)})
    return d.get("code") == 0


def document_token(value):
    if not value:
        return None
    if re.fullmatch(r'[A-Za-z0-9]+', value):
        return value
    parsed = urlparse(value)
    host = parsed.hostname or ''
    match = re.fullmatch(r'/docx/([A-Za-z0-9]+)/?', parsed.path)
    if (parsed.scheme == 'https' and not parsed.username and not parsed.password
            and (host == 'feishu.cn' or host.endswith('.feishu.cn')) and match):
        return match[1]
    raise ValueError('需要飞书 docx 链接或 document token；wiki 链接先经 docio inspect 解析')


def _feishu_auto_available():
    try:
        import send_as_user_web as web_send
        binfo = web_send.discover_chrome_direct_browser()
        return bool(
            binfo.get('ok')
            and binfo.get('type') == 'chrome'
            and binfo.get('name') == web_send.PREFERRED_AUTO_BROWSER_NAME
        )
    except Exception:
        return False


def verify_publication(result, paths, out):
    """Verify every exact media binding on the actual document before delivery."""
    out.mkdir(parents=True, exist_ok=False)
    reports = []
    items = result.get('items') or []
    if len(items) != len(paths):
        raise ValueError('发布回执的媒体数量与输入不一致')
    use_auto = (result.get('public') is not True) and _feishu_auto_available()
    for i, (item, path) in enumerate(zip(items, paths)):
        target = out / f'item-{i+1:03d}'
        cmd = [sys.executable, str(ORCH/'verify_media_doc.py'),
               '--url', result['url'], '--block-id', item['block_id'],
               '--file-token', item['file_token'], '--media', str(path.resolve()),
               '--out', str(target), '--mobile']
        if use_auto:
            cmd.append('--use-feishu-auto')
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=300)
        report_path = target/'playback.json'
        report = json.loads(report_path.read_text(encoding='utf-8')) if report_path.exists() else {}
        if (proc.returncode != 0 or report.get('pass') is not True
                or report.get('source_sha256') != item.get('sha256')
                or report.get('block_id') != item['block_id']
                or report.get('file_token') != item['file_token']
                or report.get('url') != result['url']):
            raise ValueError(f'媒体实际预览未通过；保留文档及证据: {result["url"]}; {target}')
        reports.append(str(report_path.resolve()))
    return reports


def main():
    ap = argparse.ArgumentParser(description="图片、视频默认逐条发聊天预览，--as-document 指定云文档")
    ap.add_argument("--bot", required=True, help="哪个 bot（用它的飞书应用凭据发）")
    ap.add_argument("--media", action="append", required=True, metavar="PATH",
                    help="聊天图片或 MP4，可重复指定。文档模式可以混排任意媒体")
    ap.add_argument("--caption", action="append", default=None, metavar="TEXT",
                    help="与 --media 一一对应的说明（嵌在每个媒体前·可省）")
    ap.add_argument("--title", default=None, help="文档标题（默认取首个文件名）")
    ap.add_argument("--to", default=None, help="目标 chat_id(oc_)/open_id(ou_)；聊天默认用该应用已核实的本人私聊")
    ap.add_argument("--text", default=None, help="链接前附带的说明文字")
    ap.add_argument("--perm", default="view", choices=["view", "edit", "full_access"], help="授权级别（默认 view 只读）")
    ap.add_argument("--external-reason", default="", help="仅用户明确 external 时填写；默认组织内持链接可读")
    ap.add_argument("--dry", action="store_true", help="只回显将走的链路不真发")
    ap.add_argument("--explicit-online", action="store_true",
                    help="用户本轮明确要求在线副本时，单次覆盖关闭的全局开关；不修改全局值")
    ap.add_argument("--json", action="store_true", help="机器可读 JSON 输出")
    ap.add_argument('--publish-only', action='store_true', help='只建文档并返回链接，验证后由当前会话交付，不另发消息')
    ap.add_argument('--receipt', type=Path, help='将发布回执保存到新的本地 JSON，重复路径在网络请求前拒绝')
    ap.add_argument('--document', help='插入已有 docx（URL或token）；省略则新建，已有正文和权限不变')
    ap.add_argument('--parent-block', help='已有文档内的父块；默认文档根块')
    ap.add_argument('--index', type=int, help='在父块的第几个子块前插入（从0起）；默认追加')
    ap.add_argument('--resume-empty-block', help='修复已核查的空文件块；仅单个非图片媒体，不新建块或说明')
    ap.add_argument('--verify-out', type=Path, help='在新的目录自动逐项验证实际页面预览；失败不发消息')
    ap.add_argument("--as-document", action="store_true", help="明确要在线文档时使用")
    ap.add_argument("--check-size", action="store_true", help="仅离线核对全部聊天媒体大小，不上传或发送")
    ap.add_argument("--check-receipt", action="store_true", help="仅回读已有聊天回执，不再发送")
    a = ap.parse_args()
    from bot_names import local_name
    a.bot = local_name(a.bot)
    try:
        doc_id = document_token(a.document)
    except ValueError as exc:
        ap.error(str(exc))
    if a.parent_block and not doc_id:
        ap.error('--parent-block 需要 --document')
    if a.index is not None and a.index < 0:
        ap.error('--index 不能为负数')
    if a.verify_out and (a.verify_out.exists() or not a.receipt):
        ap.error('--verify-out 必须是新目录且同时指定 --receipt')
    if a.receipt and a.receipt.exists() and not a.check_receipt:
        raise SystemExit("回执已经存在，请先核原消息或文档，勿重复发送")
    assert_sender_identity(a.bot)
    import chat_media
    paths = [Path(p) for p in a.media]
    document = a.as_document or doc_id or a.publish_only or a.verify_out or a.resume_empty_block or a.explicit_online
    if a.check_size:
        if document or a.check_receipt:
            ap.error("--check-size 仅作本地聊天容量验证")
        result = chat_media.size_report(paths)
        print(json.dumps(result, ensure_ascii=False, indent=None if a.json else 2))
        if not result["ok"]:
            raise SystemExit(1)
        return
    native = any(chat_media.kind(p) for p in paths) and not document
    if a.check_receipt and (not native or not a.receipt or not a.receipt.is_file() or a.dry):
        ap.error("--check-receipt 只用于聊天预览，需要已有的 --receipt")
    if native:
        if a.title or a.caption or a.text or a.index is not None or a.external_reason or a.perm != "view":
            ap.error("文档专用选项需要 --as-document，聊天预览只发媒体本身")
        try:
            result = chat_media.deliver(a.bot, paths, _bot_creds, to=a.to, receipt=a.receipt,
                                        check=a.check_receipt, dry=a.dry)
        except (ValueError, RuntimeError, OSError, KeyError, subprocess.CalledProcessError) as exc:
            ap.error(f"聊天预览未核实，请核对回执及原会话，勿重发或改发文件。{exc}")
        print(json.dumps(result, ensure_ascii=False, indent=None if a.json else 2))
        return
    if not a.dry:
        try:
            artifact_delivery.require_online_publication(
                explicit_online=a.explicit_online
            )
        except artifact_delivery.OnlineArtifactDeliveryDisabled as exc:
            raise SystemExit(f"❌ {exc}") from exc

    for p in paths:
        if not p.is_file():
            raise SystemExit(f"❌ 媒体不存在: {p}")
    sess = _session(a.bot)
    target = a.to or sess.get("chat_id")
    if not target and not a.dry:
        raise SystemExit(f"❌ 没有可发目标（--to 没给，且 bridge-session-{a.bot}.json 无 chat_id·先 @ 它一次）")
    grant_oid = (a.to if (a.to or "").startswith("ou_") else None) or sess.get("open_id")
    app_id, app_secret = _bot_creds(a.bot)
    insert_args = {'document_id': doc_id, 'parent_block': a.parent_block, 'index': a.index}
    if a.external_reason:
        if doc_id:
            ap.error('已有文档插入不改变权限；显式权限变更请使用 docio govern')
        insert_args.update(public=True, external_reason=a.external_reason)
    if a.resume_empty_block:
        insert_args['resume_empty_block'] = a.resume_empty_block

    if a.dry:
        plan = feishu_docs.publish_media_as_doc(app_id, app_secret, [str(p) for p in paths],
                                                title=a.title, captions=a.caption,
                                                grant_open_id=grant_oid, perm=a.perm, dry_run=True, **insert_args)
        print(json.dumps(plan, ensure_ascii=False, indent=2))
        sys.exit(0)

    if a.receipt:
        a.receipt.parent.mkdir(parents=True,exist_ok=True)
        with a.receipt.open('x',encoding='utf-8') as f:
            json.dump({'bot':a.bot,'sent':False,'delivery_status':'publication_started',
                'document_id':doc_id,'files':[str(p.resolve()) for p in paths]},f,ensure_ascii=False,indent=2)
    try:
        res = asyncio.run(asyncio.to_thread(
            feishu_docs.publish_media_as_doc, app_id, app_secret, [str(p) for p in paths],
            title=a.title, captions=a.caption, grant_open_id=grant_oid, perm=a.perm, **insert_args))
    except Exception as exc:
        if a.receipt:
            a.receipt.write_text(json.dumps({'bot':a.bot,'sent':False,'delivery_status':'publication_failed',
                'document_id':doc_id,'error':str(exc),'partial_write_possible':True},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        raise
    if a.receipt:
        a.receipt.write_text(json.dumps({**res,'bot':a.bot,'sent':False,'delivery_status':'published_not_sent'},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    if a.verify_out:
        try:
            res['verification_reports'] = verify_publication(res, paths, a.verify_out)
            res['preview_verified'] = True
        except Exception as exc:
            a.receipt.write_text(json.dumps({**res, 'bot':a.bot,'sent':False,
                'preview_verified':False,'delivery_status':'preview_failed','error':str(exc)},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
            raise SystemExit(str(exc)) from exc
        a.receipt.write_text(json.dumps({**res,'bot':a.bot,'sent':False,'delivery_status':'verified_not_sent'},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    if a.publish_only:
        print(json.dumps({**res,'bot':a.bot,'sent':False,'delivery_status':'verified_not_sent' if a.verify_out else 'published_not_sent'},ensure_ascii=False))
        return
    url = res.get("url")
    title = a.title or paths[0].stem
    kinds = "、".join(sorted({it["kind"] for it in res.get("items", [])})) or "媒体"
    link_line = artifact_delivery.render_artifact_receipt(
        title, url=url, local_paths=paths, icon="🖼",
        label=f"飞书在线文档·{len(paths)} 个{kinds}·在线预览，无需保存原文件",
    )
    if a.text:
        from user_text import require_text
        require_text(a.text)
    body = (a.text + "\n\n" + link_line) if a.text else link_line
    sent = _send_text(app_id, app_secret, target, body, bot_name=a.bot, default_dm=not bool(a.to))

    out = {"sent": sent, "url": url, "token": res.get("token"), "items": res.get("items"),
           "granted": res.get("granted"), "grant_error": res.get("grant_error"),
           "public": res.get("public"), "public_error": res.get("public_error"),
           "bot": a.bot, "to": target}
    if a.receipt:
        a.receipt.write_text(json.dumps({**res,**out,'delivery_status':'sent' if sent else 'send_failed'},ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    if a.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        g = "" if res.get("granted", True) else f" ⚠️授权失败({res.get('grant_error')})"
        p = "" if res.get("public") is not False else f" ⚠️公开链接设置失败({res.get('public_error')})·仅组织内可见"
        print(f"{'✅ 已发链接' if sent else '❌ 链接未送达'} → {target}（{len(paths)} 媒体 · {url}）{g}{p}")
    sys.exit(0 if sent else 1)


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std as _f8; _f8()
    except Exception:
        pass
    main()
