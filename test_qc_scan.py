"""验收脚本只读取指定目录。"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from qc_scan import main, scan_paper


class TestScanner(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.paper = Path(temp.name) / "article"
        self.paper.mkdir()
        self.md = self.paper / "paper.md"
        self.good = (
            "---\ntitle: Sample\ndate: '2020'\nabstract: >-\n  A sample paragraph.\n"
            "container-title: Test journal\n---\n\n# Section\n\n"
            "[1](#ref-1)\n\n# References\n\n<a id=\"ref-1\"></a>[1] Author.\n")
        self.md.write_bytes(self.good.encode())

    def test_clean_or_invalid_yaml(self):
        self.assertEqual(scan_paper(self.paper), [])
        self.md.write_bytes(self.good.replace("title: Sample", "title: [").encode())
        self.assertIn("解析失败", scan_paper(self.paper)[0])

    def test_raw_cr_missing_files_duplicate_ids_and_references(self):
        body = (self.good + '\n<a id="ref-1"></a>\n[See](#fig-8)\n'
                '![Figure 1](images/x.png)\n![Figure 2](images/x.png)\n')
        self.md.write_bytes(body.replace("\n", "\r\n").encode())
        (self.paper / "references.json").write_text(json.dumps({
            "count": 2, "references": [{"n": 2}]}), encoding="utf-8")
        issues = "\n".join(scan_paper(self.paper))
        for item in ("CR", "缺少图片", "共用", "重复锚点", "#fig-8", "count", "缺少正文锚点"):
            self.assertIn(item, issues)

    def test_strict_mode_and_json(self):
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(main([str(self.paper.parent), "--strict", "--json"]), 0)
        self.assertEqual(json.loads(buf.getvalue())["papers"], 1)
        self.md.write_bytes(b"invalid")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main([str(self.paper.parent)]), 0)
            self.assertEqual(main([str(self.paper), "--strict"]), 1)

    def test_review_records_exclude_stale_evidence_and_do_not_fail_strict(self):
        from conversion_audit import AUDIT_FILE, digest
        pdf = self.paper / "source.pdf"
        pdf.write_bytes(b"original")
        data = {"version": 1, "markdown_sha256": digest(self.md),
                "source": {"format": "pdf", "sha256": digest(pdf)},
                "review": [{"code": "paragraph.order", "page": 1}]}
        (self.paper / AUDIT_FILE).write_text(json.dumps(data), "utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as buf:
            self.assertEqual(main([str(self.paper), "--strict", "--json", "--review"]), 0)
        self.assertEqual(json.loads(buf.getvalue())["review"], [dict(data["review"][0], paper="article")])
        pdf.write_bytes(b"incorrect")
        self.assertIn("source.pdf", scan_paper(self.paper)[0])
        self.md.write_bytes((self.good + "Changed").encode())
        rows = []
        self.assertIn("paper.md", scan_paper(self.paper, review=rows)[0])
        self.assertEqual(rows, [])

    def test_reference_gap_and_restarted_numbering(self):
        (self.paper / "references.json").write_text(json.dumps({
            "count": 6, "references": [{"n": n} for n in [1, 2, 4, 5, 6, 1]]}), "utf-8")
        issues = "\n".join(scan_paper(self.paper))
        self.assertIn("编号中断: [3]", issues)
        self.assertIn("编号重复（请核对附录）: [1]", issues)

    def test_xml_captions_without_media_and_valid_html_subscript(self):
        (self.paper / "source.xml").write_text("<article/>", "utf-8")
        body = (self.good + '\n<a id="fig-1"></a>\nFigure 1 First cell.\n'
                '<table><tr><td>CO<sub>2</sub></td></tr></table>\n')
        self.md.write_bytes(body.encode())
        self.assertEqual(scan_paper(self.paper), ["XML 仅保留图注，缺少图版: 1 处"])
        self.md.write_bytes((body + "\nCO<sub>2</sub> [公式 2] eq2.png").encode())
        self.assertIn("残留 sup/sub 标签", scan_paper(self.paper))
        self.assertIn("XML 图像或公式存在文本占位", scan_paper(self.paper))

    def test_table_cell_image_copied_and_checked(self):
        from content_processor import ProcessedBlock
        from renderer import render_paper

        source = self.paper / "cell.png"
        source.write_bytes(b"cell image")
        html = """<table><tr><td><img alt="salt" src="images/cell.png"/></td>
            <td><img src='images/cell.png'/></td></tr></table>"""
        md = render_paper([ProcessedBlock("table", content=html)], {"title": "Test"},
                          self.paper, "out", images_source_dir=self.paper)
        rendered = md.read_text("utf-8")
        self.assertEqual(rendered.count("images/table-cell-1.png"), 2)
        media = md.parent / "images/table-cell-1.png"
        self.assertEqual(media.read_bytes(), source.read_bytes())
        self.assertNotIn("缺少图片", str(scan_paper(md.parent)))
        media.unlink()
        self.assertIn("缺少图片", str(scan_paper(md.parent)))
