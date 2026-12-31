"""PDF 目标坐标、原始引文矩形和表内 HTML 关系的回归。"""
import re
import unittest
from unittest.mock import patch

import fitz

import link_extractor as le
from content_processor import ProcessedBlock, _normalize_inline
from qc_paper import _link_issues
from table_citations import bind_table_citations, _column

REFERENCE = "[307] Tsantilis S, Pratsinis SE, Author. Article. Journal 2007."
BODY = "Several experiments [307] support these observations."


class TestNativeLinks(unittest.TestCase):
    def test_escape_in_a_plain_email_does_not_confuse_gfm_translations(self):
        text = r"Email: full\_name@example.org. Compare $x\_1$ and $a\_b@example.org$."
        self.assertEqual(_normalize_inline(text), text.replace(r"full\_name", "full_name"))
        self.assertEqual(_normalize_inline(r"https://example.org/a\_b@example.org"),
                         r"https://example.org/a\_b@example.org")

    def run_case(self, body=BODY, mark="[307]", name="bib1540_680", reference=REFERENCE,
                 dest=REFERENCE, dy=0, duplicate=False, source=None, numbers=None, x=55):
        with fitz.open() as doc:
            pg = doc.new_page()
            pg.insert_text((62, 120), source or body)
            pg = doc.new_page()
            pg.insert_text((45, 200), dest)
            pages = [le._Page(p) for p in doc]
        idx = pages[0].raw.index(mark)
        rect = pages[1].lines[0][-1]
        lk = le._Link(0, idx, idx + len(mark), mark, dest_page=1, dest_x=x, dest_y=rect.y0+dy,
                      dest_name=name)
        blocks = [ProcessedBlock("paragraph", content=body, src_page=0),
                  ProcessedBlock("reference", content=reference, src_page=1)]
        if duplicate:
            blocks.append(ProcessedBlock("reference", content=reference, src_page=1))
        with patch.object(le, "extract_pdf_links", return_value=(pages, [lk])):
            result = le.collect_paper_links(blocks, "unused", ref_numbers=numbers)
        return blocks[0].content, result

    def test_unknown_target_requires_two_ends_and_reverses_exactly(self):
        text, r = self.run_case()
        self.assertIn("[[307](#ref-307)]", text)
        self.assertEqual(text.replace("[307](#ref-307)", "307"), BODY)
        self.assertEqual(r.anchors, {"ref-307"})
        self.assertEqual((r.injected, r.dropped), (1, 0))
        self.assertEqual(r.verification["recovered"][0]["destination"], 2)

    def test_cross_page_provenance_skips_intervening_plate_and_locates_last_piece(self):
        pieces = ["The results are shown in", "Figure 4: Evaluation of degradation",
                  "Figure 5: Further tests", "the detailed results of previous studies [307]."]
        with fitz.open() as doc:
            for text in pieces:
                doc.new_page().insert_text((40, 120), text)
            pages = [le._Page(pg) for pg in doc]
        para = ProcessedBlock("paragraph", content=pieces[0]+" "+pieces[3], src_page=0,
                              source_parts=[{"page": 1}, {"page": 4, "joined": True}])
        image = ProcessedBlock("image", content=pieces[1], src_page=1)
        align = le._Aligner(pages, [para, image])
        self.assertEqual(align.by_page[1], [1])
        self.assertEqual(align.by_page[3], [0])
        self.assertEqual(align.covering_block(1, 118, 55), 1)
        start = pages[3].raw.index("307")
        link = le._Link(3, start, start+3, "307")
        a, z = align.map_span(align.block_map(0), link)
        self.assertEqual(para.content[a:z], "307")

    def test_range_only_links_the_attested_number(self):
        body = BODY.replace("[307]", "[307-311]")
        text, r = self.run_case(body, mark="[307-311]")
        self.assertEqual(text, body.replace("307", "[307](#ref-307)"))
        self.assertEqual(r.anchors, {"ref-307"})

    def test_left_edge_view_requires_explicit_label_and_physical_line(self):
        for name, dy, expected in (("journal-bib-0307", -10, 1), ("journal-bib-0307", -21, 0),
                                   ("journal-bib-0308", -10, 0), ("X307", 0, 0)):
            text, r = self.run_case(x=0, name=name, dy=dy)
            self.assertEqual(r.injected, expected)
            self.assertEqual("#ref-307" in text, bool(expected))

    def test_superscript_needs_a_point_in_the_exact_entry_and_complete_cluster(self):
        first = "1. Smith, K. Nature Chemistry, 2, 510 (2010)."
        second = "2. Kumar, S. Energy Materials, 4, 512 (2022)."
        body = "The practical challenges of the new materials,1,2 are significant."
        with fitz.open() as doc:
            doc.new_page().insert_text((30, 120), body)
            pg = doc.new_page()
            pg.insert_text((30, 110), first)
            pg.insert_text((30, 130), second)
            pages = [le._Page(p) for p in doc]
        links = [le._Link(0, i, i+1, n, dest_page=1, dest_x=110, dest_y=105+j*20, dest_name="R"+n)
                 for j, n in enumerate("12") for i in [pages[0].raw.index(n)]]
        original = body.replace("1,2", " $^{1,2}$")
        for target, count, good in ((first, 2, True), (first, 1, False), (first[:-3]+"9).", 2, False),
                                    (second, 2, False)):
            blocks = [ProcessedBlock("paragraph", content=original, src_page=0),
                      ProcessedBlock("reference", content=target, src_page=1),
                      ProcessedBlock("reference", content=second, src_page=1)]
            with patch.object(le, "extract_pdf_links", return_value=(pages, links[:count])):
                result = le.collect_paper_links(blocks, "unused")
            if good:
                self.assertIn("<sup>[1](#ref-1),[2](#ref-2)</sup>", blocks[0].content)
                self.assertEqual(len(result.verification["superscripts"]), 2)
            else:
                self.assertEqual(blocks[0].content, original)

    def test_author_year_split_annotation_without_card_or_ordinal_guess(self):
        body = "Before the tests (Ahmed et al., 2017) we checked the results."
        ref = "Ahmed, T., Smith, B. (2017). The study of electrode safety."
        with fitz.open() as doc:
            doc.new_page().insert_text((30, 120), body)
            doc.new_page().insert_text((30, 110), ref)
            pages = [le._Page(p) for p in doc]
        for dest, count, offset, extra, good in (
                (ref, 2, 0, [], True), (ref, 1, 0, [], False), (ref, 2, 50, [], False),
                (ref.replace("2017", "2021"), 2, 0, [], False),
                (ref, 2, 0, [ref.replace("Smith", "Adam")], False)):
            links = [le._Link(0, i, i+len(s), s, dest_page=1, dest_x=32, dest_y=100+offset, dest_name="B59")
                     for s in ("Ahmed et al.", "2017") for i in [pages[0].raw.index(s)]]
            blocks = [ProcessedBlock("paragraph", content=body, src_page=0)] + [
                ProcessedBlock("reference", content=t, src_page=1) for t in [dest, *extra]]
            with patch.object(le, "extract_pdf_links", return_value=(pages, links[:count])):
                result = le.collect_paper_links(blocks, "unused")
            if good:
                anchor = le.block_anchor_id(blocks[1])
                self.assertIn("[Ahmed et al., 2017](#"+anchor+")", blocks[0].content)
                self.assertRegex(anchor, r"^bib-pdf-[0-9a-f]{20}$")
                self.assertEqual(result.verification["author_year"][0]["rectangles"], 2)
                shifted = [ProcessedBlock("heading", content="Chapter", src_page=0),
                           ProcessedBlock("paragraph", content=body, src_page=0),
                           ProcessedBlock("reference", content=dest, src_page=1)]
                with patch.object(le, "extract_pdf_links", return_value=(pages, links[:count])):
                    le.collect_paper_links(shifted, "unused")
                self.assertEqual(le.block_anchor_id(shifted[-1]), anchor)
            else:
                self.assertEqual(blocks[0].content, body)
                self.assertIsNone(le.block_anchor_id(blocks[1]))

    def test_no_digit_guess_or_redirect(self):
        for kwargs in [dict(reference=REFERENCE.replace("Pratsinis", "Peterson")),
                       dict(dest=REFERENCE.replace("307", "308")), dict(dy=21),
                       dict(name="bm_MOESM1"), dict(name="Figure.307"), dict(name="bib0008"),
                       dict(duplicate=True), dict(numbers=[]), dict(numbers=[307, 307])]:
            with self.subTest(kwargs=kwargs):
                text, result = self.run_case(**kwargs)
                self.assertEqual(text, BODY)
                self.assertEqual(result.injected, 0)

    def test_no_rewriting_formula_crystal_axis_or_existing_link(self):
        for body in ("Direction 307 along axis.", "Different $f=[307]$ values.",
                     "Existing [307](https://example.org) source.",
                     'Existing <a href="#ref-307">[307]</a> source.',
                     "The number [1307] is unrelated."):
            with self.subTest(body=body):
                text, r = self.run_case(body, mark="307")
                self.assertEqual(text, body)
                self.assertEqual(r.injected, 0)

    def test_less_than_in_math_does_not_hide_a_later_citation(self):
        body = "Under $a < b$, " + BODY
        text, r = self.run_case(body)
        self.assertIn("$a < b$", text)
        self.assertEqual(r.injected, 1)


class TestTableLinks(unittest.TestCase):
    def bind(self, cells, nums, *, head="Ref.", reverse=False, mode="crop"):
        rows = "".join(f"<tr><td>300</td><td>{c}</td></tr>" for c in cells)
        html = f"<table><tr><th>T</th><th>{head}</th></tr>{rows}</table>"
        table = ProcessedBlock("table", content=html)
        parts = [[dict(mode=mode, body=[10, 10, 200, 600], rotation=0, page=1)]]
        hits = [dict(page=1, number=n, point=[180, 90+30*i], category="other") for i, n in enumerate(nums)]
        if reverse:
            hits[1]["point"][1], hits[0]["point"][1] = 90, 120
        result = le.LinkResult(stats={"other": [0, len(hits)]}, dropped=len(hits),
                               verification={"stats": {"source_unconfirmed": len(hits)}},
                               table_probes=hits)
        bind_table_citations([table], parts, result)
        self.assertEqual(re.sub(r'<a href="#ref-\d+">(\d+)</a>', r'\1', table.content), html)
        return table.content, result

    def test_attested_column_and_duplicates(self):
        html, result = self.bind(["[9]", "[5, 6]", "7", "8", "8", "9.9", "$[17]$"], [9, 5, 6, 7, 8, 17])
        self.assertEqual(result.injected, 4)
        self.assertEqual(result.dropped, 2)
        self.assertNotIn("#ref-8", html)
        self.assertNotIn("#ref-17", html)
        self.assertIn('[<a href="#ref-5">5</a>, <a href="#ref-6">6</a>]', html)
        self.assertEqual(len(_link_issues(html)), 4)
        self.assertEqual(_link_issues(html + "".join(f'<a id="{x}"></a>' for x in result.anchors)), [])

    def test_raw_table_jumps_survive_whole_paragraph_replacement(self):
        from renderer import _render_body
        html = '<table><tr><td><a href="#ref-307">307</a></td></tr></table>'
        blocks = [ProcessedBlock("table", content=html), ProcessedBlock("reference", content=REFERENCE)]
        document = _render_body(blocks, None, None, link_anchors={"ref-307"})
        self.assertIn('<a href="#table-ref-307">', document)
        self.assertIn('<a id="ref-307"></a>[307]', document)
        translated = document.replace('<a id="ref-307"></a>'+REFERENCE, "译文")
        self.assertEqual(_link_issues(translated), [])
        self.assertEqual(len(_link_issues(translated.replace('id="table-ref-307"', 'id="other"'))), 1)

    def test_original_uncertain_or_non_reference_column(self):
        for kwargs in [dict(reverse=True), dict(mode="page"), dict(head="Dose")]:
            html, result = self.bind(["[3]", "[5]", "[6]"], [3, 5, 6], **kwargs)
            self.assertNotIn("href=", html)
            self.assertEqual(result.injected, 0)

    def test_rowspan_prevents_next_rows_numbers_from_becoming_citations(self):
        body = ('<table><tr><th colspan="2">Measurement</th><th>References</th></tr>'
                '<tr><td colspan="2">Na</td><td rowspan="2">12</td></tr>'
                '<tr><td>Na</td><td>79</td></tr></table>')
        self.assertEqual([v[3] for v in _column(body)], ["12"])


if __name__ == "__main__":
    unittest.main()
