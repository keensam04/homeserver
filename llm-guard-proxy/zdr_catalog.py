"""Pure helpers that narrow OpenRouter's model list to ZDR, tool-capable models."""

from __future__ import annotations

from typing import Any


def zdr_tool_model_ids(endpoints: list[dict[str, Any]]) -> frozenset[str]:
    """Model IDs with at least one strict-ZDR endpoint that accepts tool calls.

    Safety Retention endpoints are excluded to match an account that turns all
    Safety Retention exceptions off. Tool support is required because Hermes
    is an agent; embeddings, rerankers and plain-completion models drop out.
    """
    return frozenset(
        endpoint["model_id"]
        for endpoint in endpoints
        if not endpoint.get("safety_retention")
        and "tools" in (endpoint.get("supported_parameters") or [])
    )


def filter_model_list(models_payload: dict[str, Any], allowed: frozenset[str]) -> dict[str, Any]:
    """Return an OpenAI-style /models payload keeping only allowed model IDs."""
    models = models_payload.get("data") or []
    return {**models_payload, "data": [m for m in models if m.get("id") in allowed]}
