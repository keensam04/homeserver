"""Unit tests for the ZDR model catalog filter."""

import unittest

from zdr_catalog import filter_model_list, zdr_tool_model_ids


class TestZdrCatalog(unittest.TestCase):
    def test_keeps_only_strict_zdr_tool_models(self) -> None:
        endpoints = [
            {"model_id": "deepseek/flash", "safety_retention": False, "supported_parameters": ["tools", "reasoning"]},
            {"model_id": "google/gemini", "safety_retention": True, "supported_parameters": ["tools"]},
            {"model_id": "cohere/embed", "safety_retention": False, "supported_parameters": []},
            {"model_id": "meta/llama", "safety_retention": False, "supported_parameters": None},
        ]
        self.assertEqual(zdr_tool_model_ids(endpoints), frozenset({"deepseek/flash"}))

    def test_model_allowed_if_any_endpoint_qualifies(self) -> None:
        endpoints = [
            {"model_id": "anthropic/haiku", "safety_retention": True, "supported_parameters": ["tools"]},
            {"model_id": "anthropic/haiku", "safety_retention": False, "supported_parameters": ["tools"]},
        ]
        self.assertEqual(zdr_tool_model_ids(endpoints), frozenset({"anthropic/haiku"}))

    def test_filter_model_list_preserves_metadata(self) -> None:
        payload = {
            "object": "list",
            "data": [
                {"id": "deepseek/flash", "context_length": 1048576},
                {"id": "openai/gpt-4o", "context_length": 128000},
            ],
        }
        filtered = filter_model_list(payload, frozenset({"deepseek/flash"}))
        self.assertEqual(filtered["object"], "list")
        self.assertEqual(filtered["data"], [{"id": "deepseek/flash", "context_length": 1048576}])

    def test_empty_allowlist_returns_no_models(self) -> None:
        payload = {"data": [{"id": "deepseek/flash"}]}
        self.assertEqual(filter_model_list(payload, frozenset())["data"], [])


if __name__ == "__main__":
    unittest.main()
