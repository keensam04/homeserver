"""Thin OpenAI-compatible reversible-masking proxy for OpenRouter.

Listens on 0.0.0.0:4000 (published to 127.0.0.1:4000 in Compose), requires
LLM_PROXY_API_KEY, masks PII/secrets before forwarding to OpenRouter with
ZDR routing enforced, and restores placeholders in both JSON and SSE streams.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, AsyncIterator

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from masker import MaskSession, StreamUnmasker
from zdr_catalog import filter_model_list, zdr_tool_model_ids

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("llm-guard-proxy")

UPSTREAM_BASE = os.environ.get("UPSTREAM_BASE_URL", "https://openrouter.ai/api/v1").rstrip("/")
UPSTREAM_API_KEY = os.environ["OPENROUTER_API_KEY"]
PROXY_API_KEY = os.environ["LLM_PROXY_API_KEY"]
ENFORCE_ZDR = os.environ.get("ENFORCE_ZDR", "true").lower() in ("1", "true", "yes")
REQUEST_TIMEOUT = float(os.environ.get("REQUEST_TIMEOUT", "300"))
ZDR_CATALOG_TTL = float(os.environ.get("ZDR_CATALOG_TTL", "900"))

_HOP_BY_HOP = frozenset({
    "host", "content-length", "transfer-encoding", "connection",
    "keep-alive", "accept-encoding", "authorization",
})

_client: httpx.AsyncClient | None = None
_models_cache: tuple[float, dict[str, Any]] | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=15.0))
    return _client


def _authorized(request: Request) -> bool:
    auth = request.headers.get("authorization", "")
    return auth == f"Bearer {PROXY_API_KEY}"


def _upstream_headers(request: Request) -> dict[str, str]:
    headers = {
        k: v for k, v in request.headers.items() if k.lower() not in _HOP_BY_HOP
    }
    headers["authorization"] = f"Bearer {UPSTREAM_API_KEY}"
    return headers


def _inject_zdr(payload: dict[str, Any]) -> dict[str, Any]:
    if not ENFORCE_ZDR:
        return payload
    provider = dict(payload.get("provider") or {})
    provider["data_collection"] = "deny"
    provider["zdr"] = True
    out = dict(payload)
    out["provider"] = provider
    return out


async def health(_request: Request) -> Response:
    return JSONResponse({"status": "ok"})


async def _stream_unmasked_sse(
    resp: httpx.Response, session: MaskSession, t0: float
) -> AsyncIterator[bytes]:
    unmaskers: dict[tuple[int, str], StreamUnmasker] = {}

    def _get_unmasker(key: tuple[int, str]) -> StreamUnmasker:
        u = unmaskers.get(key)
        if u is None:
            u = StreamUnmasker(session)
            unmaskers[key] = u
        return u

    try:
        async for line in resp.aiter_lines():
            if not line.startswith("data: "):
                yield (line + "\n").encode("utf-8")
                continue
            data_str = line[6:]
            if data_str.strip() == "[DONE]":
                # Flush any buffered tails before [DONE]
                for (idx, field), u in unmaskers.items():
                    tail = u.flush()
                    if tail:
                        flush_chunk = _make_flush_chunk(idx, field, tail)
                        yield f"data: {json.dumps(flush_chunk)}\n\n".encode("utf-8")
                yield b"data: [DONE]\n\n"
                continue
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                yield (line + "\n").encode("utf-8")
                continue

            choices = chunk.get("choices")
            if isinstance(choices, list):
                for choice in choices:
                    if not isinstance(choice, dict):
                        continue
                    c_idx = int(choice.get("index", 0))
                    delta = choice.get("delta")
                    if not isinstance(delta, dict):
                        continue
                    for field in ("content", "reasoning", "reasoning_content"):
                        if isinstance(delta.get(field), str):
                            delta[field] = _get_unmasker((c_idx, field)).feed(delta[field])
                    if isinstance(delta.get("tool_calls"), list):
                        for tc in delta["tool_calls"]:
                            if not isinstance(tc, dict):
                                continue
                            tc_idx = int(tc.get("index", 0))
                            fn = tc.get("function")
                            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                                fn["arguments"] = _get_unmasker(
                                    (c_idx, f"tc:{tc_idx}")
                                ).feed(fn["arguments"])
            yield f"data: {json.dumps(chunk)}\n".encode("utf-8")
    finally:
        await resp.aclose()
        log.info(
            "POST /v1/chat/completions stream status=%d ms=%d masked=%s images=%d",
            resp.status_code,
            int((time.monotonic() - t0) * 1000),
            dict(session.counts),
            session.image_count,
        )


def _make_flush_chunk(choice_idx: int, field: str, tail: str) -> dict[str, Any]:
    if field.startswith("tc:"):
        tc_idx = int(field[3:])
        delta: dict[str, Any] = {"tool_calls": [{"index": tc_idx, "function": {"arguments": tail}}]}
    else:
        delta = {field: tail}
    return {"object": "chat.completion.chunk", "choices": [{"index": choice_idx, "delta": delta}]}


async def chat_completions(request: Request) -> Response:
    if not _authorized(request):
        return JSONResponse({"error": {"message": "Unauthorized"}}, status_code=401)
    t0 = time.monotonic()
    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"error": {"message": "Invalid JSON body"}}, status_code=400)

    session = MaskSession()
    masked_payload = _inject_zdr(session.mask_messages(payload))
    is_stream = bool(masked_payload.get("stream"))
    url = f"{UPSTREAM_BASE}/chat/completions"
    headers = _upstream_headers(request)
    headers["content-type"] = "application/json"
    client = _get_client()

    if is_stream:
        req = client.build_request("POST", url, headers=headers, json=masked_payload)
        resp = await client.send(req, stream=True)
        if resp.status_code != 200:
            body = await resp.aread()
            await resp.aclose()
            log.warning("POST /v1/chat/completions stream error status=%d", resp.status_code)
            return Response(
                content=body,
                status_code=resp.status_code,
                media_type=resp.headers.get("content-type", "application/json"),
            )
        return StreamingResponse(
            _stream_unmasked_sse(resp, session, t0),
            status_code=200,
            media_type="text/event-stream",
        )

    resp = await client.post(url, headers=headers, json=masked_payload)
    log.info(
        "POST /v1/chat/completions status=%d ms=%d masked=%s images=%d",
        resp.status_code,
        int((time.monotonic() - t0) * 1000),
        dict(session.counts),
        session.image_count,
    )
    if resp.status_code == 200:
        try:
            data = session.unmask_response(resp.json())
            return JSONResponse(data, status_code=200)
        except Exception:
            pass
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "application/json"),
    )


async def _fetch_zdr_model_list() -> dict[str, Any]:
    # Authenticated calls return only what the account's privacy settings
    # allow (e.g. "Verified ZDR only"), which the public ZDR list cannot express.
    client = _get_client()
    headers = {"authorization": f"Bearer {UPSTREAM_API_KEY}"}
    endpoints_resp, models_resp = await asyncio.gather(
        client.get(f"{UPSTREAM_BASE}/endpoints/zdr", headers=headers),
        client.get(f"{UPSTREAM_BASE}/models", headers=headers),
    )
    endpoints_resp.raise_for_status()
    models_resp.raise_for_status()
    allowed = zdr_tool_model_ids(endpoints_resp.json()["data"])
    return filter_model_list(models_resp.json(), allowed)


async def list_models(request: Request) -> Response:
    """Serve OpenRouter's model list narrowed to live ZDR, tool-capable models.

    Fails closed: if OpenRouter cannot be reached and nothing is cached, return
    an error rather than the unfiltered list.
    """
    if not _authorized(request):
        return JSONResponse({"error": {"message": "Unauthorized"}}, status_code=401)
    global _models_cache
    now = time.monotonic()
    if _models_cache is None or now - _models_cache[0] > ZDR_CATALOG_TTL:
        try:
            _models_cache = (now, await _fetch_zdr_model_list())
            log.info("GET /v1/models refreshed zdr_models=%d", len(_models_cache[1]["data"]))
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            if _models_cache is None:
                log.warning("GET /v1/models refresh failed, no cache: %s", type(exc).__name__)
                return JSONResponse(
                    {"error": {"message": "ZDR model catalog unavailable"}}, status_code=502
                )
            log.warning("GET /v1/models refresh failed, serving stale: %s", type(exc).__name__)
    return JSONResponse(_models_cache[1])


async def passthrough(request: Request) -> Response:
    if not _authorized(request):
        return JSONResponse({"error": {"message": "Unauthorized"}}, status_code=401)
    path = request.path_params["path"]
    url = f"{UPSTREAM_BASE}/{path}"
    if request.url.query:
        url = f"{url}?{request.url.query}"
    body = await request.body()
    resp = await _get_client().request(
        request.method, url, headers=_upstream_headers(request), content=body
    )
    return Response(
        content=resp.content,
        status_code=resp.status_code,
        media_type=resp.headers.get("content-type", "application/json"),
    )


app = Starlette(
    routes=[
        Route("/health", health, methods=["GET"]),
        Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        Route("/v1/models", list_models, methods=["GET"]),
        Route("/v1/{path:path}", passthrough, methods=["GET", "POST", "PUT", "DELETE"]),
    ]
)
