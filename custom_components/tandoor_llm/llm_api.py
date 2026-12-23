"""Tandoor tools exposed to LLMs as a Home Assistant LLM API.

Home Assistant's Model Context Protocol Server integration serves every
registered LLM API at `/api/mcp/{api_id}`, with OAuth 2.0 + PKCE and remote
access handled by Home Assistant itself, so registering an API is all this
integration has to do to be reachable by an MCP client.

Non-Assist APIs on those per-API endpoints require an admin Home Assistant
user, enforced in mcp_server.

Parameter schemas are converted for MCP clients by `probatio.to_openapi`, so
the `description=` on each field is what the model reads. Every tool maps onto
a `TandoorClient` method of the same name, with the arguments passed through.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import probatio
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonObjectType

from .const import DOMAIN, TOOL_PREFIX
from .skill_loader import Skill
from .tandoor_client import TandoorAPIError, TandoorClient, ValidationError

_LOGGER = logging.getLogger(__name__)

API_PROMPT = (
    "Use these tools to manage the user's Tandoor recipes, meal plan, shopping "
    "list and pantry.\n"
    "Before changing recipes, foods, units or aisles, call get_skill for the "
    "matching skill and follow it, along with the house rules it returns.\n"
    "Weekly planning: find recipes with search_recipes (it takes food, keyword "
    "and book names, not ids), get meal type ids from list_meal_types, then "
    "schedule them with create_meal_plan, or bulk_create_meal_plans for a "
    "whole week. Show the user the plan before writing it.\n"
    "Shopping: add_recipe_to_shopping_list puts a recipe's ingredients on the "
    "list; add_shopping_items adds loose items by name. Before adding a "
    "recipe's ingredients, check the pantry with list_inventory_entries and "
    "tell the user what is already on hand. Mark things bought with "
    "bulk_check_shopping_entries rather than deleting them.\n"
    "Aisles: list_supermarket_categories shows the user's aisles. Give an "
    "item an `aisle` when adding or updating it; the aisle sticks to the food. "
    "If the user names an aisle that does not exist, offer to create it with "
    "create_supermarket_category. create_supermarket and "
    "add_category_to_supermarket set up a store's walking order.\n"
    "If list_meal_types is empty, offer to create the user's meal types "
    "(create_meal_type) before scheduling anything.\n"
    "Pantry: add_inventory_item needs a food id, unit id and location id "
    "(list_foods, list_units, list_inventory_locations; create_food if the "
    "food is missing). consume_inventory_item uses stock up without deleting "
    "the entry.\n"
    "To save a recipe from a link, call import_recipe_from_url (it also copies "
    "the page's photo). create_recipe and update_recipe take an image_url for a "
    "photo from the web; a photo attached to the chat cannot be uploaded. "
    "delete_recipe is permanent: confirm with the user first.\n"
    "To change a recipe, read it with get_recipe first and confirm the change "
    "with the user; sending steps to update_recipe replaces all of them.\n"
    "To audit the library, call audit_library (counts), then again with a "
    "category to list items; read many recipes at once with get_recipes. Its "
    "duplicate and unused findings are suggestions: confirm with the user before "
    "merging or deleting. To add, remove or move one ingredient or step without "
    "rewriting the recipe, use edit_steps.\n"
    "To tidy foods or units, use list_recipes_using or dry_run first, then "
    "merge_foods/merge_units for duplicates; update_ingredient and update_step "
    "fix one ingredient or step without rewriting the recipe.\n"
    "After cooking something, offer to record it with create_cook_log."
)

# Annotation presets. The ToolAnnotations defaults describe the least safe
# case -- a destructive write reaching outside Home Assistant -- so anything
# safer has to say so explicitly.
READ_ONLY = llm.ToolAnnotations(
    read_only=True, destructive=False, idempotent=True, open_world=True
)
WRITE_ADDITIVE = llm.ToolAnnotations(
    read_only=False, destructive=False, idempotent=False, open_world=True
)
WRITE_IDEMPOTENT = llm.ToolAnnotations(
    read_only=False, destructive=False, idempotent=True, open_world=True
)
WRITE_DESTRUCTIVE = llm.ToolAnnotations(
    read_only=False, destructive=True, idempotent=True, open_world=True
)


class TandoorTool(llm.Tool):
    """Base for Tandoor tools: call the client method named by `method`."""

    integration = DOMAIN
    method: str

    def __init__(self, client: TandoorClient) -> None:
        """Store the client this tool calls through."""
        self._client = client

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Run the tool, translating client failures into tool errors.

        Returns a ToolResult rather than a bare dict: Home Assistant accepts a
        JSON object today but deprecates it, and it stops working in 2027.11.
        """
        try:
            result = await getattr(self._client, self.method)(**tool_input.tool_args)
        except ValidationError as err:
            raise HomeAssistantError(str(err)) from err
        except TandoorAPIError as err:
            raise HomeAssistantError(f"Tandoor request failed: {err}") from err
        return llm.ToolResult(data=result)


def R(key: str, description: str) -> probatio.Required:
    """A required field."""
    return probatio.Required(key, description=description)


def O(key: str, description: str) -> probatio.Optional:  # noqa: E743
    """An optional field."""
    return probatio.Optional(key, description=description)


ID = probatio.Coerce(int)
NUM = probatio.Coerce(float)
NULLABLE_ID = probatio.Any(None, ID)
NULLABLE_STR = probatio.Any(None, str)

PAGE = {
    O("page", "Page number, starting at 1."): ID,
    O("page_size", "Results per page."): ID,
}
DATE_HELP = "Date as YYYY-MM-DD."
IMAGE_HELP = (
    "Address of a photo on the public internet (http or https). Tandoor fetches "
    "it and uses it as the recipe photo. Addresses on a home or local network "
    "are refused. A photo attached to the chat cannot be passed here."
)
DRY_HELP = (
    "If true, change nothing and return what would be affected: the recipes "
    "(up to 100) and shopping entries that use it."
)
AISLE_HELP = (
    "Aisle name from list_supermarket_categories. Tandoor keeps the aisle on "
    "the food, so this changes it for that food everywhere, not just this "
    "entry. An unknown name is refused."
)

_INGREDIENT = {
    R("food", "Food name, e.g. 'onion'. Matched by name or created."): str,
    O("amount", "Quantity, in the unit given. Default 0."): NUM,
    O("unit", "Unit name, e.g. 'g' or 'cup'. Matched by name or created."): str,
    O("note", "Preparation note, e.g. 'finely chopped'."): str,
}
_STEP = {
    R("instruction", "What to do in this step."): str,
    O("name", "Step title."): str,
    O("time", "Minutes this step takes."): ID,
    O("ingredients", "Ingredients used in this step."): [_INGREDIENT],
}
_MEAL = {
    O("recipe_id", "Recipe ID, from search_recipes. Needed when title is omitted."): ID,
    O("title", "Entry title, for a meal with no recipe. Needed when recipe_id is omitted."): str,
    R("servings", "Number of servings."): NUM,
    R("from_date", DATE_HELP): str,
    O("to_date", "Last date, YYYY-MM-DD. Defaults to from_date."): str,
    R("meal_type_id", "Meal type ID, from list_meal_types."): ID,
    O("note", "Free-text note."): str,
    O("addshopping", "Also add the recipe's ingredients to the shopping list."): bool,
}


# Which skill a tool's description points to. Some clients never show the API
# prompt to the model, but every client shows it the tool descriptions.
SKILL_FOR_TOOL = {
    "create_recipe": "recipe-style",
    "import_recipe_from_url": "recipe-style",
    "create_food": "recipe-style",
    "update_ingredient": "recipe-style",
    "update_step": "recipe-style",
    "edit_steps": "recipe-style",
    "update_recipe": "recipe-style",
    "delete_recipe": "library-cleanup",
    "audit_library": "library-cleanup",
    "update_food": "library-cleanup",
    "merge_foods": "library-cleanup",
    "delete_food": "library-cleanup",
    "update_unit": "library-cleanup",
    "merge_units": "library-cleanup",
    "delete_unit": "library-cleanup",
    "add_shopping_items": "aisles",
    "create_shopping_entry": "aisles",
    "update_shopping_entry": "aisles",
}


def _tool(
    name: str,
    title: str,
    description: str,
    parameters: dict | None,
    annotations: llm.ToolAnnotations,
) -> type[TandoorTool]:
    """Build one tool class; `name` doubles as the client method."""
    if skill := SKILL_FOR_TOOL.get(name):
        description += f" Read get_skill '{skill}' first if you have not yet."
    return type(
        "".join(p.title() for p in name.split("_")) + "Tool",
        (TandoorTool,),
        {
            "name": f"{TOOL_PREFIX}{name}",
            "title": title,
            "description": description,
            "parameters": probatio.Schema(parameters or {}),
            "annotations": annotations,
            "method": name,
        },
    )


TOOLS: list[type[TandoorTool]] = [
    # recipes
    _tool(
        "search_recipes",
        "Search Tandoor recipes",
        "Search recipes. Foods, keywords and books are given by name, not id. "
        "Example: foods=['chicken', 'broccoli'], exclude_foods=['peanut'], "
        "keywords=['weeknight']. Lists everything when no filter is given. Names "
        "that match nothing are reported in unmatched_names and dropped from the "
        "filter.",
        {
            O("query", "Fuzzy match against recipe names."): str,
            O("foods", "Food names; the recipe must contain ALL of them."): [str],
            O("exclude_foods", "Food names the recipe must not contain."): [str],
            O("keywords", "Keyword names; the recipe needs ANY of them."): [str],
            O("exclude_keywords", "Keyword names to exclude."): [str],
            O("books", "Recipe book names; the recipe must be in ANY of them."): [str],
            O("rating_gte", "Minimum rating."): ID,
            O("rating_lte", "Maximum rating."): ID,
            O("timescooked_gte", "Minimum number of times cooked."): ID,
            O("timescooked_lte", "Maximum number of times cooked."): ID,
            O("makenow", "Only recipes makeable with the foods on hand."): bool,
            O("random_order", "Return results in random order."): bool,
            O(
                "sort_order",
                "One of score, -score, name, -name, lastcooked, -lastcooked, "
                "rating, -rating, times_cooked, -times_cooked.",
            ): str,
            **PAGE,
        },
        READ_ONLY,
    ),
    _tool(
        "get_recipe",
        "Get a Tandoor recipe",
        "Read one recipe with its steps and ingredients.",
        {R("id", "Recipe ID, from search_recipes."): ID},
        READ_ONLY,
    ),
    _tool(
        "get_recipes",
        "Get several Tandoor recipes",
        "Read up to 25 recipes with steps and ingredients in one call. A recipe "
        "that cannot be read comes back with an error instead of failing the rest.",
        {R("ids", "Recipe IDs, from search_recipes."): [ID]},
        READ_ONLY,
    ),
    _tool(
        "audit_library",
        "Audit the recipe library",
        "Rule-based health check; changes nothing. With no category it returns "
        "how many findings each check has (missing times, servings problems, "
        "missing source or keywords, amounts repeated in step text, waiting time "
        "that looks like hours, unused or aisle-less foods, duplicate foods, "
        "units and recipes). Call again with a category name to list its items.",
        {
            O("category", "A check name from the counts, to list its findings."): str,
            **PAGE,
        },
        READ_ONLY,
    ),
    _tool(
        "edit_steps",
        "Add, remove or move steps and ingredients",
        "Change the structure of one recipe without rewriting it: operations run "
        "in order and the recipe is written once; if any is invalid nothing "
        "changes. Step titles, files and sub-recipes are kept. Ids come from "
        "get_recipe and change after the write, so read the recipe again. "
        "Each operation has `op` plus: add_ingredient (step_id, food, unit, "
        "amount, note, position), add_header (step_id, note, position), "
        "remove_ingredient (ingredient_id), move_ingredient (ingredient_id, "
        "step_id, position), add_step (instruction, name, time, ingredients, "
        "position), remove_step (step_id), move_step (step_id, position). "
        "position counts from 0; omit it to put the item last.",
        {
            R("recipe_id", "Recipe ID."): ID,
            R("operations", "Operations to apply in order."): [
                {
                    R("op", "add_ingredient, add_header, remove_ingredient, "
                            "move_ingredient, add_step, remove_step or move_step."): str,
                    O("step_id", "Step ID."): ID,
                    O("ingredient_id", "Ingredient ID."): ID,
                    O("position", "Place to insert, from 0."): ID,
                    O("food", "Food name."): str,
                    O("unit", "Unit name."): str,
                    O("amount", "Amount."): NUM,
                    O("note", "Note, or heading text for add_header."): str,
                    O("instruction", "Step instructions."): str,
                    O("name", "Step title."): str,
                    O("time", "Step minutes."): ID,
                    O("ingredients", "Ingredients of a new step."): [_INGREDIENT],
                }
            ],
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "create_recipe",
        "Create a Tandoor recipe",
        "Create a recipe. Foods, units and keywords are matched by name "
        "(case-insensitive) or created. To save a recipe from a web page use "
        "import_recipe_from_url instead.",
        {
            R("name", "Recipe title, max 128 characters."): str,
            R("steps", "Steps in order."): [_STEP],
            O("description", "Short summary, max 512 characters."): str,
            O("servings", "Servings the amounts make. Default 1."): ID,
            O("servings_text", "Servings label, e.g. 'cookies'."): str,
            O("working_time", "Active prep time in minutes."): ID,
            O("waiting_time", "Passive time in minutes, e.g. baking."): ID,
            O("source_url", "Web address the recipe came from."): str,
            O("keywords", "Keyword names."): [str],
            O("image_url", IMAGE_HELP): str,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "update_recipe",
        "Update a Tandoor recipe",
        "Change a recipe; only the fields given change. keywords and steps "
        "REPLACE the existing lists, and replacing steps loses step titles, "
        "files and sub-recipes, so read the recipe first and confirm with the "
        "user.",
        {
            R("id", "Recipe ID, from search_recipes."): ID,
            O("name", "Recipe title, max 128 characters."): str,
            O("description", "Short summary, max 512 characters."): str,
            O("servings", "Servings the amounts make."): ID,
            O("servings_text", "Servings label, e.g. 'cookies'."): str,
            O("working_time", "Active prep time in minutes."): ID,
            O("waiting_time", "Passive time in minutes."): ID,
            O("source_url", "Web address the recipe came from."): str,
            O("keywords", "Keyword names; replaces the list."): [str],
            O("steps", "Replaces ALL steps."): [_STEP],
            O("image_url", IMAGE_HELP): str,
        },
        WRITE_DESTRUCTIVE,
    ),
    _tool(
        "delete_recipe",
        "Delete a Tandoor recipe",
        "Permanently delete a recipe. This cannot be undone from here, and Tandoor "
        "also removes the recipe's meal plan entries, cook log and shopping links. "
        "Read the recipe and get the user's explicit confirmation first.",
        {R("id", "Recipe ID, from search_recipes."): ID},
        WRITE_DESTRUCTIVE,
    ),
    _tool(
        "import_recipe_from_url",
        "Import a recipe from a web page",
        "Import a recipe from a web page using Tandoor's own scraper and save "
        "it. Fails without writing anything if the page cannot be read. Does not "
        "check for a recipe already imported from the same page.",
        {R("url", "Address of the recipe page."): str},
        WRITE_ADDITIVE,
    ),
    _tool(
        "related_recipes",
        "Get similar Tandoor recipes",
        "List recipes Tandoor considers similar to the given one.",
        {R("id", "Recipe ID, from search_recipes."): ID},
        READ_ONLY,
    ),
    _tool(
        "add_recipe_to_shopping_list",
        "Add a recipe to the shopping list",
        "Put a recipe's ingredients on the shopping list at the given number of "
        "servings. Omit ingredients to add all of them.",
        {
            R("id", "Recipe ID, from search_recipes."): ID,
            O("servings", "Servings to shop for. Default 1."): ID,
            O("ingredients", "Ingredient IDs from get_recipe. Omit for all."): [ID],
            O("mealplan", "Meal plan ID to link the entries to."): ID,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "list_keywords",
        "List Tandoor keywords",
        "List recipe keywords (tags).",
        {O("query", "Name filter."): str, **PAGE},
        READ_ONLY,
    ),
    # foods and units
    _tool(
        "list_foods",
        "List Tandoor foods",
        "List foods (ingredients). Use the ids in shopping and pantry tools.",
        {O("query", "Name filter."): str, **PAGE},
        READ_ONLY,
    ),
    _tool(
        "get_food",
        "Get a Tandoor food",
        "Read one food.",
        {R("id", "Food ID, from list_foods."): ID},
        READ_ONLY,
    ),
    _tool(
        "create_food",
        "Create a Tandoor food",
        "Create a food. If a food with this name exists Tandoor returns it "
        "instead of creating a second one.",
        {
            R("name", "Food name, e.g. 'tomato'."): str,
            O("plural_name", "Plural form, e.g. 'tomatoes'."): str,
            O("description", "Free-text description."): str,
            O("food_onhand", "True marks the food as always on hand."): bool,
            O("supermarket_category_id", "Aisle category ID, from list_supermarket_categories."): ID,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "list_units",
        "List Tandoor units",
        "List measurement units.",
        {O("query", "Name filter."): str, **PAGE},
        READ_ONLY,
    ),
    _tool(
        "update_unit",
        "Rename a Tandoor unit",
        "Rename a unit (e.g. 'Tbsp' to 'tbsp'). Recipes pick up the new name. "
        "Use merge_units instead when another unit already has the right name.",
        {
            R("id", "Unit ID, from list_units."): ID,
            O("name", "New name."): str,
            O("plural_name", "New plural name."): str,
            O("dry_run", DRY_HELP): bool,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "merge_units",
        "Merge one Tandoor unit into another",
        "Move every ingredient that uses the source unit onto the target unit, then "
        "delete the source. Cannot be undone. Use dry_run first to see which "
        "recipes are affected.",
        {
            R("source_id", "Unit to remove."): ID,
            R("target_id", "Unit to keep."): ID,
            O("dry_run", DRY_HELP): bool,
        },
        WRITE_DESTRUCTIVE,
    ),
    _tool(
        "delete_unit",
        "Delete an unused Tandoor unit",
        "Delete a unit. Refused while any recipe or shopping entry still uses it; "
        "merge_units moves them first.",
        {R("id", "Unit ID."): ID, O("dry_run", DRY_HELP): bool,},
        WRITE_DESTRUCTIVE,
    ),
    _tool(
        "update_food",
        "Update a Tandoor food",
        "Rename a food or change its plural, description or aisle. Recipes and "
        "shopping entries pick up the new name. Use merge_foods instead when "
        "another food already has the right name.",
        {
            R("id", "Food ID, from list_foods."): ID,
            O("name", "New name."): str,
            O("plural_name", "New plural name."): str,
            O("description", "New description."): str,
            O("supermarket_category_id", "Aisle (supermarket category) ID."): ID,
            O("dry_run", DRY_HELP): bool,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "merge_foods",
        "Merge one Tandoor food into another",
        "Move every recipe ingredient and shopping entry that uses the source food "
        "onto the target food, then delete the source. Cannot be undone. Use "
        "dry_run first to see which recipes are affected.",
        {
            R("source_id", "Food to remove."): ID,
            R("target_id", "Food to keep."): ID,
            O("dry_run", DRY_HELP): bool,
        },
        WRITE_DESTRUCTIVE,
    ),
    _tool(
        "delete_food",
        "Delete an unused Tandoor food",
        "Delete a food. Refused while any recipe or shopping entry still uses it; "
        "merge_foods moves them first.",
        {R("id", "Food ID."): ID, O("dry_run", DRY_HELP): bool,},
        WRITE_DESTRUCTIVE,
    ),
    _tool(
        "list_recipes_using",
        "List recipes using a food or unit",
        "Show which recipes (up to 100) and how many shopping entries use one food "
        "or one unit. Give exactly one of food_id or unit_id.",
        {O("food_id", "Food ID."): ID, O("unit_id", "Unit ID."): ID},
        READ_ONLY,
    ),
    _tool(
        "update_ingredient",
        "Update one ingredient of a recipe",
        "Change one ingredient in place without touching the rest of the recipe. "
        "Ingredient ids come from get_recipe. Foods and units are matched by name "
        "or created; an empty unit clears it. Set is_header to turn a line such as "
        "'Sauce:' into a section heading.",
        {
            R("id", "Ingredient ID, from get_recipe."): ID,
            O("food", "Food name."): str,
            O("unit", "Unit name; empty text clears it."): str,
            O("amount", "Amount."): NUM,
            O("note", "Note."): str,
            O("is_header", "True to make this line a section heading."): bool,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "update_step",
        "Update one step of a recipe",
        "Change one step's title, instructions or time in place. Its ingredients "
        "are not touched. Step ids come from get_recipe.",
        {
            R("id", "Step ID, from get_recipe."): ID,
            O("name", "Step title."): str,
            O("instruction", "Instructions."): str,
            O("time", "Minutes."): ID,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "parse_ingredient",
        "Parse an ingredient line",
        "Split a line like '2 cups flour' into amount, unit and food. Tandoor "
        "creates any food or unit it does not already have. The returned ids can "
        "be used directly in the shopping and pantry tools.",
        {R("text", "One ingredient line, e.g. '2 cups flour'."): str},
        WRITE_IDEMPOTENT,
    ),
    # meal plan
    _tool(
        "list_meal_types",
        "List Tandoor meal types",
        "List meal types such as breakfast, lunch and dinner, with their ids.",
        None,
        READ_ONLY,
    ),
    _tool(
        "create_meal_type",
        "Create a Tandoor meal type",
        "Create a meal type such as Breakfast, Lunch or Dinner. Meals cannot be "
        "scheduled until at least one exists. Creating an existing name returns "
        "it unchanged.",
        {
            R("name", "Meal type name, e.g. 'Dinner'."): str,
            O("order", "Sort position, lowest first."): ID,
            O("color", "Hex colour, e.g. '#FF8800'."): str,
            O("time", "Usual time, HH:MM."): str,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "update_meal_type",
        "Update a Tandoor meal type",
        "Rename or restyle a meal type; only the fields given change.",
        {
            R("id", "Meal type ID, from list_meal_types."): ID,
            O("name", "New name."): str,
            O("order", "Sort position, lowest first."): ID,
            O("color", "Hex colour, e.g. '#FF8800'."): str,
            O("time", "Usual time, HH:MM."): str,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "list_meal_plans",
        "List the Tandoor meal plan",
        "List meal plan entries in a date range, for you and your household.",
        {
            O("from_date", f"Range start. {DATE_HELP}"): str,
            O("to_date", f"Range end. {DATE_HELP}"): str,
            **PAGE,
        },
        READ_ONLY,
    ),
    _tool(
        "get_meal_plan",
        "Get a Tandoor meal plan entry",
        "Read one meal plan entry.",
        {R("id", "Meal plan ID, from list_meal_plans."): ID},
        READ_ONLY,
    ),
    _tool(
        "create_meal_plan",
        "Add a meal to the Tandoor plan",
        "Schedule a recipe, or a titled entry such as a side dish, on a date.",
        _MEAL,
        WRITE_ADDITIVE,
    ),
    _tool(
        "bulk_create_meal_plans",
        "Add many meals to the Tandoor plan",
        "Schedule several meals in one request, for example a whole week. One "
        "failing entry does not stop the others; failures are listed with their "
        "position.",
        {R("entries", "Meals to create, each with the create_meal_plan fields."): [_MEAL]},
        WRITE_ADDITIVE,
    ),
    _tool(
        "update_meal_plan",
        "Update a Tandoor meal plan entry",
        "Change a meal plan entry; only the fields given change.",
        {
            R("id", "Meal plan ID, from list_meal_plans."): ID,
            O("recipe_id", "Recipe ID, from search_recipes. null removes the recipe."): NULLABLE_ID,
            O("title", "Entry title."): str,
            O("servings", "Number of servings."): NUM,
            O("from_date", f"New start. {DATE_HELP}"): str,
            O("to_date", f"New end. {DATE_HELP}"): str,
            O("meal_type_id", "Meal type ID, from list_meal_types."): ID,
            O("note", "Free-text note."): str,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "delete_meal_plan",
        "Remove a Tandoor meal plan entry",
        "Delete a meal plan entry. This also deletes the shopping entries linked "
        "to it.",
        {R("id", "Meal plan ID, from list_meal_plans."): ID},
        WRITE_DESTRUCTIVE,
    ),
    # shopping
    _tool(
        "list_shopping_lists",
        "List Tandoor shopping lists",
        "List the named shopping lists, for example one per store.",
        PAGE,
        READ_ONLY,
    ),
    _tool(
        "list_shopping_entries",
        "List the Tandoor shopping list",
        "List shopping entries: everything unchecked, plus items checked "
        "recently. Older checked entries are read with get_shopping_entry.",
        {
            O("mealplan", "Only entries added from this meal plan ID."): ID,
            O("updated_after", "Only entries updated at or after this ISO 8601 time."): str,
            **PAGE,
        },
        READ_ONLY,
    ),
    _tool(
        "get_shopping_entry",
        "Get a Tandoor shopping entry",
        "Read one shopping entry, including old checked ones the list hides.",
        {R("id", "Entry ID, from list_shopping_entries."): ID},
        READ_ONLY,
    ),
    _tool(
        "add_shopping_items",
        "Add items to the Tandoor shopping list",
        "Add several items by name in one request. Foods and units are matched "
        "by name or created, so no ids are needed. Duplicates of items already "
        "on the list are not merged.",
        {
            R("items", "Items to add."): [
                {
                    R("food", "Item name, e.g. 'eggs'."): str,
                    O("amount", "Quantity. Default 1."): NUM,
                    O("unit", "Unit name, e.g. 'kg'."): str,
                    O("aisle", AISLE_HELP): str,
                }
            ],
            O("shopping_list_ids", "Put the items on exactly these lists, from list_shopping_lists."): [ID],
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "create_shopping_entry",
        "Add one Tandoor shopping entry",
        "Add one shopping entry for an existing food. To add by name use "
        "add_shopping_items.",
        {
            R("amount", "Quantity, in the unit given."): NUM,
            R("food_id", "Food ID, from list_foods."): ID,
            O("unit_id", "Unit ID, from list_units."): NULLABLE_ID,
            O("checked", "Already bought. Default false."): bool,
            O("shopping_list_ids", "Put the entry on exactly these lists, from list_shopping_lists."): [ID],
            O("aisle", AISLE_HELP): str,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "update_shopping_entry",
        "Update a Tandoor shopping entry",
        "Change a shopping entry; only the fields given change. To mark things "
        "bought in bulk use bulk_check_shopping_entries.",
        {
            R("id", "Entry ID, from list_shopping_entries."): ID,
            O("amount", "Quantity."): NUM,
            O("food_id", "Food ID, from list_foods."): ID,
            O("unit_id", "Unit ID, from list_units. null clears it."): NULLABLE_ID,
            O("checked", "Bought or not."): bool,
            O("shopping_list_ids", "Exactly these lists. [] clears them."): [ID],
            O("aisle", AISLE_HELP): str,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "delete_shopping_entry",
        "Delete a Tandoor shopping entry",
        "Delete a shopping entry. To mark it bought, check it instead.",
        {R("id", "Entry ID, from list_shopping_entries."): ID},
        WRITE_DESTRUCTIVE,
    ),
    _tool(
        "bulk_check_shopping_entries",
        "Check off Tandoor shopping entries",
        "Check or uncheck many entries at once. Unknown ids are skipped silently.",
        {
            R("ids", "Entry IDs, from list_shopping_entries."): [ID],
            R("checked", "true checks (bought), false unchecks."): bool,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "list_supermarkets",
        "List Tandoor supermarkets",
        "List stores with the order of their aisle categories.",
        {O("query", "Name filter."): str, **PAGE},
        READ_ONLY,
    ),
    _tool(
        "list_supermarket_categories",
        "List Tandoor aisle categories",
        "List supermarket categories, used to group the shopping list by aisle.",
        PAGE,
        READ_ONLY,
    ),
    _tool(
        "create_supermarket_category",
        "Create a Tandoor aisle category",
        "Create an aisle category such as Produce. Use its name as `aisle` when "
        "adding to the shopping list. Names are unique.",
        {
            R("name", "Category name, e.g. 'Produce'."): str,
            O("description", "Free-text description."): str,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "create_supermarket",
        "Create a Tandoor supermarket",
        "Create a store. Then place aisle categories in it, in walking order, "
        "with add_category_to_supermarket.",
        {
            R("name", "Store name. Unique."): str,
            O("description", "Free-text description."): str,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "add_category_to_supermarket",
        "Place an aisle in a Tandoor supermarket",
        "Put an aisle category into a store at a position, so the shopping list "
        "can be ordered the way you walk the store.",
        {
            R("category_id", "Category ID, from list_supermarket_categories."): ID,
            R("supermarket_id", "Store ID, from list_supermarkets."): ID,
            O("order", "Position in the store, lowest first. Default 0."): ID,
        },
        WRITE_ADDITIVE,
    ),
    # pantry
    _tool(
        "list_inventory_locations",
        "List Tandoor pantry locations",
        "List inventory locations: pantry, fridge, freezer and so on.",
        PAGE,
        READ_ONLY,
    ),
    _tool(
        "list_inventory_entries",
        "List what is on hand in Tandoor",
        "List inventory (pantry) entries: what is on hand and where.",
        {
            O("location_id", "Only this location, from list_inventory_locations."): ID,
            O("food_id", "Only this food, from list_foods."): ID,
            O("include_empty", "Include entries with nothing left. Default false."): bool,
            **PAGE,
        },
        READ_ONLY,
    ),
    _tool(
        "add_inventory_item",
        "Add to the Tandoor pantry",
        "Add food to the inventory. Always creates a new entry, even if the "
        "food already has one at that location.",
        {
            R("food_id", "Food ID, from list_foods."): ID,
            R("unit_id", "Unit ID, from list_units."): ID,
            R("amount", "Quantity, greater than 0."): NUM,
            R("location_id", "Location ID, from list_inventory_locations."): ID,
            O("expires", "Expiry date, YYYY-MM-DD."): str,
            O("sub_location", "Spot within the location, e.g. a shelf."): str,
            O("note", "Free-text note, up to 256 characters."): str,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "update_inventory_entry",
        "Update a Tandoor pantry entry",
        "Change an inventory entry; only the fields given change.",
        {
            R("id", "Entry ID, from list_inventory_entries."): ID,
            O("food_id", "Food ID."): ID,
            O("unit_id", "Unit ID."): ID,
            O("amount", "Quantity, 0 or more."): NUM,
            O("location_id", "Location ID."): ID,
            O("expires", "Expiry date, YYYY-MM-DD. null clears it."): NULLABLE_STR,
            O("sub_location", "Spot within the location. null clears it."): NULLABLE_STR,
            O("note", "Free-text note. null clears it."): NULLABLE_STR,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "consume_inventory_item",
        "Use up pantry stock in Tandoor",
        "Use some or all of an inventory entry; the entry stays, at a lower "
        "amount. Identify it by entry_id, or by food_id (and optionally "
        "location_id) when the food has one entry. Give exactly one of amount or "
        "all. There is no unit conversion.",
        {
            O("entry_id", "Entry ID, from list_inventory_entries. Give this or food_id."): ID,
            O("food_id", "Food ID, from list_foods. Give this or entry_id."): ID,
            O("location_id", "Narrows food_id to one location."): ID,
            O("amount", "Amount to use, in the entry's unit."): NUM,
            O("all", "true uses up the whole entry."): bool,
            O("unit_id", "Must equal the entry's unit if given."): ID,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "move_inventory_item",
        "Move a Tandoor pantry entry",
        "Move a whole inventory entry to another location.",
        {
            R("entry_id", "Entry ID, from list_inventory_entries."): ID,
            R("to_location_id", "Target location ID."): ID,
            O("sub_location", "Spot within the new location."): str,
        },
        WRITE_IDEMPOTENT,
    ),
    _tool(
        "delete_inventory_entry",
        "Delete a Tandoor pantry entry",
        "Delete an inventory entry and its log rows. To record that stock was "
        "used, use consume_inventory_item instead.",
        {R("id", "Entry ID, from list_inventory_entries."): ID},
        WRITE_DESTRUCTIVE,
    ),
    # cook log
    _tool(
        "create_cook_log",
        "Log that a recipe was cooked",
        "Record that a recipe was cooked.",
        {
            R("recipe", "Recipe ID, from search_recipes."): ID,
            O("servings", "Servings made."): NUM,
            O("rating", "Whole-number rating."): ID,
            O("comment", "Free-text comment."): str,
            O("created_at", "When it was cooked, ISO 8601. Default now."): str,
        },
        WRITE_ADDITIVE,
    ),
    _tool(
        "list_cook_logs",
        "List Tandoor cooking history",
        "List cook log entries: what was cooked, when and how it went.",
        {O("recipe", "Only this recipe ID, from search_recipes."): ID, **PAGE},
        READ_ONLY,
    ),
]


class GetSkillTool(llm.Tool):
    """Serve the bundled skills and the household's own rules."""

    integration = DOMAIN
    name = f"{TOOL_PREFIX}get_skill"
    title = "Read a Tandoor skill"
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )

    def __init__(self, skills: dict[str, Skill], house_rules: str) -> None:
        """Describe the available skills, so a model can pick one."""
        self._skills = skills
        self._house_rules = house_rules.strip()
        listing = " ".join(f"{s.name}: {s.description}" for s in skills.values())
        self.description = (
            "Read the user's rules for working in Tandoor. Call this before "
            "changing recipes, foods, units or aisles, once per skill in a "
            f"conversation, and follow what it says. {listing} The result also "
            "has house_rules, the user's own rules, when they have set any; "
            "those win over the skill."
        )
        self.parameters = probatio.Schema(
            {R("name", "Skill to read."): probatio.In(list(skills))}
        )

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        """Return one skill, with the house rules when there are any."""
        skill = self._skills[tool_input.tool_args["name"]]
        data: JsonObjectType = {"name": skill.name, "skill": skill.content}
        if self._house_rules:
            data["house_rules"] = self._house_rules
        return llm.ToolResult(data=data)


# --------------------------------------------------------------------- API


@dataclass(slots=True, kw_only=True)
class TandoorLLMAPI(llm.API):
    """The Tandoor API, as offered to LLM clients.

    `llm.API` is a slotted dataclass, so `client` must be a declared field --
    assigning it to an instance afterwards raises AttributeError.
    """

    client: TandoorClient
    skills: dict[str, Skill]
    house_rules: str

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Build the tool set for one request."""
        # Built per request, so the date is always current. A model planning
        # "this week" has no other reliable source for today's date.
        today = dt_util.now()
        return llm.APIInstance(
            api=self,
            api_prompt=f"Today is {today:%A, %Y-%m-%d}.\n{API_PROMPT}",
            llm_context=llm_context,
            tools=[
                GetSkillTool(self.skills, self.house_rules),
                *_build_tools(self.client),
            ],
        )


def _build_tools(client: TandoorClient) -> list[llm.Tool]:
    """Return every tool that calls Tandoor, bound to the given client."""
    return [tool(client) for tool in TOOLS]


def async_register(
    hass: HomeAssistant,
    api_id: str,
    api_name: str,
    client: TandoorClient,
    skills: dict[str, Skill],
    house_rules: str,
) -> Any:
    """Register the Tandoor LLM API and return the unregister callback."""
    _LOGGER.debug("Registering Tandoor LLM API as %s", api_id)
    return llm.async_register_api(
        hass,
        TandoorLLMAPI(
            hass=hass,
            id=api_id,
            name=api_name,
            client=client,
            skills=skills,
            house_rules=house_rules,
        ),
    )
