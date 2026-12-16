"""End-to-end spike check against a real Mealie (slice 2 pass criteria).

Run inside the container:  python tests/e2e_salmon.py
Saves the salmon recipe (or reuses it), edits it, reads it back and reports whether
step ids, step links, durations and cook_v1 survived. Also exercises set_week, write_list,
log_cooked and set_food_prefs on a scratch week and a scratch list, and cleans those up.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

from mealie_mcp.house import House
from mealie_mcp.house_model import DishIn, IngredientIn, ItemIn, ItemUpdate, StepIn, Timer
from mealie_mcp.mealie import MealieClient

NAME = "Ovnbagt laks med grønne bønner og citronkartofler"

INGREDIENTS = [
    IngredientIn(key="kartofler", quantity=500, unit="g", food="kartoffel", note="små, halveret"),
    IngredientIn(key="olie", quantity=2, unit="spsk", food="olivenolie"),
    IngredientIn(key="laks", quantity=300, unit="g", food="laksefilet", note="med skind"),
    IngredientIn(key="citron", quantity=1, unit="stk", food="citron"),
    IngredientIn(key="bønner", quantity=200, unit="g", food="grønne bønner"),
    IngredientIn(key="salt", quantity=1, unit="tsk", food="salt"),
    IngredientIn(key="dild", quantity=0.5, unit="bundt", food="dild", section="Til servering"),
    IngredientIn(key="creme", quantity=1, unit="dl", food="creme fraiche 18%", section="Til servering"),
]

STEPS = [
    StepIn(text="Tænd ovnen på 200 °C varmluft.", uses=[]),
    StepIn(
        text="Vend kartoflerne i 1 spsk olie og salt, og bag dem 30 min.",
        uses=["kartofler", "olie", "salt"],
        timer=Timer(label="Kartofler", when_done="Sæt laksen ind ved siden af", minutes=30),
    ),
    StepIn(text="Læg laksen på en bageplade med skindet nedad. Pensl med resten af olien og riv citronskal over.",
           uses=["laks", "olie", "citron"]),
    StepIn(
        text="Bag laksen 12 min, til den lige er gennemstegt.",
        uses=["laks"],
        timer=Timer(label="Laks", when_done="Tag laksen ud og lad den hvile", minutes=12),
    ),
    StepIn(
        text="Kog bønnerne i letsaltet vand i 4 min.",
        uses=["bønner", "salt"],
        timer=Timer(label="Bønner", when_done="Hæld vandet fra og vend med citronsaft", minutes=4),
    ),
    StepIn(text="Rør creme fraiche med hakket dild, citronsaft og salt.", uses=["creme", "dild", "citron", "salt"]),
    StepIn(text="Server laks, kartofler og bønner med dildcreme.", uses=[]),
]


def ok(cond: bool, what: str) -> bool:
    print(("PASS " if cond else "FAIL ") + what)
    return cond


async def main() -> int:
    m = MealieClient(os.environ["MEALIE_URL"], os.environ["MEALIE_API_TOKEN"])
    h = House(m, os.environ.get("MEALIE_PUBLIC_URL"))
    good = True
    try:
        found = await m.get("/api/recipes", {"search": NAME, "perPage": 5})
        hit = [r for r in found.get("items", []) if r["name"] == NAME]
        if hit:
            saved = await h.update_recipe(hit[0]["slug"], ingredients=INGREDIENTS, steps=STEPS,
                                          servings=2, prep_minutes=10, cook_minutes=35, total_minutes=45,
                                          tags=["Hverdag"], categories=["Nordisk"])
            print("reused existing recipe", saved["slug"])
        else:
            saved = await h.save_recipe(
                name=NAME, ingredients=INGREDIENTS, steps=STEPS,
                description="Hverdagslaks på én plade, med citronkartofler og sprøde bønner.",
                servings=2, prep_minutes=10, cook_minutes=35, total_minutes=45, source_url=None,
                tags=["Hverdag"], categories=["Nordisk"], notes=[], allow_duplicate=False)
        print("saved:", saved["link"] or saved["slug"], "| check:", saved["check"])
        good &= ok(not saved["check"]["cook_v1_problems"], "cook_v1 valid after save")
        good &= ok(saved["cook_v1"] == "ok", "cook_v1 status ok")
        timers = [s for s in saved["steps"] if s["timer"]]
        good &= ok([t["duration_seconds"] for t in timers] == [1800, 720, 240], "durations 30/12/4 min")
        good &= ok(all(s["uses"] for s in saved["steps"][1:6]), "steps 2-6 link their ingredients")
        good &= ok(len(saved["steps"][4]["uses"]) == 2, "step 5 uses green beans and salt")

        refs_before = [i["ref"] for i in saved["ingredients"]]
        links_before = [s["uses"] for s in saved["steps"]]
        # Edit 1: description only (steps untouched)
        e1 = await h.update_recipe(saved["slug"], description=saved["description"].strip() + " ")
        good &= ok(e1["check"]["timers"] == 3 and not e1["check"]["cook_v1_problems"], "timers kept when steps are not touched")
        good &= ok([s["uses"] for s in e1["steps"]] == links_before, "step links kept when steps are not touched")
        # Edit 2: reword step 4 and change an amount, passing refs back
        steps2 = [StepIn(text=s["text"], title=s["title"], uses=s["uses"],
                         timer=Timer(label=s["timer"]["label"], when_done=s["timer"]["when_done"],
                                     seconds=s["duration_seconds"]) if s["timer"] else None)
                  for s in e1["steps"]]
        steps2[3].text = "Bag laksen 12 min ved 200 °C, til den lige er gennemstegt."
        ings2 = [IngredientIn(ref=i["ref"], key=i["ref"], quantity=i["quantity"], unit=i["unit"], food=i["food"],
                              note=i["note"], section=i["section"]) for i in e1["ingredients"]]
        ings2[2].quantity = 320
        e2 = await h.update_recipe(saved["slug"], ingredients=ings2, steps=steps2)
        good &= ok(e2["check"]["ingredient_refs_kept"] and [i["ref"] for i in e2["ingredients"]] == refs_before, "ingredient refs kept on edit")
        good &= ok([s["uses"] for s in e2["steps"]] == links_before, "step links kept on edit")
        good &= ok(e2["check"]["steps"] and not e2["check"]["cook_v1_problems"] and e2["cook_v1"] == "ok", "cook_v1 valid after edit")
        back = await h.house_view(await h.recipe(saved["slug"]))
        good &= ok(back["steps"][3]["timer"] == {"label": "Laks", "when_done": "Tag laksen ud og lad den hvile"}
                   and back["steps"][3]["text"].startswith("Bag laksen 12 min ved"), "salmon timer and edited text read back")
        good &= ok(back["ingredients"][2]["quantity"] == 320, "edited amount read back")
        print("cook_v1:", (await h.recipe(saved["slug"]))["extras"]["cook_v1"])

        # Week on a scratch Monday far ahead, then removed again.
        wk = await h.set_week("2027-03-01", [DishIn(recipe=saved["slug"], cook_by="2027-03-03")], replace=True)
        d = wk["dishes"][0]
        good &= ok(d["end_date"] == "2027-03-07" and d["hint"] == {"cookBy": "2027-03-03"}, "set_week writes week entry + hint")
        cooked = await h.log_cooked(saved["slug"], d["id"], None, None)
        good &= ok(bool(cooked.get("cooked_event_id")), "log_cooked adds a Lavet event")
        await m.delete(f"/api/recipes/timeline/events/{cooked['cooked_event_id']}")
        cleared = await h.set_week("2027-03-01", [], replace=True)
        good &= ok(cleared["removed_entry_ids"] == [d["id"]], "scratch week removed")

        # Shopping list rules on a scratch list.
        rep = await h.write_items("Test MCP", [ItemIn(food="laksefilet", quantity=300, unit="g", label="Fisk"),
                                               ItemIn(text="bleer str. 3", source="hand", label="Baby")], [], [], staples=False)
        items = {i["text"]: i for i in rep["items"]}
        good &= ok(rep["added"] == 2 and all(i["source"] for i in rep["items"]), "write_list adds with source and label")
        hand = next(i for i in rep["items"] if i["source"] == "hand")
        plan = next(i for i in rep["items"] if i["source"] == "plan")
        rep2 = await h.write_items("Test MCP", [], [ItemUpdate(id=plan["id"], state="in_basket", quantity=400)],
                                   [hand["id"]], staples=False)
        good &= ok(len(rep2["refused"]) == 1 and rep2["updated"] == 1, "hand item refused for removal; update ok")
        p2 = next(i for i in rep2["items"] if i["id"] == plan["id"])
        good &= ok(p2["state"] == "in_basket" and p2["quantity"] == 400 and not p2["checked"], "state set, never ticked")
        sl = await h.list_by_name("Test MCP", create=False)
        await m.delete(f"/api/households/shopping/lists/{sl['id']}")
        print("scratch list removed", items.keys())
    finally:
        await m.aclose()
    print("ALL PASS" if good else "SOME CHECKS FAILED")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
