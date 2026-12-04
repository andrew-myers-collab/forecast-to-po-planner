"""Synthetic data generator with planted cases. All data is fake."""
import csv
import datetime
import json
import math
import os
import random
from decimal import Decimal

from . import planner as P

LAST_WEEK = datetime.date(2026, 3, 23)  # last complete week before 2026-03-30
AS_OF = datetime.date(2026, 3, 30)
WEEKS = 26

# item number offset -> role. Everything else is "ordinary".
ROLES = {}
for _names, _roles in (((0, 3), "spike"), ((3, 6), "nohist"), ((6, 9), "lowconf"),
                       ((9, 15), "stock"), ((15, 17), "nodemand"), ((17, 21), "moq"),
                       ((21, 27), "pack"), ((27, 29), "stockout"), ((29, 30), "badpack"),
                       ((30, 31), "badstock")):
    for _i in range(*_names):
        ROLES[_i] = _roles
SUPPLIER_OVERRIDE = {17: "SUP-B", 27: "SUP-B", 28: "SUP-A", 30: "SUP-C", 29: "SUP-C"}
# Extra items written only with extended=True.
EXTENDED_ITEMS = {"lead_time_sd": "DEMO-3001", "seasonality": "DEMO-3002", "price_break": "DEMO-3003"}
ORDER_ROLES = {"ordinary", "spike", "lowconf", "moq", "pack", "stockout"}


def _write(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(header)
        w.writerows(rows)


def _extended(items, sales, planted, weeks):
    """Add the extra items. They sit on SUP-A, so the old items keep their results."""
    base = {"supplier": "SUP-A", "on_order": 0, "lead_time_days": 14, "target_days": 30}
    names = EXTENDED_ITEMS
    specs = [(names["lead_time_sd"], [60, 80] * 13, 150, 1, 1, Decimal("5.00"), 3),
             (names["seasonality"], [70] * 26, 100, 400, 48, Decimal("10.00"), ""),
             (names["price_break"], [70] * 26, 100, 400, 48, Decimal("10.00"), "")]
    for name, qtys, on_hand, moq, pack, cost, sd in specs:
        sales[name] = dict(zip(weeks, qtys))
        items.append({**base, "item": name, "on_hand": on_hand, "moq": moq,
                      "pack_multiple": pack, "unit_cost": cost, "lead_time_sd_days": sd})
    planted.update({"LEAD_TIME_SD": [names["lead_time_sd"]], "FPL013": [names["seasonality"]],
                    "FPL014": [names["price_break"]]})


def build(seed=5, extended=False):
    """Build sales, items, suppliers and planted data in memory."""
    rng = random.Random(seed)
    sales, items, planted = {}, [], {}
    weeks = [LAST_WEEK - datetime.timedelta(weeks=WEEKS - 1 - k) for k in range(WEEKS)]
    for i in range(40):
        item, role = f"DEMO-{2001 + i}", ROLES.get(i, "ordinary")
        sup = SUPPLIER_OVERRIDE.get(i, ("SUP-A", "SUP-B", "SUP-C")[i % 3])
        base = rng.randint(18, 22) if role == "moq" else rng.randint(20, 200)
        qtys = [max(0, round(base * (1 + rng.uniform(-0.25, 0.25)))) for _ in weeks]
        if role == "spike":
            qtys[rng.randint(14, 24)] *= 10
        if role == "nodemand":
            qtys = [0] * WEEKS
        keep = {"nohist": 2, "lowconf": 5}.get(role, WEEKS)
        sales[item] = dict(zip(weeks[-keep:], qtys[-keep:]))
        lead = 21 if role == "stockout" else (14 if role == "moq" else rng.choice([7, 14, 21]))
        target = 30 if role == "moq" else rng.choice([21, 30, 45])
        cost = Decimal(rng.randint(500, 1500) if role == "moq" else rng.randint(150, 2000)) / 100
        moq, pack = (500, 1) if role == "moq" else (1, 1)
        if role == "pack":
            pack = rng.choice([12, 24])
        fc = P.forecast(P.history(sales[item], AS_OF))
        lv = P.levels(fc, lead, target, 1.65) if fc else None
        if role == "nohist":
            on_hand = 0 if i == 3 else 50
        elif role == "nodemand":
            on_hand = 40
        elif role == "stock":
            on_hand = math.ceil(10 * fc["W"])
        elif role == "stockout":
            on_hand = 0
        elif role == "badstock":
            on_hand = -5
        elif role == "pack":
            on_hand = next(x for x in range(math.ceil(lv["d"] * lead), lv["ROP"] + 1)
                           if (lv["OUT"] - x) % pack)
        else:
            on_hand = math.ceil(lv["d"] * lead) + lv["SS"] // 2
        if role == "badpack":
            pack = 0
        items.append({"item": item, "supplier": sup, "on_hand": on_hand, "on_order": 0,
                      "lead_time_days": lead, "target_days": target, "moq": moq,
                      "pack_multiple": pack, "unit_cost": cost})
        planted.setdefault(role, []).append(item)
    # Caps: plan with caps off, then size each cap from the uncapped total.
    suppliers = {"SUP-A": None, "SUP-B": None, "SUP-C": None}
    as_text = [{k: str(v) for k, v in r.items()} for r in items]
    total = P.plan_data(sales, as_text, suppliers, AS_OF)["suppliers"]
    suppliers["SUP-A"] = total["SUP-A"]["uncapped_value"] * 3
    suppliers["SUP-B"] = Decimal(int(total["SUP-B"]["uncapped_value"] // 2))
    ids = lambda role: planted.get(role, [])  # noqa: E731
    order_items = [r["item"] for r, i in zip(items, range(40)) if ROLES.get(i, "ordinary") in ORDER_ROLES]
    by_sup = {r["item"]: r["supplier"] for r in items}
    planted_out = {
        "FPL001": ids("nohist"), "FPL002": ids("lowconf"), "FPL003": ids("spike"),
        "FPL004": ids("stock"), "FPL005": ids("moq"), "FPL006": ids("pack"),
        "FPL009": ids("stockout"), "FPL009_skipped": ids("nohist")[:1],
        "FPL010": ids("badpack") + ids("badstock"), "FPL011": ids("nodemand"),
        "FPL012": [x for x in order_items if by_sup[x] == "SUP-C"],
    }
    if extended:
        _extended(items, sales, planted_out, weeks)
    return sales, items, suppliers, planted_out, weeks


def generate(out_dir, seed=5, extended=False):
    """Write the sample files. extended=True adds the round 1 files and items."""
    sales, items, suppliers, planted, _ = build(seed, extended)
    cols = P.ITEM_COLS + (P.OPTIONAL_ITEM_COLS if extended else [])
    os.makedirs(out_dir, exist_ok=True)
    _write(os.path.join(out_dir, "sales.csv"), ["item", "week_start", "qty"],
           [(it, w.isoformat(), q) for it, ws in sales.items() for w, q in sorted(ws.items())])
    _write(os.path.join(out_dir, "items.csv"), cols, [[r.get(c, "") for c in cols] for r in items])
    if extended:
        # One April override for the seasonality item. All other months stay 1.0.
        rows = [("*", m, "1.0") for m in range(1, 13)]
        _write(os.path.join(out_dir, "seasonality.csv"), ["item", "month", "index"],
               rows + [(EXTENDED_ITEMS["seasonality"], 4, "1.5")])
        _write(os.path.join(out_dir, "price_breaks.csv"), ["item", "min_qty", "unit_cost"],
               [(EXTENDED_ITEMS["price_break"], 450, "9.00")])
    _write(os.path.join(out_dir, "suppliers.csv"), P.SUPPLIER_COLS,
           [(s, "" if c is None else c) for s, c in suppliers.items()])
    with open(os.path.join(out_dir, "planted.json"), "w", encoding="utf-8") as f:
        json.dump(planted, f, indent=2)
        f.write("\n")
