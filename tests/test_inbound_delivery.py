"""Ordinary Feishu input: native acceptance, safe recovery and honest reactions."""
import asyncio
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'feishu'))
import bridge_inbox
import codex_startup
import cron_delivery as delivery
import feishu_bridge as fb


@pytest.fixture
def scene(tmp_path, monkeypatch):
    bot = {'name': 'target', 'profile': 'cxp'}
    marker = '同意，用内置出图渠道 [飞书 from=host to=target via=DM route=p2a mid=om_m]'
    binding = dict(workspace_id='ws', pty='pty', profile='cxp')
    ready = {'thread_id': 'thread'}
    monkeypatch.setattr(fb, 'STATE_DIR', tmp_path)
    monkeypatch.setattr(fb, 'load_session', lambda name: binding.copy())
    monkeypatch.setattr(codex_startup, 'read_state', lambda path: ready.copy())
    monkeypatch.setattr(codex_startup, 'ready', lambda *a, **k: True)
    monkeypatch.setattr(fb.agent_runtime, 'profile_name', lambda *a, **k: 'cxp')
    monkeypatch.setattr(fb.agent_runtime, 'runtime_name', lambda *a: 'codex')
    monkeypatch.setattr(fb.agent_runtime, 'uses_app_server', lambda *a: True)
    monkeypatch.setattr(fb.bridge_activity, 'read_activity', Mock(return_value={'state': 'idle'}))
    monkeypatch.setattr(fb, 'read_screen', Mock(return_value=f'› {marker}\n\nstatus'))
    monkeypatch.setattr(fb, 'wmux', Mock())
    monkeypatch.setattr(fb, 'card_send', AsyncMock(return_value='card'))
    monkeypatch.setattr(fb, 'blog', lambda *a: None)
    inbox = bridge_inbox.Inbox(tmp_path, 'target')
    inbox.receive({'message': {'message_id': 'om_m', 'chat_id': 'chat'}})
    inbox.claim()
    inbox.boundary('om_m', prompt=marker, session='thread', handoff=dict(binding, chat_id='chat'))
    inbox.finish('om_m')
    channel = SimpleNamespace(add_reaction=AsyncMock(return_value=SimpleNamespace(success=True)))
    return SimpleNamespace(bot=bot, marker=marker, binding=binding, ready=ready,
                           inbox=inbox, row=inbox.get('om_m'), channel=channel)


def settle(scene):
    fb.recover_inbound_handoffs(scene.bot, scene.inbox)
    asyncio.run(fb.settle_inbound_handoffs(scene.bot, scene.inbox, scene.channel))


COMPACTING = ('• Compacting context (1m 34s • esc to interrupt)\n'
              '  └ Making room to continue.\n\n')
QUEUED = ('• Messages to be submitted after next tool call '
          '(press esc to interrupt and send immediately)\n'
          '  ↳ 围绕主线表达\n\n')


def delayed(scene):
    with scene.inbox.connect() as db:
        db.execute('UPDATE messages SET received=?', (time.time() - 60,))


@pytest.mark.parametrize('queue', ['', QUEUED])
@pytest.mark.parametrize('state', ['active', 'idle', 'unknown'])
def test_compacting_notice_matches_live_footer_without_enter_or_false_receipt(scene, queue, state):
    delayed(scene)
    fb.bridge_activity.read_activity.return_value = {'state': state}
    fb.read_screen.return_value = COMPACTING + queue + f'› {scene.marker}\n\nstatus'
    settle(scene)
    # Persisted notice survives a restart; no old warning after compaction ends.
    scene.inbox = bridge_inbox.Inbox(fb.STATE_DIR, 'target')
    settle(scene)
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_not_called()
    fb.card_send.assert_awaited_once_with(scene.channel, 'chat', '⏳ Codex 正在压缩对话 Compacting context。桥已保存你的消息，你不用重发。', 'target')
    fb.read_screen.return_value = '• Working (2m • esc to interrupt)\n› \n\nstatus'
    settle(scene)
    fb.card_send.assert_awaited_once()
    scene.inbox.confirm(scene.marker, 'thread')
    settle(scene)
    scene.channel.add_reaction.assert_awaited_once_with('om_m', 'THUMBSUP')
    assert delivery.accepted(scene.inbox.get('om_m'))


@pytest.mark.parametrize('screen', [
    '正文提到 compacting context\n› \n\nstatus',
    COMPACTING + '• 已压缩完成，继续工作\n› \n\nstatus',
    COMPACTING + '• Working (2m • esc to interrupt)\n› \n\nstatus',
    COMPACTING + '  Worked for 2m • 09:00\n› \n\nstatus',
    COMPACTING + QUEUED + '• 新回合已完成\n› \n\nstatus',
    COMPACTING + QUEUED + '  Worked for 2m • 09:00\n› \n\nstatus',
    '› ' + COMPACTING + '\nstatus',
    '• Working (2m • esc to interrupt)\n' + QUEUED + '  ' + COMPACTING + '› \n\nstatus',
    '',
])
def test_compacting_text_in_history_draft_or_queue_is_not_live_status(scene, screen):
    delayed(scene)
    fb.read_screen.return_value = screen
    settle(scene)
    assert fb.card_send.call_args.args[2] == '⏳ 桥已收到你的消息，正在等 Codex 确认。你不用重发。'
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_not_called()


def test_pending_notice_can_upgrade_to_compacting_once(scene):
    delayed(scene)
    fb.bridge_activity.read_activity.return_value = {'state': 'active'}
    fb.read_screen.return_value = '› \n\nstatus'
    settle(scene)
    fb.read_screen.return_value = COMPACTING + QUEUED + '› \n\nstatus'
    settle(scene)
    settle(scene)
    assert [call.args[2] for call in fb.card_send.call_args_list] == [
        '⏳ 桥已收到你的消息，正在等 Codex 确认。你不用重发。', '⏳ Codex 正在压缩对话 Compacting context。桥已保存你的消息，你不用重发。']


def test_normal_recovery_resumes_after_compaction_without_another_warning(scene):
    delayed(scene)
    fb.read_screen.return_value = COMPACTING + f'› {scene.marker}\n\nstatus'
    settle(scene)
    fb.wmux.assert_not_called()
    fb.read_screen.return_value = f'› {scene.marker}\n\nstatus'
    settle(scene)
    fb.wmux.assert_called_once_with('enter', 'pty', '--allow-ws', 'ws')
    fb.card_send.assert_awaited_once()
    scene.inbox.confirm(scene.marker, 'thread')
    settle(scene)
    scene.channel.add_reaction.assert_awaited_once()


def test_failed_compacting_notice_is_retried_without_replaying_input(scene):
    delayed(scene)
    fb.read_screen.return_value = COMPACTING + f'› {scene.marker}\n\nstatus'
    fb.card_send.side_effect = ['failed', 'card']
    settle(scene)
    settle(scene)
    settle(scene)
    assert fb.card_send.await_count == 2
    fb.wmux.assert_not_called()


def test_late_receipt_during_busy_pane_probe_suppresses_waiting_notice(scene):
    delayed(scene)
    fb.bridge_activity.read_activity.return_value = {'state': 'active'}
    def screen(*args):
        scene.inbox.confirm(scene.marker, 'thread')
        return COMPACTING + '› \n\nstatus'
    fb.read_screen.side_effect = screen
    settle(scene)
    fb.card_send.assert_not_called()
    scene.channel.add_reaction.assert_awaited_once()
    fb.wmux.assert_not_called()


def test_changed_binding_and_unreadable_pane_never_claim_compaction(scene):
    delayed(scene)
    scene.ready['thread_id'] = 'another-thread'
    fb.read_screen.return_value = COMPACTING + '› \n\nstatus'
    settle(scene)
    fb.read_screen.assert_not_called()
    assert 'compacting' not in fb.card_send.call_args.args[2]
    scene.ready['thread_id'] = 'thread'
    fb.read_screen.side_effect = RuntimeError('screen unavailable')
    settle(scene)
    fb.card_send.assert_awaited_once()
    fb.wmux.assert_not_called()


def test_session_switch_during_pane_probe_does_not_claim_new_sessions_compaction(scene):
    delayed(scene)
    fb.bridge_activity.read_activity.return_value = {'state': 'active'}
    def screen(*args):
        scene.ready['thread_id'] = 'another-thread'
        return COMPACTING + '› \n\nstatus'
    fb.read_screen.side_effect = screen
    settle(scene)
    assert 'compacting' not in fb.card_send.call_args.args[2]
    fb.wmux.assert_not_called()


@pytest.mark.parametrize('runtime', ['claude', 'kimi'])
def test_compaction_probe_does_not_read_other_runtimes(scene, monkeypatch, runtime):
    monkeypatch.setattr(fb.agent_runtime, 'runtime_name', lambda *a: runtime)
    assert not delivery.inbound_compacting(fb, scene.bot, scene.row)
    fb.read_screen.assert_not_called()


def test_lost_enter_recovers_owned_draft_then_reacts_only_after_exact_native_receipt(scene):
    settle(scene)
    scene.channel.add_reaction.assert_not_called()
    fb.wmux.assert_called_once_with('enter', 'pty', '--allow-ws', 'ws')
    # The hook arrives late; reconstructing Inbox simulates a bridge restart.
    scene.inbox = bridge_inbox.Inbox(fb.STATE_DIR, 'target')
    scene.inbox.confirm(scene.marker, 'thread')
    settle(scene)
    settle(scene)
    scene.channel.add_reaction.assert_awaited_once_with('om_m', 'THUMBSUP')
    assert fb.wmux.call_count == 1
    assert delivery.accepted(scene.inbox.get('om_m'))


def test_legacy_quoted_draft_submits_once_and_mixed_native_batch_confirms_each_part(scene):
    envelope = '[飞书 from=host to=target via=DM route=p2a mid=om_quote]'
    marker = '> 第一段\n\n采购 3 件\n> 第二段 ' + envelope
    shown = marker.replace('\n\n采购', '\n> \n> 采购').replace('\n> 第二', '\n> > 第二')
    scene.inbox.receive({'message': {'message_id': 'om_quote', 'chat_id': 'chat'}})
    scene.inbox.claim()
    scene.inbox.boundary('om_quote', prompt=marker, session='thread', handoff=scene.binding)
    scene.inbox.finish('om_quote')
    fb.bridge_activity.read_activity.return_value = {'state': 'active'}
    for draft in [shown.replace('3 件', '4 件'), shown.replace('om_quote', 'om_m'),
                  shown.replace('第一段', '第一>段'), shown[:-1]]:
        fb.read_screen.return_value = f'› {draft}\n\n  tab to queue message'
        delivery.confirm_inbound(fb, scene.bot, scene.inbox.get('om_quote'))
        fb.wmux.assert_not_called()
    fb.read_screen.return_value = f'› {shown}\n\n  tab to queue message'
    for _ in range(2):
        delivery.confirm_inbound(fb, scene.bot, scene.inbox.get('om_quote'))
    fb.wmux.assert_called_once_with('enter', 'pty', '--allow-ws', 'ws')
    assert not delivery.accepted(scene.inbox.get('om_quote'))
    assert '已按 Enter' in fb._inbox_status_text(scene.inbox)
    assert scene.inbox.confirm(scene.marker + '\n' + shown, 'thread', {'source': 'turn/start'}) == 2
    row = scene.inbox.get('om_quote')
    assert row['received_digest'] == bridge_inbox.prompt_digest(shown) != row['digest']
    assert delivery.accepted(row) and delivery.accepted(scene.inbox.get('om_m'))
    assert '多加了行首引用符号' in fb._inbox_status_text(scene.inbox)


def test_lost_initial_enter_retries_only_while_same_draft_remains(scene, monkeypatch):
    clock = time.time()
    monkeypatch.setattr(time, 'time', lambda: clock)
    fb.bridge_activity.read_activity.return_value = {'state': 'active'}
    fb.read_screen.return_value = f'› {scene.marker}\n\n  tab to queue message'
    scene.inbox.handoff_observe('om_m', 'submitted', enter=True)
    delivery.confirm_inbound(fb, scene.bot, scene.row)
    fb.wmux.assert_not_called()
    clock += delivery.RETRY_DELAY_SEC + 1
    delivery.confirm_inbound(fb, scene.bot, scene.row)
    fb.wmux.assert_called_once_with('enter', 'pty', '--allow-ws', 'ws')
    fb.read_screen.return_value = '› \n\nstatus'
    delivery.confirm_inbound(fb, scene.bot, scene.row)
    assert json.loads(scene.inbox.get('om_m')['handoff'])['composer_left_at']
    fb.read_screen.return_value = f'› {scene.marker}\n\n  tab to queue message'
    clock += delivery.RETRY_DELAY_SEC + 1
    delivery.confirm_inbound(fb, scene.bot, scene.row)
    assert fb.wmux.call_count == 1


@pytest.mark.parametrize('changed', ['', '\n\n新增另一段', 'truncated'])
def test_multiline_handoff_preserves_blank_lines_and_requires_whole_prompt(scene, changed):
    marker = '今天 Slot one 发了吗？\n\n请查发布回执。\n再核今日选题。 ' + scene.marker
    scene.inbox.receive({'message': {'message_id': 'om_multi', 'chat_id': 'chat'}})
    scene.inbox.claim()
    scene.inbox.boundary('om_multi', prompt=marker, session='thread',
                         handoff=dict(scene.binding, chat_id='chat'))
    scene.inbox.finish('om_multi')
    shown = marker.rsplit(' ', 1)[0] if changed == 'truncated' else marker + changed
    fb.read_screen.return_value = f'› {shown}\n\n  GPT-6-Astra xhigh · project'
    delivery.confirm_inbound(fb, scene.bot, scene.inbox.get('om_multi'))
    if changed:
        fb.wmux.assert_not_called()
    else:
        fb.wmux.assert_called_once_with('enter', 'pty', '--allow-ws', 'ws')
        scene.inbox.confirm(marker, 'thread')
        assert delivery.confirm_inbound(fb, scene.bot, scene.inbox.get('om_multi'))
        assert fb.wmux.call_count == 1


def test_confirm_inbound_recovers_owned_folded_paste_and_rejects_mismatch(scene):
    hidden = '多行正文段落\n' * 180
    marker = '首行确认\n' + hidden + '[飞书 from=host to=target via=DM route=p2a mid=om_fold]'
    scene.inbox.receive({'message': {'message_id': 'om_fold', 'chat_id': 'chat'}})
    scene.inbox.claim()
    scene.inbox.boundary('om_fold', prompt=marker, session='thread', handoff=scene.binding)
    scene.inbox.finish('om_fold')
    fb.bridge_activity.read_activity.return_value = {'state': 'idle'}
    folded_count = len(marker) - 1
    fb.read_screen.return_value = f'› 首[Pasted Content {folded_count - 1} chars]\n\n  GPT-6 · project'
    delivery.confirm_inbound(fb, scene.bot, scene.inbox.get('om_fold'))
    fb.wmux.assert_not_called()
    fb.read_screen.return_value = f'› 首[Pasted Content {folded_count} chars]\n\n  GPT-6 · project'
    delivery.confirm_inbound(fb, scene.bot, scene.inbox.get('om_fold'))
    fb.wmux.assert_called_once_with('enter', 'pty', '--allow-ws', 'ws')


@pytest.mark.parametrize('screen', ['', 'unreadable', '› partial\n\nstatus', '› someone else\n\nstatus'])
def test_partial_changed_and_unreadable_drafts_never_receive_enter_or_success(scene, screen):
    fb.read_screen.return_value = screen
    with scene.inbox.connect() as db:
        db.execute('UPDATE messages SET received=?', (time.time() - 60,))
    settle(scene)
    settle(scene)
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_not_called()
    fb.card_send.assert_awaited_once()
    assert scene.inbox.get('om_m')['state'] == 'awaiting_confirmation'


@pytest.mark.parametrize('state', ['waiting', 'unknown'])
def test_no_recovery_keys_during_waiting_or_unknown_native_turn(scene, state):
    fb.bridge_activity.read_activity.return_value = {'state': state}
    settle(scene)
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_not_called()


def test_receipt_arriving_during_screen_read_prevents_duplicate_enter(scene):
    def screen(*args):
        scene.inbox.confirm(scene.marker, 'thread')
        return f'› {scene.marker}\n\nstatus'
    fb.read_screen.side_effect = screen
    settle(scene)
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_awaited_once()


def test_changed_thread_or_profile_never_recovers(scene):
    scene.ready['thread_id'] = 'another-thread'
    settle(scene)
    fb.wmux.assert_not_called()
    scene.ready['thread_id'] = 'thread'
    scene.binding['profile'] = 'cx'
    settle(scene)
    fb.wmux.assert_not_called()


def test_edited_native_receipt_is_retained_but_never_claims_exact_delivery(scene):
    scene.inbox.confirm(scene.marker.replace('同意', '暂不同意'), 'thread')
    settle(scene)
    settle(scene)
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_not_called()
    fb.card_send.assert_awaited_once()
    row = scene.inbox.get('om_m')
    assert row['state'] == 'received_modified'
    assert json.loads(row['receipt'])['source'] == 'UserPromptSubmit'
    assert row['payload'] is not None


def test_policy_denial_never_bypassed_and_attempt_bound_survives_restart(scene, monkeypatch):
    monkeypatch.setattr(delivery, 'RETRY_DELAY_SEC', 0)
    fb.wmux.side_effect = RuntimeError('input.sendKey: approval policy refuses input')
    for _ in range(6):
        scene.inbox = bridge_inbox.Inbox(fb.STATE_DIR, 'target')
        settle(scene)
    assert fb.wmux.call_count == delivery.MAX_SUBMITS
    assert all(c.args[0] == 'enter' for c in fb.wmux.call_args_list)
    scene.channel.add_reaction.assert_not_called()


def test_pending_notice_is_not_lost_on_zero_write_retry(scene):
    scene.inbox.handoff_notice('om_m', 'pending')
    with scene.inbox.connect() as db:
        db.execute("UPDATE messages SET state='processing' WHERE id='om_m'")
    scene.inbox.boundary('om_m', prompt=scene.marker, session='thread',
                         handoff=dict(scene.binding, chat_id='chat'))
    assert json.loads(scene.inbox.get('om_m')['handoff'])['notice'] == 'pending'


def test_existing_draft_blocks_next_message_before_any_write(scene):
    with pytest.raises(bridge_inbox.InputSurfaceUnavailable):
        fb._inject_unlocked('pty', 'ws', 'a later message', runtime_bot=scene.bot)
    fb.wmux.assert_not_called()


@pytest.mark.parametrize('state', ['queued', 'submitting', 'awaiting_confirmation', 'uncertain'])
def test_alarm_does_not_depend_on_terminal_read_or_injection_lock(scene, state):
    with scene.inbox.connect() as db:
        db.execute('UPDATE messages SET state=?,received=?', (state, time.time() - 121))
    fb.read_screen.side_effect = AssertionError('notification must not read terminal')
    fb.bridge_activity.read_activity.side_effect = AssertionError('notification must not probe runtime')
    for _ in range(2):
        asyncio.run(fb.settle_inbound_handoffs(scene.bot, scene.inbox, scene.channel))
    fb.card_send.assert_awaited_once()
    assert '还在核实 Codex 有没有收到' in fb.card_send.call_args.args[2]
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_not_called()


def test_alarm_arrives_while_recovery_thread_is_still_reading(scene):
    import threading
    entered, release = threading.Event(), threading.Event()
    with scene.inbox.connect() as db:
        db.execute('UPDATE messages SET received=?', (time.time() - 121,))
    def screen(*args):
        entered.set()
        assert release.wait(5)
        return ''
    fb.read_screen.side_effect = screen
    async def check():
        task = asyncio.create_task(asyncio.to_thread(fb.recover_inbound_handoffs, scene.bot, scene.inbox))
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            await asyncio.wait_for(fb.settle_inbound_handoffs(scene.bot, scene.inbox, scene.channel), 1)
            fb.card_send.assert_awaited_once()
            assert not task.done()
        finally:
            release.set()
            await task
    asyncio.run(check())
    fb.wmux.assert_not_called()


def test_initial_codex_injection_never_uses_screen_or_busy_label_as_receipt(scene, monkeypatch):
    fb.read_screen.side_effect = ['› Ask Codex to do anything\n\nstatus', *[f'› {scene.marker}\n\nstatus'] * 2]
    monkeypatch.setattr(fb.time, 'sleep', lambda _: None)
    assert fb._inject_unlocked('pty', 'ws', scene.marker, runtime_bot=scene.bot)
    assert [call.args[0] for call in fb.wmux.call_args_list] == ['paste', 'enter']
    assert not delivery.accepted(scene.inbox.get('om_m'))


@pytest.mark.parametrize('footer', ['tab to queue message', 'status'])
def test_first_submission_on_busy_codex_uses_enter_regardless_of_queue_hint(scene, monkeypatch, footer):
    fb.bridge_activity.read_activity.return_value = {'state': 'active'}
    draft = f'› {scene.marker}\n\n  {footer}'
    fb.read_screen.side_effect = ['› Ask Codex to do anything\n\nstatus', draft, draft]
    monkeypatch.setattr(fb.time, 'sleep', lambda _: None)
    assert fb._inject_unlocked('pty', 'ws', scene.marker, runtime_bot=scene.bot,
                               on_submitted=lambda: scene.inbox.handoff_observe('om_m', '已按 Enter', enter=True))
    assert [call.args[0] for call in fb.wmux.call_args_list] == ['paste', 'enter']
    delayed(scene)
    asyncio.run(fb.settle_inbound_handoffs(scene.bot, scene.inbox, scene.channel))
    assert '已按 Enter' in fb.card_send.call_args.args[2]
    assert not delivery.accepted(scene.inbox.get('om_m'))


def test_enter_rejection_alerts_immediately_once_and_keeps_late_receipt(scene):
    error = ('wmux-rpc enter failed: input.sendKey: pane is not on screen; '
             'folder-trust prompt cannot be ruled out')
    scene.inbox.scheduled_error('om_m', error)
    fb.read_screen.return_value = 'unreadable'
    settle(scene)
    scene.inbox = bridge_inbox.Inbox(fb.STATE_DIR, 'target')
    settle(scene)
    fb.card_send.assert_awaited_once()
    text = fb.card_send.call_args.args[2]
    assert '桥已收到并保存' in text and '看不全 Codex 的输入框' in text and 'om_m' in text
    assert '你不用重发' in text and 'wmux-rpc' not in text
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_not_called()
    assert scene.inbox.get('om_m')['error'] == error
    scene.inbox.confirm(scene.marker, 'thread', {'source': 'turn/start', 'turn_id': 'late'})
    scene.channel.add_reaction.side_effect = [RuntimeError('transient network failure'), SimpleNamespace(success=True)]
    settle(scene)
    settle(scene)
    assert delivery.accepted(scene.inbox.get('om_m'))
    assert scene.channel.add_reaction.await_count == 2
    assert fb.card_send.await_count == 2
    assert '现已确认 Codex 收到了这条任务' in fb.card_send.call_args.args[2]


def test_probe_error_preserves_original_submission_failure(scene):
    error = 'wmux-rpc enter failed: folder-trust prompt cannot be ruled out'
    scene.inbox.scheduled_error('om_m', error)
    fb.read_screen.side_effect = RuntimeError('later read failed')
    settle(scene)
    assert scene.inbox.get('om_m')['error'] == error
    assert '看不全 Codex 的输入框' in fb.card_send.call_args.args[2]


@pytest.mark.parametrize('screen,state', [('unreadable', 'idle'), ('› another draft\n\nstatus', 'idle'),
                                        ('› \n\nstatus', 'active'), ('› \n\nstatus', 'unknown')])
def test_pending_upgrades_to_bounded_alarm_even_without_readable_draft(scene, screen, state):
    delayed(scene)
    fb.read_screen.return_value = screen
    fb.bridge_activity.read_activity.return_value = {'state': state}
    settle(scene)
    assert '正在等 Codex 确认' in fb.card_send.call_args.args[2]
    with scene.inbox.connect() as db:
        db.execute('UPDATE messages SET received=?', (time.time() - delivery.INBOUND_ACK_ALERT_SEC - 1,))
    settle(scene)
    scene.inbox = bridge_inbox.Inbox(fb.STATE_DIR, 'target')
    for _ in range(4):
        settle(scene)
    assert fb.card_send.await_count == 2
    assert '还在核实 Codex 有没有收到' in fb.card_send.call_args.args[2]
    assert json.loads(scene.inbox.get('om_m')['handoff'])['notice'] == 'unconfirmed'
    fb.wmux.assert_not_called()
    scene.channel.add_reaction.assert_not_called()


def test_active_owned_draft_enters_once_even_when_tab_is_advertised(scene):
    fb.bridge_activity.read_activity.return_value = {'state': 'active'}
    fb.read_screen.return_value = f'› {scene.marker}\n\n  tab to queue message'
    settle(scene)
    settle(scene)
    fb.wmux.assert_called_once_with('enter', 'pty', '--allow-ws', 'ws')
    assert not delivery.accepted(scene.inbox.get('om_m'))


def test_already_queued_legacy_message_is_not_submitted_again(scene):
    context = json.loads(scene.row['handoff'])
    context.update(queue_key_at=1, queue_left_at=2)
    with scene.inbox.connect() as db:
        db.execute('UPDATE messages SET handoff=? WHERE id=?', (json.dumps(context), 'om_m'))
    delivery.confirm_inbound(fb, scene.bot, scene.row)
    fb.wmux.assert_not_called()
    assert not delivery.accepted(scene.inbox.get('om_m'))
    assert scene.inbox.confirm(scene.marker, 'thread', {'source': 'turn/steer', 'turn_id': 'current'}) == 1
    assert delivery.accepted(scene.inbox.get('om_m'))


def test_idle_binding_change_during_screen_read_never_submits(scene):
    def screen(*args):
        scene.ready['thread_id'] = 'new-thread'
        return f'› {scene.marker}\n\nstatus'
    fb.read_screen.side_effect = screen
    settle(scene)
    fb.wmux.assert_not_called()
    assert not delivery.accepted(scene.inbox.get('om_m'))


def test_cancelled_input_never_reappears_as_timeout_alarm(scene):
    with scene.inbox.connect() as db:
        db.execute('UPDATE messages SET state=?,received=?', ('cancelled', time.time() - 999,))
    settle(scene)
    fb.card_send.assert_not_called()
    fb.wmux.assert_not_called()
