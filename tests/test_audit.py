"""Audit rules and the bulk/step-edit client methods."""
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))
from custom_components.tandoor_llm import audit  # noqa: E402
from custom_components.tandoor_llm.tandoor_client import (  # noqa: E402
    TandoorClient,
    ValidationError,
)


def ing(id_, food, amount=0, unit=None, header=False):
    return {"id": id_, "food": food, "unit": unit, "amount": amount, "note": None, "is_header": header}


def recipe(**kw):
    base = {
        "id": 1, "name": "Soup", "servings": 4, "servings_text": None, "working_time": 10,
        "waiting_time": 5, "source_url": "http://x", "keywords": ["dinner"],
        "steps": [{"id": 7, "instruction": "Cook.", "ingredients": [ing(1, "onion", 1)]}],
    }
    return {**base, **kw}


def test_duplicate_groups_find_case_plural_and_typo_but_not_unrelated():
    items = [{"id": i, "name": n} for i, n in enumerate(
        ["Sea Salt", "sea  salt", "tomato", "tomatoes", "mozzarella", "mozarella", "butter", "flour"], 1)]
    groups = audit.duplicate_groups(items)
    ids = sorted(sorted(i["id"] for i in g["items"]) for g in groups)
    assert ids == [[1, 2], [3, 4], [5, 6]]


def test_clean_recipe_has_no_problems():
    assert audit.recipe_problems(recipe()) == {}


def test_recipe_problems():
    bad = recipe(servings=1, servings_text="Servings:  servings", working_time=0, waiting_time=0,
                 source_url="", keywords=[])
    assert set(audit.recipe_problems(bad)) == {
        "servings_low", "servings_text_leftover", "no_time", "no_source", "no_keywords"}
    slip = recipe(waiting_time=3, steps=[{"id": 1, "instruction": "Chill 3 hours.",
                                           "ingredients": [ing(1, "milk", 1, "cup")]}])
    assert "waiting_time_looks_like_hours" in audit.recipe_problems(slip)


def test_repeated_amount_detected_only_when_text_repeats_the_row():
    step = {"id": 2, "instruction": "Stir in 2 tbsp of olive oil.",
            "ingredients": [ing(5, "olive oil", 2, "tbsp")]}
    assert audit.repeated_amounts(recipe(steps=[step]))[0]["ingredient_id"] == 5
    ok = {"id": 2, "instruction": "Stir in the oil.", "ingredients": [ing(5, "olive oil", 2, "tbsp")]}
    assert audit.repeated_amounts(recipe(steps=[ok])) == []
    half = {"id": 2, "instruction": "Add 1/2 cup flour.", "ingredients": [ing(6, "flour", 0.5, "cup")]}
    assert audit.repeated_amounts(recipe(steps=[half]))


@pytest.fixture
def client():
    c = TandoorClient(None, "http://t.local", "SECRET")
    c.request = AsyncMock()
    return c


RAW = {
    "id": 9, "name": "R", "steps": [
        {"id": 1, "name": "Sauce", "instruction": "a", "time": 0, "step_recipe_data": {},
         "ingredients": [{"id": 11, "food": {"id": 1, "name": "salt"}, "unit": None, "amount": 1,
                          "note": "", "is_header": False}]},
        {"id": 2, "name": "", "instruction": "b", "ingredients": []},
    ],
}


@pytest.mark.asyncio
async def test_edit_steps_move_keeps_titles_and_writes_once(client):
    async def api(method, path, **kw):
        return RAW
    client.request.side_effect = api
    await client.edit_steps(9, [{"op": "move_ingredient", "ingredient_id": 11, "step_id": 2}])
    patches = [c for c in client.request.await_args_list if c.args[0] == "PATCH"]
    assert len(patches) == 1
    steps = patches[0].kwargs["body"]["steps"]
    assert steps[0]["name"] == "Sauce" and steps[0]["ingredients"] == []
    assert steps[1]["ingredients"][0]["food"]["name"] == "salt"
    assert all("id" not in s for s in steps)


@pytest.mark.asyncio
async def test_edit_steps_invalid_operation_writes_nothing(client):
    client.request.return_value = RAW
    with pytest.raises(ValidationError, match="operation 2"):
        await client.edit_steps(9, [{"op": "remove_step", "step_id": 1},
                                    {"op": "remove_ingredient", "ingredient_id": 999}])
    assert not [c for c in client.request.await_args_list if c.args[0] == "PATCH"]


@pytest.mark.asyncio
async def test_get_recipes_reports_one_failure_without_losing_the_rest(client):
    from custom_components.tandoor_llm.tandoor_client import TandoorAPIError

    async def api(method, path, **kw):
        if path.endswith("/2/"):
            raise TandoorAPIError(404, "gone")
        return {"id": 1, "name": "ok", "steps": []}
    client.request.side_effect = api
    out = await client.get_recipes([1, 2])
    assert out["recipes"][0]["name"] == "ok" and "error" in out["recipes"][1]
    with pytest.raises(ValidationError):
        await client.get_recipes(list(range(100)))


@pytest.mark.asyncio
async def test_update_unit_plural_only_still_sends_name(client):
    client.request.side_effect = [
        {"id": 3, "name": "cup", "plural_name": None},
        {"id": 3, "name": "cup", "plural_name": "cups"},
    ]
    await client.update_unit(3, plural_name="cups")
    assert client.request.await_args_list[-1].kwargs["body"] == {"plural_name": "cups", "name": "cup"}


@pytest.mark.asyncio
async def test_import_refuses_a_url_already_saved(client):
    client.request.return_value = {"results": [{"id": 4, "name": "Chili", "source_url": "https://a.com/chili/"}]}
    with pytest.raises(ValidationError, match="recipe 4"):
        await client.import_recipe_from_url("https://a.com/chili")
    assert not [c for c in client.request.await_args_list if c.args[0] == "POST"]


@pytest.mark.asyncio
async def test_audit_library_counts_then_drills_down(client):
    overview = {"results": [{"id": 1, "updated_at": "t"}]}
    full = {"id": 1, "name": "Soup", "servings": 1, "steps": [], "keywords": []}

    async def api(method, path, **kw):
        if path == "/api/recipe/":
            return overview
        if path == "/api/recipe/1/":
            return full
        if path == "/api/food/":
            return {"results": [{"id": 1, "name": "salt", "supermarket_category": None}]}
        return {"results": []}

    client.request.side_effect = api
    counts = await client.audit_library()
    assert counts["counts"]["servings_low"] == 1
    assert counts["counts"]["unused_foods"] == 1
    drill = await client.audit_library(category="servings_low")
    assert drill["results"][0]["recipe_id"] == 1
    # second audit reuses the cached recipe: only one full read in total
    full_reads = [c for c in client.request.await_args_list if c.args[1] == "/api/recipe/1/"]
    assert len(full_reads) == 1
