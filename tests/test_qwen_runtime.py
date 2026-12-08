from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

from pathforward import qwen_runtime


class QwenRuntimeTests(unittest.TestCase):
    def test_status_rejects_non_local_url(self):
        result = qwen_runtime.qwen_status(
            "models/Qwen3-0.6B-Q8_0.gguf",
            "https://example.com",
        )
        self.assertFalse(result["available"])
        self.assertIn("locale", result["error"])

    def test_server_command_is_cpu_only(self):
        command = qwen_runtime._server_command(
            "llama-server.exe",
            "C:/models/Qwen3-0.6B-Q8_0.gguf",
            "http://127.0.0.1:11435",
            8192,
            6,
            max_predict_tokens=900,
        )
        self.assertIn("--gpu-layers", command)
        self.assertEqual(command[command.index("--gpu-layers") + 1], "0")
        self.assertIn("--jinja", command)
        self.assertIn("900", command)
        self.assertIn("6", command)

    def test_default_model_is_project_models_folder(self):
        expected = Path(qwen_runtime.__file__).resolve().parent.parent / "models" / "Qwen3-0.6B-Q8_0.gguf"
        self.assertEqual(qwen_runtime.DEFAULT_MODEL_PATH, expected)

    @patch("pathforward.qwen_runtime.urllib.request.urlopen", side_effect=OSError("offline"))
    @patch("pathforward.qwen_runtime._resolve_executable", return_value=None)
    def test_missing_runtime_is_reported_without_download(self, _exe, _url):
        result = qwen_runtime.start_qwen_runtime(
            model="models/Qwen3-0.6B-Q8_0.gguf",
            base_url="http://127.0.0.1:11435",
        )
        self.assertFalse(result["available"])
        self.assertEqual(result["error"], "Moteur local non installé.")


if __name__ == "__main__":
    unittest.main()
