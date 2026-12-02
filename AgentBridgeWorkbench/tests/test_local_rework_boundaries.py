import unittest

from workbench.workflow_v3 import _check_paper_rework


class LocalReworkBoundariesTests(unittest.TestCase):
    def check_rework(self, before, after, values=(2, 12), *, trailing="\n"):
        protected = [{"id": str(value), "value": value, "unit": "nm"} for value in values]
        row = {"id": "1", "before": "Author source", "after": before,
               "protected_item_ids": [fact["id"] for fact in protected]}
        original = {"mode": "section_merge", "comparisons": [row],
                    "reference_section": before + trailing, "final_text": before + trailing}
        revised_row = {**row, "after": after}
        revised = {**original, "comparisons": [revised_row],
                   "reference_section": after + trailing, "final_text": after + trailing}
        candidate = {"status": "ready", "comparisons": [revised_row]}
        _check_paper_rework(original, revised, candidate, {"rework_items": ["1"]},
                            {"protected_items": protected})

    def test_rejects_unit_extensions_after_protected_quantity(self):
        for suffix in ("/s", " / s", " ／ s", " / 10 s", "/(s)", " / ( s · m )", " ／（10 s）",
                       " ·s^-1", " · s^{-1}", r" \cdot s^{-1}", " ^-1", " ⁻¹", " s⁻¹", "每秒", " 每 秒", " per second"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "protected fact .*comparison 1"):
                self.check_rework("厚度为 2 nm。", f"厚度为 2 nm{suffix}。", (2,))

    def test_rejects_extension_across_comparison_boundary(self):
        with self.assertRaisesRegex(ValueError, "protected fact .*reference section"):
            self.check_rework("Thickness is 2 nm.", "Thickness is 2 nm", (2,), trailing=" / s")

    def test_rejects_reassigned_quantities_even_when_counts_match(self):
        for before, after in (
            ("A 2 nm / B 12 nm", "A 12 nm / B 2 nm"),
            ("A 2 nm / B 12 nm", "B 2 nm / A 12 nm"),
            ("A 2 nm / B 12 nm", "The first sample measured 2 nm, and A measured 12 nm."),
            ("Layer A was 2 nm and layer B was 12 nm.", "Layer A was 2 nm and layer A was 12 nm."),
            ("A 为 2 nm，而 B 为 12 nm。", "A 的厚度为 12 nm，B 的厚度为 2 nm。"),
            ("Roughness was 2 nm and thickness was 12 nm.", "Thickness is 2 nm and roughness is 12 nm."),
            ("粗糙度为 2 nm，厚度为 12 nm。", "厚度为 2 nm，粗糙度为 12 nm。"),
            ("A 2 nm; B 12 nm", "B and A measured 2 nm and 12 nm, respectively."),
        ):
            with self.subTest(after=after), self.assertRaisesRegex(ValueError, "protected fact assignments"):
                self.check_rework(before, after)

    def test_rejects_replacing_an_explicit_single_entity(self):
        with self.assertRaisesRegex(ValueError, "protected fact assignments"):
            self.check_rework("A measured 2 nm.", "B measured 2 nm.", (2,))

    def test_accepts_rewording_and_reordering_with_the_same_assignments(self):
        for before, after in (
            ("A 2 nm / B 12 nm", "A measured 2 nm and B measured 12 nm."),
            ("A: 2 nm / B: 12 nm", "B: 12 nm / A: 2 nm"),
            ("A 为 2 nm，B 为 12 nm。", "B 的厚度为 12 nm，而 A 的厚度为 2 nm。"),
            ("Roughness was 2 nm and thickness was 12 nm.", "Thickness is 12 nm and roughness is 2 nm."),
            ("Layer A had a roughness of 2 nm and a thickness of 12 nm.",
             "Layer A had a thickness of 12 nm and a roughness of 2 nm."),
            ("A 2 nm; B 12 nm", "B and A measured 12 nm and 2 nm, respectively."),
            ("A 2 nm / B 12 nm", "The measurements were 2 nm (A) and 12 nm (B)."),
            ("A 2 nm; B 12 nm", "A measured 2 nm. B measured 12 nm relative to A."),
        ):
            with self.subTest(after=after):
                self.check_rework(before, after)

    def test_accepts_single_entity_and_ordinary_parenthetical_edits(self):
        self.check_rework("Sample A was 2 nm.", "A measured 2 nm (from the median).", (2,))
        self.check_rework("A measured thickness of 2 nm was observed.", "Thickness was 2 nm (median).", (2,))


if __name__ == "__main__":
    unittest.main()
