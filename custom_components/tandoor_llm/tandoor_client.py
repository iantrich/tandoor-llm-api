"""Async client for the Tandoor Recipes 2.x API.

Ported from Cliftonz/tandoor-recipe-mcp, limited to recipes, meal plan,
shopping, pantry (inventory), cook log and supermarkets. Methods return small
JSON-ready dicts so the LLM tools can hand them straight to the model.

Tandoor quirks handled here (all learned from the reference implementation):
- A meal plan's nested `recipe` and `meal_type` must carry their names, so
  they are fetched before every write; bare `{id}` is rejected with a 400.
- A meal plan's `servings` is a string and its dates need a time part.
- Meal plan GET/PATCH/DELETE by id only find entries inside a date window, so
  a wide one is always sent.
- Foods, units and keywords are matched by name or created on demand.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import random
import time
from typing import Any

import aiohttp
from yarl import URL

from . import audit

_LOGGER = logging.getLogger(__name__)

RETRY_STATUSES = {429, 502, 503, 504}
MAX_RETRIES = 3
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)
MAX_KEYWORDS = 50
BULK_READ_LIMIT = 25
BULK_CONCURRENCY = 5
MAX_PAGES = 50
AUDIT_CACHE_SECONDS = 300
# Tandoor only finds a meal plan by id inside a date window.
ANY_DATE = {"from_date": "0001-01-01", "to_date": "9999-12-31"}


class TandoorAPIError(Exception):
    """Tandoor answered with an error, or could not be reached."""

    def __init__(self, status: int, message: str) -> None:
        """Keep the HTTP status (0 when the server was unreachable)."""
        super().__init__(message)
        self.status = status


class TandoorAuthError(TandoorAPIError):
    """The token was rejected or lacks permission."""


class ValidationError(Exception):
    """The request was refused before anything was sent."""


def normalize_url(raw: str) -> str:
    """Reduce whatever was pasted to `scheme://host[:port]`."""
    raw = raw.strip()
    if "://" not in raw:
        raw = f"https://{raw}"
    url = URL(raw)
    if not url.host:
        raise ValueError("not a URL")
    return str(url.origin())


def _q(**kwargs: Any) -> list[tuple[str, str]]:
    """Query string pairs: None drops out, lists repeat, bools are lowercase."""
    pairs: list[tuple[str, str]] = []
    for key, value in kwargs.items():
        if value is None:
            continue
        for item in value if isinstance(value, (list, tuple)) else [value]:
            pairs.append((key, str(item).lower() if isinstance(item, bool) else str(item)))
    return pairs


async def check_public_url(url: str) -> None:
    """Refuse an image address that is not on the public internet.

    Tandoor fetches the image itself, from inside the user's network, so a link
    to a router, Home Assistant or a cloud metadata address must not get through.
    shortcut: Tandoor resolves the name again when it fetches, so a hostile DNS
    server could answer differently the second time; upgrade by downloading the
    image here and uploading the bytes.
    """
    parts = URL(url)
    host = (parts.host or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        raise ValidationError("The image address must be an http or https URL.")
    if host == "localhost" or host.endswith((".local", ".internal", ".lan", ".home.arpa")):
        raise ValidationError("The image address must be on the public internet.")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, None)
    except OSError as err:
        raise ValidationError(f"Could not look up {host}.") from err
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ValidationError("The image address must be on the public internet.")


def _midnight(value: str) -> str:
    """Tandoor rejects a bare YYYY-MM-DD for meal plan dates."""
    return f"{value}T00:00:00" if len(value) == 10 else value


def _results(page: Any) -> list[dict[str, Any]]:
    """Some endpoints page, some return a bare list."""
    if isinstance(page, dict):
        return page.get("results") or []
    return page or []


def _page(page: Any, slim) -> dict[str, Any]:
    """A paged response, slimmed, with a flag saying whether more exist."""
    if not isinstance(page, dict) or "results" not in page:
        return {"results": [slim(r) for r in _results(page)]}
    return {
        "count": page.get("count"),
        "has_more": bool(page.get("next")),
        "results": [slim(r) for r in page["results"]],
    }


def _name(obj: Any) -> str | None:
    return obj.get("name") if isinstance(obj, dict) else None


def _id(obj: Any) -> int | None:
    return obj.get("id") if isinstance(obj, dict) else None


# ------------------------------------------------------------------- slimming


def slim_recipe(r: dict[str, Any]) -> dict[str, Any]:
    """A recipe with its steps and ingredients, minus the noisy fields."""
    return {
        "id": r.get("id"),
        "name": r.get("name"),
        "description": r.get("description"),
        "servings": r.get("servings"),
        "servings_text": r.get("servings_text"),
        "working_time": r.get("working_time"),
        "waiting_time": r.get("waiting_time"),
        "source_url": r.get("source_url"),
        "rating": r.get("rating"),
        "last_cooked": r.get("last_cooked"),
        "keywords": [n for k in r.get("keywords") or [] if (n := k.get("name") or k.get("label"))],
        "steps": [
            {
                "id": s.get("id"),
                "name": s.get("name") or None,
                "instruction": s.get("instruction"),
                "time": s.get("time") or None,
                "ingredients": [
                    {
                        "id": i.get("id"),
                        "food": _name(i.get("food")),
                        "unit": _name(i.get("unit")),
                        "amount": i.get("amount"),
                        "note": i.get("note") or None,
                        "is_header": bool(i.get("is_header")),
                    }
                    for i in s.get("ingredients") or []
                ],
            }
            for s in r.get("steps") or []
        ],
    }


def slim_overview(r: dict[str, Any]) -> dict[str, Any]:
    """A recipe as it appears in a search result."""
    return {
        "id": r.get("id"),
        "name": r.get("name"),
        "description": r.get("description"),
        "servings": r.get("servings"),
        "rating": r.get("rating"),
        "keywords": [n for k in r.get("keywords") or [] if (n := k.get("name") or k.get("label"))],
    }


def slim_meal(m: dict[str, Any]) -> dict[str, Any]:
    """A meal plan entry."""
    return {
        "id": m.get("id"),
        "title": m.get("title") or None,
        "note": m.get("note") or None,
        "servings": m.get("servings"),
        "from_date": m.get("from_date"),
        "to_date": m.get("to_date"),
        "recipe_id": _id(m.get("recipe")),
        "recipe": _name(m.get("recipe")),
        "meal_type_id": _id(m.get("meal_type")),
        "meal_type": _name(m.get("meal_type")),
    }


def slim_food(f: dict[str, Any]) -> dict[str, Any]:
    """A food."""
    return {
        "id": f.get("id"),
        "name": f.get("name"),
        "plural_name": f.get("plural_name"),
        "on_hand": f.get("food_onhand"),
        "supermarket_category": _name(f.get("supermarket_category")),
        "supermarket_category_id": _id(f.get("supermarket_category")),
    }


def slim_unit(u: dict[str, Any]) -> dict[str, Any]:
    """A unit of measure."""
    return {"id": u.get("id"), "name": u.get("name"), "plural_name": u.get("plural_name")}


def slim_keyword(k: dict[str, Any]) -> dict[str, Any]:
    """A keyword."""
    return {"id": k.get("id"), "name": k.get("name"), "description": k.get("description")}


def slim_shopping_entry(e: dict[str, Any]) -> dict[str, Any]:
    """A shopping list entry."""
    return {
        "id": e.get("id"),
        "food": _name(e.get("food")),
        "food_id": _id(e.get("food")),
        "unit": _name(e.get("unit")),
        "unit_id": _id(e.get("unit")),
        "amount": e.get("amount"),
        "checked": e.get("checked"),
        # The aisle is the food's supermarket category.
        "aisle": _name((e.get("food") or {}).get("supermarket_category")),
        "list_recipe": e.get("list_recipe"),
        "shopping_lists": [
            {"id": x.get("id"), "name": x.get("name")} for x in e.get("shopping_lists") or []
        ],
    }


def slim_location(loc: dict[str, Any]) -> dict[str, Any]:
    """An inventory location."""
    return {"id": loc.get("id"), "name": loc.get("name"), "is_freezer": loc.get("is_freezer")}


def slim_inventory(e: dict[str, Any]) -> dict[str, Any]:
    """An inventory (pantry) entry."""
    loc = e.get("inventory_location") or {}
    return {
        "id": e.get("id"),
        "food": _name(e.get("food")),
        "food_id": _id(e.get("food")),
        "amount": e.get("amount"),
        "unit": _name(e.get("unit")),
        "unit_id": _id(e.get("unit")),
        "location": loc.get("name"),
        "location_id": loc.get("id"),
        "sub_location": e.get("sub_location"),
        "expires": e.get("expires"),
        "note": e.get("note"),
    }


def slim_cook_log(c: dict[str, Any]) -> dict[str, Any]:
    """A cook log entry."""
    return {
        "id": c.get("id"),
        "recipe_id": c.get("recipe"),
        "servings": c.get("servings"),
        "rating": c.get("rating"),
        "comment": c.get("comment"),
        "created_at": c.get("created_at"),
    }


# --------------------------------------------------------------------- client


class TandoorClient:
    """Talks to one Tandoor instance with an API token."""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str) -> None:
        """Bind to a session (owned by the caller), a base URL and a token."""
        self._session = session
        self._base_url = normalize_url(url)
        self._token = token
        self._recipe_cache: dict[int, tuple[Any, dict[str, Any]]] = {}
        self._recipe_cache_expires = 0.0

    # ---------------------------------------------------------------- plumbing

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        body: Any = None,
        form: dict[str, str] | None = None,
    ) -> Any:
        """Send one request, retrying transient failures, and return the JSON."""
        if method != "GET":
            self._recipe_cache.clear()
        url = f"{self._base_url}{path}"
        headers = {"Authorization": f"Bearer {self._token}"}
        for attempt in range(MAX_RETRIES + 1):
            try:
                data = None
                if form:  # a FormData cannot be sent twice, so build one per attempt
                    data = aiohttp.FormData(default_to_multipart=True)  # Tandoor rejects urlencoded
                    for key, value in form.items():
                        data.add_field(key, value)
                async with self._session.request(
                    method, url, params=params, json=body, data=data, headers=headers,
                    timeout=REQUEST_TIMEOUT,
                ) as resp:
                    status, text = resp.status, await resp.text()
                    retry_after = resp.headers.get("Retry-After")
            except (aiohttp.ClientError, TimeoutError) as err:
                # Only reads are replayed: a write may have gone through.
                if method == "GET" and attempt < MAX_RETRIES:
                    await asyncio.sleep(_backoff(attempt, None))
                    continue
                raise TandoorAPIError(
                    0, self._redact(f"Could not reach Tandoor: {err}")
                ) from err
            # A POST that failed server-side may still have written.
            replayable = not (method == "POST" and status >= 500)
            if status in RETRY_STATUSES and attempt < MAX_RETRIES and replayable:
                await asyncio.sleep(_backoff(attempt, retry_after))
                continue
            if status >= 400:
                raise self._error(status, text)
            if status == 204 or not text:
                return None
            try:
                return json.loads(text)
            except ValueError as err:
                raise TandoorAPIError(
                    status, self._redact(f"Tandoor returned non-JSON: {text[:200]}")
                ) from err
        raise TandoorAPIError(0, "Tandoor request failed")  # pragma: no cover

    def _error(self, status: int, text: str) -> TandoorAPIError:
        detail = text[:500]
        try:
            data = json.loads(text)
            detail = data.get("detail") if isinstance(data, dict) and data.get("detail") else json.dumps(data)[:500]
        except ValueError:
            pass
        message = self._redact(f"Tandoor returned {status}: {detail}")
        if status in (401, 403):
            return TandoorAuthError(status, message)
        return TandoorAPIError(status, message)

    async def validate(self) -> None:
        """Raise if the URL or token do not work (used by the config flow)."""
        await self.request("GET", "/api/meal-type/", params=_q(page_size=1))

    async def _find_or_create(self, endpoint: str, name: str, cache: dict) -> dict[str, Any]:
        """Match a food, unit or keyword by name (case-insensitive) or create it."""
        key = (endpoint, name.strip().lower())
        if key in cache:
            return cache[key]
        needle = name.strip().lower()

        async def lookup() -> dict[str, Any] | None:
            page = await self.request("GET", endpoint, params=_q(query=name.strip(), page_size=50))
            return next(
                (r for r in _results(page) if (r.get("name") or "").lower() == needle), None
            )

        found = await lookup()
        if found is None:
            try:
                found = await self.request("POST", endpoint, body={"name": name.strip()})
            except TandoorAPIError:
                # Lost a race with another writer: theirs is as good as ours.
                found = await lookup()
                if found is None:
                    raise
        cache[key] = found
        return found

    async def _resolve(self, kind: str, names: list[str] | None) -> tuple[list[int], list[str]]:
        """Names to ids: exact match first, then substring. Unmatched come back."""
        ids: list[int] = []
        missing: list[str] = []
        for name in names or []:
            needle = name.strip().lower()
            if not needle:
                continue
            if kind == "book":
                page = await self.request("GET", "/api/recipe-book/", params=_q(page_size=100))
            else:
                page = await self.request("GET", f"/api/{kind}/", params=_q(query=needle, page_size=20))
            rows = _results(page)
            hit = next((r for r in rows if (r.get("name") or "").lower() == needle), None) or next(
                (r for r in rows if needle in (r.get("name") or "").lower()), None
            )
            if hit:
                ids.append(hit["id"])
            else:
                missing.append(name)
        return ids, missing

    # ----------------------------------------------------------------- recipes

    async def search_recipes(
        self,
        query: str | None = None,
        foods: list[str] | None = None,
        exclude_foods: list[str] | None = None,
        keywords: list[str] | None = None,
        exclude_keywords: list[str] | None = None,
        books: list[str] | None = None,
        rating_gte: int | None = None,
        rating_lte: int | None = None,
        timescooked_gte: int | None = None,
        timescooked_lte: int | None = None,
        makenow: bool | None = None,
        random_order: bool | None = None,
        sort_order: str | None = None,
        page: int | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """Search recipes, resolving food, keyword and book names to ids."""
        f_ids, f_missing = await self._resolve("food", foods)
        xf_ids, xf_missing = await self._resolve("food", exclude_foods)
        k_ids, k_missing = await self._resolve("keyword", keywords)
        xk_ids, xk_missing = await self._resolve("keyword", exclude_keywords)
        b_ids, b_missing = await self._resolve("book", books)
        data = await self.request(
            "GET",
            "/api/recipe/",
            params=_q(
                query=query, foods_and=f_ids, foods_and_not=xf_ids, keywords_or=k_ids,
                keywords_or_not=xk_ids, books_or=b_ids, rating_gte=rating_gte,
                rating_lte=rating_lte, timescooked_gte=timescooked_gte,
                timescooked_lte=timescooked_lte, makenow=makenow, random=random_order,
                sort_order=sort_order, page=page, page_size=page_size or 25,
            ),
        )
        out = _page(data, slim_overview)
        unmatched = {
            k: v
            for k, v in {
                "foods": f_missing, "exclude_foods": xf_missing, "keywords": k_missing,
                "exclude_keywords": xk_missing, "books": b_missing,
            }.items()
            if v
        }
        if unmatched:
            out["unmatched_names"] = unmatched
        return out

    async def get_recipe(self, id: int) -> dict[str, Any]:
        """One recipe with steps and ingredients."""
        return slim_recipe(await self.request("GET", f"/api/recipe/{id}/"))

    async def _steps(self, steps: list[dict[str, Any]], cache: dict) -> list[dict[str, Any]]:
        out = []
        for n, step in enumerate(steps):
            ingredients = []
            for m, ing in enumerate(step.get("ingredients") or []):
                food = await self._find_or_create("/api/food/", ing["food"], cache)
                unit = (
                    await self._find_or_create("/api/unit/", ing["unit"], cache)
                    if ing.get("unit")
                    else None
                )
                ingredients.append(
                    {
                        "food": food, "unit": unit, "amount": ing.get("amount", 0),
                        "note": ing.get("note", ""), "order": m, "is_header": False,
                        "no_amount": False,
                    }
                )
            out.append(
                {
                    "name": step.get("name", ""), "instruction": step["instruction"],
                    "ingredients": ingredients, "time": step.get("time", 0), "order": n,
                    "show_as_header": False,
                }
            )
        return out

    async def _keywords(self, names: list[str], cache: dict) -> list[dict[str, Any]]:
        return [await self._find_or_create("/api/keyword/", n, cache) for n in names]

    async def create_recipe(
        self,
        name: str,
        steps: list[dict[str, Any]],
        description: str | None = None,
        servings: int | None = None,
        servings_text: str | None = None,
        working_time: int = 0,
        waiting_time: int = 0,
        source_url: str | None = None,
        keywords: list[str] | None = None,
        image_url: str | None = None,
    ) -> dict[str, Any]:
        """Create a recipe; foods, units and keywords are matched by name."""
        if image_url:
            await check_public_url(image_url)  # refuse before writing anything
        cache: dict = {}
        body = {
            "name": name, "description": description, "servings": servings or 1,
            "servings_text": servings_text, "working_time": working_time,
            "waiting_time": waiting_time, "source_url": source_url,
            "keywords": await self._keywords(keywords or [], cache),
            "steps": await self._steps(steps, cache),
            "internal": True, "show_ingredient_overview": True, "private": False,
        }
        # Tandoor rejects null for text fields it would happily default.
        body = {k: v for k, v in body.items() if v is not None}
        made = await self.request("POST", "/api/recipe/", body=body)
        return await self._with_image(slim_recipe(made), made["id"], image_url)

    async def _with_image(
        self, recipe: dict[str, Any], recipe_id: int, image_url: str | None
    ) -> dict[str, Any]:
        """Attach a photo after the recipe is saved. A photo failure never loses the recipe."""
        if not image_url:
            return recipe
        try:
            await self.request(
                "PUT", f"/api/recipe/{recipe_id}/image/", form={"image_url": image_url}
            )
        except TandoorAPIError as err:
            return {**recipe, "image_error": f"The recipe was saved but its photo was not: {err}"}
        return {**recipe, "image_set": True}

    async def update_recipe(
        self, id: int, image_url: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        """Change only the given fields. `steps` and `keywords` replace the lists."""
        if not fields and not image_url:
            raise ValidationError("Give at least one field to change.")
        if image_url:
            await check_public_url(image_url)  # refuse before writing anything
        cache: dict = {}
        if "steps" in fields:
            fields["steps"] = await self._steps(fields["steps"], cache)
        if "keywords" in fields:
            fields["keywords"] = await self._keywords(fields["keywords"], cache)
        if fields:
            recipe = slim_recipe(await self.request("PATCH", f"/api/recipe/{id}/", body=fields))
        else:
            recipe = await self.get_recipe(id)
        return await self._with_image(recipe, id, image_url)

    # ----------------------------------------------------- bulk reads and audit

    async def _all_pages(self, path: str, **params: Any) -> list[dict[str, Any]]:
        """Every row of a paged endpoint (200 a page, at most MAX_PAGES pages)."""
        rows: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            data = await self.request("GET", path, params=_q(page=page, page_size=200, **params))
            rows += _results(data)
            if not (isinstance(data, dict) and data.get("next")):
                break
        return rows

    async def _recipes_by_id(self, ids: list[int]) -> dict[int, dict[str, Any]]:
        """Full recipes, read BULK_CONCURRENCY at a time. A failed read is reported, not fatal."""
        gate = asyncio.Semaphore(BULK_CONCURRENCY)
        out: dict[int, dict[str, Any]] = {}

        async def one(id_: int) -> None:
            async with gate:
                try:
                    out[id_] = slim_recipe(await self.request("GET", f"/api/recipe/{id_}/"))
                except TandoorAPIError as err:
                    out[id_] = {"id": id_, "error": str(err)}

        await asyncio.gather(*(one(i) for i in ids))
        return out

    async def get_recipes(self, ids: list[int]) -> dict[str, Any]:
        """Several full recipes in one call."""
        ids = list(dict.fromkeys(ids))
        if not ids:
            raise ValidationError("Give at least one recipe id.")
        if len(ids) > BULK_READ_LIMIT:
            raise ValidationError(f"At most {BULK_READ_LIMIT} recipes per call.")
        found = await self._recipes_by_id(ids)
        return {"recipes": [found[i] for i in ids]}

    async def _library(self) -> dict[str, Any]:
        """Every recipe in full, foods and units.

        Recipes are cached so paging through findings does not re-read them all.
        Editing a step, ingredient, food or unit leaves the recipe's updated_at
        alone, so any write through this client also empties the cache, and it
        expires to pick up such edits made in Tandoor itself.
        """
        if time.monotonic() >= self._recipe_cache_expires:
            self._recipe_cache.clear()
            self._recipe_cache_expires = time.monotonic() + AUDIT_CACHE_SECONDS
        overview = await self._all_pages("/api/recipe/")
        stale = [
            r["id"] for r in overview
            if self._recipe_cache.get(r["id"], (None,))[0] != r.get("updated_at") or r.get("updated_at") is None
        ]
        fetched = await self._recipes_by_id(stale)
        stamps = {r["id"]: r.get("updated_at") for r in overview}
        for id_, recipe in fetched.items():
            if "error" not in recipe:
                self._recipe_cache[id_] = (stamps.get(id_), recipe)
        live = {r["id"] for r in overview}
        for gone in set(self._recipe_cache) - live:
            del self._recipe_cache[gone]
        recipes = [
            self._recipe_cache[i][1] if i in self._recipe_cache else fetched[i]
            for i in sorted(live)
        ]
        return {
            "recipes": recipes,
            "foods": await self._all_pages("/api/food/"),
            "units": await self._all_pages("/api/unit/"),
        }

    async def audit_library(
        self, category: str | None = None, page: int | None = None, page_size: int | None = None
    ) -> dict[str, Any]:
        """Rule-based health check of recipes, foods and units; nothing is changed.

        Without a category: how many findings each check has. With one: those
        findings, paged.
        """
        lib = await self._library()
        findings: dict[str, list[dict[str, Any]]] = {}
        good = [r for r in lib["recipes"] if "error" not in r]
        for r in good:
            for check, detail in audit.recipe_problems(r).items():
                findings.setdefault(check, []).append(
                    {"recipe_id": r["id"], "name": r["name"], "detail": detail}
                )
        for r in lib["recipes"]:
            if "error" in r:
                findings.setdefault("unreadable_recipe", []).append(
                    {"recipe_id": r["id"], "detail": r["error"]}
                )
        used_foods = {
            i["food"].casefold() for r in good for s in r["steps"] for i in s["ingredients"] if i["food"]
        }
        used_units = {
            i["unit"].casefold() for r in good for s in r["steps"] for i in s["ingredients"] if i["unit"]
        }
        unread = bool(len(good) != len(lib["recipes"]))
        if not unread:
            findings["unused_foods"] = [
                {"food_id": f["id"], "name": f["name"], "detail": "in no recipe (check the pantry and shopping list before deleting)"}
                for f in lib["foods"] if (f.get("name") or "").casefold() not in used_foods
            ]
            findings["unused_units"] = [
                {"unit_id": u["id"], "name": u["name"], "detail": "in no recipe"}
                for u in lib["units"] if (u.get("name") or "").casefold() not in used_units
            ]
        findings["foods_without_aisle"] = [
            {"food_id": f["id"], "name": f["name"]}
            for f in lib["foods"]
            if not f.get("supermarket_category") and (f.get("name") or "").casefold() in used_foods
        ]
        findings["duplicate_foods"] = audit.duplicate_groups(
            [{"id": f["id"], "name": f["name"]} for f in lib["foods"]]
        )
        findings["duplicate_units"] = audit.duplicate_groups(
            [{"id": u["id"], "name": u["name"]} for u in lib["units"]]
        )
        findings["duplicate_recipes"] = audit.duplicate_recipes(good)
        findings = {k: v for k, v in findings.items() if v}
        if category is None:
            return {
                "recipes_checked": len(good),
                "counts": {k: len(v) for k, v in sorted(findings.items())},
                "note": "Call again with category=<name> to see the items. These are "
                        "suggestions; merging or deleting needs the user's confirmation.",
            }
        if category not in findings:
            return {"category": category, "total": 0, "results": [],
                    "available": sorted(findings)}
        size, number = max(1, min(page_size or 50, 200)), max(1, page or 1)
        rows = findings[category]
        start = (number - 1) * size
        return {"category": category, "total": len(rows), "page": number,
                "has_more": start + size < len(rows), "results": rows[start:start + size]}

    # ------------------------------------------------------------- step editing

    async def edit_steps(self, recipe_id: int, operations: list[dict[str, Any]]) -> dict[str, Any]:
        """Add, remove or move steps and ingredients, keeping everything else.

        Reads the recipe, applies every operation in order to that copy, and
        writes it back once. Step titles, files and sub-recipes are carried
        through. If any operation is invalid nothing is written. Step and
        ingredient ids change when the write succeeds, so re-read afterwards.
        """
        if not operations:
            raise ValidationError("Give at least one operation.")
        raw = await self.request("GET", f"/api/recipe/{recipe_id}/")
        steps: list[dict[str, Any]] = [dict(s) for s in raw.get("steps") or []]
        cache: dict = {}

        def find_step(step_id: Any) -> dict[str, Any]:
            for step in steps:
                if step.get("id") == step_id:
                    return step
            raise ValidationError(f"Step {step_id} is not in recipe {recipe_id}.")

        def find_ingredient(ing_id: Any) -> tuple[dict[str, Any], int]:
            for step in steps:
                for n, ing in enumerate(step.get("ingredients") or []):
                    if ing.get("id") == ing_id:
                        return step, n
            raise ValidationError(f"Ingredient {ing_id} is not in recipe {recipe_id}.")

        def place(rows: list, row: Any, position: int | None) -> None:
            rows.insert(len(rows) if position is None else max(0, min(position, len(rows))), row)

        for n, op in enumerate(operations, 1):
            kind = op.get("op")
            where = f"operation {n} ({kind})"
            try:
                if kind == "add_ingredient":
                    step = find_step(op.get("step_id"))
                    if not op.get("food"):
                        raise ValidationError("food is required.")
                    place(step.setdefault("ingredients", []), {
                        "food": op["food"], "unit": op.get("unit"), "amount": op.get("amount", 0),
                        "note": op.get("note", ""), "is_header": False, "no_amount": False,
                    }, op.get("position"))
                elif kind == "add_header":
                    step = find_step(op.get("step_id"))
                    if not op.get("note"):
                        raise ValidationError("note (the heading text) is required.")
                    place(step.setdefault("ingredients", []), {
                        "food": None, "unit": None, "amount": 0, "note": op["note"],
                        "is_header": True, "no_amount": True,
                    }, op.get("position"))
                elif kind == "remove_ingredient":
                    step, at = find_ingredient(op.get("ingredient_id"))
                    del step["ingredients"][at]
                elif kind == "move_ingredient":
                    step, at = find_ingredient(op.get("ingredient_id"))
                    row = step["ingredients"].pop(at)
                    place(find_step(op.get("step_id"))["ingredients"], row, op.get("position"))
                elif kind == "add_step":
                    if not op.get("instruction"):
                        raise ValidationError("instruction is required.")
                    place(steps, {
                        "name": op.get("name", ""), "instruction": op["instruction"],
                        "time": op.get("time", 0), "show_as_header": False,
                        "ingredients": [
                            {"food": i["food"], "unit": i.get("unit"), "amount": i.get("amount", 0),
                             "note": i.get("note", ""), "is_header": False, "no_amount": False}
                            for i in op.get("ingredients") or []
                        ],
                    }, op.get("position"))
                elif kind == "remove_step":
                    steps.remove(find_step(op.get("step_id")))
                elif kind == "move_step":
                    step = find_step(op.get("step_id"))
                    steps.remove(step)
                    place(steps, step, op.get("position"))
                else:
                    raise ValidationError(
                        "op must be one of add_ingredient, add_header, remove_ingredient, "
                        "move_ingredient, add_step, remove_step, move_step."
                    )
            except ValidationError as err:
                raise ValidationError(f"{where}: {err} Nothing was changed.") from err

        # Every operation is valid: only now look up or create the foods and units
        # that new rows give by name.
        for step in steps:
            for ing in step.get("ingredients") or []:
                for kind in ("food", "unit"):
                    if isinstance(ing.get(kind), str):
                        ing[kind] = (await self._find_or_create(f"/api/{kind}/", ing[kind], cache)
                                     if ing[kind] else None)

        body_steps = []
        for order, step in enumerate(steps):
            row = {k: v for k, v in step.items() if k not in ("id", "step_recipe_data")}
            row["order"] = order
            row["ingredients"] = [
                {**{k: v for k, v in ing.items() if k != "id"}, "order": m}
                for m, ing in enumerate(step.get("ingredients") or [])
            ]
            body_steps.append(row)
        made = await self.request("PATCH", f"/api/recipe/{recipe_id}/", body={"steps": body_steps})
        return slim_recipe(made)

    async def delete_recipe(self, id: int) -> dict[str, Any]:
        """Delete a recipe for good. Tandoor also removes its meal plan entries, cook log and shopping links."""
        recipe = await self.request("GET", f"/api/recipe/{id}/")
        await self.request("DELETE", f"/api/recipe/{id}/")
        return {"deleted": True, "id": id, "name": recipe.get("name")}

    async def import_recipe_from_url(self, url: str) -> dict[str, Any]:
        """Scrape a page with Tandoor's own scraper and save the result."""
        resp = await self.request("POST", "/api/recipe-from-source/", body={"url": url})
        scraped = (resp or {}).get("recipe")
        if (resp or {}).get("error") or not (scraped and scraped.get("name") and scraped.get("steps")):
            msg = (resp or {}).get("msg") or "no usable recipe found"
            raise ValidationError(f"Tandoor could not import {url}: {msg}")
        # Recipe lists do not include source URLs; the scraper reports exact matches.
        if existing := resp.get("duplicates"):
            raise ValidationError(
                f"Already saved as recipe {existing[0]['id']} ({existing[0]['name']!r}) with this "
                "source URL. Nothing was imported."
            )
        steps = [
            {
                "instruction": s.get("instruction") or "",
                "ingredients": [
                    {
                        "food": i["food"]["name"],
                        "unit": (i.get("unit") or {}).get("name"),
                        "amount": i["amount"] if isinstance(i.get("amount"), (int, float)) else 0,
                        "note": i.get("note") or "",
                    }
                    for i in s.get("ingredients") or []
                    if (i.get("food") or {}).get("name")
                ],
            }
            for s in scraped["steps"]
        ]
        keywords = [k.get("name") or k.get("label") for k in scraped.get("keywords") or []]
        image_url = scraped.get("image_url")
        if image_url:
            try:
                await check_public_url(image_url)
            except ValidationError:
                image_url = None  # the page's photo is a bonus; do not lose the recipe
        return await self.create_recipe(
            name=scraped["name"],
            description=scraped.get("description"),
            servings=scraped.get("servings"),
            servings_text=scraped.get("servings_text"),
            working_time=scraped.get("working_time") or 0,
            waiting_time=scraped.get("waiting_time") or 0,
            source_url=scraped.get("source_url") or url,
            keywords=[k for k in keywords if k],
            steps=steps,
            image_url=image_url,
        )

    async def related_recipes(self, id: int) -> dict[str, Any]:
        """Recipes Tandoor considers similar."""
        rows = _results(await self.request("GET", f"/api/recipe/{id}/related/"))
        return {"results": [{"id": r.get("id"), "name": r.get("name")} for r in rows]}

    async def add_recipe_to_shopping_list(
        self,
        id: int,
        servings: int = 1,
        ingredients: list[int] | None = None,
        mealplan: int | None = None,
    ) -> dict[str, Any]:
        """Put a recipe's ingredients on the shopping list at N servings."""
        body: dict[str, Any] = {
            "ingredients": ingredients or [], "list_recipe": None, "servings": servings,
        }
        if mealplan is not None:
            body["mealplan"] = mealplan
        result = await self.request("PUT", f"/api/recipe/{id}/shopping/", body=body)
        return {"added": True, "result": result}

    # -------------------------------------------------- keywords, foods, units

    async def list_keywords(self, query=None, page=None, page_size=None) -> dict[str, Any]:
        """List recipe keywords (tags)."""
        data = await self.request(
            "GET", "/api/keyword/", params=_q(query=query, page=page, page_size=page_size or 50)
        )
        return _page(data, slim_keyword)

    async def list_foods(self, query=None, page=None, page_size=None) -> dict[str, Any]:
        """List foods."""
        data = await self.request(
            "GET", "/api/food/", params=_q(query=query, page=page, page_size=page_size or 50)
        )
        return _page(data, slim_food)

    async def get_food(self, id: int) -> dict[str, Any]:
        """One food."""
        return slim_food(await self.request("GET", f"/api/food/{id}/"))

    async def create_food(
        self,
        name: str,
        plural_name: str | None = None,
        description: str | None = None,
        food_onhand: bool | None = None,
        supermarket_category_id: int | None = None,
    ) -> dict[str, Any]:
        """Create a food. Tandoor returns the existing one if the name is taken."""
        body = {
            k: v
            for k, v in {
                "name": name, "plural_name": plural_name, "description": description,
                "food_onhand": food_onhand, "supermarket_category": supermarket_category_id,
            }.items()
            if v is not None
        }
        return slim_food(await self.request("POST", "/api/food/", body=body))

    async def list_units(self, query=None, page=None, page_size=None) -> dict[str, Any]:
        """List units of measure."""
        data = await self.request(
            "GET", "/api/unit/", params=_q(query=query, page=page, page_size=page_size or 50)
        )
        return _page(data, slim_unit)

    # ------------------------------------------------- cleanup: foods and units

    async def _usage(self, kind: str, id: int) -> dict[str, Any]:
        """Which recipes and shopping entries use a food or a unit."""
        key = "foods_and" if kind == "food" else "units"
        found = _page(
            await self.request(
                "GET", "/api/recipe/",
                params=_q(**{key: [id] if kind == "food" else id}, page_size=100),
            ),
            lambda r: {"id": r.get("id"), "name": r.get("name")},
        )
        shopping = sum(
            1
            for e in await self._all_pages("/api/shopping-list-entry/")
            if _id(e.get(kind)) == id
        )
        return {
            "recipes_affected": found["count"],
            "recipes": found["results"],
            "shopping_entries_affected": shopping,
        }

    async def list_recipes_using(
        self, food_id: int | None = None, unit_id: int | None = None
    ) -> dict[str, Any]:
        """Recipes (and shopping entries) that use one food or one unit."""
        if (food_id is None) == (unit_id is None):
            raise ValidationError("Give exactly one of food_id or unit_id.")
        kind, id = ("food", food_id) if food_id is not None else ("unit", unit_id)
        return await self._usage(kind, id)

    async def _update_named(
        self, kind: str, id: int, dry_run: bool, fields: dict[str, Any]
    ) -> dict[str, Any]:
        fields = {k: v for k, v in fields.items() if v is not None}
        if not fields:
            raise ValidationError("Give at least one field to change.")
        slim = slim_food if kind == "food" else slim_unit
        before = slim(await self.request("GET", f"/api/{kind}/{id}/"))
        fields.setdefault("name", before["name"])  # Tandoor answers 500 to a PATCH without a name
        if dry_run:
            return {"dry_run": True, "before": before, "changes": fields,
                    **await self._usage(kind, id)}
        return slim(await self.request("PATCH", f"/api/{kind}/{id}/", body=fields))

    async def update_unit(
        self, id: int, name: str | None = None, plural_name: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Rename a unit."""
        return await self._update_named(
            "unit", id, dry_run, {"name": name, "plural_name": plural_name}
        )

    async def update_food(
        self, id: int, name: str | None = None, plural_name: str | None = None,
        description: str | None = None, supermarket_category_id: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Rename a food or change its description or aisle."""
        return await self._update_named(
            "food", id, dry_run,
            {"name": name, "plural_name": plural_name, "description": description,
             "supermarket_category": supermarket_category_id},
        )

    async def _merge(
        self, kind: str, source_id: int, target_id: int, dry_run: bool
    ) -> dict[str, Any]:
        if source_id == target_id:
            raise ValidationError("Source and target are the same.")
        slim = slim_food if kind == "food" else slim_unit
        source = slim(await self.request("GET", f"/api/{kind}/{source_id}/"))
        target = slim(await self.request("GET", f"/api/{kind}/{target_id}/"))
        if dry_run:
            return {"dry_run": True, "source": source, "target": target,
                    **await self._usage(kind, source_id)}
        await self.request("PUT", f"/api/{kind}/{source_id}/merge/{target_id}/")
        return {"merged": True, "source": source, "target": target}

    async def merge_units(
        self, source_id: int, target_id: int, dry_run: bool = False
    ) -> dict[str, Any]:
        """Move everything using the source unit onto the target, then delete the source."""
        return await self._merge("unit", source_id, target_id, dry_run)

    async def merge_foods(
        self, source_id: int, target_id: int, dry_run: bool = False
    ) -> dict[str, Any]:
        """Move everything using the source food onto the target, then delete the source."""
        return await self._merge("food", source_id, target_id, dry_run)

    async def _delete_named(self, kind: str, id: int, dry_run: bool) -> dict[str, Any]:
        slim = slim_food if kind == "food" else slim_unit
        item = slim(await self.request("GET", f"/api/{kind}/{id}/"))
        usage = await self._usage(kind, id)
        if dry_run:
            return {"dry_run": True, kind: item, **usage}
        if usage["recipes_affected"] or usage["shopping_entries_affected"]:
            raise ValidationError(
                f"{item['name']!r} is still used by {usage['recipes_affected']} recipe(s) and "
                f"{usage['shopping_entries_affected']} shopping entries. Merge it into another "
                f"{kind} first."
            )
        await self.request("DELETE", f"/api/{kind}/{id}/")
        return {"deleted": True, kind: item}

    async def delete_unit(self, id: int, dry_run: bool = False) -> dict[str, Any]:
        """Delete a unit that nothing uses."""
        return await self._delete_named("unit", id, dry_run)

    async def delete_food(self, id: int, dry_run: bool = False) -> dict[str, Any]:
        """Delete a food that nothing uses."""
        return await self._delete_named("food", id, dry_run)

    async def update_ingredient(
        self, id: int, food: str | None = None, unit: str | None = None,
        amount: float | None = None, note: str | None = None,
        is_header: bool | None = None,
    ) -> dict[str, Any]:
        """Edit one ingredient in place. An empty unit clears it; foods and units match by name."""
        body: dict[str, Any] = {
            k: v for k, v in {"amount": amount, "note": note, "is_header": is_header}.items()
            if v is not None
        }
        cache: dict = {}
        if food is not None:
            body["food"] = await self._find_or_create("/api/food/", food, cache) if food else None
        if unit is not None:
            body["unit"] = await self._find_or_create("/api/unit/", unit, cache) if unit else None
        if not body:
            raise ValidationError("Give at least one field to change.")
        made = await self.request("PATCH", f"/api/ingredient/{id}/", body=body)
        return {
            "id": made.get("id"), "food": _name(made.get("food")), "unit": _name(made.get("unit")),
            "amount": made.get("amount"), "note": made.get("note") or None,
            "is_header": bool(made.get("is_header")),
        }

    async def update_step(
        self, id: int, name: str | None = None, instruction: str | None = None,
        time: int | None = None,
    ) -> dict[str, Any]:
        """Edit one step in place; its ingredients are left alone."""
        body = {k: v for k, v in {"name": name, "instruction": instruction, "time": time}.items()
                if v is not None}
        if not body:
            raise ValidationError("Give at least one field to change.")
        made = await self.request("PATCH", f"/api/step/{id}/", body=body)
        return {"id": made.get("id"), "name": made.get("name") or None,
                "instruction": made.get("instruction"), "time": made.get("time") or None}

    async def parse_ingredient(self, text: str) -> dict[str, Any]:
        """Split a line like '2 cups flour' into amount, unit and food.

        Tandoor creates the food and unit rows it does not already have.
        """
        resp = await self.request("POST", "/api/ingredient-parser/post/", body={"ingredient": text})
        ing = resp["ingredient"]
        return {
            "amount": ing.get("amount"),
            "unit": _name(ing.get("unit")) or "",
            "unit_id": _id(ing.get("unit")),
            "food": _name(ing.get("food")),
            "food_id": _id(ing.get("food")),
            "note": ing.get("note"),
        }

    # --------------------------------------------------------------- meal plan

    async def list_meal_types(self) -> dict[str, Any]:
        """Breakfast, lunch, dinner and any others."""
        rows = _results(await self.request("GET", "/api/meal-type/"))
        return {"results": [{"id": r.get("id"), "name": r.get("name")} for r in rows]}

    async def list_meal_plans(self, from_date=None, to_date=None, page=None, page_size=None):
        """Meal plan entries in a date range."""
        data = await self.request(
            "GET",
            "/api/meal-plan/",
            params=_q(from_date=from_date, to_date=to_date, page=page, page_size=page_size),
        )
        return _page(data, slim_meal)

    async def get_meal_plan(self, id: int) -> dict[str, Any]:
        """One meal plan entry."""
        return slim_meal(
            await self.request("GET", f"/api/meal-plan/{id}/", params=_q(**ANY_DATE))
        )

    async def _ref(self, kind: str, id: int, cache: dict) -> dict[str, Any]:
        """Fetch a recipe or meal type so its name can ride along on a write."""
        key = (kind, id)
        if key not in cache:
            got = await self.request("GET", f"/api/{kind}/{id}/")
            if not isinstance(got, dict) or "name" not in got:
                raise ValidationError(f"{kind} {id} not found")
            cache[key] = got
        return cache[key]

    @staticmethod
    def _recipe_ref(recipe: dict[str, Any]) -> dict[str, Any]:
        keywords = [
            {"id": k["id"], "name": k["name"]}
            for k in (recipe.get("keywords") or [])[:MAX_KEYWORDS]
            if k.get("id") is not None and k.get("name")
        ]
        return {"id": recipe["id"], "name": recipe["name"], "keywords": keywords}

    async def create_meal_plan(
        self,
        servings: float,
        from_date: str,
        meal_type_id: int,
        recipe_id: int | None = None,
        title: str | None = None,
        to_date: str | None = None,
        note: str | None = None,
        addshopping: bool | None = None,
        _cache: dict | None = None,
    ) -> dict[str, Any]:
        """Schedule a recipe (or a titled note) on a date."""
        if not recipe_id and not title:
            raise ValidationError("Give a recipe_id or a title.")
        cache = _cache if _cache is not None else {}
        meal_type = await self._ref("meal-type", meal_type_id, cache)
        body: dict[str, Any] = {
            "servings": str(servings),
            "from_date": _midnight(from_date),
            "to_date": _midnight(to_date or from_date),
            "meal_type": {"id": meal_type["id"], "name": meal_type["name"]},
        }
        if recipe_id:
            body["recipe"] = self._recipe_ref(await self._ref("recipe", recipe_id, cache))
        for key, value in (("title", title), ("note", note), ("addshopping", addshopping)):
            if value is not None:
                body[key] = value
        return slim_meal(await self.request("POST", "/api/meal-plan/", body=body))

    async def bulk_create_meal_plans(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        """Create many meal plan entries; one failure does not stop the rest."""
        cache: dict = {}
        created, failed = [], []
        for index, entry in enumerate(entries):
            try:
                created.append(await self.create_meal_plan(_cache=cache, **entry))
            except (TandoorAPIError, ValidationError, TypeError) as err:
                failed.append({"index": index, "error": str(err)})
        return {"created": created, "failed": failed}

    async def update_meal_plan(self, id: int, **fields: Any) -> dict[str, Any]:
        """Change only the given fields of a meal plan entry."""
        if not fields:
            raise ValidationError("Give at least one field to change.")
        cache: dict = {}
        body: dict[str, Any] = {}
        if "recipe_id" in fields:
            rid = fields["recipe_id"]
            body["recipe"] = (
                None if rid is None else self._recipe_ref(await self._ref("recipe", rid, cache))
            )
        if "meal_type_id" in fields:
            mt = await self._ref("meal-type", fields["meal_type_id"], cache)
            body["meal_type"] = {"id": mt["id"], "name": mt["name"]}
        for key in ("title", "note"):
            if key in fields:
                body[key] = fields[key]
        for key in ("from_date", "to_date"):
            if key in fields:
                body[key] = _midnight(fields[key])
        if "servings" in fields:
            body["servings"] = str(fields["servings"])
        else:
            # A plan with shopping entries fails a PATCH that omits servings.
            current = await self.request("GET", f"/api/meal-plan/{id}/", params=_q(**ANY_DATE))
            body["servings"] = str(current["servings"])
        return slim_meal(
            await self.request("PATCH", f"/api/meal-plan/{id}/", params=_q(**ANY_DATE), body=body)
        )

    async def delete_meal_plan(self, id: int) -> dict[str, Any]:
        """Delete a meal plan entry and its linked shopping entries."""
        await self.request("DELETE", f"/api/meal-plan/{id}/", params=_q(**ANY_DATE))
        return {"deleted": True, "id": id}

    # ---------------------------------------------------------------- shopping

    async def list_shopping_lists(self, page=None, page_size=None) -> dict[str, Any]:
        """Named shopping lists, for example one per store."""
        data = await self.request(
            "GET", "/api/shopping-list/", params=_q(page=page, page_size=page_size)
        )
        return _page(
            data, lambda s: {"id": s.get("id"), "name": s.get("name"), "description": s.get("description")}
        )

    async def list_shopping_entries(self, mealplan=None, updated_after=None, page=None, page_size=None):
        """Unchecked entries, plus those checked recently."""
        data = await self.request(
            "GET",
            "/api/shopping-list-entry/",
            params=_q(mealplan=mealplan, updated_after=updated_after, page=page, page_size=page_size),
        )
        return _page(data, slim_shopping_entry)

    async def get_shopping_entry(self, id: int) -> dict[str, Any]:
        """One shopping entry, including old checked ones the list hides."""
        return slim_shopping_entry(await self.request("GET", f"/api/shopping-list-entry/{id}/"))

    async def _category_id(self, name: str) -> int:
        """An aisle name to its supermarket category id; unknown names are refused."""
        needle = name.strip().lower()
        rows = _results(
            await self.request("GET", "/api/supermarket-category/", params=_q(page_size=200))
        )
        hit = next((r for r in rows if (r.get("name") or "").lower() == needle), None)
        if not hit:
            known = ", ".join(repr(r.get("name")) for r in rows) or "none yet"
            raise ValidationError(
                f"No aisle named {name!r}. Existing aisles: {known}. "
                "Create it with create_supermarket_category first."
            )
        return hit["id"]

    async def _set_food_aisle(self, food_id: int, category_id: int) -> None:
        """Tandoor keeps the aisle on the food, so this applies to every list."""
        await self.request(
            "PATCH", f"/api/food/{food_id}/", body={"supermarket_category": category_id}
        )

    async def create_shopping_entry(
        self,
        amount: float,
        food_id: int,
        unit_id: int | None = None,
        checked: bool = False,
        shopping_list_ids: list[int] | None = None,
        aisle: str | None = None,
    ) -> dict[str, Any]:
        """Add one entry for a food that already exists."""
        if aisle is not None:
            # Before the entry, so the response already shows the aisle.
            await self._set_food_aisle(food_id, await self._category_id(aisle))
        body: dict[str, Any] = {
            "amount": amount, "food": food_id, "unit": unit_id, "checked": checked,
        }
        if shopping_list_ids is not None:
            body["shopping_lists"] = shopping_list_ids
        return slim_shopping_entry(
            await self.request("POST", "/api/shopping-list-entry/", body=body)
        )

    async def add_shopping_items(
        self, items: list[dict[str, Any]], shopping_list_ids: list[int] | None = None
    ) -> dict[str, Any]:
        """Add several items by name; foods and units are matched or created."""
        cache: dict = {}
        # An unknown aisle refuses the whole request before anything is written.
        aisles = {
            a.strip().lower(): await self._category_id(a)
            for a in {i["aisle"] for i in items if i.get("aisle")}
        }
        added, failed = [], []
        for item in items:
            try:
                food = await self._find_or_create("/api/food/", item["food"], cache)
                unit = (
                    await self._find_or_create("/api/unit/", item["unit"], cache)
                    if item.get("unit")
                    else None
                )
                if item.get("aisle"):
                    cid = aisles[item["aisle"].strip().lower()]
                    if _id(food.get("supermarket_category")) != cid:
                        await self._set_food_aisle(food["id"], cid)
                added.append(
                    await self.create_shopping_entry(
                        amount=item.get("amount", 1), food_id=food["id"],
                        unit_id=unit["id"] if unit else None,
                        shopping_list_ids=shopping_list_ids,
                    )
                )
            except (TandoorAPIError, ValidationError) as err:
                failed.append({"food": item.get("food"), "error": str(err)})
        return {"added": added, "failed": failed}

    async def update_shopping_entry(
        self, id: int, aisle: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        """Change only the given fields of a shopping entry.

        `aisle` sets the aisle of the entry's food, so it applies everywhere.
        """
        if not fields and aisle is None:
            raise ValidationError("Give at least one field to change.")
        if aisle is not None:
            category_id = await self._category_id(aisle)
            food_id = fields.get("food_id") or _id(
                (await self.request("GET", f"/api/shopping-list-entry/{id}/")).get("food")
            )
            await self._set_food_aisle(food_id, category_id)
            if not fields:
                return await self.get_shopping_entry(id)
        body = {
            {"food_id": "food", "unit_id": "unit", "shopping_list_ids": "shopping_lists"}.get(k, k): v
            for k, v in fields.items()
        }
        if "checked" not in body:
            # Omitting it would uncheck a checked entry and lose its timestamp.
            body["checked"] = (await self.request("GET", f"/api/shopping-list-entry/{id}/"))["checked"]
        return slim_shopping_entry(
            await self.request("PATCH", f"/api/shopping-list-entry/{id}/", body=body)
        )

    async def delete_shopping_entry(self, id: int) -> dict[str, Any]:
        """Remove an entry. To mark one bought, check it instead."""
        await self.request("DELETE", f"/api/shopping-list-entry/{id}/")
        return {"deleted": True, "id": id}

    async def bulk_check_shopping_entries(self, ids: list[int], checked: bool) -> dict[str, Any]:
        """Check or uncheck many entries in one call. Unknown ids are skipped."""
        await self.request(
            "POST", "/api/shopping-list-entry/bulk/", body={"ids": ids, "checked": checked}
        )
        return {"ids": ids, "checked": checked}

    async def list_supermarkets(self, query=None, page=None, page_size=None) -> dict[str, Any]:
        """Stores, with their aisle (category) order."""
        data = await self.request(
            "GET", "/api/supermarket/", params=_q(query=query, page=page, page_size=page_size or 50)
        )
        return _page(
            data,
            lambda s: {
                "id": s.get("id"),
                "name": s.get("name"),
                "categories": [
                    {"id": _id(c.get("category")), "name": _name(c.get("category")), "order": c.get("order")}
                    for c in s.get("category_to_supermarket") or []
                ],
            },
        )

    async def create_supermarket(
        self, name: str, description: str | None = None
    ) -> dict[str, Any]:
        """Create a store. Add its aisles with add_category_to_supermarket."""
        body = {"name": name, "category_to_supermarket": []}
        if description is not None:
            body["description"] = description
        made = await self.request("POST", "/api/supermarket/", body=body)
        return {"id": made.get("id"), "name": made.get("name")}

    async def create_supermarket_category(
        self, name: str, description: str | None = None
    ) -> dict[str, Any]:
        """Create an aisle category, for example Produce."""
        body = {"name": name}
        if description is not None:
            body["description"] = description
        made = await self.request("POST", "/api/supermarket-category/", body=body)
        return {"id": made.get("id"), "name": made.get("name")}

    async def add_category_to_supermarket(
        self, category_id: int, supermarket_id: int, order: int | None = None
    ) -> dict[str, Any]:
        """Place an aisle category in a store, at a position in its walking order."""
        body: dict[str, Any] = {"category": category_id, "supermarket": supermarket_id}
        if order is not None:
            body["order"] = order
        made = await self.request("POST", "/api/supermarket-category-relation/", body=body)
        return {"id": made.get("id"), "order": made.get("order")}

    async def create_meal_type(
        self, name: str, order: int | None = None, color: str | None = None,
        time: str | None = None,
    ) -> dict[str, Any]:
        """Create a meal type such as Breakfast. An existing name is returned unchanged."""
        body = {
            k: v
            for k, v in {"name": name, "order": order, "color": color, "time": time}.items()
            if v is not None
        }
        made = await self.request("POST", "/api/meal-type/", body=body)
        return {"id": made.get("id"), "name": made.get("name"), "order": made.get("order")}

    async def update_meal_type(self, id: int, **fields: Any) -> dict[str, Any]:
        """Rename or restyle a meal type; only the fields given change."""
        if not fields:
            raise ValidationError("Give at least one field to change.")
        made = await self.request("PATCH", f"/api/meal-type/{id}/", body=fields)
        return {"id": made.get("id"), "name": made.get("name"), "order": made.get("order")}

    async def list_supermarket_categories(self, page=None, page_size=None) -> dict[str, Any]:
        """Aisle categories used to group the shopping list."""
        data = await self.request(
            "GET", "/api/supermarket-category/", params=_q(page=page, page_size=page_size or 50)
        )
        return _page(data, lambda c: {"id": c.get("id"), "name": c.get("name")})

    # --------------------------------------------------------------- inventory

    async def list_inventory_locations(self, page=None, page_size=None) -> dict[str, Any]:
        """Pantry, fridge, freezer and so on."""
        data = await self.request(
            "GET", "/api/inventory-location/", params=_q(page=page, page_size=page_size)
        )
        return _page(data, slim_location)

    async def list_inventory_entries(
        self, location_id=None, food_id=None, include_empty=None, page=None, page_size=None
    ) -> dict[str, Any]:
        """What is on hand, and where."""
        data = await self.request(
            "GET",
            "/api/inventory-entry/",
            params=_q(
                inventory_location_id=location_id, food_id=food_id,
                empty=True if include_empty else None, page=page, page_size=page_size,
            ),
        )
        return _page(data, slim_inventory)

    @staticmethod
    def _inventory_body(fields: dict[str, Any]) -> dict[str, Any]:
        names = {"food_id": "food", "unit_id": "unit", "location_id": "inventory_location"}
        return {names.get(k, k): v for k, v in fields.items()}

    async def add_inventory_item(self, **fields: Any) -> dict[str, Any]:
        """Add a new entry. Always creates one, even if the food is already there."""
        return slim_inventory(
            await self.request("POST", "/api/inventory-entry/", body=self._inventory_body(fields))
        )

    async def update_inventory_entry(self, id: int, **fields: Any) -> dict[str, Any]:
        """Change only the given fields of an entry."""
        if not fields:
            raise ValidationError("Give at least one field to change.")
        return slim_inventory(
            await self.request("PATCH", f"/api/inventory-entry/{id}/", body=self._inventory_body(fields))
        )

    async def delete_inventory_entry(self, id: int) -> dict[str, Any]:
        """Delete an entry and its log rows."""
        await self.request("DELETE", f"/api/inventory-entry/{id}/")
        return {"deleted": True, "id": id}

    async def consume_inventory_item(
        self,
        entry_id: int | None = None,
        food_id: int | None = None,
        location_id: int | None = None,
        amount: float | None = None,
        all: bool | None = None,
        unit_id: int | None = None,
    ) -> dict[str, Any]:
        """Use up some or all of an entry. The amount never goes below zero."""
        if (entry_id is None) == (food_id is None):
            raise ValidationError("Give exactly one of entry_id or food_id.")
        if (amount is None) == (not all):
            raise ValidationError("Give exactly one of amount or all=true.")
        if entry_id is not None and location_id is not None:
            raise ValidationError("location_id narrows food_id; leave it out with entry_id.")
        if entry_id is not None:
            entry = await self.request("GET", f"/api/inventory-entry/{entry_id}/")
        else:
            page = await self.request(
                "GET", "/api/inventory-entry/",
                params=_q(food_id=food_id, inventory_location_id=location_id),
            )
            rows = _results(page)
            if not rows:
                raise ValidationError(f"Food {food_id} has nothing on hand.")
            if len(rows) > 1:
                names = [slim_inventory(r) for r in rows]
                raise ValidationError(
                    f"Food {food_id} has {len(rows)} entries; pass entry_id. Candidates: {json.dumps(names)}"
                )
            entry = rows[0]
        unit = entry.get("unit")
        if not unit:
            raise ValidationError(f"Entry {entry['id']} has no unit; set one with update_inventory_entry.")
        if unit_id is not None and unit_id != unit["id"]:
            raise ValidationError(
                f"Entry {entry['id']} is stored in {unit['name']} (unit_id {unit['id']}); "
                "consume in that unit. There is no unit conversion."
            )
        on_hand = entry.get("amount") or 0
        if on_hand <= 0:
            return {"consumed": 0, "entry": slim_inventory(entry), "note": "Nothing was on hand."}
        wanted = on_hand if all else amount
        remaining = max(0.0, round(on_hand - wanted, 12))
        updated = await self.request(
            "PATCH", f"/api/inventory-entry/{entry['id']}/", body={"amount": remaining}
        )
        out: dict[str, Any] = {"consumed": min(wanted, on_hand), "entry": slim_inventory(updated)}
        if wanted > on_hand:
            out["warning"] = f"Asked for {wanted} but only {on_hand} were on hand; amount is now 0."
        return out

    async def move_inventory_item(
        self, entry_id: int, to_location_id: int, sub_location: str | None = None
    ) -> dict[str, Any]:
        """Move a whole entry to another location."""
        entry = await self.request("GET", f"/api/inventory-entry/{entry_id}/")
        body: dict[str, Any] = {}
        if to_location_id != _id(entry.get("inventory_location")):
            body["inventory_location"] = to_location_id
        if sub_location is not None and sub_location != entry.get("sub_location"):
            body["sub_location"] = sub_location
        if not body:
            return {"moved": False, "entry": slim_inventory(entry)}
        updated = await self.request("PATCH", f"/api/inventory-entry/{entry_id}/", body=body)
        return {"moved": True, "entry": slim_inventory(updated)}

    # ---------------------------------------------------------------- cook log

    async def create_cook_log(
        self,
        recipe: int,
        servings: float | None = None,
        rating: int | None = None,
        comment: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        """Record that a recipe was cooked."""
        body = {
            k: v
            for k, v in {
                "recipe": recipe, "servings": servings, "rating": rating,
                "comment": comment, "created_at": created_at,
            }.items()
            if v is not None
        }
        return slim_cook_log(await self.request("POST", "/api/cook-log/", body=body))

    async def list_cook_logs(self, recipe=None, page=None, page_size=None) -> dict[str, Any]:
        """Cooking history, newest first as Tandoor returns it."""
        data = await self.request(
            "GET", "/api/cook-log/", params=_q(recipe=recipe, page=page, page_size=page_size)
        )
        return _page(data, slim_cook_log)


def _backoff(attempt: int, retry_after: str | None) -> float:
    """Seconds to wait: Retry-After if given, else exponential with jitter."""
    if retry_after:
        try:
            return min(float(retry_after), 30.0)
        except ValueError:
            pass
    return 0.3 * 2**attempt + random.random() * 0.2


