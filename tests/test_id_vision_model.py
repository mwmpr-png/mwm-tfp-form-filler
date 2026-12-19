import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app import extractor


class IdVisionModelTests(unittest.TestCase):
    def test_retiring_model_uses_luna_on_pinned_sdk(self):
        completion = Mock(return_value=SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"client_name":"Demo Fixture","nric":"S0000000J","postal":null}')
        )]))
        sdk = SimpleNamespace(OpenAI=Mock(return_value=SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=completion))
        )))
        for model in ("", "gpt-4.1-mini", "gpt-4.1-mini-2025-04-14"):
            with self.subTest(model=model), patch.dict(os.environ, {
                "OPENAI_API_KEY": "test-only", "OPENAI_MODEL": model,
            }, clear=True), patch.dict(sys.modules, {"openai": sdk}), patch.object(
                extractor, "render_first_page_image", return_value=("image/png", "YWJj")
            ):
                out = extractor.openai_vision_extract_id(Path("synthetic-id.png"))
            self.assertEqual(out, {"client_name": "Demo Fixture", "nric": "S0000000J"})
            kwargs = completion.call_args.kwargs
            self.assertEqual(kwargs["model"], "gpt-6-luna")
            self.assertEqual(kwargs["extra_body"], {"reasoning_effort": "none"})
            self.assertEqual(kwargs["max_completion_tokens"], 900)
            self.assertNotIn("temperature", kwargs)
            self.assertNotIn("max_tokens", kwargs)

    def test_failed_vision_does_not_invent_fields(self):
        sdk = SimpleNamespace(OpenAI=Mock(side_effect=RuntimeError("simulated failure")))
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-only"}, clear=True), patch.dict(
            sys.modules, {"openai": sdk}
        ), patch.object(extractor, "render_first_page_image", return_value=("image/png", "YWJj")):
            self.assertEqual(extractor.openai_vision_extract_id(Path("synthetic-id.png")), {})
