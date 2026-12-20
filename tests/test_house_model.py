"""Unit tests for the house data model. Run: python -m pytest tests (or python tests/test_house_model.py)."""

import json
from datetime import date

from mealie_mcp.house_model import (
    DishIn, HouseError, IngredientIn, StepIn, Timer, build_cook_v1, build_ingredients, build_steps,
    check_dishes, entry_text, parse_hint, timers_from_recipe, validate_cook_v1, week_bounds,
)


def _salmon():
    ings = [IngredientIn(key="laks", quantity=300, unit="g", food="laksefilet"),
            IngredientIn(key="bønner", quantity=200, unit="g", food="grønne bønner"),
            IngredientIn(quantity=1, unit="tsk", food="salt")]
    steps = [StepIn(text="Tænd ovnen på 200°C."),
             StepIn(text="Læg laksen i et fad og bag 12 min.", uses=["laks"],
                    timer=Timer(label="Laks", when_done="Tag laksen ud og lad den hvile", minutes=12)),
             StepIn(text="Kog bønnerne 4 min i saltet vand.", uses=["bønner", "salt"],
                    timer=Timer(label="Bønner", when_done="Hæld vandet fra", minutes=4))]
    return ings, steps


def test_build_and_validate():
    ings, steps = _salmon()
    ip, lookup = build_ingredients(ings, {}, {})
    sp = build_steps(steps, lookup)
    assert sp[1]["durationSeconds"] == 720 and sp[0]["durationSeconds"] is None
    assert sp[2]["ingredientReferences"] == [{"referenceId": ip[1]["referenceId"]}, {"referenceId": ip[2]["referenceId"]}]
    cook = build_cook_v1(sp, [s.timer for s in steps])
    data = json.loads(cook)
    assert data["v"] == 1 and data["steps"]["2"] == {"sec": 720, "timer": {"label": "Laks", "whenDone": "Tag laksen ud og lad den hvile"}}
    assert validate_cook_v1(sp, {"cook_v1": cook}) == []
    # a timer step that lost its duration is caught
    sp[1]["durationSeconds"] = None
    assert any("durationSeconds" in p for p in validate_cook_v1(sp, {"cook_v1": cook}))
    # a position past the last step is caught
    assert any("not a step position" in p for p in validate_cook_v1(sp[:1], {"cook_v1": cook}))


def test_timers_read_back_by_pos_and_drop_when_moved():
    ings, steps = _salmon()
    ip, lookup = build_ingredients(ings, {}, {})
    sp = build_steps(steps, lookup)
    cook = build_cook_v1(sp, [s.timer for s in steps])
    renamed = [dict(s, id=f"new-{i}") for i, s in enumerate(sp)]  # Mealie re-ids every save
    t = timers_from_recipe(renamed, {"cook_v1": cook})
    assert t[0] is None and t[1].label == "Laks" and t[2].duration_seconds == 240
    # a step inserted in Mealie's UI shifts positions: timers drop instead of landing on the wrong step
    shifted = [sp[0], {"text": "ny", "durationSeconds": None}] + sp[1:]
    t2 = timers_from_recipe(shifted, {"cook_v1": cook})
    assert all(x is None for x in t2[:3])


def test_bad_inputs():
    ings, steps = _salmon()
    _, lookup = build_ingredients(ings, {}, {})
    for bad in ([StepIn(text="x", uses=["fløde"])], [StepIn(text="  ")]):
        try:
            build_steps(bad, lookup)
            raise AssertionError("should fail")
        except HouseError:
            pass
    assert validate_cook_v1([], {"cook_v1": "{not json"})[0].startswith("broken")


def test_week_and_hints():
    mon, sun = week_bounds("2026-12-21")
    assert sun == date(2026, 12, 27)
    try:
        week_bounds("2026-12-22"); raise AssertionError
    except HouseError:
        pass
    dishes = [DishIn(recipe="helstegt-kylling", scale=2, save_portions=2, save_for="kyllingewraps"),
              DishIn(recipe="kyllingewraps"), DishIn(recipe="laks", cook_by="2026-12-23")]
    notes = check_dishes(dishes, mon, sun)
    assert dishes[1].after == "helstegt-kylling" and notes
    txt = entry_text({"save": 2, "for": 815, "cookBy": None}, "Husk citron")
    assert txt == "hint: save=2 for=815\nHusk citron"
    assert parse_hint(txt) == ({"save": "2", "for": "815"}, "Husk citron")
    assert parse_hint("bare en note") == ({}, "bare en note")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn(); print("ok", name)


def test_week_record_round_trip():
    from mealie_mcp.house_model import advance_week, format_week_text, parse_week_text
    rec = parse_week_text(None)
    assert rec["state"] is None and rec["summary"] == ""
    rec = advance_week(rec, "planlagt", "2026-12-18T19:45:00Z")
    rec["summary"] = "Laks: enkel klassiker.\nChili: weekendret."
    text = format_week_text(rec["state"], rec["times"], rec["summary"])
    assert text.startswith("week: state=planlagt planlagt=2026-12-18T19:45:00Z\n")
    back = parse_week_text(text)
    assert back["state"] == "planlagt" and back["summary"].startswith("Laks")
    back = advance_week(back, "bestilt", "2026-12-19T11:00:00Z")
    again = advance_week(back, "planlagt", "2026-12-19T12:00:00Z")  # a re-plan after the order
    assert again["state"] == "bestilt" and again["times"]["planlagt"] == "2026-12-19T12:00:00Z"
    tj = advance_week(parse_week_text("week: state=i_kurven"), "tjekket", "x")
    assert tj["state"] == "i_kurven"  # an earlier state never undoes a later one
    assert parse_week_text("Bare en note")["summary"] == "Bare en note"


def test_waits_for_in_cook_v1():
    import json
    from mealie_mcp.house_model import Timer, build_cook_v1, waits_from_recipe, validate_cook_v1, HouseError
    steps = [{"durationSeconds": 600}, {"durationSeconds": None}, {"durationSeconds": None}]
    timers = [Timer(label="Laks", when_done="Tag den ud", minutes=10), None, None]
    raw = build_cook_v1(steps, timers, [[], [], [1]])
    data = json.loads(raw)
    assert data["steps"]["3"] == {"waitsFor": [1]}
    extras = {"cook_v1": raw}
    assert waits_from_recipe(steps, extras) == [[], [], [1]]
    assert validate_cook_v1(steps, extras) == []
    try:
        build_cook_v1(steps, timers, [[], [3], []])
    except HouseError:
        pass
    else:
        raise AssertionError("a step can't wait for a later or untimed step")


def test_delete_recipe_menu_check_any_weekday(tmp_path):
    import asyncio
    from datetime import date
    from mealie_mcp.house import House

    calls = []

    class FakeMealie:
        async def get(self, path, params=None):
            calls.append((path, params))
            if path.startswith("/api/recipes/timeline"):
                return {"items": []}
            if path == "/api/households/mealplans":
                assert date.fromisoformat(params["start_date"]).weekday() == 0
                return {"items": []}
            return {"id": "r1", "slug": "torsk", "name": "Torsk"}

        async def delete(self, path, params=None):
            calls.append(("DELETE", path))

    h = House(FakeMealie(), "https://example.test")
    out = asyncio.run(h.delete_recipe("torsk", "torsk", str(tmp_path)))
    assert out["deleted"] == "Torsk" and ("DELETE", "/api/recipes/torsk") in calls
    assert (tmp_path / "deleted-recipes").exists()
