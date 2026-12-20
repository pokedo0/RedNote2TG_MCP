from __future__ import annotations

import logging
import random
from pathlib import Path
from typing import Any

import aiohttp
import yaml

from rednote2tg_mcp.config import KeywordRuleEntry, KeywordSourceConfig
from rednote2tg_mcp.models import GeneratedQuery

logger = logging.getLogger(__name__)

_REMOTE_HEADERS = {"User-Agent": "RedNote2Tg_MCP/0.1"}

TIME_KEY_TO_PUBLISH_TIME = {
    "unlimited": "不限",
    "one_day": "一天内",
    "one_week": "一周内",
    "half_year": "半年内",
    # Also accept direct Chinese labels in rule files
    "不限": "不限",
    "一天内": "一天内",
    "一周内": "一周内",
    "半年内": "半年内",
}


def _weighted_choice(rng: random.Random, weights: dict[Any, float]) -> Any:
    items = [(k, float(v)) for k, v in weights.items() if float(v) > 0]
    total = sum(v for _, v in items)
    if total <= 0:
        raise ValueError("weights must sum to > 0")
    roll = rng.random() * total
    acc = 0.0
    for key, w in items:
        acc += w
        if roll <= acc:
            return key
    return items[-1][0]


def _pool_terms(pool: Any) -> list[str]:
    if isinstance(pool, str):
        t = pool.strip()
        return [t] if t else []
    if isinstance(pool, list):
        return [str(x).strip() for x in pool if str(x).strip()]
    return []


def _choose_unique_term(rng: random.Random, pool: Any, selected: set[str]) -> str:
    available = [t for t in _pool_terms(pool) if t not in selected]
    if not available:
        return ""
    return rng.choice(available)


def validate_rule_dict(rule_name: str, rules: dict[str, Any]) -> None:
    if not isinstance(rules, dict):
        raise ValueError(f"keyword rule '{rule_name}' must be a YAML mapping")
    required_pools = rules.get("required_pools") or []
    if not isinstance(required_pools, list) or not required_pools:
        raise ValueError(f"keyword rule '{rule_name}' requires non-empty required_pools")

    length_weights = rules.get("length_weights") or {len(required_pools): 1.0}
    if not isinstance(length_weights, dict) or not length_weights:
        raise ValueError(f"keyword rule '{rule_name}' requires non-empty length_weights")
    min_len = min(int(k) for k in length_weights.keys())
    if min_len < len(required_pools):
        raise ValueError(
            f"keyword rule '{rule_name}': min length_weights ({min_len}) < required_pools ({len(required_pools)})"
        )

    optional_groups = rules.get("optional_groups") or {}
    if optional_groups:
        if not isinstance(optional_groups, dict):
            raise ValueError(f"keyword rule '{rule_name}': optional_groups must be a mapping")
        for gname, gcfg in optional_groups.items():
            if not isinstance(gcfg, dict):
                raise ValueError(f"keyword rule '{rule_name}': optional_groups.{gname} must be a mapping")
            max_len = gcfg.get("max_total_length")
            if max_len is not None and int(max_len) <= len(required_pools):
                raise ValueError(
                    f"keyword rule '{rule_name}': optional_groups.{gname}.max_total_length must be > required_pools count"
                )


def _apply_max_total_length_constraints(
    selected_terms: list[str],
    selected_max_lengths: list[int | None],
    required_count: int,
) -> list[str]:
    """Match original RedNote2TG semantics: if a constrained group (e.g. brands) is picked,
    trim final length down to min(max_total_length) while keeping required and constrained terms."""
    active_limits = [
        limit for limit in selected_max_lengths[required_count:] if limit is not None
    ]
    if not active_limits:
        return selected_terms

    max_total_length = min(active_limits)
    if len(selected_terms) <= max_total_length:
        return selected_terms

    constrained_indexes = {
        idx
        for idx, limit in enumerate(selected_max_lengths)
        if idx >= required_count and limit is not None
    }
    trimmed = list(selected_terms[:required_count])
    for idx in range(required_count, len(selected_terms)):
        if idx in constrained_indexes:
            trimmed.append(selected_terms[idx])
            continue
        remaining_constrained = sum(1 for c_idx in constrained_indexes if c_idx > idx)
        if len(trimmed) + remaining_constrained < max_total_length:
            trimmed.append(selected_terms[idx])
    return trimmed


def generate_query_from_rule_dict(
    rule_name: str,
    rules: dict[str, Any],
    rng: random.Random | None = None,
) -> GeneratedQuery:
    validate_rule_dict(rule_name, rules)
    r = rng or random.Random()
    joiner = str(rules.get("joiner", " "))
    length_weights = rules.get("length_weights") or {3: 1.0}
    target_len = int(_weighted_choice(r, length_weights))

    terms: list[str] = []
    term_max_lengths: list[int | None] = []
    required_pools = rules.get("required_pools") or []
    for pool in required_pools:
        picked = _choose_unique_term(r, pool, set(terms))
        if picked:
            terms.append(picked)
            term_max_lengths.append(None)
    required_count = len(terms)

    optional_groups = rules.get("optional_groups") or {}
    used_pools: set[tuple[str, int]] = set()
    guard = 0
    while len(terms) < target_len and optional_groups and guard < 40:
        guard += 1
        selected_set = set(terms)
        eligible: dict[str, float] = {}
        for gname, gcfg in optional_groups.items():
            if not isinstance(gcfg, dict):
                continue
            pools = gcfg.get("pools") or []
            available_indices = [
                idx
                for idx in range(len(pools))
                if (gname, idx) not in used_pools
                and any(t not in selected_set for t in _pool_terms(pools[idx]))
            ]
            weight = float(gcfg.get("weight", 0))
            if available_indices and weight > 0:
                eligible[gname] = weight
        if not eligible:
            break
        chosen_group = _weighted_choice(r, eligible)
        gcfg = optional_groups[chosen_group]
        pools = gcfg.get("pools") or []
        avail = [
            idx
            for idx in range(len(pools))
            if (chosen_group, idx) not in used_pools
            and any(t not in selected_set for t in _pool_terms(pools[idx]))
        ]
        idx = r.choice(avail)
        used_pools.add((chosen_group, idx))
        picked = _choose_unique_term(r, pools[idx], selected_set)
        if picked:
            max_len_raw = gcfg.get("max_total_length")
            terms.append(picked)
            term_max_lengths.append(int(max_len_raw) if max_len_raw is not None else None)

    terms = _apply_max_total_length_constraints(terms, term_max_lengths, required_count)
    if not terms:
        raise ValueError(f"keyword rule '{rule_name}' produced an empty keyword")

    time_weights = rules.get("time_weights") or {"unlimited": 1.0}
    time_key = str(_weighted_choice(r, time_weights)).strip()
    publish_time = TIME_KEY_TO_PUBLISH_TIME.get(time_key, "不限")

    return GeneratedQuery(
        rule_name=rule_name,
        keyword=joiner.join(terms),
        publish_time=publish_time,
    )


class KeywordRuleEngine:
    """Loads local or remote YAML keyword rule files and generates weighted search queries."""

    def __init__(
        self,
        config: KeywordSourceConfig,
        *,
        rng: random.Random | None = None,
    ) -> None:
        self._config = config
        self._rng = rng or random.Random()
        self._cache: dict[str, dict[str, Any]] = {}

    def update_config(
        self,
        config: KeywordSourceConfig,
        *,
        preloaded_cache: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._config = config
        if preloaded_cache is not None:
            self._cache = dict(preloaded_cache)
        else:
            self._cache.clear()

    def clear_cache(self) -> None:
        self._cache.clear()

    async def _fetch_rule_fresh(self, entry: KeywordRuleEntry) -> dict[str, Any]:
        if entry.rules_path.startswith(("http://", "https://")):
            timeout = aiohttp.ClientTimeout(total=self._config.remote_fetch_timeout_seconds)
            async with aiohttp.ClientSession(timeout=timeout, headers=_REMOTE_HEADERS) as session:
                async with session.get(entry.rules_path) as resp:
                    resp.raise_for_status()
                    text = await resp.text(encoding="utf-8")
        else:
            path = Path(entry.rules_path)
            if not path.exists():
                raise FileNotFoundError(f"keyword rule file not found: {path}")
            text = path.read_text(encoding="utf-8")

        parsed = yaml.safe_load(text)
        validate_rule_dict(entry.name, parsed)
        return parsed

    async def _load_rule(self, entry: KeywordRuleEntry, *, force_refresh: bool = False) -> dict[str, Any]:
        if not force_refresh and entry.rules_path in self._cache:
            return self._cache[entry.rules_path]

        try:
            parsed = await self._fetch_rule_fresh(entry)
            self._cache[entry.rules_path] = parsed
            return parsed
        except Exception as exc:
            if not force_refresh and entry.rules_path in self._cache:
                logger.warning(
                    "远程规则刷新失败，继续使用缓存兜底 (rule=%s): %s", entry.name, exc
                )
                return self._cache[entry.rules_path]
            raise

    async def preload_all(self, *, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
        loaded: dict[str, dict[str, Any]] = {}
        for entry in self._config.rules:
            loaded[entry.rules_path] = await self._load_rule(entry, force_refresh=force_refresh)
        return loaded

    async def generate_query(self) -> GeneratedQuery:
        weights = {entry.name: entry.weight for entry in self._config.rules}
        chosen_name = _weighted_choice(self._rng, weights)
        entry = next(e for e in self._config.rules if e.name == chosen_name)
        rule_dict = await self._load_rule(entry)
        return generate_query_from_rule_dict(entry.name, rule_dict, self._rng)
