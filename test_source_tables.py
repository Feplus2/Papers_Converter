"""表图与单元格图应共存。测试只使用本地构造的页，不请求引擎。"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz

import config
from content_processor import process_content
from pipeline import convert_single
from qc_paper import _missing_images
from renderer import render_paper

TEXT = "<table><tr><th>Salt</th><th>Value</th></tr><tr><td>NaDFOB</td><td>7.74</td></tr></table>"
SECOND = TEXT.replace("NaDFOB", "NaClO4").replace("7.74", "6.40")


def frame(p=0, body=TEXT, caption="Table 1. Measurements"):
    return {"type": "table", "page_idx": p, "table_body": body, "bbox": [100, 200, 890, 490],
            "table_caption": [caption] if caption else [], "img_path": ""}


class TableProofTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.src = self.root / "raw"
        (self.src / "images").mkdir(parents=True)
        self.pdf = self.src / "input.pdf"
        self.body = [{"type": "text", "page_idx": 0, "text_level": 1, "text": "Introduction"},
                     {"type": "text", "page_idx": 0, "text": "This is the text before the first table."}]

    def pages(self, headings):
        with fitz.open() as doc:
            for idx, label in enumerate(headings):
                pg = doc.new_page(width=400, height=500)
                pg.insert_text((44, 68), label)
                pg.insert_text((44, 85), "Detailed measurements for these two samples")
                pg.insert_text((44, 120), "Salt                            Value")
                pg.insert_text((44, 141), "NaDFOB                      7.74")
                pg.insert_text((44, 165), "NaClO4                       6.40")
                pg.insert_text((44, 252), "a Data obtained at room temperature.")
                pg.insert_text((44, 306), "Table 2. Some different values")
            doc.save(self.pdf)

    def convert(self, rows, space="mineru"):
        path = self.src / "input_content_list.json"
        raw = json.dumps(self.body + rows)
        path.write_text(raw, "utf-8")
        out = convert_single(self.src, self.root / "out", offline=True, coord_space=space,
                             zotero_key="SAMPLE00")
        self.assertEqual(path.read_text("utf-8"), raw)
        self.assertIsNotNone(out)
        self.md = out.read_text("utf-8")
        self.paper = out.parent
        self.audit = json.loads(out.with_name("conversion-audit.json").read_bytes())

    def test_merged_pages_original_and_cell_images_do_not_collide(self):
        self.pages(["Table 1. Measurements", "Table 1 (continued)"])
        (self.src / "images/cell.png").write_bytes(b"original")
        body = TEXT.replace("NaDFOB", 'NaDFOB<img src="images/cell.png"/>')
        self.convert([frame(body=body), frame(1, SECOND, "Table 1 (continued)")])
        self.assertEqual(self.md.count("<details>"), 1)
        self.assertEqual(self.md.count('src="images/table-source-'), 2)
        self.assertIn("</details>\n\nTable 1. Measurements\n\n<table>", self.md)
        self.assertIn("images/table-cell-1.png", self.md)
        self.assertEqual(self.md.count("<th>Salt"), 1)
        self.assertIn("NaClO4", self.md)
        self.assertEqual(_missing_images(self.md, self.paper), [])
        self.assertEqual(self.audit["source"]["sha256"], hashlib.sha256(self.pdf.read_bytes()).hexdigest())
        a, b = self.audit["tables"][0]["parts"]
        self.assertEqual([a["page"], b["page"]], [1, 2])
        self.assertEqual([a["rows"], b["rows"]], [[1, 2], [3, 3]])
        self.assertLess(a["clip"][1], 60)
        self.assertGreater(a["clip"][3], 252)
        self.assertLess(a["clip"][3], 292)
        self.assertEqual(fitz.Pixmap(self.paper / a["image"]).width, a["width"])
        self.assertEqual((self.paper / "images/table-cell-1.png").read_bytes(), b"original")

    def test_premerged_frames_require_evidence_and_do_not_consume_neighbour(self):
        self.pages(["Table 1", "Table 1 (continued)", "Table 2 (continued)"])
        body = TEXT.replace("</table>", "<tr><td>NaClO4</td><td>6.40</td></tr></table>")
        self.convert([frame(body=body), frame(1, "", ""), frame(2, "", "")])
        self.assertEqual(self.md.count('src="images/table-source-'), 2)
        a, b = self.audit["tables"][0]["parts"]
        self.assertEqual(b["page"], 2)
        self.assertEqual(b["relation"], "premerged")
        self.assertNotIn("rows", a)
        self.assertIn("table.unconfirmed_continuation", str(self.audit["review"]))

    def test_unknown_coordinates_and_missing_pdf_never_claim_verified_crop(self):
        self.convert([frame()])
        self.assertNotIn("<details>", self.md)
        self.assertIn("table.no_source", str(self.audit["review"]))
        self.assertEqual(self.audit["tables"][0]["parts"], [])
        self.assertEqual(self.audit["tables"][0]["origins"][0]["block"], 2)
        self.pages(["Table 1"])
        self.convert([frame()], "unknown")
        self.assertIn("核对原页", self.md)
        self.assertNotIn("核对原表", self.md)
        self.assertEqual(self.audit["tables"][0]["parts"][0]["mode"], "page")
        self.assertEqual(_missing_images(self.md, self.paper), [])

    def test_table_proof_precedes_anchor_and_can_be_disabled(self):
        self.pages(["Table 1"])
        b = process_content(self.body + [frame()])
        out = render_paper(b, {"title": "Test"}, self.root, "test", self.pdf,
                           link_anchors={"tab-1"}, coord_space="mineru")
        self.assertIn('</details>\n\n<a id="tab-1"></a>\nTable 1.', out.read_text("utf-8"))
        with patch.object(config, "TABLE_SOURCES", False):
            self.convert([frame()])
            self.assertNotIn("<details>", self.md)
            self.assertIn(TEXT, self.md)

    def test_invalid_box_and_page_do_not_abort_or_emit_broken_path(self):
        self.pages(["Table 1"])
        self.convert([dict(frame(), bbox=[40, 80, 10, 100]), frame(5, SECOND, "Table 5")])
        self.assertIn("核对原页", self.md)
        self.assertNotIn("第 6 页", self.md)
        self.assertTrue(self.audit["review"])
        self.assertEqual(_missing_images(self.md, self.paper), [])

    def test_numeric_line_breaks_are_flagged_without_editing_data(self):
        from table_sources import _Line, _numeric_review
        lines = [_Line(x, y, 10, text, text) for x, y, text in [
            (10, 10, "144.1"), (10, 20, "154"), (100, 10, "0.928"), (100, 20, "0.711"),
            (165, 10, "2.11,"), (165, 20, "3.33")]]
        html = ("<table><tr><td>144.1154</td><td>0.9280.711</td>"
                "<td>2.11,3.33</td><td>144.1 154</td></tr></table>")
        audit = {"review": []}
        self.assertEqual(_numeric_review(html, [(1, lines)], 1, audit), 2)
        self.assertEqual(audit["review"][0]["aligned_columns"], [2])
        self.assertEqual(audit["review"][0]["lines"], ["144.1", "154"])
        self.assertEqual(_numeric_review(html, [(1, lines), (2, lines)], 1, audit), 0)

    def test_two_unverified_boxes_and_cell_with_reserved_name(self):
        self.pages(["Table 1"])
        name = "table-source-01-p001-01.png"
        (self.src / "images" / name).write_bytes(b"cell")
        body = TEXT.replace("NaDFOB", f'NaDFOB<img src="images/{name}"/>')
        self.convert([frame(body=body), frame(0, SECOND, "Table 2")], "unknown")
        self.assertEqual(self.md.count('src="images/pdf-' + name + '"'), 2)
        self.assertEqual((self.paper / "images/table-cell-1.png").read_bytes(), b"cell")

    def test_cache_stamp_checks_both_pdf_and_engine_result(self):
        from conversion_audit import new_audit, write_cache_origin
        self.pages(["Table 1"])
        path = self.src / "input_content_list.json"
        path.write_text("[]", "utf-8")
        write_cache_origin(self.src, self.pdf, path, "mineru", "vlm", True)
        audit, space = new_audit(self.pdf, path, "paddleocr")
        self.assertEqual((space, audit["source"]["coordinate_source"]), ("mineru", "cache"))
        path.write_text("[{}]", "utf-8")
        with self.assertRaisesRegex(ValueError, "摘要"):
            new_audit(self.pdf, path, None)
        path.write_text("[]", "utf-8")
        self.pdf.write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "摘要"):
            new_audit(self.pdf, path, None)

    def test_paddle_and_sideways_table(self):
        with fitz.open() as pdf:
            pg = pdf.new_page(width=400, height=500)
            for i, line in enumerate(["Table 1. Measurements", "Salt       Value", "NaDFOB   7.74"]):
                pg.insert_text((80+25*i, 440), line, rotate=90)
            pdf.save(self.pdf)
        self.convert([dict(frame(), bbox=[150, 100, 320, 900])], "paddleocr")
        part = self.audit["tables"][0]["parts"][0]
        self.assertEqual(part["rotation"], 90)
        self.assertGreater(part["width"], part["height"])

    def test_roman_number_wide_caption(self):
        with fitz.open() as doc:
            pg = doc.new_page(width=400, height=500)
            pg.insert_text((18, 87), "TABLE II. Measured potential of the sample.")
            pg.insert_text((82, 125), "Salt             Value")
            pg.insert_text((82, 165), "NaDFOB      7.74")
            doc.save(self.pdf)
        self.convert([dict(frame(caption="TABLE II. Measurements"), bbox=[180, 200, 730, 490])])
        part = self.audit["tables"][0]["parts"][0]
        self.assertEqual(part["label"], "II")
        self.assertLess(part["clip"][0], 18)
        self.assertLess(part["clip"][1], 76)

    def test_different_number_even_when_marked_continued(self):
        b = process_content(self.body + [frame(), frame(1, SECOND, "Table 2 (continued)")])
        self.assertEqual(sum(x.kind == "table" for x in b), 2)

    def test_same_page_panels_share_preview_including_verified_note(self):
        note = "Letters denote the conditions in Figure 2."
        with fitz.open() as doc:
            pg = doc.new_page(width=400, height=500)
            pg.insert_text((44, 94), "Table 1. Measurements")
            for y, salt in ((115, "NaDFOB"), (204, "NaClO4")):
                for x, title in zip((44, 150, 250), ("Salt", "Value", "Phase")):
                    pg.insert_text((x, y), title)
                pg.insert_text((44, y+28), salt)
            pg.insert_text((44, 294), "a " + note)
            doc.save(self.pdf)
        panel = TEXT.replace("</th></tr>", "</th><th>Phase</th></tr>")
        first = dict(frame(body=panel), bbox=[100, 200, 890, 370])
        second = dict(frame(0, panel.replace("NaDFOB", "NaClO4"), "$^{a}$ " + note),
                      bbox=[100, 378, 890, 540])
        self.convert([first, second])
        a, b = [t["parts"][0] for t in self.audit["tables"]]
        self.assertEqual(a["image"], b["image"])
        self.assertEqual(a["context_tables"], [1, 2])
        self.assertEqual(a["clip"], b["clip"])
        self.assertNotEqual(a["body"], b["body"])
        self.assertGreater(a["clip"][3], 294)
        self.assertEqual(self.md.count("<table>"), 2)
        self.assertEqual(self.md.count(a["image"]), 2)
        self.convert([first, dict(second, table_caption=["Table 2. Independent panel"])])
        a, b = [t["parts"][0] for t in self.audit["tables"]]
        self.assertNotEqual(a["image"], b["image"])
        self.assertNotIn("context_tables", a)

    def test_printed_table_image_reserves_its_own_number(self):
        caption = "Table 10 Characteristics of the three methods"
        with fitz.open() as doc:
            pg = doc.new_page(width=400, height=500)
            pg.insert_text((44, 177), caption)
            pg.insert_text((44, 225), "Advantages             Conditions")
            pg.get_pixmap().save(self.src / "images" / "pic.png")
            doc.save(self.pdf)
        image = dict(type="image", page_idx=0, bbox=[100, 370, 890, 550],
                     image_caption=[caption], img_path="images/pic.png")
        self.convert([{"type": "text", "page_idx": 0, "text": "Data are given in Table 10."},
                      dict(frame(caption=""), bbox=[100, 75, 890, 160]), image])
        self.assertIn("![Table 10](images/table1.png)", self.md)
        self.assertNotIn("\nTable 10\n", self.md)
        self.assertIn("table.image_caption", str(self.audit["changes"]))
        self.convert([dict(image, image_caption=[caption.replace("10", "11")])])
        self.assertNotIn("table.image_caption", str(self.audit["changes"]))
        self.assertNotIn("![Table 11]", self.md)

    def test_same_page_new_table_after_continuation_is_not_swallowed(self):
        b = process_content(self.body + [frame(), frame(1, SECOND, "Table 1 (continued)"),
                                         frame(1, TEXT, "")])
        self.assertEqual(sum(x.kind == "table" for x in b), 2)

    def test_table_math_narrow_fix_and_residual_checks(self):
        from table_sources import check_table_math, safe_math
        original = (r"<table><tr><td>Pt $&Fe_3O_4@PP$</td>"
                    r"<td>$Ni_{0.23}^{\square}_{0.08}Mn_{0.69}$</td></tr></table>")
        self.assertEqual(len(check_table_math(original)), 2)
        clean = safe_math(original)
        self.assertIn(r"$\&Fe_3O_4@PP$", clean)
        self.assertIn(r"Ni_{0.23}\square_{0.08}Mn_{0.69}", clean)
        self.assertEqual(check_table_math(clean), [])
        self.assertEqual(safe_math(clean), clean)
        invalid = r"<table><tr><td>$a_{x}_2$</td><td>$x_{1$</td></tr></table>"
        self.assertEqual(safe_math(invalid), invalid)
        self.assertEqual(len(check_table_math(invalid)), 2)
        self.assertEqual(check_table_math(r"<table><tr><td>$x_i^2 + y_j$</td></tr></table>"), [])
        self.assertEqual(check_table_math(r"<table><tr><td>$\begin{array}{ll}A & B\end{array}$</td></tr></table>"), [])


if __name__ == "__main__":
    unittest.main()
