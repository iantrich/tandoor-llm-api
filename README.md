# Tandoor LLM API — Home Assistant

A Home Assistant custom integration that gives LLM clients, such as Claude,
tools for your [Tandoor Recipes](https://tandoor.dev/) server: recipes, meal
plan, shopping list and pantry.

It registers a Home Assistant **LLM API**. Home Assistant's
[Model Context Protocol Server](https://www.home-assistant.io/integrations/mcp_server/)
integration serves it to MCP clients, with sign-in handled by Home Assistant
and remote access through Home Assistant Cloud (Nabu Casa) or your own setup.

Tool definitions and Tandoor API behaviour are ported from
[Cliftonz/tandoor-recipe-mcp](https://github.com/Cliftonz/tandoor-recipe-mcp),
trimmed to the everyday kitchen workflow.

## Setup

1. In Tandoor, open **Settings → API** and create a token with **read and
   write** access.
2. Copy `custom_components/tandoor_llm` into your Home Assistant
   `custom_components` folder and restart.
3. Add the **Tandoor LLM API** integration and enter your Tandoor address and
   the token.
4. In the Model Context Protocol Server integration, select the **Tandoor** API.

Requires Tandoor 2.x and Home Assistant 2026.10 or newer.

## Skills and house rules

The rules for keeping a library tidy are served by the integration, so every
connected client gets the same ones. `get_skill` returns a skill by name:

| Skill | Covers |
|---|---|
| `recipe-style` | How recipes, ingredients, foods and units are written |
| `library-cleanup` | Previewing, merging, deleting and editing in place |
| `aisles` | Sorting foods into aisles |

The tools that change data name the skill to read first in their descriptions.
A tool is used because Home Assistant's MCP server sends clients no instructions
and does not let an integration add prompts or resources.

Skills are Markdown files in `custom_components/tandoor_llm/skills/`. Rules for
your own kitchen, such as default ingredients and your aisle map, go in **House
rules**: open the integration's **Configure** dialog. They are stored in Home
Assistant, returned with every skill, and win where the two differ.

## Aisles

In Tandoor the aisle belongs to the food, not to a shopping entry. `add_shopping_items`,
`create_shopping_entry` and `update_shopping_entry` take an optional `aisle` (the
name of a supermarket category). Setting it changes that food's aisle everywhere,
so the next list is sorted the same way. An unknown aisle name is refused rather
than created; make it first with `create_supermarket_category`.

## What you can do

- **Plan meals:** search recipes by food, keyword or book name, schedule them
  (a whole week in one request), add sides as titled entries.
- **Shop:** put a recipe's ingredients on the list, add loose items by name,
  check things off in bulk.
- **Keep the pantry:** see what is on hand and where, add stock, use it up,
  move it.
- **Manage recipes:** read, create and edit recipes, or import one from a web
  page with Tandoor's own scraper.
- **Remember what you cooked:** log it and read the history.

## Tools

All names are prefixed `tandoor_llm__`.

| Area | Tools |
|---|---|
| Guidance | `get_skill` |
| Recipes | `search_recipes`, `get_recipe`, `create_recipe`, `update_recipe` (**destructive**), `delete_recipe` (**destructive**), `update_ingredient`, `update_step`, `get_recipes`, `audit_library`, `edit_steps`, `import_recipe_from_url`, `related_recipes`, `list_keywords` |
| Foods and units | `list_foods`, `get_food`, `create_food`, `update_food`, `merge_foods` (**destructive**), `delete_food` (**destructive**), `list_units`, `update_unit`, `merge_units` (**destructive**), `delete_unit` (**destructive**), `list_recipes_using`, `parse_ingredient` |
| Meal plan | `list_meal_types`, `create_meal_type`, `update_meal_type`, `list_meal_plans`, `get_meal_plan`, `create_meal_plan`, `bulk_create_meal_plans`, `update_meal_plan`, `delete_meal_plan` (**destructive**) |
| Shopping | `list_shopping_lists`, `list_shopping_entries`, `get_shopping_entry`, `add_shopping_items`, `create_shopping_entry`, `update_shopping_entry`, `delete_shopping_entry` (**destructive**), `bulk_check_shopping_entries`, `add_recipe_to_shopping_list`, `list_supermarkets`, `list_supermarket_categories`, `create_supermarket`, `create_supermarket_category`, `add_category_to_supermarket` |
| Pantry | `list_inventory_locations`, `list_inventory_entries`, `add_inventory_item`, `update_inventory_entry`, `consume_inventory_item`, `move_inventory_item`, `delete_inventory_entry` (**destructive**) |
| Cook log | `create_cook_log`, `list_cook_logs` |

Cleaning up messy foods and units: the merge, rename and delete tools take `dry_run` to preview which recipes and shopping entries they would touch. Deleting a food or unit is refused while anything still uses it. `update_ingredient` and `update_step` edit one ingredient or step in place (ids come from `get_recipe`), so a fix does not rewrite the whole recipe. `get_recipes` reads up to 25 recipes per call. `audit_library` is a rule-based health check (counts first, then drill into a category): missing times or source, servings problems, amounts repeated in step text, waiting time that looks like hours, unused or aisle-less foods, and duplicate foods, units and recipes. Its findings are suggestions only. `edit_steps` adds, removes or moves ingredients and steps in one write while keeping step titles, files and sub-recipes; ids change after it runs.

Recipe photos: `create_recipe` and `update_recipe` take an `image_url`, and Tandoor downloads it. It must be a public http(s) address; addresses on your own network are refused. A photo attached to a chat cannot be uploaded. `import_recipe_from_url` copies the page's photo.

`add_shopping_items` is not in the Cliftonz server: it adds items by name,
creating foods and units as needed, so a model does not need ids for a
grocery run.

## Not ported

Admin, spaces, households, invite links, access tokens, AI providers, storage
and sync, export/import logs, user files, tree delete-previews and the generic
CRUD for foods, units, keywords and properties. They are out of scope for
cooking, and every tool costs the model context.

## Before you start

Meal types can be created through the tools (`create_meal_type`); nothing can be
scheduled until one exists. Set these up in Tandoor itself:

- **A household and inventory locations**, if you want the pantry tools. Create
  them in Tandoor itself: creating a location through its API returned a 500 on
  the instance this was tested against, so there is no tool for it.

## Known limits

- Some recipe sites block Tandoor's scraper (some return 402 or 403). Those
  imports fail cleanly without writing anything; try another site or add the
  recipe by hand.
- Importing a recipe also creates its keywords and any new foods in Tandoor.

- `import_recipe_from_url` uses only Tandoor's scraper (no JSON-LD fallback)
  and does not copy the page's photo.
- It refuses a page already saved, but only when the source URL matches exactly.
- Recipe `update_recipe` with `steps` replaces all steps and loses step titles.

## Development

```
pip install homeassistant pytest pytest-asyncio
pytest
```
