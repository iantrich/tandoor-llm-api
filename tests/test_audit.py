"""Audit rules and the bulk/step-edit client methods."""
import json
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
    client.request.return_value = {
        "recipe": {"name": "Chili", "steps": [{"instruction": "a", "ingredients": []}]},
        "duplicates": [{"id": 4, "name": "Chili"}],
    }
    with pytest.raises(ValidationError, match="recipe 4"):
        await client.import_recipe_from_url("https://a.com/chili")
    assert [c.args[1] for c in client.request.await_args_list] == ["/api/recipe-from-source/"]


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


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [
    {"op": "add_ingredient", "step_id": 1, "food": "new food", "unit": "new unit"},
    {"op": "add_step", "instruction": "x", "ingredients": [{"food": "new food", "unit": "new unit"}]},
])
async def test_edit_steps_invalid_operation_creates_no_foods_or_units(client, first):
    client.request.return_value = RAW
    with pytest.raises(ValidationError, match="operation 2"):
        await client.edit_steps(9, [first, {"op": "remove_step", "step_id": 999}])
    assert [c.args[0] for c in client.request.await_args_list] == ["GET"]


@pytest.mark.asyncio
async def test_edit_steps_creates_named_foods_and_units_once_valid(client):
    async def api(method, path, **kw):
        if path == "/api/recipe/9/":
            return RAW
        return {"results": []} if method == "GET" else {"id": 50, "name": kw["body"]["name"]}
    client.request.side_effect = api
    await client.edit_steps(9, [
        {"op": "add_ingredient", "step_id": 1, "food": "leek", "unit": "g", "amount": 2},
        {"op": "add_step", "instruction": "x", "ingredients": [{"food": "leek"}]},
    ])
    steps = client.request.await_args_list[-1].kwargs["body"]["steps"]
    assert steps[0]["ingredients"][1]["food"] == {"id": 50, "name": "leek"}
    assert steps[0]["ingredients"][1]["unit"] == {"id": 50, "name": "g"}
    assert steps[2]["ingredients"][0]["food"]["name"] == "leek"
    assert steps[2]["ingredients"][0]["unit"] is None


class _Response:
    status = 200
    headers: dict = {}

    def __init__(self, data):
        self._data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return json.dumps(self._data)


@pytest.mark.asyncio
async def test_audit_sees_an_in_place_edit_that_keeps_updated_at():
    food = {"id": 1, "name": "leek"}

    class Session:
        def request(self, method, url, **kw):
            if method == "PATCH":
                food.update(kw["json"])
                return _Response(food)
            if url.endswith("/api/recipe/"):
                return _Response({"results": [{"id": 1, "updated_at": "same"}]})
            if url.endswith("/api/recipe/1/"):
                return _Response({"id": 1, "name": "Soup", "steps": [
                    {"id": 1, "instruction": "a", "ingredients": [{"id": 1, "food": food}]}]})
            if url.endswith("/api/food/"):
                return _Response({"results": [food]})
            if url.endswith("/api/food/1/"):
                return _Response(food)
            return _Response({"results": []})

    c = TandoorClient(Session(), "http://t.local", "SECRET")
    assert "unused_foods" not in (await c.audit_library())["counts"]
    await c.update_food(1, name="spring onion")
    assert "unused_foods" not in (await c.audit_library())["counts"]
    # Renamed in Tandoor itself: picked up once the cache expires.
    food["name"] = "scallion"
    c._recipe_cache_expires = 0.0
    assert "unused_foods" not in (await c.audit_library())["counts"]
