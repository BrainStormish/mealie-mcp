"""Mealie MCP server: Streamable HTTP transport + built-in OAuth, for Claude custom connectors."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Any, Literal

import uvicorn
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from .auth import MealieOAuthProvider
from .config import Settings
from .house import STAPLES_LIST, House
from .house_model import DishIn, IngredientIn, ItemIn, ItemUpdate, NoteIn, StepIn, item_view
from .mealie import MealieClient, recipe_summary

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("mealie_mcp")

settings = Settings()
oauth = MealieOAuthProvider(settings)
_mealie: MealieClient | None = None
_house: House | None = None


def mealie() -> MealieClient:
    assert _mealie is not None, "Mealie client not initialised"
    return _mealie


def house() -> House:
    assert _house is not None, "Mealie client not initialised"
    return _house


@asynccontextmanager
async def lifespan(_: MCPServer) -> AsyncIterator[None]:
    global _mealie, _house
    _mealie = MealieClient(str(settings.mealie_url), settings.mealie_api_token)
    _house = House(_mealie, settings.mealie_public_url)
    try:
        yield
    finally:
        await _mealie.aclose()
        _mealie = None
        _house = None


mcp = MCPServer(
    name="Mealie",
    instructions=(
        "Tools for the household's Mealie: recipes in the house format (Danish, metric, 2 portions, "
        "steps linked to ingredients, timers checked in code), the week's menu, the shopping list "
        "Indkøb and the staples list Faste varer. Every recipe is saved with save_recipe. "
        "delete_recipe removes one recipe at a time, only after the user says yes to that recipe by name. Never tick shopping items, except through "
        "mark_ordered when the user says the order is placed. Start planning and shopping chats with "
        "week_status. Dates are ISO "
        "(YYYY-MM-DD). Recipes are addressed by slug (preferred) or id."
    ),
    auth_server_provider=oauth,
    auth=AuthSettings(
        # Plain strings on purpose: AuthSettings preserves the empty path so the
        # advertised issuer is the canonical "https://host" (no trailing slash).
        issuer_url=settings.public_base,  # type: ignore[arg-type]
        resource_server_url=settings.mcp_endpoint,  # type: ignore[arg-type]
        # Tokens are only ever minted by this same process for this same resource.
        validate_token_resource=False,
        client_registration_options=ClientRegistrationOptions(
            enabled=True,
            valid_scopes=[settings.mcp_scope],
            default_scopes=[settings.mcp_scope],
        ),
        revocation_options=RevocationOptions(enabled=True),
        required_scopes=[settings.mcp_scope],
    ),
    lifespan=lifespan,
)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
DELETE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


# ---------------------------------------------------------------- custom routes

@mcp.custom_route("/login", methods=["GET"])
async def login_get(request: Request) -> Response:
    return oauth.login_page(request)


@mcp.custom_route("/login", methods=["POST"])
async def login_post(request: Request) -> Response:
    return await oauth.handle_login(request)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> Response:
    try:
        await mealie().get("/api/app/about")
        return JSONResponse({"ok": True, "mealie": "reachable"})
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "mealie": str(e)}, status_code=503)


@mcp.custom_route("/", methods=["GET"])
async def index(_: Request) -> Response:
    return PlainTextResponse(f"Mealie MCP server. Add {settings.mcp_endpoint} as a custom connector in Claude.\n")


# ---------------------------------------------------------------- recipes

@mcp.tool(annotations=READ)
async def search_recipes(
    query: str = "",
    tags: list[str] | None = None,
    categories: list[str] | None = None,
    page: int = 1,
    per_page: int = 15,
    order_by: Literal["name", "rating", "created_at", "date_added", "last_made"] = "name",
    order_direction: Literal["asc", "desc"] = "asc",
) -> dict[str, Any]:
    """Search recipes by free text, optionally filtered by tag/category slugs.

    Returns summaries (slug, name, tags, times). Use get_recipe for ingredients and steps.
    Leave query empty to list everything.
    """
    params: dict[str, Any] = {
        "page": page,
        "perPage": min(max(per_page, 1), 50),
        "orderBy": order_by,
        "orderDirection": order_direction,
    }
    if query:
        params["search"] = query
    if tags:
        params["tags"] = tags
    if categories:
        params["categories"] = categories
    data = await mealie().get("/api/recipes", params)
    return {
        "page": data.get("page"),
        "total_pages": data.get("total_pages"),
        "total": data.get("total"),
        "recipes": [recipe_summary(r) for r in data.get("items", [])],
    }


@mcp.tool(annotations=READ)
async def get_recipe(slug: str) -> dict[str, Any]:
    """Get a full recipe in the house format: ingredients with their ref, numbered steps with the
    ingredient refs each step uses, step durations and timers (label, when done), tags,
    categories and notes. Pass refs back to update_recipe to keep step links."""
    return await house().house_view(await house().recipe(slug))


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=True))
async def preview_recipe_url(url: str) -> Any:
    """Let Mealie scrape a recipe page and return what it found, WITHOUT saving anything.
    Use it when you can't read a page yourself (e.g. Nemlig). Then normalise the result into
    the house format and save it with save_recipe."""
    return await mealie().post("/api/recipes/test-scrape-url", {"url": url, "useOpenAI": False})


@mcp.tool(annotations=WRITE)
async def save_recipe(
    name: str,
    ingredients: list[IngredientIn],
    steps: list[StepIn],
    description: str = "",
    servings: float = 2,
    prep_minutes: float | None = None,
    cook_minutes: float | None = None,
    total_minutes: float | None = None,
    source_url: str | None = None,
    tags: list[str] | None = None,
    categories: list[str] | None = None,
    notes: list[NoteIn] | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    """Save a NEW recipe in the house format. This is the one save step for every source
    (Nemlig, web, brainstorm, photo).

    House format: Danish text, metric units, 2 portions for hungry adults unless told otherwise,
    ingredients split into quantity, unit and food (each with a short `key`), steps with explicit
    times. Each step lists the ingredient keys it `uses`. A step with a timer gets
    `timer: {label, when_done, minutes}`; the server stores the duration in the step's native
    durationSeconds and the label and when-done line in extras.cook_v1, and checks both in code.
    Categories hold the cuisine; tags hold To try, Plan B or Remake. Refuses an exact name
    duplicate unless allow_duplicate is true. Returns the saved recipe and a `check` block."""
    return await house().save_recipe(
        name=name,
        ingredients=ingredients,
        steps=steps,
        description=description,
        servings=servings,
        prep_minutes=prep_minutes,
        cook_minutes=cook_minutes,
        total_minutes=total_minutes,
        source_url=source_url,
        tags=tags or [],
        categories=categories or [],
        notes=notes or [],
        allow_duplicate=allow_duplicate,
    )


@mcp.tool(annotations=WRITE)
async def update_recipe(
    slug: str,
    name: str | None = None,
    description: str | None = None,
    servings: float | None = None,
    prep_minutes: float | None = None,
    cook_minutes: float | None = None,
    total_minutes: float | None = None,
    source_url: str | None = None,
    tags: list[str] | None = None,
    categories: list[str] | None = None,
    notes: list[NoteIn] | None = None,
    ingredients: list[IngredientIn] | None = None,
    steps: list[StepIn] | None = None,
) -> dict[str, Any]:
    """Edit a recipe. Only what you pass changes. `ingredients` and `steps` each replace the
    whole list: read the recipe with get_recipe first, pass back each kept ingredient's `ref` (steps
    link to it), and pass every step with its `uses` and `timer`. Leaving `steps` out keeps every
    step, its links and its timer; leaving `ingredients` out keeps them and their refs."""
    return await house().update_recipe(
        slug,
        name=name,
        description=description,
        servings=servings,
        prep_minutes=prep_minutes,
        cook_minutes=cook_minutes,
        total_minutes=total_minutes,
        source_url=source_url,
        tags=tags,
        categories=categories,
        notes=notes,
        ingredients=ingredients,
        steps=steps,
    )


# ---------------------------------------------------------------- week menu


@mcp.tool(annotations=READ)
async def get_meal_plan(start_date: str | None = None, end_date: str | None = None) -> list[dict[str, Any]]:
    """Get meal plan entries between two dates (inclusive), with week-long menu entries,
    their scale and their parsed hint. Defaults to today through +6 days."""
    start = date.fromisoformat(start_date) if start_date else date.today()
    end = date.fromisoformat(end_date) if end_date else start + timedelta(days=6)
    data = await mealie().get(
        "/api/households/mealplans",
        {"start_date": start.isoformat(), "end_date": end.isoformat(), "perPage": -1, "orderBy": "date",
         "orderDirection": "asc", "include_week_entries": True},
    )
    return [House.plan_view(e) for e in data.get("items", [])]


@mcp.tool(annotations=WRITE)
async def set_week(week_start: str, dishes: list[DishIn], replace: bool = True) -> dict[str, Any]:
    """Write the week's menu: each dish becomes one dinner entry from Monday to Sunday (it is a
    menu, not a schedule). week_start must be the Monday. Hints are only for dishes that are tied
    down: cook_by (perishables), day (only if the user asked), after (a remake of another dish's
    leftovers) and save_portions + save_for on the dish cooked double. Plan B is not an entry.
    With replace=true, this week's other dinner entries are removed; entries for the same recipe
    are updated in place, so their ids stay."""
    return await house().set_week(week_start, dishes, replace)


# ---------------------------------------------------------------- shopping


@mcp.tool(annotations=READ)
async def get_shopping_list(list_name: str = "Indkøb", include_checked: bool = False) -> dict[str, Any]:
    """Get a shopping list by name ("Indkøb" for the week, "Faste varer" for staples) or id,
    with each item's id, label (shop section), source and state. Unticked items only unless
    include_checked is true."""
    sl = await house().list_by_name(list_name, create=False)
    items = [item_view(i) for i in sl.get("listItems", [])]
    if not include_checked:
        items = [i for i in items if not i["checked"]]
    return {"id": sl["id"], "name": sl["name"], "items": items}


@mcp.tool(annotations=WRITE)
async def write_list(
    add: list[ItemIn] | None = None,
    update: list[ItemUpdate] | None = None,
    remove_ids: list[str] | None = None,
    list_name: str = "Indkøb",
    week_start: str | None = None,
) -> dict[str, Any]:
    """Build or change the weekly shopping list. Adds items (each with a label = shop section and
    a source: plan, staples or hand), updates quantity, unit, label or state (in_basket after
    filling the Nemlig basket), and removes items. Never ticks or unticks anything. Never removes
    items added by Siri or by hand, or items already bought: those are refused and reported.

    Always pass week_start (the Monday the items are for): every new item carries that week.
    When that week is already Bestilt, this is a top-up: food already bought for the week is
    skipped (reported as skipped_already_bought) and new items are marked top_up; name them in
    your reply. Mealie may merge a new item into an existing one with the same food; the reply
    says how many merged."""
    return await house().write_items(list_name, add or [], update or [], remove_ids or [], staples=False,
                                     week_start=week_start)


# ---------------------------------------------------------------- week record


@mcp.tool(annotations=READ)
async def week_status(week_start: str) -> dict[str, Any]:
    """Start every planning or shopping chat here. Returns the week record for the Monday
    week_start: its state (ingen, planlagt, tjekket, i_kurven, bestilt, leveret) with the time of each,
    Claude's summary for the week, the menu with which dishes are cooked, and the Indkøb list's
    counts by state for that week. The app reads the same record."""
    return await house().week_status(week_start)


@mcp.tool(annotations=WRITE)
async def set_week_state(
    week_start: str, state: Literal["planlagt", "i_kurven"], summary: str | None = None
) -> dict[str, Any]:
    """Record where the shopping week is. planlagt: the menu and list are written; pass the
    week's summary (one line of reasoning per dish), which the app shows under the menu.
    i_kurven: the Nemlig basket is filled (mark each item in_basket with write_list first).
    Tjekket is set by the app; Bestilt by mark_ordered or the app. A week already Bestilt stays
    Bestilt."""
    return await house().write_week_record(week_start, state, summary)


@mcp.tool(annotations=WRITE)
async def mark_ordered(week_start: str) -> dict[str, Any]:
    """Call this when Mag says the order is placed ("bestilt"). Ticks that week's items marked
    in_basket as bought (the one tick Claude may make) and sets the week to Bestilt with the time.
    Nothing else is ticked. The app ticks the matching reminders on its next sync."""
    return await house().mark_ordered(week_start)


@mcp.tool(annotations=WRITE)
async def set_rating(slug: str, stars: int) -> dict[str, Any]:
    """Rate one recipe 1 to 5 stars when Mag gives a verdict on it in chat. 1 star means the
    household dislikes the dish: planning never suggests it again. Overwrites this connector's
    earlier rating of the same recipe."""
    return await house().set_rating(slug, stars)


@mcp.tool(annotations=DELETE)
async def delete_recipe(slug: str, confirm_name: str) -> dict[str, Any]:
    """Delete ONE recipe from Mealie. Mealie has no trash, so before calling: show the user the
    recipe's exact name and get an explicit yes for that recipe in this chat. Pass that exact
    name as confirm_name. One recipe per call and per yes; never loop over a list. Refused while
    the recipe is on this week's or a later menu. A JSON backup is saved on the NAS first."""
    return await house().delete_recipe(slug, confirm_name, settings.mcp_data_dir)


@mcp.tool(annotations=READ)
async def plan_b_status() -> list[dict[str, Any]]:
    """Every Plan B dish (tag Plan B) and whether its ingredients are at home: klar or mangler.
    Cooking a Plan B dish uses them up (mangler), and buying items written with plan_b=<slug>
    makes it klar again when mark_ordered runs."""
    return await house().plan_b_status()


@mcp.tool(annotations=WRITE)
async def set_plan_b_state(slug: str, state: Literal["klar", "mangler"]) -> dict[str, Any]:
    """Record that a Plan B dish has its ingredients at home (klar) or not (mangler), when Mag
    says so in chat. Buying and cooking update it by themselves."""
    return await house().set_plan_b_state(slug, state)


@mcp.tool(annotations=WRITE)
async def edit_staples(
    add: list[ItemIn] | None = None,
    update: list[ItemUpdate] | None = None,
    remove_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Edit the weekly staples list "Faste varer" (food staples, plan B, housekeeping, baby),
    with labels as its sections. Items here may be removed freely. Use set_food_prefs for the
    preferred Nemlig product."""
    return await house().write_items(STAPLES_LIST, add or [], update or [], remove_ids or [], staples=True)


@mcp.tool(annotations=WRITE)
async def set_food_prefs(food: str, pantry: bool | None = None, nemlig_product: str | None = None) -> dict[str, Any]:
    """Remember things about a food: pantry=true marks a pantry basic that never goes on the list
    (salt, oil, pepper); nemlig_product is the preferred product for basket filling
    (e.g. 'Arla Øko letmælk 1 l'). Pass an empty string to forget the product."""
    return await house().set_food_prefs(food, pantry, nemlig_product)


@mcp.tool(annotations=WRITE)
async def log_cooked(
    slug: str, plan_entry_id: int | None = None, when: str | None = None, note: str | None = None
) -> dict[str, Any]:
    """Mark a recipe as cooked: adds a timeline event "Lavet" (with the plan entry id, so remake
    hints clear) and sets last made. An optional note ("less salt next time") is added as a
    comment event. `when` is ISO date-time, default now."""
    return await house().log_cooked(slug, plan_entry_id, when, note)

@mcp.tool(annotations=READ)
async def list_tags_and_categories() -> dict[str, list[str]]:
    """List all tag and category slugs (usable as filters in search_recipes)."""
    tags = await mealie().get("/api/organizers/tags", {"perPage": -1})
    cats = await mealie().get("/api/organizers/categories", {"perPage": -1})
    return {
        "tags": sorted(t["slug"] for t in tags.get("items", [])),
        "categories": sorted(c["slug"] for c in cats.get("items", [])),
    }



@mcp.tool(annotations=WRITE)
async def rename_tag_or_category(kind: Literal["tag", "category"], old: str, new: str) -> dict[str, Any]:
    """Rename a tag or a category (by name or slug) everywhere it is used. Refused if `new`
    already exists. Keep to the fixed tag list in the spec."""
    return await house().rename_organizer("tags" if kind == "tag" else "categories", old, new)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False))
async def delete_unused_tags_or_categories(
    kind: Literal["tag", "category"], names: list[str] | None = None
) -> dict[str, Any]:
    """Delete tags or categories that no recipe uses. With names, only those (if unused);
    without, every unused one. A tag or category in use is never deleted."""
    return await house().delete_unused_organizers("tags" if kind == "tag" else "categories", names)


@mcp.tool(annotations=READ)
async def list_shopping_lists() -> list[dict[str, Any]]:
    """List shopping lists (id + name). Use get_shopping_list for the items."""
    data = await mealie().get("/api/households/shopping/lists", {"perPage": -1})
    return [{"id": s["id"], "name": s["name"]} for s in data.get("items", [])]



# ---------------------------------------------------------------- escape hatch

@mcp.tool(annotations=READ)
async def mealie_get(path: str, params: dict[str, Any] | None = None) -> Any:
    """Read-only GET against any Mealie API path (must start with /api/), for things the other
    tools don't cover. Response is returned raw and may be large."""
    return await mealie().get(path, params)


# ---------------------------------------------------------------- entrypoint

def main() -> None:
    log.info("Mealie: %s | public URL: %s | MCP endpoint: %s", settings.mealie_url, settings.public_base, settings.mcp_endpoint)
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host=settings.mcp_host,
    )
    uvicorn.run(
        app,
        host=settings.mcp_host,
        port=settings.mcp_port,
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level="info",
    )


if __name__ == "__main__":
    main()
