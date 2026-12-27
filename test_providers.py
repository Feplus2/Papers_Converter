"""只在 provider 边界使用假响应，不需要 Token 或网络。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import llm_thinking
from stage1_layout import clean_text
from stage1_paddleocr import PaddleOcrProvider


class TestLayout(unittest.TestCase):
    def test_tex_commands_survive_literal_newline_cleaning(self):
        tex = r"$\nu \neq \nabla \notin N$"
        self.assertEqual(clean_text(tex + r"\n 42"), tex + "  42")

    def test_image_bbox_is_not_a_substring(self):
        page = {
            "markdown": {"images": {
                "imgs/img_in_chart_box_1_2_3_90.jpg": "long",
                "imgs/img_in_chart_box_1_2_3_9.jpg": "right",
            }},
            "prunedResult": {"parsing_res_list": [
                {"block_label": "chart", "block_bbox": [1, 2, 3, 9]},
                {"block_label": "chart", "block_bbox": [1, 2]},
            ]},
        }
        with patch("stage1_layout.download_image", return_value="right.jpg") as download:
            blocks = PaddleOcrProvider()._convert_page(page, 0, Path("."))
        download.assert_called_once()
        self.assertEqual(download.call_args.args[0], "right")
        self.assertEqual(blocks[0]["img_path"], "right.jpg")

    def test_download_failure_is_reported_as_http_error(self):
        job, poll, result = Mock(), Mock(), Mock()
        job.status_code = 200
        job.json.return_value = {"data": {"jobId": "fake"}}
        poll.json.return_value = {"data": {"state": "done", "resultUrl": {"jsonUrl": "result"}}}
        result.raise_for_status.side_effect = RuntimeError("HTTP 403")
        with tempfile.TemporaryDirectory() as td, patch("config.PADDLEOCR_TOKEN", "test"), \
                patch("stage1_paddleocr.requests.post", return_value=job), \
                patch("stage1_paddleocr.requests.get", side_effect=[poll, result]):
            src = Path(td) / "paper.pdf"
            src.write_bytes(b"test")
            with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
                PaddleOcrProvider().parse(str(src), td)


class TestLlmOptions(unittest.TestCase):
    def test_effort_rejected_then_cached(self):
        class BadRequest(Exception):
            status_code = 400

        client = Mock()
        create = client.chat.completions.create
        create.side_effect = [BadRequest("unsupported thinking"),
                              BadRequest("unsupported reasoning_effort"), "first", "second"]
        with patch.object(llm_thinking, "_mode", "disabled"):
            self.assertEqual(llm_thinking.chat_create(client), "first")
            self.assertEqual(llm_thinking.chat_create(client), "second")
        self.assertEqual([c.kwargs.get("extra_body") for c in create.call_args_list], [
            {"thinking": {"type": "disabled"}}, {"reasoning_effort": "low"}, None, None])
