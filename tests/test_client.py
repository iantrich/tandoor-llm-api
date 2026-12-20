"""Client behaviour: the Tandoor quirks, with the HTTP layer replaced."""
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer

sys.path.insert(0, str(Path(__file__).parents[1]))
from custom_components.tandoor_llm.tandoor_client import (  # noqa: E402
    TandoorAPIError,
    TandoorAuthError,
    TandoorClient,
    ValidationError,
    check_public_url,
    slim_recipe,
    normalize_url,
)

RECIPE = {"id": 5, "name": "Soup", "keywords": [{"id": 1, "name": "easy", "label": "x"}]}
MEAL_TYPE = {"id": 2, "name": "Dinner", "icon": "x"}


@pytest.fixture
def client():
    c = TandoorClient(None, "http://tandoor.local:8090/some/page?x=1", "SECRET")
    c.request = AsyncMock()
    return c


def calls(client):
    return [(c.args[0], c.args[1]) for c in client.request.await_args_list]


def test_url_is_reduced_to_its_origin():
    assert normalize_url("http://192.168.68.94:8090/settings/api") == "http://192.168.68.94:8090"
    assert normalize_url("recipes.example.com/x") == "https://recipes.example.com"
    with pytest.raises(ValueError):
        normalize_url("http://")


@pytest.mark.asyncio
async def test_meal_plan_write_carries_names_string_servings_and_times(client):
    async def api(method, path, **kw):
        if path == "/api/recipe/5/":
            return RECIPE
        if path == "/api/meal-type/2/":
            return MEAL_TYPE
        return {"id": 9, "servings": "4", "recipe": RECIPE, "meal_type": MEAL_TYPE}

    client.request.side_effect = api
    out = await client.create_meal_plan(servings=4, from_date="2026-12-15", meal_type_id=2, recipe_id=5)
    body = client.request.await_args_list[-1].kwargs["body"]
    assert body["servings"] == "4"
    assert body["from_date"] == "2026-12-15T00:00:00"
    assert body["to_date"] == "2026-12-15T00:00:00"
    assert body["meal_type"] == {"id": 2, "name": "Dinner"}
    assert body["recipe"] == {"id": 5, "name": "Soup", "keywords": [{"id": 1, "name": "easy"}]}
    assert out["recipe"] == "Soup" and out["meal_type"] == "Dinner"


@pytest.mark.asyncio
async def test_meal_plan_needs_a_recipe_or_a_title(client):
    with pytest.raises(ValidationError):
        await client.create_meal_plan(servings=2, from_date="2026-12-15", meal_type_id=2)
    client.request.assert_not_called()


@pytest.mark.asyncio
async def test_bulk_create_fetches_each_recipe_once_and_reports_failures(client):
    async def api(method, path, **kw):
        if path.startswith("/api/recipe/"):
            return RECIPE
        if path.startswith("/api/meal-type/"):
            return MEAL_TYPE
        if kw["body"]["from_date"].startswith("2026-12-17"):
            raise TandoorAPIError(400, "boom")
        return {"id": 1, "recipe": RECIPE, "meal_type": MEAL_TYPE}

    client.request.side_effect = api
    entries = [
        {"recipe_id": 5, "servings": 2, "from_date": d, "meal_type_id": 2}
        for d in ("2026-12-15", "2026-12-16", "2026-12-17")
    ]
    out = await client.bulk_create_meal_plans(entries)
    assert len(out["created"]) == 2
    assert out["failed"] == [{"index": 2, "error": "boom"}]
    assert calls(client).count(("GET", "/api/recipe/5/")) == 1
    assert calls(client).count(("GET", "/api/meal-type/2/")) == 1


@pytest.mark.asyncio
async def test_update_meal_plan_resends_current_servings_when_omitted(client):
    async def api(method, path, **kw):
        if method == "GET":
            return {"id": 3, "servings": 6}
        return {"id": 3, "servings": "6"}

    client.request.side_effect = api
    await client.update_meal_plan(3, note="hi")
    patch = client.request.await_args_list[-1]
    assert patch.kwargs["body"] == {"note": "hi", "servings": "6"}
    assert ("from_date", "0001-01-01") in patch.kwargs["params"]


@pytest.mark.asyncio
async def test_update_meal_plan_can_clear_the_recipe(client):
    client.request.return_value = {"id": 3, "servings": 2}
    await client.update_meal_plan(3, recipe_id=None, servings=2)
    assert client.request.await_args_list[-1].kwargs["body"]["recipe"] is None


@pytest.mark.asyncio
async def test_updates_with_no_fields_are_refused(client):
    for call in (client.update_recipe(1), client.update_meal_plan(1), client.update_meal_type(1),
                 client.update_shopping_entry(1), client.update_inventory_entry(1)):
        with pytest.raises(ValidationError):
            await call


@pytest.mark.asyncio
async def test_create_recipe_matches_foods_by_name_and_creates_missing_ones(client):
    async def api(method, path, **kw):
        if method == "GET" and path == "/api/food/":
            q = dict(kw["params"])["query"]
            return {"results": [{"id": 1, "name": "Onion"}] if q.lower() == "onion" else []}
        if method == "GET":
            return {"results": []}
        if path == "/api/recipe/":
            return {"id": 9, "name": kw["body"]["name"], "steps": []}
        return {"id": 50, "name": kw["body"]["name"]}

    client.request.side_effect = api
    await client.create_recipe(
        name="Stew",
        steps=[{"instruction": "Cook", "ingredients": [
            {"food": "onion", "amount": 1}, {"food": "leek", "amount": 2, "unit": "g"}]}],
        keywords=["easy"],
    )
    body = client.request.await_args_list[-1].kwargs["body"]
    ings = body["steps"][0]["ingredients"]
    assert ings[0]["food"]["id"] == 1  # matched case-insensitively, not duplicated
    assert ings[1]["food"]["id"] == 50 and ings[1]["unit"]["id"] == 50
    assert body["keywords"][0]["id"] == 50
    assert ("POST", "/api/food/") in calls(client) and calls(client).count(("POST", "/api/food/")) == 1


@pytest.mark.asyncio
async def test_search_resolves_names_and_reports_unmatched(client):
    async def api(method, path, **kw):
        if path == "/api/food/":
            return {"results": [{"id": 4, "name": "chicken breast"}]} if dict(kw["params"])["query"] == "chicken" else {"results": []}
        return {"count": 1, "next": None, "results": [{"id": 1, "name": "Curry", "keywords": []}]}

    client.request.side_effect = api
    out = await client.search_recipes(foods=["chicken", "unobtainium"])
    params = client.request.await_args_list[-1].kwargs["params"]
    assert ("foods_and", "4") in params
    assert out["unmatched_names"] == {"foods": ["unobtainium"]}
    assert out["results"][0]["name"] == "Curry" and out["has_more"] is False


@pytest.mark.asyncio
async def test_update_shopping_entry_keeps_checked_state(client):
    async def api(method, path, **kw):
        return {"id": 1, "checked": True} if method == "GET" else {"id": 1, "checked": True}

    client.request.side_effect = api
    await client.update_shopping_entry(1, amount=3, food_id=7)
    assert client.request.await_args_list[-1].kwargs["body"] == {"amount": 3, "food": 7, "checked": True}


@pytest.mark.asyncio
async def test_add_shopping_items_reports_partial_failure(client):
    async def api(method, path, **kw):
        if method == "GET":
            return {"results": []}
        if path == "/api/shopping-list-entry/" and kw["body"]["amount"] == 9:
            raise TandoorAPIError(400, "bad")
        return {"id": 1, "name": "x", "food": {"id": 1, "name": "milk"}}

    client.request.side_effect = api
    out = await client.add_shopping_items([{"food": "milk"}, {"food": "eggs", "amount": 9}])
    assert len(out["added"]) == 1 and out["failed"][0]["food"] == "eggs"


def entry(amount, unit=True):
    return {"id": 4, "amount": amount, "food": {"id": 1, "name": "rice"},
            "unit": {"id": 2, "name": "g"} if unit else None,
            "inventory_location": {"id": 1, "name": "Pantry"}}


@pytest.mark.asyncio
async def test_consume_reduces_but_never_below_zero(client):
    client.request.side_effect = [entry(100), entry(70)]
    out = await client.consume_inventory_item(entry_id=4, amount=30)
    assert client.request.await_args_list[-1].kwargs["body"] == {"amount": 70}
    assert out["consumed"] == 30 and "warning" not in out

    client.request.side_effect = [entry(10), entry(0)]
    out = await client.consume_inventory_item(entry_id=4, amount=30)
    assert client.request.await_args_list[-1].kwargs["body"] == {"amount": 0.0}
    assert out["consumed"] == 10 and "only 10" in out["warning"]


@pytest.mark.asyncio
async def test_consume_argument_rules(client):
    for kwargs in ({}, {"entry_id": 1, "food_id": 2, "amount": 1}, {"entry_id": 1},
                   {"entry_id": 1, "amount": 1, "all": True},
                   {"entry_id": 1, "location_id": 1, "amount": 1}):
        with pytest.raises(ValidationError):
            await client.consume_inventory_item(**kwargs)


@pytest.mark.asyncio
async def test_consume_refuses_other_units_and_ambiguous_foods(client):
    client.request.side_effect = [entry(10)]
    with pytest.raises(ValidationError, match="no unit conversion"):
        await client.consume_inventory_item(entry_id=4, amount=1, unit_id=99)
    client.request.side_effect = [{"results": [entry(1), entry(2)]}]
    with pytest.raises(ValidationError, match="pass entry_id"):
        await client.consume_inventory_item(food_id=1, amount=1)


@pytest.mark.asyncio
async def test_import_refuses_unusable_scrapes_and_writes_nothing(client):
    client.request.return_value = {"error": True, "msg": "site not supported", "recipe": None}
    with pytest.raises(ValidationError, match="site not supported"):
        await client.import_recipe_from_url("https://example.com/r")
    assert [c for c in calls(client) if c[0] != "GET" and "from-source" not in c[1]] == []


CATS = {"results": [{"id": 8, "name": "Produce"}, {"id": 9, "name": "Dairy"}]}


@pytest.mark.asyncio
async def test_aisle_is_set_on_the_food_before_the_entry_is_created(client):
    async def api(method, path, **kw):
        if path == "/api/supermarket-category/":
            return CATS
        if path == "/api/shopping-list-entry/":
            return {"id": 1, "food": {"id": 5, "name": "kale", "supermarket_category": {"id": 8, "name": "Produce"}}}
        return {}

    client.request.side_effect = api
    out = await client.create_shopping_entry(amount=1, food_id=5, aisle="produce")
    assert [c for c in calls(client) if c[0] != "GET"] == [("PATCH", "/api/food/5/"), ("POST", "/api/shopping-list-entry/")]
    patch = next(c for c in client.request.await_args_list if c.args[0] == "PATCH")
    assert patch.kwargs["body"] == {"supermarket_category": 8}
    assert out["aisle"] == "Produce"


@pytest.mark.asyncio
async def test_unknown_aisle_is_refused_and_lists_the_real_ones(client):
    client.request.return_value = CATS
    with pytest.raises(ValidationError, match="Produce.*Dairy|Dairy.*Produce"):
        await client.create_shopping_entry(amount=1, food_id=5, aisle="Bakery")
    assert all(c[0] == "GET" for c in calls(client))


@pytest.mark.asyncio
async def test_add_shopping_items_with_a_bad_aisle_writes_nothing(client):
    client.request.return_value = CATS
    with pytest.raises(ValidationError):
        await client.add_shopping_items([{"food": "milk", "aisle": "Dairy"}, {"food": "x", "aisle": "Nope"}])
    assert all(c[0] == "GET" for c in calls(client))


@pytest.mark.asyncio
async def test_add_shopping_items_sets_aisle_only_when_it_differs(client):
    async def api(method, path, **kw):
        if path == "/api/supermarket-category/":
            return CATS
        if method == "GET":
            return {"results": [{"id": 1, "name": "milk", "supermarket_category": {"id": 9, "name": "Dairy"}}]}
        return {"id": 1, "food": {"id": 1, "name": "milk"}}

    client.request.side_effect = api
    await client.add_shopping_items([{"food": "milk", "aisle": "Dairy"}])
    assert ("PATCH", "/api/food/1/") not in calls(client)


@pytest.mark.asyncio
async def test_update_entry_aisle_changes_the_entrys_food(client):
    async def api(method, path, **kw):
        if path == "/api/supermarket-category/":
            return CATS
        return {"id": 3, "checked": False, "food": {"id": 7, "name": "kale"}}

    client.request.side_effect = api
    await client.update_shopping_entry(3, aisle="Dairy")
    patch = next(c for c in client.request.await_args_list if c.args[0] == "PATCH")
    assert patch.args[1] == "/api/food/7/" and patch.kwargs["body"] == {"supermarket_category": 9}
    assert ("PATCH", "/api/shopping-list-entry/3/") not in calls(client)


@pytest.mark.asyncio
async def test_create_tools_post_the_right_bodies(client):
    client.request.return_value = {"id": 4, "name": "x", "order": 1}
    await client.create_meal_type("Dinner", order=3, time="18:00")
    await client.create_supermarket_category("Produce")
    await client.create_supermarket("Kroger")
    await client.add_category_to_supermarket(8, 2, order=1)
    bodies = {c.args[1]: c.kwargs["body"] for c in client.request.await_args_list}
    await client.update_meal_type(4, name="Supper")
    assert ("PATCH", "/api/meal-type/4/") in calls(client)
    assert bodies["/api/meal-type/"] == {"name": "Dinner", "order": 3, "time": "18:00"}
    assert bodies["/api/supermarket-category/"] == {"name": "Produce"}
    assert bodies["/api/supermarket/"] == {"name": "Kroger", "category_to_supermarket": []}
    assert bodies["/api/supermarket-category-relation/"] == {"category": 8, "supermarket": 2, "order": 1}


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [
    "http://192.168.68.94:8090/x.jpg", "http://127.0.0.1/x.jpg", "http://localhost/x.jpg",
    "http://169.254.169.254/latest/meta-data", "http://10.0.0.5/x.jpg", "http://[::1]/x.jpg",
    "http://printer.local/x.jpg", "http://100.64.0.1/x.jpg", "ftp://93.184.216.34/x.jpg", "not a url",
])
async def test_image_guard_refuses_private_and_odd_addresses(url):
    with pytest.raises(ValidationError):
        await check_public_url(url)


@pytest.mark.asyncio
async def test_image_guard_allows_a_public_address():
    await check_public_url("https://93.184.216.34/photo.jpg")


def recipe_api(fail_image=False):
    async def api(method, path, **kw):
        if path.endswith("/image/"):
            if fail_image:
                raise TandoorAPIError(400, "Tandoor returned 400: could not fetch")
            return {"image": "/media/x.jpg"}
        if method == "POST" and path == "/api/recipe/":
            return {"id": 9, "name": kw["body"]["name"], "steps": []}
        return {"id": 9, "name": "Soup", "steps": []}
    return api


@pytest.mark.asyncio
async def test_create_recipe_uploads_the_photo_after_saving(client):
    client.request.side_effect = recipe_api()
    out = await client.create_recipe(name="Soup", steps=[{"instruction": "Heat"}], image_url="https://93.184.216.34/p.jpg")
    assert [c for c in calls(client) if c[0] != "GET"] == [("POST", "/api/recipe/"), ("PUT", "/api/recipe/9/image/")]
    put = client.request.await_args_list[-1]
    assert put.kwargs["form"] == {"image_url": "https://93.184.216.34/p.jpg"}
    assert out["image_set"] is True


@pytest.mark.asyncio
async def test_a_bad_image_address_refuses_before_any_write(client):
    for call in (client.create_recipe(name="Soup", steps=[], image_url="http://192.168.1.1/x.jpg"),
                 client.update_recipe(9, name="Soup", image_url="http://localhost/x.jpg")):
        with pytest.raises(ValidationError):
            await call
    client.request.assert_not_called()


@pytest.mark.asyncio
async def test_a_failed_photo_does_not_lose_the_recipe(client):
    client.request.side_effect = recipe_api(fail_image=True)
    out = await client.create_recipe(name="Soup", steps=[{"instruction": "Heat"}], image_url="https://93.184.216.34/p.jpg")
    assert out["id"] == 9 and "photo was not" in out["image_error"] and "image_set" not in out


@pytest.mark.asyncio
async def test_update_recipe_can_set_only_the_photo(client):
    client.request.side_effect = recipe_api()
    out = await client.update_recipe(9, image_url="https://93.184.216.34/p.jpg")
    assert ("PATCH", "/api/recipe/9/") not in calls(client)
    assert out["image_set"] is True and out["name"] == "Soup"


@pytest.mark.asyncio
async def test_import_copies_the_page_photo_but_skips_an_unsafe_one(client):
    scraped = {"name": "Pancakes", "steps": [{"instruction": "Mix", "ingredients": []}]}

    async def api(method, path, **kw):
        if path == "/api/recipe-from-source/":
            return {"recipe": {**scraped, "image_url": IMAGE[0]}}
        return await recipe_api()(method, path, **kw)

    client.request.side_effect = api
    IMAGE = ["https://93.184.216.34/pancakes.jpg"]
    assert (await client.import_recipe_from_url("https://example.com/r"))["image_set"] is True
    IMAGE[0] = "http://192.168.68.1/pancakes.jpg"
    out = await client.import_recipe_from_url("https://example.com/r")
    assert out["id"] == 9 and "image_set" not in out and "image_error" not in out


@pytest.mark.asyncio
async def test_delete_recipe_reports_what_went(client):
    client.request.side_effect = [{"id": 9, "name": "Soup"}, None]
    assert await client.delete_recipe(9) == {"deleted": True, "id": 9, "name": "Soup"}
    assert calls(client) == [("GET", "/api/recipe/9/"), ("DELETE", "/api/recipe/9/")]


@pytest.mark.asyncio
async def test_delete_recipe_that_does_not_exist_deletes_nothing(client):
    client.request.side_effect = TandoorAPIError(404, "Tandoor returned 404")
    with pytest.raises(TandoorAPIError):
        await client.delete_recipe(9)
    assert calls(client) == [("GET", "/api/recipe/9/")]


def usage_api(recipes=(), entries=(), extra=None):
    """A Tandoor stand-in for the cleanup tools."""
    async def api(method, path, **kw):
        if path == "/api/recipe/":
            rows = [{"id": i, "name": n} for i, n in recipes]
            return {"count": len(rows), "results": rows}
        if path == "/api/shopping-list-entry/":
            return {"count": len(entries), "results": list(entries)}
        if extra and (method, path) in extra:
            return extra[(method, path)]
        if method == "GET" and path.startswith("/api/unit/"):
            return {"id": int(path.split("/")[3]), "name": "Tbsp"}
        if method == "GET" and path.startswith("/api/food/"):
            return {"id": int(path.split("/")[3]), "name": "sugar"}
        return {"id": 1, "name": "x"}
    return api


@pytest.mark.asyncio
async def test_merge_calls_tandoors_merge_route_and_names_both_sides(client):
    client.request.side_effect = usage_api()
    out = await client.merge_units(3, 4)
    assert ("PUT", "/api/unit/3/merge/4/") in calls(client)
    assert out["merged"] and out["source"]["id"] == 3 and out["target"]["id"] == 4


@pytest.mark.asyncio
async def test_merge_dry_run_writes_nothing_and_counts_usage(client):
    client.request.side_effect = usage_api(
        recipes=[(1, "Soup"), (2, "Stew")],
        entries=[{"id": 9, "food": {"id": 3}}, {"id": 8, "food": {"id": 5}}],
    )
    out = await client.merge_foods(3, 4, dry_run=True)
    assert all(m == "GET" for m, _ in calls(client))
    assert out["recipes_affected"] == 2 and out["shopping_entries_affected"] == 1


@pytest.mark.asyncio
async def test_merging_a_thing_into_itself_is_refused(client):
    with pytest.raises(ValidationError):
        await client.merge_foods(3, 3)
    client.request.assert_not_called()


@pytest.mark.asyncio
async def test_delete_is_refused_while_in_use(client):
    client.request.side_effect = usage_api(recipes=[(1, "Soup")])
    with pytest.raises(ValidationError, match="Merge it"):
        await client.delete_food(3)
    assert not any(m == "DELETE" for m, _ in calls(client))


@pytest.mark.asyncio
async def test_delete_unused_unit_goes_through(client):
    client.request.side_effect = usage_api()
    assert (await client.delete_unit(3))["deleted"] is True
    assert ("DELETE", "/api/unit/3/") in calls(client)


@pytest.mark.asyncio
async def test_rename_sends_only_given_fields_and_dry_run_sends_none(client):
    client.request.side_effect = usage_api()
    await client.update_unit(3, name="tbsp")
    patch = next(c for c in client.request.await_args_list if c.args[0] == "PATCH")
    assert patch.kwargs["body"] == {"name": "tbsp"}
    client.request.reset_mock()
    out = await client.update_food(3, name="sugar", supermarket_category_id=2, dry_run=True)
    assert not any(m == "PATCH" for m, _ in calls(client)) and out["changes"]["supermarket_category"] == 2
    with pytest.raises(ValidationError):
        await client.update_food(3)


@pytest.mark.asyncio
async def test_list_recipes_using_needs_exactly_one_id(client):
    client.request.side_effect = usage_api(recipes=[(1, "Soup")])
    assert (await client.list_recipes_using(unit_id=3))["recipes"] == [{"id": 1, "name": "Soup"}]
    for kw in ({}, {"food_id": 1, "unit_id": 2}):
        with pytest.raises(ValidationError):
            await client.list_recipes_using(**kw)


@pytest.mark.asyncio
async def test_update_ingredient_patches_one_ingredient_only(client):
    async def api(method, path, **kw):
        if method == "GET":
            return {"results": [{"id": 6, "name": "chicken breast"}]}
        return {"id": 11, "food": {"name": "chicken breast"}, "unit": None, "amount": 2, "is_header": False}

    client.request.side_effect = api
    out = await client.update_ingredient(11, food="chicken breast", unit="", is_header=False)
    patch = next(c for c in client.request.await_args_list if c.args[0] == "PATCH")
    assert patch.args[1] == "/api/ingredient/11/"
    assert patch.kwargs["body"]["unit"] is None and patch.kwargs["body"]["food"]["id"] == 6
    assert out["food"] == "chicken breast" and out["unit"] is None
    with pytest.raises(ValidationError):
        await client.update_ingredient(11)


@pytest.mark.asyncio
async def test_update_step_patches_only_given_fields(client):
    client.request.return_value = {"id": 4, "name": "Sauce", "instruction": "Mix", "time": 0}
    out = await client.update_step(4, name="Sauce")
    assert client.request.await_args.args[:2] == ("PATCH", "/api/step/4/")
    assert client.request.await_args.kwargs["body"] == {"name": "Sauce"} and out["name"] == "Sauce"
    with pytest.raises(ValidationError):
        await client.update_step(4)


def test_recipe_slim_exposes_step_ids_and_real_header_flags():
    r = slim_recipe({"id": 1, "steps": [{"id": 8, "ingredients": [{"id": 3, "is_header": None}]}]})
    assert r["steps"][0]["id"] == 8 and r["steps"][0]["ingredients"][0]["is_header"] is False


def test_search_results_show_keywords_even_when_tandoor_sends_only_labels():
    from custom_components.tandoor_llm.tandoor_client import slim_overview
    assert slim_overview({"keywords": [{"id": 4, "label": "Pizza"}, {"id": 5, "name": "easy"}]})["keywords"] == ["Pizza", "easy"]


# --- the HTTP layer itself, against a real local server --------------------


class Script:
    """A tiny Tandoor stand-in that answers from a queue and records requests."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.seen = []

    async def handle(self, request):
        self.seen.append((request.method, request.path, request.headers.get("Authorization")))
        status, body, headers = self.replies.pop(0)
        return web.Response(status=status, text=body, headers=headers or {})


@pytest_asyncio.fixture
async def serve():
    servers, sessions = [], []

    async def make(*replies):
        script = Script(*replies)
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", script.handle)
        server = TestServer(app)
        await server.start_server()
        session = aiohttp.ClientSession()
        servers.append(server)
        sessions.append(session)
        return TandoorClient(session, str(server.make_url("/")), "SECRET"), script

    yield make
    for s in sessions:
        await s.close()
    for s in servers:
        await s.close()


@pytest.mark.asyncio
async def test_bearer_token_is_sent(serve):
    client, script = await serve((200, '{"ok": 1}', None))
    assert await client.request("GET", "/api/x/") == {"ok": 1}
    assert script.seen == [("GET", "/api/x/", "Bearer SECRET")]


@pytest.mark.asyncio
async def test_transient_statuses_are_retried_for_gets(serve, monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    client, script = await serve(
        (503, "", None), (429, "", {"Retry-After": "1"}), (200, '{"ok": 1}', None)
    )
    assert await client.request("GET", "/api/x/") == {"ok": 1}
    assert len(script.seen) == 3


@pytest.mark.asyncio
async def test_a_failed_post_is_not_replayed(serve, monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    client, script = await serve((502, "bad gateway", None), (200, "{}", None))
    with pytest.raises(TandoorAPIError) as err:
        await client.request("POST", "/api/x/", body={})
    assert err.value.status == 502 and len(script.seen) == 1


@pytest.mark.asyncio
async def test_auth_failures_are_distinct_and_never_leak_the_token(serve):
    client, _ = await serve((401, '{"detail": "bad SECRET token"}', None))
    with pytest.raises(TandoorAuthError) as err:
        await client.request("GET", "/api/x/")
    assert "SECRET" not in str(err.value) and "bad" in str(err.value)


@pytest.mark.asyncio
async def test_empty_204_returns_none_and_non_json_is_an_error(serve):
    client, _ = await serve((204, "", None), (200, "<html>", None))
    assert await client.request("DELETE", "/api/x/1/") is None
    with pytest.raises(TandoorAPIError, match="non-JSON"):
        await client.request("GET", "/api/y/")


@pytest.mark.asyncio
async def test_unreachable_server_is_a_tandoor_error_without_the_token(serve):
    client, _ = await serve()
    client._base_url = "http://127.0.0.1:1"
    with pytest.raises(TandoorAPIError) as err:
        await client.request("POST", "/api/x/", body={})
    assert err.value.status == 0 and "SECRET" not in str(err.value)


@pytest.mark.asyncio
async def test_create_recipe_sends_no_nulls(client):
    """Tandoor answers 400 'may not be null' for servings_text, so None is dropped."""
    client.request.return_value = {"id": 1, "name": "x", "steps": []}
    await client.create_recipe(name="Plain", steps=[{"instruction": "Cook"}])
    body = client.request.await_args_list[-1].kwargs["body"]
    assert None not in body.values() and "servings_text" not in body


@pytest.mark.asyncio
async def test_form_fields_are_sent_as_a_form_and_can_be_retried(serve, monkeypatch):
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    seen, seen_types = [], []

    async def handle(request):
        seen.append(await request.post())
        seen_types.append(request.content_type)
        return web.Response(status=503) if len(seen) == 1 else web.json_response({"ok": 1})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    server = TestServer(app)
    await server.start_server()
    async with aiohttp.ClientSession() as session:
        client = TandoorClient(session, str(server.make_url("/")), "SECRET")
        assert await client.request("PUT", "/api/recipe/1/image/", form={"image_url": "https://x/y.jpg"}) == {"ok": 1}
    await server.close()
    assert [dict(p) for p in seen] == [{"image_url": "https://x/y.jpg"}] * 2
    assert seen_types and all(t.startswith("multipart/") for t in seen_types)
    assert seen_types and all(t.startswith("multipart/") for t in seen_types)
