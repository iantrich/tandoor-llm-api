"""The tool layer, exercised against real Home Assistant code.

Schemas are rendered through mcp_server's own _format_tool -- the exact
function that builds what an MCP client receives -- so a schema that probatio
cannot convert, or a missing field description, fails here rather than in
front of the model.
"""
import inspect
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.mcp_server.server import _format_tool
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm

sys.path.insert(0, str(Path(__file__).parents[1]))
from custom_components.tandoor_llm import llm_api  # noqa: E402
from custom_components.tandoor_llm.tandoor_client import (  # noqa: E402
    TandoorAPIError,
    TandoorClient,
    ValidationError,
)

EXPECTED = {
    "search_recipes", "get_recipe", "create_recipe", "update_recipe",
    "import_recipe_from_url", "related_recipes", "add_recipe_to_shopping_list",
    "list_keywords", "list_foods", "get_food", "create_food", "list_units",
    "parse_ingredient", "list_meal_types", "list_meal_plans", "get_meal_plan",
    "create_meal_plan", "bulk_create_meal_plans", "update_meal_plan",
    "delete_meal_plan", "list_shopping_lists", "list_shopping_entries",
    "get_shopping_entry", "add_shopping_items", "create_shopping_entry",
    "update_shopping_entry", "delete_shopping_entry",
    "bulk_check_shopping_entries", "list_supermarkets",
    "list_supermarket_categories", "list_inventory_locations",
    "list_inventory_entries", "add_inventory_item", "update_inventory_entry",
    "consume_inventory_item", "move_inventory_item", "delete_inventory_entry",
    "create_cook_log", "list_cook_logs", "create_meal_type", "update_meal_type", "delete_recipe",
    "update_unit", "merge_units", "delete_unit", "update_food", "merge_foods", "delete_food",
    "list_recipes_using", "update_ingredient", "update_step",
    "create_supermarket_category", "create_supermarket",
    "add_category_to_supermarket", "get_recipes", "audit_library", "edit_steps",
}


@pytest.fixture
def client():
    return MagicMock(spec_set=TandoorClient)


def tools(client):
    return {t.name.removeprefix("tandoor_llm__"): t for t in llm_api._build_tools(client)}


def _call(tool, **args):
    """Call a tool the way Home Assistant does: arguments go through the tool's
    schema first, so defaults and coercions apply before the tool runs."""
    validated = tool.parameters(args)
    return tool.async_call(None, llm.ToolInput(tool_name=tool.name, tool_args=validated), None)


def test_tool_set(client):
    built = llm_api._build_tools(client)
    names = [t.name for t in built]
    assert len(names) == len(set(names))
    assert set(tools(client)) == EXPECTED
    for t in built:
        assert t.name.startswith("tandoor_llm__"), t.name
        assert t.integration == "tandoor_llm"
        assert t.description and t.title


def test_every_schema_converts_and_documents_every_field(client):
    """Rendered exactly as mcp_server renders it for the client."""
    def walk(name, properties, path):
        for key, prop in properties.items():
            assert prop.get("description") or path, f"{name}: {path}{key} has no description"
            nested = prop.get("items", {}).get("properties")
            if nested:
                walk(name, nested, f"{path}{key}[].")

    for name, tool in tools(client).items():
        spec = _format_tool(tool, None)
        for key, prop in spec.input_schema["properties"].items():
            assert prop.get("description"), f"{name}: {key} has no description"
        walk(name, spec.input_schema["properties"], "")


def test_every_tool_argument_is_accepted_by_its_client_method(client):
    """A schema field the client method cannot take would fail only at call time."""
    for name, tool in tools(client).items():
        sig = inspect.signature(getattr(TandoorClient, name))
        takes_any = any(p.kind is p.VAR_KEYWORD for p in sig.parameters.values())
        spec = _format_tool(tool, None)
        for key in spec.input_schema["properties"]:
            assert takes_any or key in sig.parameters, f"{name}: {key}"


@pytest.mark.asyncio
async def test_arguments_are_coerced_and_passed_through(client):
    client.get_recipe = AsyncMock(return_value={"id": 7})
    result = await _call(tools(client)["get_recipe"], id="7")
    client.get_recipe.assert_awaited_once_with(id=7)
    assert result.data == {"id": 7}


@pytest.mark.asyncio
async def test_null_is_accepted_where_documented(client):
    client.update_meal_plan = AsyncMock(return_value={})
    await _call(tools(client)["update_meal_plan"], id=1, recipe_id=None)
    client.update_meal_plan.assert_awaited_once_with(id=1, recipe_id=None)


@pytest.mark.asyncio
async def test_validation_and_api_errors_become_tool_errors(client):
    client.get_recipe = AsyncMock(side_effect=ValidationError("nope"))
    with pytest.raises(HomeAssistantError, match="nope"):
        await _call(tools(client)["get_recipe"], id=1)
    client.get_recipe = AsyncMock(side_effect=TandoorAPIError(404, "Tandoor returned 404"))
    with pytest.raises(HomeAssistantError, match="404"):
        await _call(tools(client)["get_recipe"], id=1)


@pytest.mark.asyncio
async def test_missing_required_field_is_rejected(client):
    with pytest.raises(Exception):
        await _call(tools(client)["create_meal_plan"], servings=2)
