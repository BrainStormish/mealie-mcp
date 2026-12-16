"""Slice 2 pass check: a real Nemlig recipe saved in the house format through save_recipe.

Source: https://www.nemlig.com/maaltider/opskrift/orzo-pasta-med-porrer-bacon-98004441 (read 16 Dec 2026).
Mealie's own scraper can't read Nemlig (it is a JavaScript page), so the text was read in a browser
and normalised the way Claude does in the save step: 4 -> 2 portions for hungry adults
(100 g dry pasta per adult), Nemlig's ingredient names kept, step timers added.
"""

import asyncio
import os
import sys

from mealie_mcp.house import House
from mealie_mcp.house_model import IngredientIn, StepIn, Timer
from mealie_mcp.mealie import MealieClient

URL = "https://www.nemlig.com/maaltider/opskrift/orzo-pasta-med-porrer-bacon-98004441"
NAME = "Orzo med ærter og bacon"

ING = [
    IngredientIn(key="bacon", quantity=100, unit="g", food="bacon i tern"),
    IngredientIn(key="porre", quantity=1, unit="stk", food="porre"),
    IngredientIn(key="orzo", quantity=200, unit="g", food="orzo"),
    IngredientIn(key="bouillon", quantity=1, unit="stk", food="grøntsagsbouillonterning"),
    IngredientIn(key="vand", quantity=4, unit="dl", food="vand"),
    IngredientIn(key="fløde", quantity=0.5, unit="dl", food="piskefløde"),
    IngredientIn(key="citron", quantity=0.5, unit="stk", food="citron", note="saften"),
    IngredientIn(key="ærter", quantity=150, unit="g", food="ærter"),
    IngredientIn(key="parmesan", quantity=40, unit="g", food="parmesan"),
    IngredientIn(key="salt", food="salt"),
    IngredientIn(key="peber", food="peber"),
]
STEPS = [
    StepIn(text="Steg baconen gylden og sprød i en sauterpande ved middelvarme. Tag den op på køkkenrulle.", uses=["bacon"]),
    StepIn(text="Skyl porren og snit den i tynde ringe.", uses=["porre"]),
    StepIn(text="Steg porren blød og blank i fedtet på panden ved middelvarme i ca. 5 min.", uses=["porre"],
           timer=Timer(label="Porre", when_done="Tilsæt orzo og bouillon", minutes=5)),
    StepIn(text="Opløs bouillonterningen i vandet. Kom orzo på panden, hæld bouillonen ved og kog 8 min til al dente. Rør jævnligt.",
           uses=["orzo", "bouillon", "vand"],
           timer=Timer(label="Orzo", when_done="Tilsæt fløde, citron, ærter og parmesan", minutes=8)),
    StepIn(text="Mens pastaen koger: pil ærterne hvis de er friske, og riv parmesanen groft.", uses=["ærter", "parmesan"]),
    StepIn(text="Rør fløde, citronsaft, ærter og 2/3 af parmesanen i, til retten er cremet. Smag til med salt og peber.",
           uses=["fløde", "citron", "ærter", "parmesan", "salt", "peber"]),
    StepIn(text="Server med baconen og resten af parmesanen på toppen.", uses=["bacon", "parmesan"]),
]


async def main() -> int:
    m = MealieClient(os.environ["MEALIE_URL"], os.environ["MEALIE_API_TOKEN"])
    h = House(m, os.environ.get("MEALIE_PUBLIC_URL"))
    try:
        found = await m.get("/api/recipes", {"search": NAME, "perPage": 5})
        hit = [r for r in found.get("items", []) if r["name"] == NAME]
        kw = dict(description="Hurtig 'snyde-risotto' med orzo kogt i bouillon, sprød bacon, ærter og citron.",
                  servings=2, prep_minutes=5, cook_minutes=15, total_minutes=20, source_url=URL,
                  tags=["Hverdag"], categories=["Italiensk"])
        if hit:
            r = await h.update_recipe(hit[0]["slug"], ingredients=ING, steps=STEPS, **kw)
        else:
            r = await h.save_recipe(name=NAME, ingredients=ING, steps=STEPS, notes=[], allow_duplicate=False, **kw)
    finally:
        await m.aclose()
    print(r["link"], r["check"], "cook_v1:", r["cook_v1"])
    for i in r["ingredients"]:
        print("  ", i["quantity"], i["unit"], i["food"], i["note"] or "")
    for s in r["steps"]:
        print("  ", s["pos"], len(s["uses"]), s["duration_seconds"], s["timer"])
    good = (r["cook_v1"] == "ok" and r["check"]["timers"] == 2 and r["check"]["steps"]
            and all(i["food"] for i in r["ingredients"]) and r["source_url"] == URL)
    print("PASS Nemlig recipe saved in house format" if good else "FAIL")
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
