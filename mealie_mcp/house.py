"""House operations against Mealie: resolve names to Mealie objects and write the full data model."""

from __future__ import annotations

import unicodedata
from datetime import datetime, timezone
from typing import Any, Optional

from .house_model import (
    COOK_KEY,
    PROTECTED_SOURCES,
    DishIn,
    HouseError,
    IngredientIn,
    ItemIn,
    ItemUpdate,
    NoteIn,
    StepIn,
    Timer,
    build_cook_v1,
    build_ingredients,
    build_steps,
    check_dishes,
    entry_text,
    item_view,
    minutes_text,
    parse_hint,
    recipe_house,
    timers_from_recipe,
    validate_cook_v1,
    week_bounds,
)
from .mealie import MealieClient

WEEK_LIST = "Indkøb"
STAPLES_LIST = "Faste varer"


def _cf(s: str) -> str:
    return unicodedata.normalize("NFC", s.strip()).casefold()


class House:
    def __init__(self, client: MealieClient, public_url: Optional[str] = None):
        self.m = client
        self.public_url = (public_url or "").rstrip("/") or None
        self._group_slug: Optional[str] = None

    # ------------------------------------------------------------ helpers

    async def link(self, slug: str) -> Optional[str]:
        if not self.public_url:
            return None
        if self._group_slug is None:
            me = await self.m.get("/api/users/self")
            self._group_slug = me.get("groupSlug") or ""
        return f"{self.public_url}/g/{self._group_slug}/r/{slug}" if self._group_slug else None

    async def _units(self, names: set[str]) -> dict[str, dict]:
        if not names:
            return {}
        data = await self.m.get("/api/units", {"perPage": -1})
        index: dict[str, dict] = {}
        for u in data.get("items", []):
            for n in [u.get("name"), u.get("pluralName"), u.get("abbreviation"), u.get("pluralAbbreviation")] + [
                a.get("name") for a in u.get("aliases") or []
            ]:
                if n:
                    index.setdefault(_cf(n), u)
        out = {}
        for n in names:
            u = index.get(_cf(n))
            if u is None:
                u = await self.m.post("/api/units", {"name": n.strip(), "abbreviation": n.strip(), "useAbbreviation": True})
                index[_cf(n)] = u
            out[_cf(n)] = u
        return out

    async def food(self, name: str) -> dict:
        data = await self.m.get("/api/foods", {"search": name.strip(), "perPage": 50})
        for f in data.get("items", []):
            for n in [f.get("name"), f.get("pluralName")] + [a.get("name") for a in f.get("aliases") or []]:
                if n and _cf(n) == _cf(name):
                    return f
        return await self.m.post("/api/foods", {"name": name.strip()})

    async def _foods(self, names: set[str]) -> dict[str, dict]:
        return {_cf(n): await self.food(n) for n in names}

    async def _labels(self, names: set[str]) -> dict[str, dict]:
        if not names:
            return {}
        data = await self.m.get("/api/groups/labels", {"perPage": -1})
        index = {_cf(lb["name"]): lb for lb in data.get("items", [])}
        out = {}
        for n in names:
            lb = index.get(_cf(n))
            if lb is None:
                lb = await self.m.post("/api/groups/labels", {"name": n.strip(), "color": "#959595"})
                index[_cf(n)] = lb
            out[_cf(n)] = lb
        return out

    async def recipe(self, slug_or_id: str) -> dict:
        return await self.m.get(f"/api/recipes/{slug_or_id}")

    async def house_view(self, r: dict) -> dict:
        return recipe_house(r, await self.link(r["slug"]))

    # ------------------------------------------------------------ recipes

    async def _write_recipe(
        self,
        current: dict,
        *,
        ingredients: Optional[list[IngredientIn]],
        steps: Optional[list[StepIn]],
        fields: dict[str, Any],
    ) -> dict:
        """PUT the whole recipe with the house rules applied, read it back and check it."""
        body = dict(current)
        body.update({k: v for k, v in fields.items() if v is not None})

        if ingredients is not None:
            foods = await self._foods({i.food for i in ingredients if i.food})
            units = await self._units({i.unit for i in ingredients if i.unit})
            known_refs = {i.get("referenceId") for i in current.get("recipeIngredient") or []}
            for i in ingredients:
                if i.ref and i.ref not in known_refs:
                    raise HouseError(f"ingredient ref {i.ref} is not on this recipe; leave ref out for a new one")
            ing_payload, lookup = build_ingredients(ingredients, foods, units)
            body["recipeIngredient"] = ing_payload
        else:
            lookup = {}
            for i in current.get("recipeIngredient") or []:
                ref = i.get("referenceId")
                lookup[ref.casefold()] = ref
                fname = (i.get("food") or {}).get("name")
                if fname:
                    lookup.setdefault(_cf(fname), ref)

        old_steps = current.get("recipeInstructions") or []
        if steps is not None:
            step_payload = build_steps(steps, lookup)
            timers: list[Optional[Timer]] = [s.timer for s in steps]
        else:
            # Steps unchanged: send them back as they are and keep their timers.
            valid_refs = set(lookup.values())
            step_payload = []
            for s in old_steps:
                s2 = dict(s)
                s2["ingredientReferences"] = [
                    r for r in s.get("ingredientReferences") or [] if r.get("referenceId") in valid_refs
                ]
                step_payload.append(s2)
            timers = timers_from_recipe(old_steps, current.get("extras"))
        body["recipeInstructions"] = step_payload

        extras = dict(current.get("extras") or {})
        extras[COOK_KEY] = build_cook_v1(step_payload, timers)
        body["extras"] = extras

        saved = await self.m.put(f"/api/recipes/{current['slug']}", body)
        saved = await self.recipe(saved.get("slug") or current["slug"])

        sent_refs = [i.get("referenceId") for i in body.get("recipeIngredient") or []]
        got_refs = [i.get("referenceId") for i in saved.get("recipeIngredient") or []]
        got_steps = saved.get("recipeInstructions") or []
        problems = validate_cook_v1(saved.get("recipeInstructions") or [], saved.get("extras"))
        view = await self.house_view(saved)
        view["check"] = {
            "ingredient_refs_kept": sent_refs == got_refs,
            "steps": len(got_steps) == len(step_payload)
            and all(a["text"] == b.get("text") and a.get("durationSeconds") == b.get("durationSeconds")
                    for a, b in zip(step_payload, got_steps)),
            "timers": sum(1 for t in timers if t),
            "cook_v1_problems": problems,
        }
        return view

    async def save_recipe(
        self,
        *,
        name: str,
        ingredients: list[IngredientIn],
        steps: list[StepIn],
        description: str,
        servings: float,
        prep_minutes: Optional[float],
        cook_minutes: Optional[float],
        total_minutes: Optional[float],
        source_url: Optional[str],
        tags: list[str],
        categories: list[str],
        notes: list[NoteIn],
        allow_duplicate: bool,
    ) -> dict:
        if not name.strip():
            raise HouseError("name is empty")
        if not ingredients or not steps:
            raise HouseError("a recipe needs ingredients and steps")
        if any(i.ref for i in ingredients):
            raise HouseError("a new recipe has no ingredient refs; use update_recipe to edit")
        if not allow_duplicate:
            found = await self.m.get("/api/recipes", {"search": name.strip(), "perPage": 10})
            dupes = [r for r in found.get("items", []) if _cf(r.get("name") or "") == _cf(name)]
            if dupes:
                raise HouseError(
                    f"a recipe named '{dupes[0]['name']}' already exists (slug {dupes[0]['slug']}). "
                    "Ask the user; pass allow_duplicate=true to save a second copy, or use update_recipe."
                )
        slug = await self.m.post("/api/recipes", {"name": name.strip()})
        current = await self.recipe(slug)
        fields = self._fields(
            description=description,
            servings=servings,
            prep_minutes=prep_minutes,
            cook_minutes=cook_minutes,
            total_minutes=total_minutes,
            source_url=source_url,
            tags=tags,
            categories=categories,
            notes=notes,
        )
        return await self._write_recipe(current, ingredients=ingredients, steps=steps, fields=fields)

    async def update_recipe(
        self,
        slug: str,
        *,
        name: Optional[str] = None,
        ingredients: Optional[list[IngredientIn]] = None,
        steps: Optional[list[StepIn]] = None,
        **kw: Any,
    ) -> dict:
        current = await self.recipe(slug)
        fields = self._fields(**kw)
        if name is not None:
            if not name.strip():
                raise HouseError("name is empty")
            fields["name"] = name.strip()
        return await self._write_recipe(current, ingredients=ingredients, steps=steps, fields=fields)

    @staticmethod
    def _fields(
        description: Optional[str] = None,
        servings: Optional[float] = None,
        prep_minutes: Optional[float] = None,
        cook_minutes: Optional[float] = None,
        total_minutes: Optional[float] = None,
        source_url: Optional[str] = None,
        tags: Optional[list[str]] = None,
        categories: Optional[list[str]] = None,
        notes: Optional[list[NoteIn]] = None,
    ) -> dict[str, Any]:
        f: dict[str, Any] = {
            "description": description,
            "recipeServings": servings,
            "prepTime": minutes_text(prep_minutes),
            "performTime": minutes_text(cook_minutes),
            "totalTime": minutes_text(total_minutes),
            "orgURL": source_url,
        }
        if tags is not None:
            f["tags"] = [{"name": t.strip()} for t in tags if t.strip()]
        if categories is not None:
            f["recipeCategory"] = [{"name": c.strip()} for c in categories if c.strip()]
        if notes is not None:
            f["notes"] = [{"title": n.title, "text": n.text} for n in notes]
        return f

    # ------------------------------------------------------------ week

    async def _week_entries(self, monday, sunday) -> list[dict]:
        data = await self.m.get(
            "/api/households/mealplans",
            {"start_date": monday.isoformat(), "end_date": sunday.isoformat(), "perPage": -1, "include_week_entries": True},
        )
        return [
            e
            for e in data.get("items", [])
            if e.get("entryType") == "dinner"
            and e.get("date") == monday.isoformat()
            and e.get("endDate") == sunday.isoformat()
        ]

    async def set_week(self, week_start: str, dishes: list[DishIn], replace: bool) -> dict:
        monday, sunday = week_bounds(week_start)
        notes = check_dishes(dishes, monday, sunday)
        recipes = {d.recipe: await self.recipe(d.recipe) for d in dishes}
        for d in dishes:
            if any(_cf(t.get("name", "")) == "plan b" for t in recipes[d.recipe].get("tags") or []):
                notes.append(f"{d.recipe} is tagged Plan B; plan B is shown under every menu and needs no entry")
        existing = await self._week_entries(monday, sunday)
        by_recipe = {e.get("recipeId"): e for e in existing}

        entry_ids: dict[str, int] = {}
        kept: set[int] = set()
        for d in dishes:
            rid = recipes[d.recipe]["id"]
            e = by_recipe.get(rid)
            body = {
                "date": monday.isoformat(),
                "endDate": sunday.isoformat(),
                "entryType": "dinner",
                "title": "",
                "text": "",
                "recipeId": rid,
                "recipeScale": d.scale,
            }
            if e:
                body.update({"id": e["id"], "groupId": e["groupId"], "userId": e["userId"], "text": e.get("text") or ""})
                e2 = await self.m.put(f"/api/households/mealplans/{e['id']}", body)
            else:
                e2 = await self.m.post("/api/households/mealplans", body)
            entry_ids[d.recipe] = e2["id"]
            kept.add(e2["id"])

        removed = []
        if replace:
            for e in existing:
                if e["id"] not in kept:
                    await self.m.delete(f"/api/households/mealplans/{e['id']}")
                    removed.append(e["id"])

        out = []
        for d in dishes:
            hint = {
                "after": entry_ids.get(d.after) if d.after else None,
                "cookBy": d.cook_by,
                "day": d.day,
                "save": d.save_portions,
                "for": entry_ids.get(d.save_for) if d.save_for else None,
            }
            eid = entry_ids[d.recipe]
            e = await self.m.get(f"/api/households/mealplans/{eid}")
            e["text"] = entry_text(hint, d.note)
            e = await self.m.put(f"/api/households/mealplans/{eid}", e)
            out.append(self.plan_view(e, recipes[d.recipe]))
        return {"week": f"{monday}..{sunday}", "dishes": out, "removed_entry_ids": removed, "notes": notes}

    @staticmethod
    def plan_view(e: dict, recipe: Optional[dict] = None) -> dict:
        recipe = recipe or e.get("recipe") or {}
        hint, note = parse_hint(e.get("text"))
        return {
            "id": e.get("id"),
            "date": e.get("date"),
            "end_date": e.get("endDate"),
            "type": e.get("entryType"),
            "title": e.get("title") or recipe.get("name") or "",
            "recipe_id": e.get("recipeId"),
            "recipe_slug": recipe.get("slug"),
            "scale": e.get("recipeScale"),
            "hint": hint,
            "note": note,
        }

    # ------------------------------------------------------------ lists

    async def list_by_name(self, name: str, create: bool = True) -> dict:
        data = await self.m.get("/api/households/shopping/lists", {"perPage": -1})
        for s in data.get("items", []):
            if _cf(s["name"]) == _cf(name) or s["id"] == name:
                return await self.m.get(f"/api/households/shopping/lists/{s['id']}")
        if not create:
            raise HouseError(f"no shopping list named '{name}'")
        s = await self.m.post("/api/households/shopping/lists", {"name": name})
        return await self.m.get(f"/api/households/shopping/lists/{s['id']}")

    async def write_items(
        self,
        list_name: str,
        add: list[ItemIn],
        update: list[ItemUpdate],
        remove_ids: list[str],
        *,
        staples: bool,
    ) -> dict:
        sl = await self.list_by_name(list_name)
        items = {i["id"]: i for i in sl.get("listItems") or []}
        report: dict[str, Any] = {"list": sl["name"], "added": 0, "updated": 0, "removed": 0, "refused": []}

        for rid in remove_ids:
            it = items.get(rid)
            if it is None:
                report["refused"].append(f"{rid}: not on this list")
                continue
            src = (it.get("extras") or {}).get("source")
            if not staples and (src in PROTECTED_SOURCES or src is None):
                report["refused"].append(f"{rid} ({item_view(it)['text']}): added by {src or 'hand'}; never removed")
                continue
            await self.m.delete(f"/api/households/shopping/items/{rid}")
            report["removed"] += 1

        labels = await self._labels({x.label for x in [*add, *update] if x.label})
        units = await self._units({x.unit for x in [*add, *update] if x.unit})

        for u in update:
            it = items.get(u.id)
            if it is None:
                report["refused"].append(f"{u.id}: not on this list")
                continue
            body = dict(it)  # 'checked' is sent back as it is: Claude never ticks or unticks
            if u.quantity is not None:
                body["quantity"] = u.quantity
            if u.unit is not None:
                un = units[_cf(u.unit)]
                body["unit"], body["unitId"] = un, un["id"]
            if u.label is not None:
                lb = labels[_cf(u.label)]
                body["label"], body["labelId"] = lb, lb["id"]
            if u.state is not None:
                ex = dict(it.get("extras") or {})
                if u.state == "none":
                    ex.pop("state", None)
                else:
                    ex["state"] = u.state
                body["extras"] = ex
            await self.m.put(f"/api/households/shopping/items/{u.id}", body)
            report["updated"] += 1

        if add:
            payload = []
            for a in add:
                b: dict[str, Any] = {
                    "shoppingListId": sl["id"],
                    "checked": False,
                    "quantity": a.quantity if a.quantity is not None else (1 if a.food else 0),
                    "note": (a.text or "").strip(),
                    "extras": {"source": "staples" if staples else a.source},
                }
                if a.food:
                    f = await self.food(a.food)
                    b["foodId"], b["food"] = f["id"], f
                if a.unit:
                    un = units[_cf(a.unit)]
                    b["unitId"], b["unit"] = un["id"], un
                if a.label:
                    b["labelId"] = labels[_cf(a.label)]["id"]
                payload.append(b)
            res = await self.m.post("/api/households/shopping/items/create-bulk", payload)
            created = (res or {}).get("createdItems", []) if isinstance(res, dict) else res or []
            merged = len(payload) - len(created)
            report["added"] = len(created)
            if merged > 0:
                report["merged_into_existing"] = merged

        sl = await self.m.get(f"/api/households/shopping/lists/{sl['id']}")
        report["items"] = [item_view(i) for i in sl.get("listItems") or [] if not i.get("checked")]
        return report

    async def set_food_prefs(self, name: str, pantry: Optional[bool], nemlig_product: Optional[str]) -> dict:
        f = await self.food(name)
        f = await self.m.get(f"/api/foods/{f['id']}")
        ex = dict(f.get("extras") or {})
        if pantry is not None:
            if pantry:
                ex["pantry"] = "yes"
            else:
                ex.pop("pantry", None)
        if nemlig_product is not None:
            if nemlig_product.strip():
                ex["nemlig_product"] = nemlig_product.strip()
            else:
                ex.pop("nemlig_product", None)
        f["extras"] = ex
        f = await self.m.put(f"/api/foods/{f['id']}", f)
        return {"food": f["name"], "extras": f.get("extras") or {}}

    # ------------------------------------------------------------ cooked

    async def log_cooked(self, slug: str, plan_entry_id: Optional[int], when: Optional[str], note: Optional[str]) -> dict:
        r = await self.recipe(slug)
        ts = datetime.fromisoformat(when) if when else datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        iso = ts.astimezone(timezone.utc).isoformat()
        ev = await self.m.post(
            "/api/recipes/timeline/events",
            {
                "recipeId": r["id"],
                "subject": "Lavet",
                "eventType": "info",
                "eventMessage": f"plan={plan_entry_id}" if plan_entry_id is not None else "",
                "timestamp": iso,
            },
        )
        out = {"recipe": r["slug"], "cooked_event_id": ev.get("id"), "timestamp": iso}
        await self.m.patch(f"/api/recipes/{r['slug']}/last-made", {"timestamp": iso})
        if note and note.strip():
            ev2 = await self.m.post(
                "/api/recipes/timeline/events",
                {"recipeId": r["id"], "subject": "Note", "eventType": "comment", "eventMessage": note.strip(), "timestamp": iso},
            )
            out["note_event_id"] = ev2.get("id")
        return out

