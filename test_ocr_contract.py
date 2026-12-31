"""真实 CLI、适配器和本机 SDK，HTTP 发送前截断。合成响应只验证接口形状。"""
import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import patch

import fitz
import httpx
import requests

import config
import pipeline


_TEXT = ("A synthetic materials report for document layout testing. "
         "The sample was measured under ambient conditions using a thin film.")
_PADDLE = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
_GLM = "https://open.bigmodel.cn/api/paas/v4/layout_parsing"
_MINER = "https://mineru.net/api/v4"


class OCRContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.pdf = self.root / "test.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_text((32, 32), _TEXT)
            doc.save(self.pdf)
        self.sent = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.multiple(
            config, MINERU_TOKEN="stub", PADDLEOCR_TOKEN="stub", GLM_OCR_API_KEY="stub",
            MINERU_LANGUAGE="", MINERU_ENABLE_FORMULA=True, MINERU_ENABLE_TABLE=True,
            MINERU_MODEL="vlm", PADDLEOCR_MODEL="PaddleOCR-VL-1.6", OCR_PROVIDER="paddleocr",
            PADDLEOCR_API_URL=_PADDLE, GLM_OCR_BASE_URL="https://open.bigmodel.cn",
            STRUCTURE_LLM=False, DEEPSEEK_API_KEY=""))
        stack.enter_context(patch.object(pipeline, "extract_metadata", return_value={"title": "Synthetic paper"}))
        stack.enter_context(patch.object(httpx.Client, "send", side_effect=self.httpx_send))
        stack.enter_context(patch.object(requests.Session, "send", side_effect=self.requests_send))
        stack.enter_context(patch("time.sleep", side_effect=AssertionError("unexpected retry")))

    def httpx_send(self, request, **kwargs):
        url = str(request.url)
        if url == _MINER + "/file-urls/batch":
            payload = json.loads(request.content)
            self.sent.append({"url": url, **payload})
            data = {"batch_id": "stub", "file_urls": ["https://stub.invalid/upload"]}
        elif url == "https://stub.invalid/upload":
            self.assertEqual(request.method, "PUT")
            self.assertEqual(request.content, self.pdf.read_bytes())
            return httpx.Response(200, request=request)
        elif url == _MINER + "/extract-results/batch/stub":
            data = {"extract_result": [{"state": "done", "full_zip_url": "https://stub.invalid/result.zip"}]}
        elif url == "https://stub.invalid/result.zip":
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as archive:
                archive.writestr("full.md", _TEXT)
                archive.writestr("test_content_list.json", json.dumps([dict(type="text", text=_TEXT, page_idx=0)]))
            return httpx.Response(200, content=buf.getvalue(), request=request)
        else:
            raise AssertionError("unexpected request")
        return httpx.Response(200, json={"code": 0, "data": data}, request=request)

    def requests_send(self, request, **kwargs):
        url = request.url
        if url == _PADDLE:
            mime = "Content-Type: " + request.headers["Content-Type"] + "\r\n\r\n"
            form = BytesParser().parsebytes(mime.encode("ascii") + request.body)
            params = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                      for p in form.get_payload()}
            self.assertEqual(params.pop("file"), self.pdf.read_bytes())
            self.sent.append({"url": url, "model": params["model"].decode(),
                              "optionalPayload": json.loads(params["optionalPayload"])})
            body = {"data": {"jobId": "job"}}
        elif url == _PADDLE + "/job":
            body = {"data": {"state": "done", "resultUrl": {"jsonUrl": "https://stub.invalid/result.jsonl"}}}
        elif url == "https://stub.invalid/result.jsonl":
            blocks = [dict(block_id=0, block_label="text", block_content=_TEXT, block_bbox=[1, 2, 3, 4])]
            page = {"markdown": {"text": _TEXT, "images": {}}, "prunedResult": {"parsing_res_list": blocks}}
            body = {"result": {"layoutParsingResults": [page]}}
        elif url == _GLM:
            data = json.loads(request.body)
            self.assertTrue(data.pop("file").startswith("data:application/pdf;base64,"))
            self.sent.append({"url": url, **data})
            body = {"layout_details": [[{"index": 0, "label": "text", "content": _TEXT}]], "md_results": _TEXT}
        else:
            raise AssertionError("unexpected request")
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps(body).encode()
        return response

    def check_request(self, provider, model, *args):
        out = self.root / "out"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = pipeline.main([str(self.pdf), "--headless", "--no-llm", "-o", str(out), *args])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertEqual(len(self.sent), 1)
        result = json.loads(buf.getvalue().splitlines()[-1])
        self.assertEqual(result["type"], "done")
        md = Path(result["paper_md"])
        self.assertIn(_TEXT, md.read_text("utf-8"))
        cache = next((out / "_staging").glob("*/parse-source.json"))
        source = json.loads(md.with_name("conversion-audit.json").read_bytes())["source"]
        for origin in [source, json.loads(cache.read_bytes())]:
            self.assertEqual((origin["engine"], origin["model"]), (provider, model))
        return self.sent[0]

    def test_mineru_standard_sdk_request(self):
        sent = self.check_request("mineru", "vlm", "--provider", "mineru")
        self.assertEqual(sent["url"], _MINER + "/file-urls/batch")
        self.assertEqual(sent["model_version"], "vlm")
        self.assertTrue(sent["enable_formula"] and sent["enable_table"])
        self.assertEqual(sent["files"], [{"name": "test.pdf", "is_ocr": True, "page_ranges": "1-1"}])

    def test_mineru_explicit_pipeline(self):
        sent = self.check_request("mineru", "pipeline", "--provider", "mineru",
                                  "--model", "pipeline", "--no-ocr")
        self.assertEqual(sent["model_version"], "pipeline")
        self.assertFalse(sent["files"][0]["is_ocr"])

    def test_paddle_default(self):
        sent = self.check_request("paddleocr", "PaddleOCR-VL-1.6")
        self.assertEqual(sent["model"], "PaddleOCR-VL-1.6")

    def test_paddle_explicit_18(self):
        sent = self.check_request("paddleocr", "PaddleOCR-VL-1.8", "--provider", "paddleocr",
                                  "--model", "PaddleOCR-VL-1.8")
        self.assertEqual(sent["model"], "PaddleOCR-VL-1.8")
        self.assertEqual(sent["optionalPayload"], {"useDocOrientationClassify": False,
                                                  "useDocUnwarping": False, "useChartRecognition": False})

    def test_glm_uses_its_fixed_id_even_with_an_override(self):
        sent = self.check_request("glm", "glm-ocr", "--provider", "glm", "--model", "ignored")
        self.assertEqual(sent["model"], "glm-ocr")
        self.assertTrue(sent["return_crop_images"])


if __name__ == "__main__":
    unittest.main()
