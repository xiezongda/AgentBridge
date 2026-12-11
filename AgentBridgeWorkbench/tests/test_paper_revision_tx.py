"""Offline tests of approval-bound paper writes and independent replay."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch


REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import paper_revision_tx as tx


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def digest(contents):
    return hashlib.sha256(contents).hexdigest()


class PaperRevisionTransactionTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "论文项目"
        self.root.mkdir()
        self.approvals = self.root.parent / "frozen approvals"
        self.approvals.mkdir()
        self.source = "源稿.md"
        self.evidence = "evidence/数据.bin"
        self.part = "parts/intro.md"
        self.original = "revisions/intro/00_partition_orig.md"
        self.put(self.source, "# 引言\r\n原有结论。\r\n保留讨论。\r\n需合并。".encode("utf-8"))
        self.put(self.evidence, b"\xff\x00\x01")

    def put(self, relative, contents):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)

    def snapshot(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def baseline(self, relative):
        path = self.root / relative
        if not path.exists():
            return None
        contents = path.read_bytes()
        return {"sha256": digest(contents), "text": contents.decode("utf-8")}

    def proposal(self, operation_type, **fields):
        return {
            "operation_type": operation_type,
            "source": {"path": self.source, "sha256": digest((self.root / self.source).read_bytes())},
            "evidence": {self.evidence: digest((self.root / self.evidence).read_bytes())},
            "baselines": {path: self.baseline(path) for path in (tx.MANIFEST, tx.CHANGELOG, self.part)},
            **fields,
        }

    def approve(self, proposal, author_input="", *, decision="approve", checkpoint_id="checkpoint1"):
        record = {
            "schema": "readonly_record_v1", "gate_id": "gate_confirm_write",
            "checkpoint_id": checkpoint_id, "workdir": str(self.root), "preview": proposal,
            "user_choice": {"decision": decision, "user_input": author_input},
        }
        contents = canonical(record)
        op_id = digest(contents)
        path = self.approvals / f"{op_id}.json"
        path.write_bytes(contents)
        path.chmod(stat.S_IREAD)
        return self.approvals, op_id

    def partition_proposal(self, split):
        return self.proposal("partition", sections=[
            {"section_id": "intro", "start_byte": 0, "end_byte": split},
            {"section_id": "results", "start_byte": split, "end_byte": (self.root / self.source).stat().st_size},
        ])

    def one_change(self, *, operation_type="revise", before="原有结论。", after="修改结论。"):
        self.put(self.part, (self.root / self.source).read_bytes())
        return self.proposal(operation_type, section_id="intro", sequence=1,
                             changes=[{"id": "c1", "before": before, "after": after}])

    def test_partition_reconstructs_lf_and_crlf_chinese_byte_for_byte(self):
        for ending in ("\n", "\r\n"):
            with self.subTest(ending=ending):
                # Each run has its own paper root and independent approval.
                self.root = self.root.parent / ("crlf" if ending == "\r\n" else "lf")
                first = ("\ufeff# 引言" + ending + "事实一" + ending + ending).encode("utf-8")
                second = ("# 结果" + ending + "含图表说明😀").encode("utf-8")
                self.put(self.source, first + second)
                self.put(self.evidence, b"\xff\x00\x01")
                proposal = self.partition_proposal(len(first))
                approved = self.approve(proposal)
                self.approve(proposal, checkpoint_id="other-checkpoint")

                receipt = tx.apply(*approved)
                self.assertEqual(receipt["sections"], ["intro", "results"])
                self.assertEqual((self.root / self.part).read_bytes(), first)
                self.assertEqual((self.root / self.original).read_bytes(), first)
                self.assertEqual((self.root / "parts/results.md").read_bytes(), second)
                self.assertEqual((self.root / "revisions/results/00_partition_orig.md").read_bytes(), second)
                self.assertEqual((self.root / self.source).read_bytes(), first + second)
                self.assertEqual((self.root / self.evidence).read_bytes(), b"\xff\x00\x01")
                self.assertEqual(tx.verify(*approved)["diff"], receipt["diff"])

                part_time = (self.root / self.part).stat().st_mtime_ns
                snapshot = self.snapshot()
                self.assertEqual(tx.apply(*approved), receipt)
                self.assertEqual(self.snapshot(), snapshot)
                self.assertEqual((self.root / self.part).stat().st_mtime_ns, part_time)

    def test_partition_rejects_byte_gaps_and_split_utf8_before_writing(self):
        for split in (3, 4):
            with self.subTest(split=split):
                proposal = self.partition_proposal(split)
                if split == 4:
                    proposal["sections"][1]["start_byte"] += 1
                approved = self.approve(proposal)
                snapshot = self.snapshot()
                with self.assertRaises(tx.TransactionError):
                    tx.apply(*approved)
                self.assertEqual(self.snapshot(), snapshot)

    def test_preflight_checks_unique_matches_and_baselines_without_writes(self):
        proposal = self.one_change()
        proposal["source_mode"] = "revise"
        snapshot = self.snapshot()
        with (
            patch.object(tx, "_project_lock", wraps=tx._project_lock) as lock,
            patch.object(tx, "_atomic_write", wraps=tx._atomic_write) as write,
        ):
            result = tx.preflight(self.root, proposal)
            self.assertEqual((result["status"], result["mode"], result["approval_method"]),
                             ("ready", "patch", "per_change"))
            with self.assertRaisesRegex(tx.TransactionError, "decide every proposed change"):
                tx.preflight(self.root, proposal, author_input={"decisions": []})
            with self.assertRaisesRegex(tx.TransactionError, "unique exact match"):
                tx.preflight(self.root, {**proposal, "changes": [{"id": "c1", "before": "。", "after": "."}]})
            with self.assertRaisesRegex(tx.TransactionError, "text and SHA256 disagree"):
                bad_baselines = {**proposal["baselines"], self.part: {"sha256": "0" * 64, "text": ""}}
                tx.preflight(self.root, {**proposal, "baselines": bad_baselines})
            self.assertEqual(self.snapshot(), snapshot)

            self.put(self.part, b"author updated the current section")
            drifted = self.snapshot()
            with self.assertRaisesRegex(tx.TransactionError, "Baseline drift"):
                tx.preflight(self.root, proposal)
            self.assertEqual(self.snapshot(), drifted)
            lock.assert_not_called()
            write.assert_not_called()

    def test_preflight_blocks_a_file_in_place_of_the_archive_directory(self):
        proposal = self.one_change()
        self.put("revisions/intro", b"unrelated file")
        snapshot = self.snapshot()
        with (
            patch.object(tx, "_project_lock", wraps=tx._project_lock) as lock,
            patch.object(tx, "_atomic_write", wraps=tx._atomic_write) as write,
        ):
            with self.assertRaisesRegex(tx.TransactionError, "Expected an archive directory: revisions/intro"):
                tx.preflight(self.root, proposal)
            lock.assert_not_called()
            write.assert_not_called()
        self.assertEqual(self.snapshot(), snapshot)

    def test_patch_comparisons_must_match_exact_frozen_changes_before_approval_and_apply(self):
        self.put(self.source, b"Thickness was 10 nm.\n")
        proposal = self.one_change(before="10 nm", after="12 nm")
        author = {"decisions": [{"id": "c1", "decision": "ACCEPT"}]}
        snapshot = self.snapshot()
        for before, after, item, error in (
            ("10 nm", "11 nm", "c1", "Displayed comparison c1"),
            ("9 nm", "12 nm", "c1", "Displayed comparison c1"),
            ("10 nm", "12 nm", "c2", "must match the proposed change IDs"),
        ):
            with self.subTest(before=before, after=after, item=item):
                invalid = {**proposal, "comparisons": [{"id": item, "before": before, "after": after}]}
                approved = self.approve(invalid, author)
                with (
                    patch.object(tx, "_project_lock", wraps=tx._project_lock) as lock,
                    patch.object(tx, "_atomic_write", wraps=tx._atomic_write) as write,
                ):
                    with self.assertRaisesRegex(tx.TransactionError, error):
                        tx.preflight(self.root, invalid)
                    with self.assertRaisesRegex(tx.TransactionError, error):
                        tx.preflight(self.root, invalid, author_input=author)
                    with self.assertRaisesRegex(tx.TransactionError, error):
                        tx.apply(*approved)
                    lock.assert_not_called()
                    write.assert_not_called()
                self.assertEqual(self.snapshot(), snapshot)

        proposal["comparisons"] = [{"id": "c1", "before": "10 nm", "proposed": "12 nm",
                                    "reason": "Displayed explanation"}]
        ambiguous = {**proposal, "comparisons": [{**proposal["comparisons"][0], "after": "11 nm"}]}
        with self.assertRaisesRegex(tx.TransactionError, "Displayed comparison c1"):
            tx.preflight(self.root, ambiguous, author_input=author)
        self.assertEqual(tx.preflight(self.root, proposal)["mode"], "patch")
        approved = self.approve(proposal, author)
        tx.apply(*approved)
        self.assertEqual((self.root / self.part).read_bytes(), b"Thickness was 12 nm.\n")
        self.assertTrue(tx.verify(*approved)["ok"])

    def test_revise_resolves_unnumbered_comparisons_in_display_order(self):
        self.put(self.part, b"Thickness was 10 nm. Roughness was 2 nm.\n")
        changes = [
            {"id": "thickness", "before": "10 nm", "after": "12 nm"},
            {"id": "roughness", "before": "2 nm.", "after": "3 nm."},
        ]
        comparisons = [
            {"before": "2 nm.", "proposed": "3 nm.", "reason": "Updated value"},
            {"before": "10 nm", "after": "12 nm", "proposed": "12 nm"},
        ]
        proposal = self.proposal("revise", section_id="intro", sequence=1, changes=changes, comparisons=comparisons)
        author = {"decisions": [{"id": change["id"], "decision": "ACCEPT"} for change in changes]}
        original = canonical(proposal)
        expected = ["roughness", "thickness"]
        self.assertEqual(tx.preflight(self.root, proposal)["comparison_ids"], expected)
        self.assertEqual(tx.preflight(self.root, proposal, author_input=author)["comparison_ids"], expected)

        numbered = [{**row, "id": item} for row, item in zip(comparisons, expected)]
        mixed = {**proposal, "comparisons": [numbered[0], comparisons[1]]}
        self.assertEqual(tx.preflight(self.root, mixed)["comparison_ids"], expected)
        self.assertNotIn("comparison_ids", tx.preflight(self.root, {**proposal, "comparisons": numbered}))
        self.assertEqual(canonical(proposal), original)

        approved = self.approve(proposal, author)
        receipt = tx.apply(*approved)
        self.assertEqual([row["id"] for row in receipt["decisions"]], ["thickness", "roughness"])
        self.assertEqual((self.root / self.part).read_bytes(), b"Thickness was 12 nm. Roughness was 3 nm.\n")
        self.assertTrue(tx.verify(*approved)["ok"])

    def test_unnumbered_comparisons_require_a_complete_exact_revise_mapping(self):
        self.put(self.part, b"Thickness was 10 nm.\n")
        change = {"id": "c1", "before": "10 nm", "after": "12 nm"}
        row = {"before": "10 nm", "after": "12 nm"}
        proposal = self.proposal("revise", section_id="intro", sequence=1, changes=[change])
        author = {"decisions": [{"id": "c1", "decision": "ACCEPT"}]}
        snapshot = self.snapshot()
        for fields, error in (
            ({"comparisons": []}, "must match the proposed change IDs"),
            ({"comparisons": [row, change]}, "Duplicate comparison id: c1"),
            ({"comparisons": [{**row, "id": None}]}, "comparison id requires a simple identifier"),
            ({"comparisons": [{**row, "id": "c2"}]}, "must match the proposed change IDs"),
            ({"comparisons": [{**row, "before": "10 NM"}]}, "unique exact before match"),
            ({"comparisons": [{**row, "after": "13 nm"}]}, "Displayed comparison c1"),
            ({"comparisons": [{**row, "proposed": "13 nm"}]}, "Displayed comparison c1"),
            ({"comparisons": [row], "changes": [change, {**change, "id": "c2"}]}, "unique exact before match"),
            ({"comparisons": [row], "operation_type": "author_polish"}, "comparison id requires a simple identifier"),
        ):
            with self.subTest(fields=fields):
                invalid = {**proposal, **fields}
                with self.assertRaisesRegex(tx.TransactionError, error):
                    tx.preflight(self.root, invalid)
                with self.assertRaisesRegex(tx.TransactionError, error):
                    tx.apply(*self.approve(invalid, author))
                self.assertEqual(self.snapshot(), snapshot)

    def test_patch_anchors_must_exist_uniquely_even_if_the_author_waives_them(self):
        self.put(self.source, b"Samples measured 10 nm and 10 nm.\n")
        author = {"decisions": [{"id": "c1", "decision": "WAIVE", "reason": "Keep the existing values."}]}
        for anchor in ("10 nm", "11 nm"):
            with self.subTest(anchor=anchor):
                proposal = self.one_change(before=anchor, after="12 nm")
                proposal["comparisons"] = proposal["changes"]
                snapshot = self.snapshot()
                with self.assertRaisesRegex(tx.TransactionError, "unique exact match"):
                    tx.preflight(self.root, proposal)
                with self.assertRaisesRegex(tx.TransactionError, "unique exact match"):
                    tx.apply(*self.approve(proposal, author))
                self.assertEqual(self.snapshot(), snapshot)

    def test_preflight_rejects_overlapping_patch_anchors_before_decisions(self):
        self.put(self.part, b"ab cd")
        changes = [
            {"id": "c2", "before": "b cd", "after": "second"},
            {"id": "c1", "before": "ab c", "after": "first"},
        ]
        proposal = self.proposal("revise", section_id="intro", sequence=1, changes=changes, comparisons=changes)
        snapshot = self.snapshot()
        with (
            patch.object(tx, "_project_lock", wraps=tx._project_lock) as lock,
            patch.object(tx, "_atomic_write", wraps=tx._atomic_write) as write,
        ):
            with self.assertRaisesRegex(tx.TransactionError, "Proposed changes c1 and c2 overlap"):
                tx.preflight(self.root, proposal)
            lock.assert_not_called()
            write.assert_not_called()
        self.assertEqual(self.snapshot(), snapshot)

    def test_protected_duplicates_with_one_hash_are_read_once_and_conflicts_block(self):
        proposal = self.one_change()
        source_hash = proposal["source"]["sha256"]
        source_alias = self.source.upper()
        if not (self.root / source_alias).exists():
            source_alias = self.source
        proposal["evidence"].update({self.source: source_hash, source_alias: source_hash})
        snapshot = self.snapshot()
        with patch.object(tx, "_read", wraps=tx._read) as read:
            ready = tx.preflight(self.root, proposal)
            self.assertEqual(ready["protected"], {self.source: source_hash, self.evidence: digest(b"\xff\x00\x01")})
            self.assertEqual(read.call_args_list.count(call(self.root, self.source)), 1)
        conflicted = {**proposal, "evidence": {**proposal["evidence"], source_alias: "0" * 64}}
        author = {"decisions": [{"id": "c1", "decision": "ACCEPT"}]}
        for operation in (
            lambda: tx.preflight(self.root, conflicted),
            lambda: tx.apply(*self.approve(conflicted, author)),
        ):
            with self.assertRaisesRegex(tx.TransactionError, "Conflicting SHA256 values"):
                operation()
            self.assertEqual(self.snapshot(), snapshot)
        approved = self.approve(proposal, author)
        self.assertEqual(tx.apply(*approved)["protected"], ready["protected"])
        self.assertTrue(tx.verify(*approved)["ok"])

    def test_unicode_filenames_with_matching_casefold_have_distinct_hashes_and_final_text(self):
        self.put(self.part, b"Initial content.\n")
        first, second = "drafts/Maße.md", "drafts/Masse.md"
        self.put(first, b"First draft.\n")
        self.put(second, b"Second draft.\n")
        proposal = self.proposal("direct_apply", section_id="intro", sequence=1, final_text_path=second)
        for relative in (first, second):
            baseline = self.baseline(relative)
            proposal["evidence"][relative] = baseline["sha256"]
            proposal["baselines"][relative] = baseline
        ready = tx.preflight(self.root, proposal)
        self.assertEqual(ready["protected"][first], digest(b"First draft.\n"))
        self.assertEqual(ready["protected"][second], digest(b"Second draft.\n"))
        approved = self.approve(proposal)
        self.assertEqual(tx.apply(*approved)["protected"], ready["protected"])
        self.assertEqual((self.root / self.part).read_bytes(), b"Second draft.\n")
        self.assertTrue(tx.verify(*approved)["ok"])
        self.put(first, b"First draft changed.\n")
        with self.assertRaisesRegex(tx.TransactionError, "Protected file drift"):
            tx.verify(*approved)

    def test_author_may_approve_exact_whole_section_text_in_a_patch_gate(self):
        proposal = self.one_change(operation_type="author_polish", before="。")
        proposal["source_mode"] = "author_polish"
        proposal["approval_method"] = "per_change"
        approved_text = "\ufeff# 引言\r\n 作者定稿。\r\n\r\n保留边界。 "
        author = {"mode": "section_merge", "final_text": approved_text}
        with self.assertRaisesRegex(tx.TransactionError, "unique exact match"):
            tx.preflight(self.root, proposal)
        self.assertEqual(tx.preflight(self.root, proposal, author_input=author)["mode"], "section_merge")
        approval = self.approve(proposal, json.dumps(author, ensure_ascii=False))
        receipt = tx.apply(*approval)
        stem = f"revisions/intro/01_author_polish_{approval[1]}"
        expected = approved_text.encode("utf-8")
        self.assertEqual((self.root / self.part).read_bytes(), expected)
        self.assertEqual((self.root / f"{stem}.md").read_bytes(), expected)
        self.assertEqual((receipt["source_mode"], receipt["approval_method"], receipt["next_step"]),
                         ("author_polish", "section_merge", "await_author_section_signoff"))
        for path in (f"{stem}.diff", tx.CHANGELOG, tx.MANIFEST):
            text = (self.root / path).read_text(encoding="utf-8")
            self.assertIn("author_polish", text)
            self.assertIn("section_merge", text)
        self.assertEqual(tx.apply(*approval), receipt)
        self.assertEqual(tx.verify(*approval)["status"], "verified")

    def test_section_merge_approval_routes_new_draft_fields_to_revision(self):
        self.put(self.part, b"Initial content.\n")
        proposal = self.proposal("author_polish", mode="section_merge", section_id="intro", sequence=1,
                                 final_text="Displayed draft.\n")
        snapshot = self.snapshot()
        for author in (
            {"author_draft_verbatim": "New author draft.\n"},
            {"mode": "author_polish", "author_draft_path": "draft.md"},
            {"mode": "section_merge", "final_text": "Displayed draft.\n", "new_draft": "Different text."},
            {"mode": "section_merge", "final_text": "Different text."},
        ):
            with self.subTest(author=author):
                approved = self.approve(proposal, author)
                with (
                    patch.object(tx, "_project_lock", wraps=tx._project_lock) as lock,
                    patch.object(tx, "_atomic_write", wraps=tx._atomic_write) as write,
                ):
                    with self.assertRaisesRegex(tx.TransactionError, "decision=revise"):
                        tx.preflight(self.root, proposal, author_input=author)
                    with self.assertRaisesRegex(tx.TransactionError, "decision=revise"):
                        tx.apply(*approved)
                    lock.assert_not_called()
                    write.assert_not_called()
                self.assertEqual(self.snapshot(), snapshot)

        author = {"mode": "section_merge", "decisions": []}
        self.assertEqual(tx.preflight(self.root, proposal, author_input=author)["mode"], "section_merge")
        tx.apply(*self.approve(proposal, author))
        self.assertEqual((self.root / self.part).read_bytes(), b"Displayed draft.\n")

    def test_per_change_approval_refuses_misplaced_author_draft_fields(self):
        proposal = self.one_change()
        snapshot = self.snapshot()
        row = {"id": "c1", "decision": "ACCEPT"}
        author = {"decisions": [row]}
        cases = [(field, {**author, field: "new draft"}) for field in ("author_draft_verbatim", "author_draft_path")]
        cases.extend((field, {"decisions": [{**row, field: "new draft"}]})
                     for field in ("author_draft_verbatim", "author_draft_path", "final_text", "final_text_path", "text"))
        for field, misplaced in cases:
            with self.subTest(approval=misplaced):
                message = "replacement text" if field == "text" else f"decision=revise.*{field}"
                with self.assertRaisesRegex(tx.TransactionError, message):
                    tx.preflight(self.root, proposal, author_input=misplaced)
                with self.assertRaisesRegex(tx.TransactionError, message):
                    tx.apply(*self.approve(proposal, misplaced))
                self.assertEqual(self.snapshot(), snapshot)
        receipt = tx.apply(*self.approve(proposal, author))
        self.assertEqual(receipt["decisions"], author["decisions"])

    def test_direct_apply_requires_approved_and_unchanged_protected_draft(self):
        self.put(self.part, (self.root / self.source).read_bytes())
        draft = "drafts/作者定稿.md"
        text = "# 引言\r\n新章内容。 ".encode("utf-8")
        self.put(draft, text)
        proposal = self.proposal("direct_apply", source_mode="direct_apply", mode="section_merge",
                                 section_id="intro", sequence=1, final_text_path=draft)
        snapshot = self.snapshot()
        with self.assertRaisesRegex(tx.TransactionError, "requires a frozen SHA256"):
            tx.preflight(self.root, proposal)
        proposal["evidence"][draft] = digest(text)
        for fields, error in (
            ({"final_text": "ambiguous"}, "exactly one"),
            ({"final_text_path": "../定稿.md"}, "Unsafe project-relative path"),
        ):
            with self.assertRaisesRegex(tx.TransactionError, error):
                tx.preflight(self.root, {**proposal, **fields})
        self.assertEqual(tx.preflight(self.root, proposal)["mode"], "section_merge")
        with self.assertRaisesRegex(tx.TransactionError, "approved decision"):
            tx.apply(*self.approve(proposal, decision="reject"))
        self.assertEqual(self.snapshot(), snapshot)

        approval = self.approve(proposal)
        self.put(draft, b"drifted draft")
        drifted = self.snapshot()
        with self.assertRaisesRegex(tx.TransactionError, "Protected file drift"):
            tx.apply(*approval)
        self.assertEqual(self.snapshot(), drifted)
        self.put(draft, text)
        receipt = tx.apply(*approval)
        self.assertEqual(receipt["protected"][draft], digest(text))
        self.assertEqual(receipt["source_mode"], "direct_apply")
        self.assertEqual((self.root / self.part).read_bytes(), text)
        self.assertEqual((self.root / draft).read_bytes(), text)
        self.assertTrue(tx.verify(*approval)["ok"])
        self.put(draft, b"drift after application")
        with self.assertRaisesRegex(tx.TransactionError, "Protected file drift"):
            tx.verify(*approval)

    def test_new_patch_receipts_record_route_and_approval_method(self):
        proposal = self.one_change()
        proposal["source_mode"] = "revise"
        approval = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        receipt = tx.apply(*approval)
        self.assertEqual((receipt["source_mode"], receipt["approval_method"], receipt["next_step"]),
                         ("revise", "per_change", "await_author_section_signoff"))
        diff_path = f"revisions/intro/01_revise_{approval[1]}.diff"
        self.assertIn("# 批准方式 per_change", (self.root / diff_path).read_text(encoding="utf-8"))
        self.assertIn("批准方式 `per_change`", (self.root / tx.CHANGELOG).read_text(encoding="utf-8"))
        self.assertTrue(tx.verify(*approval)["ok"])

    def test_preflight_cli_accepts_json_on_stdin_without_writing(self):
        proposal = self.one_change()
        snapshot = self.snapshot()
        command = [sys.executable, "-B", str(REPO / "scripts/paper_revision_tx.py"), "preflight",
                   "--workdir", str(self.root), "--proposal", "-"]
        result = subprocess.run(command, input=canonical(proposal), capture_output=True, check=True)
        self.assertEqual(json.loads(result.stdout)["status"], "ready")
        invalid = {**proposal, "changes": [{"id": "c1", "before": "not present", "after": "example"}]}
        result = subprocess.run(command, input=canonical(invalid), capture_output=True, check=False)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout)["status"], "blocked")
        self.assertEqual(self.snapshot(), snapshot)

    def test_revision_replays_accept_merge_and_waive_with_exact_text(self):
        self.put(self.part, (self.root / self.source).read_bytes())
        self.put(tx.MANIFEST, "# 清单\r\n现有说明。".encode("utf-8"))
        self.put(tx.CHANGELOG, "# 修订日志\r\n".encode("utf-8"))
        proposal = self.proposal("revise", section_id="intro", sequence=2, changes=[
            {"id": "c1", "before": "原有结论。\r\n", "after": "更新结论。\r\n", "reason": "更新证据。"},
            {"id": "c2", "before": "需合并。", "after": "模型措辞。", "reason": "补足论证。"},
            {"id": "c3", "before": "保留讨论。", "after": "删掉讨论。"},
        ])
        author_reason = "证据暂待补充。\n保留原文。"
        decisions = {"decisions": [
            {"id": "c2", "decision": "MERGE", "text": " 作者合并内容。 ", "reason": "采用作者术语。"},
            {"id": "c3", "decision": "WAIVE", "reason": author_reason},
            {"id": "c1", "decision": "ACCEPT"},
        ]}
        approved = self.approve(proposal, json.dumps(decisions, ensure_ascii=False))
        receipt = tx.apply(*approved)

        expected = "# 引言\r\n更新结论。\r\n保留讨论。\r\n 作者合并内容。 ".encode("utf-8")
        stem = f"revisions/intro/02_revise_{approved[1]}"
        diff_path = f"{stem}.diff"
        self.assertEqual((self.root / self.part).read_bytes(), expected)
        self.assertEqual((self.root / f"{stem}.md").read_bytes(), expected)
        self.assertEqual(receipt["decisions"][-1]["reason"], author_reason)
        self.assertIn("-原有结论。\r\n+更新结论。\r\n", receipt["diff"])
        self.assertIn("+ 作者合并内容。 \n\\ No newline at end of file\n", receipt["diff"])
        self.assertNotIn("模型措辞。", receipt["diff"])
        artifact = (self.root / diff_path).read_bytes()
        notes, body_diff = artifact.decode("utf-8").split("\n\n", 1)
        self.assertEqual(body_diff, receipt["diff"])
        self.assertIn("# c1 ACCEPT", notes)
        self.assertIn("# c2 MERGE", notes)
        self.assertIn("# c3 WAIVE", notes)
        for reason in ("更新证据。", "补足论证。", "采用作者术语。", *author_reason.splitlines()):
            self.assertIn(f"#     {reason}", notes)
        self.assertEqual(receipt["files"][diff_path], digest(artifact))
        self.assertIn("现有说明。\r\n\r\n", (self.root / tx.MANIFEST).read_bytes().decode("utf-8"))
        self.assertIn("WAIVE:\r\n  > 证据暂待补充。\r\n  > 保留原文。",
                      (self.root / tx.CHANGELOG).read_bytes().decode("utf-8"))
        self.assertEqual(tx.verify(*approved)["files"][diff_path], digest(artifact))

    def test_author_polish_diff_preserves_bare_carriage_returns_in_patch_content(self):
        self.put(self.part, b"heading\rold\rend\r")
        proposal = self.proposal("author_polish", section_id="intro", sequence=1, changes=[
            {"id": "c1", "before": "old", "after": "new", "reason": "clarify wording"},
        ])
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        receipt = tx.apply(*approved)

        patch = (
            b"--- a/parts/intro.md\n+++ b/parts/intro.md\n@@ -1 +1 @@\n"
            b"-heading\rold\rend\r\n\\ No newline at end of file\n"
            b"+heading\rnew\rend\r\n\\ No newline at end of file\n"
        )
        diff_path = f"revisions/intro/01_author_polish_{approved[1]}.diff"
        self.assertTrue((self.root / diff_path).read_bytes().endswith(patch))
        self.assertEqual(receipt["diff"].encode("utf-8"), patch)
        self.assertEqual((self.root / self.part).read_bytes(), b"heading\rnew\rend\r")
        self.assertTrue(tx.verify(*approved)["ok"])

    def test_waive_only_keeps_current_content_and_records_reason(self):
        proposal = self.one_change(operation_type="author_polish")
        proposal["changes"].append({"id": "c2", "before": "保留讨论。", "after": "更新讨论。"})
        decisions = [
            {"id": "c1", "decision": "WAIVE", "reason": "保持术语。"},
            {"id": "c2", "decision": "WAIVE", "reason": "沿用讨论。"},
        ]
        approved = self.approve(proposal, {"decisions": decisions})
        path = self.root / self.part
        before = path.read_bytes(), path.stat().st_mtime_ns
        receipt = tx.apply(*approved)
        self.assertEqual(receipt["diff"], "")
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)
        self.assertEqual(receipt["decisions"], decisions)
        stem = f"revisions/intro/01_author_polish_{approved[1]}"
        self.assertEqual((self.root / f"{stem}.md").read_bytes(), before[0])
        diff_path = f"{stem}.diff"
        artifact = (self.root / diff_path).read_bytes()
        notes = artifact.decode("utf-8")
        self.assertIn("# 正文未改动", notes)
        self.assertNotIn("--- a/", notes)
        for item in decisions:
            self.assertIn(f"# {item['id']} WAIVE", notes)
            self.assertIn(f"#     {item['reason']}", notes)
        self.assertEqual(receipt["files"][diff_path], digest(artifact))
        self.assertTrue(tx.verify(*approved)["ok"])

    def test_waive_overlap_blocks_an_effective_accept_or_merge_before_any_write(self):
        self.put(tx.MANIFEST, b"Existing manifest\n")
        self.put(tx.CHANGELOG, b"Existing changelog\n")
        for operation_type, decision, fields in (
            ("revise", "ACCEPT", {}),
            ("author_polish", "MERGE", {"text": "作者指定文本。"}),
        ):
            with self.subTest(operation_type=operation_type, decision=decision):
                proposal = self.one_change(operation_type=operation_type, before="原有结论。")
                proposal["changes"].insert(0, {"id": "c2", "before": "结论。\r\n保留", "after": "无需写入"})
                approval = self.approve(proposal, {"decisions": [
                    {"id": "c1", "decision": decision, **fields},
                    {"id": "c2", "decision": "WAIVE", "reason": "保留重叠原文。"},
                ]})
                snapshot = self.snapshot()
                error = "WAIVE change c2 overlaps approved change c1 in the frozen section"
                with (
                    patch.object(tx, "_project_lock", wraps=tx._project_lock) as lock,
                    patch.object(tx, "_atomic_write", wraps=tx._atomic_write) as write,
                ):
                    with self.assertRaisesRegex(tx.TransactionError, error):
                        tx.apply(*approval)
                    lock.assert_not_called()
                    write.assert_not_called()
                approval_dir, op_id = approval
                result = subprocess.run(
                    [sys.executable, "-B", str(REPO / "scripts/paper_revision_tx.py"), "apply",
                     "--approval-dir", str(approval_dir), "--op-id", op_id],
                    capture_output=True, encoding="utf-8", check=False,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(json.loads(result.stdout), {"status": "blocked", "ok": False, "error": error})
                self.assertEqual(self.snapshot(), snapshot)
                self.assertFalse((self.root / "revisions/.transactions").exists())

    def test_overlapping_waives_allow_edits_elsewhere_and_noop_merges(self):
        proposal = self.one_change(before="保留讨论。", after="更新讨论。")
        proposal["changes"].extend([
            {"id": "c2", "before": "原有结论。", "after": "候选文字。"},
            {"id": "c3", "before": "原有结论。", "after": "另一候选。"},
            {"id": "c4", "before": "结论。", "after": "还一个候选。"},
        ])
        approved = self.approve(proposal, {"decisions": [
            {"id": "c1", "decision": "ACCEPT"},
            {"id": "c2", "decision": "MERGE", "text": "原有结论。"},
            {"id": "c3", "decision": "WAIVE", "reason": "保留原有结论。"},
            {"id": "c4", "decision": "WAIVE", "reason": "保留措辞。"},
        ]})
        receipt = tx.apply(*approved)
        expected = "# 引言\r\n原有结论。\r\n更新讨论。\r\n需合并。".encode("utf-8")
        self.assertEqual((self.root / self.part).read_bytes(), expected)
        self.assertEqual([item["decision"] for item in receipt["decisions"]], ["ACCEPT", "MERGE", "WAIVE", "WAIVE"])
        diff_path = f"revisions/intro/01_revise_{approved[1]}.diff"
        self.assertEqual((self.root / diff_path).read_text(encoding="utf-8").count("理由未填写"), 2)
        self.assertTrue(tx.verify(*approved)["ok"])

    def test_waive_inside_full_sentence_rewrite_blocks_before_write(self):
        self.put(self.part, b"Prior work.")
        self.put(tx.MANIFEST, b"Manifest\n")
        self.put(tx.CHANGELOG, b"Changelog\n")
        proposal = self.proposal(
            "revise", section_id="intro", sequence=1,
            changes=[
                {"id": "c1", "before": "Prior work.", "after": "New result."},
                {"id": "c2", "before": "Prior", "after": "Earlier"},
            ],
        )
        approval = self.approve(proposal, {"decisions": [
            {"id": "c1", "decision": "ACCEPT"},
            {"id": "c2", "decision": "WAIVE", "reason": "Keep exact term."},
        ]})
        snapshot = self.snapshot()
        with self.assertRaisesRegex(tx.TransactionError, "WAIVE change c2 overlaps approved change c1"):
            tx.apply(*approval)
        self.assertEqual(self.snapshot(), snapshot)

    def test_input_and_artifact_drift_cause_zero_project_writes(self):
        proposal = self.one_change()
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        for relative in (self.part, self.source, self.evidence, tx.MANIFEST, tx.CHANGELOG):
            with self.subTest(relative=relative):
                before = self.snapshot()
                self.put(relative, b"drift")
                drifted = self.snapshot()
                with self.assertRaisesRegex(tx.TransactionError, "drift"):
                    tx.apply(*approved)
                self.assertEqual(self.snapshot(), drifted)
                self.assertFalse((self.root / "revisions/.transactions").exists())
                if relative in before:
                    self.put(relative, before[relative])
                else:
                    (self.root / relative).unlink()

    def test_nonexact_or_incomplete_author_choices_are_blocked(self):
        proposal = self.one_change()
        snapshot = self.snapshot()
        for author_input in (
            {"decisions": []},
            {"decisions": [{"id": "c1", "decision": "WAIVE", "reason": " "}]},
            {"decisions": [{"id": "c1", "decision": "MERGE"}]},
            {"decisions": [{"id": "c1", "decision": "ACCEPT"}, {"id": "c1", "decision": "ACCEPT"}]},
            '{"decisions":[],"decisions":[{"id":"c1","decision":"ACCEPT"}]}',
        ):
            with self.subTest(author_input=author_input):
                with self.assertRaises(tx.TransactionError):
                    tx.apply(*self.approve(proposal, author_input))
                self.assertEqual(self.snapshot(), snapshot)

    def test_unapproved_or_wrong_record_hash_is_blocked(self):
        proposal = self.one_change()
        snapshot = self.snapshot()
        author = {"decisions": [{"id": "c1", "decision": "ACCEPT"}]}
        with self.assertRaisesRegex(tx.TransactionError, "approved decision"):
            tx.apply(*self.approve(proposal, author, decision="reject"))
        approval_dir, op_id = self.approve(proposal, author)
        record_path = approval_dir / f"{op_id}.json"
        original_bytes = record_path.read_bytes()
        record_path.chmod(stat.S_IREAD | stat.S_IWRITE)
        with self.assertRaisesRegex(tx.TransactionError, "read-only"):
            tx.apply(approval_dir, op_id)
        record_path.write_bytes(original_bytes + b" ")
        record_path.chmod(stat.S_IREAD)
        with self.assertRaisesRegex(tx.TransactionError, "hash"):
            tx.apply(approval_dir, op_id)
        self.assertEqual(self.snapshot(), snapshot)

    def test_repeated_apply_returns_original_receipt_after_a_later_revision(self):
        author = {"decisions": [{"id": "c1", "decision": "ACCEPT"}]}
        first_approval = self.approve(self.one_change(after="第一次修订。"), author)
        first = tx.apply(*first_approval)
        second_approval = self.approve(self.proposal(
            "author_polish", section_id="intro", sequence=2,
            changes=[{"id": "c1", "before": "第一次修订。", "after": "第二次修订。"}],
        ), author, checkpoint_id="checkpoint2")
        tx.apply(*second_approval)
        self.assertTrue(tx.verify(*second_approval)["ok"])
        subsequent = self.snapshot()
        self.assertEqual(tx.apply(*first_approval), first)
        self.assertEqual(self.snapshot(), subsequent)

    def test_concurrent_approvals_from_one_baseline_serialize(self):
        author = {"decisions": [{"id": "c1", "decision": "ACCEPT"}]}
        first = self.approve(self.one_change(after="甲版。"), author)
        second = self.approve(self.one_change(after="乙版。"), author, checkpoint_id="checkpoint2")

        def attempt(approval):
            try:
                tx.apply(*approval)
                return approval
            except tx.TransactionError as exc:
                self.assertIn("Baseline drift", str(exc))
                return None

        with ThreadPoolExecutor(max_workers=2) as executor:
            winners = [item for item in executor.map(attempt, (first, second)) if item is not None]
        self.assertEqual(len(winners), 1)
        self.assertTrue(tx.verify(*winners[0])["ok"])

    def test_verifier_detects_protected_output_and_receipt_tampering(self):
        proposal = self.one_change()
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        receipt = tx.apply(*approved)
        self.assertTrue(tx.verify(*approved)["ok"])
        for path in (self.source, self.evidence, *receipt["files"], receipt["receipt_path"]):
            with self.subTest(path=path):
                original = (self.root / path).read_bytes()
                self.put(path, b"tampered")
                with self.assertRaises(tx.TransactionError):
                    tx.verify(*approved)
                self.put(path, original)

        self.put(self.part, b"tampered")
        receipt["files"][self.part] = digest(b"tampered")
        receipt["diff"] = ""
        self.put(receipt["receipt_path"], canonical(receipt))
        with self.assertRaisesRegex(tx.TransactionError, "independently replayed"):
            tx.verify(*approved)
        with self.assertRaisesRegex(tx.TransactionError, "Existing receipt"):
            tx.apply(*approved)

    def test_write_failure_rolls_back_content_and_can_retry(self):
        proposal = self.one_change()
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        before = self.snapshot()
        original_write = tx._atomic_write

        for failing_path in (f"revisions/intro/01_revise_{approved[1]}.diff", tx.CHANGELOG):
            with self.subTest(path=failing_path):
                def fail_write(path, contents):
                    if path == self.root / failing_path:
                        raise OSError("simulated file replacement failure")
                    original_write(path, contents)

                with patch.object(tx, "_atomic_write", side_effect=fail_write):
                    with self.assertRaisesRegex(OSError, "simulated"):
                        tx.apply(*approved)
                self.assertEqual(self.snapshot(), before)
        tx.apply(*approved)
        self.assertTrue(tx.verify(*approved)["ok"])

    def test_existing_diff_blocks_revision_before_any_write(self):
        proposal = self.one_change()
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        diff_path = f"revisions/intro/01_revise_{approved[1]}.diff"
        self.put(diff_path, b"preexisting diff")
        before = self.snapshot()
        with self.assertRaisesRegex(tx.TransactionError, f"Baseline drift: {diff_path}"):
            tx.apply(*approved)
        self.assertEqual(self.snapshot(), before)

    def test_legacy_pending_and_committed_revisions_replay_in_original_format(self):
        proposal = self.one_change()
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        approval = tx._load_approval(*approved)
        legacy = tx._plan(approval, legacy_revision=True)
        snapshot_path = f"revisions/intro/01_revise_{approved[1]}.md"
        diff_path = f"revisions/intro/01_revise_{approved[1]}.diff"
        self.assertNotIn(diff_path, legacy.receipt["files"])
        self.put(tx.PENDING, canonical(legacy.receipt))
        self.put(snapshot_path, legacy.writes[snapshot_path])

        self.assertEqual(tx.apply(*approved), legacy.receipt)
        self.assertFalse((self.root / tx.PENDING).exists())
        self.assertFalse((self.root / diff_path).exists())
        self.assertEqual(tx.verify(*approved)["files"], legacy.receipt["files"])
        self.assertEqual(tx.apply(*approved), legacy.receipt)
        self.put(diff_path, b"untracked extra diff alongside legacy snapshot\n")
        self.assertEqual(tx.verify(*approved)["files"], legacy.receipt["files"])

    def test_removing_diff_and_hash_does_not_verify_as_legacy(self):
        proposal = self.one_change()
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        receipt = tx.apply(*approved)
        diff_path = f"revisions/intro/01_revise_{approved[1]}.diff"
        (self.root / diff_path).unlink()
        del receipt["files"][diff_path]
        self.put(receipt["receipt_path"], canonical(receipt))
        with self.assertRaisesRegex(tx.TransactionError, "independently replayed"):
            tx.verify(*approved)

    def test_interrupted_transaction_recovers_under_the_original_approval(self):
        proposal = self.one_change()
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        plan = tx._plan(tx._load_approval(*approved))
        self.put(tx.PENDING, canonical(plan.receipt))
        self.put(self.part, plan.writes[self.part])
        diff_path = f"revisions/intro/01_revise_{approved[1]}.diff"
        self.put(diff_path, plan.writes[diff_path])

        unrelated = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]},
                                 checkpoint_id="other")
        before_retry = self.snapshot()
        with self.assertRaisesRegex(tx.TransactionError, "operation is pending"):
            tx.apply(*unrelated)
        self.assertEqual(self.snapshot(), before_retry)
        self.assertEqual(tx.apply(*approved), plan.receipt)
        self.assertFalse((self.root / tx.PENDING).exists())
        self.assertTrue(tx.verify(*approved)["ok"])

    def test_cli_applies_and_verifies_from_a_different_working_directory(self):
        proposal = self.one_change()
        _, op_id = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        for command, status in (("apply", "written"), ("verify", "verified")):
            with self.subTest(command=command):
                result = subprocess.run(
                    [sys.executable, "-B", str(REPO / "scripts/paper_revision_tx.py"), command,
                     "--approval-dir", str(self.approvals), "--op-id", op_id],
                    cwd=self.root.parent, capture_output=True, encoding="utf-8", check=True,
                )
                self.assertEqual(json.loads(result.stdout)["status"], status)

    def test_cli_reports_blocked_on_stdout_without_writing(self):
        proposal = self.one_change()
        _, op_id = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        self.put(self.part, b"drift")
        snapshot = self.snapshot()
        result = subprocess.run(
            [sys.executable, "-B", str(REPO / "scripts/paper_revision_tx.py"), "apply",
             "--approval-dir", str(self.approvals), "--op-id", op_id],
            capture_output=True, encoding="utf-8", check=False,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(json.loads(result.stdout), {
            "status": "blocked", "ok": False, "error": f"Baseline drift: {self.part}",
        })
        self.assertEqual(self.snapshot(), snapshot)

    def test_optional_evidence_and_text_only_baselines_work_without_extra_hashes(self):
        proposal = self.one_change()
        proposal.pop("evidence")
        proposal["baselines"][self.part] = {"text": (self.root / self.part).read_bytes().decode("utf-8")}
        ready = tx.preflight(self.root, proposal)
        self.assertTrue(ready["ok"])
        self.assertEqual(list(ready["protected"]), [self.source])
        approved = self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})
        receipt = tx.apply(*approved)
        self.assertEqual(receipt["status"], "written")
        self.assertNotIn("record_sha256", receipt)
        self.assertTrue(tx.verify(*approved)["ok"])

    def make_inspection_partition(self, chapters):
        self.put(self.source, b"".join(chapters.values()))
        sections = []
        offset = 0
        for section_id, contents in chapters.items():
            sections.append({"section_id": section_id, "start_byte": offset,
                             "end_byte": offset + len(contents)})
            offset += len(contents)
        return tx.apply(*self.approve(self.proposal("partition", sections=sections)))

    def inspection_revision(self, section_id, sequence, before, after, *, modern=False):
        proposal = self.proposal("revise", section_id=section_id, sequence=sequence,
                                 changes=[{"id": "c1", "before": before, "after": after}])
        part = f"parts/{section_id}.md"
        proposal["baselines"][part] = self.baseline(part)
        if modern:
            proposal["source_mode"] = "revise"
        return self.approve(proposal, {"decisions": [{"id": "c1", "decision": "ACCEPT"}]})

    def test_section_inspection_uses_partition_order_latest_commits_and_exact_paragraph(self):
        order = ["zeta", "intro", "results", "discussion", "method", "s02", "s01", "appendix",
                 "abstract", "references", "cover", "data", "end"]
        chapters = {item: f"# {item}\n\nPartition text.\n\n".encode("utf-8") for item in order}
        chapters["intro"] = b"# Real introduction\r\n\r\nBefore\r\n\r\n<!-- trailing comment -->\r\n\r\n"
        partition = self.make_inspection_partition(chapters)
        archive_text = "  " + "逐字保留，包括空白、换行和标点。" * 96 + "\r\n  And its second line.  \r\n"

        first = self.inspection_revision("intro", 9, "Before", "First")
        legacy = tx._plan(tx._load_approval(*first), legacy_revision=True)
        self.put(tx.PENDING, canonical(legacy.receipt))
        tx.apply(*first)
        second = tx.apply(*self.inspection_revision("intro", 3, "First\r\n", archive_text, modern=True))
        self.put("revisions/intro/99_revise_" + "f" * 64 + ".md", b"Untracked final-looking file")
        self.put("parts/aaa-untracked.md", b"# Untracked")
        manifest = (self.root / tx.MANIFEST).read_bytes()
        listed_order = "、".join(f"`{section}`" for section in order).encode()
        reverse_order = "、".join(f"`{section}`" for section in reversed(order)).encode()
        self.put(tx.MANIFEST, manifest.replace(listed_order, reverse_order) + b"\nAuthor notes\n")
        self.assertNotEqual(digest((self.root / tx.MANIFEST).read_bytes()), second["files"][tx.MANIFEST])
        before = self.snapshot()
        with (
            patch.object(tx, "_project_lock", side_effect=AssertionError("unexpected lock")),
            patch.object(tx, "_atomic_write", side_effect=AssertionError("unexpected write")),
            patch.object(tx, "_digest", wraps=tx._digest) as checked_digest,
            patch.object(tx, "verify", side_effect=AssertionError("unexpected replay")),
            patch.object(subprocess, "run", side_effect=AssertionError("unexpected subprocess")),
        ):
            result = tx.inspect_sections(self.root, "results")
            self.assertIsNone(tx.inspect_sections(self.root, "zeta")["predecessor"])
        latest_contents = (self.root / self.part).read_bytes()
        checked_bytes = [entry.args[0] for entry in checked_digest.call_args_list]
        self.assertIn(b"".join(chapters.values()), checked_bytes)
        self.assertIn(latest_contents, checked_bytes)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(result["order_source"], "partition_receipt")
        self.assertEqual(result["source_path"], self.source)
        self.assertEqual([row["section_id"] for row in result["sections"]], order)
        self.assertEqual(result["sections"][0]["op_id"], partition["op_id"])
        predecessor = result["predecessor"]
        self.assertEqual(predecessor["section_id"], "intro")
        self.assertEqual(predecessor["title"], "Real introduction")
        self.assertEqual(predecessor["state"], "committed_clean")
        self.assertEqual(predecessor["op_id"], second["op_id"])
        self.assertEqual(predecessor["archive_digest"], second["files"][predecessor["archive_path"]])
        self.assertEqual(predecessor["author_signoff"], "await_author_section_signoff")
        self.assertEqual(predecessor["paragraph"], {"text": archive_text, "path": predecessor["archive_path"],
                                                      "start_line": 3, "end_line": 4})

    def test_section_inspection_scopes_pending_and_reports_drift_and_source_conflict(self):
        chapters = {item: f"# {item}\n\nExisting paragraph.\n\n".encode() for item in ("first", "intro", "results")}
        partition = self.make_inspection_partition(chapters)
        approved = self.inspection_revision("intro", 1, "Existing", "Committed")
        committed = tx.apply(*approved)
        pending = tx._plan(tx._load_approval(*self.inspection_revision("results", 1, "Existing", "Pending")))
        self.put(tx.PENDING, canonical(pending.receipt))
        self.put("parts/results.md", pending.writes["parts/results.md"])

        result = tx.inspect_sections(self.root, "results")
        self.assertEqual([row["state"] for row in result["sections"]],
                         ["partition_only", "committed_clean", "pending_tx"])
        self.assertEqual(result["sections"][2]["pending_op_id"], pending.receipt["op_id"])
        self.assertEqual(result["sections"][2]["op_id"], partition["op_id"])
        self.assertEqual(result["predecessor"]["op_id"], committed["op_id"])
        self.assertIsNone(result["predecessor"]["author_signoff"])
        self.assertEqual(result["predecessor"]["paragraph"]["text"], "Committed paragraph.\n")

        pending_intro = tx._plan(tx._load_approval(*self.inspection_revision("intro", 2, "Committed", "Next")))
        self.put(tx.PENDING, canonical(pending_intro.receipt))
        result = tx.inspect_sections(self.root, "results")
        self.assertEqual(result["predecessor"]["state"], "pending_tx")
        self.assertEqual(result["predecessor"]["section_id"], "intro")
        self.assertIsNone(result["predecessor"]["paragraph"])

        (self.root / tx.PENDING).unlink()
        self.put(self.part, b"# Manually shifted\n\nManual paragraph.\n")
        result = tx.inspect_sections(self.root, "results")
        self.assertEqual(result["predecessor"]["state"], "manual_drift")
        self.assertEqual(result["predecessor"]["op_id"], committed["op_id"])
        self.assertIsNone(result["predecessor"]["paragraph"])

        self.put(self.source, b"External source rewrite\n")
        result = tx.inspect_sections(self.root, "results")
        self.assertTrue(all(row["state"] == "source_conflict" for row in result["sections"]))
        self.assertEqual(result["predecessor"]["section_id"], "intro")
        self.assertIsNone(result["predecessor"]["paragraph"])

    def test_section_inspection_uses_only_an_explicit_legacy_manifest_order(self):
        chapters = {item: f"# {item}\n\nOriginal paragraph.\n\n".encode() for item in ("z-last", "a-first")}
        partition = self.make_inspection_partition(chapters)
        (self.root / partition["receipt_path"]).unlink()
        manifest = (self.root / tx.MANIFEST).read_bytes()
        result = tx.inspect_sections(self.root, "a-first")
        self.assertEqual(result["order_source"], tx.MANIFEST)
        self.assertEqual([row["section_id"] for row in result["sections"]], list(chapters))
        self.assertEqual(result["predecessor"]["paragraph"]["text"], "Original paragraph.\n")
        self.assertEqual(result["predecessor"]["state"], "partition_only")
        self.assertIsNone(result["predecessor"]["archive_digest"])

        with self.assertRaisesRegex(tx.TransactionError, "Unknown section in partition order"):
            tx.inspect_sections(self.root, "missing")
        self.put(tx.MANIFEST, manifest + b"\n" + manifest.replace(partition["op_id"].encode(), b"0" * 64))
        with self.assertRaisesRegex(tx.TransactionError, "Ambiguous partition order"):
            tx.inspect_sections(self.root, "a-first")
        self.put(tx.MANIFEST, b"# Manuscript notes\n\n- parts/z-last.md\n- parts/a-first.md\n")
        with self.assertRaisesRegex(tx.TransactionError, "Missing ordered section list"):
            tx.inspect_sections(self.root, "a-first")

    def test_section_inspection_keeps_project_and_utf8_guards(self):
        chapters = {"intro": b"# Intro\n\nPrior paragraph.\n", "results": b"# Results\n"}
        self.make_inspection_partition(chapters)
        with self.assertRaisesRegex(tx.TransactionError, "simple identifier"):
            tx.inspect_sections(self.root, "../outside")
        with self.assertRaisesRegex(tx.TransactionError, "absolute workdir"):
            tx.inspect_sections(Path("relative"), "intro")
        unrelated = self.root.parent / "different manuscript"
        unrelated.mkdir()
        with self.assertRaisesRegex(tx.TransactionError, "Missing ordered section list"):
            tx.inspect_sections(unrelated, "results")
        self.put(self.part, b"\xff")
        with self.assertRaisesRegex(tx.TransactionError, "parts/intro.md requires UTF-8"):
            tx.inspect_sections(self.root, "results")

    def test_section_inspection_rejects_link_to_another_directory(self):
        outside = self.root.parent / "other project"
        state = outside / ".transactions" / "pending.json"
        state.parent.mkdir(parents=True)
        state.write_bytes(b"outside manuscript state")
        link = self.root / "revisions"
        if sys.platform == "win32":
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                 "New-Item -ItemType Junction -Path $env:PAPER_TEST_LINK -Target $env:PAPER_TEST_TARGET "
                 "-ErrorAction Stop | Out-Null"],
                env={**os.environ, "PAPER_TEST_LINK": str(link), "PAPER_TEST_TARGET": str(outside)},
                check=True, capture_output=True,
            )
        else:
            link.symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(tx.TransactionError, "Path uses a link or escapes the project"):
            tx.inspect_sections(self.root, "intro")
        self.assertEqual(state.read_bytes(), b"outside manuscript state")

    def test_section_inspection_checks_existing_digests_against_coordinated_drift(self):
        chapters = {"intro": b"# Intro\n\nPrior paragraph.\n", "results": b"# Results\n"}
        partition = self.make_inspection_partition(chapters)
        revision = tx.apply(*self.inspection_revision("intro", 1, "Prior", "Revised"))
        archive = next(path for path in revision["files"] if path.endswith(f"{revision['op_id']}.md"))
        edited_part = b"# Intro\n\nManually edited after commit.\n"
        self.put(archive, edited_part)
        self.put(self.part, edited_part)
        result = tx.inspect_sections(self.root, "results")
        self.assertEqual(result["predecessor"]["state"], "manual_drift")
        self.assertIsNone(result["predecessor"]["paragraph"])

        source_edit = b"# Intro\n\nManually edited source.\n"
        self.put(self.original, source_edit)
        self.put(self.source, source_edit + chapters["results"])
        result = tx.inspect_sections(self.root, "results")
        self.assertTrue(all(row["state"] == "source_conflict" for row in result["sections"]))

        (self.root / partition["receipt_path"]).unlink()
        (self.root / self.original).unlink()
        self.put(self.part, b"# Intro\n\nRevised paragraph.\n")
        self.put(archive, b"# Intro\n\nRevised paragraph.\n")
        self.assertEqual(tx.inspect_sections(self.root, "results")["predecessor"]["state"], "source_conflict")
        self.put(self.source, b"".join(chapters.values()))
        self.assertEqual(tx.inspect_sections(self.root, "results")["predecessor"]["state"], "committed_clean")

    def test_section_inspection_flags_a_missing_current_part_even_when_archive_exists(self):
        chapters = {"intro": b"# Intro\n\nPrior paragraph.\n", "results": b"# Results\n"}
        self.make_inspection_partition(chapters)
        (self.root / self.part).unlink()
        result = tx.inspect_sections(self.root, "results")
        self.assertTrue(result["predecessor"]["baseline_missing"])
        self.assertEqual(result["predecessor"]["state"], "manual_drift")
        self.assertIsNone(result["predecessor"]["paragraph"])
        self.assertFalse(result["sections"][1]["baseline_missing"])

    def test_section_inspection_skips_trailing_display_math_and_markdown_table(self):
        intro = (b"# Intro\r\n\r\nRepeatable evidence.\r\n  Follow-up line.\r\n\r\n"
                 b"$$\r\nE = a\r\n\r\nb = 0\r\n$$\r\n\r\n"
                 b"\\[\r\n c = 1\r\n\\]\r\n\r\n"
                 b"State | Count\r\n:--- | ---:\r\nReactive | 4\r\nStable | 8\r\n")
        self.make_inspection_partition({"intro": intro, "results": b"# Results\r\n"})
        preceding = tx.inspect_sections(self.root, "results")["predecessor"]
        self.assertEqual(preceding["paragraph"], {"text": "Repeatable evidence.\r\n  Follow-up line.\r\n",
                                                    "path": self.original, "start_line": 3, "end_line": 4})

    def test_closing_paragraph_skips_setext_headings_and_standalone_indented_code(self):
        prose = "Repeatable evidence.\n    A continued detail.\n"
        paragraphs = ("Appendix\n=======\n", "Appendix\n---\n", "    code fragment\n\tmore code\n")
        for trailing in paragraphs:
            with self.subTest(trailing=trailing):
                text = "Methods\n=======\n\n" + prose + "\n" + trailing
                self.assertEqual(tx._closing_paragraph(text, self.original), {
                    "text": prose, "path": self.original, "start_line": 4, "end_line": 5,
                })
        self.assertIsNone(tx._closing_paragraph("Methods\n=======\n\n    code only\n", self.original))

    def test_section_inspection_uses_commit_ledger_order_and_rejects_ambiguous_order(self):
        chapters = {"intro": b"# Intro\n\nPrior paragraph.\n", "results": b"# Results\n"}
        self.make_inspection_partition(chapters)
        first = tx.apply(*self.inspection_revision("intro", 9, "Prior", "First"))
        second = tx.apply(*self.inspection_revision("intro", 1, "First", "Second"))
        first_heading = f"## `{first['op_id']}`".encode()
        second_heading = f"## `{second['op_id']}`".encode()
        manifest = (self.root / tx.MANIFEST).read_bytes()
        changelog = (self.root / tx.CHANGELOG).read_bytes()
        partition_record, _, revisions = manifest.partition(first_heading)
        first_record, _, second_record = revisions.partition(second_heading)

        self.put(tx.MANIFEST, partition_record)
        preceding = tx.inspect_sections(self.root, "results")["predecessor"]
        self.assertEqual((preceding["op_id"], preceding["state"]), (second["op_id"], "committed_clean"))

        self.put(tx.CHANGELOG, changelog.partition(first_heading)[0])
        with self.assertRaisesRegex(tx.TransactionError, "Ambiguous latest committed revision for intro"):
            tx.inspect_sections(self.root, "results")

        self.put(tx.MANIFEST, partition_record + second_heading + second_record + b"\n" + first_heading + first_record)
        self.put(tx.CHANGELOG, changelog)
        with self.assertRaisesRegex(tx.TransactionError, "Manifest and changelog disagree on committed revision order"):
            tx.inspect_sections(self.root, "results")

    def test_section_context_observations_roundtrip_and_signal_manual_edits_and_pending_writes(self):
        chapters = {"intro": b"# Intro\n\nPrior paragraph.\n", "results": b"# Results\n"}
        partition = self.make_inspection_partition(chapters)
        revision = tx.apply(*self.inspection_revision("intro", 1, "Prior", "Revised"))
        receipt_path = revision["receipt_path"]
        pending_op = self.inspection_revision("intro", 2, "Revised", "Next")
        pending = tx._plan(tx._load_approval(*pending_op))
        inspection = tx.inspect_sections(self.root, "results")
        observed = inspection["file_observations"]
        required_paths = {tx.MANIFEST, tx.CHANGELOG, tx.TRANSACTIONS, tx.PENDING, self.part, self.original,
                          "parts/results.md", "revisions/results/00_partition_orig.md", self.source,
                          receipt_path, partition["receipt_path"], inspection["predecessor"]["archive_path"]}
        self.assertTrue(required_paths <= observed.keys())
        self.assertIsNone(observed[tx.PENDING])
        roundtrip = json.loads(canonical(inspection))
        self.assertEqual(roundtrip, inspection)
        before = self.snapshot()
        with (
            patch.object(tx, "_read", side_effect=AssertionError("unexpected file read")),
            patch.object(tx, "_atomic_write", side_effect=AssertionError("unexpected write")),
            patch.object(tx, "_project_lock", side_effect=AssertionError("unexpected lock")),
        ):
            self.assertFalse(tx.section_context_changed(self.root, roundtrip))
        self.assertEqual(self.snapshot(), before)

        self.put(self.part, b"Edited externally.\n")
        self.assertTrue(tx.section_context_changed(self.root, roundtrip))
        self.put(self.part, before[self.part])
        after_restore = tx.inspect_sections(self.root, "results")
        self.put(tx.PENDING, canonical(pending.receipt))
        self.assertTrue(tx.section_context_changed(self.root, after_restore))

    def test_missing_latest_receipt_html_figure_and_shifted_partition_boundary(self):
        # 1. Deleting the latest receipt must NOT fall back to an earlier revision as committed_clean.
        chapters = {
            "intro": b"# Intro\n\nReal closing prose.\n\n<figure>\n<img src=\"fig1.png\"/>\n<figcaption>Cap</figcaption>\n</figure>\n",
            "results": b"# Results\n\nBody.\n",
        }
        self.make_inspection_partition(chapters)
        first_rev = tx.apply(*self.inspection_revision("intro", 1, "Real closing prose.", "First revision prose."))
        second_rev = tx.apply(*self.inspection_revision("intro", 2, "First revision prose.", "Second revision prose."))
        # HTML <figure> block after prose is skipped by _closing_paragraph.
        inspected = tx.inspect_sections(self.root, "results")
        self.assertEqual(inspected["predecessor"]["state"], "committed_clean")
        self.assertEqual(inspected["predecessor"]["paragraph"]["text"], "Second revision prose.\n")

        # Remove second receipt and even revert parts/intro.md to first revision -> must still be manual_drift.
        (self.root / second_rev["receipt_path"]).unlink()
        first_archive = next(p for p in first_rev["files"] if p.endswith(f"{first_rev['op_id']}.md"))
        self.put(self.part, (self.root / first_archive).read_bytes())
        missing = tx.inspect_sections(self.root, "results")
        self.assertEqual(missing["predecessor"]["state"], "manual_drift")
        self.assertIsNone(missing["predecessor"]["paragraph"])

    def test_partition_only_shifted_boundary_is_flagged_as_manual_drift(self):
        chapters = {"intro": b"# Intro\n\nEnd of intro.\n", "results": b"# Results\n\nStart of results.\n"}
        self.make_inspection_partition(chapters)
        shifted_intro = chapters["intro"] + b"# Results\n"
        shifted_results = b"\nStart of results.\n"
        # Concatenation still equals source, but partition archive digest changed!
        self.put("revisions/intro/00_partition_orig.md", shifted_intro)
        self.put("parts/intro.md", shifted_intro)
        self.put("revisions/results/00_partition_orig.md", shifted_results)
        self.put("parts/results.md", shifted_results)
        inspected = tx.inspect_sections(self.root, "results")
        self.assertEqual(inspected["predecessor"]["state"], "manual_drift")
        self.assertIsNone(inspected["predecessor"]["paragraph"])


if __name__ == "__main__":
    unittest.main()
