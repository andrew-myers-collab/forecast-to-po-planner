"""Core planner: forecast, policy levels, order rounding, supplier cap."""
import csv
import datetime
import math
import statistics
from decimal import Decimal, InvalidOperation

FLAG_RULE = {"LOW_CONF": "FPL002", "OUTLIER_CLIPPED": "FPL003", "MOQ_DRIVEN": "FPL005",
             "PACK_ROUNDED": "FPL006", "STOCKOUT_RISK": "FPL009", "NO_CAP": "FPL012"}
STATUS_RULE = {"SKIPPED_NO_HISTORY": "FPL001", "NO_ORDER_NEEDED": "FPL004", "CAPPED": "FPL007",
               "DEFERRED_CAP": "FPL008", "ERROR": "FPL010", "NO_DEMAND": "FPL011"}
SALES_COLS = ["item", "week_start", "qty"]
ITEM_COLS = ["item", "supplier", "on_hand", "on_order", "lead_time_days", "target_days",
             "moq", "pack_multiple", "unit_cost"]
SUPPLIER_COLS = ["supplier", "weekly_cap_value"]


class InputError(Exception):
    """Raised for bad input files. The CLI maps it to exit code 2."""


def ceil6(x):
    """Round away float noise, then take the ceiling."""
    return math.ceil(round(x, 6))


def read_csv(path, cols):
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            missing = [c for c in cols if c not in (reader.fieldnames or [])]
            if missing:
                raise InputError(f"{path}: missing column(s): {', '.join(missing)}")
            return list(reader)
    except OSError as e:
        raise InputError(str(e))


def load_sales(path):
    sales = {}
    for n, r in enumerate(read_csv(path, SALES_COLS), 2):
        try:
            week = datetime.date.fromisoformat(r["week_start"].strip())
            qty = int(r["qty"])
        except (ValueError, AttributeError):
            raise InputError(f"{path} line {n}: bad week_start or qty")
        if week.weekday() != 0 or qty < 0:
            raise InputError(f"{path} line {n}: week_start must be a Monday and qty >= 0")
        weeks = sales.setdefault(r["item"].strip(), {})
        if week in weeks:
            raise InputError(f"{path} line {n}: duplicate item and week")
        weeks[week] = qty
    return sales


def load_items(path):
    items, seen = [], set()
    for r in read_csv(path, ITEM_COLS):
        r = {k: (v or "").strip() for k, v in r.items() if k in ITEM_COLS}
        if r["item"] in seen:
            raise InputError(f"{path}: duplicate item {r['item']}")
        seen.add(r["item"])
        items.append(r)
    return items


def load_suppliers(path):
    sup = {}
    for r in read_csv(path, SUPPLIER_COLS):
        name, cap = r["supplier"].strip(), (r["weekly_cap_value"] or "").strip()
        try:
            value = Decimal(cap) if cap else None
        except InvalidOperation:
            raise InputError(f"{path}: bad cap for {name}")
        if name in sup or (value is not None and (value < 0 or not value.is_finite())):
            raise InputError(f"{path}: duplicate supplier or negative cap for {name}")
        sup[name] = value
    return sup


def window_end(as_of):
    """Monday on or before as_of. The window ends before this day."""
    return as_of - datetime.timedelta(days=as_of.weekday())


def history(weekly, as_of, weeks=12):
    """Weekly quantities from the first recorded week to the window end, oldest first."""
    end = window_end(as_of)
    start = end - datetime.timedelta(weeks=weeks)
    inside = {w: q for w, q in weekly.items() if start <= w < end}
    if not inside:
        return []
    first = min(inside)
    n = (end - first).days // 7
    return [inside.get(first + datetime.timedelta(weeks=k), 0) for k in range(n)]


def forecast(series):
    """Return forecast data for a weekly series, or None when n < 4 (FPL001)."""
    n = len(series)
    if n < 4:
        return None
    flags, med, mad, limit = [], None, None, None
    vals = [float(q) for q in series]
    if n < 8:
        flags.append("LOW_CONF")
        w = sum(vals) / n
    else:
        med = statistics.median(series)
        mad = statistics.median([abs(q - med) for q in series])
        if mad > 0:
            limit = med + 3 * 1.4826 * mad
            vals = [min(float(q), limit) for q in series]
            if any(v != q for v, q in zip(vals, series)):
                flags.append("OUTLIER_CLIPPED")
        w = sum(i * v for i, v in enumerate(vals, 1)) / sum(range(1, n + 1))
    sigma = statistics.stdev(vals) if n > 1 else 0.0
    return {"n": n, "values": vals, "flags": flags, "W": w, "sigma": sigma,
            "median": med, "mad": mad, "limit": limit}


def levels(fc, lead, target, z):
    """Daily rate, safety stock, reorder point and order-up-to level."""
    d = fc["W"] / 7
    ss = ceil6(z * fc["sigma"] * math.sqrt(lead / 7))
    return {"d": d, "SS": ss, "ROP": ceil6(d * lead + ss), "OUT": ceil6(d * (lead + target) + ss)}


def order_qty(raw, moq, pack):
    """Apply MOQ first, then round up to the pack multiple."""
    q1 = max(raw, moq)
    return q1, -(-q1 // pack) * pack


def parse_item(r, suppliers):
    """Return (parsed dict, problems list)."""
    problems = []
    p = {"item": r["item"], "supplier": r["supplier"]}
    try:
        for k in ("on_hand", "on_order", "lead_time_days", "target_days", "moq", "pack_multiple"):
            p[k] = int(r[k])
        p["unit_cost"] = Decimal(r["unit_cost"])
        if not p["unit_cost"].is_finite():
            raise InvalidOperation
    except (ValueError, InvalidOperation):
        return p, ["unreadable number"]
    if p["pack_multiple"] <= 0:
        problems.append("pack_multiple <= 0")
    if p["moq"] < 0:
        problems.append("moq < 0")
    for k in ("on_hand", "on_order", "lead_time_days", "target_days"):
        if p[k] < 0:
            problems.append(f"{k} < 0")
    if p["unit_cost"] < 0:
        problems.append("unit_cost < 0")
    if r["supplier"] not in suppliers:
        problems.append("unknown supplier")
    return p, problems


def _row(item, supplier, status, rationale, calc, cost=None, flags=()):
    return {"item": item, "supplier": supplier, "status": status, "qty": 0, "wanted_qty": 0,
            "unit_cost": cost, "value": Decimal(0), "flags": list(flags), "rules": [],
            "rationale": rationale, "calc": calc, "cover": None}


def plan_item(r, weekly, suppliers, as_of, weeks, z):
    p, problems = parse_item(r, suppliers)
    sup = r["supplier"]
    if problems:
        return _row(r["item"], sup, "ERROR", "Bad data: " + "; ".join(problems) + ".",
                    {"problems": problems})
    series = history(weekly, as_of, weeks)
    ip = p["on_hand"] + p["on_order"]
    lead, cost = p["lead_time_days"], p["unit_cost"]
    calc = {"as_of": as_of.isoformat(), "window_end": window_end(as_of).isoformat(),
            "weeks": weeks, "z": z, "series": series, "IP": ip, "lead_time_days": lead,
            "target_days": p["target_days"], "moq": p["moq"], "pack_multiple": p["pack_multiple"]}
    fc = forecast(series)
    if fc is None:
        flags = ["STOCKOUT_RISK"] if ip <= 0 else []
        text = f"No history: {len(series)} week(s) of data, need 4. No suggestion."
        if flags:
            text += " No stock and nothing on order: stockout risk."
        return _row(r["item"], sup, "SKIPPED_NO_HISTORY", text, calc, cost, flags)
    calc.update({"n": fc["n"], "clipped": fc["values"], "median": fc["median"], "mad": fc["mad"],
                 "clip_limit": fc["limit"], "W": fc["W"], "sigma": fc["sigma"]})
    if fc["W"] == 0:
        return _row(r["item"], sup, "NO_DEMAND", "Forecast is 0. No order.", calc, cost)
    lv = levels(fc, lead, p["target_days"], z)
    calc.update(lv)
    flags = list(fc["flags"])
    if ip > lv["ROP"]:
        text = f"Stock {ip} is above the reorder point {lv['ROP']}. No order."
        return _row(r["item"], sup, "NO_ORDER_NEEDED", text, calc, cost, flags)
    raw = lv["OUT"] - ip
    q1, q = order_qty(raw, p["moq"], p["pack_multiple"])
    calc.update({"raw": raw, "q1": q1, "q": q})
    if q > 2 * raw:
        flags.append("MOQ_DRIVEN")
    if q != q1:
        flags.append("PACK_ROUNDED")
    cover = (ip - lv["d"] * lead) / lv["d"]
    calc["cover_days"] = cover
    if round(cover, 6) < 0:
        flags.append("STOCKOUT_RISK")
    text = (f"Forecast {fc['W']:.1f}/week ({lv['d']:.2f}/day), lead {lead} d, SS {lv['SS']}, "
            f"IP {ip}, ROP {lv['ROP']}, OUT {lv['OUT']}, need {raw}, MOQ {p['moq']}, "
            f"pack {p['pack_multiple']}, order {q}.")
    row = _row(r["item"], sup, "ORDER", text, calc, cost, flags)
    row["qty"] = row["wanted_qty"] = q
    row["value"] = q * cost
    row["cover"] = cover
    return row


def allocate_cap(rows, cap):
    """Trim the ORDER rows of one supplier to the cap. Returns the allocated value."""
    remaining = cap
    for row in sorted(rows, key=lambda x: (x["cover"], x["item"])):
        cost, pack, moq = row["unit_cost"], row["calc"]["pack_multiple"], row["calc"]["moq"]
        wanted = row["wanted_qty"]
        step = {"cap_remaining_before": str(remaining), "value": str(row["value"])}
        if row["value"] <= remaining:
            step["result"] = "fits"
        else:
            q_aff = int(remaining // cost) // pack * pack
            if q_aff >= moq and q_aff > 0:
                row["status"], row["qty"] = "CAPPED", q_aff
                row["value"] = q_aff * cost
                step["result"] = f"capped to {q_aff}, shortfall {wanted - q_aff}"
                row["rationale"] += f" Capped to {q_aff} (shortfall {wanted - q_aff})."
            else:
                row["status"], row["qty"], row["value"] = "DEFERRED_CAP", 0, Decimal(0)
                step["result"] = "deferred"
                row["rationale"] += f" Deferred: cap left {remaining} cannot buy the MOQ and pack."
        remaining -= row["value"]
        row["calc"]["cap_step"] = step
    return cap - remaining


def plan_data(sales, items, suppliers, as_of, weeks=12, z=1.65, use_caps=True):
    rows = [plan_item(r, sales.get(r["item"], {}), suppliers, as_of, weeks, z) for r in items]
    summary = {}
    for name, cap in suppliers.items():
        cap = cap if use_caps else None
        mine = [x for x in rows if x["supplier"] == name and x["status"] == "ORDER"]
        uncapped = sum((x["value"] for x in mine), Decimal(0))
        if cap is None:
            for x in mine:
                x["flags"].append("NO_CAP")
            allocated = uncapped
        else:
            allocated = allocate_cap(mine, cap)
        summary[name] = {"cap": cap, "uncapped_value": uncapped, "allocated_value": allocated}
    for x in rows:
        x["rules"] = sorted({FLAG_RULE[f] for f in x["flags"]} | ({STATUS_RULE[x["status"]]}
                            if x["status"] in STATUS_RULE else set()))
    rows.sort(key=lambda x: (x["supplier"], x["item"]))
    return {"as_of": as_of, "weeks": weeks, "z": z, "rows": rows, "suppliers": summary}


def plan_files(sales_path, items_path, suppliers_path, as_of, weeks=12, z=1.65):
    if weeks < 1:
        raise InputError("--weeks must be at least 1")
    return plan_data(load_sales(sales_path), load_items(items_path),
                     load_suppliers(suppliers_path), as_of, weeks, z)


def exit_code(result):
    """1 when a stockout-risk item is deferred or skipped, else 0."""
    bad = ("DEFERRED_CAP", "SKIPPED_NO_HISTORY")
    return int(any("STOCKOUT_RISK" in x["flags"] and x["status"] in bad for x in result["rows"]))
