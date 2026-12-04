"""Core planner: forecast, policy levels, order rounding, supplier cap."""
import csv
import datetime
import math
import statistics
from decimal import Decimal, InvalidOperation

FLAG_RULE = {"LOW_CONF": "FPL002", "OUTLIER_CLIPPED": "FPL003", "MOQ_DRIVEN": "FPL005",
             "PACK_ROUNDED": "FPL006", "STOCKOUT_RISK": "FPL009", "NO_CAP": "FPL012",
             "SEASON_ADJ": "FPL013", "PRICE_BREAK": "FPL014"}
STATUS_RULE = {"SKIPPED_NO_HISTORY": "FPL001", "NO_ORDER_NEEDED": "FPL004", "CAPPED": "FPL007",
               "DEFERRED_CAP": "FPL008", "ERROR": "FPL010", "NO_DEMAND": "FPL011"}
SALES_COLS = ["item", "week_start", "qty"]
ITEM_COLS = ["item", "supplier", "on_hand", "on_order", "lead_time_days", "target_days",
             "moq", "pack_multiple", "unit_cost"]
SUPPLIER_COLS = ["supplier", "weekly_cap_value"]
OPTIONAL_ITEM_COLS = ["lead_time_sd_days"]
DEFAULT_Z = 1.65
DEFAULT_BREAK_REACH = 0.10


class InputError(Exception):
    """Raised for bad input files. The CLI maps it to exit code 2."""


def ceil6(x):
    """Round away float noise, then take the ceiling."""
    return math.ceil(round(x, 6))


def read_csv(path, cols, optional=()):
    """Read rows. Optional columns that the file lacks read as None."""
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            missing = [c for c in cols if c not in (reader.fieldnames or [])]
            if missing:
                raise InputError(f"{path}: missing column(s): {', '.join(missing)}")
            rows = list(reader)
            for r in rows:
                for c in optional:
                    r.setdefault(c, None)
            return rows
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
    for r in read_csv(path, ITEM_COLS, OPTIONAL_ITEM_COLS):
        r = {k: (v or "").strip() for k, v in r.items() if k in ITEM_COLS + OPTIONAL_ITEM_COLS}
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


def z_from_service_level(p):
    """Convert a service level (0.5 < p < 1) to a z value."""
    if not 0.5 < p < 1:
        raise InputError("--service-level must be above 0.5 and below 1")
    return statistics.NormalDist().inv_cdf(p)


def load_seasonality(path):
    """Return {"default": {month: index}, "items": {item: {month: index}}}."""
    rows = read_csv(path, ["month", "index"], ["item"])
    has_item = bool(rows) and rows[0]["item"] is not None
    default, items = {}, {}
    for n, r in enumerate(rows, 2):
        try:
            month, idx = int((r["month"] or "").strip()), float((r["index"] or "").strip())
        except ValueError:
            raise InputError(f"{path} line {n}: bad month or index")
        if not 1 <= month <= 12 or not math.isfinite(idx) or idx <= 0:
            raise InputError(f"{path} line {n}: month must be 1 to 12 and index above 0")
        name = (r["item"] or "").strip() if has_item else "*"
        if not name:
            raise InputError(f"{path} line {n}: empty item (use * for the default)")
        table = default if name == "*" else items.setdefault(name, {})
        if month in table:
            raise InputError(f"{path} line {n}: duplicate month {month} for {name}")
        table[month] = idx
    if sorted(default) != list(range(1, 13)):
        raise InputError(f"{path}: the default rows must cover months 1 to 12")
    return {"default": default, "items": items}


def load_price_breaks(path):
    """Return {item: [(min_qty, unit_cost), ...]}. A bad row sets the item to None (FPL010)."""
    breaks = {}
    for n, r in enumerate(read_csv(path, ["item", "min_qty", "unit_cost"]), 2):
        name = (r["item"] or "").strip()
        if not name:
            raise InputError(f"{path} line {n}: empty item")
        try:
            row = (int((r["min_qty"] or "").strip()), Decimal((r["unit_cost"] or "").strip()))
            if row[0] <= 0 or row[1] < 0 or not row[1].is_finite():
                raise ValueError
        except (ValueError, InvalidOperation):
            breaks[name] = None
            continue
        if name in breaks and (breaks[name] is None or any(m == row[0] for m, _ in breaks[name])):
            breaks[name] = None
        elif name in breaks:
            breaks[name].append(row)
        else:
            breaks[name] = [row]
    return breaks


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


def levels(fc, lead, target, z, sd_l=0, hfun=None):
    """Daily rate, safety stock, reorder point and order-up-to level.

    sd_l is the lead time standard deviation in days. hfun(x) is the seasonal
    demand-day sum over x days. Without it, x days count as x.
    """
    d = fc["W"] / 7
    if sd_l:
        ss = ceil6(z * math.sqrt((lead / 7) * fc["sigma"] ** 2 + d ** 2 * sd_l ** 2))
    else:
        ss = ceil6(z * fc["sigma"] * math.sqrt(lead / 7))
    hl, ht = (lead, lead + target) if hfun is None else (hfun(lead), hfun(lead + target))
    return {"d": d, "SS": ss, "ROP": ceil6(d * hl + ss), "OUT": ceil6(d * ht + ss)}


def price_break(q, pack, base_cost, breaks, reach):
    """Return (qty, unit_cost) after the price break rules.

    The cost is the cost of the highest break the quantity reaches, or the base cost.
    A higher break wins when it is within reach and the total is not higher.
    """
    current = base_cost
    for min_qty, cost in sorted(breaks):
        if min_qty <= q:
            current = cost
    limit = Decimal(q) * (1 + Decimal(str(reach)))
    best = None
    for min_qty, cost in breaks:
        if min_qty > q:
            qb = -(-min_qty // pack) * pack
            total = qb * cost
            if qb <= limit and total <= q * current and (best is None or (total, qb) < best[:2]):
                best = (total, qb, cost)
    return (q, current) if best is None else (best[1], best[2])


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
    sd = (r.get("lead_time_sd_days") or "").strip()
    p["sd_l"] = 0.0
    if sd:
        try:
            p["sd_l"] = float(sd)
            if not math.isfinite(p["sd_l"]) or p["sd_l"] < 0:
                raise ValueError
        except ValueError:
            p["sd_l"] = 0.0
            problems.append("lead_time_sd_days must be a number >= 0")
    return p, problems


def _row(item, supplier, status, rationale, calc, cost=None, flags=()):
    return {"item": item, "supplier": supplier, "status": status, "qty": 0, "wanted_qty": 0,
            "unit_cost": cost, "value": Decimal(0), "flags": list(flags), "rules": [],
            "rationale": rationale, "calc": calc, "cover": None}


def season_table(seasonality, item):
    """Month -> index for one item. Item rows override the default rows."""
    return {**seasonality["default"], **seasonality["items"].get(item, {})}


def plan_item(r, weekly, suppliers, as_of, weeks, z, seasonality=None, price_breaks=None,
              break_reach=DEFAULT_BREAK_REACH):
    p, problems = parse_item(r, suppliers)
    sup = r["supplier"]
    if price_breaks is not None and r["item"] in price_breaks and price_breaks[r["item"]] is None:
        problems.append("bad price break row")
    if problems:
        return _row(r["item"], sup, "ERROR", "Bad data: " + "; ".join(problems) + ".",
                    {"problems": problems})
    series = history(weekly, as_of, weeks)
    ip = p["on_hand"] + p["on_order"]
    lead, cost = p["lead_time_days"], p["unit_cost"]
    calc = {"as_of": as_of.isoformat(), "window_end": window_end(as_of).isoformat(),
            "weeks": weeks, "z": z, "series": series, "IP": ip, "lead_time_days": lead,
            "target_days": p["target_days"], "moq": p["moq"], "pack_multiple": p["pack_multiple"]}
    use = series
    hfun = None
    if seasonality is not None:
        table = season_table(seasonality, r["item"])
        end = window_end(as_of)
        n = len(series)
        use = []
        for k, q in enumerate(series):
            idx = table[(end - datetime.timedelta(weeks=n - k)).month]
            use.append(q if idx == 1.0 else q / idx)

        def hfun(x):
            return sum(table[(as_of + datetime.timedelta(days=k)).month] for k in range(x))
    fc = forecast(use)
    if fc is None:
        flags = ["STOCKOUT_RISK"] if ip <= 0 else []
        text = f"No history: {len(series)} week(s) of data, need 4. No suggestion."
        if flags:
            text += " No stock and nothing on order: stockout risk."
        return _row(r["item"], sup, "SKIPPED_NO_HISTORY", text, calc, cost, flags)
    calc.update({"n": fc["n"], "clipped": fc["values"], "median": fc["median"], "mad": fc["mad"],
                 "clip_limit": fc["limit"], "W": fc["W"], "sigma": fc["sigma"]})
    if p["sd_l"] > 0:
        calc["sd_L"] = p["sd_l"]
    if fc["W"] == 0:
        return _row(r["item"], sup, "NO_DEMAND", "Forecast is 0. No order.", calc, cost)
    lv = levels(fc, lead, p["target_days"], z, p["sd_l"], hfun)
    calc.update(lv)
    flags = list(fc["flags"])
    if hfun is not None:
        calc["season"] = {"H_L": hfun(lead), "H_OUT": hfun(lead + p["target_days"])}
        horizon = (as_of + datetime.timedelta(days=k) for k in range(lead + p["target_days"]))
        if any(table[d.month] != 1.0 for d in horizon):
            flags.append("SEASON_ADJ")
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
    cover = (ip - lv["d"] * (lead if hfun is None else calc["season"]["H_L"])) / lv["d"]
    calc["cover_days"] = cover
    if round(cover, 6) < 0:
        flags.append("STOCKOUT_RISK")
    text = (f"Forecast {fc['W']:.1f}/week ({lv['d']:.2f}/day), lead {lead} d, SS {lv['SS']}, "
            f"IP {ip}, ROP {lv['ROP']}, OUT {lv['OUT']}, need {raw}, MOQ {p['moq']}, "
            f"pack {p['pack_multiple']}, order {q}.")
    if price_breaks and price_breaks.get(r["item"]):
        new_q, new_cost = price_break(q, p["pack_multiple"], cost, price_breaks[r["item"]],
                                      break_reach)
        if new_q != q:
            calc.update({"q_before_break": q, "q": new_q, "cost_before_break": str(cost),
                         "break_unit_cost": str(new_cost)})
            text += f" Price break: order {new_q} at {new_cost} (was {q} at {cost})."
            flags.append("PRICE_BREAK")
        elif new_cost != cost:
            text += f" Unit cost {new_cost} from the price break the quantity reaches."
        q, cost = new_q, new_cost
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


def plan_data(sales, items, suppliers, as_of, weeks=12, z=DEFAULT_Z, use_caps=True,
              seasonality=None, price_breaks=None, break_reach=DEFAULT_BREAK_REACH, z_text=None):
    if not 0 <= break_reach <= 1:
        raise InputError("--break-reach must be from 0 to 1")
    rows = [plan_item(r, sales.get(r["item"], {}), suppliers, as_of, weeks, z, seasonality,
                      price_breaks, break_reach) for r in items]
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
    result = {"as_of": as_of, "weeks": weeks, "z": z, "rows": rows, "suppliers": summary}
    if z_text is not None:
        result["z_text"] = z_text
    return result


def plan_files(sales_path, items_path, suppliers_path, as_of, weeks=12, z=DEFAULT_Z,
               seasonality=None, price_breaks=None, break_reach=DEFAULT_BREAK_REACH, z_text=None):
    """Load the files and plan. seasonality and price_breaks are file paths."""
    if weeks < 1:
        raise InputError("--weeks must be at least 1")
    return plan_data(load_sales(sales_path), load_items(items_path),
                     load_suppliers(suppliers_path), as_of, weeks, z,
                     seasonality=None if seasonality is None else load_seasonality(seasonality),
                     price_breaks=None if price_breaks is None else load_price_breaks(price_breaks),
                     break_reach=break_reach, z_text=z_text)


def exit_code(result):
    """1 when a stockout-risk item is deferred or skipped, else 0."""
    bad = ("DEFERRED_CAP", "SKIPPED_NO_HISTORY")
    return int(any("STOCKOUT_RISK" in x["flags"] and x["status"] in bad for x in result["rows"]))
