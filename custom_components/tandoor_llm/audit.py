"""Deterministic library checks: no network, no model. Pure functions over plain dicts."""

from __future__ import annotations

import difflib
import re
from typing import Any

_SPACING = re.compile(r"[\s.\-_/]+")
_FRACTIONS = {0.25: "1/4", 0.5: "1/2", 0.75: "3/4", 0.33: "1/3", 0.67: "2/3", 0.125: "1/8"}
MIN_FUZZY_LENGTH = 5
FUZZY_RATIO = 0.9
HOURS_WORDS = re.compile(r"\b(hours?|hrs?|overnight)\b", re.I)


def normalize(name: str) -> str:
    """Case and spacing-insensitive form of a name."""
    return _SPACING.sub("", (name or "").casefold())


def _singular(key: str) -> str:
    if key.endswith("ies") and len(key) > 4:
        return key[:-3] + "y"
    if key.endswith("es") and len(key) > 4:
        return key[:-2]
    if key.endswith("s") and len(key) > 3:
        return key[:-1]
    return key


def duplicate_groups(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group names that differ only by case, spacing, a plural, or a small typo.

    Every group is a suggestion for a person to confirm, never an instruction.
    """
    parent = {i["id"]: i["id"] for i in items}
    reason: dict[int, str] = {}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int, why: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
            reason.setdefault(ra, why)

    keyed = [(i["id"], normalize(i["name"])) for i in items if normalize(i["name"])]
    by_exact: dict[str, int] = {}
    by_plural: dict[str, int] = {}
    for id_, key in keyed:
        if key in by_exact:
            union(by_exact[key], id_, "same name apart from case or spacing")
        else:
            by_exact[key] = id_
        sing = _singular(key)
        if sing in by_plural:
            union(by_plural[sing], id_, "singular and plural")
        else:
            by_plural[sing] = id_

    buckets: dict[str, list[tuple[int, str]]] = {}
    for id_, key in keyed:
        if len(key) >= MIN_FUZZY_LENGTH:
            buckets.setdefault(key[0], []).append((id_, key))
    for bucket in buckets.values():
        bucket.sort(key=lambda p: len(p[1]))
        for n, (a_id, a) in enumerate(bucket):
            for b_id, b in bucket[n + 1:]:
                if len(b) - len(a) > len(a) * (1 - FUZZY_RATIO) * 2:
                    break  # sorted by length: nothing further can be close enough
                if find(a_id) != find(b_id) and difflib.SequenceMatcher(None, a, b).ratio() >= FUZZY_RATIO:
                    union(a_id, b_id, "probable typo")

    names = {i["id"]: i["name"] for i in items}
    groups: dict[int, list[int]] = {}
    for id_ in parent:
        groups.setdefault(find(id_), []).append(id_)
    return [
        {"reason": reason.get(root, "similar name"),
         "items": [{"id": i, "name": names[i]} for i in sorted(ids)]}
        for root, ids in sorted(groups.items())
        if len(ids) > 1
    ]


def _amount_forms(amount: float) -> list[str]:
    whole, frac = int(amount), round(amount - int(amount), 2)
    forms = [f"{amount:g}"]
    if frac in _FRACTIONS:
        text = _FRACTIONS[frac]
        forms += [text, f"{whole} {text}"] if whole else [text]
    return forms


def repeated_amounts(recipe: dict[str, Any]) -> list[dict[str, Any]]:
    """Steps whose text repeats the amount of an ingredient row they already list."""
    found = []
    for step in recipe.get("steps") or []:
        text = step.get("instruction") or ""
        if not text:
            continue
        for ing in step.get("ingredients") or []:
            if ing.get("is_header") or not ing.get("amount") or not ing.get("unit") or not ing.get("food"):
                continue
            unit = re.escape(str(ing["unit"]))
            food = re.escape(str(ing["food"]).split()[-1])
            for form in _amount_forms(float(ing["amount"])):
                pattern = rf"(?<![\d./]){re.escape(form)}\s*{unit}s?\b(?:\s+of)?(?:\s+[\w'-]+){{0,3}}?\s+{food}"
                if re.search(pattern, text, re.I):
                    found.append({"step_id": step.get("id"), "ingredient_id": ing.get("id"),
                                  "food": ing["food"], "text": f"{form} {ing['unit']}"})
                    break
    return found


def recipe_problems(recipe: dict[str, Any]) -> dict[str, str]:
    """Check one full recipe (slim_recipe shape). Returns {check: detail}."""
    out: dict[str, str] = {}
    servings = recipe.get("servings")
    if servings is None or servings <= 1:
        out["servings_low"] = f"servings is {servings}"
    if re.match(r"\s*servings?\s*:", recipe.get("servings_text") or "", re.I):
        out["servings_text_leftover"] = recipe["servings_text"]
    if not recipe.get("working_time") and not recipe.get("waiting_time"):
        out["no_time"] = "working and waiting time are both 0"
    elif not recipe.get("working_time"):
        out["no_working_time"] = "working time is 0"
    if not recipe.get("source_url"):
        out["no_source"] = "no source URL"
    steps = recipe.get("steps") or []
    if not steps:
        out["no_steps"] = "recipe has no steps"
    empty = [s.get("id") for s in steps if not (s.get("instruction") or "").strip()]
    if empty:
        out["empty_steps"] = f"step ids {empty}"
    if not recipe.get("keywords"):
        out["no_keywords"] = "no keywords"
    if not any(i.get("food") and not i.get("is_header") for s in steps for i in s.get("ingredients") or []):
        out["no_ingredients"] = "no ingredient rows"
    waiting = recipe.get("waiting_time") or 0
    if 0 < waiting < 20 and any(HOURS_WORDS.search(s.get("instruction") or "") for s in steps):
        out["waiting_time_looks_like_hours"] = f"waiting_time is {waiting} but a step mentions hours"
    repeats = repeated_amounts(recipe)
    if repeats:
        out["amount_repeated_in_steps"] = "; ".join(
            f"step {r['step_id']}: {r['text']} {r['food']}" for r in repeats[:5]
        )
    return out


def duplicate_recipes(recipes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Recipes sharing a source URL, or with near-identical titles."""
    groups = duplicate_groups([{"id": r["id"], "name": r["name"]} for r in recipes])
    by_url: dict[str, list[dict[str, Any]]] = {}
    for r in recipes:
        url = (r.get("source_url") or "").strip().rstrip("/").lower()
        if url:
            by_url.setdefault(url, []).append({"id": r["id"], "name": r["name"]})
    seen = {frozenset(i["id"] for i in g["items"]) for g in groups}
    for items in by_url.values():
        if len(items) > 1 and frozenset(i["id"] for i in items) not in seen:
            groups.append({"reason": "same source URL", "items": items})
    return groups
