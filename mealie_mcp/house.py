"""House operations against Mealie: resolve names to Mealie objects and write the full data model."""

from __future__ import annotations

import unicodedata
from pathlib import Path
import json
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from .house_model import (
    COOK_KEY,
    PLAN_B_STATES,
    PLAN_B_SUBJECT,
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
    waits_from_recipe,
    validate_cook_v1,
    week_bounds,
    WEEK_ENTRY_TYPE,
    WEEK_TITLE,
    advance_week,
    format_week_text,
    parse_week_text,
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

    async def delete_recipe(self, slug: str, confirm_name: str, backup_dir: str) -> dict:
        """Delete one recipe. Guards: the name must be repeated exactly, the recipe must not be
        on the menu this week or later, and a JSON copy is saved first so it can be restored."""
        r = await self.recipe(slug)
        if _cf(confirm_name) != _cf(r["name"]):
            raise HouseError(
                f"confirm_name must be the recipe's exact name, '{r['name']}'. Show it to the user and get their yes first."
            )
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        plans = await self.m.get("/api/households/mealplans", {
            "start_date": monday.isoformat(), "end_date": (monday + timedelta(days=60)).isoformat(), "perPage": -1,
        })
        on_menu = [p for p in plans.get("items", []) if p.get("recipeId") == r["id"]]
        if on_menu:
            weeks = sorted({p["date"] for p in on_menu})
            raise HouseError(
                f"'{r['name']}' is on the menu for {', '.join(weeks)}. Take it off the menu with set_week first."
            )
        events = await self.m.get("/api/recipes/timeline/events", {
            "queryFilter": f'recipeId="{r["id"]}"', "perPage": -1,
        })
        folder = Path(backup_dir) / "deleted-recipes"
        folder.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = folder / f"{r['slug']}-{stamp}.json"
        backup.write_text(json.dumps({"recipe": r, "timeline": events.get("items", [])}, ensure_ascii=False, indent=1))
        await self.m.delete(f"/api/recipes/{r['slug']}")
        return {"deleted": r["name"], "slug": r["slug"], "backup": str(backup),
                "note": "Mealie has no trash. The backup file on the NAS holds the full recipe and its history."}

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
            waits = [s.waits_for for s in steps]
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
            waits = waits_from_recipe(old_steps, current.get("extras"))
        body["recipeInstructions"] = step_payload

        extras = dict(current.get("extras") or {})
        extras[COOK_KEY] = build_cook_v1(step_payload, timers, waits)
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

    # ------------------------------------------------------------ week record

    async def week_record_entry(self, monday, sunday) -> Optional[dict]:
        data = await self.m.get(
            "/api/households/mealplans",
            {"start_date": monday.isoformat(), "end_date": sunday.isoformat(), "perPage": -1, "include_week_entries": True},
        )
        for e in data.get("items", []):
            if (e.get("entryType") == WEEK_ENTRY_TYPE and _cf(e.get("title") or "") == _cf(WEEK_TITLE)
                    and e.get("date") == monday.isoformat()):
                return e
        return None

    async def write_week_record(self, week_start: str, state: Optional[str], summary: Optional[str]) -> dict:
        monday, sunday = week_bounds(week_start)
        e = await self.week_record_entry(monday, sunday)
        rec = parse_week_text(e.get("text") if e else None)
        if state:
            rec = advance_week(rec, state, datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"))
        if summary is not None:
            rec["summary"] = summary
        text = format_week_text(rec["state"], rec["times"], rec["summary"])
        if e:
            e["text"] = text
            e = await self.m.put(f"/api/households/mealplans/{e['id']}", e)
        else:
            e = await self.m.post("/api/households/mealplans", {
                "date": monday.isoformat(), "endDate": sunday.isoformat(), "entryType": WEEK_ENTRY_TYPE,
                "title": WEEK_TITLE, "text": text,
            })
        return {"week": monday.isoformat(), "entry_id": e["id"], **parse_week_text(e.get("text"))}

    async def week_items(self, week_start: str) -> tuple[dict, list[dict]]:
        sl = await self.list_by_name(WEEK_LIST)
        items = [i for i in sl.get("listItems") or [] if (i.get("extras") or {}).get("week") in (week_start, None)]
        return sl, items

    async def week_status(self, week_start: str) -> dict:
        monday, sunday = week_bounds(week_start)
        e = await self.week_record_entry(monday, sunday)
        rec = parse_week_text(e.get("text") if e else None)
        dinners = await self._week_entries(monday, sunday)
        events = await self.m.get("/api/recipes/timeline/events", {
            "queryFilter": f'subject="Lavet" AND timestamp >= "{monday.isoformat()}"', "perPage": 200})
        cooked: dict[int, int] = {}
        for ev in events.get("items", []):
            for part in (ev.get("eventMessage") or "").split():
                if part.startswith("plan=") and part[5:].isdigit():
                    cooked[int(part[5:])] = cooked.get(int(part[5:]), 0) + 1
        menu = []
        for d in dinners:
            v = self.plan_view(d)
            v["cooked"] = d["id"] in cooked
            menu.append(v)
        sl = await self.list_by_name(WEEK_LIST)
        counts: dict[str, int] = {}
        unassigned = 0
        for i in sl.get("listItems") or []:
            ex = i.get("extras") or {}
            if ex.get("week") is None:
                unassigned += 1
                continue
            if ex.get("week") != monday.isoformat():
                continue
            key = "bought" if i.get("checked") and ex.get("state") != "at_home" else (ex.get("state") or "open")
            counts[key] = counts.get(key, 0) + 1
        return {
            "week": monday.isoformat(),
            "state": rec["state"] or "ingen",
            "times": rec["times"],
            "summary": rec["summary"],
            "menu": menu,
            "list_counts": counts,
            "items_without_week": unassigned,
        }

    async def mark_ordered(self, week_start: str) -> dict:
        """The one tick Claude makes: the week's in-basket items become bought, and the week Bestilt."""
        monday, _ = week_bounds(week_start)
        sl = await self.list_by_name(WEEK_LIST)
        ticked, restocked = [], set()
        for i in sl.get("listItems") or []:
            ex = dict(i.get("extras") or {})
            if i.get("checked") or ex.get("state") != "in_basket" or ex.get("week") not in (monday.isoformat(), None):
                continue
            body = dict(i)
            ex["state"] = "bought"
            body["extras"], body["checked"] = ex, True
            await self.m.put(f"/api/households/shopping/items/{i['id']}", body)
            ticked.append(item_view(i)["text"])
            if ex.get("planb"):
                restocked.add(ex["planb"])
        for slug in sorted(restocked):
            await self.set_plan_b_state(slug, "klar")
        rec = await self.write_week_record(monday.isoformat(), "bestilt", None)
        return {"week": rec["week"], "state": rec["state"], "ticked": len(ticked), "items": ticked,
                "plan_b_ready": sorted(restocked) or None,
                "note": None if ticked else "No items were marked in_basket for this week; nothing was ticked."}

    # ------------------------------------------------------------ tags and categories

    async def rename_organizer(self, kind: str, old: str, new: str) -> dict:
        path = f"/api/organizers/{kind}"
        data = await self.m.get(path, {"perPage": -1})
        hit = next((o for o in data.get("items", []) if _cf(o["name"]) == _cf(old) or o["slug"] == old), None)
        if hit is None:
            raise HouseError(f"no {kind[:-1] if kind == 'tags' else 'category'} named '{old}'")
        clash = next((o for o in data.get("items", []) if _cf(o["name"]) == _cf(new) and o["id"] != hit["id"]), None)
        if clash:
            raise HouseError(f"'{new}' already exists; move recipes to it with update_recipe instead of renaming")
        body = dict(hit)
        body["name"] = new.strip()
        out = await self.m.put(f"{path}/{hit['id']}", body)
        return {"renamed": hit["name"], "to": out.get("name"), "slug": out.get("slug")}

    async def delete_unused_organizers(self, kind: str, names: Optional[list[str]]) -> dict:
        """Delete tags or categories that no recipe uses. Never touches one in use."""
        path = f"/api/organizers/{kind}"
        empty = await self.m.get(f"{path}/empty")
        empty = empty if isinstance(empty, list) else (empty or {}).get("items", [])
        wanted = {_cf(n) for n in names} if names else None
        deleted, kept = [], []
        for o in empty:
            if wanted is not None and _cf(o["name"]) not in wanted and o["slug"] not in wanted:
                continue
            await self.m.delete(f"{path}/{o['id']}")
            deleted.append(o["name"])
        if wanted is not None:
            gone = {_cf(n) for n in deleted}
            kept = [n for n in names or [] if _cf(n) not in gone]
        return {"deleted": deleted, "not_deleted_in_use_or_missing": kept}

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
        week_start: Optional[str] = None,
    ) -> dict:
        sl = await self.list_by_name(list_name)
        items = {i["id"]: i for i in sl.get("listItems") or []}
        report: dict[str, Any] = {"list": sl["name"], "added": 0, "updated": 0, "removed": 0, "refused": []}

        # The week the items are for. Once that week is Bestilt, a re-plan only tops up:
        # food already bought for the week is skipped, and new items are marked top_up.
        ordered, bought = False, set()
        if week_start and not staples:
            monday, sunday = week_bounds(week_start)
            rec_e = await self.week_record_entry(monday, sunday)
            ordered = parse_week_text(rec_e.get("text") if rec_e else None)["state"] in ("bestilt", "leveret")
            for i in items.values():
                ex = i.get("extras") or {}
                if i.get("checked") and ex.get("week") in (week_start, None) and ex.get("state") != "at_home":
                    bought.add(_cf((i.get("food") or {}).get("name") or i.get("note") or ""))

        for rid in remove_ids:
            it = items.get(rid)
            if it is None:
                report["refused"].append(f"{rid}: not on this list")
                continue
            src = (it.get("extras") or {}).get("source")
            if not staples and it.get("checked"):
                report["refused"].append(f"{rid} ({item_view(it)['text']}): already bought or at home; kept as the week's record")
                continue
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
                if ordered and _cf(a.food or a.text or "") in bought:
                    report.setdefault("skipped_already_bought", []).append(a.food or a.text)
                    continue
                b: dict[str, Any] = {
                    "shoppingListId": sl["id"],
                    "checked": False,
                    "quantity": a.quantity if a.quantity is not None else (1 if a.food else 0),
                    "note": (a.text or "").strip(),
                    "extras": {"source": "staples" if staples else a.source},
                }
                if a.plan_b:
                    b["extras"]["planb"] = a.plan_b
                if week_start and not staples:
                    b["extras"]["week"] = week_start
                    if ordered:
                        b["extras"]["top_up"] = "yes"
                        report.setdefault("top_up", []).append(a.food or a.text)
                if a.food:
                    f = await self.food(a.food)
                    b["foodId"], b["food"] = f["id"], f
                if a.unit:
                    un = units[_cf(a.unit)]
                    b["unitId"], b["unit"] = un["id"], un
                if a.label:
                    b["labelId"] = labels[_cf(a.label)]["id"]
                payload.append(b)
            res = await self.m.post("/api/households/shopping/items/create-bulk", payload) if payload else {"createdItems": []}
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

    # ------------------------------------------------------------ ratings

    async def set_rating(self, slug: str, stars: int) -> dict:
        """The household's verdict on one dish, 1 to 5 stars. 1 means: don't suggest it again."""
        if not 1 <= stars <= 5:
            raise HouseError("stars must be 1 to 5")
        r = await self.recipe(slug)
        me = await self.m.get("/api/users/self")
        await self.m.post(f"/api/users/{me['id']}/ratings/{r['slug']}", {"rating": float(stars)})
        after = await self.recipe(r["slug"])
        return {"recipe": r["name"], "slug": r["slug"], "stars": stars, "recipe_rating_now": after.get("rating")}

    # ------------------------------------------------------------ plan B

    async def set_plan_b_state(self, slug: str, state: str) -> dict:
        """Record that a Plan B dish has its ingredients at home (klar) or not (mangler)."""
        if state not in PLAN_B_STATES:
            raise HouseError(f"state must be one of {PLAN_B_STATES}")
        r = await self.recipe(slug)
        iso = datetime.now(timezone.utc).isoformat()
        await self.m.post("/api/recipes/timeline/events", {
            "recipeId": r["id"], "subject": PLAN_B_SUBJECT, "eventType": "info",
            "eventMessage": f"state={state}", "timestamp": iso,
        })
        return {"recipe": r["slug"], "state": state, "timestamp": iso}

    async def plan_b_status(self) -> list[dict]:
        """Every Plan B dish and whether its ingredients are at home. The latest of a Plan B event
        and a Lavet event decides: cooking it uses the ingredients up."""
        data = await self.m.get("/api/recipes", {"tags": ["plan-b"], "perPage": 50})
        out = []
        for r in data.get("items", []):
            ev = await self.m.get("/api/recipes/timeline/events", {
                "queryFilter": f'recipeId="{r["id"]}" AND (subject="{PLAN_B_SUBJECT}" OR subject="Lavet")',
                "orderBy": "timestamp", "orderDirection": "desc", "perPage": 1,
            })
            last = (ev.get("items") or [None])[0]
            state = "mangler"
            if last and last.get("subject") == PLAN_B_SUBJECT and "state=klar" in (last.get("eventMessage") or ""):
                state = "klar"
            out.append({"slug": r["slug"], "name": r["name"], "state": state,
                        "since": (last or {}).get("timestamp"),
                        "used_up_by_cooking": bool(last and last.get("subject") == "Lavet")})
        return out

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

