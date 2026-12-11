"""Regression checks for journal style parsing, scope, and exact profile writes."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from workbench import paper_style_profile as profile


BASE = """## Meta & Samples
- Sample coverage

## Section Map
- `02` -> methods

## Global & Anti-AI
- Use concrete transitions.

## Section: Abstract
- State the measured finding.

## Section: Introduction
- Frame the open question concisely.

## Section: Methods
- Specify the measurement conditions.

## Section: Results
- Give quantitative observations.

## Section: Discussion
- Compare mechanisms with the evidence.

## Section: Conclusion
覆盖缺口：未取得该章节的可用样本。

## Section: Supplement
覆盖缺口：未取得该章节的可用样本。
"""


class ProfileParsingTests(unittest.TestCase):
    def test_bom_crlf_fences_and_unknown_headings_stay_scoped(self):
        text = BASE.replace(
            "- Sample coverage",
            "- Sample coverage\n````md\n```\n## Section Map\n- 02 -> invalid\n````",
        ).replace(
            "- Use concrete transitions.",
            "- Use concrete transitions.\n  - Include context.\n\nExplain what the comparison shows.\n"
            "~~~md\n## Global & Anti-AI\n- Ignore this example.\n~~~\n\n"
            "## Notes\n- Keep this note out of the review.",
        )
        result = profile.parse_profile("\ufeff" + text.replace("\n", "\r\n"))
        self.assertEqual(result["status"], "ready")
        self.assertEqual(result["section_map"], {"02": "methods"})
        self.assertIn("02 -> invalid", result["meta_samples"])
        self.assertEqual(result["global_rules"], [
            "- Use concrete transitions.\n  - Include context.", "Explain what the comparison shows.",
        ])
        self.assertEqual(result["section_rules"]["conclusion"], [])
        self.assertEqual([item["code"] for item in result["diagnostics"]], ["unknown_heading"])

    def test_diagnostics_remove_duplicate_blocks_and_map_keys(self):
        text = """## Section Map
- 02 -> results
- 02 -> discussion
- 04 -> unknown
- `05 -> introduction
- x/y -> methods
- 06 -> results
## Global & Anti-AI
- First set.
## Global & Anti-AI
- Second set.
"""
        result = profile.parse_profile(text)
        self.assertEqual(result["status"], "invalid")
        self.assertEqual(result["global_rules"], [])
        self.assertEqual(result["section_map"], {"06": "results"})
        issues = {item["code"]: item.get("line") for item in result["diagnostics"]}
        self.assertEqual(issues, {
            "missing_heading": None, "duplicate_heading": 10, "duplicate_map_id": 3,
            "invalid_map_type": 4, "invalid_map_row": 6,
        })

    def test_section_resolution_uses_explicit_then_map_then_semantics(self):
        card = profile.parse_profile(BASE)
        selected = profile.applicable_rules(card, "02", title="结果与讨论")
        self.assertEqual(selected["section_types"], ["methods"])
        self.assertEqual(selected["source"], "map")
        self.assertIsNone(selected["fallback"])
        self.assertEqual(len(selected["rules"]), 2)

        selected = profile.applicable_rules(card, "02", explicit="discussion", title="Results")
        self.assertEqual(selected["source"], "explicit")
        self.assertEqual(selected["section_types"], ["discussion"])
        self.assertEqual(selected["rules"], ["- Use concrete transitions.", "- Compare mechanisms with the evidence."])

        selected = profile.applicable_rules(card, "03", title="3.1 结果与讨论")
        self.assertEqual(selected["source"], "inferred")
        self.assertEqual(selected["section_types"], ["results", "discussion"])
        self.assertEqual(len(selected["rules"]), 3)

        selected = profile.applicable_rules(card, "04", title="Results/Discussion")
        self.assertEqual(selected["section_types"], ["results", "discussion"])
        selected = profile.applicable_rules(card, "sec-04-experimental", title="Preparation")
        self.assertEqual(selected["section_types"], ["methods"])

        selected = profile.applicable_rules(card, "17", text="\ufeffOverview\n========\n\n**摘要：**观测结果。")
        self.assertEqual(selected["section_types"], ["abstract"])
        selected = profile.applicable_rules(card, "17", text="## 3 Discussion\n\nInterpretation here.")
        self.assertEqual(selected["section_types"], ["discussion"])

    def test_combined_experimental_results_and_discussion_headings_resolve_to_results_and_discussion(self):
        card = profile.parse_profile(BASE)
        for text in ("# 3. 实验结果与讨论\n\n正文。", "# Experimental Results and Discussion\n\nBody text."):
            with self.subTest(text=text):
                selected = profile.applicable_rules(card, "03_topic", text=text)
                self.assertEqual(selected["source"], "inferred")
                self.assertEqual(selected["section_types"], ["results", "discussion"])
        for text in ("# 2. 实验方法\n\n正文。", "# 2. Experimental\n\nBody text."):
            with self.subTest(methods=text):
                selected = profile.applicable_rules(card, "02_topic", text=text)
                self.assertEqual(selected["section_types"], ["methods"])

    def test_preview_requires_complete_standard_structure_while_load_stays_lenient(self):
        empty_card = "## Meta & Samples\n\n## Global & Anti-AI\n"
        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with self.assertRaisesRegex(ValueError, "Meta & Samples.*Global & Anti-AI.*Section: Abstract"):
                profile.preview_profile(root, empty_card)
            partial_card = (
                "## Meta & Samples\n- 1 sample\n\n## Global & Anti-AI\n- Be direct.\n\n"
                "## Section: Abstract\n- Lead with findings.\n"
            )
            with self.assertRaisesRegex(ValueError, "Section: Introduction"):
                profile.preview_profile(root, partial_card)
            # Legacy or hand-edited partial cards on disk still load cleanly.
            (root / profile.PROFILE_FILENAME).write_text(partial_card, encoding="utf-8")
            loaded = profile.load_profile(root)
            self.assertEqual(loaded["status"], "ready")
            self.assertEqual(loaded["global_rules"], ["- Be direct."])

    def test_global_only_and_missing_guidance_are_distinct(self):
        card = profile.parse_profile(BASE)
        for arguments, reason in (
            ({"section_id": "03", "text": "No identifying label here."}, "unrecognized_section"),
            ({"section_id": "07", "title": "参考文献"}, "non_writing_section"),
            ({"section_id": "bibliography"}, "non_writing_section"),
            ({"section_id": "02", "explicit": "unknown"}, "invalid_explicit_section_type"),
            ({"section_id": "conclusion"}, "missing_section_rules"),
        ):
            with self.subTest(arguments=arguments):
                selected = profile.applicable_rules(card, **arguments)
                self.assertEqual(selected["fallback"], reason)
                self.assertEqual(selected["rules"], ["- Use concrete transitions."])


class ProfileWriteTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.path = self.root / profile.PROFILE_FILENAME

    def test_create_update_and_retry_keep_exact_baseline_and_scope(self):
        unrelated = self.root / "paper.md"
        unrelated.write_bytes(b"manuscript")
        self.assertEqual(profile.load_profile(self.root)["status"], "missing")
        self.assertEqual(
            profile.resolve_section(profile.load_profile(self.root), "results")["fallback"], "missing_profile",
        )
        original = "\ufeff" + BASE.replace("\n", "\r\n")
        create = profile.preview_profile(self.root, original)
        self.assertEqual(create["action"], "create")
        self.assertEqual(create["basename"], profile.PROFILE_FILENAME)
        self.assertIsNone(create["original_content"])
        self.assertFalse(self.path.exists())
        self.assertTrue(profile.apply_profile(self.root, create)["changed"])
        self.assertEqual(self.path.read_bytes(), original.encode("utf-8"))
        self.assertFalse(profile.apply_profile(self.root, create)["changed"])

        update = profile.preview_profile(self.root, BASE)
        self.assertEqual(update["action"], "update")
        self.assertEqual(update["original_content"], original)
        self.assertIn("-\ufeff## Meta & Samples\r\n", update["diff"])
        self.path.write_bytes(original.encode("utf-8") + b"\r\n")
        with self.assertRaisesRegex(ValueError, "changed after preview"):
            profile.apply_profile(self.root, update)
        self.assertEqual(self.path.read_bytes(), original.encode("utf-8") + b"\r\n")
        self.assertEqual(unrelated.read_bytes(), b"manuscript")
        self.assertEqual({item.name for item in self.root.iterdir()}, {profile.PROFILE_FILENAME, "paper.md"})

    def test_invalid_utf8_cannot_be_an_approved_baseline(self):
        self.path.write_bytes(b"\xff")
        self.assertEqual(profile.load_profile(self.root)["diagnostics"][0]["code"], "invalid_utf8")
        with self.assertRaisesRegex(ValueError, "requires UTF-8"):
            profile.preview_profile(self.root, BASE)
        self.assertEqual(self.path.read_bytes(), b"\xff")

    def test_rival_updates_from_one_baseline_only_write_once(self):
        self.path.write_bytes(BASE.encode("utf-8"))
        proposals = [profile.preview_profile(self.root, BASE + f"\nRule {index}.\n") for index in (1, 2)]

        def try_apply(proposal):
            try:
                profile.apply_profile(self.root, proposal)
            except ValueError as exc:
                self.assertIn("changed after preview", str(exc))
                return None
            return proposal["proposed_content"].encode("utf-8")

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(try_apply, proposals))
        self.assertCountEqual(results, [None, self.path.read_bytes()])

    def test_a_readback_error_restores_exact_original_or_absence(self):
        for original in (None, ("\ufeff" + BASE.replace("\n", "\r\n")).encode("utf-8")):
            with self.subTest(original=original is not None):
                if original is not None:
                    self.path.write_bytes(original)
                preview = profile.preview_profile(self.root, BASE)
                read_bytes = profile._profile_bytes
                calls = 0

                def fail_once(path):
                    nonlocal calls
                    calls += 1
                    if calls == 2:
                        raise OSError("Injected readback failure")
                    return read_bytes(path)

                with patch.object(profile, "_profile_bytes", side_effect=fail_once):
                    with self.assertRaisesRegex(ValueError, "original state was restored"):
                        profile.apply_profile(self.root, preview)
                self.assertEqual(read_bytes(self.path), original)
                self.assertEqual(list(self.root.iterdir()), [] if original is None else [self.path])

    def test_profile_links_are_rejected_after_preview(self):
        preview = profile.preview_profile(self.root, BASE)
        unrelated = self.root / "other.md"
        unrelated.write_bytes(b"other file")
        try:
            self.path.hardlink_to(unrelated)
        except OSError as exc:
            self.skipTest(f"Hard links unavailable: {exc}")
        with self.assertRaisesRegex(ValueError, "link or junction"):
            profile.apply_profile(self.root, preview)
        self.assertEqual(unrelated.read_bytes(), b"other file")

    def test_profile_symlink_is_rejected_after_preview(self):
        preview = profile.preview_profile(self.root, BASE)
        outside_dir = Path(self.enterContext(TemporaryDirectory())).resolve()
        outside = outside_dir / "outside.md"
        outside.write_bytes(b"outside untouched")
        try:
            os.symlink(outside, self.path)
        except OSError:
            real_lstat = Path.lstat
            fake_stat = os.stat_result((stat.S_IFLNK | 0o777, 0, 0, 1, 0, 0, 0, 0, 0, 0))

            def symlink_lstat(path_self):
                if path_self == self.path:
                    return fake_stat
                return real_lstat(path_self)

            with patch.object(Path, "lstat", symlink_lstat):
                with self.assertRaisesRegex(ValueError, "link or junction"):
                    profile.apply_profile(self.root, preview)
        else:
            self.assertTrue(self.path.is_symlink())
            with self.assertRaisesRegex(ValueError, "link or junction"):
                profile.apply_profile(self.root, preview)
        self.assertEqual(outside.read_bytes(), b"outside untouched")
