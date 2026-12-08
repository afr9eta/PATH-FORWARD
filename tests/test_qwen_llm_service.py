from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pathforward.qwen_llm_service import QwenLocalLLMService


class _Response:
    status = 200

    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit=-1):
        return json.dumps(self.payload).encode("utf-8")


class QwenLocalLLMServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.settings = SimpleNamespace(
            base_dir=base,
            platform_dir=base / "platform",
            raw={
                "local_ai": {
                    "enabled": True,
                    "model_name": "Qwen3-0.6B-Q8_0",
                    "model_path": "models/Qwen3-0.6B-Q8_0.gguf",
                    "base_url": "http://127.0.0.1:11435",
                    "timeout_seconds": 12,
                    "max_predict_tokens": 400,
                }
            },
        )
        self.settings.platform_dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    @patch("pathforward.qwen_llm_service.qwen_status")
    def test_status_uses_local_qwen_without_api_key(self, status):
        status.return_value = {"available": True}
        service = QwenLocalLLMService(self.settings)
        result = service.status()
        self.assertTrue(result["available"])
        self.assertEqual(result["mode"], "local-qwen")
        self.assertIn("sans clé API", result["message"])

    @patch("pathforward.qwen_llm_service.urllib.request.urlopen")
    def test_request_uses_loopback_and_no_authorization_header(self, urlopen):
        urlopen.return_value = _Response({"choices": [{"message": {"content": "{}"}}]})
        service = QwenLocalLLMService(self.settings)
        service._request_api({"model": "local", "messages": []})
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://127.0.0.1:11435/v1/chat/completions")
        headers = {key.casefold(): value for key, value in request.header_items()}
        self.assertNotIn("authorization", headers)

    def test_generate_requests_json_then_extracts_object(self):
        service = QwenLocalLLMService(self.settings)
        captured = []

        def fake(payload):
            captured.append(payload)
            return {"choices": [{"message": {"content": '<think>ignore</think>{"status":"ok"}'}}]}

        service._request_api = fake
        content = service._generate("system", "user", {}, [], 100, 0)
        self.assertEqual(json.loads(content), {"status": "ok"})
        self.assertEqual(captured[0]["response_format"], {"type": "json_object"})
        self.assertNotIn("reasoning_effort", captured[0])
        self.assertNotIn("include_reasoning", captured[0])

    @patch("pathforward.qwen_llm_service.qwen_status")
    def test_answer_reports_local_mode(self, status):
        status.return_value = {"available": True}
        service = QwenLocalLLMService(self.settings)
        service._generate = lambda *_args, **_kwargs: json.dumps({
            "title": "Analyse KPI locale",
            "summary": "Les éléments validés sont présentés.",
            "strengths": [],
            "observations": ["Le KPI test reprend uniquement la preuve Python fournie."],
            "risks": [],
            "actions": [],
            "limits": [],
            "clarification": "",
        }, ensure_ascii=False)
        result = service.answer(
            "Analyse ce KPI",
            {"context_type": "kpi_analysis", "python_facts": {"value": 1}},
            [],
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["mode"], "local-qwen")
        self.assertEqual(result["model"], "Qwen3-0.6B-Q8_0")


if __name__ == "__main__":
    unittest.main()
