from __future__ import annotations

import asyncio
import random
from pathlib import Path

import pytest

from rednote2tg_mcp.config import load_config, parse_config_dict
from rednote2tg_mcp.keyword_rules import KeywordRuleEngine, generate_query_from_rule_dict


def _minimal_config_dict() -> dict:
    return {
        "telegram": {
            "bot_token": "123:test-token",
            "channel_id": "@test_channel",
            "admin_user_ids": [10001],
        },
        "sources": {
            "keywords": {
                "rules": [
                    {
                        "name": "item",
                        "weight": 0.7,
                        "rules_path": "config/item_rules.example.yaml",
                    }
                ]
            }
        },
    }


def test_config_defaults_and_env_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XHS_MCP_AUTH_TOKEN", "secret-token")
    monkeypatch.setenv("TELEGRAM_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("XHS_FP_SEED", "987654321")

    cfg = parse_config_dict(_minimal_config_dict())
    assert cfg.keywords.max_results_cycle == (40, 40, 20, 40, 60)
    assert cfg.publishing.notes_per_run == 6
    assert cfg.publishing.preserve_xsec_token is True
    assert cfg.xhs_mcp.auth_token == "secret-token"
    assert cfg.xhs_mcp.fallback_fp_seed == 987654321
    assert cfg.telegram.proxy == "http://127.0.0.1:7890"


def test_config_example_yaml_loads_cleanly() -> None:
    cfg = load_config(Path("config/config.example.yaml"))
    assert cfg.keywords.max_results_cycle == (40, 40, 20, 40, 60)
    assert cfg.publishing.preserve_xsec_token is True
    assert len(cfg.keywords.rules) == 2


def test_config_validation_rejects_bad_cycle() -> None:
    raw = _minimal_config_dict()
    raw["sources"]["keywords"]["max_results_cycle"] = [0, 100]
    with pytest.raises(ValueError, match="between 1 and 80"):
        parse_config_dict(raw)


def test_keyword_rule_generation_and_max_total_length_trimming() -> None:
    rule = {
        "joiner": " ",
        "length_weights": {5: 1.0},
        "required_pools": [["穿搭"], ["春季"]],
        "optional_groups": {
            "attr": {"weight": 1.0, "pools": [["简约"], ["复古"], ["白色"]]},
            "brand": {"weight": 100.0, "max_total_length": 4, "pools": [["zara"]]},
        },
        "time_weights": {"one_week": 1.0},
    }
    q = generate_query_from_rule_dict("item", rule, random.Random(42))
    assert q.rule_name == "item"
    assert q.publish_time == "一周内"
    parts = q.keyword.split(" ")
    # target_len=5 still picks brand, then trims final output to max_total_length=4 keeping required+brand
    assert len(parts) == 4
    assert "穿搭" in parts and "春季" in parts and "zara" in parts


def test_legacy_numeric_filters_and_relative_rule_path(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "my_rules.yaml").write_text(
        "joiner: ' '\nlength_weights:\n  2: 1.0\nrequired_pools:\n  - ['鞋']\n  - ['蕾丝']\ntime_weights:\n  unlimited: 1.0\n",
        encoding="utf-8",
    )
    cfg_file = cfg_dir / "config.yaml"
    cfg_file.write_text(
        """
telegram:
  bot_token: "1:t"
  channel_id: "@c"
sources:
  keywords:
    rules:
      - name: "item"
        weight: 1.0
        rules_path: "my_rules.yaml"
    sort_type: 0
    note_type: 2
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.keywords.sort_by == "综合"
    assert cfg.keywords.note_type == "图文"
    assert Path(cfg.keywords.rules[0].rules_path).exists()


def test_keyword_rule_engine_loads_local_files() -> None:
    cfg = load_config(Path("config/config.example.yaml"))
    engine = KeywordRuleEngine(cfg.keywords, rng=random.Random(7))

    async def _run():
        loaded = await engine.preload_all()
        assert len(loaded) == 2
        q = await engine.generate_query()
        assert q.keyword.strip() != ""
        assert q.publish_time in {"不限", "一天内", "一周内", "半年内"}

    asyncio.run(_run())
