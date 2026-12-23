---
name: recipe-style
description: How recipes, ingredients, foods and units are written. Read before creating, importing or editing a recipe, or naming a food or unit.
---
# Recipe style

When changing a recipe that already exists, read `library-cleanup` as well.

## Units
- Use lowercase abbreviations: tsp, tbsp, cup, oz, lb, g, ml. Write other units out: pkg, can, jar, clove, pinch.

## Foods
- A food is just the ingredient, one generic food per thing. Search `list_foods` for an existing one before making a new one.
- Prep, size and state go in the ingredient's note, separated by semicolons: `cooked; day-old`, `sliced`, `divided`. Water temperature is a note too.
- Keep placeholder foods such as `pasta`, `seasoning` or `spices` when the recipe really means "of choice".

## Ingredient rows
- Every real ingredient gets its own row, attached to the step that uses it. That includes salt, pepper and seasonings listed together as "each".
- Never put a food only in a note.
- A section label such as "Sauce" is a header row with the text in the note and no food attached.
- When a recipe says "X or Y", ask the user which to use.
- Never guess a missing amount. Leave it out, or ask.

## Step text
- Do not repeat amounts that are already in the ingredient rows. Keep an amount only when it is split between steps or "remaining", is per serving or for assembly, or is not in the rows. Keep times and temperatures.
- Keep rewording minimal. Change what breaks a rule and leave the rest as written.
- A step should say what to do. Do not leave it empty.

## Recipe fields
- All times are in minutes, never hours. `working_time` is hands-on; `waiting_time` is hands-off (marinating, chilling, baking, slow cooking).
- `servings` is a whole number. `servings_text` is only a label such as "cookies", never "Servings:".
- Add a meal-type keyword such as Dinner, plus a cuisine where one fits. Reuse names from `list_keywords`.
- Keep the source address when there is one.

## After an import
`import_recipe_from_url` saves the page as Tandoor reads it. Read the result with `get_recipe`, compare it with these rules, and show the user the fixes you propose.
