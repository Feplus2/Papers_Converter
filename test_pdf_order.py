"""正文、前置残条、重号、同栏方向和文字不一致的离线反例。"""
from collections import Counter
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import fitz

from content_processor import ProcessedBlock, _build_ir, _merge_paragraph_fragments, process_content
from conversion_audit import tag_sources
from pdf_order import restore_source_order
from reference_parser import structure_references


def entry(n, extra="Journal of Research 2002, 8, 124."):
    return f"({n}) Jones, A.; Field, B.; {extra}"


def region(text, x, y, width=420, kind="ref_text", level=None):
    return dict(type=kind, text=text, page_idx=0, bbox=[x, y, x+width, y+18], text_level=level)


LEFT = "A paragraph begins on the left and includes the opening words of the next sentence"
UPPER = "and continues on the right at the top with the intermediate findings and a remark on the materials,"
TAIL = "which the authors then examine in more detail in the following paragraphs on electrode stability."


class ReadingOrderTests(unittest.TestCase):
    def check(self, raw, physical, space="mineru", *, next_header=None, overlap=False):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "test.pdf"
        with fitz.open() as doc:
            pg = doc.new_page(width=1000, height=1000)
            for b in physical:
                x, y = b["bbox"][:2]
                pg.insert_text((x+1, y+11), b["text"], fontsize=7)
            if next_header:
                doc.new_page(width=1000, height=1000).insert_text((100, 100), next_header, fontsize=7)
            doc.save(path)
        data = tag_sources(raw)
        if space == "paddleocr":
            for b in data:
                b["_source_parts"][0]["bbox"] = [v*2 for v in b["bbox"]]
        before = deepcopy(data)
        audit = {"review": [], "changes": []}
        result = restore_source_order(data, path, space, audit)
        self.assertEqual(data, before)
        if not overlap:
            self.assertEqual(Counter(w for b in data for w in b["text"].split()),
                             Counter(w for b in result for w in b["text"].split()))
        self.audit = audit
        self.pdf = path
        return result

    def columns(self, upper=UPPER, middle=None, body=None, space="mineru"):
        a = region(upper, 520, 350, kind="text")
        head = region("1. Introduction", 52, 370, width=150, kind="text", level=2)
        b = region(LEFT, 52, 390, kind="text")
        c = region(TAIL, 520, 370, kind="text")
        raw = [a, head, dict(b, text=body or LEFT + " " + TAIL)]
        if middle is not None:
            raw.append(middle)
        raw.append(dict(c, text=""))
        return self.check(raw, [head, b, a, c], space=space)

    def test_restore_one_middle_in_both_spaces_and_keep_three_origins(self):
        for space in ("mineru", "paddleocr"):
            result = self.columns(space=space)
            self.assertEqual(result[0]["text"], "1. Introduction")
            self.assertEqual(result[1]["text"], f"{LEFT} {UPPER} {TAIL}")
            self.assertEqual([p["block"] for p in result[1]["_source_parts"]], [2, 0, 3])
            self.assertEqual(result[1]["_source_parts"][2]["text_block"], 2)
            self.assertEqual(self.audit["reading_order"]["located_boxes"], 1)
            para = next(b for b in process_content(result, use_llm=False) if b.kind == "paragraph")
            self.assertEqual(len(para.source_parts), 3)

    def test_reject_intervening_image_hyphen_math_or_text_difference(self):
        for opts in ({"middle": region("", 110, 430, kind="image")}, {"upper": UPPER+"-"},
                     {"upper": UPPER+"$"}, {"body": LEFT+" additional "+TAIL}):
            with self.subTest(opts=opts):
                result = self.columns(**opts)
                self.assertFalse(self.audit["changes"])
                self.assertEqual(self.audit["review"][0]["code"], "paragraph.order")
                self.assertEqual(result[0]["text"], opts.get("upper", UPPER))

    def test_no_moves_for_unknown_space(self):
        result = self.columns(space="guess")
        self.assertFalse(self.audit["changes"])
        self.assertEqual(result[0]["text"], UPPER)

    def test_unassigned_caption_remains_traceable_when_kept_as_text(self):
        caption = "Figure 2. An independent caption that has no matching image in this article."
        block = region(caption, 80, 350, kind="text")
        out = process_content(tag_sources([block]), use_llm=False)
        kept = next(b for b in out if b.kind == "paragraph")
        self.assertEqual(kept.content, caption)
        self.assertEqual(kept.source_parts[0]["block"], 0)

    def test_two_columns_end_above_bibliography_and_right_column_is_not_a_reference(self):
        end = region("The results of the trial with a", 60, 178, kind="text")
        head = region("References", 60, 207, 120, "text", 1)
        first = region("Burns, A. (2022). First article.", 60, 234)
        right = [region("different material show good agreement.", 510, 120, kind="text"),
                 region("Funding", 510, 145, 150, "text", 2),
                 region("This work received funding.", 510, 177, kind="text")]
        second = region("Lee, B. (2009). Second article.", 510, 234)
        raw = [end, head, first, *right, second]
        out = self.check(raw, raw)
        self.assertEqual([b["text"] for b in out],
                         [end["text"]+" "+right[0]["text"], right[1]["text"], right[2]["text"],
                          "References", first["text"], second["text"]])
        changed = deepcopy(raw)
        changed[3]["text"] = changed[3]["text"].replace("good", "poor")
        self.check(raw, changed)
        self.assertFalse(self.audit["changes"])
        second["bbox"][1] += 14
        self.check(raw, raw)
        self.assertFalse(self.audit["changes"])

    def test_two_refs_mistaken_for_footers_require_next_page_evidence(self):
        last = region("The findings are summarized here.", 60, 178, kind="text")
        head = region("References", 60, 207, 120, "text", 1)
        right = [region("Funding", 510, 120, 150, "text", 2),
                 region("This work received funding.", 510, 177, kind="text")]
        title = "Study of electrode materials and electrochemical data. Nature 4, 122."
        a = region("Burns, A. (2022). "+title, 60, 234, kind="footer")
        b = region("Lee, B. (2009). "+title, 510, 234, kind="footer")
        raw = [last, head, *right, b, a]
        self.check(raw, raw)
        self.assertFalse(self.audit["changes"])
        later = [dict(region("Moss, T. (2002). Example.", 60, 20+i*25), page_idx=1) for i in range(2)]
        out = self.check(raw+later, raw, next_header="Journal")
        self.assertEqual([v["type"] for v in out[4:6]], ["ref_text", "ref_text"])
        self.assertEqual([v["text"] for v in out[4:6]], [a["text"], b["text"]])
        self.assertEqual(self.audit["changes"][0]["restored_footers"], [5, 4])

    def test_late_year_does_not_glue_authors_or_back_matter_to_previous_entry(self):
        author = "Gordon, T., " + "Longman, P., "*9 + "(2021). Article."
        raw = [region("References", 60, 100, 120, "text", 1), region("Foo, A. (2013). First.", 60, 130),
               region(author, 60, 160), region("Wiley.", 60, 180),
               region("Conflict of Interest: The authors declare no conflict.", 60, 220, kind="text"),
               region("Copyright © 2021 The authors.", 60, 250, kind="text")]
        blocks = _build_ir(tag_sources(raw), "")
        _, refs = structure_references(blocks)
        self.assertEqual(len(refs), 2)
        self.assertEqual(refs[1]["raw"], author+" Wiley.")
        self.assertEqual([b.kind for b in blocks[-2:]], ["paragraph", "paragraph"])

    def test_numbered_legend_only_with_aligned_side_panels(self):
        labels = [region(f"{c} Sample", 100, 180+30*i, 150, "text", 2 if i == 2 else None)
                  for i, c in enumerate("①②③")]
        panels = [region("", 350, 180+30*i, 160, "image") for i in range(3)]
        result = self.check(labels+panels, [])
        tags = [b for b in _build_ir(result[:3], "") if b.kind == "paragraph"]
        self.assertEqual(len(tags), 3)
        full = _merge_paragraph_fragments([ProcessedBlock("paragraph", content=LEFT), *tags,
                                           ProcessedBlock("paragraph", content=TAIL)])
        self.assertEqual([b.content for b in full], [LEFT+" "+TAIL, *[b["text"] for b in labels]])
        self.check(labels+panels, labels)
        self.assertFalse(self.audit["changes"])
        panels[-1]["bbox"] = [400, 90, 500, 115]
        self.check(labels+panels, [])
        self.assertFalse(self.audit["changes"])

    def test_panel_letter_needs_numbered_figure_and_no_independent_text(self):
        letter = region("e", 390, 250, 16, "text")
        image = dict(region("", 370, 255, 360, "image"), bbox=[370, 255, 730, 524])
        marked = dict(image, image_caption=["Fig. 4 (a) Label on a panel."])
        rows = self.check([letter, marked], [])
        self.assertEqual(rows[0]["_source_parts"][0]["role"], "figure_label")
        for subset, physical in (([letter, image], []), ([letter, marked], [letter]),
                                 ([region("e", 140, 150, 18, "text"), marked], [])):
            self.check(subset, physical)
            self.assertFalse(self.audit["changes"])

    def test_plate_labels_cannot_be_joined_to_new_text_or_swallow_a_native_word(self):
        panels = [dict(region("", 50, y, 860, "chart"), bbox=[50, y, 910, y+200],
                       chart_caption=["Figure 8. Panel legend."] if y == 570 else [])
                  for y in (100, 345, 570)]
        label = region("High temperature (400 K)", 100, 215, 145, "text")
        rows = self.check([label, *panels], [])
        self.assertEqual(rows[0]["_source_parts"][0]["role"], "figure_label")
        self.check([label, *panels], [label])
        self.assertFalse(self.audit["changes"])
        self.check([label, *panels, region("Closing discussion.", 80, 910, kind="text")], [])
        self.assertFalse(self.audit["changes"])

    def test_caption_body_requires_separate_verified_areas_and_body_font(self):
        from pdf_order import _key
        left = region(LEFT + " on an electrode", 70, 480, kind="text")
        text = "in the refractory alloy. This observation was repeated. " * 6
        caption = "Figure 5. A chemical diagram with a genuinely descriptive label and the experimental settings."
        image = dict(region("", 70, 590, kind="chart"), chart_caption=[text, caption])
        def blocks(font=8, repeated=False):
            rows = [([70, 480, 490, 498], 10, _key(left["text"])),
                    ([510, 350, 920, 498], 10, _key(text)),
                    ([510, 690, 920, 775], font, _key(caption))]
            return rows + ([rows[1]] if repeated else [])
        with patch("pdf_order._print_blocks", return_value=blocks()):
            rows = self.check([left, image], [], overlap=True)
            self.assertEqual(rows[1]["chart_caption"], [caption])
            self.assertEqual(rows[2]["text"], text)
            self.assertEqual(rows[2]["_source_parts"][0]["line"], 0)
            self.assertEqual(self.audit["changes"][0]["code"], "paragraph.caption_body")
        for native in (blocks(10), blocks(repeated=True), blocks()[:-1]):
            with patch("pdf_order._print_blocks", return_value=native):
                rows = self.check([left, image], [])
                self.assertFalse(self.audit["changes"])
                self.assertEqual(rows[1]["chart_caption"], [text, caption])

    def test_plate_boundary_checks_native_lines_on_every_skipped_page(self):
        from pdf_order import _resume_across_plates
        left = region(LEFT*2, 510, 820, kind="text")
        right = dict(region(TAIL, 65, 120, kind="text"), page_idx=2)
        fig = dict(region("", 60, 105, kind="chart"), page_idx=1)
        label = dict(region("Heat (350 K)", 110, 355, kind="text"), page_idx=1)
        items = tag_sources([left, fig, label, right])
        items[2]["_source_parts"][0]["role"] = "figure_label"
        with fitz.open() as doc:
            for _ in range(3):
                doc.new_page(width=1000, height=1000)
            doc[0].insert_textbox((520, 810, 922, 990), left["text"], fontsize=10)
            doc[1].insert_textbox((65, 830, 920, 930), "Figure 2. The specimens shown at different temperatures.", fontsize=8)
            doc[2].insert_textbox((65, 150, 467, 320), right["text"], fontsize=10)
            audit = dict(changes=[], review=[])
            full = _resume_across_plates(items, doc, audit)
            self.assertEqual(full[0]["text"], left["text"]+" "+right["text"])
            self.assertEqual(full[0]["_source_parts"][1]["page"], 3)
            self.assertEqual(audit["changes"][0]["pages"], [1, 3])
            doc[1].insert_text((65, 745), "An intervening line of normal running text.", fontsize=10)
            self.assertEqual(_resume_across_plates(items, doc, audit), items)

    def test_soft_break_requires_both_physical_lines_and_one_attested_spelling(self):
        def simulate(witness, *, moved=False, space="mineru"):
            text = witness + " was studied previously with these methods. Our model also describes kine-"
            width = fitz.get_text_length(text, fontsize=7) + 2
            a = region(text, 65, 110, width, "text")
            b = region("tics at high rates with a second set of data for this material.", 65, 127, width, "text")
            physical = [a, dict(b, bbox=[65, 300, 460, 318]) if moved else b]
            return self.check([a,b], physical, overlap=True, space=space)
        for space in ("mineru", "paddleocr"):
            out = simulate("Kinetics", space=space)
            self.assertEqual(len(out), 1)
            self.assertIn("describes kinetics at high rates", out[0]["text"])
            self.assertEqual(out[0]["_source_parts"][1]["word_break"], "kinetics")
            self.assertEqual(self.audit["changes"][0]["occurrences"], 1)
        for witness in ("Rate", "Kinetics or kine-tics"):
            self.assertEqual(len(simulate(witness)), 2)
            self.assertEqual(self.audit["review"][0]["reason"], "spelling_uncertain")
        self.assertEqual(len(simulate("Kinetics", moved=True)), 2)

    def test_repeated_compound_keeps_its_hyphen_no_chemical_guess(self):
        for start, suffix, merge in (("high-voltage", "high-", True), ("Na-O", "Na-", False),
                                     ("metal-oxide", "metal-", True), ("O3-like", "O3-", False)):
            s = start + " materials have been studied at a variety of rates in these experiments with " + suffix
            width = fitz.get_text_length(s, fontsize=7)+3
            a = region(s, 65, 110, width, "text")
            b = region(start.split("-")[1]+" materials prepared using a solid state reaction in a furnace.", 65, 127, width, "text")
            out = self.check([a, b], [a, b], overlap=True)
            self.assertEqual(len(out), 1 if merge else 2)
            if merge:
                self.assertEqual(out[0]["text"].count(start), 2)

    def test_portrait_biography_does_not_complete_broken_word(self):
        a = region(LEFT+" in recent reports on mate-", 40, 840, kind="text")
        pic = region("", 510, 120, 150, "image")
        bio = region("John Smith obtained his degree in 2018 and worked in various laboratories.", 670, 120, 260, "text")
        out = self.check([a, pic, bio], [a, bio])
        self.assertEqual(self.audit["review"][0]["reason"], "biography")
        blocks = _merge_paragraph_fragments(_build_ir(out, ""))
        self.assertEqual([b.content for b in blocks if b.kind=="paragraph"], [a["text"], bio["text"]])

    def test_table_cue_needs_both_printed_labels_and_footer_position(self):
        header = region("Table A1 (Continued)", 100, 50, kind="header")
        table = region("", 100, 868, kind="table")
        cue = region("(Continues)", 100, 890, kind="text")
        raw = [table, cue]
        for txt, expected in [(header["text"], True), ("Table A2 (Continued)", False), (None, False)]:
            rows = self.check(raw, [header, cue], next_header=txt)
            self.assertEqual(rows[-1]["_table_cue"], expected)
            self.assertEqual(any(b.content == cue["text"] for b in _build_ir(rows, "")), not expected)
        self.assertFalse(self.check(raw, [header], next_header=header["text"])[-1]["_table_cue"])

    def test_overlapping_bibliography_requires_complete_native_line_and_same_digits(self):
        left, right = region(entry(8), 50, 100), region(entry(10), 50, 170)
        prefix = region("(9) Jones, A.; Field, B.; Huang, C.; Kumar, R.;", 50, 120)
        tail = region("Determination of layered structure. Nature 2001, 331, 64.", 50, 140)
        second = dict(prefix, text=prefix["text"] + " " + tail["text"], bbox=[50, 125, 470, 158])
        physical = [left, prefix, tail, right]
        result = self.check([left, prefix, second, right], physical, overlap=True)
        self.assertEqual([s["text"] for s in result], [left["text"], second["text"], right["text"]])
        self.assertEqual(self.audit["changes"][0]["code"], "reference.overlap")
        second["text"] = second["text"].replace("2001", "2011")
        self.check([left, prefix, second, right], physical)
        self.assertFalse(self.audit["changes"])

    def test_damaged_native_text_keeps_tail_unassigned(self):
        tail = "Results in qualitative materials research. Nature 2001, 31, 13."
        text = "\n".join([entry(8), entry(9, "Sagu\x01e, R.; " + tail), entry(10)])
        self.check([], [])
        blocks = [ProcessedBlock("reference", content=t, src_page=0) for t in (entry(8), tail, entry(10))]
        with patch.object(fitz.Page, "get_text", return_value=text):
            _, refs = structure_references(blocks, self.pdf, audit=self.audit)
        self.assertEqual([r["n"] for r in refs], [8, None, 10])
        self.assertEqual(refs[0]["raw"], entry(8))
        self.assertEqual(refs[1]["raw"], tail)
        self.assertEqual(self.audit["review"][0]["code"], "reference.damaged_text")

    def test_inverse_numeric_order_requires_exact_physical_agreement(self):
        good = [region(entry(n), 40, 100+i*20) for i, n in enumerate((8, 9, 10, 11))]
        raw = [good[0], good[2], good[1], good[3]]
        self.assertEqual([b["text"] for b in self.check(raw, good)], [b["text"] for b in good])
        corrupted = deepcopy(good)
        corrupted[1]["text"] = corrupted[1]["text"].replace("2002", "2022")
        bad = self.check(raw, corrupted)
        self.assertEqual([b["text"] for b in bad], [b["text"] for b in raw])
        self.assertEqual(self.audit["review"][0]["code"], "reference.inversion")

    def test_early_entry_prefix_and_inline_next_entry(self):
        first = [region(entry(n), 30, 100+i*20) for i, n in enumerate((9, 10, 11))]
        head = region("(12) Author, X.; Author, Y.;", 30, 160)
        tail = region("Zhao, J. Journal 2006, 8, 700. " + entry(13), 30, 180)
        after = region(entry(14), 30, 200)
        result = self.check([head, *first, tail, after], [*first, head, tail, after])
        self.assertEqual(result[3]["text"], head["text"] + " Zhao, J. Journal 2006, 8, 700.")
        self.assertEqual(result[4]["text"], entry(13))
        self.assertEqual(result[3]["_source_parts"][-1]["block"], 4)
        self.assertEqual(result[4]["_source_parts"][-1]["block"], 4)
        self.assertEqual(self.audit["changes"][0]["code"], "reference.order")
        repeat = first + [region(entry(12), 30, 240)]
        self.check([head, *repeat, tail, after], [*repeat, head, tail, after])
        self.assertFalse(self.audit["changes"])

    def test_formula_in_reference_requires_matching_operators_and_digits(self):
        left = region(entry(8), 40, 90)
        eq = region(r"$$\mathrm{Li}_{0.5}\mathrm{Mn}_{0.5}\mathrm{O}_{2}$$", 125, 115, 108, "equation")
        right = region(entry(10), 40, 140)
        native = region(entry(9, "Layered Li0.5Mn0.5O2 structures. Nature 2012, 1, 1."), 40, 115)
        self.check([left, eq, right], [left, native, right])
        blocks = [ProcessedBlock("equation" if b["type"] == "equation" else "reference",
                                 content=b["text"], src_page=0, source_parts=b["_source_parts"])
                  for b in tag_sources([left, eq, right])]
        out, refs = structure_references(blocks, self.pdf, audit=self.audit)
        self.assertEqual([r["n"] for r in refs], [8, 9, 10])
        self.assertIn(eq["text"][1:-1], out[1].content)
        self.assertEqual(out[1].kind, "reference")
        blocks[1].content = blocks[1].content.replace("0.5", "0.4")
        self.assertEqual(structure_references(blocks, self.pdf)[0], blocks)


if __name__ == "__main__":
    unittest.main()
