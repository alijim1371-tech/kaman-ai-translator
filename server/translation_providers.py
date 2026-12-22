"""Direct machine-translation API adapters for Kaman's text-only page path.

Credentials are supplied per job and are never persisted by this module.
"""
import json
import urllib.error
import urllib.parse
import urllib.request


class ProviderError(RuntimeError):
    pass


LANGUAGES = {
    "en2fa": ("en", "fa"), "fa2en": ("fa", "en"),
    "en2ar": ("en", "ar"), "ar2en": ("ar", "en"),
    "fa2ar": ("fa", "ar"), "ar2fa": ("ar", "fa"),
}
PROVIDERS = ("deepl", "google", "azure")


def _request(url, data=None, headers=None, timeout=45):
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:800]
        if exc.code in (401, 403):
            raise ProviderError("Authentication failed. Check the provider API key and region.") from exc
        if exc.code == 429:
            raise ProviderError("Provider rate limit or quota reached. Wait or check your plan.") from exc
        if exc.code in (400, 404, 413):
            raise ProviderError(f"Provider rejected the request (HTTP {exc.code}): {body}") from exc
        raise ProviderError(f"Translation provider returned HTTP {exc.code}: {body}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ProviderError(f"Could not reach translation provider: {exc}") from exc


def _json_request(url, payload, headers=None):
    status, raw = _request(url, json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderError("Provider returned an invalid response.") from exc


def _chunks(text, limit):
    """Split at paragraph boundaries, then at whitespace without losing text."""
    text = text or ""
    if len(text) <= limit:
        return [text]
    paragraphs = text.split("\n\n")
    chunks, current = [], ""
    for paragraph in paragraphs:
        pieces = [paragraph]
        if len(paragraph) > limit:
            pieces, part = [], ""
            for word in paragraph.split(" "):
                candidate = word if not part else part + " " + word
                if len(candidate) > limit and part:
                    pieces.append(part)
                    part = word
                else:
                    part = candidate
            if part:
                pieces.append(part)
        for piece in pieces:
            candidate = piece if not current else current + "\n\n" + piece
            if len(candidate) > limit and current:
                chunks.append(current)
                current = piece
            else:
                current = candidate
    if current or not chunks:
        chunks.append(current)
    return chunks


class TranslationProvider:
    def __init__(self, provider, api_key, region="", endpoint=""):
        self.provider = (provider or "").lower()
        self.api_key = (api_key or "").strip()
        self.region = (region or "").strip()
        self.endpoint = (endpoint or "").strip().rstrip("/")
        if self.provider not in PROVIDERS:
            raise ProviderError("Unsupported translation provider.")
        if not self.api_key:
            raise ProviderError("An API key is required.")
        if self.provider == "azure" and not self.region:
            raise ProviderError("Azure Translator requires the resource region.")
        if self.provider == "deepl" and not self.endpoint:
            self.endpoint = "https://api-free.deepl.com" if self.api_key.endswith(":fx") else "https://api.deepl.com"
        if self.provider == "google" and not self.endpoint:
            self.endpoint = "https://translation.googleapis.com"

    def translate(self, text, source, target, context=""):
        if source not in ("en", "fa", "ar") or target not in ("en", "fa", "ar"):
            raise ProviderError("This translation direction is not supported.")
        if not (text or "").strip():
            return text or ""
        pieces = _chunks(text, 7000 if self.provider == "google" else 4500 if self.provider == "azure" else 12000)
        output = []
        for piece in pieces:
            output.append(self._translate_one(piece, source, target, context))
        return "\n\n".join(output)

    def _translate_one(self, text, source, target, context):
        if self.provider == "deepl":
            payload = {"text": [text], "source_lang": source.upper(),
                       "target_lang": target.upper(), "preserve_formatting": True,
                       "model_type": "quality_optimized"}
            if context:
                payload["context"] = context[:5000]
            data = _json_request(
                self.endpoint + "/v2/translate", payload,
                {"Authorization": "DeepL-Auth-Key " + self.api_key})
            items = data.get("translations") or []
            if not items or not isinstance(items[0].get("text"), str):
                raise ProviderError("DeepL returned no translated text.")
            return items[0]["text"]
        if self.provider == "google":
            query = urllib.parse.urlencode({"key": self.api_key})
            payload = {"q": [text], "source": source, "target": target,
                       "format": "text"}
            data = _json_request(self.endpoint + "/language/translate/v2?" + query, payload)
            items = (data.get("data") or {}).get("translations") or []
            if not items or not isinstance(items[0].get("translatedText"), str):
                raise ProviderError("Google Cloud Translation returned no translated text.")
            return items[0]["translatedText"]
        params = urllib.parse.urlencode({"api-version": "3.0", "from": source, "to": target})
        headers = {"Ocp-Apim-Subscription-Key": self.api_key,
                   "Ocp-Apim-Subscription-Region": self.region}
        data = _json_request("https://api.cognitive.microsofttranslator.com/translate?" + params,
                             [{"text": text}], headers)
        try:
            return data[0]["translations"][0]["text"]
        except (IndexError, KeyError, TypeError):
            raise ProviderError("Azure Translator returned no translated text.")


def test_provider(provider, api_key, region="", endpoint=""):
    adapter = TranslationProvider(provider, api_key, region, endpoint)
    translated = adapter.translate("Hello", "en", "fa")
    if not translated.strip() or translated.strip().casefold() == "hello":
        raise ProviderError("The provider returned an empty or unchanged test translation.")
    return {"ok": True, "provider": provider, "sample_translation": translated[:120]}
