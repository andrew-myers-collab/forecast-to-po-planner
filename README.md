# forecast-to-po-planner

[![ci](https://github.com/andrew-myers-collab/forecast-to-po-planner/actions/workflows/ci.yml/badge.svg)](https://github.com/andrew-myers-collab/forecast-to-po-planner/actions/workflows/ci.yml)

Buyers turn sales history into purchase orders by hand and often forget the minimum order quantity (MOQ), the pack multiple, and the weekly spend limit of each supplier. This tool forecasts weekly demand per item, applies a days-on-hand target, rounds with MOQ and pack rules, and trims the result to a weekly cap per supplier. Each row says why it was ordered, capped, deferred, or skipped.

## Quick start

Python 3.12 or newer, standard library only.

```
python -m po_planner demo
python -m unittest discover -s tests -t .
```

The demo writes synthetic data and results to `demo_out/`. It exits with code 1 on purpose (see Rule table, FPL009).

Commands:

```
python -m po_planner generate-sample --out DIR [--seed 5]
python -m po_planner plan --sales F --items F --suppliers F --as-of YYYY-MM-DD
                          [--weeks 12] [--z 1.65] [--out DIR] [--format csv|json|both]
python -m po_planner explain --out DIR --item ID
python -m po_planner demo
```

Exit codes: 0 ok. 1 at least one stockout-risk item is deferred or skipped. 2 input error.

Input files:

- `sales.csv`: `item,week_start,qty` (Monday dates, `qty >= 0`)
- `items.csv`: `item,supplier,on_hand,on_order,lead_time_days,target_days,moq,pack_multiple,unit_cost`
- `suppliers.csv`: `supplier,weekly_cap_value` (empty = no cap)

Output files in `--out`: `po_suggestions.csv`, `po_suggestions.json`, `deferred.csv`, `summary.txt`. `explain` reads `po_suggestions.json`.

## Sample output

Real output of `python -m po_planner demo` (shortened):

```
As-of 2026-03-30  history 2026-01-05 to 2026-03-29 (12 weeks)  z=1.65
Supplier SUP-B  cap 40376  uncapped 80752.68  allocated 40375.41
  DEMO-2008  qty 145  value 1432.60  ORDER  LOW_CONF
  DEMO-2020  qty 500  value 5855.00  ORDER  MOQ_DRIVEN
  DEMO-2028  qty 687  value 7927.98  ORDER  STOCKOUT_RISK
  DEMO-2035  qty 2  value 12.06  CAPPED  -
  DEMO-2038  qty 345  value 6848.25  CAPPED  -
Status counts:
  CAPPED: 2
  DEFERRED_CAP: 3
  ERROR: 2
  NO_DEMAND: 2
  NO_ORDER_NEEDED: 6
  ORDER: 22
  SKIPPED_NO_HISTORY: 3
Deferred items: DEMO-2002, DEMO-2018, DEMO-2032
First stockout risk DEMO-2004: No history: 2 week(s) of data, need 4. No suggestion. No stock and nothing on order: stockout risk.
```

## Formulas

History window: the `--weeks` complete weeks that end before the Monday on or before `--as-of`. A missing week after the first recorded week counts as 0. `n` is the number of weeks from the first recorded week to the window end.

- Forecast: `W = sum(i * q_i) / sum(i)`, i = 1..n, newest week heaviest, on clipped values. For `4 <= n < 8` the plain mean is used.
- Outlier clip (n >= 8): `med` is the median, `mad` the median of `|q - med|`. If `mad > 0`, cap each week at `med + 3 * 1.4826 * mad`.
- Daily rate `d = W / 7`. `sigma` is the sample standard deviation (n-1) of the clipped weeks.
- Safety stock: `SS = ceil(z * sigma * sqrt(L / 7))`.
- Inventory position `IP = on_hand + on_order`. Reorder point `ROP = ceil(d * L + SS)`. Order-up-to `OUT = ceil(d * (L + target_days) + SS)`.
- Order: if `IP > ROP`, no order. Else `raw = OUT - IP`, `q1 = max(raw, moq)`, `q = ceil(q1 / pack) * pack`. MOQ first, then pack, so `q >= moq`.
- Rounding: every ceil is `math.ceil(round(x, 6))`. Demand uses float. Money uses `Decimal`.
- Cap: per supplier, sort order lines by `cover = (IP - d * L) / d` (lowest first), then item id. If `q * unit_cost <= remaining`, keep it. Else buy `floor(remaining / unit_cost / pack) * pack`. If that is at least `moq` and above 0, the line is CAPPED. Otherwise it is DEFERRED_CAP. A later cheaper line can still fit.

## Rule table

| Rule | Condition | Result |
|---|---|---|
| FPL001 | `n < 4` or no sales rows | SKIPPED_NO_HISTORY |
| FPL002 | `4 <= n < 8` | plan with mean, flag LOW_CONF |
| FPL003 | `n >= 8`, `mad > 0`, a week above the clip limit | flag OUTLIER_CLIPPED |
| FPL004 | `IP > ROP` | NO_ORDER_NEEDED |
| FPL005 | `q > 2 * raw` | flag MOQ_DRIVEN |
| FPL006 | `q != q1` | flag PACK_ROUNDED |
| FPL007 | cap allows a partial quantity of at least `moq` | CAPPED |
| FPL008 | cap allows less than `moq` or 0 | DEFERRED_CAP |
| FPL009 | `cover < 0` (stock ends before delivery) | flag STOCKOUT_RISK |
| FPL010 | pack <= 0, moq < 0, negative stock or cost, unknown supplier, unreadable number | ERROR (other items run) |
| FPL011 | `W == 0` | NO_DEMAND |
| FPL012 | supplier cap is empty | flag NO_CAP |

## Worked example

12 weeks of 70, so `sigma = 0`. `L = 14`, target 30, `on_hand = 100`, `moq = 400`, pack 48.
`W = 70`, `d = 10`, `SS = 0`, `ROP = 140`, `OUT = 440`. `IP = 100 <= 140`, so `raw = 340`, `q1 = 400`, `q = ceil(400/48) * 48 = 432`.
With `sigma = 10`: `SS = ceil(1.65 * 10 * sqrt(2)) = 24`.

## Design notes

- One module for the rules (`po_planner/planner.py`), one for the CLI and output, one for the sample generator.
- ERROR rows stay in every output. No row is hidden.
- The sample generator plants each rule on known items and writes `planted.json`. Tests compare the plan flags to it. It sizes the SUP-B cap by running the planner with caps off.
- Choices where the spec was silent:
  - A sales row with `qty 0` counts as a recorded week. This lets an item with only zero sales reach FPL011. An item with no sales rows in the window is FPL001.
  - A SKIPPED_NO_HISTORY item with `IP <= 0` gets the STOCKOUT_RISK flag, because the tool cannot plan it and nothing covers demand. This is the case that makes the demo exit 1. The two planted FPL009 order items are never deferred.
  - Negative `lead_time_days` or `target_days` is FPL010 bad data.
  - Sales rows for items missing from `items.csv` are ignored.

## Limits

Single-week plan only. No roll-forward, seasonality, price breaks, multi-echelon stock, PO sending, or ERP access. The forecast is a weighted mean, not a statistical model. Safety stock uses demand variance only, not lead-time variance.

All data is synthetic.
