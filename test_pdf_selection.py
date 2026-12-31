"""PDF 图题和最终稿补全的离线契约。所有解析候选和模型回复均为本地合成。"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz

import config
import content_processor as cp
import ocr_provider
import pipeline
import reference_parser as rp
from conversion_audit import digest
from test_pipeline import _Provider


class CompactFigureNote(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "a.png").write_bytes(b"image fixture")

    def build(self, *blocks, xml=False):
        audit = {"changes": [], "review": []}
        ir = cp._build_ir(list(blocks), str(self.root), xml=xml, audit=audit)
        cp._assign_figure_numbers(ir)
        return [b for b in ir if b.kind != "page_anchor"], audit["changes"]

    def test_chart_continuation_and_subsequent_group(self):
        chart = dict(type="chart", img_path="images/a.png",
                     chart_footnote=["Fig. 2 |Outcomes of experimental"],
                     chart_caption=["measurements in the laboratory."])
        following = dict(type="image", img_path="images/b.png",
                         image_caption=["Fig. 3 | Next group."])
        ir, changes = self.build(chart, following)
        self.assertEqual([b.img_new_name for b in ir], ["fig2.png", "fig3.png"])
        self.assertEqual(ir[0].content, "Figure 2: Outcomes of experimental measurements in the laboratory.")
        self.assertEqual([c["number"] for c in changes], ["2"])

    def test_two_media_note_lines_and_decimal_number(self):
        image = dict(type="image", img_path="images/a.png",
                     image_footnote=["Fig. 5.1|Diversity of sample", "materials (a, b)."])
        ir, changes = self.build(image)
        self.assertEqual(ir[0].content, "Figure 5.1: Diversity of sample materials (a, b).")
        self.assertEqual(ir[0].img_new_name, "fig5-1.png")
        self.assertEqual(len(changes), 1)

    def test_ambiguous_inputs_do_not_promote_notes(self):
        image = dict(type="image", img_path="images/a.png",
                     image_footnote=["Fig. 1|Conventional sample preparation."])
        for patch_fields in (
            {"img_path": ""}, {"img_path": "images/missing.png"},
            {"image_caption": ["Fig. 3 | Other description."]},
            {"image_caption": ["Extended Data Fig. 1 | Other measurement."]},
            {"image_caption": ["An unrelated sentence."]},
            {"image_footnote": [*image["image_footnote"], "Fig. 4: Conflicting label."]},
            {"image_footnote": ["Fig. 1|Conventional samples. Fig. 2|Conflicting label."]},
            {"image_footnote": ["Fig. 2|A| denotes the norm."]},
            {"image_footnote": ["Fig. 2|Value| is a norm."]},
            {"image_footnote": ["Figure 2 shows the sample."]},
            {"image_footnote": ["Fig. 3|shows the sample."]},
            {"image_footnote": ["Fig. 3|X"]},
        ):
            with self.subTest(fields=patch_fields):
                item = {**image, **patch_fields}
                ir, changes = self.build(item)
                self.assertFalse(changes)
                self.assertIn(item["image_footnote"][0], [b.content for b in ir if b.kind == "media_note"])
        duplicate = dict(type="chart", img_path="images/b.png", chart_caption=["Fig. 1 | Other group."])
        self.assertFalse(self.build(image, duplicate)[1])
        self.assertFalse(self.build(image, xml=True)[1])
        self.assertIsNone(cp._FIG_CAP_START_RE.match(image["image_footnote"][0]))
        text, changes = self.build(dict(type="text", text=image["image_footnote"][0]))
        self.assertFalse(changes)
        self.assertEqual(text[0].kind, "paragraph")


class RefProvider(_Provider):
    def parse(self, pdf_path, work_dir, **opts):
        super().parse(pdf_path, work_dir, **opts)
        path = next(Path(work_dir).glob("*_content_list.json"))
        rows = json.loads(path.read_bytes())
        n = len(self.calls)
        rows.extend([
            dict(type="text", text="References", text_level=1, page_idx=0),
            dict(type="text", text=f"[1] A. Example, Sample paper version-{n}. Test Journal 2020.", page_idx=0),
            dict(type="text", text="[2] B. Researcher, Repeated study. Test Journal 2021. 10.1234/test", page_idx=0),
        ])
        path.write_text(json.dumps(rows), "utf-8")


class WinnerOnly(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pdf = self.root / "sample.pdf"
        self.out = self.root / "out"
        with fitz.open() as doc:
            doc.new_page()
            doc.save(self.pdf)
        ctx = contextlib.ExitStack()
        self.addCleanup(ctx.close)
        ctx.enter_context(patch.multiple(config, MINERU_TOKEN="", PADDLEOCR_TOKEN="",
                                        DEEPSEEK_API_KEY="mock", STRUCTURE_LLM=False, REFS_JSON=True))
        ctx.enter_context(patch.object(pipeline, "extract_metadata", return_value={"title": "Test selection"}))
        self.llm = ctx.enter_context(patch.object(rp, "_llm_extract", return_value=[
            {"n": 1, "title": "Independent study of oxide films"},
            {"n": 2, "doi": "10.1234/wrong"}]))

    def run_pdf(self, *plans, headless=True, **opts):
        self.provider = RefProvider(*plans)
        buf = io.StringIO()
        with patch.object(ocr_provider, "get_provider", return_value=self.provider), \
                contextlib.redirect_stdout(buf):
            md = pipeline.convert_pdf(self.pdf, self.out, headless=headless, provider_name="mock", **opts)
        if headless:
            events = [json.loads(l) for l in buf.getvalue().splitlines()]
            self.assertEqual(sum(e["type"] == "done" for e in events), 1)
            self.assertEqual(events[-1]["paper_md"], str(md.resolve()))
            self.assertTrue(all(e["percent"] < 100 for e in events[:-1] if "percent" in e))
        audit = json.loads(md.with_name("conversion-audit.json").read_bytes())
        self.assertEqual(audit["markdown_sha256"], digest(md))
        self.assertIn('<a id="ref-1"></a>', md.read_text("utf-8"))
        return md

    def test_second_candidate_wins_without_enriching_first(self):
        md = self.run_pdf("gap", "clean")
        self.assertEqual(len(self.provider.calls), 2)
        self.llm.assert_called_once()
        self.assertIn("version-2", self.llm.call_args.args[0][0]["raw"])
        doc = json.loads(md.with_name("references.json").read_bytes())
        self.assertEqual((doc["count"], doc["source"]), (2, "llm"))
        first, second = doc["references"]
        self.assertIn("version-2", first["raw"])
        self.assertEqual(first["year"], 2020)
        self.assertEqual(first["title"], "Independent study of oxide films")
        self.assertEqual(second["doi"], "10.1234/test")

    def test_best_of_three_is_first_and_offline_never_calls_model(self):
        md = self.run_pdf("gap", "gap", "gap")
        self.assertEqual(len(self.provider.calls), 3)
        self.llm.assert_called_once()
        self.assertIn("version-1", self.llm.call_args.args[0][0]["raw"])
        self.llm.reset_mock()
        self.assertEqual(md, self.run_pdf(offline=True))
        self.llm.assert_not_called()
        self.assertEqual(self.provider.calls, [])

    def test_no_llm_or_no_references_output(self):
        md = self.run_pdf("clean", use_llm=False)
        self.llm.assert_not_called()
        self.assertEqual(json.loads(md.with_name("references.json").read_bytes())["source"], "rule")
        with patch.object(config, "REFS_JSON", False):
            md = self.run_pdf("clean")
            self.llm.assert_not_called()
            self.assertFalse(md.with_name("references.json").exists())

    def test_non_headless_or_reused_cache_can_enrich(self):
        self.run_pdf("clean", headless=False)
        self.llm.assert_called_once()
        self.llm.reset_mock()
        self.run_pdf(skip_mineru=True)
        self.llm.assert_called_once()
        self.assertFalse(self.provider.calls)

    def test_bad_model_or_enrichment_io_keeps_rule_version(self):
        self.llm.side_effect = RuntimeError("model unavailable")
        md = self.run_pdf("gap", "error")
        path = md.with_name("references.json")
        original = path.read_bytes()
        self.assertEqual(json.loads(original)["source"], "rule")
        self.llm.side_effect = None
        with patch.object(rp, "dump_references", side_effect=OSError("write interrupted")):
            rp.enrich_selected_references(md.parent)
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(path.parent.glob(".refs-*")))
        with patch.object(rp, "build_references", return_value=([{"n": 3, "raw": "wrong"}], "llm")):
            rp.enrich_selected_references(md.parent)
        self.assertEqual(path.read_bytes(), original)

    def test_empty_model_array_preserves_rule_fields(self):
        self.llm.return_value = []
        md = self.run_pdf("clean")
        doc = json.loads(md.with_name("references.json").read_bytes())
        self.assertEqual(doc["source"], "rule")
        self.assertEqual(doc["references"][0]["year"], 2020)


if __name__ == "__main__":
    unittest.main()
