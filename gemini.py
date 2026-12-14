"""Small Gemini REST client: list models, and ask for one JSON answer.

Uses the public Gemini API (generativelanguage.googleapis.com) directly,
so there is no extra SDK to keep up to date.
"""
import base64
import json
import re

import httpx

BASE = "https://generativelanguage.googleapis.com/v1beta"
TIMEOUT = httpx.Timeout(90.0, connect=20.0)


class GeminiError(Exception):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status

    @property
    def rate_limited(self) -> bool:
        return self.status == 429


def full_name(model: str) -> str:
    model = model.strip()
    return model if model.startswith("models/") else f"models/{model}"


def short_name(model: str) -> str:
    return model[len("models/"):] if model.startswith("models/") else model


def _raise_for(resp: httpx.Response):
    if resp.status_code < 400:
        return
    try:
        msg = resp.json().get("error", {}).get("message", resp.text)
    except ValueError:
        msg = resp.text
    raise GeminiError(f"Gemini {resp.status_code}: {msg[:300]}", resp.status_code)


async def list_models(api_key: str) -> list[dict]:
    """All models this key can see (every page)."""
    models, token = [], None
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        while True:
            params = {"pageSize": 1000}
            if token:
                params["pageToken"] = token
            resp = await client.get(
                f"{BASE}/models", params=params, headers={"x-goog-api-key": api_key}
            )
            _raise_for(resp)
            body = resp.json()
            models.extend(body.get("models", []))
            token = body.get("nextPageToken")
            if not token:
                break
    return models


_NOT_FOR_AGENT = (
    "embedding", "aqa", "imagen", "veo", "tts", "audio", "live",
    "image-generation", "-image", "lyria", "robotics", "learnlm",
)


def describe_model(m: dict) -> tuple[bool, str]:
    """(usable_for_this_bot, short note about when to use it)."""
    name = short_name(m.get("name", "")).lower()
    methods = m.get("supportedGenerationMethods") or []
    if "generateContent" not in methods or any(t in name for t in _NOT_FOR_AGENT):
        return False, "Not suitable (image, audio or embedding model)"
    if name.startswith("gemma"):
        return False, "Open model with weak screenshot understanding. Not recommended"
    if "flash-lite" in name:
        note = "Fastest, highest free limits. Good for simple sites or as backup"
    elif "flash" in name:
        note = "Balanced speed and accuracy. Recommended as main model"
    elif "pro" in name:
        note = "Most capable, but slower with lower free limits. For complex sites"
    else:
        note = "General model. Test before use"
    if "preview" in name or "exp" in name:
        note += " (preview: may be discontinued at any time)"
    return True, note


def _extract_json(text: str) -> dict:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            return json.loads(text[start:end + 1])
        raise


def text_part(text: str) -> dict:
    return {"text": text}


def image_part(data: bytes, mime: str = "image/jpeg") -> dict:
    return {"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}}


async def generate_json(api_key: str, model: str, system: str, parts: list[dict]) -> dict:
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json"},
    }
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{BASE}/{full_name(model)}:generateContent",
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json=body,
        )
    _raise_for(resp)
    data = resp.json()
    cands = data.get("candidates") or []
    if not cands:
        reason = data.get("promptFeedback", {}).get("blockReason", "no answer")
        raise GeminiError(f"Gemini gave no answer ({reason})")
    texts = [
        p.get("text", "")
        for p in cands[0].get("content", {}).get("parts", [])
        if p.get("text") and not p.get("thought")
    ]
    if not texts:
        raise GeminiError("Gemini answer was empty")
    try:
        return _extract_json("".join(texts))
    except (json.JSONDecodeError, ValueError) as e:
        raise GeminiError(f"Gemini did not return JSON: {e}") from e


async def quick_test(api_key: str, model: str) -> None:
    """Raises GeminiError if the model can't be used."""
    out = await generate_json(
        api_key, model, "Reply only with JSON.", [text_part('Return {"ok": true}')]
    )
    if not isinstance(out, dict):
        raise GeminiError("Unexpected answer from model")
