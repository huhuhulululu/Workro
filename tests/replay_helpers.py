"""Shared replay fixture helpers."""

import json
from pathlib import Path

REPLAY_READINGS_MAP = {
    "lanes": {
        "codex": {"group": "openai", "required_windows": ["5h", "7d"]},
        "grok": {"group": "xai", "required_windows": ["7d"]},
        "agy": {"group": "google", "required_windows": ["5h", "7d"]},
        "claude": {"group": "anthropic", "required_windows": ["5h", "7d"]},
        "cursor": {"group": "cursor", "required_windows": ["cursor_models"]},
        "anthropic": {"group": "anthropic"},
        "openai": {"group": "openai"},
        "gemini": {"group": "google"},
    },
    "providers": {
        "provider-a": {
            "lane": "provider-a",
            "family": "openai",
            "group": "group-a",
            "paid": True,
        },
    },
    "valid": True,
}


def load_replay_fixture(name):
    data = json.loads((Path(__file__).parent / "fixtures" / "replay" / (name + ".json")).read_text())
    config = data.setdefault("config", {})
    config.setdefault("readings_map", REPLAY_READINGS_MAP)
    routing = config.get("routing")
    if isinstance(routing, dict):
        routing.setdefault(
            "model_tiers",
            {"gpt-5.4": "L", "grok-4": "L", "gemini-2.5-pro": "L", "claude-sonnet-4-6": "L"},
        )
    return data