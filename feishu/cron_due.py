"""Durable due occurrences in the existing Inbox; no second dispatch queue."""
import hashlib
import json
import time
from contextlib import nullcontext

from bridge_inbox import Inbox, RetryableHandoffError
import cron_delivery
import session_clear
import turn_delivery_guard
import turn_recovery

MAX_STARTS = 3
RETRY_SEC = 20
NETWORK_RETRY_SEC = 60
MAX_AGE_SEC = 24 * 60 * 60
ALERT_RETRY_BACKOFF_SEC = 60.0
_ALERT_RETRY_AFTER = {}


def spec(job):
    fields = {k: job.get(k, default) for k, default in (
        ('name', None), ('bot', None), ('prompt', None), ('cron', None),
        ('tz', 'Asia/Shanghai'))}
    fields['fresh_session'] = job.get('fresh_session') is True
    fields['clear_before'] = job.get('clear_before') is True
    guard_cmd = str(job.get('clear_guard_cmd') or '').strip()
    if guard_cmd:
        fields['clear_guard_cmd'] = guard_cmd
    return fields


def _idle_session(fb, bot, inbox):
    name = bot['name']
    path = fb.STATE_DIR / f'bridge-session-{name}.json'
    try:
        rec = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        rec = {}
    if not isinstance(rec, dict):
        raise RuntimeError('会话绑定无法确认')
    codex = fb.agent_runtime.uses_app_server(bot)
    native = fb._codex_startup_record(bot) if codex else {}
    if inbox.has_session_reset_blockers(native.get('thread_id')):
        raise RuntimeError('当前会话有待处理或尚未确认的消息')
    if fb.bridge_outbox.picker_load(str(fb.STATE_DIR), name):
        raise RuntimeError('当前会话正在等待用户选择')
    windows = fb.wmux_session.workspaces()
    window = next((w for w in windows if w.get('id') == rec.get('workspace_id')), None)
    if window is None and any(w.get('name') == f'bot-{name}' for w in windows):
        raise RuntimeError('存在未绑定的同名工作区')
    if rec.get('pending_launch'):
        raise RuntimeError('旧会话仍在启动')
    if window is None and not rec.get('workspace_id'):
        return rec, native
    if (rec.get('profile') != fb.agent_runtime.profile_name(bot, required=True)
            or not rec.get('pty') or (window and rec['pty'] not in (window.get('ptyIds') or []))):
        raise RuntimeError('旧会话账号、工作区或终端绑定不一致')
    if window is None and fb._release_exited_session_unlocked(bot, release=False):
        return rec, native
    state = fb.bridge_activity.read_activity(fb.STATE_DIR, bot)
    if state.get('state') != 'idle':
        raise RuntimeError(f"旧会话尚未确认空闲：{state.get('reason', state.get('state'))}")
    if codex and not native.get('worker_pid'):
        raise RuntimeError('缺少旧 Codex worker 身份')
    return rec, native


def _close_for_fresh_session(fb, bot, job, inbox, log):
    name = bot['name']
    rec, native = _idle_session(fb, bot, inbox)
    old_ws = rec.get('workspace_id')
    lock = (fb.bridge_injection.injection_lock(fb.STATE_DIR, 'tui-inject', old_ws, timeout=1)
            if old_ws else nullcontext())
    with lock:
        if (rec, native) != _idle_session(fb, bot, inbox):
            raise RuntimeError('关闭前会话绑定已变化')
        processes = {}
        if native.get('worker_pid') and old_ws:
            rows = fb.kimi_process.inventory()
            pids = {native.get(k) for k in ('worker_pid', 'observer_pid', 'tui_pid')}
            processes = fb.kimi_process.descendants(rows, {r['pid']: r for r in rows if r['pid'] in pids})
        start(fb, bot, job)
        fb._close_session_unlocked(bot)  # Verifies Wmux closure and reaps any owned Kimi worker.
        if processes:
            deadline = time.monotonic() + 15
            while any(processes.get(r['pid'], {}).get('birth') == r['birth']
                      for r in fb.kimi_process.inventory() if r['pid'] in processes):
                if time.monotonic() >= deadline:
                    raise RuntimeError('旧 Codex 进程尚未退出')
                time.sleep(.25)
        fb._merge_session(name, {'workspace_id': None, 'pty': None, 'jsonl': None,
                                 'daemon_fp': None, 'pending_launch': None, 'runtime_processes': None})
        fb.clear_codex_thread(name)
        fb.bridge_outbox.pending_clear(str(fb.STATE_DIR), name)
        fb.session_work.clear(name, fb.STATE_DIR)
        inbox.due_update(job['_due_id'], session_reset=True)
        log(f"due[{job['_due_id']}] 已确认旧会话关闭，准备启动新会话")


def _clear_for_fresh_context(fb, bot, job, inbox, log):
    res = session_clear.clear_session_context(
        fb,
        bot,
        require_idle=True,
        guard_cmd=job.get('clear_guard_cmd') or None,
        reason=f"cron:{job.get('name') or 'job'}",
    )
    if job.get('_due_id'):
        inbox.due_update(job['_due_id'], context_cleared=True)
    if res.get('cleared'):
        flag = ((res.get('guard') or {}).get('flag') or 'idle')
        log(f"due[{job.get('_due_id') or job.get('name')}] 已执行 /clear 清空上下文（runtime={res.get('runtime')} flag={flag}）")
    else:
        log(f"due[{job.get('_due_id') or job.get('name')}] 当前无活跃会话，跳过 /clear 直接启动")
    return res


def _require_proxy_egress_for_cold_start(fb, bot, *, fresh=False, pending_launch=False):
    if pending_launch:
        return
    nr = getattr(fb, 'network_route', None)
    diag_fn = getattr(nr, 'diagnose_proxy_egress', None)
    overseas_fn = getattr(getattr(fb, 'agent_runtime', None), 'uses_overseas_proxy', None)
    if not callable(diag_fn) or not callable(overseas_fn) or not overseas_fn(bot):
        return
    needs_cold = bool(fresh)
    if not needs_cold:
        reuse_fn = getattr(fb, '_reuse_check', None)
        if not callable(reuse_fn):
            return
        try:
            rec = fb.load_session(bot['name'])
            reusable, _, _ = reuse_fn(bot, rec)
        except Exception:
            return
        needs_cold = not reusable
    if not needs_cold:
        return
    egress = diag_fn()
    if not isinstance(egress, dict) or egress.get('ok') is not False:
        return
    if egress.get('kind') == 'port_down':
        ensure_fn = getattr(nr, 'ensure_agent_proxy', None)
        if callable(ensure_fn):
            res = ensure_fn(apply=True)
            if isinstance(res, dict) and res.get('status') in {'listening', 'recovered'}:
                egress = diag_fn(res.get('proxy'))
                if isinstance(egress, dict) and egress.get('ok') is True:
                    return
    exc_cls = getattr(nr, 'AgentProxyUnavailable', RuntimeError)
    raise exc_cls(egress.get('detail') or '网络/代理故障：本地代理出口不可达，请检查 VPN 节点后重试')


def start_session(fb, bot, job, log):
    """Use the same start and launch recovery ledger for both session modes."""
    pending_launch = resume(fb, bot, job)
    fresh = job.get('fresh_session') is True
    clear_before = job.get('clear_before') is True
    _require_proxy_egress_for_cold_start(fb, bot, fresh=fresh, pending_launch=pending_launch)
    if fresh and not pending_launch:
        inbox = Inbox(fb.STATE_DIR, bot['name'])
        context = json.loads(inbox.get(job['_due_id'])['schedule'])
        if context.get('session_reset'):
            if (fb.load_session(bot['name']) or {}).get('workspace_id'):
                raise RuntimeError('旧会话关闭后已有其他启动，新任务不接管或再关闭该会话')
            start(fb, bot, job)
        else:
            _close_for_fresh_session(fb, bot, job, inbox, log)
    elif clear_before and not pending_launch:
        inbox = Inbox(fb.STATE_DIR, bot['name'])
        row = inbox.get(job['_due_id']) if job.get('_due_id') else None
        context = json.loads(row['schedule']) if row else {}
        if not context.get('context_cleared'):
            _clear_for_fresh_context(fb, bot, job, inbox, log)
        start(fb, bot, job)
    else:
        start(fb, bot, job)
    binding = ensure(fb, bot, job)
    if fresh and not pending_launch and not binding[2]:
        raise RuntimeError('本次未创建新会话，等待核对绑定')
    return binding


def start(fb, bot, job):
    """Reserve a startup attempt under the lifecycle lock."""
    if job.get('_due_id'):
        inbox = Inbox(fb.STATE_DIR, bot['name'])
        row = inbox.get(job['_due_id'])
        if not row or json.loads(row['schedule'])['profile'] != fb.agent_runtime.profile_name(bot, required=True):
            raise RuntimeError('到点任务账号已变化，不启动')
        if not inbox.due_start(job['_due_id'], MAX_STARTS):
            raise RuntimeError('到点任务已取消、未到重试时间或达到启动上限')


def _activity_summary(activity=None, pty_status=None):
    act = activity if isinstance(activity, dict) else {}
    state = str(act.get('state') or '').strip().lower()
    reason = str(act.get('reason') or '').strip()
    tool_running = bool(act.get('tool_running'))
    if state == 'compacting' or 'compacting' in reason.lower() or '压缩上下文' in reason:
        return {'busy': True, 'activity_state': 'compacting', 'tool_running': False, 'activity_detail': '正在整理上下文'}
    if state == 'active':
        detail = '当前回合工具执行中' if tool_running else '当前回合执行中'
        return {'busy': True, 'activity_state': 'active', 'tool_running': tool_running, 'activity_detail': detail}
    if state == 'waiting':
        return {'busy': True, 'activity_state': 'waiting', 'tool_running': False, 'activity_detail': '等待确认上一条任务'}
    if state == 'idle':
        return {'busy': False, 'activity_state': 'idle', 'tool_running': False, 'activity_detail': ''}
    pty_norm = str(pty_status or '').strip().lower()
    if pty_norm in ('busy', 'active', 'running', 'working'):
        return {'busy': True, 'activity_state': 'active', 'tool_running': False, 'activity_detail': '当前回合执行中'}
    return {'busy': False, 'activity_state': '', 'tool_running': False, 'activity_detail': ''}


def _local_turn_active(fb, bot):
    try:
        route = turn_delivery_guard.read_route(fb.STATE_DIR, bot['name'])
    except Exception:
        return False
    return isinstance(route, dict) and route.get('active') is True


def _runtime_label(fb, bot):
    try:
        return str(fb.agent_runtime.runtime_name(bot) or '')
    except Exception:
        return str((bot or {}).get('agent') or '')


def _clean_reason(reason):
    text = str(reason or '').strip()
    replacements = {
        'compacting context': '窗口正在整理上下文',
        '尚未取得原生接收回执': '消息已发到窗口，等待会话开始处理',
        '原生会话忙或状态未知，等待接收回执，不重复提交': '窗口正在忙碌中，消息已发过去并正在排队',
        '进程在启动事务中断，结果未知；不盲目重建': '进程在启动阶段中断，已停止自动重建以防重复执行',
    }
    if text in replacements:
        text = replacements[text]
    text = text.replace('结果未知', '状态中断').replace('状态未知', '暂未确认空闲').replace('未知', '暂不可读')
    text = text.replace('⚠️', '').replace('！', '。').replace('!', '')
    return text.strip(' 。')


def record_queue_state(fb, bot, due_id, *, submitted, activity=None, pty_status=None,
                       ws=None, pty=None, status=None, phase=None):
    if not due_id:
        return None
    inbox = Inbox(fb.STATE_DIR, bot['name'])
    row = inbox.get(due_id)
    if not row or not row.get('schedule'):
        return None
    context = json.loads(row['schedule'])
    prev = context.get('queue') if isinstance(context.get('queue'), dict) else {}
    summary = _activity_summary(activity, pty_status)
    pos = inbox.queue_position(due_id)
    now = time.time()
    is_submitted = bool(submitted or prev.get('submitted'))
    window_busy = bool(summary['busy'])
    if status is None:
        if is_submitted:
            status = 'queued_in_busy_window' if window_busy else 'submitted_to_window'
        else:
            status = 'waiting_idle_window' if window_busy else 'retrying_delivery'
    queue_obj = {
        'status': status,
        'job_name': (context.get('job') or {}).get('name') or '',
        'stamp': context.get('stamp') or '',
        'bot': bot['name'],
        'runtime': _runtime_label(fb, bot),
        'submitted': is_submitted,
        'submitted_at': prev.get('submitted_at') or (now if is_submitted else None),
        'window_busy': window_busy,
        'activity_state': summary['activity_state'] or prev.get('activity_state') or '',
        'tool_running': bool(summary['tool_running']),
        'activity_detail': summary['activity_detail'] or (prev.get('activity_detail') if window_busy else ''),
        'queue_position': pos['queue_position'],
        'queued_ahead': pos['queued_ahead'],
        'pending_total': pos['pending_total'],
        'workspace_id': ws or prev.get('workspace_id'),
        'pty': pty or prev.get('pty'),
        'updated_at': now,
    }
    resolved_phase = phase
    if resolved_phase is None and is_submitted:
        resolved_phase = 'queued' if window_busy else 'submitted'
    inbox.due_update(due_id, phase=resolved_phase, queue=queue_obj)
    return queue_obj


def refresh_queue_state(fb, bot, inbox, row):
    if not row or not row.get('schedule'):
        return None
    try:
        activity = fb.bridge_activity.read_activity(fb.STATE_DIR, bot)
    except Exception:
        return None
    if not isinstance(activity, dict) or activity.get('state') not in ('active', 'waiting', 'idle', 'compacting'):
        return None
    context = json.loads(row['schedule'])
    prev = context.get('queue') if isinstance(context.get('queue'), dict) else {}
    submitted = bool(
        prev.get('submitted')
        or (row['state'] in ('awaiting_confirmation', 'uncertain') and int(row.get('attempts') or 0) >= 1 and not row.get('retry_safe'))
    )
    return record_queue_state(
        fb, bot, row['id'],
        submitted=submitted,
        activity=activity,
        ws=prev.get('workspace_id'),
        pty=prev.get('pty'),
        phase=context.get('phase'),
    )


def queue_snapshot(fb, bot, inbox, row, *, allow_local_route=True):
    context = json.loads(row['schedule']) if row.get('schedule') else {}
    saved = context.get('queue') if isinstance(context.get('queue'), dict) else {}
    pos = inbox.queue_position(row['id'])
    err = str(row.get('error') or '')
    submitted = bool(
        saved.get('submitted')
        or (row['state'] in ('awaiting_confirmation', 'uncertain') and int(row.get('attempts') or 0) >= 1 and not row.get('retry_safe'))
    )
    local_busy = _local_turn_active(fb, bot) if allow_local_route else False
    saved_act = str(saved.get('activity_state') or '').strip().lower()
    err_busy = any(k in err.lower() for k in ('compacting', '尚未确认空闲', '待处理或尚未确认的消息', '等待用户选择', '窗口正在执行', '窗口正在整理', '窗口正在等待', '原生会话忙'))
    window_busy = bool(saved.get('window_busy') or saved_act in ('active', 'waiting', 'compacting') or local_busy or err_busy)
    act_state = saved_act or ('compacting' if 'compacting' in err.lower() else ('active' if window_busy else 'idle'))
    tool_running = bool(saved.get('tool_running'))
    act_detail = str(saved.get('activity_detail') or '').strip()
    if window_busy and not act_detail:
        if act_state == 'compacting':
            act_detail = '正在整理上下文'
        elif act_state == 'waiting':
            act_detail = '等待确认上一条任务'
        else:
            act_detail = '当前回合工具执行中' if tool_running else '当前回合执行中'
    if context.get('phase') == 'stopped' or row['state'] == 'failed':
        status = 'stopped'
    elif submitted:
        status = 'queued_in_busy_window' if window_busy else 'submitted_to_window'
    elif window_busy or saved.get('status') == 'waiting_idle_window':
        status = 'waiting_idle_window'
    else:
        status = 'retrying_delivery'
    return {
        'id': row['id'],
        'status': status,
        'job_name': (context.get('job') or {}).get('name') or saved.get('job_name') or '',
        'stamp': context.get('stamp') or saved.get('stamp') or '',
        'bot': bot['name'],
        'runtime': saved.get('runtime') or _runtime_label(fb, bot),
        'submitted': submitted,
        'submitted_at': saved.get('submitted_at'),
        'window_busy': window_busy,
        'activity_state': act_state,
        'tool_running': tool_running,
        'activity_detail': act_detail,
        'queue_position': pos['queue_position'],
        'queued_ahead': pos['queued_ahead'],
        'pending_total': pos['pending_total'],
        'attempts': int(row.get('attempts') or 0),
        'starts': int(context.get('starts') or 0),
        'workspace_id': saved.get('workspace_id'),
        'pty': saved.get('pty'),
        'error': err,
        'updated_at': saved.get('updated_at') or float(row.get('updated') or 0),
    }


def format_notice(snapshot, reason='', *, pending=True):
    name = snapshot.get('job_name') or 'job'
    stamp = snapshot.get('stamp') or ''
    pos = int(snapshot.get('queue_position') or 1)
    status = snapshot.get('status') or ('retrying_delivery' if pending else 'stopped')
    detail = snapshot.get('activity_detail') or '当前回合执行中'
    clean = _clean_reason(reason or snapshot.get('error') or '')
    if not pending or status == 'stopped':
        why = clean or '达到自动投递上限'
        return f"定时任务 {name}（{stamp}）自动投递已停止：{why}。原任务与现场记录已保留，请按记录排查后恢复。"
    if status == 'queued_in_busy_window':
        return (
            f"🕒 定时任务 {name}（{stamp}）已发到窗口，正在排队。"
            f"窗口正在忙碌中（{detail}），消息已发过去并排在队列第 {pos} 位，当前任务完成后会自动执行并回复，不用重发。"
        )
    if status == 'waiting_idle_window':
        return (
            f"🕒 定时任务 {name}（{stamp}）已登记，正在排队等待窗口空闲后发送。"
            f"窗口正在忙碌中（{detail}），任务排在待投递队列第 {pos} 位，当前任务完成后会自动投递并回复，不用重发。"
        )
    if status == 'submitted_to_window':
        return (
            f"🕒 定时任务 {name}（{stamp}）消息已发到窗口，正在排队等待执行。"
            f"消息已提交到当前会话队列第 {pos} 位，智能体接手后会直接回复，不用重发。"
        )
    why = f"当前状态：{clean}。" if clean else ''
    return (
        f"🕒 定时任务 {name}（{stamp}）已保存，正在排队等待自动投递。"
        f"{why}任务排在队列第 {pos} 位，系统仍在按原记录自动重试投递，送达执行后会直接回复，不用重发。"
    )


def error(fb, bot, job, exc):
    if job.get('_due_id'):
        err_text = str(exc or '')
        busy_wait = any(k in err_text for k in ('尚未确认空闲', '待处理或尚未确认的消息', '等待用户选择'))
        proxy_wait = type(exc).__name__ == 'AgentProxyUnavailable' or '网络/代理故障' in err_text
        inbox = Inbox(fb.STATE_DIR, bot['name'])
        inbox.due_update(
            job['_due_id'], error=exc, delay=NETWORK_RETRY_SEC if proxy_wait else RETRY_SEC, phase='pending')
        if busy_wait:
            act_state = 'waiting' if '等待用户' in err_text else 'active'
            record_queue_state(
                fb, bot, job['_due_id'],
                submitted=False,
                activity={'state': act_state, 'reason': err_text},
                status='waiting_idle_window',
                phase='pending',
            )


def ensure(fb, bot, job):
    try:
        return fb._ensure_session_unlocked(bot)
    except RetryableHandoffError:
        # A typed pending launcher belongs to this attempt only if captured
        # while still holding the same lifecycle lock. Never adopt another one.
        if job.get('_due_id'):
            rec = fb.load_session(bot['name']) or {}
            if rec.get('pending_launch'):
                Inbox(fb.STATE_DIR, bot['name']).due_update(job['_due_id'], launch={
                    k: rec.get(k) for k in ('workspace_id', 'pty', 'profile', 'pending_launch')})
        raise


def resume(fb, bot, job):
    if not job.get('_due_id'):
        return False
    row = Inbox(fb.STATE_DIR, bot['name']).get(job['_due_id'])
    launch = json.loads(row['schedule']).get('launch')
    if not launch:
        return False
    rec = fb.load_session(bot['name']) or {}
    if any(rec.get(k) != v for k, v in launch.items()):
        raise RuntimeError('待启动工作区绑定已变化，不接管或重建')
    return True


def _alert(fb, bot, inbox, row, reason, log, *, pending=False):
    context = json.loads(row['schedule'])
    notice_key = 'pending_notice' if pending else 'notice'
    if context.get('notice') or context.get(notice_key):
        return
    if not pending:
        inbox.due_update(row['id'], error=reason, failed=True, phase='stopped')
    if inbox.get(row['id'])['state'] in ('done', 'cancelled'):
        return
    backoff_key = (bot['name'], row['id'], notice_key)
    now_mono = time.monotonic()
    if ALERT_RETRY_BACKOFF_SEC > 0 and now_mono < _ALERT_RETRY_AFTER.get(backoff_key, 0.0):
        return
    kind = 'cron-pending' if pending else 'cron-alert'
    key = hashlib.sha256(f"{kind}:{bot['name']}:{row['id']}".encode()).hexdigest()[:40]
    target = fb.load_owner(bot['name'])
    if not target:
        log(f"due[{row['id']}] 告警待送：缺 owner；{reason}")
        return
    snapshot = queue_snapshot(fb, bot, inbox, row, allow_local_route=pending)
    if not pending:
        snapshot['status'] = 'stopped'
    message = format_notice(snapshot, reason, pending=pending)
    try:
        if hasattr(fb, '_send_owner_card_message'):
            sent = fb._send_owner_card_message(
                bot['app_id'], bot['app_secret'], target, message,
                bot_name=bot['name'], message_uuid=key,
            )
        elif hasattr(fb, '_send_interactive_message') and hasattr(fb, '_card_payload'):
            payload = fb._card_payload(message, bot_name=bot['name'])
            sent = fb._send_interactive_message(
                bot['app_id'], bot['app_secret'], target, payload, message_uuid=key,
            )
        else:
            raise RuntimeError('feishu_bridge 缺少交互卡片发送接口，拒绝向主人降级纯文本')
        if sent:
            _ALERT_RETRY_AFTER.pop(backoff_key, None)
            inbox.due_update(row['id'], queue=snapshot, **{notice_key: sent})
        else:
            if ALERT_RETRY_BACKOFF_SEC > 0:
                _ALERT_RETRY_AFTER[backoff_key] = time.monotonic() + ALERT_RETRY_BACKOFF_SEC
            log(f"due[{row['id']}] 告警发送未确认")
    except Exception as exc:
        if ALERT_RETRY_BACKOFF_SEC > 0:
            _ALERT_RETRY_AFTER[backoff_key] = time.monotonic() + ALERT_RETRY_BACKOFF_SEC
        detail = str(exc).strip()[:120]
        suffix = f": {detail}" if detail else ""
        log(f"due[{row['id']}] 告警待重试：{type(exc).__name__}{suffix}")


def alert_pending(fb, bot, log):
    """Receipt monitoring independent of cron startup, terminal reads and locks."""
    inbox = Inbox(fb.STATE_DIR, bot['name'])
    for row in inbox.due_rows():
        if row['state'] not in {'scheduled', 'awaiting_confirmation', 'uncertain'}:
            continue
        if json.loads(row['schedule']).get('phase') == 'stopped':
            continue  # The terminal failure notice owns this state, never claim recovery continues.
        if time.time() - row['received'] >= cron_delivery.INBOUND_ACK_ALERT_SEC:
            _alert(fb, bot, inbox, row, row['error'] or '', log, pending=True)


def _dead_submission_reason(fb, bot, row):
    if not row or not row.get('payload'):
        return None
    try:
        payload = json.loads(row['payload'])
    except (ValueError, TypeError):
        return None
    sched = payload.get('scheduled') if isinstance(payload, dict) else None
    if not isinstance(sched, dict):
        return None
    ws = sched.get('workspace_id')
    pty = sched.get('pty')
    saved_fp = sched.get('daemon_fp')
    if not ws and not saved_fp:
        return None
    cur_fp = cron_delivery.current_daemon_fp(fb)
    if saved_fp and cur_fp and cur_fp != saved_fp:
        return 'Wmux 已重启，原定时投递所在会话已结束且未取得确认；不重复补发该次，后续定时恢复正常启动'
    if ws and cur_fp:
        try:
            rec = fb.load_session(bot['name']) or {}
        except Exception:
            rec = {}
        rec_fp = rec.get('daemon_fp') if isinstance(rec, dict) else None
        if isinstance(rec, dict) and rec.get('workspace_id') == ws and isinstance(rec_fp, str) and rec_fp and rec_fp != cur_fp:
            return 'Wmux 已重启，原定时投递所在会话已结束且未取得确认；不重复补发该次，后续定时恢复正常启动'
    wmux_session = getattr(fb, 'wmux_session', None)
    ws_fn = getattr(wmux_session, 'workspaces', None)
    if ws and callable(ws_fn):
        try:
            windows = ws_fn()
        except Exception:
            windows = None
        if isinstance(windows, list):
            match = next((w for w in windows if isinstance(w, dict) and w.get('id') == ws), None)
            if match is None:
                return '原定时投递所在 Wmux 工作区已关闭，无法再取得确认；不重复补发该次，后续定时恢复正常启动'
            ptys = match.get('ptyIds')
            if pty and isinstance(ptys, list) and pty not in ptys:
                return '原定时投递所在 Wmux 终端已关闭，无法再取得确认；不重复补发该次，后续定时恢复正常启动'
    return None


def process(fb, bot, jobs, fire, log):
    inbox = Inbox(fb.STATE_DIR, bot['name'])
    if turn_recovery.blocked(fb, bot):
        return  # Preserve all occurrences and budgets; no per-occurrence alerts.
    rows = sorted(
        inbox.due_rows(),
        key=lambda r: 0 if r['state'] in ('awaiting_confirmation', 'uncertain') else 1,
    )
    for row in rows:
        context = json.loads(row['schedule'])
        job = next((j for j in jobs if j.get('bot') == bot['name']
                    and j.get('name') == context['job']['name']), None)
        if (not job or not job.get('enabled', True) or spec(job) != spec(context['job'])
                or fb.agent_runtime.profile_name(bot, required=True) != context['profile']):
            inbox.scheduled_cancel(row['id'], '任务关闭、配置或账号变化，旧到点任务取消')
            continue
        if context.get('notice'):
            continue
        if context.get('phase') == 'stopped' or row['state'] == 'failed':
            _alert(fb, bot, inbox, row, row['error'] or '恢复已停止', log)
            continue
        if time.time() - row['received'] >= MAX_AGE_SEC:
            _alert(fb, bot, inbox, row, row['error'] or '已延期24小时', log)
            continue
        if row['state'] in ('awaiting_confirmation', 'uncertain'):
            if fb.agent_runtime.runtime_name(bot) == 'codex':
                try:
                    with fb.bridge_injection.injection_lock(fb.STATE_DIR, 'ensure-session', bot['name'], timeout=1):
                        cron_delivery.confirm(fb, bot, job, row, timeout=0)
                except Exception as exc:
                    inbox.scheduled_error(row['id'], exc)
            current = inbox.get(row['id'])
            if cron_delivery.accepted(current):
                log(f"due[{row['id']}] 原生接收已确认")
            elif current['attempts'] >= cron_delivery.MAX_SUBMITS:
                _alert(fb, bot, inbox, current, current['error'] or '提交重试已达上限', log)
            elif (dead_reason := _dead_submission_reason(fb, bot, current)):
                _alert(fb, bot, inbox, current, dead_reason, log)
            else:
                refresh_queue_state(fb, bot, inbox, current)
            continue
        if context['phase'] == 'starting':
            _alert(fb, bot, inbox, row, '进程在启动阶段中断，已停止自动重建以防重复执行', log)
            continue
        if context['starts'] >= MAX_STARTS:
            _alert(fb, bot, inbox, row, row['error'] or '启动已达3次上限', log)
            continue
        if row['retry_at'] > time.time():
            continue
        # Preserve the original due minute, even if the retry occurs tomorrow.
        attempt = dict(job, _due_id=row['id'], _scheduled_stamp=context['stamp'])
        try:
            fire(attempt)
        except Exception as exc:
            error(fb, bot, attempt, exc)
        current = inbox.get(row['id'])
        if current['state'] == 'scheduled':
            err_text = str(current.get('error') or '')
            delay = NETWORK_RETRY_SEC if '网络/代理故障' in err_text else RETRY_SEC
            inbox.due_update(row['id'], delay=delay, phase='pending')
        elif cron_delivery.accepted(current):
            log(f"due[{row['id']}] 原生接收已确认")
