import base64
import json
from typing import Any, Protocol

import httpx

from app.core.config import get_settings
from app.schemas.ai import AIExtractionResult


class AIProviderError(RuntimeError):
    """Raised when an upstream AI provider call fails or returns invalid data.

    ``transient`` marks failures worth retrying later (network errors, timeouts, 429, 5xx);
    anything else (bad config, invalid input, unusable output) will fail the same way again.
    """

    def __init__(
        self, message: str, status_code: int | None = None, *, transient: bool = False
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.transient = transient


def _is_transient_status(status_code: int) -> bool:
    return status_code == 429 or status_code >= 500


async def _post(
    external_client: httpx.AsyncClient | None,
    url: str,
    *,
    timeout: float,
    provider: str,
    **kwargs: Any,
) -> httpx.Response:
    """POST via the injected client (tests) or a short-lived one, normalizing failures."""
    try:
        if external_client is not None:
            resp = await external_client.post(url, timeout=timeout, **kwargs)
        else:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.post(url, **kwargs)
    except httpx.HTTPError as exc:
        raise AIProviderError(f"{provider} request failed: {exc!r}", transient=True) from exc

    if resp.status_code >= 400:
        raise AIProviderError(
            f"{provider} error ({resp.status_code})",
            status_code=resp.status_code,
            transient=_is_transient_status(resp.status_code),
        )
    return resp


class STTProvider(Protocol):
    async def transcribe_audio(
        self, audio_bytes: bytes, mime_type: str = "audio/ogg"
    ) -> str: ...


class EmbeddingProvider(Protocol):
    async def embed_text(self, text: str) -> list[float]: ...


class OrderExtractionProvider(Protocol):
    async def extract_from_text(
        self,
        text: str,
        *,
        catalog_context: list[str],
        conversation_state: str,
        draft_items: list[str] | None = None,
    ) -> AIExtractionResult: ...

    async def extract_from_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        caption: str | None,
        catalog_context: list[str],
    ) -> AIExtractionResult: ...


EXTRACTION_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "intent": {
            "type": "STRING",
            "enum": [
                "place_order",
                "confirm_order",
                "cancel_order",
                "price_inquiry",
                "policy_inquiry",
                "order_status",
                "modify_order",
                "balance_inquiry",
                "invoice_request",
                "unclear",
            ],
        },
        "changes": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "raw_item_name": {"type": "STRING"},
                    "action": {"type": "STRING", "enum": ["set", "add", "remove"]},
                    "quantity": {"type": "NUMBER"},
                },
                "required": ["raw_item_name", "action"],
            },
        },
        "items": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {
                    "raw_item_name": {"type": "STRING"},
                    "quantity": {"type": "NUMBER"},
                    "unit": {"type": "STRING"},
                },
                "required": ["raw_item_name", "quantity"],
            },
        },
        "query_text": {"type": "STRING"},
        "confidence": {"type": "NUMBER"},
        "clarification_needed": {"type": "STRING"},
        "language": {"type": "STRING", "enum": ["en", "hi", "unknown"]},
    },
    "required": ["intent", "items", "confidence"],
}


class SarvamSTTAdapter:
    """Sarvam AI Speech-to-Text REST adapter (native Hindi/Hinglish/regional .ogg support)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        mode: str | None = None,
        timeout_seconds: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.sarvam_api_key
        self.base_url = (base_url or settings.sarvam_api_base_url).rstrip("/")
        self.model = model or settings.sarvam_stt_model
        self.mode = mode or settings.sarvam_stt_mode
        self.timeout_seconds = timeout_seconds or settings.ai_http_timeout_seconds
        self._external_client = http_client

    async def transcribe_audio(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
        if not self.api_key:
            raise AIProviderError("SARVAM_API_KEY is not configured")

        url = f"{self.base_url}/speech-to-text"
        headers = {"api-subscription-key": self.api_key}
        clean_mime = mime_type.split(";")[0].strip() or "audio/ogg"
        files = {"file": ("voice_note.ogg", audio_bytes, clean_mime)}
        data = {"model": self.model, "mode": self.mode}

        resp = await _post(
            self._external_client, url, timeout=self.timeout_seconds, provider="Sarvam STT",
            headers=headers, files=files, data=data,
        )

        body = resp.json()
        transcript = (body.get("transcript") or "").strip()
        if not transcript:
            raise AIProviderError("Sarvam STT returned an empty transcript")
        return transcript


class GeminiEmbeddingAdapter:
    """Google Gemini embedContent REST adapter with configurable outputDimensionality."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        output_dimensionality: int | None = None,
        timeout_seconds: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.gemini_api_key
        self.base_url = (base_url or settings.gemini_api_base_url).rstrip("/")
        self.model = model or settings.gemini_embedding_model
        self.output_dimensionality = output_dimensionality or settings.embedding_dimension
        self.timeout_seconds = timeout_seconds or settings.ai_http_timeout_seconds
        self._external_client = http_client

    async def embed_text(self, text: str) -> list[float]:
        if not self.api_key:
            raise AIProviderError("GEMINI_API_KEY is not configured")

        url = f"{self.base_url}/models/{self.model}:embedContent"
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}
        payload = {
            "model": f"models/{self.model}",
            "content": {"parts": [{"text": text}]},
            "outputDimensionality": self.output_dimensionality,
        }

        resp = await _post(
            self._external_client, url, timeout=self.timeout_seconds,
            provider="Gemini embedContent", headers=headers, json=payload,
        )

        values = (resp.json().get("embedding") or {}).get("values")
        if not isinstance(values, list) or len(values) != self.output_dimensionality:
            raise AIProviderError("Gemini embedContent returned unexpected vector dimensions")
        return [float(v) for v in values]


class GeminiExtractionAdapter:
    """Google Gemini Vision & LLM REST adapter enforcing strict JSON responseSchema."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        model: str | None = None,
        timeout_seconds: float | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.gemini_api_key
        self.base_url = (base_url or settings.gemini_api_base_url).rstrip("/")
        self.model = model or settings.gemini_llm_model
        self.timeout_seconds = timeout_seconds or settings.ai_http_timeout_seconds
        self._external_client = http_client

    async def _call_generate(self, parts: list[dict[str, Any]]) -> AIExtractionResult:
        if not self.api_key:
            raise AIProviderError("GEMINI_API_KEY is not configured")

        url = f"{self.base_url}/models/{self.model}:generateContent"
        headers = {"x-goog-api-key": self.api_key, "Content-Type": "application/json"}
        payload = {
            "contents": [{"parts": parts}],
            "generationConfig": {
                "temperature": 0.0,
                "responseMimeType": "application/json",
                "responseSchema": EXTRACTION_RESPONSE_SCHEMA,
            },
        }

        resp = await _post(
            self._external_client, url, timeout=self.timeout_seconds,
            provider="Gemini generateContent", headers=headers, json=payload,
        )

        body = resp.json()
        try:
            raw_text = body["candidates"][0]["content"]["parts"][0]["text"]
            parsed = json.loads(raw_text)
            return AIExtractionResult.model_validate(parsed)
        except (KeyError, IndexError, json.JSONDecodeError, ValueError) as exc:
            raise AIProviderError(f"Invalid structured JSON from Gemini: {exc}") from exc

    async def extract_from_text(
        self,
        text: str,
        *,
        catalog_context: list[str],
        conversation_state: str,
        draft_items: list[str] | None = None,
    ) -> AIExtractionResult:
        catalog_block = "\n".join(f"- {c}" for c in catalog_context) or "(none)"
        draft_block = "\n".join(f"- {d}" for d in draft_items or []) or "(none)"
        prompt = (
            "You are a B2B Indian wholesale order extraction assistant. "
            "Extract the customer's intent and requested items with exact quantities. "
            "Never invent prices, discounts, or SKUs not present in the catalog context. "
            "If the customer says 'yes', 'confirm', 'haan', 'ok confirm' while conversation_state "
            "is awaiting_confirmation, return intent='confirm_order'. "
            "If the customer asks where their order is, when it will arrive, or about the "
            "status of an order they already placed, return intent='order_status'. "
            "If the customer asks how much they owe, their outstanding, dues or ledger balance "
            "(e.g. 'kitna baaki hai', 'mera hisaab'), return intent='balance_inquiry'. "
            "If the customer asks for a bill or invoice (e.g. 'last bill bhejo', 'invoice "
            "chahiye'), return intent='invoice_request' and put a bill number they mention in "
            "query_text. "
            "Set language to 'hi' if the customer writes or speaks Hindi or Hinglish (Hindi in "
            "Devanagari or in English letters), 'en' for English, or 'unknown' if the message "
            "is only item names and numbers or a short word like ok, yes or confirm. "
            "Write clarification_needed in Hinglish (Hindi in "
            "English letters) when language is 'hi', otherwise in English. "
            "If conversation_state is awaiting_confirmation and the customer changes the "
            "current draft (changes a quantity, removes an item or adds items, e.g. 'ghee 5 "
            "kar do', 'oil hatao', '2 aur sugar', 'add 3 rice'), return intent='modify_order' "
            "with one entry in changes per item: action 'set' with the new total quantity, "
            "'add' with the extra quantity, or 'remove'. Leave quantity out if the customer "
            "gave none. For an item already in current_draft, use its name exactly as listed "
            "there. If the customer sends a complete new list instead, return "
            "intent='place_order'.\n"
            f"conversation_state: {conversation_state}\n"
            f"current_draft:\n{draft_block}\n"
            f"catalog_context:\n{catalog_block}\n"
            f"customer_message: {text}"
        )
        return await self._call_generate([{"text": prompt}])

    async def extract_from_image(
        self,
        image_bytes: bytes,
        mime_type: str,
        *,
        caption: str | None,
        catalog_context: list[str],
    ) -> AIExtractionResult:
        catalog_block = "\n".join(f"- {c}" for c in catalog_context) or "(none)"
        prompt = (
            "You are a B2B Indian wholesale order slip OCR & extraction assistant. "
            "Read the handwritten or printed order list image and extract item names, "
            "quantities, and units. Never invent prices or unreadable items; if illegible, "
            "set intent='unclear' and explain in clarification_needed. "
            "Set language to 'hi' if the caption or list is in Hindi or Hinglish (Hindi in "
            "Devanagari or in English letters), 'en' for English, or 'unknown' if it is only "
            "item names and numbers. Write clarification_needed in Hinglish (Hindi in "
            "English letters) when language is 'hi', otherwise in English.\n"
            f"caption: {caption or '(none)'}\n"
            f"catalog_context:\n{catalog_block}"
        )
        clean_mime = mime_type.split(";")[0].strip() or "image/jpeg"
        b64_data = base64.b64encode(image_bytes).decode("ascii")
        parts = [
            {"text": prompt},
            {"inlineData": {"mimeType": clean_mime, "data": b64_data}},
        ]
        return await self._call_generate(parts)
