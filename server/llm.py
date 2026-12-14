"""LLM access with urllib only.

Providers: openai-compatible (OpenAI, OpenRouter, Groq, xAI, DeepSeek, LM Studio,
vLLM, Together...), anthropic, gemini, ollama (local, no key), none (rule-based).

`provider: auto` picks the first one that has credentials configured.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

from . import config

TIMEOUT = 120

# Cloudflare-fronted OpenAI-compatible gateways (this is how several of them ship)
# refuse the default `Python-urllib/3.x` signature outright with a 403/1010, which
# looks like a bad API key. Say who you are instead.
USER_AGENT = f"FillDesk/{config.VERSION} (local job application tool)"


class LLMError(RuntimeError):
    pass


def _post(url: str, payload: dict, headers: dict, timeout: int = TIMEOUT) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"content-type": "application/json", "accept": "application/json",
                 "user-agent": USER_AGENT, **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "ignore")[:600]
        raise LLMError(f"{exc.code} from {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise LLMError(f"cannot reach {url}: {exc.reason}") from exc
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise LLMError(f"non-JSON response from {url}: {raw[:300]}") from exc


def _env(key: str) -> str:
    return (os.environ.get(key) or "").strip()


def resolve(settings: dict | None = None) -> dict:
    """Return {provider, base_url, model, api_key, temperature, max_tokens, source}."""
    s = ((settings or config.load_settings()).get("llm") or {})
    env = config.env_llm()
    provider = (env["provider"] or s.get("provider") or "auto").lower()
    base_url = (env["base_url"] or s.get("base_url") or "").rstrip("/")
    model = (env["model"] or s.get("model") or "").strip()
    key = (env["api_key"] or s.get("api_key") or "").strip()

    if provider == "auto":
        if key:
            provider = "openai"
        elif _env("ANTHROPIC_API_KEY"):
            provider, key = "anthropic", _env("ANTHROPIC_API_KEY")
            base_url = base_url or "https://api.anthropic.com"
            model = model or "claude-sonnet-4-20250514"
        elif _env("OPENAI_API_KEY"):
            provider, key = "openai", _env("OPENAI_API_KEY")
            base_url = base_url or "https://api.openai.com/v1"
            model = model or "gpt-4o-mini"
        elif _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY"):
            provider, key = "gemini", _env("GEMINI_API_KEY") or _env("GOOGLE_API_KEY")
            base_url = base_url or "https://generativelanguage.googleapis.com"
            model = model or "gemini-2.0-flash"
        else:
            probe = dict(provider="ollama", base_url=base_url or "http://127.0.0.1:11434", model=model or "")
            if ollama_healthy(probe):
                probe["model"] = probe["model"] or ollama_default_model(probe)
                probe.update({"source": "ollama-auto", "temperature": s.get("temperature", 0.4), "max_tokens": s.get("max_tokens", 4000)})
                return probe
            provider = "none"

    if provider == "openai" and not base_url:
        base_url = "https://api.openai.com/v1"
    if provider == "openai" and not model:
        model = "gpt-4o-mini"
    if provider == "anthropic":
        base_url = base_url or "https://api.anthropic.com"
        model = model or "claude-sonnet-4-20250514"
    if provider == "gemini":
        base_url = base_url or "https://generativelanguage.googleapis.com"
        model = model or "gemini-2.0-flash"
    if provider == "ollama":
        base_url = base_url or "http://127.0.0.1:11434"
        model = model or ollama_default_model({"base_url": base_url}) or "llama3.1"

    models = model_list(model) or ([model] if model else [])
    return {
        "provider": provider,
        "base_url": base_url,
        "model": models[0] if models else model,
        "models": models,
        "api_key": key,
        "temperature": s.get("temperature", 0.4),
        "max_tokens": s.get("max_tokens", 8000),
        "no_thinking": bool(s.get("no_thinking", True)),
        "source": "configured",
    }


def resolve_fallback(settings: dict | None = None) -> dict | None:
    """Return an OpenAI-compatible fallback endpoint config if `fallback_base_url` is set."""
    s = ((settings or config.load_settings()).get("llm") or {})
    fb_base = str(s.get("fallback_base_url") or "").strip().rstrip("/")
    fb_model_raw = str(s.get("fallback_model") or "").strip()
    if not fb_base:
        return None
    fb_models = model_list(fb_model_raw) or ([fb_model_raw] if fb_model_raw else [])
    return {
        "provider": "openai",
        "base_url": fb_base,
        "model": fb_models[0] if fb_models else "",
        "models": fb_models,
        "api_key": str(s.get("fallback_api_key") or "").strip(),
        "temperature": s.get("temperature", 0.4),
        "max_tokens": s.get("max_tokens", 8000),
        "no_thinking": bool(s.get("no_thinking", True)),
        "source": "fallback",
    }


def test_models(vision: bool = False, settings: dict | None = None) -> dict:
    """Probe every configured primary and fallback model individually (text, or text+image)."""
    import time as _t
    base = settings or config.load_settings()
    cfg = resolve(base)
    fb = resolve_fallback(base)
    if cfg["provider"] == "none" and not fb:
        return {"ok": False, "results": [], "error": "no LLM configured"}
    tiny_png = ("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
                "+A8AAQUBAScY42YAAAAASUVORK5CYII=")
    results = []

    def _probe_group(group_cfg: dict, role: str) -> None:
        models = group_cfg.get("models") or ([group_cfg["model"]] if group_cfg.get("model") else [])
        loaded = loaded_models(group_cfg) if len(models) > 1 else set()
        for name in models:
            t0 = _t.monotonic()
            entry: dict[str, Any] = {
                "role": role,
                "base_url": group_cfg.get("base_url", ""),
                "model": name,
                "loaded": (name.lower() in loaded) if loaded else None,
            }
            try:
                if vision:
                    echo = _complete_once(
                        {**group_cfg, "model": name, "require_image": True},
                        "Reply with JSON only.",
                        'Confirm you can receive images. Return {"vision_ok": true}',
                        True,
                        image_data_url=tiny_png,
                    )
                else:
                    echo = _complete_once(
                        {**group_cfg, "model": name},
                        "Reply with JSON only.",
                        'Say hello. Return {"ok": true, "greeting": "hi"}',
                        True,
                    )
                entry.update({"ok": True, "echo": echo})
            except LLMError as exc:
                msg = str(exc)
                busy = bool(re.search(r"model_busy|model_unavailable|is loaded and in use|\b503\b", msg))
                entry.update({"ok": False, "busy": busy, "error": msg[:400]})
            entry["elapsed_ms"] = int((_t.monotonic() - t0) * 1000)
            results.append(entry)

    if cfg["provider"] != "none":
        _probe_group(cfg, "primary")
    if fb:
        _probe_group(fb, "fallback")
    first_ok = next((r for r in results if r.get("ok")), None)
    if first_ok:
        _LAST_USED[first_ok["base_url"]] = first_ok["model"]
        _ACTIVE_STATE.update({"role": first_ok["role"], "model": first_ok["model"], "base_url": first_ok["base_url"]})
    return {"ok": any(r.get("ok") for r in results), "results": results}


def ollama_healthy(cfg: dict) -> bool:
    try:
        with urllib.request.urlopen(cfg.get("base_url", "http://127.0.0.1:11434") + "/api/tags", timeout=2) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def ollama_default_model(cfg: dict) -> str:
    try:
        with urllib.request.urlopen(cfg["base_url"] + "/api/tags", timeout=4) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        models = [m.get("name") for m in data.get("models", []) if m.get("name")]
        return models[0] if models else ""
    except Exception:  # noqa: BLE001
        return ""


def status(settings: dict | None = None) -> dict:
    cfg = resolve(settings)
    fb = resolve_fallback(settings)
    usable = cfg["provider"] != "none" or bool(fb)
    detail = ""
    if not usable:
        detail = (
            "No model configured. Packet generation falls back to templates + your boilerplate answers, "
            "which is still faster than typing everything. Set an API key in Settings to enable drafting."
        )
    elif cfg["provider"] == "ollama":
        detail = "local" if ollama_healthy(cfg) else "configured but not reachable right now"

    primary_models = cfg.get("models") or ([cfg["model"]] if cfg.get("model") else [])
    active_role = _ACTIVE_STATE.get("role", "")
    active_model = _ACTIVE_STATE.get("model", "") or _LAST_USED.get(cfg["base_url"], "")
    active_base = _ACTIVE_STATE.get("base_url", "")
    if not active_model and primary_models:
        active_role = "primary"
        active_model = primary_models[0]
        active_base = cfg["base_url"]
    elif not active_model and fb and fb.get("model"):
        active_role = "fallback"
        active_model = fb["model"]
        active_base = fb["base_url"]

    return {
        "provider": cfg["provider"],
        "model": ", ".join(primary_models) or cfg["model"],
        "models": primary_models,
        "active_model": active_model,
        "active_role": active_role,
        "active_base_url": active_base,
        "active_confirmed": bool(_ACTIVE_STATE.get("model")),
        "base_url": cfg["base_url"],
        "fallback": {
            "base_url": fb["base_url"],
            "model": ", ".join(fb.get("models") or []) or fb.get("model", ""),
            "models": fb.get("models") or [],
        } if fb else None,
        "usable": usable,
        "detail": detail,
        "has_key": bool(cfg["api_key"]),
    }


def _repair_json(text: str) -> Any | None:
    """Salvage a truncated JSON answer instead of throwing the whole call away.

    Reasoning models run out of output budget in the middle of long JSON objects
    far more often than people expect, and the cost of that call was already paid.
    """
    t = (text or "").strip()
    if not t:
        return None
    closers = {"{": "}", "[": "]"}
    stack: list[str] = []
    in_string = esc = False
    cuts: list[tuple[int, list[str]]] = []
    for i, ch in enumerate(t):
        if in_string:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in closers:
            stack.append(closers[ch])
        elif ch in "}]":
            if stack and stack[-1] == ch:
                stack.pop()
            if stack:
                cuts.append((i, list(stack)))
    for i, open_stack in reversed(cuts[-60:]):
        fragment = t[: i + 1].rstrip().rstrip(",") + "".join(reversed(open_stack))
        try:
            return json.loads(fragment)
        except ValueError:
            continue
    return None


def _extract_json(text: str) -> Any:
    """Models wrap JSON in prose or ``` fences far more often than documented."""
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"```\s*$", "", t)
    try:
        return json.loads(t)
    except ValueError:
        pass
    start = min([i for i in (t.find("{"), t.find("[")) if i >= 0], default=-1)
    end = max(t.rfind("}"), t.rfind("]"))
    if start >= 0 and end > start:
        chunk = t[start : end + 1]
        for candidate in (chunk, re.sub(r",\s*([}\]])", r"\1", chunk)):
            try:
                return json.loads(candidate)
            except ValueError:
                continue
    repaired = _repair_json(t)
    if repaired is not None:
        return repaired
    raise LLMError("model did not return parseable JSON")


def _strip_schema_meta(node: Any, for_gemini: bool = False) -> Any:
    """Clone a JSON schema dict, dropping metadata keys unsupported by specific providers."""
    if isinstance(node, list):
        return [_strip_schema_meta(x, for_gemini=for_gemini) for x in node]
    if not isinstance(node, dict):
        return node
    skip = {"$schema", "title"}
    if for_gemini:
        skip = skip | {"additionalProperties", "default"}
    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in skip:
            continue
        if k == "type" and isinstance(v, list):
            non_null = [t for t in v if t != "null"]
            out["type"] = non_null[0] if non_null else "string"
            if for_gemini and "null" in v:
                out["nullable"] = True
        else:
            out[k] = _strip_schema_meta(v, for_gemini=for_gemini)
    return out


def _openai_chat(
    cfg: dict,
    system: str,
    user: str,
    expect_json: bool,
    image_data_url: str | None = None,
    json_schema: dict | None = None,
) -> str:
    """POST to an OpenAI-compatible endpoint, degrading gracefully.

    Gateways disagree about which optional fields they accept: some 400 on
    `response_format` (or `json_schema`), some on `temperature`, and reasoning models
    either want an explicit "think less" flag or spend the entire output budget thinking
    and return an empty answer. A red 400 in the dashboard is otherwise a mystery to the user.
    """
    user_content: Any = (
        [{"type": "text", "text": user}, {"type": "image_url", "image_url": {"url": image_data_url}}]
        if image_data_url
        else user
    )
    base = {
        "model": cfg["model"],
        "max_tokens": cfg["max_tokens"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user_content}],
        "temperature": cfg["temperature"],
    }
    if expect_json:
        base["response_format"] = {"type": "json_object"}

    strict_base: dict | None = None
    if expect_json and isinstance(json_schema, dict) and json_schema:
        schema_name = re.sub(r"[^a-zA-Z0-9_-]", "_", str(json_schema.get("title") or "response"))[:64] or "response"
        strict_base = {
            **base,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": _strip_schema_meta(json_schema, for_gemini=False),
                },
            },
        }

    no_format = {k: v for k, v in base.items() if k != "response_format"}
    variants: list[dict] = []
    if strict_base is not None:
        if cfg.get("no_thinking"):
            variants.append({**strict_base, "enable_thinking": False,
                             "chat_template_kwargs": {"enable_thinking": False}})
        variants.append(strict_base)
    if cfg.get("no_thinking"):
        # Two spellings of "stop thinking out loud", because gateways disagree: some
        # take enable_thinking at the top level, vLLM-style servers want it inside
        # chat_template_kwargs. Servers that do not know the field ignore it, and a
        # 400 simply moves on to the next variant below.
        variants.append({**base, "enable_thinking": False,
                         "chat_template_kwargs": {"enable_thinking": False}})
    variants += [base, no_format, {k: v for k, v in no_format.items() if k != "temperature"},
                 {**no_format, "enable_thinking": False}]
    if image_data_url and not cfg.get("require_image"):
        # Fallback without image in case the model/gateway rejects multimodal content
        variants.append({**no_format, "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]})

    last: LLMError | None = None
    i = 0
    while i < len(variants):
        payload = variants[i]
        i += 1
        try:
            data = _post(cfg["base_url"] + "/chat/completions", payload,
                         {"authorization": f"Bearer {cfg['api_key']}"})
        except LLMError as exc:
            last = exc
            continue
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or choice.get("delta") or {}
        text = (msg.get("content") or "").strip()
        finish = choice.get("finish_reason") or data.get("stop_reason") or ""
        if text and finish != "length":
            return text
        if text and finish == "length":
            # The answer was cut off -- usually the thinking, not the writing, ate
            # the budget. Ask for more room, then ask it not to think out loud.
            roomier = dict(payload)
            roomier["max_tokens"] = min(16000, int(payload.get("max_tokens") or 0) * 3 or 12000)
            variants.append(roomier)
            variants.append({**roomier, "enable_thinking": False})
            last = LLMError(
                f"{cfg['model']} ran out of output tokens mid-answer at "
                f"{payload.get('max_tokens')} tokens. Raise Max tokens in Settings → Writing "
                "model, or use a model that does not reason out loud."
            )
            continue
        if msg.get("reasoning_content"):
            bigger = dict(payload)
            bigger["max_tokens"] = min(16000, max(8000, int(cfg["max_tokens"]) * 2))
            bigger["enable_thinking"] = False
            variants.append(bigger)
            last = LLMError("the model spent the whole budget reasoning and returned no answer")
            continue
        last = last or LLMError(f"empty completion from {cfg['base_url']}")
    raise last or LLMError(f"no usable response from {cfg['base_url']}")


def _parse_data_url(data_url: str | None) -> tuple[str, str] | None:
    """Return (mime_type, base64_data) from a `data:image/...;base64,...` URL."""
    if not data_url or not isinstance(data_url, str):
        return None
    m = re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,(.+)$", data_url.strip(), re.S)
    if not m:
        return None
    return m.group(1), m.group(2)


def model_list(value: Any) -> list[str]:
    """`"Fast-Model-A, Big-Model-B"` -> both names, in order, de-duplicated."""
    out: list[str] = []
    for part in str(value or "").split(","):
        name = part.strip()
        if name and name.lower() not in {m.lower() for m in out}:
            out.append(name)
    return out


_LOADED_CACHE: dict[str, tuple[float, set[str]]] = {}
_LAST_USED: dict[str, str] = {}
_ACTIVE_STATE: dict[str, str] = {}


def loaded_models(cfg: dict, ttl: float = 30.0) -> set[str]:
    """Lower-cased ids the OpenAI-compatible gateway reports as currently loaded.

    Single-GPU gateways (vLLM/llama-swap style) keep one model resident and answer
    503 `model_busy` for the others, so trying the loaded one first saves a round trip.
    Returns an empty set when the server does not expose load status.
    """
    import time as _t
    if cfg.get("provider") != "openai" or not cfg.get("base_url"):
        return set()
    key = cfg["base_url"]
    hit = _LOADED_CACHE.get(key)
    if hit and _t.monotonic() - hit[0] < ttl:
        return hit[1]
    loaded: set[str] = set()
    try:
        req = urllib.request.Request(
            cfg["base_url"] + "/models",
            headers={"authorization": f"Bearer {cfg.get('api_key', '')}", "user-agent": USER_AGENT,
                     "accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
        for m in data.get("data", []) or []:
            st = m.get("status")
            val = (st.get("value") if isinstance(st, dict) else st) or ""
            if str(val).lower() in ("loaded", "running", "ready", "active") and m.get("id"):
                loaded.add(str(m["id"]).lower())
    except Exception:  # noqa: BLE001 - load status is a hint, never a requirement
        loaded = set()
    _LOADED_CACHE[key] = (_t.monotonic(), loaded)
    return loaded


def ordered_models(cfg: dict) -> list[str]:
    models = cfg.get("models") or model_list(cfg.get("model"))
    if len(models) < 2:
        return models
    loaded = loaded_models(cfg)
    if not loaded:
        return models
    return [m for m in models if m.lower() in loaded] + [m for m in models if m.lower() not in loaded]


def _run_group(group_cfg: dict, role: str, system: str, user: str, expect_json: bool,
               image_data_url: str | None, json_schema: dict | None, cache_system: bool) -> Any:
    models = ordered_models(group_cfg)
    if len(models) <= 1:
        out = _complete_once(group_cfg, system, user, expect_json, image_data_url, json_schema, cache_system)
        _LAST_USED[group_cfg["base_url"]] = group_cfg["model"]
        _ACTIVE_STATE.update({"role": role, "model": group_cfg["model"], "base_url": group_cfg["base_url"]})
        return out
    errors: list[str] = []
    for name in models:
        try:
            out = _complete_once({**group_cfg, "model": name}, system, user, expect_json,
                                 image_data_url, json_schema, cache_system)
            _LAST_USED[group_cfg["base_url"]] = name
            _ACTIVE_STATE.update({"role": role, "model": name, "base_url": group_cfg["base_url"]})
            return out
        except LLMError as exc:
            errors.append(f"{name}: {str(exc)[:220]}")
    raise LLMError(" | ".join(errors))


def complete(
    system: str,
    user: str,
    expect_json: bool = True,
    settings: dict | None = None,
    image_data_url: str | None = None,
    json_schema: dict | None = None,
    cache_system: bool = False,
) -> Any:
    """Run one completion across primary models, failing over automatically to fallback_base_url if set."""
    cfg = resolve(settings)
    fb = resolve_fallback(settings)
    if cfg["provider"] == "none" and not fb:
        raise LLMError("no LLM configured")

    primary_err: LLMError | None = None
    if cfg["provider"] != "none":
        try:
            return _run_group(cfg, "primary", system, user, expect_json, image_data_url, json_schema, cache_system)
        except LLMError as exc:
            primary_err = exc

    if fb:
        try:
            return _run_group(fb, "fallback", system, user, expect_json, image_data_url, json_schema, cache_system)
        except LLMError as fb_exc:
            if primary_err:
                raise LLMError(f"primary failed ({primary_err}) | fallback failed ({fb_exc})") from fb_exc
            raise LLMError(f"fallback failed ({fb_exc})") from fb_exc

    raise primary_err or LLMError("no LLM configured")


def _complete_once(
    cfg: dict,
    system: str,
    user: str,
    expect_json: bool = True,
    image_data_url: str | None = None,
    json_schema: dict | None = None,
    cache_system: bool = False,
) -> Any:
    provider = cfg["provider"]
    if provider == "none":
        raise LLMError("no LLM configured")

    parsed_img = _parse_data_url(image_data_url)
    has_schema = bool(expect_json and isinstance(json_schema, dict) and json_schema)

    if provider in ("openai",):
        text = _openai_chat(
            cfg,
            system,
            user,
            expect_json,
            image_data_url=image_data_url,
            json_schema=json_schema if has_schema else None,
        )
    elif provider == "anthropic":
        def _anthropic_req(use_img: bool, use_schema: bool, use_cache: bool) -> dict:
            content: Any = user
            if use_img and parsed_img:
                mime, b64 = parsed_img
                content = [
                    {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
                    {"type": "text", "text": user},
                ]
            sys_payload: Any = (
                [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
                if use_cache and system
                else system
            )
            body: dict[str, Any] = {
                "model": cfg["model"],
                "max_tokens": cfg["max_tokens"],
                "temperature": cfg["temperature"],
                "system": sys_payload,
                "messages": [{"role": "user", "content": content}],
            }
            if use_schema and json_schema:
                body["tools"] = [
                    {
                        "name": "emit_result",
                        "description": "Return the structured JSON result matching the required schema.",
                        "input_schema": _strip_schema_meta(json_schema, for_gemini=False),
                    }
                ]
                body["tool_choice"] = {"type": "tool", "name": "emit_result"}
            return _post(
                cfg["base_url"] + "/v1/messages",
                body,
                {"x-api-key": cfg["api_key"], "anthropic-version": "2023-06-01"},
            )

        attempts = [(bool(parsed_img), has_schema, bool(cache_system))]
        if has_schema:
            attempts.append((bool(parsed_img), False, bool(cache_system)))
        if cache_system:
            attempts.append((bool(parsed_img), False, False))
        if parsed_img and not cfg.get("require_image"):
            attempts.append((False, False, False))

        data = None
        last_err: LLMError | None = None
        seen_attempts: set[tuple[bool, bool, bool]] = set()
        for use_img, use_schema, use_cache in attempts:
            key = (use_img, use_schema, use_cache)
            if key in seen_attempts:
                continue
            seen_attempts.add(key)
            try:
                data = _anthropic_req(use_img=use_img, use_schema=use_schema, use_cache=use_cache)
                break
            except LLMError as exc:
                last_err = exc
        if data is None:
            raise last_err or LLMError("anthropic request failed")
        for b in data.get("content", []):
            if b.get("type") == "tool_use" and b.get("name") == "emit_result" and isinstance(b.get("input"), dict):
                return b["input"]
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    elif provider == "gemini":
        def _gemini_req(use_img: bool, use_schema: bool) -> dict:
            parts: list[dict[str, Any]] = [{"text": user}]
            if use_img and parsed_img:
                mime, b64 = parsed_img
                parts.append({"inlineData": {"mimeType": mime, "data": b64}})
            gen_cfg: dict[str, Any] = {
                "temperature": cfg["temperature"],
                "maxOutputTokens": cfg["max_tokens"],
            }
            if expect_json:
                gen_cfg["responseMimeType"] = "application/json"
            if use_schema and json_schema:
                gen_cfg["responseSchema"] = _strip_schema_meta(json_schema, for_gemini=True)
            return _post(
                cfg["base_url"] + f"/v1beta/models/{cfg['model']}:generateContent?key={cfg['api_key']}",
                {
                    "systemInstruction": {"parts": [{"text": system}]},
                    "contents": [{"role": "user", "parts": parts}],
                    "generationConfig": gen_cfg,
                },
                {},
            )

        attempts_g = [(bool(parsed_img), has_schema)]
        if has_schema:
            attempts_g.append((bool(parsed_img), False))
        if parsed_img and not cfg.get("require_image"):
            attempts_g.append((False, False))
        data = None
        last_err_g: LLMError | None = None
        seen_g: set[tuple[bool, bool]] = set()
        for use_img, use_schema in attempts_g:
            if (use_img, use_schema) in seen_g:
                continue
            seen_g.add((use_img, use_schema))
            try:
                data = _gemini_req(use_img=use_img, use_schema=use_schema)
                break
            except LLMError as exc:
                last_err_g = exc
        if data is None:
            raise last_err_g or LLMError("gemini request failed")
        cand = (data.get("candidates") or [{}])[0]
        text = "".join(p.get("text", "") for p in (cand.get("content") or {}).get("parts", []))
    elif provider == "ollama":
        def _ollama_req(use_img: bool, use_schema: bool) -> dict:
            user_msg: dict[str, Any] = {"role": "user", "content": user}
            if use_img and parsed_img:
                user_msg["images"] = [parsed_img[1]]
            fmt: Any = ""
            if expect_json:
                fmt = _strip_schema_meta(json_schema, for_gemini=False) if (use_schema and json_schema) else "json"
            return _post(
                cfg["base_url"] + "/api/chat",
                {
                    "model": cfg["model"],
                    "stream": False,
                    "format": fmt,
                    "options": {"temperature": cfg["temperature"]},
                    "messages": [{"role": "system", "content": system}, user_msg],
                },
                {},
                timeout=TIMEOUT * 2,
            )

        attempts_o = [(bool(parsed_img), has_schema)]
        if has_schema:
            attempts_o.append((bool(parsed_img), False))
        if parsed_img and not cfg.get("require_image"):
            attempts_o.append((False, False))
        data = None
        last_err_o: LLMError | None = None
        seen_o: set[tuple[bool, bool]] = set()
        for use_img, use_schema in attempts_o:
            if (use_img, use_schema) in seen_o:
                continue
            seen_o.add((use_img, use_schema))
            try:
                data = _ollama_req(use_img=use_img, use_schema=use_schema)
                break
            except LLMError as exc:
                last_err_o = exc
        if data is None:
            raise last_err_o or LLMError("ollama request failed")
        text = (data.get("message") or {}).get("content") or ""
    else:
        raise LLMError(f"unknown provider {provider!r}")

    if not text.strip():
        raise LLMError("model returned an empty response")
    if expect_json:
        return _extract_json(text)
    return text.strip()
