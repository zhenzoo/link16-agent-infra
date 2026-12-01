"""Offline semantic, race, pagination and crash tests; no real identities/content.

covers: comment preflight, exact discussion preservation and resumable edit-text.
caught: whole selected title replacement, same-body detached comment, timeout replay.
judge: mechanical safety; vendor live editing behavior requires separate smoke.
"""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import docio_cli as d
import docio_edit as edits
from docio_comments import (
    assert_no_mention_elements,
    build_migrated_comment_plan,
    downgrade_reply_elements,
    migrated_native_reply,
    migration_names,
    reanchor_payloads,
    verify_reanchored_copy,
    migrate_comments,
    neutralize_mention_text,
    preflight,
    read_comments,
    snapshot,
    text_patch,
    text_slots,
    verify_comments,
    verify_migrated_readback,
)
from doc_structure import DocStructureError
from doc_xml_structure import verify_xml

URL = "https://example.feishu.cn/docx/T"


def response(data, ok=True):
    return SimpleNamespace(returncode=0 if ok else 2, stderr="",
                           stdout=json.dumps({"ok": ok, "data": data}))


class Engine:
    def __init__(self):
        self.doc = {"revision_id": 1, "content":
                    '<h5 id="h"><b><span comment-refs="c1">connection failure</span></b></h5>'
                    '<p id="p">preview slow; upload slow</p>',
                    "reference_map": {"comments": {"c1": {"data":
                    '<comment comment-id="C" block-id="h"><quote>connection failure</quote></comment>'}}}}
        self.rows = [{"comment_id": "C", "user_id": "author", "create_time": 1,
                      "is_whole": False, "is_solved": False, "has_more": False,
                      "relation": {"content_deleted": False, "relation": json.dumps(
                          {"doc": {"positionInfo": {"blockID": "h"}, "objVersion": 1}})},
                      "reply_list": {"replies": [{"reply_id": "R", "user_id": "author",
                                                  "create_time": 1, "content": {"text": "review"}}]}}]
        self.updates = 0
        self.fetches = 0
        self.after_update = None
        self.before_fetch = None

    def run(self, args, **kwargs):
        if "+fetch" in args:
            self.fetches += 1
            if self.before_fetch:
                self.before_fetch(self)
            return response({"document": copy.deepcopy(self.doc)})
        if "+list-comments" in args:
            return response({"items": copy.deepcopy(self.rows), "has_more": False})
        if "+update" in args:
            self.updates += 1
            revision = int(args[args.index("--revision-id")+1])
            if revision != self.doc["revision_id"]:
                return response({"result": "failed"}, False)
            old = args[args.index("--pattern")+1]
            content = Path(args[args.index("--content")+1][1:]).read_text(encoding="utf-8")
            new = "".join(ET.fromstring(content).itertext())
            root = ET.fromstring("<doc>"+self.doc["content"]+"</doc>")
            slots = [s for s in text_slots(root) if old in getattr(s[0], s[1])]
            assert len(slots) == 1
            node, attr, _, _ = slots[0]
            setattr(node, attr, getattr(node, attr).replace(old, new, 1))
            self.doc["content"] = "".join(ET.tostring(n, encoding="unicode") for n in root)
            self.doc["revision_id"] += 1
            if self.after_update:
                self.after_update(self)
            return response({"result": "success"})
        raise AssertionError(args)


class CommentTests(unittest.TestCase):
    def setUp(self):
        self.e = Engine()

    def test_selected_title_and_ancestor_replacement_refused_before_write(self):
        records = snapshot(self.e.doc, self.e.rows)
        for body in (
            text_patch(self.e.doc, {"block_id": "h", "old": "connection failure", "new": "network failure"}),
            {"command": "block_replace", "block_id": "h"},
            {"command": "overwrite"},
        ):
            with self.subTest(body=body), self.assertRaises(DocStructureError):
                preflight(self.e.doc, records, body)

    def test_uncommented_run_in_commented_block_can_be_edited(self):
        self.e.doc["content"] = self.e.doc["content"].replace("</b>", "</b> suffix")
        body = text_patch(self.e.doc, {"block_id": "h", "old": "suffix", "new": "revised suffix"})
        preflight(self.e.doc, snapshot(self.e.doc, self.e.rows), body)

    def test_wrong_alias_or_removed_attribute_is_caught(self):
        before = '<p><span comment-refs="c1">same</span></p>'
        for after in (before.replace("c1", "c2"), '<p><span>same</span></p>'):
            with self.assertRaises(DocStructureError):
                verify_xml(before, after)

    def test_alias_renumbering_maps_to_same_real_comment(self):
        before = snapshot(self.e.doc, self.e.rows)
        self.e.doc["content"] = self.e.doc["content"].replace("c1", "c8")
        self.e.doc["reference_map"]["comments"]["c8"] = self.e.doc["reference_map"]["comments"].pop("c1")
        verify_comments(before, snapshot(self.e.doc, self.e.rows))

    def test_reply_status_author_and_detachment_fail_independently(self):
        before = snapshot(self.e.doc, self.e.rows)
        changes = [lambda c: c.update(is_solved=True), lambda c: c.update(user_id="other"),
                   lambda c: c["relation"].update(content_deleted=True),
                   lambda c: c["reply_list"]["replies"][0].update(content={"text": "changed"})]
        for mutate in changes:
            rows = copy.deepcopy(self.e.rows)
            mutate(rows[0])
            with self.assertRaises(DocStructureError):
                verify_comments(before, snapshot(self.e.doc, rows))

    def test_existing_detached_comment_stays_as_history(self):
        self.e.rows[0]["relation"] = {"content_deleted": True, "relation": "{}"}
        self.e.doc["content"] = '<p id="p">plain text</p>'
        before = snapshot(self.e.doc, self.e.rows)
        verify_comments(before, snapshot(self.e.doc, self.e.rows))

    def test_partial_comment_without_position_is_unknown_not_safe(self):
        self.e.rows[0]["relation"]["relation"] = "{}"
        with self.assertRaises(DocStructureError):
            snapshot(self.e.doc, self.e.rows)

    def test_second_unmapped_selection_in_same_block_does_not_become_safe(self):
        self.e.doc["content"] = self.e.doc["content"].replace("</b>", "</b> suffix")
        other = copy.deepcopy(self.e.rows[0])
        other["comment_id"] = "unmapped"
        self.e.rows.append(other)
        body = text_patch(self.e.doc, {"block_id": "h", "old": "suffix", "new": "changed suffix"})
        with self.assertRaises(DocStructureError):
            preflight(self.e.doc, snapshot(self.e.doc, self.e.rows), body)

    def test_permission_and_incomplete_reply_pages_fail_closed(self):
        denied = response({"error": "denied"}, False)
        with self.assertRaises(DocStructureError):
            read_comments(lambda *a, **k: denied, URL, "bot")
        row = copy.deepcopy(self.e.rows[0])
        row["has_more"] = True
        answers = [response({"items": [row], "has_more": False}),
                   response({"items": []})]
        with self.assertRaises(DocStructureError):
            read_comments(lambda *a, **k: answers.pop(0), URL, "bot")

    def test_comments_and_replies_paginate_and_repeated_cursor_fails(self):
        row = copy.deepcopy(self.e.rows[0])
        row["has_more"] = True
        calls = []
        responses = [
            response({"items": [row], "has_more": True, "page_token": "next"}),
            response({"items": [], "has_more": False}),
            response({"items": [{"reply_id": "one"}], "has_more": True, "page_token": "r2"}),
            response({"items": [{"reply_id": "two"}], "has_more": False}),
        ]
        def run(args, **kwargs):
            calls.append(args)
            return responses.pop(0)
        result = read_comments(run, URL, "bot")
        self.assertEqual(len(result[0]["reply_list"]["replies"]), 2)
        self.assertIn("next", calls[1])
        self.assertIn("r2", calls[3])
        repeat = response({"items": [], "has_more": True, "page_token": "same"})
        with self.assertRaises(DocStructureError):
            read_comments(lambda *a, **k: repeat, URL, "bot")

    def test_duplicate_old_text_and_cross_format_are_refused(self):
        for content, old in (('<p id="p">same same</p>', "same"),
                             ('<p id="p"><b>first</b> second</p>', "first second")):
            self.e.doc["content"] = content
            with self.assertRaises(DocStructureError):
                text_patch(self.e.doc, {"block_id": "p", "old": old, "new": "changed"})

    def test_replacement_explicitly_preserves_inline_style_and_link(self):
        self.e.doc["content"] = '<h5 id="h"><b><a href="https://example.test">old &amp; value</a></b></h5>'
        body = text_patch(self.e.doc, {"block_id": "h", "old": "old & value", "new": "new < value"})
        content = ET.fromstring(body["content"])
        self.assertEqual("".join(content.itertext()), "new <")
        self.assertIsNotNone(content.find(".//b"))
        self.assertEqual(content.find(".//a").get("href"), "https://example.test")


class InlineReadbackTests(unittest.TestCase):
    def test_native_strike_split_preserves_text_and_mention(self):
        same_user = '<del><cite type="user" user-id="one"/></del>'
        expected = '<p><del>before 6 m/s after</del>' + same_user + '</p>'
        split = '<p><del>before </del><s>6 m/s</s><del> after</del>' + same_user + '</p>'
        self.assertTrue(verify_xml(expected, split)['structure_verified'])
        for modified in (split.replace('<s>6 m/s</s>', '6 m/s'),
                         split.replace('user-id="one"', 'user-id="two"'),
                         split.replace('6 m/s</s>', '6 m/s!</s>')):
            with self.subTest(modified=modified), self.assertRaises(DocStructureError):
                verify_xml(expected, modified)


class SyncedCommentTests(unittest.TestCase):
    def setUp(self):
        engine = Engine()
        self.doc = {'document_id': 'T', 'revision_id': 1, 'content':
                    '<synced-source id="src"><p id="selected">source text</p></synced-source>'
                    '<synced_reference id="ref" src-block-id="src" src-token="T"/>'
                    '<synced_reference id="other-ref" src-block-id="src" src-token="T"/>'
                    '<p id="free">unrelated wording</p>'}
        self.row = dict(engine.rows[0], parent_type='SYNCED_REFERENCE_BLOCK', parent_token='ref',
                        extra={'content_anchor_id':'ref'}, quote='source text', relation=None)
        self.blocks = {'ref': {'reference_synced': {'source_block_id':'src', 'source_document_id':'T'},
                               'comment_ids':['C']}, 'selected':{'comment_ids':['C']}}

    def test_protects_source_and_both_references(self):
        records = snapshot(self.doc, [self.row], self.blocks)
        self.assertEqual(set(records['C']['blocks']), {'src','selected','ref','other-ref'})
        preflight(self.doc, records, {'command':'block_replace','block_id':'free'})
        with self.assertRaises(DocStructureError):
            preflight(self.doc, records, text_patch(self.doc, {'block_id':'selected','old':'source','new':'new'}))
        with self.assertRaises(DocStructureError):
            preflight(self.doc, records, {'command':'block_replace','block_id':'other-ref'})

    def test_rejects_missing_or_unrelated_native_anchor(self):
        for blocks in ({'ref':self.blocks['ref']},
                       {**self.blocks,'unrelated':{'comment_ids':['C']}}):
            with self.subTest(blocks=blocks), self.assertRaises(DocStructureError):
                snapshot(self.doc,[self.row],blocks)


class CrossBlockCommentTests(unittest.TestCase):
    """A range has one relation anchor; every selected block remains protected."""

    def setUp(self):
        self.e = Engine()
        self.e.doc["content"] = (
            '<h4 id="h"><span comment-refs="c1">start</span></h4>'
            '<ul><li id="m"><span comment-refs="c1">middle</span></li>'
            '<li id="end"><span comment-refs="c1">end</span></li></ul>'
            '<p id="free">editable</p>')
        self.e.doc["reference_map"]["comments"]["c1"]["data"] = (
            '<comment comment-id="C" start-block-id="h" end-block-id="end">'
            '<quote>start middle end</quote></comment>')

    def test_range_with_single_start_anchor_protects_every_selected_block(self):
        records = snapshot(self.e.doc, self.e.rows)
        self.assertEqual(records["C"]["blocks"], ["end", "h", "m"])
        preflight(self.e.doc, records, {"command": "block_replace", "block_id": "free"})
        for bid in ("h", "m", "end"):
            with self.subTest(block=bid), self.assertRaises(DocStructureError):
                preflight(self.e.doc, records, {"command": "block_replace", "block_id": bid})

    def test_wrong_anchor_is_not_accepted_as_a_range(self):
        self.e.rows[0]["relation"]["relation"] = json.dumps({"positionInfo": {"blockID": "m"}})
        with self.assertRaises(DocStructureError):
            snapshot(self.e.doc, self.e.rows)

    def test_wrong_or_missing_range_endpoints_fail(self):
        reference = self.e.doc["reference_map"]["comments"]["c1"]
        original = reference["data"]
        for replacement in (
            original.replace('end-block-id="end"', 'end-block-id="missing"'),
            original.replace('start-block-id="h"', 'start-block-id="m"'),
            original.replace('end-block-id="end"', ''),
        ):
            reference["data"] = replacement
            with self.subTest(reference=replacement), self.assertRaises(DocStructureError):
                snapshot(self.e.doc, self.e.rows)

    def test_extra_selection_outside_declared_range_fails(self):
        self.e.doc["content"] += '<p id="extra"><span comment-refs="c1">extra</span></p>'
        with self.assertRaises(DocStructureError):
            snapshot(self.e.doc, self.e.rows)

    def test_duplicate_block_ids_fail(self):
        self.e.doc["content"] += '<p id="m">duplicate</p>'
        with self.assertRaises(DocStructureError):
            snapshot(self.e.doc, self.e.rows)

    def test_removed_end_selection_fails(self):
        self.e.doc["content"] = self.e.doc["content"].replace(
            '<li id="end"><span comment-refs="c1">end</span></li>', '<li id="end">end</li>')
        with self.assertRaises(DocStructureError):
            snapshot(self.e.doc, self.e.rows)

    def test_midrange_text_and_reply_changes_are_detected(self):
        before = snapshot(self.e.doc, self.e.rows)
        changed = copy.deepcopy(self.e.doc)
        changed["content"] = changed["content"].replace('>middle<', '>changed<')
        with self.assertRaises(DocStructureError):
            verify_comments(before, snapshot(changed, self.e.rows))
        rows = copy.deepcopy(self.e.rows)
        rows[0]["reply_list"]["replies"][0]["content"] = {"text": "changed reply"}
        with self.assertRaises(DocStructureError):
            verify_comments(before, snapshot(self.e.doc, rows))

    def test_alias_renumbering_preserves_full_range(self):
        before = snapshot(self.e.doc, self.e.rows)
        self.e.doc["content"] = self.e.doc["content"].replace('comment-refs="c1"', 'comment-refs="c9"')
        refs = self.e.doc["reference_map"]["comments"]
        refs["c9"] = refs.pop("c1")
        verify_comments(before, snapshot(self.e.doc, self.e.rows))


class WriteAndBatchTests(unittest.TestCase):
    def setUp(self):
        self.e = Engine()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run_patch = patch.object(d, "run_lark", side_effect=self.e.run)
        self.run_patch.start()
        self.addCleanup(self.run_patch.stop)
        d._READ_AS_USER = None

    def single(self, recover=False):
        path = self.root / "one.json"
        if not path.exists():
            body = text_patch(self.e.doc, {"block_id": "p", "old": "preview slow", "new": "preview fast"})
            path.write_text(json.dumps({"docx": body}), encoding="utf-8")
        return d._write_docx(SimpleNamespace(url=URL, patch=str(path), apply=not recover, recover=recover),
                            "bot", {"token": "T"}, json.loads(path.read_text()))

    def batch(self, changes=None, resume=False, apply=True):
        path = self.root / "changes.json"
        if not path.exists():
            path.write_text(json.dumps({"changes": changes or [
                {"block_id": "p", "old": "preview slow", "new": "preview fast"},
                {"block_id": "p", "old": "upload slow", "new": "upload fast"}]}), encoding="utf-8")
        return edits.edit_text(d, SimpleNamespace(url=URL, changes=str(path),
            state=str(self.root / "state"), apply=apply, resume=resume), "bot", {"token": "T"})

    def test_normal_write_and_repeat_have_one_mutation(self):
        self.assertEqual(self.single(), 0)
        self.assertEqual(self.single(), 0)
        self.assertEqual(self.e.updates, 1)
        receipt = json.loads((self.root / "one.docx-receipt.json").read_text())
        self.assertTrue(receipt["comments_verified"])

    def test_body_success_with_comment_detached_is_failure_and_no_replay(self):
        self.e.after_update = lambda e: e.rows[0]["relation"].update(content_deleted=True)
        self.assertEqual(self.single(), 2)
        self.assertEqual(self.single(), 2)
        self.assertEqual(self.e.updates, 1)

    def test_comment_only_race_before_mutation_is_refused(self):
        def race(e):
            if e.fetches == 2:
                e.rows[0]["is_solved"] = True
        self.e.before_fetch = race
        self.assertEqual(self.single(), 2)
        self.assertEqual(self.e.updates, 0)

    def test_document_revision_race_before_mutation_is_refused(self):
        def race(e):
            if e.fetches == 2:
                e.doc["revision_id"] += 1
        self.e.before_fetch = race
        self.assertEqual(self.single(), 2)
        self.assertEqual(self.e.updates, 0)

    def test_timeout_after_write_recovered_without_replay(self):
        def timeout(e):
            e.after_update = None
            raise subprocess.TimeoutExpired("synthetic update", 1)
        self.e.after_update = timeout
        self.assertEqual(self.single(), 2)
        self.assertEqual(self.single(recover=True), 0)
        self.assertEqual(self.e.updates, 1)

    def test_timeout_without_known_result_never_replays(self):
        original = self.e.run
        attempts = []
        def unknown(args, **kwargs):
            if "+update" in args:
                attempts.append(args)
                raise subprocess.TimeoutExpired("unknown remote state", 1)
            return original(args, **kwargs)
        with patch.object(d, "run_lark", side_effect=unknown):
            self.assertEqual(self.single(), 2)
            self.assertEqual(self.single(recover=True), 2)
            self.assertEqual(self.single(), 2)
        self.assertEqual(len(attempts), 1)

    def test_partial_success_response_stops_batch_before_next_edit(self):
        original = self.e.run
        def partial(args, **kwargs):
            result = original(args, **kwargs)
            if "+update" in args:
                return response({"result": "partial", "warnings": ["synthetic partial write"]})
            return result
        with patch.object(d, "run_lark", side_effect=partial):
            self.assertEqual(self.batch(), 2)
        self.assertEqual(self.e.updates, 1)
        journal = json.loads((self.root / "state" / "edit-0001.docx-state.json").read_text())
        self.assertEqual(journal["write_response"]["payload"]["data"]["warnings"],
                         ["synthetic partial write"])

    def test_rejected_response_is_retained_and_never_replayed(self):
        original = self.e.run
        attempts = []
        def reject(args, **kwargs):
            if "+update" in args:
                attempts.append(args)
                return SimpleNamespace(returncode=2, stdout="", stderr=json.dumps({
                    "ok": False, "error": {"code": "INVALID_PARENT", "message": "Expected li"}}))
            return original(args, **kwargs)
        with patch.object(d, "run_lark", side_effect=reject):
            self.assertEqual(self.single(), 2)
            journal = json.loads((self.root / "one.docx-state.json").read_text())
            self.assertEqual(journal["write_response"]["returncode"], 2)
            self.assertEqual(journal["write_response"]["payload"]["error"]["code"], "INVALID_PARENT")
            self.assertEqual(self.single(recover=True), 2)
            self.assertEqual(self.single(), 2)
        self.assertEqual(len(attempts), 1)

    def test_batch_preflight_checks_later_danger_before_first_write(self):
        self.assertEqual(self.batch([
            {"block_id": "p", "old": "preview slow", "new": "preview fast"},
            {"block_id": "h", "old": "connection failure", "new": "network failure"}]), 2)
        self.assertEqual(self.e.updates, 0)

    def test_dry_batch_apply_and_resume_do_not_duplicate(self):
        self.assertEqual(self.batch(apply=False), 0)
        self.assertEqual(self.e.updates, 0)
        self.assertEqual(self.batch(resume=True), 0)
        self.assertEqual(self.batch(resume=True), 0)
        self.assertEqual(self.e.updates, 2)

    def test_batch_timeout_after_first_update_then_resume(self):
        def timeout(e):
            e.after_update = None
            raise subprocess.TimeoutExpired("synthetic", 1)
        self.e.after_update = timeout
        self.assertEqual(self.batch(), 2)
        self.assertEqual(self.batch(resume=True), 0)
        self.assertEqual(self.e.updates, 2)

    def test_resume_rejects_changed_input_and_remote_edits(self):
        self.assertEqual(self.batch(apply=False), 0)
        self.e.doc["revision_id"] += 1
        self.assertEqual(self.batch(resume=True), 2)
        self.assertEqual(self.e.updates, 0)

    def test_batch_cannot_adopt_remote_edit_after_successful_verification(self):
        def race(e):
            # Batch observe, write preflight, write reread, write verify, checkpoint.
            if e.fetches == 5:
                e.doc["content"] += '<p id="external">concurrent addition</p>'
                e.doc["revision_id"] += 1
        self.e.before_fetch = race
        self.assertEqual(self.batch(), 2)
        self.assertEqual(self.e.updates, 1)
        state = json.loads((self.root / "state" / "batch.json").read_text())
        self.assertIsNotNone(state["pending"])

    def test_changed_batch_input_cannot_resume(self):
        self.assertEqual(self.batch(apply=False), 0)
        path = self.root / "changes.json"
        changes = json.loads(path.read_text())
        changes["changes"][0]["new"] = "different request"
        path.write_text(json.dumps(changes))
        self.assertEqual(self.batch(resume=True), 2)
        self.assertEqual(self.e.updates, 0)

    def test_same_document_local_writer_is_excluded(self):
        with edits.document_lock("T"):
            self.assertEqual(self.batch(), 2)
            self.assertEqual(self.single(), 2)
        self.assertEqual(self.e.updates, 0)

    def test_identity_switch_cannot_resume(self):
        self.assertEqual(self.batch(apply=False), 0)
        d._READ_AS_USER = "different-user-profile"
        try:
            self.assertEqual(self.batch(resume=True), 2)
        finally:
            d._READ_AS_USER = None
        self.assertEqual(self.e.updates, 0)


class CommentMigrationMentionDowngradeTests(unittest.TestCase):
    """Covers mention-free comment migration copies and counterexamples."""

    def test_reanchor_keeps_thread_with_image_or_other_author_before_writing(self):
        first = {"user_id": "author", "reply_id": "1", "create_time": 1,
                 "content": {"elements": [{"type": "text", "text": "首条"}]}}
        for extra in ({"extra": {"image_list": ["image-key"]}}, {"user_id": "other"}):
            last = dict(first, reply_id="2", **extra)
            row = {"comment_id": "C", "reply_list": {"replies": [first, last]}}
            with self.subTest(extra=extra), self.assertRaises(DocStructureError):
                reanchor_payloads(row, "author", {})
            if "extra" in extra:
                with self.assertRaises(DocStructureError):
                    migrate_comments(lambda *a, **kw: self.fail("发生写入"), target_url=URL,
                                     bot="test", comments=[row], target_block_id="B", apply=True)

    def test_reanchor_reads_directory_and_checks_actual_copy_before_archiving(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "directory.json"
            path.write_text('[{"open_id":"ou_test","name":"测试甲"}]', encoding="utf8")
            names = migration_names(path)
        reply = {"user_id": "author", "reply_id": "1", "create_time": 1,
                 "content": {"elements": [{"type": "person", "person": {"user_id": "ou_test"}}]}}
        source = {"comment_id": "C1", "quote": "原选区", "reply_list": {"replies": [reply]}}
        parts = reanchor_payloads(source, "author", names)
        self.assertEqual(parts, [[{"type": "text", "text": "[迁移评论｜原文引用：「原选区」]\n@/测试甲"}]])
        copy_row = {"comment_id": "C2", "reply_list": {"replies": [
            dict(reply, content={"elements": migrated_native_reply(parts[0])})]}}
        verify_reanchored_copy(source, copy_row, "author", names)
        for bad in ([{"type":"text","text":"@/测试甲"}], reply["content"]["elements"]):
            copy_row["reply_list"]["replies"][0]["content"]["elements"] = bad
            with self.assertRaises(DocStructureError):
                verify_reanchored_copy(source, copy_row, "author", names)

    def test_neutralize_mention_text_and_counterexamples(self):
        self.assertEqual(neutralize_mention_text("@测试人A 请看下"), "@/测试人A 请看下")
        self.assertEqual(neutralize_mention_text("请@Alice_Wu、＠李四 确认"), "请@/Alice_Wu、@/李四 确认")
        # Counterexamples that MUST stay untouched:
        for safe in (
            "联系 alice.wu+1@example.com 核对",
            "参考 https://x.com/@handle/status/1 与 https://example.com?u=@bob",
            "已降级 @/张三 和 /@李四 和 \\@王五 和 @ 赵六",
            "帧率 @30fps 不算人名",
        ):
            with self.subTest(safe=safe):
                self.assertEqual(neutralize_mention_text(safe), safe)

    def test_downgrade_native_person_and_mention_user_preserves_text_and_links(self):
        native_reply = {
            "elements": [
                {"type": "text_run", "text_run": {"text": "请 "}},
                {"type": "person", "person": {"user_id": "ou_syn_001"}},
                {"type": "text_run", "text_run": {"text": " 与 @行内测试人 看下 "}},
                {"type": "docs_link", "docs_link": {"url": "https://example.feishu.cn/docx/doxcnSYN123"}},
                {"type": "text_run", "text_run": {"text": " 以及外部 "}},
                {"type": "link", "link": "https://example.com/@keep"},
                {"type": "text_run", "text_run": {"text": " 邮箱 dev@example.com"}},
            ]
        }
        elems, stats = downgrade_reply_elements(native_reply, user_names={"ou_syn_001": "测试人甲"})
        self.assertEqual(stats["structured_mentions_downgraded"], 1)
        self.assertEqual(stats["inline_mentions_downgraded"], 1)
        self.assertEqual(stats["links_preserved"], 2)
        # Zero mention elements anywhere:
        self.assertTrue(all(e["type"] in ("text", "link") for e in elems))
        self.assertFalse(any("mention_user" in e or "person" in e for e in elems))
        # Feishu cloud doc link preserved as native link element; external URL preserved as text:
        self.assertEqual(
            elems,
            [
                {"type": "text", "text": "请 @/测试人甲 与 @/行内测试人 看下 "},
                {"type": "link", "link": "https://example.feishu.cn/docx/doxcnSYN123"},
                {"type": "text", "text": " 以及外部 https://example.com/@keep 邮箱 dev@example.com"},
            ],
        )

    def test_write_format_mention_user_element_is_downgraded_and_unknown_type_fails_closed(self):
        write_payload = [
            {"type": "mention_user", "mention_user": "ou_syn_002", "text": "测试人乙"},
            {"type": "text", "text": " 已确认"},
        ]
        elems, stats = downgrade_reply_elements(write_payload)
        self.assertEqual(elems, [{"type": "text", "text": "@/测试人乙 已确认"}])
        self.assertEqual(stats["structured_mentions_downgraded"], 1)
        with self.assertRaises(DocStructureError):
            downgrade_reply_elements([{"type": "unsupported_widget", "value": "x"}])
        with self.assertRaises(DocStructureError):
            assert_no_mention_elements([{"type": "mention_user", "mention_user": "ou_syn_002"}])
        with self.assertRaises(DocStructureError):
            assert_no_mention_elements([{"type": "text", "text": "未降级 @张三"}])

    def test_build_plan_preserves_quote_and_folds_replies_only_for_full_comment(self):
        src = [{
            "comment_id": "C_ORIG",
            "quote": "原选区含 @引用人A",
            "reply_list": {"replies": [
                {"reply_id": "R1", "user_id": "ou_a", "content": {"elements": [
                    {"type": "person", "person": {"user_id": "ou_syn_1"}},
                    {"type": "text_run", "text_run": {"text": " 首条正文"}},
                ]}},
                {"reply_id": "R2", "user_id": "ou_b", "content": {"elements": [
                    {"type": "text_run", "text_run": {"text": "追评参考 "}},
                    {"type": "docs_link", "docs_link": {"url": "https://demo.feishu.cn/docx/doxcnREF"}},
                ]}},
            ]},
        }]
        local_plan = build_migrated_comment_plan(src, target_block_id="blk_new", user_names={"ou_syn_1": "测试人1"})
        self.assertFalse(local_plan[0]["full_comment"])
        self.assertEqual(local_plan[0]["folded_replies_count"], 0)
        self.assertEqual(len(local_plan[0]["followup_replies"]), 1)
        self.assertIn("原文引用：「原选区含 @/引用人A」", local_plan[0]["root_elements"][0]["text"])
        self.assertIn("@/测试人1 首条正文", local_plan[0]["root_elements"][0]["text"])

        whole_plan = build_migrated_comment_plan(src, full_comment=True, user_names={"ou_syn_1": "测试人1"})
        self.assertTrue(whole_plan[0]["full_comment"])
        self.assertEqual(whole_plan[0]["folded_replies_count"], 1)
        self.assertEqual(whole_plan[0]["followup_replies"], [])
        self.assertEqual(whole_plan[0]["root_elements"][1], {"type": "link", "link": "https://demo.feishu.cn/docx/doxcnREF"})

    def test_same_block_live_original_comment_is_refused_preserving_original_first(self):
        src = [{
            "comment_id": "C_LIVE",
            "is_whole": False,
            "relation": {"content_deleted": False, "relation": json.dumps({"doc": {"positionInfo": {"blockID": "blk_1"}}})},
            "reply_list": {"replies": [{"reply_id": "R1", "content": {"elements": [{"type": "text_run", "text_run": {"text": "hi"}}]}}]},
        }]
        with self.assertRaisesRegex(DocStructureError, "优先保留原评论"):
            migrate_comments(
                lambda *a, **k: None,
                target_url=URL,
                bot="bot",
                comments=src,
                target_block_id="blk_1",
                source_same_target=True,
                apply=False,
            )

    def test_migrate_comments_apply_sends_zero_mentions_and_verifies_readback(self):
        src = [{
            "comment_id": "C_SRC",
            "quote": "原句",
            "reply_list": {"replies": [
                {"reply_id": "R1", "user_id": "ou_a", "content": {"elements": [
                    {"type": "person", "person": {"user_id": "ou_syn_9"}},
                    {"type": "text_run", "text_run": {"text": " 看下 "}},
                    {"type": "docs_link", "docs_link": {"url": "https://demo.feishu.cn/docx/doxcnDOC"}},
                ]}},
                {"reply_id": "R2", "user_id": "ou_b", "content": {"elements": [
                    {"type": "text_run", "text_run": {"text": "补充 @测试人B"}},
                ]}},
            ]},
        }]
        sent_payloads = []

        def fake_run(args, **kwargs):
            if "+add-comment" in args:
                content = json.loads(Path(args[args.index("--content") + 1][1:]).read_text(encoding="utf-8"))
                sent_payloads.append(("add-comment", content))
                return response({"comment_id": "C_NEW_1"})
            if "+add-reply" in args:
                content = json.loads(Path(args[args.index("--content") + 1][1:]).read_text(encoding="utf-8"))
                sent_payloads.append(("add-reply", content))
                return response({"reply_id": "R_NEW_2", "created": True})
            if "+list-comments" in args:
                return response({"items": [{
                    "comment_id": "C_NEW_1",
                    "has_more": False,
                    "reply_list": {"replies": [
                        {"reply_id": "R_NEW_1", "content": {"elements": [
                            {"type": "text_run", "text_run": {"text": "[迁移评论｜原文引用：「原句」]\n@/测试人9 看下 "}},
                            {"type": "docs_link", "docs_link": {"url": "https://demo.feishu.cn/docx/doxcnDOC"}},
                        ]}},
                        {"reply_id": "R_NEW_2", "content": {"elements": [
                            {"type": "text_run", "text_run": {"text": "补充 @/测试人B"}},
                        ]}},
                    ]},
                }], "has_more": False})
            raise AssertionError(args)

        res = migrate_comments(
            fake_run,
            target_url=URL,
            bot="bot",
            comments=src,
            target_block_id="blk_target",
            user_names={"ou_syn_9": "测试人9"},
            apply=True,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["verification"]["leaked_mentions"], 0)
        self.assertEqual(len(sent_payloads), 2)
        for _, payload in sent_payloads:
            self.assertFalse(any(e.get("type") in ("mention_user", "person") for e in payload))

        # Counterexample: leaked person element in readback MUST fail verification!
        bad_rows = [{"comment_id": "C_NEW_1", "reply_list": {"replies": [
            {"reply_id": "R_BAD", "content": {"elements": [{"type": "person", "person": {"user_id": "ou_leak"}}]}}
        ]}}]
        with self.assertRaisesRegex(DocStructureError, "未降级 mention"):
            verify_migrated_readback(bad_rows, ["C_NEW_1"])

    def test_real_feishu_protobuf_null_union_fields_do_not_false_positive(self):
        # Real Feishu drive +list-comments returns null sibling union keys on every element.
        wire_reply = {
            "elements": [
                {"docs_link": None, "person": None, "text_run": {"text": "请 "}, "type": "text_run"},
                {"docs_link": None, "person": {"user_id": "ou_syn_real"}, "text_run": None, "type": "person"},
                {"docs_link": None, "person": None, "text_run": {"text": " 看 "}, "type": "text_run"},
                {"docs_link": {"url": "https://example.feishu.cn/docx/doxcnSYN456"},
                 "person": None, "text_run": None, "type": "docs_link"},
            ]
        }
        elems, stats = downgrade_reply_elements(wire_reply, user_names={"ou_syn_real": "测试人甲"})
        self.assertEqual(stats["structured_mentions_downgraded"], 1)
        self.assertEqual(stats["links_preserved"], 1)
        self.assertEqual(elems[0], {"type": "text", "text": "请 @/测试人甲 看 "})
        self.assertEqual(elems[1], {"type": "link", "link": "https://example.feishu.cn/docx/doxcnSYN456"})

        wire_readback = [{
            "comment_id": "C_WIRE",
            "reply_list": {"replies": [{
                "reply_id": "R_WIRE",
                "content": {"elements": [
                    {"docs_link": None, "person": None, "text_run": {"text": "请 @/测试人甲 看 "}, "type": "text_run"},
                    {"docs_link": {"url": "https://example.feishu.cn/docx/doxcnSYN456"},
                     "person": None, "text_run": None, "type": "docs_link"},
                ]},
            }]},
        }]
        ver = verify_migrated_readback(wire_readback, ["C_WIRE"])
        self.assertTrue(ver["migrated_readback_verified"])
        self.assertEqual(ver["leaked_mentions"], 0)


if __name__ == "__main__":
    unittest.main()
