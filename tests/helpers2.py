"""Shared helpers for the round tests. They reuse the helpers of the base tests."""
import os

from po_planner import planner as P
from tests.test_planner import AS_OF, LAST, cli, item, plan_args, weekly, write_files  # noqa: F401


def plan(series=None, caps=None, items=None, **kw):
    """Plan X-1 (and any extra items) with demand `series`. kw go to plan_data."""
    series = [70] * 12 if series is None else series
    items = items or [item()]
    sales = {i["item"]: weekly(series) for i in items}
    return P.plan_data(sales, items, {"SUP-A": caps}, AS_OF, **kw)["rows"]


def flat_seasonality(**months):
    """Seasonality dict with every index 1.0. months: m4=1.5 sets month 4."""
    table = {m: 1.0 for m in range(1, 13)}
    table.update({int(k[1:]): v for k, v in months.items()})
    return {"default": table, "items": {}}


def seasonality_text(rows, header="month,index"):
    return header + "\n" + "".join(",".join(str(c) for c in r) + "\n" for r in rows)


def write_text(d, name, text):
    path = os.path.join(d, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path
