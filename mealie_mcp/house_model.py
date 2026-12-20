"""House data model: pure functions with no Mealie or MCP imports, so they can be unit tested.

The recipe-app spec (docs/spec.md, "Data model in Mealie") is the source of truth. In short:
- timer duration lives in the step's native `durationSeconds`
- timer label and "when done" line live in `extras.cook_v1`, one JSON string per recipe
- menu dishes are week-long dinner plan entries with an optional `hint:` first line
- shopping items carry `extras.source` (plan, staples, siri, hand) and `extras.state`
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, timedelta
from typing import Any, Optional

from pydantic import BaseModel, Field, model_validator

COOK_KEY = "cook_v1"
# Plan B dishes: a timeline event "Plan B" with state=klar|mangler; a later Lavet means used up.
PLAN_B_SUBJECT = "Plan B"
PLAN_B_STATES = ("klar", "mangler")
MAX_TIMER_SECONDS = 24 * 3600


class HouseError(ValueError):
    """A rule of the house data model was broken. The message is meant for the model to read."""


# ---------------------------------------------------------------- tool input models


class Timer(BaseModel):
    """A step timer. Give minutes or seconds."""

    label: str = Field(description="Short name shown on the timer, in Danish, e.g. 'Laks'")
    when_done: str = Field(description="What to do when it rings, in Danish, e.g. 'Tag laksen ud og lad den hvile'")
    minutes: Optional[float] = Field(default=None, description="Duration in minutes")
    seconds: Optional[int] = Field(default=None, description="Duration in seconds (instead of minutes)")

    @model_validator(mode="after")
    def _one_duration(self) -> "Timer":
        if (self.minutes is None) == (self.seconds is None):
            raise ValueError("timer needs exactly one of minutes or seconds")
        if not self.label.strip() or not self.when_done.strip():
            raise ValueError("timer needs a label and a when_done line")
        return self

    @property
    def duration_seconds(self) -> int:
        s = self.seconds if self.seconds is not None else round((self.minutes or 0) * 60)
        if not 1 <= s <= MAX_TIMER_SECONDS:
            raise HouseError(f"timer '{self.label}' must last between 1 second and 24 hours")
        return int(s)


class IngredientIn(BaseModel):
    """One ingredient line, split into amount, unit and food."""

    key: Optional[str] = Field(
        default=None,
        description="Short handle used by steps' `uses`, unique in the recipe, e.g. 'laks'. "
        "Defaults to the food name.",
    )
    ref: Optional[str] = Field(
        default=None, description="Existing ingredient referenceId from get_recipe. Pass it back to keep step links."
    )
    quantity: Optional[float] = Field(default=None, description="Amount for the recipe's servings, e.g. 300")
    unit: Optional[str] = Field(default=None, description="Metric unit in Danish, e.g. g, dl, spsk, tsk, stk, fed")
    food: Optional[str] = Field(default=None, description="Food name in Danish, singular, e.g. 'laksefilet'")
    note: Optional[str] = Field(default=None, description="Extra text, e.g. 'uden skind' or 'i tern'")
    section: Optional[str] = Field(default=None, description="Ingredient group heading, e.g. 'Dressing'")

    @model_validator(mode="after")
    def _has_text(self) -> "IngredientIn":
        if not (self.food or self.note):
            raise ValueError("an ingredient needs a food or a note")
        return self


class StepIn(BaseModel):
    """One cooking step."""

    text: str = Field(description="The instruction in Danish, with explicit times ('Bag 12 min.')")
    title: Optional[str] = Field(default=None, description="Section heading that starts here, if any")
    uses: list[str] = Field(default_factory=list, description="Ingredient keys or refs this step uses")
    timer: Optional[Timer] = Field(default=None, description="The step's timer, if it has one")
    waits_for: list[int] = Field(
        default_factory=list,
        description="Earlier step numbers (1-based) whose timers this step waits for, e.g. serving waits "
        "for the salmon and beans. Only steps with a timer count. The app shows Waiting until they ring.",
    )


class NoteIn(BaseModel):
    title: str
    text: str


# ---------------------------------------------------------------- cook_v1


def parse_cook_v1(extras: dict | None) -> tuple[dict, str]:
    """Return (steps map, status). Status is ok, missing or 'broken: why'. Never raises."""
    raw = (extras or {}).get(COOK_KEY)
    if not raw:
        return {}, "missing"
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data, dict) or data.get("v") != 1 or not isinstance(data.get("steps"), dict):
            return {}, "broken: not a v1 object with steps"
        return data["steps"], "ok"
    except (TypeError, ValueError) as e:
        return {}, f"broken: {e}"


def build_cook_v1(steps: list[dict], timers: list[Optional[Timer]], waits: Optional[list[list[int]]] = None) -> str:
    """Build the extras.cook_v1 string, keyed by step position (1-based).

    Mealie 3.33 gives every step a new id on every save, even when the id is sent back, so ids
    can't be keys. Each entry carries `sec`, the step's durationSeconds when it was written: a
    reader applies the timer only if the step at that position still has that duration, so a
    step moved or inserted in Mealie's web UI drops its timer instead of showing a wrong one.
    """
    if len(steps) != len(timers):
        raise HouseError("internal: steps and timers differ in length")
    waits = waits or [[] for _ in steps]
    timed = {pos for pos, t in enumerate(timers, start=1) if t is not None}
    out: dict[str, Any] = {}
    for pos, (step, timer, w) in enumerate(zip(steps, timers, waits), start=1):
        entry: dict[str, Any] = {}
        if timer is not None:
            entry["sec"] = step.get("durationSeconds")
            entry["timer"] = {"label": timer.label.strip(), "whenDone": timer.when_done.strip()}
        bad = [n for n in w if n not in timed or n >= pos]
        if bad:
            raise HouseError(f"step {pos}: waits_for {bad} must be earlier steps that have a timer")
        if w:
            entry["waitsFor"] = sorted(set(w))
        if entry:
            out[str(pos)] = entry
    return json.dumps({"v": 1, "steps": out}, ensure_ascii=False, separators=(",", ":"))


def _entry_for(cmap: dict, pos: int, step: dict) -> Optional[dict]:
    e = cmap.get(str(pos))
    if not isinstance(e, dict) or not isinstance(e.get("timer"), dict):
        return None
    if not step.get("durationSeconds") or e.get("sec") != step.get("durationSeconds"):
        return None
    return e


def validate_cook_v1(steps: list[dict], extras: dict | None) -> list[str]:
    """Check cook_v1 against the recipe's steps as Mealie returned them. Returns a list of problems."""
    cmap, status = parse_cook_v1(extras)
    if status == "missing":
        return []
    if status != "ok":
        return [status]
    problems: list[str] = []
    for key, entry in cmap.items():
        if not key.isdigit() or not 1 <= int(key) <= len(steps):
            problems.append(f"cook_v1 key {key} is not a step position (1..{len(steps)})")
            continue
        pos = int(key)
        step = steps[pos - 1]
        if isinstance(entry, dict) and "timer" not in entry and isinstance(entry.get("waitsFor"), list):
            continue  # a step that only waits for earlier timers
        if not isinstance(entry, dict) or not isinstance(entry.get("timer"), dict):
            problems.append(f"step {pos}: no timer object")
            continue
        t = entry["timer"]
        if not str(t.get("label", "")).strip() or not str(t.get("whenDone", "")).strip():
            problems.append(f"step {pos}: timer needs label and whenDone")
        if not step.get("durationSeconds"):
            problems.append(f"step {pos}: timer step has no durationSeconds")
        elif entry.get("sec") != step.get("durationSeconds"):
            problems.append(f"step {pos}: cook_v1 sec {entry.get('sec')} != durationSeconds {step.get('durationSeconds')}")
    return problems


def waits_from_recipe(steps: list[dict], extras: dict | None) -> list[list[int]]:
    """Each step's waitsFor by position, kept when a recipe is updated without new steps."""
    cmap, status = parse_cook_v1(extras)
    out = []
    for pos in range(1, len(steps) + 1):
        e = cmap.get(str(pos)) if status == "ok" else None
        w = e.get("waitsFor") if isinstance(e, dict) else None
        out.append([int(n) for n in w if isinstance(n, int)] if isinstance(w, list) else [])
    return out


def timers_from_recipe(steps: list[dict], extras: dict | None) -> list[Optional[Timer]]:
    """Read back each step's timer by position, for showing and for re-writing on update."""
    cmap, status = parse_cook_v1(extras)
    out: list[Optional[Timer]] = []
    for pos, s in enumerate(steps, start=1):
        e = _entry_for(cmap, pos, s) if status == "ok" else None
        if e:
            try:
                t = e["timer"]
                out.append(Timer(label=t["label"], when_done=t["whenDone"], seconds=int(s["durationSeconds"])))
                continue
            except (KeyError, ValueError, TypeError):
                pass
        out.append(None)
    return out


# ---------------------------------------------------------------- recipe payload


def ingredient_key(ing: IngredientIn) -> str:
    return (ing.key or ing.food or ing.note or "").strip().casefold()


def build_ingredients(
    ingredients: list[IngredientIn], foods: dict[str, dict], units: dict[str, dict]
) -> tuple[list[dict], dict[str, str]]:
    """Mealie ingredient dicts plus a map from key/ref (casefolded) to referenceId.

    `foods` and `units` map the casefolded names given by the model to Mealie objects.
    """
    out: list[dict] = []
    lookup: dict[str, str] = {}
    last_section: Optional[str] = None
    for ing in ingredients:
        ref = ing.ref or str(uuid.uuid4())
        key = ingredient_key(ing)
        if key in lookup and lookup[key] != ref:
            raise HouseError(f"two ingredients share the key '{key}'; give each a unique key")
        lookup[key] = ref
        lookup[ref.casefold()] = ref
        section = (ing.section or "").strip() or None
        food = foods.get(ing.food.strip().casefold()) if ing.food else None
        unit = units.get(ing.unit.strip().casefold()) if ing.unit else None
        out.append(
            {
                "referenceId": ref,
                "title": section if section and section != last_section else None,
                "quantity": ing.quantity,
                "unit": unit,
                "food": food,
                "note": (ing.note or "").strip(),
                "originalText": None,
                "display": "",
            }
        )
        if section:
            last_section = section
    return out, lookup


def build_steps(steps: list[StepIn], lookup: dict[str, str]) -> list[dict]:
    """Mealie step dicts. Mealie assigns step ids itself (new ones on every save)."""
    out: list[dict] = []
    for pos, st in enumerate(steps, start=1):
        if not st.text.strip():
            raise HouseError(f"step {pos} has no text")
        refs = []
        for u in st.uses:
            r = lookup.get(u.strip().casefold())
            if r is None:
                raise HouseError(f"step {pos} uses '{u}', which is not an ingredient key or ref")
            if r not in refs:
                refs.append(r)
        out.append(
            {
                "title": (st.title or "").strip(),
                "summary": "",
                "text": st.text.strip(),
                "ingredientReferences": [{"referenceId": r} for r in refs],
                "durationSeconds": st.timer.duration_seconds if st.timer else None,
            }
        )
    return out


def minutes_text(m: Optional[float]) -> Optional[str]:
    if m is None:
        return None
    m = int(round(m))
    if m < 60:
        return f"{m} min"
    h, r = divmod(m, 60)
    return f"{h} t {r} min" if r else f"{h} t"


# ---------------------------------------------------------------- house view of a recipe


def recipe_house(r: dict, link: Optional[str] = None) -> dict:
    """The recipe as the model should see it: refs, step ids, links, durations, timers."""
    steps = r.get("recipeInstructions") or []
    timers = timers_from_recipe(steps, r.get("extras"))
    waits = waits_from_recipe(steps, r.get("extras"))
    _, status = parse_cook_v1(r.get("extras"))
    problems = validate_cook_v1(steps, r.get("extras"))
    ings = []
    section = None
    for ing in r.get("recipeIngredient") or []:
        section = ing.get("title") or section
        ings.append(
            {
                "ref": ing.get("referenceId"),
                "section": section,
                "quantity": ing.get("quantity") or None,
                "unit": (ing.get("unit") or {}).get("name"),
                "food": (ing.get("food") or {}).get("name"),
                "note": ing.get("note") or None,
                "display": (ing.get("display") or "").strip(),
            }
        )
    out_steps = []
    for pos, (s, t, w) in enumerate(zip(steps, timers, waits), start=1):
        out_steps.append(
            {
                "pos": pos,
                "title": s.get("title") or None,
                "text": s.get("text"),
                "uses": [x.get("referenceId") for x in s.get("ingredientReferences") or []],
                "duration_seconds": s.get("durationSeconds"),
                "timer": {"label": t.label, "when_done": t.when_done} if t else None,
                "waits_for": w or None,
            }
        )
    return {
        "id": r.get("id"),
        "slug": r.get("slug"),
        "name": r.get("name"),
        "link": link,
        "description": r.get("description") or "",
        "servings": r.get("recipeServings"),
        "prep_time": r.get("prepTime"),
        "cook_time": r.get("performTime"),
        "total_time": r.get("totalTime"),
        "tags": [t.get("name") for t in r.get("tags") or []],
        "categories": [c.get("name") for c in r.get("recipeCategory") or []],
        "rating": r.get("rating"),
        "source_url": r.get("orgURL"),
        "ingredients": ings,
        "steps": out_steps,
        "notes": [{"title": n.get("title"), "text": n.get("text")} for n in r.get("notes") or []],
        "cook_v1": status if not problems else "broken: " + "; ".join(problems),
    }


# ---------------------------------------------------------------- meal plan hints

HINT_ORDER = ("after", "cookBy", "day", "save", "for")
_HINT_RE = re.compile(r"^hint:\s*(.*)$", re.IGNORECASE)


def format_hint(h: dict[str, Any]) -> str:
    parts = [f"{k}={h[k]}" for k in HINT_ORDER if h.get(k) not in (None, "")]
    return ("hint: " + " ".join(parts)) if parts else ""


def parse_hint(text: str | None) -> tuple[dict[str, str], str]:
    """Split plan entry text into (hint dict, rest of text)."""
    lines = (text or "").split("\n")
    m = _HINT_RE.match(lines[0].strip()) if lines else None
    if not m:
        return {}, (text or "")
    hint = {}
    for part in m.group(1).split():
        if "=" in part:
            k, v = part.split("=", 1)
            hint[k] = v
    return hint, "\n".join(lines[1:]).strip()


def entry_text(hint: dict[str, Any], note: Optional[str]) -> str:
    h = format_hint(hint)
    return "\n".join(x for x in (h, (note or "").strip()) if x)


def week_bounds(week_start: str) -> tuple[date, date]:
    d = date.fromisoformat(week_start)
    if d.weekday() != 0:
        raise HouseError(f"week_start {week_start} is a {d.strftime('%A')}; it must be a Monday")
    return d, d + timedelta(days=6)


class DishIn(BaseModel):
    """One dinner on the week's menu."""

    recipe: str = Field(description="Recipe slug (or id)")
    scale: float = Field(default=1.0, description="Recipe scale; 2 when cooking double for leftovers")
    cook_by: Optional[str] = Field(default=None, description="Last good day for perishables (YYYY-MM-DD)")
    day: Optional[str] = Field(default=None, description="Only if the user asked for a day (YYYY-MM-DD)")
    after: Optional[str] = Field(default=None, description="Slug of the dish in this week whose leftovers it uses")
    save_portions: Optional[int] = Field(default=None, description="Portions to put aside for a remake")
    save_for: Optional[str] = Field(default=None, description="Slug of the dish in this week that uses them")
    note: Optional[str] = Field(default=None, description="Free text under the hint line")

    @model_validator(mode="after")
    def _save_pair(self) -> "DishIn":
        if bool(self.save_portions) != bool(self.save_for):
            raise ValueError("save_portions and save_for go together")
        if self.scale <= 0:
            raise ValueError("scale must be above 0")
        return self


def check_dishes(dishes: list[DishIn], monday: date, sunday: date) -> list[str]:
    """Validate a week's dishes. Fills missing `after` on remakes. Returns notes for the model."""
    notes: list[str] = []
    slugs = [d.recipe for d in dishes]
    if len(set(slugs)) != len(slugs):
        raise HouseError("a recipe appears twice in the week")
    for d in dishes:
        for f in ("cook_by", "day"):
            v = getattr(d, f)
            if v:
                dv = date.fromisoformat(v)
                if not monday <= dv <= sunday:
                    raise HouseError(f"{d.recipe}: {f} {v} is outside the week {monday}..{sunday}")
        for f in ("after", "save_for"):
            v = getattr(d, f)
            if v and v not in slugs:
                raise HouseError(f"{d.recipe}: {f} '{v}' is not a dish in this week")
            if v == d.recipe:
                raise HouseError(f"{d.recipe}: {f} points at itself")
    by_slug = {d.recipe: d for d in dishes}
    for d in dishes:
        if d.save_for and not by_slug[d.save_for].after:
            by_slug[d.save_for].after = d.recipe
            notes.append(f"{d.save_for}: added after={d.recipe} to match the leftovers")
    return notes


# ---------------------------------------------------------------- shopping items

SOURCES_CLAUDE = ("plan", "staples", "hand")
PROTECTED_SOURCES = ("siri", "hand")
STATES = ("in_basket", "at_home", "bought", "substituted")


class ItemIn(BaseModel):
    """A new shopping list item."""

    food: Optional[str] = Field(default=None, description="Food name (Danish), for recipe and staple items")
    text: Optional[str] = Field(default=None, description="Free text, when there is no food, e.g. 'bleer str. 3'")
    quantity: Optional[float] = Field(default=None)
    unit: Optional[str] = Field(default=None)
    label: Optional[str] = Field(default=None, description="Shop section, e.g. 'Frugt og grønt', 'Baby'")
    source: str = Field(default="plan", description="plan, staples or hand")
    plan_b: Optional[str] = Field(
        default=None, description="Slug of the Plan B dish this item restocks. Once bought, that dish is Klar."
    )

    @model_validator(mode="after")
    def _ok(self) -> "ItemIn":
        if not (self.food or self.text):
            raise ValueError("an item needs a food or a text")
        if self.source not in SOURCES_CLAUDE:
            raise ValueError(f"source must be one of {SOURCES_CLAUDE}")
        return self


class ItemUpdate(BaseModel):
    """A change to an existing item. Never changes whether it is ticked."""

    id: str
    quantity: Optional[float] = None
    unit: Optional[str] = None
    label: Optional[str] = None
    state: Optional[str] = Field(default=None, description="in_basket, or 'none' to clear")

    @model_validator(mode="after")
    def _ok(self) -> "ItemUpdate":
        if self.state is not None and self.state not in ("in_basket", "none"):
            raise ValueError("Claude may only set state to in_basket or none")
        return self


def item_view(i: dict) -> dict:
    ex = i.get("extras") or {}
    return {
        "id": i.get("id"),
        "text": (i.get("display") or i.get("note") or "").strip(),
        "quantity": i.get("quantity"),
        "unit": (i.get("unit") or {}).get("name"),
        "food": (i.get("food") or {}).get("name"),
        "label": (i.get("label") or {}).get("name"),
        "checked": i.get("checked", False),
        "source": ex.get("source"),
        "state": ex.get("state"),
        "week": ex.get("week"),
        "top_up": ex.get("top_up") == "yes" or None,
        "plan_b": ex.get("planb"),
    }


# ---------------------------------------------------------------- week record

# One meal plan entry per shopping week: entryType "side", title "Uge", Monday to Sunday.
# First text line: "week: state=bestilt planlagt=<iso> tjekket=<iso> kurven=<iso> bestilt=<iso>",
# then Claude's summary for the week. A meal plan entry is visible in Mealie's own planner and
# the app already reads the meal plan, so both see the same record with no extra fetch.
WEEK_TITLE = "Uge"
WEEK_ENTRY_TYPE = "side"
WEEK_STATES = ("planlagt", "tjekket", "i_kurven", "bestilt", "leveret")
_STATE_STAMP = {"planlagt": "planlagt", "tjekket": "tjekket", "i_kurven": "kurven", "bestilt": "bestilt", "leveret": "leveret"}
_WEEK_RE = re.compile(r"^week:\s*(.*)$", re.IGNORECASE)


def parse_week_text(text: str | None) -> dict[str, Any]:
    """Split a week record's text into its state, the time each state was reached, and the summary."""
    lines = (text or "").split("\n")
    m = _WEEK_RE.match(lines[0].strip()) if lines and lines[0].strip() else None
    fields: dict[str, str] = {}
    if m:
        for part in m.group(1).split():
            if "=" in part:
                k, v = part.split("=", 1)
                fields[k] = v
        summary = "\n".join(lines[1:]).strip()
    else:
        summary = (text or "").strip()
    state = fields.pop("state", None)
    if state not in WEEK_STATES:
        state = None
    return {"state": state, "times": fields, "summary": summary}


def format_week_text(state: str | None, times: dict[str, str], summary: str) -> str:
    parts = [f"state={state}"] if state else []
    parts += [f"{k}={times[k]}" for k in ("planlagt", "tjekket", "kurven", "bestilt", "leveret") if times.get(k)]
    head = "week: " + " ".join(parts) if parts else ""
    return "\n".join(x for x in (head, summary.strip()) if x)


def advance_week(record: dict[str, Any], state: str, now_iso: str) -> dict[str, Any]:
    """Move the record to `state` and stamp the time. A later state is never undone by an earlier
    one (a re-plan after Bestilt stays Bestilt), except that Planlagt starts a fresh week when the
    week was never ordered."""
    if state not in WEEK_STATES:
        raise HouseError(f"state must be one of {WEEK_STATES}")
    cur = record.get("state")
    out = {"state": cur, "times": dict(record.get("times") or {}), "summary": record.get("summary") or ""}
    if cur is None or WEEK_STATES.index(state) >= WEEK_STATES.index(cur) or (state == "planlagt" and cur not in ("bestilt", "leveret")):
        out["state"] = state
    out["times"][_STATE_STAMP[state]] = now_iso
    return out
