import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "server"))
from translation_providers import TranslationProvider, ProviderError, _chunks


class ProviderAdapterTests(unittest.TestCase):
    def test_language_pairs(self):
        for provider in ("deepl", "google", "azure"):
            kwargs = {"region": "westeurope"} if provider == "azure" else {}
            adapter = TranslationProvider(provider, "test-key", **kwargs)
            with patch.object(adapter, "_translate_one", return_value="سلام") as call:
                self.assertEqual(adapter.translate("Hello", "en", "fa"), "سلام")
                call.assert_called_once()

    def test_deepl_request_shape_and_result(self):
        adapter = TranslationProvider("deepl", "test-key", endpoint="https://api.deepl.com")
        with patch("server.translation_providers._json_request",
                   return_value={"translations": [{"text": "سلام"}]}) as request:
            self.assertEqual(adapter.translate("Hello", "en", "fa"), "سلام")
            args, kwargs = request.call_args
            self.assertTrue(args[0].endswith("/v2/translate"))
            self.assertEqual(args[1]["source_lang"], "EN")
            self.assertEqual(args[1]["target_lang"], "FA")
            self.assertEqual(args[2]["Authorization"], "DeepL-Auth-Key test-key")

    def test_google_request_shape_and_result(self):
        adapter = TranslationProvider("google", "test-key")
        with patch("server.translation_providers._json_request",
                   return_value={"data": {"translations": [{"translatedText": "سلام"}]}}) as request:
            self.assertEqual(adapter.translate("Hello", "en", "fa"), "سلام")
            self.assertIn("/language/translate/v2?key=", request.call_args.args[0])
            self.assertEqual(request.call_args.args[1]["target"], "fa")

    def test_azure_request_shape_and_result(self):
        adapter = TranslationProvider("azure", "test-key", region="westeurope")
        with patch("server.translation_providers._json_request",
                   return_value=[{"translations": [{"text": "سلام"}]}]) as request:
            self.assertEqual(adapter.translate("Hello", "en", "fa"), "سلام")
            self.assertEqual(request.call_args.args[1], [{"text": "Hello"}])
            self.assertEqual(request.call_args.args[2]["Ocp-Apim-Subscription-Region"], "westeurope")

    def test_azure_requires_region(self):
        with self.assertRaises(ProviderError):
            TranslationProvider("azure", "test-key")

    def test_empty_text_does_not_call_provider(self):
        adapter = TranslationProvider("google", "test-key")
        with patch.object(adapter, "_translate_one") as call:
            self.assertEqual(adapter.translate("", "en", "fa"), "")
            call.assert_not_called()

    def test_long_text_is_chunked_with_limit(self):
        chunks = _chunks(("word " * 4000), 1000)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 1000 for chunk in chunks))

    def test_chunking_preserves_original_separators(self):
        source = ("A paragraph with several words. " * 500) + "\n\n" + ("Second paragraph. " * 500)
        chunks = _chunks(source, 900)
        self.assertEqual("".join(chunks), source)
        self.assertTrue(all(len(chunk) <= 900 for chunk in chunks))


if __name__ == "__main__":
    unittest.main()
