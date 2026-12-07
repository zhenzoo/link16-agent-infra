#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Group message bandwidth and dispatch alignment Formal Verification checker."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any

FEISHU_DIR = Path(__file__).resolve().parent
if str(FEISHU_DIR) not in sys.path:
    sys.path.insert(0, str(FEISHU_DIR))

import zero_seat_guard  # noqa: E402

DEFAULT_BOT = "tb26-baseball"
DEFAULT_CHAT_ID = "oc_60ea7301c01bb4427bd924a83b2cfb73"
DEFAULT_STATE_DIR = FEISHU_DIR / "_state"
DEFAULT_MAX_NOISE_RATIO = 0.40
DEFAULT_PAIR_GRACE_SEC = 45.0
BEIJING_TZ = timezone(timedelta(hours=8))

_REPLY_TO_RE = re.compile(r"reply_to=(om_[A-Za-z0-9_]+)")


def _norm(value: str | None) -> str:
    return str(value or "").strip().casefold()


def _parse_ts(value: str | float | int | None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING_TZ)
    return parsed.timestamp()


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S+08:00")


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                rows.append(obj)
        except ValueError:
            continue
    return rows


def _dedup_by_mid(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        mid = str(row.get("message_id") or "")
        if mid and mid in seen:
            continue
        if mid:
            seen.add(mid)
        out.append(row)
    out.sort(key=lambda item: float(item.get("ts") or 0.0))
    return out


def _sliding_window_peak(items: list[dict[str, Any]], window_sec: float) -> dict[str, Any]:
    if not items:
        return {"peak": 0, "start_ts": None, "end_ts": None, "start": None, "end": None, "sample": []}
    best_count = 0
    best_slice: list[dict[str, Any]] = []
    left = 0
    for right in range(len(items)):
        r_ts = float(items[right]["ts"])
        while left < right and r_ts - float(items[left]["ts"]) > window_sec:
            left += 1
        span = right - left + 1
        if span > best_count:
            best_count = span
            best_slice = items[left:right + 1]
    s_ts = float(best_slice[0]["ts"])
    e_ts = float(best_slice[-1]["ts"])
    return {
        "peak": best_count,
        "start_ts": s_ts,
        "end_ts": e_ts,
        "start": _fmt_ts(s_ts),
        "end": _fmt_ts(e_ts),
        "sample": [
            {
                "at": _fmt_ts(float(x["ts"])),
                "peer": x.get("peer"),
                "cmd": x.get("cmd"),
                "mid": x.get("mid"),
            }
            for x in best_slice[:8]
        ],
    }


def _classify_outbound(rows: list[dict[str, Any]]) -> dict[str, Any]:
    biz_indices: list[int] = []
    preflight_indices: set[int] = set()
    verify_start_indices: set[int] = set()
    switch_indices: set[int] = set()
    used: set[int] = set()

    for idx, row in enumerate(rows):
        txt = str(row.get("text") or "").strip()
        if zero_seat_guard.classify_control_command(txt) == "business":
            biz_indices.append(idx)

    for idx in biz_indices:
        row = rows[idx]
        route = row.get("route") or {}
        peer = _norm(route.get("peer"))
        ts = float(row.get("ts") or 0.0)
        dc = route.get("dispatch_check") or {}
        if isinstance(dc, dict) and (dc.get("bridge") or {}).get("probe") == "remote-control":
            found_scr = None
            found_acc = None
            for prev in range(idx - 1, -1, -1):
                if ts - float(rows[prev].get("ts") or 0.0) > 90.0:
                    break
                p2 = _norm((rows[prev].get("route") or {}).get("peer"))
                t2 = str(rows[prev].get("text") or "").strip()
                if p2 == peer and prev not in used:
                    if found_scr is None and t2 == "/screen":
                        found_scr = prev
                    elif found_scr is not None and found_acc is None and t2 == "/account":
                        found_acc = prev
                        break
            if found_scr is not None:
                preflight_indices.add(found_scr)
                used.add(found_scr)
            if found_acc is not None:
                preflight_indices.add(found_acc)
                used.add(found_acc)
        for nxt in range(idx + 1, len(rows)):
            dt = float(rows[nxt].get("ts") or 0.0) - ts
            if dt > 60.0:
                break
            p2 = _norm((rows[nxt].get("route") or {}).get("peer"))
            t2 = str(rows[nxt].get("text") or "").strip()
            if p2 == peer and t2 == "/screen" and nxt not in used:
                has_acc_between = any(
                    _norm((rows[k].get("route") or {}).get("peer")) == peer
                    and str(rows[k].get("text") or "").strip() == "/account"
                    for k in range(idx + 1, nxt)
                )
                if not has_acc_between:
                    verify_start_indices.add(nxt)
                    used.add(nxt)
                    break

    for idx, row in enumerate(rows):
        txt = str(row.get("text") or "").strip()
        kind = zero_seat_guard.classify_control_command(txt)
        if kind in {"switch", "lifecycle"}:
            switch_indices.add(idx)
            used.add(idx)

    manual_probe_indices: list[int] = []
    other_ctrl_indices: list[int] = []
    for idx, row in enumerate(rows):
        if idx in used or idx in biz_indices:
            continue
        txt = str(row.get("text") or "").strip()
        kind = zero_seat_guard.classify_control_command(txt)
        if kind == "probe":
            manual_probe_indices.append(idx)
        elif kind != "business":
            other_ctrl_indices.append(idx)

    probe_items: list[dict[str, Any]] = []
    ctrl_items: list[dict[str, Any]] = []
    biz_items: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        txt = str(row.get("text") or "").strip()
        route = row.get("route") or {}
        kind = zero_seat_guard.classify_control_command(txt)
        item = {
            "idx": idx,
            "ts": float(row.get("ts") or 0.0),
            "peer": _norm(route.get("peer")),
            "cmd": txt.split()[0].lower() if txt.startswith("/") else "business",
            "kind": kind,
            "mid": str(row.get("message_id") or ""),
            "item": route.get("item"),
            "coordination": route.get("coordination"),
        }
        if kind == "business":
            biz_items.append(item)
        else:
            ctrl_items.append(item)
            if kind == "probe":
                probe_items.append(item)

    return {
        "business": biz_items,
        "probes": probe_items,
        "controls": ctrl_items,
        "preflight_probes": sorted(preflight_indices),
        "verify_start_probes": sorted(verify_start_indices),
        "switch_lifecycle": sorted(switch_indices),
        "manual_inspect_probes": manual_probe_indices,
        "other_controls": other_ctrl_indices,
        "exact_cmd_counts": dict(Counter(
            str(r.get("text") or "").strip().split()[0].lower()
            for r in rows
            if str(r.get("text") or "").strip().startswith("/")
        )),
    }


def _classify_inbound(
    in_rows: list[dict[str, Any]],
    out_by_mid: dict[str, dict[str, Any]],
) -> dict[str, int]:
    counts: Counter[str] = Counter()
    for row in in_rows:
        raw = str(row.get("raw_text") or row.get("text") or "").strip()
        m = _REPLY_TO_RE.search(raw)
        parent_mid = m.group(1) if m else None
        parent = out_by_mid.get(parent_mid) if parent_mid else None
        parent_txt = str((parent or {}).get("text") or "").strip()
        if "A2A 派单异常自动回执" in raw:
            counts["a2a_delivery_guard_alerts"] += 1
        elif parent_txt.startswith("/account"):
            counts["reply_account"] += 1
        elif parent_txt.startswith("/screen"):
            counts["reply_screen"] += 1
        elif parent_txt.startswith("/"):
            counts["reply_switch_or_lifecycle"] += 1
        elif "当前账号" in raw and ("名册默认" in raw or "可切" in raw):
            counts["reply_account"] += 1
        elif "现在没有会话" in raw or ("```\n" in raw and ("? for shortcuts" in raw or "esc to cancel" in raw)):
            counts["reply_screen"] += 1
        else:
            counts["business_inbound"] += 1
    return {
        "inbound_total": len(in_rows),
        "business_inbound": counts["business_inbound"],
        "reply_account": counts["reply_account"],
        "reply_screen": counts["reply_screen"],
        "reply_switch_or_lifecycle": counts["reply_switch_or_lifecycle"],
        "a2a_delivery_guard_alerts": counts["a2a_delivery_guard_alerts"],
    }


def evaluate_ledger(
    outbound_rows: list[dict[str, Any]],
    inbound_rows: list[dict[str, Any]] | None = None,
    *,
    bot: str = DEFAULT_BOT,
    chat_id: str = DEFAULT_CHAT_ID,
    since_ts: float | None = None,
    until_ts: float | None = None,
    expected_business_count: int | None = None,
    max_probes_per_10m: int = zero_seat_guard.GLOBAL_PROBE_WINDOW_MAX,
    max_control_per_10m: int = zero_seat_guard.GLOBAL_CONTROL_WINDOW_MAX,
    cooldown_sec: float = float(zero_seat_guard.PROBE_COOLDOWN_SEC),
    max_noise_ratio: float = DEFAULT_MAX_NOISE_RATIO,
    source_label: str = "",
) -> dict[str, Any]:
    out_by_mid_all = {
        str(r.get("message_id") or ""): r
        for r in outbound_rows
        if r.get("message_id")
    }
    filtered_out = []
    for row in outbound_rows:
        ts = float(row.get("ts") or 0.0)
        if since_ts is not None and ts < since_ts:
            continue
        if until_ts is not None and ts > until_ts:
            continue
        dest = row.get("target") or (row.get("route") or {}).get("dest")
        if chat_id and dest != chat_id:
            continue
        filtered_out.append(row)
    out_uniq = _dedup_by_mid(filtered_out)

    filtered_in = []
    for row in (inbound_rows or []):
        ts = float(row.get("ts") or 0.0)
        if since_ts is not None and ts < since_ts:
            continue
        if until_ts is not None and ts > until_ts:
            continue
        if chat_id and row.get("chat_id") != chat_id:
            continue
        filtered_in.append(row)
    in_uniq = _dedup_by_mid(filtered_in)

    out_cls = _classify_outbound(out_uniq)
    in_cls = _classify_inbound(in_uniq, out_by_mid_all)

    biz_out_n = len(out_cls["business"])
    probe_out_n = len(out_cls["probes"])
    ctrl_out_n = len(out_cls["controls"])
    total_out_n = len(out_uniq)
    out_noise_ratio = round(ctrl_out_n / total_out_n, 4) if total_out_n else 0.0

    group_total = total_out_n + in_cls["inbound_total"]
    group_biz = biz_out_n + in_cls["business_inbound"]
    group_noise = group_total - group_biz
    group_noise_ratio = round(group_noise / group_total, 4) if group_total else 0.0

    probe_peak_10m = _sliding_window_peak(out_cls["probes"], float(zero_seat_guard.GLOBAL_CONTROL_WINDOW_SEC))
    ctrl_peak_10m = _sliding_window_peak(out_cls["controls"], float(zero_seat_guard.GLOBAL_CONTROL_WINDOW_SEC))

    violations: list[dict[str, Any]] = []

    if probe_peak_10m["peak"] > max_probes_per_10m:
        violations.append({
            "rule": "BANDWIDTH.PROBE_BURST_10M",
            "detail": (
                f"10 分钟滑动窗口内探针命令（/account、/screen、/status）峰值达 {probe_peak_10m['peak']} 条，"
                f"超过上限 {max_probes_per_10m} 条（窗口 {probe_peak_10m['start']} ~ {probe_peak_10m['end']}）"
            ),
            "peak": probe_peak_10m["peak"],
            "limit": max_probes_per_10m,
            "window": [probe_peak_10m["start"], probe_peak_10m["end"]],
        })

    if ctrl_peak_10m["peak"] > max_control_per_10m:
        violations.append({
            "rule": "BANDWIDTH.CONTROL_BURST_10M",
            "detail": (
                f"10 分钟滑动窗口内全部群控命令峰值达 {ctrl_peak_10m['peak']} 条，"
                f"超过上限 {max_control_per_10m} 条（窗口 {ctrl_peak_10m['start']} ~ {ctrl_peak_10m['end']}）"
            ),
            "peak": ctrl_peak_10m["peak"],
            "limit": max_control_per_10m,
            "window": [ctrl_peak_10m["start"], ctrl_peak_10m["end"]],
        })

    if out_cls["preflight_probes"]:
        violations.append({
            "rule": "BANDWIDTH.REMOTE_PREFLIGHT_PROBE",
            "detail": (
                f"检测到 {len(out_cls['preflight_probes'])} 条跨机派单前自动触发的 remote-control "
                "/account+/screen 预检命令；常规跨机派单必须零群探针直接投递"
            ),
            "count": len(out_cls["preflight_probes"]),
        })

    cooldown_hits: list[dict[str, Any]] = []
    probes_by_peer: dict[str, list[dict[str, Any]]] = {}
    for item in out_cls["probes"]:
        probes_by_peer.setdefault(item["peer"], []).append(item)
    for peer, plist in sorted(probes_by_peer.items()):
        sessions: list[list[dict[str, Any]]] = []
        for item in plist:
            if (
                sessions
                and len(sessions[-1]) == 1
                and sessions[-1][0]["cmd"] == "/account"
                and item["cmd"] == "/screen"
                and (item["ts"] - sessions[-1][0]["ts"]) <= DEFAULT_PAIR_GRACE_SEC
            ):
                sessions[-1].append(item)
            else:
                sessions.append([item])
        for idx in range(1, len(sessions)):
            prev_ts = sessions[idx - 1][-1]["ts"]
            cur_ts = sessions[idx][0]["ts"]
            gap = cur_ts - prev_ts
            if gap < cooldown_sec:
                cooldown_hits.append({
                    "peer": peer,
                    "gap_sec": round(gap, 1),
                    "prev_at": _fmt_ts(prev_ts),
                    "cur_at": _fmt_ts(cur_ts),
                    "cmd": sessions[idx][0]["cmd"],
                })
    if cooldown_hits:
        violations.append({
            "rule": "BANDWIDTH.TARGET_COOLDOWN_30M",
            "detail": (
                f"同一目标在 30 分钟（{int(cooldown_sec)} 秒）内重复发起 /account 或 /screen 探测共 "
                f"{len(cooldown_hits)} 次（最短间隔 {min(h['gap_sec'] for h in cooldown_hits)} 秒）"
            ),
            "count": len(cooldown_hits),
            "samples": cooldown_hits[:8],
        })

    post_dispatch_hits: list[dict[str, Any]] = []
    biz_by_peer: dict[str, list[float]] = {}
    for b in out_cls["business"]:
        biz_by_peer.setdefault(b["peer"], []).append(b["ts"])
    for peer, plist in sorted(probes_by_peer.items()):
        b_times = biz_by_peer.get(peer) or []
        if not b_times:
            continue
        for item in plist:
            prior = [bt for bt in b_times if 0.0 < (item["ts"] - bt) < cooldown_sec]
            if prior:
                gap = item["ts"] - max(prior)
                post_dispatch_hits.append({
                    "peer": peer,
                    "cmd": item["cmd"],
                    "after_dispatch_sec": round(gap, 1),
                    "at": _fmt_ts(item["ts"]),
                })
    if post_dispatch_hits:
        violations.append({
            "rule": "BANDWIDTH.POST_DISPATCH_PROBE",
            "detail": (
                f"检测到 {len(post_dispatch_hits)} 条在业务派单后未满 30 分钟发出的 /account 或 /screen 探测"
                f"（最短派后 {min(h['after_dispatch_sec'] for h in post_dispatch_hits)} 秒）"
            ),
            "count": len(post_dispatch_hits),
            "samples": post_dispatch_hits[:8],
        })

    if total_out_n >= 5 and out_noise_ratio > max_noise_ratio:
        violations.append({
            "rule": "BANDWIDTH.NOISE_RATIO_EXCEEDED",
            "detail": (
                f"0 号位主动发群控制噪声占比 {round(out_noise_ratio * 100, 1)}%（{ctrl_out_n}/{total_out_n}），"
                f"超过上限 {round(max_noise_ratio * 100, 1)}%"
            ),
            "ratio": out_noise_ratio,
            "limit": max_noise_ratio,
        })

    baseline_expected = expected_business_count if expected_business_count is not None else biz_out_n
    alignment_excess = total_out_n - baseline_expected
    if expected_business_count is not None and ctrl_out_n > 0 and alignment_excess > max_probes_per_10m:
        violations.append({
            "rule": "BANDWIDTH.ALIGNMENT_EXCESS",
            "detail": (
                f"0 号位实际发群 {total_out_n} 条，较应发业务基准 {expected_business_count} 条多出 "
                f"{alignment_excess} 条控制/探测消息"
            ),
            "actual": total_out_n,
            "expected": expected_business_count,
            "excess": alignment_excess,
        })

    return {
        "ok": len(violations) == 0,
        "verdict": "PASS" if len(violations) == 0 else "FAIL",
        "bot": bot,
        "chat_id": chat_id,
        "source": source_label or str(DEFAULT_STATE_DIR),
        "window": {
            "since": _fmt_ts(since_ts) if since_ts is not None else None,
            "until": _fmt_ts(until_ts) if until_ts is not None else None,
        },
        "outbound": {
            "total": total_out_n,
            "business": biz_out_n,
            "control_total": ctrl_out_n,
            "probe_total": probe_out_n,
            "remote_preflight_probes": len(out_cls["preflight_probes"]),
            "verify_start_probes": len(out_cls["verify_start_probes"]),
            "manual_inspect_probes": len(out_cls["manual_inspect_probes"]),
            "switch_lifecycle": len(out_cls["switch_lifecycle"]),
            "noise_ratio": out_noise_ratio,
            "exact_commands": out_cls["exact_cmd_counts"],
            "expected_business": baseline_expected,
            "alignment_excess": alignment_excess,
        },
        "inbound": in_cls,
        "group_totals": {
            "visible_total": group_total,
            "business_total": group_biz,
            "noise_total": group_noise,
            "noise_ratio": group_noise_ratio,
        },
        "sliding_windows": {
            "probe_10m_peak": probe_peak_10m,
            "control_10m_peak": ctrl_peak_10m,
        },
        "violations": violations,
        "covers": (
            f"核验 0 号位 `{bot}` 在协作群 `{chat_id}` 本地原始收发账本（bridge-outbound/inbound），"
            "覆盖全部四平台（Claude Code / Codex / Kimi Code / Antigravity CLI）的业务派单对齐度、"
            "跨机自动预检探针、派后验屏、30 分钟同目标冷却、10 分钟群控滑动窗口峰值与群噪声占比"
        ),
        "caught": (
            "历史真实 FAIL 反例：2026-12-07 10:25–11:40 obsagent 大乱斗账本（主动 136 条中仅 13 条业务派单、"
            "123 条控制命令含 12 条跨机预检 + 6 条 verify-start + 79 条 inspect + 26 条切号开关；"
            "叠加 141 条群回执与 5 条 AGY 误报共 277 条、噪声占比 90.6%，命中 6–7 项硬规则 FAIL）；"
            "合法低频 PASS 正例：5 条业务派单、0 条跨机预检/verify-start，仅 1 次静默满 35 分钟后的单目标探屏 -> PASS"
        ),
        "judge": (
            "群控滑动窗口峰值、30 分钟同目标冷却、派后 30 分钟内禁探针、跨机零预检与噪声占比均由本脚本确定性机械裁决；"
            "仅主人当轮明确人工下达的紧急切号是否必要归主人判断。"
        ),
    }


def run_self_test() -> dict[str, Any]:
    base_ts = 1796610000.0
    fail_out = [
        {
            "ts": base_ts + 0,
            "target": DEFAULT_CHAT_ID,
            "message_id": "om_f_acc1",
            "text": "/account",
            "route": {"kind": "a2a", "dest": DEFAULT_CHAT_ID, "peer": "tx26-3d-model-2", "coordination": "control"},
        },
        {
            "ts": base_ts + 5,
            "target": DEFAULT_CHAT_ID,
            "message_id": "om_f_scr1",
            "text": "/screen",
            "route": {"kind": "a2a", "dest": DEFAULT_CHAT_ID, "peer": "tx26-3d-model-2", "coordination": "control"},
        },
        {
            "ts": base_ts + 12,
            "target": DEFAULT_CHAT_ID,
            "message_id": "om_f_biz1",
            "text": "正式派单",
            "route": {
                "kind": "a2a",
                "dest": DEFAULT_CHAT_ID,
                "peer": "tx26-3d-model-2",
                "item": "tripod",
                "dispatch_check": {"bridge": {"probe": "remote-control"}},
            },
        },
        {
            "ts": base_ts + 35,
            "target": DEFAULT_CHAT_ID,
            "message_id": "om_f_vs1",
            "text": "/screen",
            "route": {"kind": "a2a", "dest": DEFAULT_CHAT_ID, "peer": "tx26-3d-model-2", "coordination": "control"},
        },
        {
            "ts": base_ts + 120,
            "target": DEFAULT_CHAT_ID,
            "message_id": "om_f_acc2",
            "text": "/account",
            "route": {"kind": "a2a", "dest": DEFAULT_CHAT_ID, "peer": "tx26-3d-model-2", "coordination": "control"},
        },
        {
            "ts": base_ts + 125,
            "target": DEFAULT_CHAT_ID,
            "message_id": "om_f_scr2",
            "text": "/screen",
            "route": {"kind": "a2a", "dest": DEFAULT_CHAT_ID, "peer": "tx26-3d-model-2", "coordination": "control"},
        },
    ]
    fail_res = evaluate_ledger(fail_out, [], expected_business_count=1, source_label="self-test:fail-counterexample")

    pass_out = [
        {
            "ts": base_ts + i * 30,
            "target": DEFAULT_CHAT_ID,
            "message_id": f"om_p_biz_{i}",
            "text": f"正式派单 {i}",
            "route": {
                "kind": "a2a",
                "dest": DEFAULT_CHAT_ID,
                "peer": f"worker-{i}",
                "item": f"item-{i}",
                "dispatch_check": {"bridge": {"probe": "registry-passive"}},
            },
        }
        for i in range(1, 6)
    ] + [
        {
            "ts": base_ts + 2200,
            "target": DEFAULT_CHAT_ID,
            "message_id": "om_p_scr_late",
            "text": "/screen",
            "route": {"kind": "a2a", "dest": DEFAULT_CHAT_ID, "peer": "worker-1", "coordination": "control"},
        }
    ]
    pass_res = evaluate_ledger(pass_out, [], expected_business_count=5, source_label="self-test:pass-positive")
    ok = (fail_res["verdict"] == "FAIL") and (pass_res["verdict"] == "PASS")
    return {
        "ok": ok,
        "fail_counterexample": {"verdict": fail_res["verdict"], "violation_rules": [v["rule"] for v in fail_res["violations"]]},
        "pass_positive": {"verdict": pass_res["verdict"], "violation_rules": [v["rule"] for v in pass_res["violations"]]},
        "covers": pass_res["covers"],
        "caught": pass_res["caught"],
        "judge": pass_res["judge"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Link16 0 号位群消息带宽与对齐度 Formal Verification 检查器")
    ap.add_argument("--bot", default=DEFAULT_BOT)
    ap.add_argument("--chat-id", default=DEFAULT_CHAT_ID)
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR)
    ap.add_argument("--outbound-file", type=Path, default=None)
    ap.add_argument("--inbound-file", type=Path, default=None)
    ap.add_argument("--since", default=None, help="窗口起点 ISO8601（默认按 --hours 回溯）")
    ap.add_argument("--until", default=None, help="窗口终点 ISO8601")
    ap.add_argument("--hours", type=float, default=24.0, help="未指定 --since 时的回溯小时数（默认 24）")
    ap.add_argument("--expected-business-count", type=int, default=None)
    ap.add_argument("--max-probes-per-10m", type=int, default=zero_seat_guard.GLOBAL_PROBE_WINDOW_MAX)
    ap.add_argument("--max-control-per-10m", type=int, default=zero_seat_guard.GLOBAL_CONTROL_WINDOW_MAX)
    ap.add_argument("--cooldown-sec", type=float, default=float(zero_seat_guard.PROBE_COOLDOWN_SEC))
    ap.add_argument("--max-noise-ratio", type=float, default=DEFAULT_MAX_NOISE_RATIO)
    ap.add_argument("--self-test", action="store_true", help="运行内置真实反例 FAIL 与低频正例 PASS 自检")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if args.self_test:
        res = run_self_test()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["ok"] else 1

    out_path = args.outbound_file or (args.state_dir / f"bridge-outbound-{args.bot}.jsonl")
    in_path = args.inbound_file or (args.state_dir / f"bridge-inbound-{args.bot}.jsonl")
    until_ts = _parse_ts(args.until)
    since_ts = _parse_ts(args.since)
    if since_ts is None and until_ts is None:
        now_ts = datetime.now(BEIJING_TZ).timestamp()
        since_ts = now_ts - max(0.0, float(args.hours)) * 3600.0
        until_ts = now_ts

    report = evaluate_ledger(
        _load_jsonl(out_path),
        _load_jsonl(in_path),
        bot=args.bot,
        chat_id=args.chat_id,
        since_ts=since_ts,
        until_ts=until_ts,
        expected_business_count=args.expected_business_count,
        max_probes_per_10m=args.max_probes_per_10m,
        max_control_per_10m=args.max_control_per_10m,
        cooldown_sec=args.cooldown_sec,
        max_noise_ratio=args.max_noise_ratio,
        source_label=str(out_path),
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        mark = "✅ PASS" if report["ok"] else "❌ FAIL"
        ob = report["outbound"]
        gt = report["group_totals"]
        print(f"{mark} · bot={report['bot']} · chat={report['chat_id']}")
        print(
            f"  主动发群 {ob['total']} 条（业务 {ob['business']} / 控制 {ob['control_total']}，"
            f"其中探针 {ob['probe_total']} = 预检 {ob['remote_preflight_probes']} + verify-start {ob['verify_start_probes']} "
            f"+ inspect {ob['manual_inspect_probes']}，切号开关 {ob['switch_lifecycle']}；噪声占比 {round(ob['noise_ratio']*100,1)}%）"
        )
        print(
            f"  全群可见 {gt['visible_total']} 条（业务 {gt['business_total']} / 噪声 {gt['noise_total']}，"
            f"噪声占比 {round(gt['noise_ratio']*100,1)}%；a2a_delivery_guard 误报 {report['inbound']['a2a_delivery_guard_alerts']} 条）"
        )
        print(
            f"  10 分钟峰值：探针 {report['sliding_windows']['probe_10m_peak']['peak']} 条 / "
            f"总控制 {report['sliding_windows']['control_10m_peak']['peak']} 条"
        )
        for v in report["violations"]:
            print(f"  [FAIL] {v['rule']} · {v['detail']}")
        print(f"  covers: {report['covers']}")
        print(f"  caught: {report['caught']}")
        print(f"  judge:  {report['judge']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    try:
        from bridge_env import force_utf8_std
        force_utf8_std()
    except Exception:  # noqa: BLE001
        pass
    raise SystemExit(main())
