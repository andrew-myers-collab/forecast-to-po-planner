import datetime
import json
import math
import os
import tempfile
import unittest
from decimal import Decimal

from po_planner import planner as P
from po_planner import sample
from tests.helpers2 import (AS_OF, cli, flat_seasonality, item, plan, plan_args,
                            seasonality_text, weekly, write_files, write_text)

SAMPLE_FILES = ("sales.csv", "items.csv", "suppliers.csv")
SERIES = ([70] * 12, [60, 80] * 6, [10] * 11 + [100])


def sales_csv(names, series):
    return "item,week_start,qty\n" + "".join(
        f"{n},{w},{q}\n" for n in names for w, q in weekly(series).items())


def sample_dir(testcase):
    tmp = tempfile.TemporaryDirectory()
    testcase.addClassCleanup(tmp.cleanup)
    sample.generate(tmp.name)
    return tmp.name


class LeadTimeVariance(unittest.TestCase):
    def test_worked_example(self):
        fc = {"W": 70.0, "sigma": 10.0}
        self.assertEqual(P.levels(fc, 14, 30, 1.65, 3)["SS"], 55)
        self.assertEqual(P.levels(fc, 14, 30, 1.65, 0)["SS"], 24)
        self.assertEqual(P.levels(fc, 14, 30, 1.65)["SS"], 24)

    def test_zero_sd_equals_old_value(self):
        for series in SERIES:
            old = plan(series)[0]
            new = plan(series, items=[item(lead_time_sd_days=0)])[0]
            calc = old["calc"]
            self.assertEqual(new["calc"]["SS"], calc["SS"])
            self.assertEqual(calc["SS"], P.ceil6(1.65 * calc["sigma"] * math.sqrt(14 / 7)))
            self.assertEqual((new["qty"], new["flags"]), (old["qty"], old["flags"]))
            self.assertNotIn("sd_L", new["calc"])

    def test_blank_cell_means_zero(self):
        old, new = plan([60, 80] * 6)[0], plan([60, 80] * 6, items=[item(lead_time_sd_days="")])[0]
        self.assertEqual((new["calc"]["SS"], new["qty"]), (old["calc"]["SS"], old["qty"]))

    def test_bad_value_is_fpl010_and_others_run(self):
        for bad in ("-1", "abc", "nan"):
            rows = plan(items=[item("X-1", lead_time_sd_days=bad), item("X-2")])
            self.assertEqual([r["status"] for r in rows], ["ERROR", "ORDER"], bad)
            self.assertIn("FPL010", rows[0]["rules"])

    def test_explain_shows_term(self):
        with tempfile.TemporaryDirectory() as d:
            head = ",".join(P.ITEM_COLS) + ",lead_time_sd_days\n"
            write_files(d, sales_csv(("X-1", "X-2"), [60, 80] * 6),
                        head + "X-1,SUP-A,100,0,14,30,1,1,2.50,3\nX-2,SUP-A,100,0,14,30,1,1,2.50,\n",
                        "supplier,weekly_cap_value\nSUP-A,\n")
            cli(*plan_args(d))
            _, text, _ = cli("explain", "--out", f"{d}/o", "--item", "X-1")
            self.assertIn("sd_L term=", text)
            self.assertIn("sd_L=3.0", text)
            _, text2, _ = cli("explain", "--out", f"{d}/o", "--item", "X-2")
            self.assertNotIn("sd_L", text2)

    def test_missing_column_loads(self):
        with tempfile.TemporaryDirectory() as d:
            write_files(d, sales_csv(("X-1",), [70] * 12),
                        ",".join(P.ITEM_COLS) + "\nX-1,SUP-A,100,0,14,30,1,1,2.50\n",
                        "supplier,weekly_cap_value\nSUP-A,\n")
            self.assertEqual(P.load_items(f"{d}/items.csv")[0]["lead_time_sd_days"], "")
            self.assertEqual(cli(*plan_args(d))[0], 0)


class ServiceLevel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = sample_dir(cls)

    def test_service_level_gives_z(self):
        self.assertLess(abs(P.z_from_service_level(0.95) - 1.644854), 1e-4)
        code, out, _ = cli(*plan_args(self.d), "--service-level", "0.95")
        self.assertEqual(code, 1)
        self.assertIn("z=1.6449", out.splitlines()[0])
        with open(f"{self.d}/o/po_suggestions.json", encoding="utf-8") as f:
            self.assertLess(abs(json.load(f)["z"] - 1.644854), 1e-4)

    def test_both_options_exit_2(self):
        code, _, err = cli(*plan_args(self.d), "--z", "1.65", "--service-level", "0.95")
        self.assertEqual(code, 2)
        self.assertIn("not both", err)

    def test_out_of_range_exits_2(self):
        for p in ("1", "0.5", "0", "1.2"):
            self.assertEqual(cli(*plan_args(self.d), "--service-level", p)[0], 2, p)

    def test_default_z_unchanged(self):
        _, out, _ = cli(*plan_args(self.d))
        self.assertIn("z=1.65\n", out.splitlines()[0] + "\n")
        with open(f"{self.d}/o/po_suggestions.json", encoding="utf-8") as f:
            self.assertEqual(json.load(f)["z"], 1.65)


def month_rows(skip=None, value=1.0):
    return [(m, value) for m in range(1, 13) if m != skip]


class Seasonality(unittest.TestCase):
    ITEM = dict(moq=400, pack_multiple=48)

    def test_worked_example(self):
        row = plan(items=[item(**self.ITEM)], seasonality=flat_seasonality(m4=1.5))[0]
        c = row["calc"]
        self.assertEqual((c["ROP"], c["OUT"], c["raw"], c["q1"], row["qty"]), (200, 590, 490, 490, 528))
        self.assertEqual(plan(items=[item(**self.ITEM)])[0]["qty"], 432)

    def test_all_ones_equals_old_plan(self):
        d = sample_dir(self)
        path = write_text(d, "season.csv", seasonality_text(month_rows()))
        old = P.plan_files(*(f"{d}/{f}" for f in SAMPLE_FILES), sample.AS_OF)
        new = P.plan_files(*(f"{d}/{f}" for f in SAMPLE_FILES), sample.AS_OF, seasonality=path)

        def key(res):
            return [(r["item"], r["status"], r["qty"], r["value"], r["flags"], r["rules"])
                    for r in res["rows"]]
        self.assertEqual(key(old), key(new))
        self.assertEqual(old["suppliers"], new["suppliers"])

    def test_item_override(self):
        rows = [("*", m, 1.0) for m in range(1, 13)] + [("X-1", 4, 1.5)]
        with tempfile.TemporaryDirectory() as d:
            path = write_text(d, "s.csv", seasonality_text(rows, "item,month,index"))
            res = plan(items=[item("X-1", **self.ITEM), item("X-2", **self.ITEM)],
                       seasonality=P.load_seasonality(path))
        self.assertEqual([r["qty"] for r in res], [528, 432])
        self.assertEqual([("SEASON_ADJ" in r["flags"]) for r in res], [True, False])

    def test_bad_files_exit_2(self):
        d = sample_dir(self)
        cases = {"missing month": seasonality_text(month_rows(skip=12)),
                 "index zero": seasonality_text(month_rows(skip=5) + [(5, 0)]),
                 "index negative": seasonality_text(month_rows(skip=5) + [(5, -1)]),
                 "month 13": seasonality_text(month_rows() + [(13, 1.0)]),
                 "duplicate": seasonality_text(month_rows() + [(1, 1.0)]),
                 "no default": seasonality_text([("X-1", m, 1.0) for m in range(1, 13)],
                                                "item,month,index")}
        for name, text in cases.items():
            path = write_text(d, "bad.csv", text)
            code, _, err = cli(*plan_args(d), "--seasonality", path)
            self.assertEqual(code, 2, name)
            self.assertIn("bad.csv", err)
        self.assertEqual(cli(*plan_args(d), "--seasonality", f"{d}/nope.csv")[0], 2)

    def test_history_is_deseasonalized(self):
        last = datetime.date(2026, 4, 20)
        sales = {w: (105 if w.month == 4 else 70) for w in weekly([0] * 12, last)}
        res = P.plan_data({"X-1": sales}, [item()], {"SUP-A": None}, datetime.date(2026, 4, 27),
                          seasonality=flat_seasonality(m4=1.5))["rows"][0]
        self.assertEqual(res["calc"]["clipped"], [70.0] * 12)
        self.assertEqual(res["calc"]["series"][-1], 105)
        self.assertAlmostEqual(res["calc"]["W"], 70)

    def test_flag_shown_only_when_horizon_is_not_flat(self):
        row = plan(items=[item(**self.ITEM)], seasonality=flat_seasonality(m4=1.5))[0]
        self.assertIn("SEASON_ADJ", row["flags"])
        self.assertIn("FPL013", row["rules"])
        for table in (flat_seasonality(), flat_seasonality(m12=2.0)):
            row = plan(items=[item(**self.ITEM)], seasonality=table)[0]
            self.assertNotIn("SEASON_ADJ", row["flags"])
            self.assertNotIn("FPL013", row["rules"])


class PriceBreaks(unittest.TestCase):
    ITEM = dict(moq=400, pack_multiple=48, unit_cost="10.00")

    def run_break(self, breaks, reach=0.10, caps=None, **kw):
        return plan(caps=caps, items=[item(**{**self.ITEM, **kw})], price_breaks={"X-1": breaks},
                    break_reach=reach)[0]

    def test_three_worked_cases(self):
        row = self.run_break([(450, Decimal("9.00"))], 0.15)
        self.assertEqual((row["qty"], row["unit_cost"], row["value"]), (480, Decimal("9.00"), Decimal("4320.00")))
        self.assertIn("PRICE_BREAK", row["flags"])
        self.assertIn("FPL014", row["rules"])
        self.assertEqual(row["calc"]["q_before_break"], 432)
        row = self.run_break([(450, Decimal("9.00"))], 0.10)
        self.assertEqual((row["qty"], row["unit_cost"]), (432, Decimal("10.00")))
        self.assertNotIn("PRICE_BREAK", row["flags"])
        row = self.run_break([(450, Decimal("9.50"))], 0.15)
        self.assertEqual(row["qty"], 432)
        self.assertNotIn("PRICE_BREAK", row["flags"])

    def test_highest_break_below_q_sets_price(self):
        low = [(100, Decimal("9.50")), (400, Decimal("9.00"))]
        row = self.run_break(low + [(450, Decimal("8.80"))], 0.15)
        # price(432) is 9.00, so the total to beat is 3888. 480 * 8.80 = 4224 is higher.
        self.assertEqual((row["qty"], row["unit_cost"], row["value"]), (432, Decimal("9.00"), Decimal("3888.00")))
        self.assertNotIn("PRICE_BREAK", row["flags"])
        row = self.run_break(low + [(450, Decimal("8.00"))], 0.15)
        self.assertEqual((row["qty"], row["unit_cost"]), (480, Decimal("8.00")))

    def test_tie_goes_to_smaller_quantity(self):
        row = self.run_break([(450, Decimal("8.40")), (420, Decimal("9.00"))], 0.15, pack_multiple=1)
        self.assertEqual((row["qty"], row["unit_cost"], row["value"]), (420, Decimal("9.00"), Decimal("3780.00")))

    def test_bad_row_is_fpl010(self):
        rows = plan(items=[item("X-1"), item("X-2")], price_breaks={"X-1": None})
        self.assertEqual([r["status"] for r in rows], ["ERROR", "ORDER"])
        self.assertIn("FPL010", rows[0]["rules"])
        with tempfile.TemporaryDirectory() as d:
            text = ("item,min_qty,unit_cost\nX-1,abc,9.00\nX-2,450,9.00\nX-3,450,-1\nX-4,450,9.00\n"
                    "X-4,450,8.00\nX-5,0,9.00\n")
            got = P.load_price_breaks(write_text(d, "pb.csv", text))
            self.assertEqual({k for k, v in got.items() if v is None}, {"X-1", "X-3", "X-4", "X-5"})
            self.assertEqual(got["X-2"], [(450, Decimal("9.00"))])
            write_files(d, sales_csv(("X-1", "X-2"), [70] * 12),
                        ",".join(P.ITEM_COLS) + "\nX-1,SUP-A,100,0,14,30,1,1,2.50\n"
                        "X-2,SUP-A,100,0,14,30,1,1,2.50\n", "supplier,weekly_cap_value\nSUP-A,\n")
            code, out, _ = cli(*plan_args(d), "--price-breaks", f"{d}/pb.csv")
            self.assertEqual(code, 0)
            self.assertIn("ERROR X-1", out)

    def test_bad_inputs_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            write_files(d, sales_csv(("X-1",), [70] * 12),
                        ",".join(P.ITEM_COLS) + "\nX-1,SUP-A,100,0,14,30,1,1,2.50\n",
                        "supplier,weekly_cap_value\nSUP-A,\n")
            write_text(d, "pb.csv", "item,min_qty,unit_cost\nX-1,450,9.00\n")
            write_text(d, "nocol.csv", "item,min_qty\nX-1,450\n")
            for args in (["--price-breaks", f"{d}/nope.csv"], ["--price-breaks", f"{d}/nocol.csv"],
                         ["--price-breaks", f"{d}/pb.csv", "--break-reach", "1.5"],
                         ["--price-breaks", f"{d}/pb.csv", "--break-reach", "-0.1"]):
                self.assertEqual(cli(*plan_args(d), *args)[0], 2, args)
            self.assertEqual(cli(*plan_args(d), "--price-breaks", f"{d}/pb.csv",
                                 "--break-reach", "0.15")[0], 0)

    def test_cap_uses_break_price(self):
        breaks = [(450, Decimal("9.00"))]
        row = self.run_break(breaks, 0.15, caps=Decimal("4320"))
        self.assertEqual((row["status"], row["qty"], row["value"]), ("ORDER", 480, Decimal("4320.00")))
        # At cap 4319 the break price buys 432 (value 3888). The base price would buy only 384.
        row = self.run_break(breaks, 0.15, caps=Decimal("4319"))
        self.assertEqual((row["status"], row["qty"], row["value"]), ("CAPPED", 432, Decimal("3888.00")))

    def test_off_by_default(self):
        row = plan(items=[item(**self.ITEM)])[0]
        self.assertEqual((row["qty"], row["unit_cost"]), (432, Decimal("10.00")))
        self.assertNotIn("PRICE_BREAK", row["flags"])
        self.assertNotIn("q_before_break", row["calc"])


class Extended(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.d = tmp.name
        sample.generate(f"{cls.d}/x", extended=True)
        sample.generate(f"{cls.d}/b")
        paths = [f"{cls.d}/x/{f}" for f in SAMPLE_FILES]
        cls.res = P.plan_files(*paths, sample.AS_OF, seasonality=f"{cls.d}/x/seasonality.csv",
                               price_breaks=f"{cls.d}/x/price_breaks.csv", break_reach=0.15)
        cls.rows = {r["item"]: r for r in cls.res["rows"]}
        cls.base = {r["item"]: r for r in P.plan_files(
            *(f"{cls.d}/b/{f}" for f in SAMPLE_FILES), sample.AS_OF)["rows"]}

    def test_files_only_when_extended(self):
        for name in ("seasonality.csv", "price_breaks.csv"):
            self.assertTrue(os.path.exists(f"{self.d}/x/{name}"))
            self.assertFalse(os.path.exists(f"{self.d}/b/{name}"))
        with open(f"{self.d}/b/items.csv", encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), ",".join(P.ITEM_COLS))
        with open(f"{self.d}/b/planted.json", encoding="utf-8") as f:
            self.assertNotIn("FPL014", json.load(f))

    def test_planted_flags(self):
        with open(f"{self.d}/x/planted.json", encoding="utf-8") as f:
            planted = json.load(f)
        for flag, key in (("SEASON_ADJ", "FPL013"), ("PRICE_BREAK", "FPL014")):
            got = [i for i, r in self.rows.items() if flag in r["flags"]]
            self.assertEqual(got, planted[key], flag)
        self.assertEqual(self.rows[planted["FPL013"][0]]["qty"], 528)
        self.assertEqual(self.rows[planted["FPL014"][0]]["qty"], 480)

    def test_lead_time_item(self):
        row = self.rows[sample.EXTENDED_ITEMS["lead_time_sd"]]
        c = row["calc"]
        self.assertEqual(c["sd_L"], 3.0)
        self.assertGreater(c["SS"], P.ceil6(1.65 * c["sigma"] * math.sqrt(14 / 7)))

    def test_old_items_unchanged(self):
        for name, old in self.base.items():
            new = self.rows[name]
            self.assertEqual((new["status"], new["qty"], new["flags"]),
                             (old["status"], old["qty"], old["flags"]), name)

    def test_demo_extended(self):
        here = os.getcwd()
        os.chdir(self.d)
        try:
            code, out, _ = cli("demo", "--extended")
        finally:
            os.chdir(here)
        self.assertEqual(code, 1)
        self.assertIn("z=1.6449", out)
        self.assertIn("PRICE_BREAK", out)
        self.assertIn("SEASON_ADJ", out)
        self.assertIn("sd_L term=", out)
        self.assertTrue(os.path.exists(f"{self.d}/demo_out_extended/po_suggestions.csv"))


if __name__ == "__main__":
    unittest.main()
