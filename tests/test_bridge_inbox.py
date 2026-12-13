"""Inbound ACK, crash recovery, actual hook receipt and cooperative stop probes."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from contextlib import redirect_stderr
from io import StringIO

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'feishu'))
import bridge_inbox as bi
import bridge_control as bc
from bridge_inbox_channel import DurableFeishuChannel
from lark_channel.channel.normalize.pipeline import InboundPipeline, PipelineConfig, PipelineDeps
from lark_channel.channel.config import ChannelConfig


def payload(mid='om_test', text='你好', **changes):
    message = dict(message_id=mid, chat_id='oc_test', chat_type='p2p',
                   create_time='1', message_type='text', content=json.dumps({'text': text}), mentions=[])
    message.update(changes)
    return dict(event_id='event_' + mid, message=message,
                sender={'sender_id': {'open_id': 'ou_owner'}, 'sender_type': 'user'})


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.sd = Path(self.temp.name)
        self.inbox = bi.Inbox(self.sd, 'unit')

    def test_existing_schema_skips_migration_write_and_uses_wal(self):
        with patch.object(bi.Inbox, '_migrate', wraps=self.inbox._migrate) as migrate:
            bi.Inbox(self.sd, 'unit')
        migrate.assert_not_called()
        with self.inbox.connect() as db:
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')

    def test_wal_migration_retries_transient_lock(self):
        class FlakyConnection:
            def __init__(self, path):
                self.db = bi.sqlite3.connect(path)
                self.failed = False

            def execute(self, sql, *args):
                if sql == 'PRAGMA journal_mode=WAL' and not self.failed:
                    self.failed = True
                    raise bi.sqlite3.OperationalError('database is locked')
                return self.db.execute(sql, *args)

            def close(self):
                self.db.close()

        db = FlakyConnection(self.inbox.path)
        self.addCleanup(db.close)
        with patch.object(bi, 'DB_LOCK_RETRY_SEC', 0):
            self.inbox._migrate(db)
        self.assertTrue(db.failed)
        self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0].lower(), 'wal')

    def test_real_process_lock_waits_recovers_and_logs_operation(self):
        holder = "import sqlite3,sys,time; db=sqlite3.connect(sys.argv[1]); db.execute('BEGIN IMMEDIATE'); print('locked',flush=True); time.sleep(.35); db.rollback()"
        proc = subprocess.Popen([sys.executable, '-c', holder, str(self.inbox.path)],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.stdout.close)
        self.assertEqual(proc.stdout.readline().strip(), 'locked')
        errors = StringIO()
        with patch.object(bi, 'DB_TIMEOUT_SEC', 1), \
                patch.object(bi, 'DB_LOCK_LOG_AFTER_SEC', .05), redirect_stderr(errors):
            self.inbox.receive(payload('om_locked', 'secret-payload'))
        self.assertEqual(self.inbox.get('om_locked')['state'], 'queued')
        log = errors.getvalue()
        self.assertIn('operation=receive', log)
        self.assertIn('outcome=recovered', log)
        self.assertIn('pid=', log)
        self.assertNotIn('secret-payload', log)

    def test_consumer_retries_locked_claim_without_replaying_command(self):
        self.inbox.receive(payload('close', '/close'))
        original = self.inbox.claim
        attempts, handled, reports = [0], [], []
        state = {'stopping': False}

        def locked_then_claim():
            if attempts[0] < 2:
                attempts[0] += 1
                raise bi.sqlite3.OperationalError('database is locked')
            return original()

        async def handler(item, _received):
            handled.append(item['message']['message_id'])
            state['stopping'] = True

        with patch.object(self.inbox, 'claim', side_effect=locked_then_claim), \
                patch.object(bi, 'CONSUMER_LOCK_RETRY_SEC', 0):
            asyncio.run(bi.consume(self.inbox, handler, asyncio.Event(),
                                   lambda: state['stopping'], reports.append))
        self.assertEqual(handled, ['close'])
        self.assertEqual(self.inbox.get('close')['state'], 'done')
        self.assertEqual(attempts[0], 2)
        self.assertTrue(any('claim' in line and 'database is locked' in line for line in reports))

    def test_locked_finish_preserves_command_boundary_without_replay(self):
        self.inbox.receive(payload('close', '/close'))
        handled, reports = [], []
        state = {'stopping': False}

        async def handler(item, _received):
            handled.append(item['message']['message_id'])
            self.inbox.boundary(item['message']['message_id'])
            state['stopping'] = True

        with patch.object(self.inbox, 'finish', side_effect=bi.sqlite3.OperationalError('database is locked')):
            asyncio.run(bi.consume(self.inbox, handler, asyncio.Event(),
                                   lambda: state['stopping'], reports.append))
        self.assertEqual(handled, ['close'])
        self.assertEqual(self.inbox.get('close')['state'], 'command')
        self.inbox.recover()
        self.assertEqual(self.inbox.get('close')['state'], 'uncertain')
        self.assertIsNone(self.inbox.claim())
        self.assertTrue(any('finish' in line for line in reports))

    def channel(self):
        # Exercise the real adapter and installed SDK normalizer without any
        # network client, live bot, or outbound message.
        ch = object.__new__(DurableFeishuChannel)
        import threading
        ch._bot_identity_lock = threading.Lock()
        ch._bot_identity = SimpleNamespace(open_id='ou_bot')
        ch._config = ChannelConfig(app_id='unit', app_secret='unit')
        ch._pipeline = InboundPipeline(PipelineConfig(), PipelineDeps())
        ch._pipeline.set_bot_open_id('ou_bot')
        ch.inbox, ch.allow_dm = self.inbox, lambda sender: sender == 'ou_owner'
        ch.inbox_loop = ch.inbox_wake = None
        return ch

    def test_delivery_status_includes_unsent_input_and_ignores_query_command(self):
        self.inbox.receive(payload('om_pending'))
        self.assertEqual(self.inbox.delivery_status()['state'], 'queued')
        self.inbox.claim()
        self.inbox.boundary('om_pending', prompt='hello', session='target')
        self.inbox.confirm('hello', 'target')
        self.inbox.receive(payload('om_query', '/delivery'))
        self.inbox.claim()
        self.inbox.boundary('om_query')
        self.assertEqual(self.inbox.delivery_status()['id'], 'om_pending')

    def test_sync_callback_commits_before_ack_and_duplicate_is_one(self):
        ch = self.channel()
        item = payload()
        raw = {'header': {'event_id': item['event_id'], 'token': 'must-not-persist'},
               'event': {'message': item['message'], 'sender': item['sender']}}
        ch._on_p2_im_message_receive_v1(raw)
        restored = bi.Inbox(self.sd, 'unit')
        self.assertEqual(restored.get('om_test')['state'], 'queued')
        self.assertNotIn('must-not-persist', restored.get('om_test')['payload'])
        ch._on_p2_im_message_receive_v1(raw)
        self.assertEqual(restored.counts(), {'queued': 1})
        with patch.object(self.inbox, 'receive', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                ch._on_p2_im_message_receive_v1(raw)

    def test_rejected_dm_group_self_never_persist(self):
        ch = self.channel()
        for item in (payload(chat_type='group'), payload()):
            if item['message']['chat_type'] == 'p2p':
                item['sender']['sender_id']['open_id'] = 'ou_stranger'
            ch._on_p2_im_message_receive_v1({'event': item})
        item = payload()
        item['sender']['sender_id']['open_id'] = 'ou_bot'
        ch._on_p2_im_message_receive_v1({'event': item})
        self.assertEqual(self.inbox.counts(), {})

    def test_sdk_wire_ack_is_success_only_after_commit(self):
        from lark_channel.event.dispatcher_handler import EventDispatcherHandler
        from lark_channel.ws.client import Client
        from lark_channel.ws.pb.pbbp2_pb2 import Frame
        ch = self.channel()
        client = object.__new__(Client)
        client._conn_id = ''
        client._event_handler = EventDispatcherHandler.builder('', '').register_p2_im_message_receive_v1(
            ch._on_p2_im_message_receive_v1).build()
        receipts = []
        async def write(raw):
            reply = Frame()
            reply.ParseFromString(raw)
            receipts.append(json.loads(reply.payload))
        client._write_message = write
        def frame():
            packet = Frame(SeqID=1, LogID=1, service=1, method=1)
            for key, value in dict(message_id='wire', trace_id='trace', sum='1', seq='0', type='event').items():
                header = packet.headers.add()
                header.key, header.value = key, value
            packet.payload = json.dumps({'schema': '2.0', 'header': {
                'event_id': 'event_test', 'event_type': 'im.message.receive_v1', 'app_id': 'unit'},
                'event': payload()}).encode()
            return packet
        asyncio.run(client._handle_data_frame(frame()))
        self.assertEqual(receipts[-1]['code'], 200)
        self.assertEqual(self.inbox.get('om_test')['state'], 'queued')
        with patch.object(self.inbox, 'receive', side_effect=OSError('disk full')):
            asyncio.run(client._handle_data_frame(frame()))
        self.assertEqual(receipts[-1]['code'], 500)

    def test_failed_preparation_does_not_starve_stop_command(self):
        self.inbox.receive(payload('file'))
        self.inbox.receive(payload('stop', '/stop'))
        self.inbox.claim()
        self.inbox.fail('file', 'download offline')
        self.assertEqual(self.inbox.claim()['id'], 'stop')

    def test_startup_failure_is_kept_once_without_restarting_or_blocking_close(self):
        self.inbox.receive(payload('start'))
        self.inbox.receive(payload('close', '/close'))
        handled = []

        async def handler(item, _received):
            mid = item['message']['message_id']
            handled.append(mid)
            if mid == 'start':
                raise bi.NonRetryableHandoffError('Codex terminal did not attach')

        asyncio.run(bi.consume(self.inbox, handler, asyncio.Event(),
                               lambda: handled[-1:] == ['close'], lambda _: None))
        self.assertEqual(handled, ['start', 'close'])
        self.assertEqual(self.inbox.get('start')['state'], 'failed')
        self.assertIsNotNone(self.inbox.get('start')['payload'])
        self.assertEqual(self.inbox.get('close')['state'], 'done')
        self.assertIsNone(self.inbox.claim())
        self.inbox.recover()  # A bridge restart must not replay the failed startup.
        self.assertIsNone(self.inbox.claim())

        self.inbox.cancel_before('close')
        self.assertEqual(self.inbox.get('start')['state'], 'cancelled')

    def test_completed_attachment_download_is_reused_after_restart(self):
        path = self.sd / 'photo.png'
        path.write_bytes(b'complete-file')
        self.inbox.resource('om_test', 'private-key', path)
        self.assertEqual(bi.Inbox(self.sd, 'unit').resource('om_test', 'private-key'), str(path))
        self.assertNotEqual(self.inbox.resource_dir(self.sd, 'one', 'key'),
                            self.inbox.resource_dir(self.sd, 'two', 'key'))

    def test_stop_cancels_earlier_retry_without_cancelling_later_message(self):
        for mid in ('retry', 'stop', 'later'):
            self.inbox.receive(payload(mid))
        self.inbox.claim()
        self.inbox.fail('retry', 'download failed')
        self.assertEqual(self.inbox.claim()['id'], 'stop')
        self.inbox.boundary('stop')
        self.inbox.cancel_before('stop')
        self.inbox.finish('stop')
        self.assertEqual(self.inbox.get('retry')['state'], 'cancelled')
        self.assertEqual(self.inbox.claim()['id'], 'later')

    def test_last_prompt_is_preserved_for_stop_composer_cleanup(self):
        self.inbox.receive(payload('a'))
        self.inbox.claim()
        self.inbox.boundary('a', prompt='test [飞书 mid=a]')
        self.inbox.confirm('test [飞书 mid=a]')
        self.assertEqual(self.inbox.last_prompt(), 'test [飞书 mid=a]')

    def test_accepted_old_attachment_survives_normalization_without_ttl_drop(self):
        item = payload(message_type='image', content=json.dumps({'image_key': 'private-download-ref'}))
        self.inbox.receive(item)
        self.inbox.claim()  # process dies during preparation
        self.inbox.recover()
        row = self.inbox.claim()
        seen = []
        async def handler(msg):
            seen.append((msg.id, msg.resources[0].file_key, msg.link16_received))
        asyncio.run(self.channel().dispatch_saved(json.loads(row['payload']), row['received'], handler))
        self.assertEqual(seen, [('om_test', 'private-download-ref', row['received'])])
        self.inbox.finish(row['id'])
        self.assertIsNone(self.inbox.get(row['id'])['payload'])

    def test_crash_after_paste_does_not_repeat_and_late_hook_resolves(self):
        self.inbox.receive(payload())
        self.inbox.claim()
        marker = '你好 [飞书 route=p2a mid=om_test]'
        self.inbox.boundary('om_test', prompt=marker)
        restored = bi.Inbox(self.sd, 'unit')
        restored.recover()
        self.assertIsNone(restored.claim())
        self.assertEqual(restored.get('om_test')['state'], 'uncertain')
        self.assertEqual(restored.confirm(marker, 'thread-1'), 1)
        self.assertEqual(restored.get('om_test')['state'], 'done')
        self.assertIsNone(restored.get('om_test')['payload'])

    def test_proven_zero_write_failure_retries_original_without_resend(self):
        self.inbox.receive(payload())
        self.inbox.claim()
        marker = '你好 [飞书 route=p2a mid=om_test]'
        self.inbox.boundary('om_test', prompt=marker)
        self.inbox.fail('om_test', bi.RetryableHandoffError('composer not ready'))
        row = self.inbox.get('om_test')
        self.assertEqual(row['state'], 'queued')
        self.assertIsNotNone(row['payload'])
        with patch.object(bi.time, 'time', return_value=row['retry_at'] + 1):
            retry = self.inbox.claim()
        self.assertEqual(retry['id'], 'om_test')
        self.inbox.boundary('om_test', prompt=marker)
        self.inbox.confirm(marker, 'real-session')
        self.inbox.finish('om_test')
        self.assertEqual(self.inbox.get('om_test')['state'], 'done')
        self.assertIsNone(self.inbox.claim())

    def test_unknown_write_failure_never_becomes_a_blind_retry(self):
        self.inbox.receive(payload())
        self.inbox.claim()
        self.inbox.boundary('om_test', prompt='original')
        self.inbox.fail('om_test', RuntimeError('connection lost after write'))
        self.assertEqual(self.inbox.get('om_test')['state'], 'uncertain')
        self.assertIsNone(self.inbox.claim())

    def test_zero_write_backoff_preserves_order_across_restart_and_allows_control(self):
        for mid in ('first', 'second', 'control'):
            self.inbox.receive(payload(mid))
        self.assertEqual(self.inbox.claim()['id'], 'first')
        self.inbox.boundary('first', prompt='body', session='thread', handoff={'pty': 'pty'})
        self.inbox.fail('first', bi.RetryableHandoffError('busy'))
        restored = bi.Inbox(self.sd, self.inbox.bot)
        self.assertIsNone(restored.claim())
        restored.priority = lambda row: row['id'] == 'control'
        self.assertEqual(restored.claim()['id'], 'control')
        with patch.object(bi.time, 'time', return_value=restored.get('first')['retry_at'] + 1):
            self.assertEqual(restored.claim()['id'], 'first')

    def test_late_failure_does_not_reopen_a_confirmed_message(self):
        self.inbox.receive(payload())
        self.inbox.claim()
        self.inbox.boundary('om_test', prompt='original')
        self.inbox.confirm('original', 'real-session')
        self.inbox.fail('om_test', bi.RetryableHandoffError('late failure'))
        self.assertEqual(self.inbox.get('om_test')['state'], 'done')

    def test_hook_receipt_survives_bridge_exit_and_does_not_confirm_other_prompt(self):
        self.inbox.receive(payload())
        self.inbox.claim()
        marker = '你好 [飞书 from=host to=unit via=DM route=p2a mid=om_test]'
        self.inbox.boundary('om_test', prompt=marker)
        env = dict(os.environ, FEISHU_BRIDGE_SESSION='unit', FEISHU_BRIDGE_OUTBOX_DIR=str(self.sd))
        command = [sys.executable, str(ROOT / 'feishu/hooks/bridge_userprompt.py')]
        for prompt in ('unrelated', marker):
            result = subprocess.run(command, input=json.dumps({'prompt': prompt, 'session_id': 'thread-real'}),
                                    text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            if prompt == 'unrelated':
                self.assertEqual(self.inbox.get('om_test')['state'], 'submitting')
        self.inbox.recover()
        self.assertEqual(self.inbox.get('om_test')['session'], 'thread-real')
        self.assertIsNone(self.inbox.claim())

    def test_native_edited_prompt_is_received_but_original_is_preserved(self):
        self.inbox.receive(payload())
        self.inbox.claim()
        marker = 'original [飞书 from=host to=unit via=DM route=p2a mid=om_test]'
        self.inbox.boundary('om_test', prompt=marker, session='thread-1')
        self.assertEqual(self.inbox.confirm(marker + '\n/us', 'thread-1'), 1)
        row = self.inbox.get('om_test')
        self.assertEqual(row['state'], 'received_modified')
        self.assertIsNotNone(row['payload'])
        self.assertNotEqual(row['digest'], row['received_digest'])
        self.inbox.fail('om_test', RuntimeError('late RPC failure'))
        self.inbox.finish('om_test')
        self.inbox.recover()
        self.assertIsNone(self.inbox.claim())
        self.assertEqual(self.inbox.delivery_status()['state'], 'received_modified')

    def test_receipt_cannot_confirm_wrong_session_bot_or_message(self):
        self.inbox.receive(payload())
        self.inbox.claim()
        marker = 'original [飞书 from=host to=unit via=DM route=p2a mid=om_test]'
        self.inbox.boundary('om_test', prompt=marker, session='thread-1')
        for text, session in [(marker, 'other-thread'),
                              (marker.replace('to=unit', 'to=other') + ' edit', 'thread-1'),
                              (marker.replace('mid=om_test', 'mid=unknown') + ' edit', 'thread-1')]:
            self.assertEqual(self.inbox.confirm(text, session), 0)
        self.assertEqual(self.inbox.get('om_test')['state'], 'submitting')

    def test_same_text_different_message_ids_are_independent(self):
        for mid in ('a', 'b'):
            self.inbox.receive(payload(mid))
            self.inbox.claim()
            self.inbox.boundary(mid, prompt=f'hello [飞书 mid={mid}]')
            self.inbox.finish(mid)
        self.inbox.confirm('hello [飞书 mid=a]')
        self.assertEqual(self.inbox.get('a')['state'], 'done')
        self.assertEqual(self.inbox.get('b')['state'], 'awaiting_confirmation')

    def stage_message(self, mid, text, session='thread', bot='unit'):
        prompt = f'{text} [飞书 from=host to={bot} route=p2a mid={mid}]'
        self.inbox.receive(payload(mid))
        self.inbox.claim()
        self.inbox.boundary(mid, prompt=prompt, session=session, handoff={'chat_id': 'chat'})
        self.inbox.finish(mid)
        return prompt

    def test_three_messages_in_one_native_input_correct_old_warning_once(self):
        prompts = [self.stage_message(mid, '同一段\n\n正文') for mid in ('a', 'b', 'c')]
        merged = '\r\n'.join(prompts)
        # A previous bridge recorded the entire input as a change to the last message.
        self.inbox.handoff_notice('c', 'received_modified')
        with self.inbox.connect() as db:
            db.execute("UPDATE messages SET state='received_modified',received_digest=? WHERE id='c'",
                       (bi.prompt_digest(merged),))
        self.inbox.confirm(prompts[0], 'thread')
        proof = {'source': 'thread/turns/list', 'turn_id': 'turn', 'item_id': 'item'}
        self.assertEqual(self.inbox.confirm(merged, 'thread', proof), 2)
        self.assertEqual(self.inbox.confirm(merged, 'thread', proof), 0)
        for mid in ('a', 'b', 'c'):
            row = self.inbox.get(mid)
            self.assertEqual(row['state'], 'done')
            self.assertEqual(row['received_digest'], row['digest'])
        self.assertEqual(json.loads(self.inbox.get('c')['receipt']), proof)
        self.assertEqual(json.loads(self.inbox.get('c')['handoff'])['notice'], 'unconfirmed')

    def test_merged_receipt_requires_full_text_and_the_original_bot_and_thread(self):
        first = self.stage_message('a', '甲')
        second = self.stage_message('b', '乙')
        foreign = self.stage_message('c', '丙', session='another-thread')
        other_bot = self.stage_message('d', '丁', bot='elsewhere')
        for text in (first + '\n' + second.replace('乙', '改'),
                     '引用：' + first + '\n' + second, first + '\n' + foreign,
                     other_bot + '\n' + second, first + '\n' + first):
            self.assertEqual(self.inbox.confirm(text, 'thread'), 0)
        self.assertEqual(self.inbox.counts(), {'awaiting_confirmation': 4})

    def test_envelope_quoted_in_an_owned_message_is_never_counted_separately(self):
        quoted = self.stage_message('quoted', '旧信')
        first = self.stage_message('a', '引用：\n' + quoted + '\n引用结束。')
        second = self.stage_message('b', '另一个请求')
        self.assertEqual(self.inbox.confirm(first + '\n' + second, 'thread'), 2)
        self.assertEqual(self.inbox.get('quoted')['state'], 'awaiting_confirmation')

    def test_edit_to_single_message_with_a_quote_preserves_its_original(self):
        quoted = self.stage_message('quoted', '旧信')
        outer = self.stage_message('outer', quoted + '\n同意')
        self.assertEqual(self.inbox.confirm(outer.replace('同意', '暂缓'), 'thread'), 1)
        self.assertEqual(self.inbox.get('outer')['state'], 'received_modified')
        self.assertEqual(self.inbox.get('quoted')['state'], 'awaiting_confirmation')

    def stage_plain_message(self, mid, text, bot='unit'):
        prompt = f'{text} [飞书 from=host to={bot} via=DM · route=p2a mid={mid}]'
        self.inbox.receive(payload(mid))
        self.inbox.claim()
        self.inbox.boundary(mid, prompt=prompt)
        self.inbox.finish(mid)
        return prompt

    def test_non_codex_coalesced_messages_confirm_and_clear_reset_blockers(self):
        prompts = [
            self.stage_plain_message('m1', 'https://x.com/a/status/1'),
            self.stage_plain_message('m2', 'https://x.com/b/status/2\n\n补充说明'),
            self.stage_plain_message('m3', 'https://x.com/c/status/3'),
        ]
        self.assertTrue(self.inbox.has_session_reset_blockers(None))
        merged = '\n'.join(prompts)
        self.assertEqual(self.inbox.confirm(merged, 'agy-cid-1'), 3)
        self.assertEqual(self.inbox.confirm(merged, 'agy-cid-1'), 0)
        self.assertFalse(self.inbox.has_session_reset_blockers(None))
        for mid in ('m1', 'm2', 'm3'):
            row = self.inbox.get(mid)
            self.assertEqual(row['state'], 'done')
            self.assertEqual(row['session'], 'agy-cid-1')
            self.assertIsNone(row['handoff'])
            self.assertIsNone(row['submitted_prompt'])
            self.assertEqual(row['received_digest'], row['digest'])

    def test_non_codex_coalesced_rejects_foreign_session_and_altered_batch(self):
        first = self.stage_plain_message('p1', '第一条')
        second = self.stage_plain_message('p2', '第二条')
        foreign = self.stage_message('p3', '别处', session='other-thread')
        for bad in (first + '\n' + second.replace('第二条', '改过'), first + '\n' + foreign):
            self.assertEqual(self.inbox.confirm(bad, 'agy-cid-1'), 0)
        self.assertEqual(self.inbox.get('p1')['state'], 'awaiting_confirmation')
        self.assertEqual(self.inbox.get('p2')['state'], 'awaiting_confirmation')

    def test_legacy_cutover_dedupes_old_id_without_claiming_it_completed(self):
        self.assertEqual(self.inbox.import_legacy(lambda: [{'message_id': 'old', 'received_ts': 100}]), 1)
        self.assertFalse(self.inbox.receive(payload('old')))
        self.assertEqual(self.inbox.get('old')['state'], 'legacy_received')
        self.assertIsNone(self.inbox.claim())
        self.assertTrue(self.inbox.receive(payload('new')))
        self.assertEqual(self.inbox.claim()['id'], 'new')

    def test_legacy_import_preserves_current_queue_and_runs_once(self):
        self.inbox.receive(payload('current'))
        self.inbox.import_legacy(lambda: [{'message_id': 'current'}])
        self.assertEqual(self.inbox.get('current')['state'], 'queued')
        self.inbox.import_legacy(lambda: self.fail('must not read legacy history twice'))

    def test_failed_legacy_read_does_not_mark_cutover_complete(self):
        from unittest.mock import Mock
        with self.assertRaises(OSError):
            self.inbox.import_legacy(Mock(side_effect=OSError('unreadable ledger')))
        self.assertEqual(self.inbox.import_legacy(lambda: [{'message_id': 'old'}]), 1)

    def test_stop_finishes_current_handoff_but_leaves_next_on_disk(self):
        async def probe():
            self.inbox.receive(payload('a'))
            self.inbox.receive(payload('b'))
            wake, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
            stopping = False
            calls = []
            async def handle(item, received):
                calls.append(item['message']['message_id'])
                entered.set()
                await release.wait()
            task = asyncio.create_task(bi.consume(self.inbox, handle, wake, lambda: stopping, print))
            await entered.wait()
            stopping = True
            self.assertFalse(task.done())
            release.set()
            await task
            self.assertEqual(calls, ['a'])
            self.assertEqual(self.inbox.get('a')['state'], 'done')
            self.assertEqual(self.inbox.get('b')['state'], 'queued')
        asyncio.run(probe())

    def test_hard_process_exit_after_receipt_recovers_attachment_and_slash_in_order(self):
        result = subprocess.run([sys.executable, str(Path(__file__)), '--receive-and-exit', str(self.sd)],
                                timeout=10, capture_output=True, text=True)
        self.assertEqual(result.returncode, 37, result.stderr)
        self.inbox.recover()
        first = self.inbox.claim()
        self.assertEqual(json.loads(first['payload'])['message']['message_type'], 'file')
        self.inbox.finish(first['id'])
        second = self.inbox.claim()
        self.assertEqual(json.loads(json.loads(second['payload'])['message']['content'])['text'], '/stop')

    def test_stop_kills_after_grace_and_marks_stopped(self):
        control = bc.Control(self.sd, 'unit')
        control.publish('ready')
        kills = []
        with patch.object(bc, 'process_alive', return_value=True):
            bc.stop_bridges(self.sd, [os.getpid()], kills.append, grace=0, report=lambda _: None)
        self.assertTrue(control.stopping())
        self.assertEqual(kills, [[os.getpid()]])
        self.assertEqual(bc.latest_state(self.sd, 'unit')['state'], 'stopped')

    def test_stop_kills_starting_or_reconnecting_bridge_without_waiting(self):
        control = bc.Control(self.sd, 'unit')
        control.publish('reconnecting', failures=4)
        kills = []
        started = time.monotonic()
        with patch.object(bc, 'process_alive', return_value=True):
            bc.stop_bridges(self.sd, [os.getpid()], kills.append, grace=30, report=lambda _: None)
        self.assertLess(time.monotonic() - started, 1)
        self.assertFalse(control.stopping())      # no handoff request: it is killed directly
        self.assertEqual(kills, [[os.getpid()]])
        self.assertEqual(bc.latest_state(self.sd, 'unit')['state'], 'stopped')

    def test_outage_alert_tells_once_after_a_minute_and_once_on_recovery(self):
        now, told = [1000.0], []
        alert = bc.OutageAlert(told.append, lambda _: None, alert_after=60, clock=lambda: now[0])
        alert.disconnected()
        now[0] += 30
        alert.poll()
        alert.disconnected()                      # SDK 再次开始重连：不重置断开时刻
        self.assertEqual(told, [])
        now[0] += 40
        alert.poll()
        alert.poll()                              # 断开期间只说一次
        self.assertEqual(len(told), 1)
        self.assertIn('断开超过 1 分钟', told[0])
        now[0] += 120
        alert.reconnected()
        self.assertEqual(len(told), 2)
        self.assertIn('重新连上', told[1])
        alert.poll()
        self.assertEqual(len(told), 2)

    def test_whole_machine_outage_sends_one_alert_pair_not_one_per_bot(self):
        now, told = [5000.0], []
        claim = lambda: bc.claim_outage_alert(self.sd, clock=lambda: now[0])
        bots = [bc.OutageAlert(told.append, lambda _: None, claim=claim, clock=lambda: now[0]) for _ in range(10)]
        for bot in bots:
            bot.disconnected()
        now[0] += 90
        for bot in bots:
            bot.poll()
            bot.poll()
        now[0] += 60
        for bot in bots:
            bot.reconnected()
        self.assertEqual(len(told), 2)                # 一条断开 + 一条恢复
        now[0] += 600                                 # 30 分钟内再断：不再提醒
        bots[3].disconnected()
        now[0] += 90
        bots[3].poll()
        bots[3].reconnected()
        self.assertEqual(len(told), 2)
        now[0] += bc.ALERT_WINDOW_SECONDS             # 超过窗口：可以再提醒一次
        bots[5].disconnected()
        now[0] += 90
        bots[5].poll()
        self.assertEqual(len(told), 3)

    def test_outage_alert_stays_quiet_for_short_blip(self):
        now, told = [0.0], []
        alert = bc.OutageAlert(told.append, lambda _: None, alert_after=60, clock=lambda: now[0])
        alert.disconnected()
        now[0] += 20
        alert.poll()
        alert.reconnected()
        alert.reconnected()                       # 首次连接成功也会触发，未断开时不说话
        self.assertEqual(told, [])

    def test_real_process_waits_for_handoff_and_exits_with_next_message_saved(self):
        from concurrent.futures import ThreadPoolExecutor
        proc = subprocess.Popen([sys.executable, str(Path(__file__)), '--cooperate', str(self.sd)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not (self.sd / 'entered').exists():
                self.assertIsNone(proc.poll())
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            kills = []
            with ThreadPoolExecutor() as pool:
                stopping = pool.submit(bc.stop_bridges, self.sd, [proc.pid], kills.append,
                                       grace=10, report=lambda _: None)
                while not bc.control_path(self.sd, proc.pid, True).exists():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                self.assertIsNone(proc.poll())
                (self.sd / 'release').write_text('finish', encoding='utf-8')
                stopping.result(timeout=10)
            self.assertEqual(proc.wait(timeout=5), 0)
            self.assertEqual(kills, [])
            self.assertEqual(self.inbox.get('first')['state'], 'done')
            self.assertEqual(self.inbox.get('next')['state'], 'queued')
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)


if __name__ == '__main__':
    if '--cooperate' in sys.argv:
        directory = Path(sys.argv[-1])
        box, control = bi.Inbox(directory, 'unit'), bc.Control(directory, 'unit')
        box.receive(payload('first'))
        box.receive(payload('next'))
        async def work():
            async def handle(item, received):
                control.publish('handling')            # same state the live bridge publishes while dispatching
                (directory / 'entered').write_text('handling', encoding='utf-8')
                while not (directory / 'release').exists():
                    await asyncio.sleep(0.02)
            await bi.consume(box, handle, asyncio.Event(), control.stopping, print)
        asyncio.run(work())
        control.publish('stopped')
        raise SystemExit(0)
    if '--receive-and-exit' in sys.argv:
        box = bi.Inbox(sys.argv[-1], 'unit')
        box.receive(payload('file', message_type='file', content=json.dumps({'file_key': 'recover-key', 'file_name': 'a.txt'})))
        box.receive(payload('slash', '/stop'))
        os._exit(37)
    unittest.main()
