"""Due work survives busy periods/restart without replaying ambiguous input."""
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import bridge_cron as cron
import bridge_inbox
import cron_due as due
import feishu_bridge as REAL_FB
from tests.test_cron_session_reuse import scene

DELIVER = cron._deliver


@pytest.fixture
def scheduled(scene, monkeypatch):
    due._ALERT_RETRY_AFTER.clear()
    s = scene
    s.fb.bridge_inbox = bridge_inbox
    s.fb.load_owner = Mock(return_value='owner')
    s.fb.load_session = Mock(return_value={})
    s.fb._send_owner_card_message = Mock(return_value='alert-id')
    s.fb._send_text_message = Mock(side_effect=AssertionError('owner cron alert must use interactive card'))
    s.bot.update(app_id='test', app_secret='test')
    s.job.update(cron='0 0 * * *', enabled=True, _scheduled_stamp='2026-11-05 00:00')
    s.inbox = bridge_inbox.Inbox(s.fb.STATE_DIR, s.bot['name'])
    s.row = s.inbox.due_register(s.job, '2026-11-05 00:00', 'test', cron._marker(s.job))
    monkeypatch.setattr(cron, '_deliver', DELIVER)
    s.fb._inject.side_effect = lambda *a, **k: s.inbox.confirm(a[2], 'native-thread') or True
    s.process = lambda: due.process(s.fb, s.bot, [s.job], cron.fire, lambda m: None)
    s.resume = lambda: s.inbox.due_update(s.row['id'], delay=0)
    return s


def test_restart_delivers_into_same_busy_session_once(scheduled):
    s = scheduled
    s.fb.bridge_activity.read_activity.return_value = {'state': 'active'}
    # A new Inbox/consumer after restart must neither lose nor dispatch this as a DM.
    fresh = bridge_inbox.Inbox(s.fb.STATE_DIR, 'target')
    fresh.recover()
    assert fresh.claim() is None
    s.resume()
    s.process()
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'done'
    assert s.inbox.get(s.row['id'])['attempts'] == 1
    assert s.fb._ensure_session_unlocked.call_count == 1
    assert s.fb._inject.call_count == 1
    assert s.fb._inject.call_args.args[:2] == ('pty', 'old')
    s.fb._close_session_unlocked.assert_not_called()


@pytest.fixture
def fresh_session(scheduled):
    s = scheduled
    s.job.update(name='daily-fresh', fresh_session=True)
    s.row = s.inbox.due_register(s.job, s.job['_scheduled_stamp'], 'test', cron._marker(s.job))
    s.fb.load_session = Mock(side_effect=lambda name: json.loads(s.path.read_text()) if s.path.exists() else {})
    s.fb.wmux_session.workspaces = Mock(side_effect=lambda: [
        {'id': 'old', 'name': 'bot-target', 'ptyIds': ['pty']}] if s.path.exists() else [])
    s.fb.bridge_outbox.picker_load = Mock(return_value=None)
    s.fb._codex_startup_record = Mock(return_value={'thread_id': 'old-thread', 'worker_pid': 1})
    s.fb.kimi_process = SimpleNamespace(inventory=Mock(return_value=[]), descendants=lambda rows, seeds: seeds)
    s.fb._close_session_unlocked.side_effect = lambda *args: s.events.append('close')
    s.fb._merge_session = Mock(side_effect=lambda *args: s.path.unlink(missing_ok=True))
    return s


@pytest.mark.parametrize('runtime', ['claude', 'codex', 'kimi', 'agy'])
def test_fresh_due_closes_before_opening_and_submitting_once(fresh_session, monkeypatch, runtime):
    s = fresh_session
    s.bot['agent'] = runtime
    if runtime == 'codex':
        def submit(fb, bot, job, pty, ws, marker):
            assert s.events == ['close', 'create']
            assert (ws, pty) == ('new', 'new-pty')
            s.inbox.track_scheduled(job['_due_id'], marker, 'new-thread', {'job': job['name']})
            assert s.inbox.scheduled_attempt(job['_due_id'])
            return s.inbox.confirm(marker, 'new-thread')
        monkeypatch.setattr(cron, '_deliver', submit)
    s.process()
    s.process()
    row = s.inbox.get(s.row['id'])
    assert row['state'] == 'done'
    assert row['attempts'] == 1
    assert s.events == ['close', 'create']
    assert json.loads(row['schedule'])['session_reset'] is True
    s.fb.clear_codex_thread.assert_called_once_with(s.bot['name'])
    s.fb.session_work.clear.assert_called_once()


@pytest.mark.parametrize('state', ['active', 'waiting', 'unknown'])
def test_fresh_due_waits_for_idle_without_spending_attempt(fresh_session, state):
    s = fresh_session
    s.fb.bridge_activity.read_activity.return_value = {'state': state}
    s.process()
    assert not s.events
    assert json.loads(s.inbox.get(s.row['id'])['schedule'])['starts'] == 0
    s.fb.bridge_activity.read_activity.return_value = {'state': 'idle'}
    s.resume()
    s.process()
    assert s.events == ['close', 'create']


def test_fresh_due_holds_work_during_unconfirmed_close(fresh_session):
    s = fresh_session
    s.fb._close_session_unlocked.side_effect = RuntimeError('workspace still present')
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'scheduled'
    assert s.path.exists()
    assert not s.events
    s.fb.clear_codex_thread.assert_not_called()
    s.fb._inject.assert_not_called()


def test_fresh_due_failed_launch_does_not_close_twice(fresh_session):
    s = fresh_session
    ensure = s.fb._ensure_session_unlocked.side_effect
    s.fb._ensure_session_unlocked.side_effect = RuntimeError('first launch failed')
    s.process()
    assert s.events == ['close']
    s.fb._ensure_session_unlocked.side_effect = ensure
    s.resume()
    s.process()
    assert s.events == ['close', 'create']
    assert s.inbox.get(s.row['id'])['state'] == 'done'


def test_fresh_due_keeps_a_different_session_after_failed_launch(fresh_session):
    s = fresh_session
    s.fb._ensure_session_unlocked.side_effect = RuntimeError('first launch failed')
    s.process()
    s.path.write_text(json.dumps({'workspace_id': 'owner-session', 'pty': 'owner-pty', 'profile': 'test'}))
    s.resume()
    s.process()
    assert s.events == ['close']
    assert s.inbox.get(s.row['id'])['state'] == 'scheduled'
    s.fb._inject.assert_not_called()


def test_delayed_cron_alert_is_read_free_once_and_does_not_stop_recovery(scheduled):
    import time
    s = scheduled
    s.inbox.due_update(s.row['id'], delay=30)
    with s.inbox.connect() as db:
        db.execute('UPDATE messages SET received=? WHERE id=?', (time.time() - 121, s.row['id']))
    before = s.inbox.get(s.row['id'])
    s.fb.bridge_activity.read_activity.side_effect = AssertionError('no runtime probe')
    for _ in range(2):
        due.alert_pending(s.fb, s.bot, lambda m: None)
    after = s.inbox.get(s.row['id'])
    s.fb._send_owner_card_message.assert_called_once()
    notice = s.fb._send_owner_card_message.call_args.args[3]
    assert '正在排队' in notice and '队列第 1 位' in notice and '不用重发' in notice
    for forbidden in ('⚠️', '!', '！', '未完成接收确认', '尚未取得原生接收回执', '未知'):
        assert forbidden not in notice
    assert json.loads(after['schedule'])['queue']['status'] == 'retrying_delivery'
    s.fb._send_text_message.assert_not_called()
    assert after['state'] == before['state']
    assert after['attempts'] == before['attempts']
    assert after['retry_at'] == before['retry_at']
    assert json.loads(after['schedule'])['pending_notice'] == 'alert-id'
    assert not json.loads(after['schedule']).get('notice')
    s.fb.bridge_activity.read_activity.side_effect = None
    s.resume()
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'done'
    assert s.inbox.get(s.row['id'])['attempts'] == 1
    assert s.fb._ensure_session_unlocked.call_count == 1
    assert s.fb._inject.call_count == 1
    assert s.fb._inject.call_args.args[:2] == ('pty', 'old')
    s.fb._close_session_unlocked.assert_not_called()


@pytest.mark.parametrize('runtime', ['claude', 'codex', 'kimi', 'agy'])
def test_start_failure_is_bounded_persisted_and_alerted_once(scheduled, runtime):
    s = scheduled
    s.bot['agent'] = runtime
    s.fb._ensure_session_unlocked.side_effect = RuntimeError('launcher failed')
    for _ in range(6):
        s.process()
        s.resume()
    row = s.inbox.get(s.row['id'])
    assert row['state'] == 'failed'
    assert json.loads(row['schedule'])['starts'] == 3
    assert s.fb._ensure_session_unlocked.call_count == 3
    s.fb._inject.assert_not_called()
    s.fb._send_owner_card_message.assert_called_once()
    assert 'launcher failed' in s.fb._send_owner_card_message.call_args.args[3]
    assert row['payload']


def test_start_fails_once_then_next_tick_receives_without_manual_resend(scheduled):
    s = scheduled
    create = s.fb._ensure_session_unlocked.side_effect
    s.fb._ensure_session_unlocked.side_effect = RuntimeError('first fails')
    s.process()
    s.resume()
    s.fb._ensure_session_unlocked.side_effect = create
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'done'
    assert json.loads(s.inbox.get(s.row['id'])['schedule'])['starts'] == 2
    s.fb._inject.assert_called_once()


def test_crash_in_start_transaction_is_not_blindly_recreated(scheduled):
    s = scheduled
    assert s.inbox.due_start(s.row['id'], due.MAX_STARTS)
    s.process()
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'failed'
    assert not s.events
    s.fb._send_owner_card_message.assert_called_once()


@pytest.mark.parametrize('change', ['disabled', 'prompt', 'profile', 'removed', 'stop'])
def test_changed_or_cancelled_work_never_resurrects(scheduled, change):
    s = scheduled
    if change == 'disabled':
        s.job['enabled'] = False
    elif change == 'prompt':
        s.job['prompt'] = 'changed'
    elif change == 'profile':
        s.fb.agent_runtime.profile_name = lambda *a, **k: 'other'
    elif change == 'stop':
        s.inbox.receive({'message': {'message_id': 'stop'}})
        s.inbox.cancel_before('stop')
    if change == 'removed':
        due.process(s.fb, s.bot, [], cron.fire, lambda m: None)
    else:
        s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'cancelled'
    assert not s.events


@pytest.mark.parametrize('runtime', ['claude', 'kimi'])
def test_transport_success_without_native_receipt_is_not_done_or_replayed(scheduled, runtime):
    s = scheduled
    s.bot['agent'] = runtime
    s.fb._inject.side_effect = None
    s.fb._inject.return_value = True
    s.process()
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'awaiting_confirmation'
    s.fb._inject.assert_called_once()
    # Late native evidence can finish exactly the original row.
    s.inbox.confirm(cron._marker(s.job), 'native-thread')
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'done'


def test_unknown_submission_does_not_restart_or_replay(scheduled, monkeypatch):
    s = scheduled
    s.bot['agent'] = 'codex'
    s.inbox.track_scheduled(s.row['id'], cron._marker(s.job), 'native', {'job': s.job['name']})
    s.inbox.scheduled_attempt(s.row['id'])
    monkeypatch.setattr(due.cron_delivery, 'confirm', Mock(side_effect=RuntimeError('unknown receipt')))
    s.process()
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'uncertain'
    assert not s.events
    s.fb._inject.assert_not_called()


def test_deferred_work_expires_alerts_once_and_keeps_prompt(scheduled):
    s = scheduled
    with s.inbox.connect() as db:
        db.execute('UPDATE messages SET received=received-? WHERE id=?', (due.MAX_AGE_SEC, s.row['id']))
    s.process()
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'failed'
    assert s.inbox.get(s.row['id'])['payload']
    s.fb._send_owner_card_message.assert_called_once()
    assert not s.events


def test_alert_http_retry_uses_same_idempotency_key(scheduled, monkeypatch):
    s = scheduled
    monkeypatch.setattr(due, 'ALERT_RETRY_BACKOFF_SEC', 0.0)
    s.inbox.due_start(s.row['id'], due.MAX_STARTS)
    s.fb._send_owner_card_message.side_effect = [None, 'ack']
    s.process()
    s.process()
    s.process()
    calls = s.fb._send_owner_card_message.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs['message_uuid'] == calls[1].kwargs['message_uuid']


def test_alert_failure_respects_backoff_and_uses_real_interactive_card(scheduled, monkeypatch):
    s = scheduled
    sent_cards = []
    monkeypatch.setattr(REAL_FB, 'STATE_DIR', s.fb.STATE_DIR)
    monkeypatch.setattr(REAL_FB, '_send_interactive_message',
                        lambda app_id, app_secret, target, payload, message_uuid=None:
                        sent_cards.append((app_id, app_secret, target, payload, message_uuid)) or 'om_card_due')
    s.fb._send_owner_card_message = Mock(side_effect=RuntimeError('transient network error'))
    logs = []
    s.inbox.due_start(s.row['id'], due.MAX_STARTS)
    due.process(s.fb, s.bot, [s.job], cron.fire, logs.append)
    due.process(s.fb, s.bot, [s.job], cron.fire, logs.append)
    assert s.fb._send_owner_card_message.call_count == 1
    assert any('transient network error' in m for m in logs)
    due._ALERT_RETRY_AFTER.clear()
    s.fb._send_owner_card_message = REAL_FB._send_owner_card_message
    due.process(s.fb, s.bot, [s.job], cron.fire, logs.append)
    assert len(sent_cards) == 1
    assert sent_cards[0][2] == 'owner'
    assert sent_cards[0][3].get('schema') == '2.0'
    assert sent_cards[0][4]
    assert json.loads(s.inbox.get(s.row['id'])['schedule'])['notice'] == 'om_card_due'


def test_tick_registers_all_bots_before_work_and_names_do_not_collide(scheduled, monkeypatch):
    s = scheduled
    other = dict(s.bot, name='other')
    other_job = dict(s.job, bot='other')
    s.fb.load_bots = lambda: [s.bot, other]
    monkeypatch.setattr(cron, 'load_jobs', lambda: [s.job, other_job])
    monkeypatch.setattr(cron, '_save_lastfire', lambda value: None)
    monkeypatch.setattr(cron, '_recover_pending', lambda jobs: None)
    monkeypatch.setattr(cron, 'datetime', SimpleNamespace(now=lambda tz: datetime(2026, 11, 5, 0, 0)))
    def process(fb, bot, jobs, fire, log):
        assert bridge_inbox.Inbox(fb.STATE_DIR, 'target').get(s.row['id'])
        assert bridge_inbox.Inbox(fb.STATE_DIR, 'other').get(s.row['id'])
    monkeypatch.setattr(due, 'process', process)
    lastfire = {}
    cron._tick(lastfire)
    cron._tick(lastfire)
    assert set(lastfire) == {'target:nightly', 'other:nightly'}
    assert len(bridge_inbox.Inbox(s.fb.STATE_DIR, 'other').due_rows()) == 1


def test_due_registration_commits_even_if_lastfire_write_crashes(scheduled, monkeypatch):
    s = scheduled
    monkeypatch.setattr(cron, 'load_jobs', lambda: [s.job])
    monkeypatch.setattr(cron, '_save_lastfire', Mock(side_effect=OSError('disk failure')))
    monkeypatch.setattr(cron, '_recover_pending', lambda jobs: None)
    monkeypatch.setattr(cron, 'datetime', SimpleNamespace(now=lambda tz: datetime(2026, 11, 5, 0, 0)))
    monkeypatch.setattr(due, 'process', lambda *a: None)
    cron._tick({})
    cron._tick({})
    assert len(s.inbox.due_rows()) == 1


@pytest.mark.parametrize('runtime', ['claude', 'codex', 'kimi', 'agy'])
def test_an_older_unconfirmed_occurrence_prevents_new_duplicate(scheduled, runtime):
    s = scheduled
    s.bot['agent'] = runtime
    s.inbox.track_scheduled('cron:nightly:2026-11-04 00:00', cron._marker(s.job), 'old', {'job': 'nightly'})
    s.process()
    assert not s.events
    assert json.loads(s.inbox.get(s.row['id'])['schedule'])['starts'] == 0


def test_codex_registration_reuses_due_stamp_after_midnight(scheduled, monkeypatch):
    s = scheduled
    monkeypatch.setattr(due.cron_delivery, '_binding', lambda *a: 'native')
    row = due.cron_delivery._register(s.fb, s.bot, dict(s.job, _scheduled_stamp='2026-11-05 00:00'),
                                      'new', 'new-pty', cron._marker(s.job))
    assert row['id'] == s.row['id']
    assert row['state'] == 'awaiting_confirmation'
    assert len(s.inbox.due_rows()) == 1


def test_late_old_prompt_cannot_confirm_a_new_occurrence(scheduled):
    s = scheduled
    s.fb._inject.side_effect = None
    s.process()
    previous = cron._marker(s.job, stamp='2026-11-04 00:00')
    assert not s.inbox.confirm(previous, 'old-thread')
    assert s.inbox.get(s.row['id'])['state'] == 'awaiting_confirmation'


def test_inbox_migration_and_registration_are_serialized(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    job = {'name': 'one', 'bot': 'shared', 'prompt': 'go'}
    def register(_):
        return bridge_inbox.Inbox(tmp_path, 'shared').due_register(job, 'stamp', 'test', 'go')['id']
    with ThreadPoolExecutor(max_workers=6) as pool:
        assert len(set(pool.map(register, range(12)))) == 1
    assert len(bridge_inbox.Inbox(tmp_path, 'shared').due_rows()) == 1


def test_owned_pending_launcher_resumes_without_closing_it_again(scheduled):
    s = scheduled
    pending = dict(workspace_id='pending', pty='pending-pty', profile='test',
                   pending_launch={'startup_id': 'same-start', 'command': 'same-command'})
    s.fb.load_session.return_value = pending
    s.fb._ensure_session_unlocked.side_effect = bridge_inbox.RetryableHandoffError('shell not ready')
    s.process()
    assert not s.events
    s.resume()
    s.fb._ensure_session_unlocked.side_effect = lambda b: ('pending', 'pending-pty', True, None)
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'done'
    s.fb._close_session_unlocked.assert_not_called()
    s.fb._inject.assert_called_once()


def test_pending_launcher_identity_change_does_not_adopt_another_workspace(scheduled):
    s = scheduled
    s.inbox.due_update(s.row['id'], launch={'workspace_id': 'owned'})
    s.fb.load_session.return_value = {'workspace_id': 'someone-else'}
    s.process()
    assert not s.events
    s.fb._ensure_session_unlocked.assert_not_called()


def test_profile_change_at_the_start_boundary_is_rejected(scheduled):
    s = scheduled
    s.fb.agent_runtime.profile_name = lambda *a, **k: 'changed'
    with pytest.raises(RuntimeError, match='账号已变化'):
        due.start(s.fb, s.bot, dict(s.job, _due_id=s.row['id']))
    assert json.loads(s.inbox.get(s.row['id'])['schedule'])['starts'] == 0


@pytest.mark.parametrize('legacy_policy', ['idle-fresh', 'reuse'])
def test_removing_legacy_policy_preserves_pending_occurrence(scheduled, legacy_policy):
    s = scheduled
    with s.inbox.connect() as db:
        context = json.loads(s.inbox.get(s.row['id'])['schedule'])
        context['job']['session_policy'] = legacy_policy
        db.execute('UPDATE messages SET schedule=? WHERE id=?', (json.dumps(context), s.row['id']))
    original = s.inbox.get(s.row['id'])['payload']
    s.process()
    s.process()
    assert s.inbox.get(s.row['id'])['state'] == 'done'
    assert s.fb._inject.call_args.args[2] == json.loads(original)['prompt']
    assert s.fb._inject.call_count == 1
    assert s.events == ['reuse']
    s.fb._close_session_unlocked.assert_not_called()
    s.fb.clear_codex_thread.assert_not_called()


@pytest.mark.parametrize('runtime', ['claude', 'codex', 'kimi', 'agy'])
def test_busy_window_cron_notice_reports_explicit_queue_struct_across_all_platforms(scheduled, monkeypatch, runtime):
    import time
    s = scheduled
    s.bot['agent'] = runtime
    s.fb.bridge_activity.read_activity.return_value = {
        'state': 'active', 'tool_running': True, 'reason': '工具尚未结束',
    }
    s.fb.wmux_session.pty_agent_status.return_value = 'active'
    s.fb._inject.side_effect = None
    s.fb._inject.return_value = True
    if runtime == 'codex':
        def submit_busy(fb, bot, job, pty, ws, marker):
            row = s.inbox.track_scheduled(job['_due_id'], marker, 'codex-thread', {'job': job['name'], 'workspace_id': ws, 'pty': pty})
            assert s.inbox.scheduled_attempt(row['id'])
            due.record_queue_state(
                fb, bot, row['id'], submitted=True,
                activity={'state': 'active', 'tool_running': True, 'reason': '工具尚未结束'},
                ws=ws, pty=pty,
            )
            s.inbox.scheduled_error(row['id'], '窗口正在执行上一个任务，消息已提交并排队中')
            raise RuntimeError('窗口正在执行上一个任务，消息已提交并排队中')
        monkeypatch.setattr(cron, '_deliver', submit_busy)
    s.process()
    row = s.inbox.get(s.row['id'])
    sched = json.loads(row['schedule'])
    q = sched['queue']
    assert q['status'] == 'queued_in_busy_window'
    assert q['submitted'] is True
    assert q['window_busy'] is True
    assert q['activity_state'] == 'active'
    assert q['tool_running'] is True
    assert q['queue_position'] == 1
    assert q['runtime'] == runtime

    with s.inbox.connect() as db:
        db.execute('UPDATE messages SET received=? WHERE id=?', (time.time() - 121, s.row['id']))
    s.fb.bridge_activity.read_activity.side_effect = AssertionError('no runtime probe')
    due.alert_pending(s.fb, s.bot, lambda m: None)
    s.fb._send_owner_card_message.assert_called_once()
    msg = s.fb._send_owner_card_message.call_args.args[3]
    assert '窗口正在忙碌中' in msg
    assert '消息已发过去' in msg
    assert '正在排队' in msg
    assert '队列第 1 位' in msg
    assert '当前任务完成后会自动执行并回复' in msg
    for forbidden in ('⚠️', '!', '！', '未完成接收确认', '尚未取得原生接收回执', '未知', '这不表示智能体已开始执行'):
        assert forbidden not in msg


def test_busy_window_detected_from_local_active_route_without_runtime_probe(scheduled):
    import time
    import turn_delivery_guard
    s = scheduled
    s.fb._inject.side_effect = None
    s.fb._inject.return_value = True
    s.inbox.track_scheduled(s.row['id'], cron._marker(s.job), None, {'job': s.job['name']})
    assert s.inbox.scheduled_attempt(s.row['id'])
    turn_delivery_guard.activate(s.fb.STATE_DIR, s.bot['name'], {'kind': 'p2a'}, session='conv-1')
    with s.inbox.connect() as db:
        db.execute('UPDATE messages SET received=? WHERE id=?', (time.time() - 121, s.row['id']))
    s.fb.bridge_activity.read_activity.side_effect = AssertionError('no runtime probe')
    due.alert_pending(s.fb, s.bot, lambda m: None)
    msg = s.fb._send_owner_card_message.call_args.args[3]
    assert '窗口正在忙碌中' in msg and '消息已发过去' in msg
    assert json.loads(s.inbox.get(s.row['id'])['schedule'])['queue']['status'] == 'queued_in_busy_window'


def test_fresh_session_busy_wait_records_waiting_idle_window_struct(fresh_session):
    import time
    s = fresh_session
    s.fb.bridge_activity.read_activity.return_value = {'state': 'active', 'tool_running': False, 'reason': '当前回合执行中'}
    s.process()
    row = s.inbox.get(s.row['id'])
    q = json.loads(row['schedule'])['queue']
    assert q['status'] == 'waiting_idle_window'
    assert q['submitted'] is False
    assert q['window_busy'] is True
    with s.inbox.connect() as db:
        db.execute('UPDATE messages SET received=? WHERE id=?', (time.time() - 121, s.row['id']))
    s.fb.bridge_activity.read_activity.side_effect = AssertionError('no runtime probe')
    due.alert_pending(s.fb, s.bot, lambda m: None)
    msg = s.fb._send_owner_card_message.call_args.args[3]
    assert '正在排队等待窗口空闲后发送' in msg and '窗口正在忙碌中' in msg
    for forbidden in ('⚠️', '!', '！', '未完成接收确认', '尚未取得原生接收回执', '未知'):
        assert forbidden not in msg


def test_coalesced_dm_and_cron_prompt_confirms_both_rows(scheduled):
    s = scheduled
    dm_prompt = '查一下评分结果 [飞书 from=host to=target via=DM · route=p2a mid=om_user_coalesce]'
    s.inbox.receive({'message': {'message_id': 'om_user_coalesce', 'chat_id': 'chat'}})
    assert s.inbox.claim()['id'] == 'om_user_coalesce'
    s.inbox.boundary('om_user_coalesce', prompt=dm_prompt, session='conv-99', handoff={'prompt': dm_prompt, 'chat_id': 'chat'})
    s.inbox.finish('om_user_coalesce')

    cron_prompt = cron._marker(s.job, stamp='2026-11-05 00:00')
    assert 'mid=cron:nightly:2026-11-05T00:00' in cron_prompt
    s.inbox.track_scheduled(s.row['id'], cron_prompt, None, {'job': s.job['name']})
    assert s.inbox.scheduled_attempt(s.row['id'])

    confirmed = s.inbox.confirm(f'{dm_prompt}\n{cron_prompt}', 'conv-99')
    assert confirmed == 2
    assert s.inbox.get('om_user_coalesce')['state'] == 'done'
    assert s.inbox.get(s.row['id'])['state'] == 'done'
    assert due.cron_delivery.accepted(s.inbox.get(s.row['id']))


def test_cron_queue_cli_and_stopped_notice_have_clean_struct_and_no_exclamation(scheduled, capsys):
    s = scheduled
    s.fb.bridge_activity.read_activity.return_value = {'state': 'active', 'tool_running': True, 'reason': '工具尚未结束'}
    s.fb._inject.side_effect = None
    s.fb._inject.return_value = True
    s.process()
    cron.cmd_queue(bot_filter='target', as_json=True)
    out = json.loads(capsys.readouterr().out)
    assert len(out) == 1
    assert out[0]['status'] == 'queued_in_busy_window'
    assert out[0]['submitted'] is True
    assert out[0]['window_busy'] is True
    assert out[0]['queue_position'] == 1

    stopped_msg = due.format_notice(out[0], '进程在启动事务中断，结果未知；不盲目重建', pending=False)
    assert '自动投递已停止' in stopped_msg
    for forbidden in ('⚠️', '!', '！', '未完成接收确认', '尚未取得原生接收回执', '未知'):
        assert forbidden not in stopped_msg


@pytest.mark.parametrize('runtime', ['claude', 'codex', 'kimi', 'agy'])
@pytest.mark.parametrize('mode', ['daemon_restart_saved_fp', 'daemon_restart_session_fp', 'workspace_closed'])
def test_dead_unconfirmed_cron_retires_without_replay_and_unblocks_next_occurrence(
    scheduled, monkeypatch, runtime, mode
):
    s = scheduled
    s.bot['agent'] = runtime
    old_job = dict(s.job, _scheduled_stamp='2026-11-04 00:00')
    old_row = s.inbox.due_register(old_job, '2026-11-04 00:00', 'test', cron._marker(old_job))
    ctx = {'job': 'nightly', 'workspace_id': 'ws-old', 'pty': 'pty-old'}
    if mode == 'daemon_restart_saved_fp':
        ctx['daemon_fp'] = '111:100'
    s.inbox.track_scheduled(old_row['id'], cron._marker(old_job), 'old-thread' if runtime == 'codex' else None, ctx)
    s.inbox.scheduled_attempt(old_row['id'])

    if mode == 'daemon_restart_saved_fp':
        s.fb.wmux_session.daemon_fingerprint = Mock(return_value='222:200')
        s.fb.wmux_session.workspaces = Mock(return_value=[{'id': 'ws-old', 'ptyIds': ['pty-old']}])
    elif mode == 'daemon_restart_session_fp':
        s.fb.wmux_session.daemon_fingerprint = Mock(return_value='222:200')
        s.fb.load_session.return_value = {'workspace_id': 'ws-old', 'pty': 'pty-old', 'daemon_fp': '111:100'}
        s.fb.wmux_session.workspaces = Mock(return_value=[{'id': 'ws-old', 'ptyIds': ['pty-old']}])
    else:
        s.fb.wmux_session.daemon_fingerprint = Mock(return_value='111:100')
        s.fb.wmux_session.workspaces = Mock(return_value=[{'id': 'ws-other', 'ptyIds': ['pty-other']}])

    if runtime == 'codex':
        monkeypatch.setattr(due.cron_delivery, 'confirm', Mock(side_effect=RuntimeError('observer gone')))
        def submit_new(fb, bot, job, pty, ws, marker):
            s.events.append('codex_submit')
            row = s.inbox.track_scheduled(job['_due_id'], marker, 'new-thread', {'job': job['name'], 'workspace_id': ws, 'pty': pty})
            assert s.inbox.scheduled_attempt(row['id'])
            return s.inbox.confirm(marker, 'new-thread')
        monkeypatch.setattr(cron, '_deliver', submit_new)

    s.process()

    retired = s.inbox.get(old_row['id'])
    assert retired['state'] == 'failed'
    assert json.loads(retired['schedule'])['phase'] == 'stopped'
    assert retired['attempts'] == 1
    assert s.inbox.scheduled_pending() == []
    assert not s.inbox.has_session_reset_blockers(None)
    assert s.inbox.get(s.row['id'])['state'] == 'done'
    assert s.inbox.get(s.row['id'])['attempts'] == 1
    s.fb._send_owner_card_message.assert_called_once()
    assert '不重复补发' in s.fb._send_owner_card_message.call_args.args[3]


def test_expired_awaiting_confirmation_cron_transitions_to_failed_and_clears_pending(scheduled):
    s = scheduled
    old_job = dict(s.job, _scheduled_stamp='2026-11-04 00:00')
    old_row = s.inbox.due_register(old_job, '2026-11-04 00:00', 'test', cron._marker(old_job))
    s.inbox.track_scheduled(old_row['id'], cron._marker(old_job), None, {'job': 'nightly'})
    s.inbox.scheduled_attempt(old_row['id'])
    with s.inbox.connect() as db:
        db.execute('UPDATE messages SET received=received-? WHERE id=?', (due.MAX_AGE_SEC + 1, old_row['id']))
    s.process()
    assert s.inbox.get(old_row['id'])['state'] == 'failed'
    assert s.inbox.scheduled_pending() == []
    assert not s.inbox.has_session_reset_blockers(None)
    assert s.inbox.get(s.row['id'])['state'] == 'done'


@pytest.mark.parametrize('runtime', ['claude', 'codex', 'agy'])
def test_cron_cold_start_proxy_egress_down_preserves_start_budget_and_recovers(
    scheduled, monkeypatch, runtime
):
    import time
    import network_route

    s = scheduled
    s.bot['agent'] = runtime
    s.path.unlink()
    s.fb.agent_runtime.uses_overseas_proxy = lambda b: b['agent'] in {'claude', 'codex', 'agy'}
    s.fb._reuse_check = lambda bot, rec: (False, False, '无会话记录')
    egress_state = {
        'ok': False,
        'kind': 'egress_down',
        'proxy': 'http://127.0.0.1:7897',
        'error': 'TimeoutError: timed out',
        'detail': '网络/代理故障：本地代理 http://127.0.0.1:7897 端口虽在监听，但上游 VPN 节点断流/连不上外网（TimeoutError: timed out）；请检查并切换 VPN 节点后重试',
    }
    s.fb.network_route = SimpleNamespace(
        AgentProxyUnavailable=network_route.AgentProxyUnavailable,
        diagnose_proxy_egress=lambda *_a, **_kw: dict(egress_state),
        ensure_agent_proxy=lambda **_kw: {'status': 'listening', 'proxy': 'http://127.0.0.1:7897'},
    )
    if runtime == 'codex':
        def submit_new(fb, bot, job, pty, ws, marker):
            row = s.inbox.track_scheduled(job['_due_id'], marker, 'new-thread', {'job': job['name'], 'workspace_id': ws, 'pty': pty})
            assert s.inbox.scheduled_attempt(row['id'])
            return s.inbox.confirm(marker, 'new-thread')
        monkeypatch.setattr(cron, '_deliver', submit_new)

    before = time.time()
    s.process()

    waiting = s.inbox.get(s.row['id'])
    assert waiting['state'] == 'scheduled'
    assert json.loads(waiting['schedule'])['starts'] == 0
    assert '网络/代理故障' in waiting['error']
    assert waiting['retry_at'] >= before + due.NETWORK_RETRY_SEC - 2
    s.fb._ensure_session_unlocked.assert_not_called()

    with s.inbox.connect() as db:
        db.execute('UPDATE messages SET received=? WHERE id=?', (time.time() - 125, s.row['id']))
    due.alert_pending(s.fb, s.bot, lambda m: None)
    s.fb._send_owner_card_message.assert_called_once()
    notice = s.fb._send_owner_card_message.call_args.args[3]
    assert '网络/代理故障' in notice
    for forbidden in ('⚠️', '!', '！', '未知'):
        assert forbidden not in notice

    egress_state.update(ok=True, kind='ok', error='', detail='')
    s.resume()
    s.process()

    done = s.inbox.get(s.row['id'])
    assert done['state'] == 'done'
    assert json.loads(done['schedule'])['starts'] == 1
    assert done['attempts'] == 1


def test_cron_kimi_cold_start_not_blocked_by_overseas_proxy_outage(scheduled):
    import network_route

    s = scheduled
    s.bot['agent'] = 'kimi'
    s.path.unlink()
    s.fb.agent_runtime.uses_overseas_proxy = lambda b: b['agent'] in {'claude', 'codex', 'agy'}
    s.fb._reuse_check = lambda bot, rec: (False, False, '无会话记录')
    diag = Mock(side_effect=AssertionError('kimi must not be blocked by overseas proxy egress'))
    s.fb.network_route = SimpleNamespace(
        AgentProxyUnavailable=network_route.AgentProxyUnavailable,
        diagnose_proxy_egress=diag,
    )
    s.process()
    diag.assert_not_called()
    assert s.inbox.get(s.row['id'])['state'] == 'done'
