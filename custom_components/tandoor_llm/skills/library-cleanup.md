---
name: library-cleanup
description: How to change existing data safely. Read before any bulk edit, merge, rename or delete, or when tidying the recipe library.
---
# Library cleanup

Read `recipe-style` as well for how names, rows and steps should look.

## Before changing anything
- Preview bulk edits, merges and deletes, then wait for the user's OK. Use `dry_run` where a tool has it.
- Merges and deletes cannot be undone. Say so when you ask.
- Refer to recipes by name as well as number.
- For step edits, show the exact text before and after.

## Finding problems
1. Call `audit_library` for the counts, then again with a category to list its items.
2. Treat the findings as suggestions. Similar names can be different foods: ginger and ground ginger, paprika and smoked paprika.
3. Read the recipes involved with `get_recipes`, up to 25 at a time, and work in small batches.

## Choosing the edit
Use the first of these that can do the job:
1. `update_ingredient` or `update_step` for one row or one step. Nothing else changes.
2. `edit_steps` to add, remove or move rows and steps. It keeps step titles, files and sub-recipes, but ids change, so read the recipe again afterwards.
3. `update_recipe` with `steps` only as a last resort. It replaces every step and can drop titles, files and sub-recipes.

`update_recipe` with `keywords` replaces the whole list, so include the ones to keep.

## Foods and units
- Rename with `update_food` or `update_unit` when the right name is free. When another food or unit already has it, use `merge_foods` or `merge_units`.
- A merge moves only the food or unit. If the old name carried prep or state ("boiling water"), list the affected recipes first and put that detail in each row's note afterwards.

## Reporting
Say what changed and what you left alone. List any recipe whose steps were rewritten, and flag data that looks wrong instead of quietly fixing it.
