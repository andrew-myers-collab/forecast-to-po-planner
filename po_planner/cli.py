"""Command line interface."""
import argparse
import csv
import datetime
import json
import os
import sys
from collections import Counter

from . import planner as P
from . import sample

CSV_COLS = ["item", "supplier", "status", "qty", "unit_cost", "value", "flags", "rules", "rationale"]
DEFERRED_COLS = ["item", "supplier", "status", "wanted_qty", "allocated_qty", "shortfall_qty",
                 "shortfall_value", "flags"]


def _line(r):
    flags = ",".join(r["flags"]) or "-"
    return f"  {r['item']}  qty {r['qty']}  value {r['value']}  {r['status']}  {flags}"


def report(result, extra_line=True):
    """Build the text report used by summary.txt and the demo."""
    rows = result["rows"]
    end = P.window_end(result["as_of"])
    start = end - datetime.timedelta(weeks=result["weeks"])
    out = [f"As-of {result['as_of']}  history {start} to {end - datetime.timedelta(days=1)} "
           f"({result['weeks']} weeks)  z={result.get('z_text', result['z'])}"]
    for name, s in sorted(result["suppliers"].items()):
        cap = "none" if s["cap"] is None else s["cap"]
        out.append(f"Supplier {name}  cap {cap}  uncapped {s['uncapped_value']}  "
                   f"allocated {s['allocated_value']}")
        out += [_line(r) for r in rows if r["supplier"] == name and r["qty"] > 0]
    out.append("Status counts:")
    out += [f"  {k}: {v}" for k, v in sorted(Counter(r["status"] for r in rows).items())]
    deferred = [r["item"] for r in rows if r["status"] == "DEFERRED_CAP"]
    out.append("Deferred items: " + (", ".join(deferred) or "none"))
    errors = [r for r in rows if r["status"] == "ERROR"]
    for r in errors:
        out.append(f"ERROR {r['item']}: {r['rationale']}")
    first = next((r for r in rows if "STOCKOUT_RISK" in r["flags"]), None)
    if extra_line and first:
        out.append(f"First stockout risk {first['item']}: {first['rationale']}")
    return "\n".join(out) + "\n"


def _jsonable(row):
    r = dict(row)
    r["unit_cost"] = None if r["unit_cost"] is None else str(r["unit_cost"])
    r["value"] = str(r["value"])
    return r


def write_outputs(result, out_dir, fmt="both"):
    os.makedirs(out_dir, exist_ok=True)
    rows = result["rows"]
    if fmt in ("csv", "both"):
        with open(os.path.join(out_dir, "po_suggestions.csv"), "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f, lineterminator="\n")
            w.writerow(CSV_COLS)
            for r in rows:
                w.writerow([r["item"], r["supplier"], r["status"], r["qty"],
                            "" if r["unit_cost"] is None else r["unit_cost"], r["value"],
                            ";".join(r["flags"]), ";".join(r["rules"]), r["rationale"]])
    if fmt in ("json", "both"):
        doc = {"as_of": result["as_of"].isoformat(), "weeks": result["weeks"], "z": result["z"],
               "suppliers": {k: {m: (None if v is None else str(v)) for m, v in s.items()}
                             for k, s in result["suppliers"].items()},
               "rows": [_jsonable(r) for r in rows]}
        with open(os.path.join(out_dir, "po_suggestions.json"), "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)
            f.write("\n")
    with open(os.path.join(out_dir, "deferred.csv"), "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(DEFERRED_COLS)
        for r in rows:
            if r["status"] in ("CAPPED", "DEFERRED_CAP"):
                short = r["wanted_qty"] - r["qty"]
                w.writerow([r["item"], r["supplier"], r["status"], r["wanted_qty"], r["qty"],
                            short, short * r["unit_cost"], ";".join(r["flags"])])
    with open(os.path.join(out_dir, "summary.txt"), "w", encoding="utf-8") as f:
        f.write(report(result))


def explain_text(row):
    c, out = row["calc"], [f"Item {row['item']}  supplier {row['supplier']}  status {row['status']}"]
    if "problems" in c:
        return "\n".join(out + ["Bad data: " + "; ".join(c["problems"])])
    out += [f"1. History window ends before {c['window_end']} ({c['weeks']} weeks max).",
            f"2. Weekly series (oldest first), n={len(c['series'])}: {c['series']}"]
    if "n" not in c:
        return "\n".join(out + [f"3. n < 4: no history. Stock position IP={c['IP']}.", row["rationale"]])
    out.append(f"3. Outlier clip: median={c['median']} mad={c['mad']} limit={c['clip_limit']}; "
               f"clipped series: {[round(v, 3) for v in c['clipped']]}")
    if "season" in c:
        out.append(f"3a. Seasonality: history divided by month index; H(L)={c['season']['H_L']:.4f}, "
                   f"H(L+target)={c['season']['H_OUT']:.4f}")
    out.append(f"4. Forecast W={c['W']:.4f}/week; sigma={c['sigma']:.4f}")
    if "d" not in c:
        return "\n".join(out + ["5. W is 0: no demand.", row["rationale"]])
    out += [f"5. Daily rate d={c['d']:.4f}; z={c['z']}; lead time L={c['lead_time_days']}; "
            f"SS={c['SS']}"]
    if "sd_L" in c:
        out.append(f"5a. Lead time variance: SS=ceil(z*sqrt((L/7)*sigma^2 + (W/7)^2*sd_L^2)); "
                   f"sd_L={c['sd_L']}; lead term={c['lead_time_days'] / 7 * c['sigma'] ** 2:.4f}; "
                   f"sd_L term={c['d'] ** 2 * c['sd_L'] ** 2:.4f}")
    out.append(f"6. IP={c['IP']}  ROP={c['ROP']}  OUT={c['OUT']}")
    if "raw" not in c:
        return "\n".join(out + ["7. IP > ROP: no order needed."])
    out += [f"7. raw=OUT-IP={c['raw']}; q1=max(raw, MOQ {c['moq']})={c['q1']}; "
            f"q=ceil(q1/{c['pack_multiple']})*{c['pack_multiple']}={c.get('q_before_break', c['q'])}",
            f"8. Cover before delivery: {c['cover_days']:.2f} days"]
    if "q_before_break" in c:
        out.append(f"8a. Price break: q {c['q_before_break']} at {c['cost_before_break']} -> "
                   f"q {c['q']} at {c['break_unit_cost']}")
    if "cap_step" in c:
        out.append(f"9. Cap step: {c['cap_step']}")
    out.append(f"Flags: {', '.join(row['flags']) or 'none'}  Rules: {', '.join(row['rules'])}")
    out.append(f"Final: status {row['status']}  qty {row['qty']}  value {row['value']}")
    return "\n".join(out)


def _date(s):
    try:
        return datetime.date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"bad date: {s}")


def build_parser():
    ap = argparse.ArgumentParser(prog="po_planner")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate-sample")
    g.add_argument("--out", required=True)
    g.add_argument("--seed", type=int, default=5)
    p = sub.add_parser("plan")
    for a in ("sales", "items", "suppliers"):
        p.add_argument(f"--{a}", required=True)
    p.add_argument("--as-of", required=True, type=_date)
    p.add_argument("--weeks", type=int, default=12)
    p.add_argument("--z", type=float, default=None)
    p.add_argument("--service-level", type=float, default=None)
    p.add_argument("--seasonality", default=None)
    p.add_argument("--price-breaks", default=None)
    p.add_argument("--break-reach", type=float, default=P.DEFAULT_BREAK_REACH)
    p.add_argument("--out", default="out")
    p.add_argument("--format", choices=["csv", "json", "both"], default="both")
    e = sub.add_parser("explain")
    e.add_argument("--out", required=True)
    e.add_argument("--item", required=True)
    d = sub.add_parser("demo")
    d.add_argument("--extended", action="store_true")
    return ap


def resolve_z(args):
    """Return (z, z_text). z_text is None unless --service-level sets z."""
    if args.z is not None and args.service_level is not None:
        raise P.InputError("use --z or --service-level, not both")
    if args.service_level is not None:
        z = P.z_from_service_level(args.service_level)
        return z, f"{z:.4f}"
    return (P.DEFAULT_Z if args.z is None else args.z), None


def main(argv=None):
    args = build_parser().parse_args(argv)
    ext = False
    try:
        if args.cmd == "generate-sample":
            sample.generate(args.out, args.seed)
            print(f"Wrote sample files to {args.out}")
            return 0
        if args.cmd == "explain":
            path = os.path.join(args.out, "po_suggestions.json")
            try:
                with open(path, encoding="utf-8") as f:
                    rows = json.load(f)["rows"]
            except (OSError, ValueError, KeyError):
                raise P.InputError(f"cannot read {path}; run plan with --format json or both")
            row = next((r for r in rows if r["item"] == args.item), None)
            if row is None:
                raise P.InputError(f"item {args.item} not in {path}")
            print(explain_text(row))
            return 0
        if args.cmd == "demo":
            ext = args.extended
            out = "demo_out_extended" if ext else "demo_out"
            data = os.path.join(out, "sample")
            sample.generate(data, extended=ext)
            args = argparse.Namespace(
                sales=f"{data}/sales.csv", items=f"{data}/items.csv",
                suppliers=f"{data}/suppliers.csv", as_of=sample.AS_OF, weeks=12, z=None,
                service_level=0.95 if ext else None, out=out, format="both",
                seasonality=f"{data}/seasonality.csv" if ext else None,
                price_breaks=f"{data}/price_breaks.csv" if ext else None,
                break_reach=0.15 if ext else P.DEFAULT_BREAK_REACH)
        z, z_text = resolve_z(args)
        result = P.plan_files(args.sales, args.items, args.suppliers, args.as_of, args.weeks, z,
                              args.seasonality, args.price_breaks, args.break_reach, z_text)
        write_outputs(result, args.out, args.format)
        print(report(result), end="")
        if ext:
            for name in sample.EXTENDED_ITEMS.values():
                print("\n" + explain_text(next(r for r in result["rows"] if r["item"] == name)))
        return P.exit_code(result)
    except P.InputError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
