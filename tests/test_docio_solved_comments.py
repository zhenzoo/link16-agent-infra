"""Regression tests for resolved (is_solved=True) inline comments in docio write/move.

Covers the 2026-11-30 production blocker reported on independent Audio/Firmware chapters:
  - Resolved inline comments (is_solved=True, content_deleted=False, blockID still set)
    must NOT block block_replace, str_replace, or block_move_after.
  - Post-write readback (verify_comments) must allow anchor detachment on the edited
    block for already-solved comments while STILL enforcing strict identity/reply/status
    preservation and STILL protecting every unresolved comment and untouched block.
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "feishu"))
import docio_cli as d  # noqa: E402
from doc_structure import DocStructureError  # noqa: E402
from docio_comments import preflight, snapshot, text_patch, verify_comments  # noqa: E402
from docio_move import check_comment_ranges  # noqa: E402

URL = "https://example.feishu.cn/docx/SOLVED"


def _resp(data, ok=True):
    return SimpleNamespace(
        returncode=0 if ok else 2,
        stderr="",
        stdout=json.dumps({"ok": ok, "data": data}, ensure_ascii=False),
    )


def _row(cid, bid, *, solved, deleted=False, text="review note"):
    return {
        "comment_id": cid,
        "user_id": "ou_author",
        "create_time": 100,
        "is_whole": False,
        "is_solved": solved,
        "has_more": False,
        "relation": {
            "content_deleted": deleted,
            "relation": json.dumps({"doc": {"positionInfo": {"blockID": bid}, "objVersion": 1}})
            if bid
            else "{}",
        },
        "reply_list": {
            "replies": [
                {
                    "reply_id": f"R_{cid}",
                    "user_id": "ou_author",
                    "create_time": 100,
                    "content": {"text": text},
                }
            ]
        },
    }


class SolvedCommentTests(unittest.TestCase):
    def test_solved_inline_comment_does_not_block_replace_or_str_replace(self):
        # Real Feishu state after clicking Resolve: XML has no comment-refs,
        # but drive +list-comments still returns is_solved=True, content_deleted=False, blockID=blk_7.
        doc = {
            "revision_id": 10,
            "content": '<p id="blk_7">old spec row 7</p><p id="blk_8">untouched</p>',
            "reference_map": {},
        }
        rows = [_row("C_SOLVED", "blk_7", solved=True, deleted=False)]
        records = snapshot(doc, rows)

        pf_block = preflight(doc, records, {"command": "block_replace", "block_id": "blk_7"})
        self.assertEqual(pf_block["comment_preflight"], "passed")
        self.assertEqual(pf_block["protected_blocks"], [])
        self.assertEqual(pf_block["affected_blocks"], ["blk_7"])

        patch_body = text_patch(doc, {"block_id": "blk_7", "old": "old spec", "new": "new spec"})
        pf_str = preflight(doc, records, patch_body)
        self.assertEqual(pf_str["comment_preflight"], "passed")
        self.assertEqual(pf_str["affected_blocks"], ["blk_7"])

    def test_solved_comment_with_residual_xml_ref_does_not_block_str_replace(self):
        doc = {
            "revision_id": 10,
            "content": '<p id="blk_7"><span comment-refs="c1">old spec</span></p>',
            "reference_map": {
                "comments": {
                    "c1": {"data": '<comment comment-id="C_SOLVED" block-id="blk_7"><quote>old spec</quote></comment>'}
                }
            },
        }
        rows = [_row("C_SOLVED", "blk_7", solved=True, deleted=False)]
        records = snapshot(doc, rows)
        patch_body = text_patch(doc, {"block_id": "blk_7", "old": "old spec", "new": "new spec"})
        pf = preflight(doc, records, patch_body)
        self.assertEqual(pf["comment_preflight"], "passed")

    def test_unsolved_comment_on_same_block_still_blocks_even_when_sibling_solved(self):
        doc = {
            "revision_id": 10,
            "content": '<p id="blk_7">old spec row 7</p>',
            "reference_map": {},
        }
        rows = [
            _row("C_SOLVED", "blk_7", solved=True, deleted=False),
            _row("C_OPEN", "blk_7", solved=False, deleted=False),
        ]
        records = snapshot(doc, rows)
        with self.assertRaisesRegex(DocStructureError, "整块替换覆盖评论原文"):
            preflight(doc, records, {"command": "block_replace", "block_id": "blk_7"})
        patch_body = text_patch(doc, {"block_id": "blk_7", "old": "old spec", "new": "new spec"})
        with self.assertRaisesRegex(DocStructureError, "替换覆盖评论选区"):
            preflight(doc, records, patch_body)

    def test_overwrite_still_refused_when_doc_has_solved_comment_history(self):
        doc = {"revision_id": 10, "content": '<p id="blk_7">old spec</p>', "reference_map": {}}
        records = snapshot(doc, [_row("C_SOLVED", "blk_7", solved=True, deleted=False)])
        with self.assertRaisesRegex(DocStructureError, "整篇覆盖含评论文档被拒绝"):
            preflight(doc, records, {"command": "overwrite"})

    def test_solved_cross_block_comment_does_not_block_move(self):
        doc = {"content": '<p id="a">first</p><p id="b">second</p><p id="anchor">target</p>'}
        records = {"C_SOLVED": {"deleted": False, "whole": False, "solved": True, "blocks": ["a", "b"]}}
        check_comment_ranges(doc, records, ["a"], "anchor")

    def test_verify_comments_allows_solved_anchor_detach_only_on_edited_block(self):
        before_doc = {
            "revision_id": 10,
            "content": '<p id="blk_7">old</p><p id="blk_other">keep</p>',
            "reference_map": {},
        }
        before_rows = [
            _row("C_EDITED", "blk_7", solved=True, deleted=False),
            _row("C_OTHER", "blk_other", solved=True, deleted=False),
        ]
        before = snapshot(before_doc, before_rows)

        # After block_replace on blk_7, Feishu detaches C_EDITED (content_deleted=True, blocks=[]).
        after_doc = {
            "revision_id": 11,
            "content": '<p id="blk_7_new">new</p><p id="blk_other">keep</p>',
            "reference_map": {},
        }
        after_rows = [
            _row("C_EDITED", None, solved=True, deleted=True),
            _row("C_OTHER", "blk_other", solved=True, deleted=False),
        ]
        after = snapshot(after_doc, after_rows)

        # Post-write readback with affected_blocks=["blk_7"] passes.
        ver = verify_comments(before, after, affected_blocks=["blk_7"])
        self.assertTrue(ver["comments_verified"])

        # Pre-write race check (affected_blocks=None) still rejects any mutation.
        with self.assertRaises(DocStructureError):
            verify_comments(before, after)

        # Untouched block's solved comment detaching MUST still fail readback.
        bad_other = copy.deepcopy(after_rows)
        bad_other[1] = _row("C_OTHER", None, solved=True, deleted=True)
        with self.assertRaises(DocStructureError):
            verify_comments(before, snapshot(after_doc, bad_other), affected_blocks=["blk_7"])

        # Solved comment losing a reply, flipping back to unsolved, or disappearing MUST fail.
        for mutate in (
            lambda rs: rs[0].update(is_solved=False),
            lambda rs: rs[0]["reply_list"]["replies"][0].update(content={"text": "tampered"}),
            lambda rs: rs.pop(0),
        ):
            mutated = copy.deepcopy(after_rows)
            mutate(mutated)
            with self.subTest(mutate=mutate), self.assertRaises(DocStructureError):
                verify_comments(before, snapshot(after_doc, mutated), affected_blocks=["blk_7"])

    def test_snapshot_tolerates_solved_comment_without_blocks_after_detach(self):
        doc = {"revision_id": 11, "content": '<p id="blk_new">new</p>', "reference_map": {}}
        # Even if Feishu leaves content_deleted=False with empty relation on a resolved comment:
        solved_empty = _row("C_SOLVED", None, solved=True, deleted=False)
        records = snapshot(doc, [solved_empty])
        self.assertEqual(records["C_SOLVED"]["blocks"], [])

        # Counterexample: unsolved comment with empty relation MUST still fail closed.
        open_empty = _row("C_OPEN", None, solved=False, deleted=False)
        with self.assertRaisesRegex(DocStructureError, "无法定位"):
            snapshot(doc, [open_empty])

    def test_write_docx_block_replace_end_to_end_with_solved_comment_detach(self):
        state = {
            "doc": {
                "revision_id": 210,
                "content": '<p id="blk_311">old audio 3.1.1</p><p id="blk_keep">keep</p>',
                "reference_map": {},
            },
            "rows": [_row("C_311", "blk_311", solved=True, deleted=False)],
        }

        def fake_run(args, **kwargs):
            if "+fetch" in args:
                return _resp({"document": copy.deepcopy(state["doc"])})
            if "+list-comments" in args:
                return _resp({"items": copy.deepcopy(state["rows"]), "has_more": False})
            if "+update" in args:
                self.assertIn("block_replace", args)
                state["doc"]["revision_id"] = 211
                state["doc"]["content"] = '<p id="blk_311_v2">updated audio 3.1.1</p><p id="blk_keep">keep</p>'
                # Feishu server marks resolved comment detached after replacing blk_311.
                state["rows"][0]["relation"] = {"content_deleted": True, "relation": "{}"}
                return _resp({"result": "success"})
            raise AssertionError(f"unexpected lark args: {args}")

        with tempfile.TemporaryDirectory() as tmp, patch.object(d, "run_lark", side_effect=fake_run):
            d._READ_AS_USER = None
            patch_path = Path(tmp) / "audio-311.json"
            patch_body = {
                "docx": {
                    "command": "block_replace",
                    "format": "xml",
                    "block_id": "blk_311",
                    "revision_id": 210,
                    "content": '<p>updated audio 3.1.1</p>',
                    "expected_document": '<p id="blk_311_v2">updated audio 3.1.1</p><p id="blk_keep">keep</p>',
                }
            }
            patch_path.write_text(json.dumps(patch_body, ensure_ascii=False), encoding="utf-8")
            rc = d._write_docx(
                SimpleNamespace(url=URL, patch=str(patch_path), apply=True, recover=False),
                "tb26-baseball-4",
                {"token": "DOC_AUDIO"},
                patch_body,
            )
            self.assertEqual(rc, 0)
            receipt = json.loads(patch_path.with_name("audio-311.docx-receipt.json").read_text(encoding="utf-8"))
            self.assertTrue(receipt["comments_verified"])
            self.assertEqual(receipt["before_revision"], 210)
            self.assertEqual(receipt["after_revision"], 211)


if __name__ == "__main__":
    unittest.main()
