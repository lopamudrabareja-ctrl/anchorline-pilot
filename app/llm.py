"""One function, ask_json(), that works with Claude, OpenAI or Gemini and records the cost of every call."""
import json
import re
import time

import requests

from . import config, db


def _extract_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except Exception:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


def _post(url, waits=(5, 15), **kw):
    """POST, retrying timeouts, 429 and 5xx errors after each wait in `waits` (default: 3 attempts, 5s then 15s)."""
    for wait in (*waits, None):
        try:
            r = requests.post(url, **kw)
            if wait is None or not (r.status_code == 429 or r.status_code >= 500):
                return r
            why = f"HTTP {r.status_code}"
        except requests.exceptions.Timeout:
            if wait is None:
                raise
            why = "timeout"
        db.log("llm", f"AI call failed ({why}); retrying in {wait}s", "warn")
        time.sleep(wait)


def ask_json(system, user, purpose="llm", max_tokens=4000):
    """Ask LLM_MODEL; if it stays overloaded (429, 5xx, timeout), try each model in LLM_FALLBACK_MODELS once."""
    models = list(dict.fromkeys([config.LLM_MODEL, *config.LLM_FALLBACK_MODELS]))
    for i, model in enumerate(models):
        try:
            out = _ask(model, (5, 15) if i == 0 else (), system, user, purpose, max_tokens)
            db.log("llm", f"{purpose}: answered by {model}")
            return out
        except (requests.exceptions.Timeout, requests.exceptions.HTTPError) as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            overloaded = status is None or status == 429 or status >= 500
            if i == len(models) - 1 or (i == 0 and not overloaded):
                raise
            db.log("llm", f"{model} unavailable ({status or 'timeout'}); trying {models[i + 1]}", "warn")


def _ask(model, waits, system, user, purpose, max_tokens):
    p, key = config.LLM_PROVIDER, config.LLM_API_KEY
    if not key:
        raise RuntimeError("LLM_API_KEY is not set")
    if p == "anthropic":
        r = _post("https://api.anthropic.com/v1/messages", waits, timeout=120, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model, "max_tokens": max_tokens, "system": system,
                  "messages": [{"role": "user", "content": user}]})
        r.raise_for_status()
        d = r.json()
        text = "".join(b.get("text", "") for b in d.get("content", []))
        tin, tout = d.get("usage", {}).get("input_tokens", 0), d.get("usage", {}).get("output_tokens", 0)
    elif p == "openai":
        r = _post("https://api.openai.com/v1/chat/completions", waits, timeout=120, headers={
            "Authorization": f"Bearer {key}"},
            json={"model": model, "response_format": {"type": "json_object"},
                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})
        r.raise_for_status()
        d = r.json()
        text = d["choices"][0]["message"]["content"]
        tin, tout = d.get("usage", {}).get("prompt_tokens", 0), d.get("usage", {}).get("completion_tokens", 0)
    elif p == "gemini":
        r = _post(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent", waits,
                          timeout=120, headers={"x-goog-api-key": key},
                          json={"systemInstruction": {"parts": [{"text": system}]},
                                "contents": [{"role": "user", "parts": [{"text": user}]}],
                                "generationConfig": {"responseMimeType": "application/json"}})
        r.raise_for_status()
        d = r.json()
        text = "".join(pt.get("text", "") for pt in d["candidates"][0]["content"]["parts"])
        um = d.get("usageMetadata", {})
        tin, tout = um.get("promptTokenCount", 0), um.get("candidatesTokenCount", 0) + um.get("thoughtsTokenCount", 0)
    else:
        raise RuntimeError(f"Unknown LLM_PROVIDER {p}")
    usd = tin / 1e6 * config.LLM_PRICE_IN + tout / 1e6 * config.LLM_PRICE_OUT
    db.record_cost("ai_model", usd, tin, tout, f"{purpose} ({model})")
    return _extract_json(text)
