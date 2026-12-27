"""用本地小 PDF 和可控的 provider 复现重试、缓存与输出故障。"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import fitz
import yaml

import config
import ocr_provider
import pipeline
from paper_output import dedup_slug, publish
from slug import generate_slug


def _blocks(attempt, issue):
    mention = f"Fig. {attempt}" if issue else "the experiments"
    return [
        dict(type="text", text=f"Version {attempt} published paper", page_idx=0, text_level=1),
        dict(type="text", text=(
            "An opening paragraph about water properties and materials synthesis. "
            f"We compare the results in {mention} with calorimetry and analytical methods. "
            f"The chosen method is documented under trial-{attempt}."), page_idx=0),
    ]


class _Provider:
    name = "mock"

    def __init__(self, *plans):
        self.plans = plans
        self.calls = []

    def parse(self, pdf_path, work_dir, **opts):
        self.calls.append(opts)
        n = len(self.calls)
        root = Path(work_dir)
        path = root / (Path(pdf_path).stem + "_content_list.json")
        plan = self.plans[n - 1]
        path.write_text("[]", encoding="utf-8")
        if plan == "error":
            raise RuntimeError("job lost")
        if plan == "empty":
            return
        if plan == "loop":
            rows = [dict(type="text", text="fire " * 100, page_idx=0)]
        else:
            rows = _blocks(n, plan == "gap")
        path.write_text(json.dumps(rows), encoding="utf-8")


class TestPipeline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pdf = self.root / "sample.pdf"
        self.out = self.root / "output"
        with fitz.open() as doc:
            doc.new_page()
            doc.save(self.pdf)
        cfg = patch.multiple(config, MINERU_TOKEN="", PADDLEOCR_TOKEN="", STRUCTURE_LLM=False)
        cfg.start()
        self.addCleanup(cfg.stop)

    def run_provider(self, provider, **kwargs):
        buf = io.StringIO()
        with patch.object(ocr_provider, "get_provider", return_value=provider), \
                contextlib.redirect_stdout(buf):
            md = pipeline.convert_pdf(self.pdf, self.out, use_llm=False, headless=True,
                                      provider_name=provider.name, **kwargs)
        events = [json.loads(line) for line in buf.getvalue().splitlines()]
        self.assertEqual(sum(e["type"] == "done" for e in events), 1)
        self.assertTrue(all(e.get("percent", 0) < 100 for e in events[:-1]))
        done = events[-1]
        self.assertEqual(done["type"], "done")
        self.assertEqual(done["percent"], 100)
        self.assertEqual(Path(done["paper_md"]), md.resolve())
        self.assertEqual(Path(done["paper_dir"]), md.parent.resolve())
        self.assertEqual(done["slug"], md.parent.name)
        self.assertEqual(list(self.out.glob("*/paper.md")), [md])
        front = yaml.safe_load(md.read_text("utf-8").split("\n---\n", 1)[0])
        self.assertEqual(done["title"], front["title"])
        cache, _ = pipeline._staging_paths(self.pdf, self.out)
        self.assertEqual(list((self.out / "_staging").iterdir()), [cache])
        raw = next(cache.glob("*_content_list.json")).read_text("utf-8")
        return md, done, raw

    def test_best_result_owns_cache_output_and_done(self):
        provider = _Provider("gap", "gap", "gap")
        md, done, raw = self.run_provider(provider)
        self.assertIn("trial-1", md.read_text("utf-8"))
        self.assertIn("trial-1", raw)
        self.assertEqual(len(done["qc_warnings"]), 1)
        self.assertTrue(done["incomplete"])
        self.assertEqual(len(provider.calls), 3)
        with patch.object(ocr_provider, "get_provider") as create:
            reused = pipeline.convert_pdf(self.pdf, self.out, offline=True)
        create.assert_not_called()
        self.assertEqual(md, reused)

    def test_failed_retry_preserves_first(self):
        for issue in ("empty", "error"):
            with self.subTest(issue=issue):
                md, done, raw = self.run_provider(_Provider("gap", issue))
                self.assertIn("trial-1", md.read_text("utf-8"))
                self.assertIn("trial-1", raw)
                self.assertTrue(done["incomplete"])

    def test_second_clean_only_publishes_winner(self):
        md, done, raw = self.run_provider(_Provider("gap", "clean"))
        self.assertIn("trial-2", md.read_text("utf-8"))
        self.assertIn("trial-2", raw)
        self.assertNotIn("incomplete", done)

    def test_degenerate_retry_does_not_displace_readable_result(self):
        md, done, raw = self.run_provider(_Provider("gap", "loop", "loop"))
        self.assertIn("trial-1", md.read_text("utf-8"))
        self.assertNotIn("degenerate", done)
        self.assertIn("trial-1", raw)

    def test_cache_only_never_calls_provider(self):
        provider = _Provider()
        with patch.object(ocr_provider, "get_provider") as create:
            self.assertIsNone(pipeline.convert_pdf(self.pdf, self.out, skip_mineru=True))
            create.assert_not_called()
        cache, _ = pipeline._staging_paths(self.pdf, self.out)
        cache.mkdir(parents=True)
        _Provider("gap").parse(self.pdf, cache)
        _, done, _ = self.run_provider(provider, skip_mineru=True)
        self.assertTrue(done["incomplete"])
        self.assertEqual(provider.calls, [])

    def test_failed_first_pass_keeps_existing_cache(self):
        cache, _ = pipeline._staging_paths(self.pdf, self.out)
        cache.mkdir(parents=True)
        _Provider("clean").parse(self.pdf, cache)
        path = next(cache.glob("*_content_list.json"))
        before = path.read_bytes()
        with patch.object(ocr_provider, "get_provider", return_value=_Provider("error")):
            with self.assertRaisesRegex(RuntimeError, "job lost"):
                pipeline.convert_pdf(self.pdf, self.out, use_llm=False)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(list(self.out.glob("*/paper.md")))

    def test_offline_xml_and_pdf_do_not_use_network(self):
        xml = self.root / "local.xml"
        xml.write_text("""<article><front><article-meta>
            <article-id pub-id-type="doi">10.1234/example</article-id>
            <title-group><article-title>Local synthetic sample</article-title></title-group>
            </article-meta></front><body><p>Local document.</p><fig><label>Fig. 1</label>
            <caption><p>Caption</p></caption><graphic href="MediaObjects/test.jpg"/>
            </fig></body></article>""", encoding="utf-8")
        with patch("stage1_xml._fetch_sn_media") as media, \
                patch("metadata._crossref_fallback") as crossref, \
                patch("metadata._llm_extract") as llm, \
                patch("structure_llm.llm_cover_review") as review, \
                patch.multiple(config, DEEPSEEK_API_KEY="stub", STRUCTURE_LLM=True):
            path = pipeline.convert_xml(xml, self.out, offline=True)
        for mocked in (media, crossref, llm, review):
            mocked.assert_not_called()
        self.assertIn("Caption", path.read_text("utf-8"))

    def test_cli_invalid_input_emits_one_error(self):
        file = self.root / "unrelated.txt"
        file.write_text("not a PDF", encoding="utf-8")
        for path in (file, self.pdf, self.root / "missing.xml"):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), patch.object(ocr_provider, "get_provider") as get:
                rc = pipeline.main([str(path), "--headless", "--offline", "-o", str(self.out)])
            self.assertNotEqual(rc, 0)
            self.assertEqual([json.loads(s)["type"] for s in buf.getvalue().splitlines()
                              if json.loads(s)["type"] != "start"], ["error"])
            get.assert_not_called()

    def test_batch_flags_and_error_status(self):
        cache = self.root / "cache"
        paper = cache / "key"
        paper.mkdir(parents=True)
        (paper / "test.pdf").write_bytes(self.pdf.read_bytes())
        with patch.object(config, "PARSED_DIR", cache), patch.object(config, "PDF_LINKS", False):
            with patch.object(pipeline, "convert_pdf", return_value=Path("paper.md")) as convert:
                self.assertEqual(pipeline.main(["--all", "--reparse", "--model", "pipeline"]), 0)
                self.assertEqual(convert.call_args.kwargs["provider_opts"], {"model": "pipeline"})
            (paper / "test_content_list.json").write_text("{", encoding="utf-8")
            self.assertEqual(pipeline.main(["--all", "--offline", "-o", str(self.out)]), 1)
            _Provider("clean").parse("test.pdf", paper)
            with patch.object(pipeline, "convert_single", return_value=Path("paper.md")) as cached:
                self.assertEqual(pipeline.main(["--all", "--offline", "--provider", "mineru"]), 0)
                self.assertEqual(cached.call_args.kwargs["coord_space"], "mineru")
            with patch("link_extractor.collect_paper_links") as links:
                self.assertEqual(pipeline.main(["--all", "--offline", "-o", str(self.out)]), 0)
                links.assert_not_called()
            with patch.object(config, "MAX_PAPER_PAGES", 2), \
                    patch.object(ocr_provider, "count_pages", return_value=563):
                with self.assertRaises(pipeline.PaperPageLimitError):
                    pipeline.convert_single(paper, self.out, offline=True)

    def test_no_repeated_pipeline_fallback(self):
        with patch.multiple(config, MINERU_TOKEN="fake", MINERU_MODEL="pipeline"):
            self.assertEqual(pipeline._fallback_candidates(
                type("MinerU", (), {"name": "mineru"})(), None), [])

    def test_degenerate_and_incomplete_share_retry_budget(self):
        provider = _Provider("loop", "loop", "loop", "gap", "gap", "gap", "gap")
        provider.name = "mineru"
        with patch.multiple(config, MINERU_TOKEN="fake", MINERU_MODEL="vlm"):
            md, done, raw = self.run_provider(provider)
        self.assertEqual([call.get("model") or "vlm" for call in provider.calls],
                         ["vlm", "vlm", "vlm", "pipeline"])
        self.assertIn("trial-4", raw)
        self.assertIn("trial-4", md.read_text("utf-8"))
        self.assertTrue(done["incomplete"])

    def test_incomplete_after_one_loop_uses_last_retry(self):
        provider = _Provider("loop", "gap", "clean")
        md, done, raw = self.run_provider(provider)
        self.assertEqual(len(provider.calls), 3)
        self.assertIn("trial-3", raw)
        self.assertNotIn("incomplete", done)


class TestOutput(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.old, self.new = self.root / "old", self.root / "new"
        for d in (self.old, self.new):
            (d / "images").mkdir(parents=True)
            (d / "images" / "sample.png").write_bytes(d.name.encode())
            (d / "paper.md").write_text(d.name, encoding="utf-8")
        (self.old / "notes.txt").write_bytes(b"keep")
        (self.old / "references.json").write_bytes(b"old")

    def test_stale_references_removed_extra_files_kept(self):
        (self.old / "source.pdf").write_bytes(b"source")
        publish(self.new, self.old)
        self.assertEqual((self.old / "images/sample.png").read_bytes(), b"new")
        self.assertEqual((self.old / "paper.md").read_bytes(), b"new")
        self.assertFalse((self.old / "references.json").exists())
        self.assertEqual((self.old / "notes.txt").read_bytes(), b"keep")
        self.assertEqual((self.old / "source.pdf").read_bytes(), b"source")

    def test_only_managed_markdown_changes_in_cache(self):
        for folder in self.old, self.new:
            (folder / f"{folder.name}_content_list.json").write_bytes(b"[]")
            (folder / f"{folder.name}.md").write_bytes(b"cache")
        (self.old / "notes.md").write_bytes(b"notes")
        pipeline._save_cache(self.new, self.old)
        self.assertEqual((self.old / "notes.md").read_bytes(), b"notes")
        self.assertEqual((self.old / "paper.md").read_bytes(), b"old")
        self.assertFalse((self.old / "old.md").exists())
        self.assertFalse((self.old / "old_content_list.json").exists())
        self.assertEqual((self.old / "new.md").read_bytes(), b"cache")
        self.assertTrue((self.old / "new_content_list.json").is_file())

    def test_brief_windows_directory_lock_on_first_publication(self):
        rename = Path.rename
        dest = self.root / "new-article"
        tries = []

        def locked(path, target):
            tries.append((path, target))
            if len(tries) < 3:
                exc = PermissionError("busy")
                exc.winerror = 5
                raise exc
            return rename(path, target)

        with patch.object(Path, "rename", locked), patch("paper_output.time.sleep") as delay:
            publish(self.new, dest)
        self.assertEqual(tries, [(self.new, dest)] * 3)
        self.assertEqual(delay.call_count, 2)
        self.assertEqual((dest / "paper.md").read_bytes(), b"new")

    def test_locked_output_rolls_back(self):
        rename = Path.rename

        def locked(path, dest):
            if path == self.new / "paper.md":
                exc = PermissionError("busy")
                exc.winerror = 32
                raise exc
            return rename(path, dest)

        with patch.object(Path, "rename", locked), patch("paper_output.time.sleep") as delay, \
                self.assertRaises(PermissionError):
            publish(self.new, self.old)
        self.assertEqual(delay.call_count, 4)
        self.assertEqual((self.old / "images/sample.png").read_bytes(), b"old")
        self.assertEqual((self.old / "paper.md").read_bytes(), b"old")
        self.assertEqual((self.old / "references.json").read_bytes(), b"old")
        self.assertEqual((self.old / "notes.txt").read_bytes(), b"keep")
        self.assertFalse(list(self.old.glob(".prev-*")))

    def test_slug_ownership_and_reserved_names(self):
        for key in (".", "..", "CON.txt", "_staging", "nul", "prn.", "LPT1", "../../"):
            slug = generate_slug({"citekey": key, "title": "Materials"})
            self.assertEqual(slug, "materials")
        meta = {"zotero_key": "KEY"}
        self.assertEqual(dedup_slug("old", meta, self.root), "old-key")
        second = self.root / "old-key"
        second.mkdir()
        md = second / "paper.md"
        md.write_text("---\ntitle: Other\n---\nzotero_key: KEY\n", encoding="utf-8")
        self.assertEqual(dedup_slug("old", meta, self.root), "old-key-2")
        md.write_text("---\nzotero_key: KEY\n---\ntext", encoding="utf-8")
        self.assertEqual(dedup_slug("old", meta, self.root), "old-key")
