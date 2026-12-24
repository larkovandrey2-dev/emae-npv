"""OpenAI-compatible LLM adapter (MAI vLLM / DeepSeek / Qwen / OpenAI / OpenRouter / Ollama).

Uses standard `/v1/chat/completions` over `httpx` (no extra SDK required).
- Loads both standard CAs (`certifi`) and the official Russian Trusted Root CA so endpoints
  like `https://api-ai.mai.ru` pass strict TLS verification on macOS and inside Linux Docker.
- Strips `<think>...</think>` reasoning blocks and markdown code fences before JSON parsing.
- Validates and normalizes the dashboard answer schema so every fact citation passes `verify_text`.
"""

from __future__ import annotations

import json
import re
import ssl
from pathlib import Path
from typing import Any

import httpx

from .prompt import CHARTS, SYSTEM, user_prompt

_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_FENCE = re.compile(r"```(?:json)?\s*(\{.*\})\s*```", re.DOTALL | re.IGNORECASE)
_BUNDLED_RU_CA = Path(__file__).with_name("russian_trusted_root_ca.pem")


def _build_ssl_context(ca_bundle: str | None = None, verify: bool = True) -> ssl.SSLContext | bool:
    if not verify:
        return False
    ctx = ssl.create_default_context()
    try:
        import certifi
        ctx.load_verify_locations(cafile=certifi.where())
    except Exception:
        pass
    if _BUNDLED_RU_CA.is_file():
        ctx.load_verify_locations(cafile=str(_BUNDLED_RU_CA))
    if ca_bundle and Path(ca_bundle).is_file():
        ctx.load_verify_locations(cafile=ca_bundle)
    return ctx


def _normalize_base_url(base_url: str | None) -> str:
    url = (base_url or "https://api.openai.com/v1").strip().rstrip("/")
    if not url.endswith("/v1") and "/v1/" not in url:
        url = f"{url}/v1"
    return url


def _extract_json(raw: str) -> dict[str, Any]:
    text = _THINK.sub("", raw).strip()
    m = _FENCE.search(text)
    if m:
        text = m.group(1).strip()
    else:
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            text = text[start : end + 1]
    data = json.loads(text)
    if not isinstance(data, dict) or "headline" not in data or "blocks" not in data:
        raise ValueError("LLM JSON missing required fields (headline, blocks)")
    return _normalize(data)


def _normalize(data: dict[str, Any]) -> dict[str, Any]:
    blocks = []
    for b in data.get("blocks") or []:
        if not isinstance(b, dict):
            continue
        kind = b.get("type") if b.get("type") in ("text", "metrics", "chart", "callout") else "text"
        chart = b.get("chart") if b.get("chart") in CHARTS else None
        metric = b.get("metric") if b.get("metric") in ("ec", "npv_base") else None
        tone = b.get("tone") if b.get("tone") in ("info", "positive", "warning") else None
        fids = b.get("fact_ids")
        if fids is not None and not isinstance(fids, list):
            fids = None
        blocks.append({
            "type": kind,
            "text": b.get("text") if isinstance(b.get("text"), str) else None,
            "fact_ids": [str(x) for x in fids] if fids is not None else None,
            "chart": chart,
            "metric": metric,
            "tone": tone,
        })
    conf = data.get("confidence") if data.get("confidence") in ("high", "medium", "low") else "medium"
    fups = [str(x) for x in (data.get("follow_ups") or [])[:4] if x]
    return {
        "headline": str(data.get("headline") or "Factor analysis summary")[:180],
        "blocks": blocks,
        "follow_ups": fups,
        "confidence": conf,
    }


class OpenAICompatExplainer:
    name = "openai"

    def __init__(
        self,
        base_url: str | None,
        api_key: str | None,
        model: str | None,
        timeout_s: float = 90.0,
        language: str = "en",
        ca_bundle: str | None = None,
        ssl_verify: bool = True,
    ):
        self.base_url = _normalize_base_url(base_url)
        self.api_key = (api_key or "").strip()
        self.model = (model or "deepseek-v4.1-flash").strip()
        self.timeout_s = timeout_s
        self.language = (language or "en").strip().lower()
        self.ca_bundle = ca_bundle
        self.ssl_verify = ssl_verify

    def available(self) -> bool:
        return bool(self.api_key and self.base_url and self.model)

    def _system_prompt(self) -> str:
        lang_hint = (
            "Write in clear, concise Russian (русский язык). NEVER write raw digits — insert every number ONLY "
            "as a {{F#}} placeholder from the provided facts JSON. Do not mention threshold numbers like 0.7 or 0.5."
            if self.language.startswith("ru")
            else "Write in clear, concise English. NEVER write raw digits — insert every number ONLY as a {{F#}} placeholder."
        )
        json_hint = (
            'Return ONLY a valid JSON object matching: '
            '{"headline": str, "blocks": [{"type": "text|metrics|chart|callout", '
            '"text": str|null, "fact_ids": [str]|null, "chart": str|null, '
            '"metric": "ec|npv_base"|null, "tone": "info|positive|warning"|null}], '
            '"follow_ups": [str], "confidence": "high|medium|low"}.'
        )
        base = SYSTEM.replace("8. Write in English.", f"8. {lang_hint}")
        return f"{base}\n\n{json_hint}"

    def explain(self, facts: dict[str, Any], question: str | None) -> dict[str, Any]:
        if not self.available():
            raise RuntimeError("LLM_API_KEY is not configured for OpenAI-compatible provider")
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": 0.15,
            "max_tokens": 1800,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": self._system_prompt()},
                {"role": "user", "content": user_prompt(facts, question)},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        verify_ctx = _build_ssl_context(self.ca_bundle, self.ssl_verify)
        with httpx.Client(timeout=self.timeout_s, verify=verify_ctx) as client:
            resp = client.post(url, json=payload, headers=headers)
            if resp.status_code == 400 and "response_format" in resp.text:
                payload.pop("response_format", None)
                resp = client.post(url, json=payload, headers=headers)
            if resp.status_code >= 400:
                raise RuntimeError(f"LLM HTTP {resp.status_code}: {resp.text[:300]}")
            body = resp.json()
        content = body["choices"][0]["message"].get("content") or ""
        return _extract_json(content)
