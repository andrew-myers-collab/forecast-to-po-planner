import csv
import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal

from po_planner import planner as P
from po_planner import sample
from po_planner.cli import main

AS_OF = datetime.date(2026, 3, 30)  # a Monday
LAST = datetime.date(2026, 3, 23)
SAMPLE_FILES = ("sales.csv", "items.csv", "suppliers.csv")


def weekly(series, last=LAST):
    """Map a series (oldest first) to weeks that end at `last`."""
    n = len(series)
    return {last - datetime.timedelta(weeks=n - 1 - k): q for k, q in enumerate(series)}


def item(name="X-1", **kw):
    d = {"item": name, "supplier": "SUP-A", "on_hand": "100", "on_order": "0",
         "lead_time_days": "14", "target_days": "30", "moq": "1", "pack_multiple": "1",
         "unit_cost": "2.50"}
    d.update({k: str(v) for k, v in kw.items()})
    return d


def run(series, caps=None, as_of=AS_OF, weeks=12, z=1.65, **kw):
    res = P.plan_data({"X-1": weekly(series)}, [item(**kw)], {"SUP-A": caps}, as_of, weeks, z)
    return res["rows"][0]


def cap_run(specs, cap):
    """specs: list of (name, on_hand, unit_cost, moq, pack). Demand is 70 per week."""
    sales = {n: weekly([70] * 12) for n, *_ in specs}
    items = [item(n, on_hand=oh, unit_cost=c, moq=m, pack_multiple=p) for n, oh, c, m, p in specs]
    return P.plan_data(sales, items, {"SUP-A": Decimal(cap)}, AS_OF)


class Forecast(unittest.TestCase):
    def test_constant_series(self):
        self.assertAlmostEqual(P.forecast([70] * 12)["W"], 70)

    def test_newest_week_weighs_most(self):
        up = P.forecast([10] * 11 + [100])["W"]
        down = P.forecast([100] + [10] * 11)["W"]
        self.assertGreater(up, down)
        self.assertAlmostEqual(up, (10 * 66 + 12 * 100) / 78)

    def test_missing_weeks_count_as_zero(self):
        w = weekly([10] * 8)
        del w[LAST - datetime.timedelta(weeks=3)]
        self.assertEqual(P.history(w, AS_OF, 12), [10, 10, 10, 10, 0, 10, 10, 10])

    def test_window_edge_on_as_of(self):
        w = {LAST: 5, LAST + datetime.timedelta(weeks=1): 99}  # week of 2026-03-30 is not complete
        self.assertEqual(P.history(w, AS_OF, 12), [5])
        self.assertEqual(P.window_end(datetime.date(2026, 4, 1)), AS_OF)

    def test_window_limit(self):
        self.assertEqual(len(P.history(weekly([1] * 20), AS_OF, 12)), 12)


class Outlier(unittest.TestCase):
    def test_spike_clipped(self):
        fc = P.forecast([10, 11, 9, 10, 12, 10, 11, 10, 9, 10, 11, 1000])
        self.assertIn("OUTLIER_CLIPPED", fc["flags"])
        self.assertLess(max(fc["values"]), 30)

    def test_mad_zero_no_clip(self):
        fc = P.forecast([10] * 11 + [1000])
        self.assertEqual(fc["mad"], 0)
        self.assertNotIn("OUTLIER_CLIPPED", fc["flags"])
        self.assertEqual(fc["values"][-1], 1000)

    def test_clip_formula(self):
        fc = P.forecast([10, 12, 8, 10, 11, 9, 10, 10, 50])  # median 10, mad 1
        limit = 10 + 3 * 1.4826 * 1
        self.assertAlmostEqual(fc["limit"], limit)
        self.assertAlmostEqual(fc["values"][-1], limit)


class History(unittest.TestCase):
    def test_n3_skipped(self):
        self.assertIsNone(P.forecast([5, 5, 5]))
        self.assertEqual(run([5, 5, 5])["status"], "SKIPPED_NO_HISTORY")

    def test_n4_low_conf(self):
        self.assertIn("LOW_CONF", P.forecast([5, 6, 7, 8])["flags"])

    def test_n8_normal(self):
        self.assertNotIn("LOW_CONF", P.forecast([5] * 8)["flags"])

    def test_low_conf_is_plain_mean(self):
        self.assertAlmostEqual(P.forecast([4, 8, 12, 16])["W"], 10)


class Formulas(unittest.TestCase):
    def test_worked_example(self):
        r = run([70] * 12, on_hand=100, moq=400, pack_multiple=48)
        c = r["calc"]
        self.assertEqual((c["ROP"], c["OUT"], c["raw"], c["q1"]), (140, 440, 340, 400))
        self.assertEqual(r["qty"], 432)
        self.assertEqual(r["value"], Decimal("1080.00"))

    def test_safety_stock_24(self):
        self.assertEqual(P.levels({"W": 70.0, "sigma": 10.0}, 14, 30, 1.65)["SS"], 24)

    def test_rop_out_ceil(self):
        lv = P.levels({"W": 71.0, "sigma": 0.0}, 14, 30, 1.65)  # 142.0 and 446.28
        self.assertEqual((lv["ROP"], lv["OUT"]), (142, 447))

    def test_float_noise_rounds_down(self):
        self.assertEqual(P.ceil6(5.0000001), 5)
        self.assertEqual(P.ceil6(5.000001), 6)


class Rounding(unittest.TestCase):
    def test_moq_then_pack(self):
        self.assertEqual(P.order_qty(340, 400, 48), (400, 432))

    def test_moq_not_pack_multiple(self):
        self.assertEqual(P.order_qty(10, 100, 24)[1], 120)

    def test_raw_above_moq(self):
        self.assertEqual(P.order_qty(500, 100, 12), (500, 504))

    def test_q_never_below_moq(self):
        for raw in range(1, 200, 7):
            for moq, pack in ((50, 12), (7, 5), (100, 100)):
                self.assertGreaterEqual(P.order_qty(raw, moq, pack)[1], moq)


class Rules(unittest.TestCase):
    def test_fpl001(self):
        r = run([5] * 3)
        self.assertEqual((r["status"], r["rules"]), ("SKIPPED_NO_HISTORY", ["FPL001"]))

    def test_fpl001_no_sales_rows(self):
        self.assertEqual(run([])["status"], "SKIPPED_NO_HISTORY")

    def test_fpl002(self):
        r = run([50] * 5)
        self.assertIn("LOW_CONF", r["flags"])
        self.assertIn("FPL002", r["rules"])

    def test_fpl003(self):
        r = run([10, 12, 8, 10, 11, 9, 10, 10, 500])
        self.assertIn("OUTLIER_CLIPPED", r["flags"])
        self.assertIn("FPL003", r["rules"])

    def test_fpl004(self):
        r = run([70] * 12, on_hand=700)
        self.assertEqual((r["status"], r["qty"]), ("NO_ORDER_NEEDED", 0))

    def test_fpl004_boundary(self):
        self.assertEqual(run([70] * 12, on_hand=140)["status"], "ORDER")
        self.assertEqual(run([70] * 12, on_hand=141)["status"], "NO_ORDER_NEEDED")

    def test_fpl005(self):
        self.assertIn("MOQ_DRIVEN", run([20] * 12, on_hand=0, moq=500)["flags"])

    def test_fpl006(self):
        self.assertIn("PACK_ROUNDED", run([70] * 12, moq=1, pack_multiple=24)["flags"])

    def test_fpl007_fpl008(self):
        res = cap_run([("A", 0, "1.00", 1, 1), ("B", 100, "10.00", 100, 1)], "500")
        st = {r["item"]: r["status"] for r in res["rows"]}
        self.assertEqual(st, {"A": "ORDER", "B": "DEFERRED_CAP"})
        self.assertEqual(cap_run([("A", 0, "1.00", 1, 1)], "100")["rows"][0]["status"], "CAPPED")

    def test_fpl009(self):
        self.assertIn("STOCKOUT_RISK", run([70] * 12, on_hand=0)["flags"])
        self.assertNotIn("STOCKOUT_RISK", run([70] * 12, on_hand=140)["flags"])

    def test_fpl010_variants(self):
        for kw in ({"pack_multiple": 0}, {"moq": -1}, {"on_hand": -1}, {"on_order": -1},
                   {"unit_cost": "-1"}, {"supplier": "NOPE"}, {"on_hand": "abc"}):
            self.assertEqual(run([70] * 12, **kw)["status"], "ERROR", kw)

    def test_fpl011(self):
        r = run([0] * 12)
        self.assertEqual((r["status"], r["rules"]), ("NO_DEMAND", ["FPL011"]))

    def test_fpl012(self):
        self.assertIn("NO_CAP", run([70] * 12, caps=None)["flags"])
        self.assertNotIn("NO_CAP", run([70] * 12, caps=Decimal(10 ** 6))["flags"])

    def test_skipped_without_stock_is_stockout_risk(self):
        self.assertIn("STOCKOUT_RISK", run([5] * 2, on_hand=0)["flags"])
        self.assertNotIn("STOCKOUT_RISK", run([5] * 2, on_hand=10)["flags"])

    def test_on_order_counts_in_ip(self):
        self.assertEqual(run([70] * 12, on_hand=0, on_order=700)["status"], "NO_ORDER_NEEDED")


class Cap(unittest.TestCase):
    def test_exact_fit(self):
        res = cap_run([("A", 100, "2.50", 1, 1)], "850")  # q=340, value 850
        self.assertEqual(res["rows"][0]["status"], "ORDER")

    def test_one_unit_over(self):
        r = cap_run([("A", 100, "2.50", 1, 1)], "849.99")["rows"][0]
        self.assertEqual((r["status"], r["qty"]), ("CAPPED", 339))

    def test_partial_pack(self):
        r = cap_run([("A", 100, "2.50", 1, 12)], "800")["rows"][0]  # wants 348; 320 units fit
        self.assertEqual((r["status"], r["qty"]), ("CAPPED", 312))
        self.assertLessEqual(r["value"], 800)

    def test_lower_item_fits_after_defer(self):
        res = cap_run([("A", 0, "1.00", 1, 1), ("B", 100, "10.00", 400, 1),
                       ("C", 120, "0.10", 1, 1)], "500")
        st = {r["item"]: r["status"] for r in res["rows"]}
        self.assertEqual(st["B"], "DEFERRED_CAP")
        self.assertEqual(st["C"], "ORDER")

    def test_sum_never_above_cap(self):
        for cap in ("1", "37.5", "400", "999.99", "5000"):
            res = cap_run([(f"I{k}", k * 10, "3.33", 5, 6) for k in range(1, 6)], cap)
            total = sum((r["value"] for r in res["rows"]), Decimal(0))
            self.assertLessEqual(total, Decimal(cap))
            self.assertEqual(total, res["suppliers"]["SUP-A"]["allocated_value"])

    def test_no_cap_keeps_all(self):
        res = P.plan_data({"X-1": weekly([70] * 12)}, [item()], {"SUP-A": None}, AS_OF)
        self.assertEqual(res["rows"][0]["status"], "ORDER")


class Priority(unittest.TestCase):
    def test_lower_cover_first(self):
        res = cap_run([("A", 120, "1.00", 1, 1), ("B", 20, "1.00", 1, 1)], "450")  # B needs 420, A needs 320
        st = {r["item"]: r["status"] for r in res["rows"]}
        self.assertEqual((st["B"], st["A"]), ("ORDER", "CAPPED"))

    def test_ties_by_id(self):
        res = cap_run([("B", 100, "1.00", 1, 1), ("A", 100, "1.00", 1, 1)], "340")
        st = {r["item"]: r["status"] for r in res["rows"]}
        self.assertEqual((st["A"], st["B"]), ("ORDER", "DEFERRED_CAP"))


def write_files(d, sales, items, sup):
    for name, text in (("sales.csv", sales), ("items.csv", items), ("suppliers.csv", sup)):
        with open(os.path.join(d, name), "w", encoding="utf-8") as f:
            f.write(text)


def cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(args))
    return code, out.getvalue(), err.getvalue()


def plan_args(d, out=None):
    return ["plan", "--sales", f"{d}/sales.csv", "--items", f"{d}/items.csv",
            "--suppliers", f"{d}/suppliers.csv", "--as-of", "2026-03-30", "--out", out or f"{d}/o"]


class Errors(unittest.TestCase):
    def test_bad_row_others_continue(self):
        items = [item("X-1", pack_multiple=0), item("X-2")]
        sales = {"X-1": weekly([70] * 12), "X-2": weekly([70] * 12)}
        rows = P.plan_data(sales, items, {"SUP-A": None}, AS_OF)["rows"]
        self.assertEqual([r["status"] for r in rows], ["ERROR", "ORDER"])

    def test_missing_column_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            write_files(d, "item,week_start\nX-1,2026-03-23\n", "item,supplier\nX-1,SUP-A\n",
                        "supplier,weekly_cap_value\nSUP-A,\n")
            code, _, err = cli(*plan_args(d))
            self.assertEqual(code, 2)
            self.assertIn("missing column", err)

    def test_week_not_monday_exits_2(self):
        with tempfile.TemporaryDirectory() as d:
            write_files(d, "item,week_start,qty\nX-1,2026-03-24,5\n",
                        ",".join(P.ITEM_COLS) + "\n", "supplier,weekly_cap_value\n")
            self.assertEqual(cli(*plan_args(d))[0], 2)

    def test_exit_1_on_deferred_stockout(self):
        with tempfile.TemporaryDirectory() as d:
            rows = "".join(f"X-1,{w},70\n" for w in weekly([70] * 12))
            write_files(d, "item,week_start,qty\n" + rows,
                        ",".join(P.ITEM_COLS) + "\nX-1,SUP-A,0,0,14,30,400,48,2.50\n",
                        "supplier,weekly_cap_value\nSUP-A,100\n")
            code, out, _ = cli(*plan_args(d))
            self.assertEqual(code, 1)
            self.assertIn("DEFERRED_CAP", out)

    def test_exit_0_when_clean(self):
        with tempfile.TemporaryDirectory() as d:
            rows = "".join(f"X-1,{w},70\n" for w in weekly([70] * 12))
            write_files(d, "item,week_start,qty\n" + rows,
                        ",".join(P.ITEM_COLS) + "\nX-1,SUP-A,150,0,14,30,1,1,2.50\n",
                        "supplier,weekly_cap_value\nSUP-A,\n")
            self.assertEqual(cli(*plan_args(d))[0], 0)


class Sample(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = cls.tmp.name
        sample.generate(os.path.join(cls.dir, "s"))
        cls.res = P.plan_files(*(os.path.join(cls.dir, "s", f) for f in SAMPLE_FILES), sample.AS_OF)
        with open(os.path.join(cls.dir, "s", "planted.json"), encoding="utf-8") as f:
            cls.planted = json.load(f)
        cls.rows = {r["item"]: r for r in cls.res["rows"]}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def read(self, sub, name):
        with open(os.path.join(self.dir, sub, name), encoding="utf-8") as f:
            return f.read()

    def test_same_seed_same_files(self):
        sample.generate(os.path.join(self.dir, "t"))
        for n in SAMPLE_FILES + ("planted.json",):
            self.assertEqual(self.read("s", n), self.read("t", n))

    def test_other_seed_differs(self):
        sample.generate(os.path.join(self.dir, "u"), seed=6)
        self.assertNotEqual(self.read("s", "sales.csv"), self.read("u", "sales.csv"))

    def test_forty_items_three_suppliers(self):
        self.assertEqual(len(self.rows), 40)
        self.assertEqual(set(self.res["suppliers"]), {"SUP-A", "SUP-B", "SUP-C"})

    def test_planted_flags_match(self):
        pl = self.planted
        expect = {"LOW_CONF": pl["FPL002"], "OUTLIER_CLIPPED": pl["FPL003"],
                  "MOQ_DRIVEN": pl["FPL005"], "PACK_ROUNDED": pl["FPL006"],
                  "STOCKOUT_RISK": pl["FPL009"] + pl["FPL009_skipped"], "NO_CAP": pl["FPL012"]}
        for flag, ids in expect.items():
            got = sorted(i for i, r in self.rows.items() if flag in r["flags"])
            self.assertEqual(got, sorted(ids), flag)

    def test_planted_statuses_match(self):
        pl = self.planted
        for status, key in (("SKIPPED_NO_HISTORY", "FPL001"), ("NO_ORDER_NEEDED", "FPL004"),
                            ("ERROR", "FPL010"), ("NO_DEMAND", "FPL011")):
            got = sorted(i for i, r in self.rows.items() if r["status"] == status)
            self.assertEqual(got, sorted(pl[key]), status)

    def test_stockout_items_ordered_one_first_on_capped_supplier(self):
        for i in self.planted["FPL009"]:
            self.assertIn(self.rows[i]["status"], ("ORDER", "CAPPED"))
        first = self.planted["FPL009"][0]
        self.assertEqual(self.rows[first]["supplier"], "SUP-B")
        self.assertEqual(self.rows[first]["status"], "ORDER")
        lowest = min((r for r in self.rows.values()
                      if r["supplier"] == "SUP-B" and r["cover"] is not None),
                     key=lambda r: (r["cover"], r["item"]))
        self.assertEqual(lowest["item"], first)

    def test_sup_b_capped_and_deferred(self):
        st = {r["status"] for r in self.rows.values() if r["supplier"] == "SUP-B"}
        self.assertIn("CAPPED", st)
        self.assertIn("DEFERRED_CAP", st)

    def test_cap_sizes(self):
        s = self.res["suppliers"]
        self.assertIsNone(s["SUP-C"]["cap"])
        self.assertEqual(s["SUP-A"]["allocated_value"], s["SUP-A"]["uncapped_value"])
        self.assertGreaterEqual(s["SUP-A"]["cap"], s["SUP-A"]["uncapped_value"] * 3)
        free = P.plan_files(*(os.path.join(self.dir, "s", f) for f in SAMPLE_FILES), sample.AS_OF)
        self.assertEqual(free["suppliers"]["SUP-B"]["cap"], s["SUP-B"]["cap"])
        uncapped_b = sum((r["wanted_qty"] * r["unit_cost"] for r in self.rows.values()
                          if r["supplier"] == "SUP-B"), Decimal(0))
        self.assertEqual(s["SUP-B"]["cap"], int(uncapped_b // 2))

    def test_no_supplier_above_cap(self):
        for name, s in self.res["suppliers"].items():
            total = sum((r["value"] for r in self.rows.values() if r["supplier"] == name), Decimal(0))
            self.assertEqual(total, s["allocated_value"])
            if s["cap"] is not None:
                self.assertLessEqual(total, s["cap"])

    def test_exit_code_1(self):
        self.assertEqual(P.exit_code(self.res), 1)


class Output(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.d = cls.tmp.name
        sample.generate(cls.d)
        cls.code, _, _ = cli(*plan_args(cls.d))

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_exit_code(self):
        self.assertEqual(self.code, 1)

    def test_csv_columns_exact(self):
        with open(f"{self.d}/o/po_suggestions.csv", newline="", encoding="utf-8") as f:
            self.assertEqual(next(csv.reader(f)), ["item", "supplier", "status", "qty",
                             "unit_cost", "value", "flags", "rules", "rationale"])
        with open(f"{self.d}/o/deferred.csv", newline="", encoding="utf-8") as f:
            self.assertEqual(next(csv.reader(f))[:3], ["item", "supplier", "status"])

    def test_json_parses_and_error_rows_kept(self):
        with open(f"{self.d}/o/po_suggestions.json", encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(len(doc["rows"]), 40)
        self.assertEqual(sum(r["status"] == "ERROR" for r in doc["rows"]), 2)

    def test_summary_written(self):
        self.assertGreater(os.path.getsize(f"{self.d}/o/summary.txt"), 0)

    def test_format_csv_only(self):
        cli(*plan_args(self.d, f"{self.d}/c"), "--format", "csv")
        self.assertTrue(os.path.exists(f"{self.d}/c/po_suggestions.csv"))
        self.assertFalse(os.path.exists(f"{self.d}/c/po_suggestions.json"))

    def test_explain_prints_each_step(self):
        code, text, _ = cli("explain", "--out", f"{self.d}/o", "--item", "DEMO-2022")
        self.assertEqual(code, 0)
        for step in ("Weekly series", "Forecast W=", "SS=", "ROP=", "raw=", "Cover", "Final"):
            self.assertIn(step, text)

    def test_explain_unknown_item_exits_2(self):
        self.assertEqual(cli("explain", "--out", f"{self.d}/o", "--item", "NOPE")[0], 2)


if __name__ == "__main__":
    unittest.main()
