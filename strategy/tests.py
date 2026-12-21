"""Тесты движка, формул и пересчёта spread_rate.

python manage.py test --settings=config.settings_test
"""

from io import StringIO
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from market.models import Candle, Instrument, Pair
from rates.models import RateDay
from strategy import rebuild
from strategy.engine import run
from strategy.indicators import fair_spread
from strategy.models import SpreadBar
from strategy.runner import entry_rules, priced

UTC = timezone.utc
BASE = datetime(2026, 10, 5, 5, 0, tzinfo=UTC)  # понедельник
LEVELS = {"long_pcts": (-0.01,), "short_pcts": (0.01,), "long_tp": (0.0025,), "short_tp": (-0.0025,)}


def bars(rates, contracts=None):
    """Бары движка: спот 100, raw = rate, fair 0."""
    rows = []
    for index, rate in enumerate(rates):
        rows.append({
            "ts": BASE + timedelta(hours=index),
            "contract": contracts[index] if contracts else "A",
            "raw": rate,
            "rate": rate,
            "spot": 100.0,
            "fair": 0.0,
            "future": 100.0 + rate,
            "perp": 100.0,
        })
    return rows


class EngineTests(SimpleTestCase):
    def test_short_enters_on_level_and_exits_on_take(self):
        _points, trades, opened = run(bars([0.0, 0.5, 1.2, 0.3, -0.3]), [], **LEVELS)
        self.assertIsNone(opened)
        self.assertEqual(len(trades), 1)
        trade = trades[0]
        self.assertEqual((trade["side"], trade["reason"], trade["n"]), ("SHORT", "tp", 1))
        self.assertEqual(trade["entry"], BASE + timedelta(hours=2))
        self.assertEqual(trade["exit"], BASE + timedelta(hours=4))
        self.assertAlmostEqual(trade["price"], 1500.0)
        self.assertAlmostEqual(trade["entry_spread"], 1.2)
        self.assertAlmostEqual(trade["exit_spread"], -0.3)

    def test_tp_all_closes_whole_size_and_points_split_pnl(self):
        # Шорт 2 ед. (1 % и 1.5 %), тейки −0.25 % и −0.6 %: без tp_all второй ждёт −0.6, спред туда не дойдёт.
        levels = {"long_pcts": (-0.01,), "short_pcts": (0.01, 0.015), "long_tp": (0.0025,), "short_tp": (-0.0025, -0.006)}
        rates = [0.0, 1.2, 1.6, 0.5, -0.3, -0.2]
        _points, trades, opened = run(bars(rates), [], **levels)
        self.assertEqual(([trade["n"] for trade in trades], opened["n"]), ([1], 1))
        points, trades, opened = run(bars(rates), [], tp_all=True, **levels)
        self.assertEqual(([trade["n"] for trade in trades], opened), ([2], None))
        # Части PnL: контанго = equity − fund + fee, комиссии — с начала контракта.
        last = points[-1]
        self.assertGreater(last["fee"], 0)
        self.assertEqual(last["fund"], 0)
        self.assertAlmostEqual(last["equity"] - last["fund"] + last["fee"], trades[0]["price"], places=6)

    def test_points_carry_funding_share(self):
        day = BASE.date()
        rates = [0.0, 1.2] + [1.1] * 20  # шорт держится через 20:00 UTC
        points, _trades, _opened = run(bars(rates), [(day, 7.0)], **LEVELS)
        self.assertAlmostEqual(points[-1]["fund"], -7.0)

    def test_last_bar_keeps_position_open(self):
        points, trades, opened = run(bars([0.0, 0.5, 1.2, 1.1]), [], **LEVELS)
        self.assertEqual(trades, [])
        self.assertEqual((opened["side"], opened["n"]), ("SHORT", 1))
        self.assertAlmostEqual(opened["price"], 100.0)
        self.assertEqual(points[-1]["marker"], "S")

    def test_roll_closes_before_quiet_zone(self):
        rates = [0.0, 0.5, 1.2] + [1.1] * 47
        contracts = ["A"] * 40 + ["B"] * 10
        _points, trades, opened = run(bars(rates, contracts), [], **LEVELS)
        self.assertIsNone(opened)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["reason"], "roll")
        self.assertEqual(trades[0]["exit"], BASE + timedelta(hours=40 - 26))

    def test_fair_spread(self):
        self.assertAlmostEqual(fair_spread(12.0, 16.0, 1.5, 73), 12.0 * 0.145 * 0.2)


class PricedTests(SimpleTestCase):
    def bar(self, raw_open):
        return SimpleNamespace(
            raw_spread=Decimal("0.3"), spread_rate=Decimal("0.1"),
            raw_open=raw_open, rate_open=None if raw_open is None else Decimal("-0.1"),
        )

    def test_bases(self):
        bar = self.bar(Decimal("0.2"))
        self.assertEqual(priced(bar, "close"), (0.3, 0.1))
        self.assertEqual(priced(bar, "open"), (0.2, -0.1))
        raw, rate = priced(bar, "mid")
        self.assertAlmostEqual(raw, 0.25)
        self.assertAlmostEqual(rate, 0.0)

    def test_old_bar_without_open_falls_back_to_close(self):
        self.assertEqual(priced(self.bar(None), "mid"), (0.3, 0.1))


def make_cny(hours=5):
    """CNY: вечный, спот, CRZ2026 и часы с BASE. future = perp + 0.3, на открытии + 0.2."""
    pair = Pair.objects.get(code="CNY")
    perp = Instrument.objects.create(pair=pair, code="CNYRUBF", finam_symbol="CNYRUBF@RTSX", kind="perp")
    spot = Instrument.objects.create(pair=pair, code="CNYRUB_TOM", finam_symbol="CNYRUB_TOM@MISX", kind="spot")
    future = Instrument.objects.create(
        pair=pair, code="CRZ2026", finam_symbol="CRZ6@RTSX", kind="future",
        listed_at=datetime(2026, 9, 17, 20, 50, tzinfo=UTC),
        roll_at=datetime(2026, 12, 17, 20, 50, tzinfo=UTC),
    )
    RateDay.objects.create(date=BASE.date() - timedelta(days=4), ruonia=Decimal("16"), shibor=Decimal("1.5"))
    for index in range(hours):
        ts = BASE + timedelta(hours=index)
        opened = Decimal("11.90") + Decimal("0.01") * index
        closed = Decimal("12.00") + Decimal("0.01") * index
        candle(perp, ts, opened, closed)
        candle(spot, ts, Decimal("11.90"), Decimal("11.95"))
        candle(future, ts, opened + Decimal("0.2"), closed + Decimal("0.3"))
    return pair, future


def candle(instrument, ts, opened, closed):
    Candle.objects.update_or_create(
        instrument=instrument, ts=ts,
        defaults={"open": opened, "high": max(opened, closed), "low": min(opened, closed), "close": closed},
    )


class RebuildTests(TestCase):
    def setUp(self):
        self.pair, self.future = make_cny()

    def test_close_and_open_variants(self):
        self.assertEqual(rebuild.rebuild_spread("CNY"), 5)
        bar = SpreadBar.objects.get(pair=self.pair, ts=BASE)
        days = (date_of(self.future.roll_at) - BASE.date()).days
        self.assertEqual(bar.days_left, days)
        self.assertAlmostEqual(float(bar.raw_spread), 0.3, places=6)
        self.assertAlmostEqual(float(bar.raw_open), 0.2, places=6)
        self.assertAlmostEqual(float(bar.spread_rate), 0.3 - fair_spread(11.95, 16, 1.5, days), places=5)
        self.assertAlmostEqual(float(bar.rate_open), 0.2 - fair_spread(11.90, 16, 1.5, days), places=5)

    def test_tail_rebuild_keeps_older_bars(self):
        rebuild.rebuild_spread("CNY")
        first = SpreadBar.objects.get(pair=self.pair, ts=BASE)
        moved = BASE + timedelta(hours=3)
        perp_close = Decimal("12.03")
        candle(self.future, moved, Decimal("12.13"), perp_close + Decimal("0.5"))
        self.assertEqual(rebuild.rebuild_spread("CNY", since=moved), 2)
        self.assertEqual(SpreadBar.objects.filter(pair=self.pair).count(), 5)
        self.assertEqual(SpreadBar.objects.get(pair=self.pair, ts=BASE).id, first.id)
        self.assertAlmostEqual(float(SpreadBar.objects.get(pair=self.pair, ts=moved).raw_spread), 0.5, places=6)

    def test_flush_rebuilds_marked_pair_and_its_triangles(self):
        rebuild._dirty.clear()
        rebuild.mark_dirty("CNY", BASE + timedelta(hours=2))
        rebuild.mark_dirty("CNY", BASE + timedelta(hours=1))
        self.assertEqual(rebuild.flush_dirty(), {"CNY": 4})
        self.assertEqual(rebuild.flush_dirty(), {})
        rebuild.mark_dirty("USD", BASE)
        self.assertEqual(set(rebuild.flush_dirty()), {"USD", "TRIGD", "TRISV", "TRIGL"})


def date_of(ts):
    return ts.astimezone(UTC).date()


# Склейка SiZ2026 — третий четверг декабря, 17.12.2026 20:50 UTC.
BEFORE_ROLL = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
AFTER_ROLL = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


def make_quarters(pair, root, prices):
    """Кварталы U2026…M2027 с окнами склеек. prices: {буква и год: [(час, open, close)]}."""
    from market.roll import quarter_points
    rows = quarter_points(root, datetime(2026, 7, 1, tzinfo=UTC), datetime(2027, 4, 1, tzinfo=UTC))
    found = {}
    for row in rows:
        found[row["code"]] = Instrument.objects.create(
            pair=pair, code=row["code"], finam_symbol=row["secid"] + "@RTSX", kind="future",
            listed_at=row["listed_at"], roll_at=row["roll_at"],
        )
    for code, items in prices.items():
        for ts, opened, closed in items:
            candle(found[root + code], ts, Decimal(opened), Decimal(closed))
    return found


def make_usd():
    """USD с кварталами Si и календарь SICAL. Секонд − фронт: 2.3 до склейки, 2.2 после."""
    usd = Pair.objects.create(
        code="USD", title="доллар", future_root="Si", perp_code="USDRUBF", perp_symbol="USDRUBF@RTSX",
        spot_code="USDRUB_TOM", spot_symbol="USD000UTSTOM@MISX", foreign_source="DFEDTARU", future_scale=1000,
    )
    spot = Instrument.objects.create(pair=usd, code="USDRUB_TOM", finam_symbol="USD000UTSTOM@MISX", kind="spot")
    for ts in (BEFORE_ROLL, AFTER_ROLL):
        candle(spot, ts, Decimal("94"), Decimal("95"))
    RateDay.objects.create(date=date_of(BEFORE_ROLL) - timedelta(days=3), ruonia=Decimal("16"), dfedtaru=Decimal("4"))
    quarters = make_quarters(usd, "Si", {
        "Z2026": [(BEFORE_ROLL, "95000", "95500")],
        "H2027": [(BEFORE_ROLL, "97000", "97800"), (AFTER_ROLL, "97100", "97900")],
        "M2027": [(AFTER_ROLL, "99000", "100100")],
    })
    calendar = Pair.objects.create(
        code="SICAL", title="Si: секонд − фронт", base="USD", future_root="Si", perp_code="", perp_symbol="",
        spot_code="USDRUB_TOM", spot_symbol="", foreign_source="CAL", future_scale=1000,
    )
    return usd, calendar, quarters


class CalendarTests(TestCase):
    def setUp(self):
        rebuild._dirty.clear()
        self.usd, self.pair, self.quarters = make_usd()

    def test_second_minus_front_and_switch_after_roll(self):
        self.assertEqual(rebuild.rebuild_spread("SICAL"), 2)
        before = SpreadBar.objects.get(pair=self.pair, ts=BEFORE_ROLL)
        after = SpreadBar.objects.get(pair=self.pair, ts=AFTER_ROLL)
        self.assertEqual(before.contract.code, "SiZ2026")
        self.assertEqual(after.contract.code, "SiH2027")
        self.assertAlmostEqual(float(before.raw_spread), 2.3, places=6)
        self.assertAlmostEqual(float(before.raw_open), 2.0, places=6)
        self.assertAlmostEqual(float(after.raw_spread), 2.2, places=6)
        self.assertEqual(before.days_left, 1)
        tenor = (date_of(self.quarters["SiH2027"].roll_at) - date_of(self.quarters["SiZ2026"].roll_at)).days
        self.assertEqual(tenor, 91)
        self.assertAlmostEqual(float(before.fair), 95 * (16 - 4) / 100 * tenor / 365, places=5)
        self.assertAlmostEqual(float(before.spread_rate), 2.3 - float(before.fair), places=5)
        self.assertAlmostEqual(float(before.rate_open), 2.0 - 94 * 0.12 * tenor / 365, places=5)

    def test_tail_and_flush_follow_base(self):
        rebuild.rebuild_spread("SICAL")
        candle(self.quarters["SiM2027"], AFTER_ROLL, Decimal("99000"), Decimal("100300"))
        rebuild.mark_dirty("USD", AFTER_ROLL)
        done = rebuild.flush_dirty()
        self.assertEqual(done["SICAL"], 1)
        self.assertEqual(SpreadBar.objects.filter(pair=self.pair).count(), 2)
        self.assertAlmostEqual(float(SpreadBar.objects.get(pair=self.pair, ts=AFTER_ROLL).raw_spread), 2.4, places=6)

    def test_strategy_runs_without_funding(self):
        from strategy.runner import funding_of, pass_pair
        rebuild.rebuild_spread("SICAL")
        self.assertEqual(funding_of(self.pair), ([], "daily"))
        points, _trades, _opened = pass_pair(self.pair)
        self.assertEqual([point["contract"] for point in points], ["SiZ2026", "SiH2027"])


class TriangleSecondsTests(TestCase):
    def test_gold_triangle_on_seconds(self):
        make_usd()
        gold = Pair.objects.create(
            code="GOLD", title="золото", future_root="GL", perp_code="GLDRUBF", perp_symbol="GLDRUBF@RTSX",
            spot_code="GLDRUBF", spot_symbol="GLDRUBF@RTSX", foreign_source="NONE", lot=1,
        )
        perp = Instrument.objects.create(pair=gold, code="GLDRUBF", finam_symbol="GLDRUBF@RTSX", kind="perp")
        candle(perp, BEFORE_ROLL, Decimal("9000"), Decimal("9100"))
        tri = Pair.objects.create(
            code="TRIGD", title="GD + SI − GLDRUBF", future_root="GD", perp_code="GLDRUBF", perp_symbol="",
            spot_code="SI", spot_symbol="", foreign_source="TRI", lot=1,
        )
        make_quarters(tri, "GD", {
            "Z2026": [(BEFORE_ROLL, "2900", "2950")],
            "H2027": [(BEFORE_ROLL, "2930", "2990")],
        })
        seconds = Pair.objects.create(
            code="TRIGD2", title="GD2 + SI2 − GLDRUBF", base="TRIGD", future_root="GD", perp_code="GLDRUBF",
            perp_symbol="", spot_code="SI", spot_symbol="", foreign_source="TRI", lot=1,
        )
        self.assertEqual(rebuild.rebuild_spread("TRIGD2"), 1)
        bar = SpreadBar.objects.get(pair=seconds, ts=BEFORE_ROLL)
        self.assertEqual(bar.contract.code, "GDZ2026")
        self.assertEqual(bar.days_left, 1)
        days = (datetime(2027, 3, 18).date() - date_of(BEFORE_ROLL)).days
        raw, fair, cleaned = rebuild._tri_values(2990, 97.8, 9100, 16.0, 4.0, days)
        self.assertAlmostEqual(float(bar.raw_spread), raw, places=5)
        self.assertAlmostEqual(float(bar.fair), fair, places=5)
        self.assertAlmostEqual(float(bar.spread_rate), cleaned, places=5)
        rebuild.rebuild_spread("TRIGD")
        front = SpreadBar.objects.get(pair=tri, ts=BEFORE_ROLL)
        self.assertAlmostEqual(float(front.raw_spread), rebuild._tri_values(2950, 95.5, 9100, 16.0, 4.0, 1)[0], places=5)
        rebuild._dirty.clear()
        rebuild.mark_dirty("USD", BEFORE_ROLL)
        self.assertIn("TRIGD2", rebuild.flush_dirty())


# BZF2027 истекает 30.11.2026 (понедельник), окно BRZ2026/BZF2027 до 20:50 UTC.
BRENT_FRONT = datetime(2026, 11, 23, 10, 0, tzinfo=UTC)
BRENT_LAST = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
BRENT_NEXT = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def make_brent():
    """BRNYMEX с окнами ноября и декабря. raw: 0.12, 0.05 и −0.03 в следующем окне."""
    from market.brent import ensure_window, windows
    pair = Pair.objects.create(
        code="BRNYMEX", title="BR MOEX − BZ NYMEX", future_root="BR", perp_code="", perp_symbol="",
        spot_code="", spot_symbol="", foreign_source="NYMEX", quote="USD",
    )
    legs = {}
    for row in windows(datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 5, tzinfo=UTC)):
        ensure_window(pair, row)
        legs[row["code"]] = Instrument.objects.get(code=row["code"])
        legs[row["nymex_code"]] = Instrument.objects.get(code=row["nymex_code"])
    prices = {
        "BRZ2026": [(BRENT_FRONT, "70.10", "70.32"), (BRENT_FRONT + timedelta(hours=1), "70.30", "70.40"),
                    (datetime(2026, 11, 28, 10, 0, tzinfo=UTC), "70", "70"), (BRENT_LAST, "71", "71.05"),
                    (BRENT_NEXT, "71", "71")],
        "BZF2027": [(BRENT_FRONT, "70.00", "70.20"), (datetime(2026, 11, 28, 10, 0, tzinfo=UTC), "69", "69"),
                    (BRENT_LAST, "71", "71.00")],
        "BRF2027": [(BRENT_NEXT, "72.00", "71.97")],
        "BZG2027": [(BRENT_NEXT, "72.00", "72.00")],
    }
    for code, items in prices.items():
        for ts, opened, closed in items:
            candle(legs[code], ts, Decimal(opened), Decimal(closed))
    return pair, legs


class BrentTests(TestCase):
    def setUp(self):
        self.pair, self.legs = make_brent()
        rebuild.rebuild_spread("BRNYMEX")

    def test_only_hours_where_both_legs_trade(self):
        bars = list(SpreadBar.objects.filter(pair=self.pair).order_by("ts"))
        # Час только с BR, суббота и BR после экспирации BZ пропущены.
        self.assertEqual([bar.ts for bar in bars], [BRENT_FRONT, BRENT_LAST, BRENT_NEXT])
        first = bars[0]
        self.assertAlmostEqual(float(first.raw_spread), 0.12, places=6)
        self.assertAlmostEqual(float(first.raw_open), 0.10, places=6)
        self.assertAlmostEqual(float(first.spread_rate), 0.12, places=6)
        self.assertEqual(float(first.fair), 0.0)
        self.assertAlmostEqual(float(first.spot), 70.20, places=6)
        self.assertEqual(first.days_left, 7)

    def test_switches_to_next_month_after_bz_expiry(self):
        last, nxt = SpreadBar.objects.filter(pair=self.pair, ts__in=[BRENT_LAST, BRENT_NEXT]).order_by("ts")
        self.assertEqual((last.contract.code, last.days_left), ("BRZ2026", 1))
        self.assertEqual(nxt.contract.code, "BRF2027")
        self.assertAlmostEqual(float(nxt.raw_spread), -0.03, places=6)
        self.assertEqual(nxt.days_left, 29)  # до 30.12: 31.12 Мосбиржа не работает

    def test_tail_rebuild_matches_full(self):
        full = list(SpreadBar.objects.filter(pair=self.pair).order_by("ts").values_list("ts", "raw_spread"))
        rebuild.rebuild_spread("BRNYMEX", since=BRENT_LAST)
        tail = list(SpreadBar.objects.filter(pair=self.pair).order_by("ts").values_list("ts", "raw_spread"))
        self.assertEqual(full, tail)

    def test_long_enters_without_sign_rule(self):
        # fair = 0, знаки rate и raw равны: общее правило лонг бы не пустило.
        rates = [0.0, -0.5, -1.2, -0.5, 0.3]
        _points, blocked, _opened = run(bars(rates), [], **LEVELS)
        self.assertEqual(blocked, [])
        _points, trades, _opened = run(bars(rates), [], long_needs_sign=False, min_spread=0.0, **LEVELS)
        self.assertEqual([trade["side"] for trade in trades], ["LONG"])
        self.assertEqual(entry_rules(self.pair), {"long_needs_sign": False, "min_spread": 0.0})


# CNHZ26 и 6EZ26 истекают 14.12.2026 (понедельник, за два рабочих дня до третьей среды).
CROSS_TS = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)  # четверг
CROSS_SATURDAY = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)


def make_cross():
    """CRCNH с ногами Z2026: CR 12.4, CNH 6.7, Si 82 900 → raw 12.4×6.7×1000 − 82 900 = 180."""
    from market import cross
    usd = Pair.objects.create(code="USD", title="доллар", future_root="Si", perp_code="USDRUBF", perp_symbol="", spot_code="", spot_symbol="", foreign_source="DFEDTARU")
    cny = Pair.objects.get(code="CNY")
    si = Instrument.objects.create(pair=usd, code="SiZ2026", finam_symbol="SiZ6@RTSX", kind="future")
    cr = Instrument.objects.create(pair=cny, code="CRZ2026.T", finam_symbol="CRZ6@RTSX", kind="future")
    pair = Pair.objects.create(code="CRCNH", title="CR × CNH − Si", future_root="CR", perp_code="", perp_symbol="", spot_code="", spot_symbol="", foreign_source="CMEFX", lot=1)
    cross.ensure(pair, datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 20, tzinfo=UTC))
    cnh = Instrument.objects.get(code="CNHZ2026")
    for ts in (CROSS_TS, CROSS_SATURDAY):
        candle(cr, ts, Decimal("12.40"), Decimal("12.40"))
        candle(cnh, ts, Decimal("6.70"), Decimal("6.70"))
        candle(si, ts, Decimal("82800"), Decimal("82900"))
    candle(cnh, CROSS_TS + timedelta(hours=1), Decimal("6.71"), Decimal("6.71"))
    return pair, cnh


class CrossTests(TestCase):
    def test_cross_rate_minus_moex_leg_in_points(self):
        pair, cnh = make_cross()
        self.assertEqual(cnh.roll_at, datetime(2026, 12, 14, 14, 0, tzinfo=UTC))
        self.assertEqual(rebuild.rebuild_spread("CRCNH"), 1)
        bar = SpreadBar.objects.get(pair=pair)
        # Суббота и час только с CNH пропущены.
        self.assertEqual(bar.ts, CROSS_TS)
        self.assertAlmostEqual(float(bar.raw_spread), 180.0, places=4)
        self.assertAlmostEqual(float(bar.raw_open), 280.0, places=4)
        self.assertEqual((float(bar.fair), float(bar.spot)), (0.0, 82900.0))
        self.assertEqual(bar.days_left, 4)
        self.assertEqual(entry_rules(pair), {"long_needs_sign": False, "min_spread": 0.0})

    def test_cme_leg_carries_last_close_into_new_moex_hour(self):
        pair, cnh = make_cross()
        cr = Instrument.objects.get(code="CRZ2026.T")
        si = Instrument.objects.get(code="SiZ2026")
        later, stale = CROSS_TS + timedelta(hours=2), CROSS_TS + timedelta(hours=6)
        for ts in (later, stale):
            candle(cr, ts, Decimal("12.50"), Decimal("12.50"))
            candle(si, ts, Decimal("83000"), Decimal("83000"))
        self.assertEqual(rebuild.rebuild_spread("CRCNH"), 2)
        bars = {bar.ts: bar for bar in SpreadBar.objects.filter(pair=pair)}
        # Через 2 часа CNH ещё без сделки — последнее закрытие 6.71 (час CROSS_TS + 1).
        self.assertAlmostEqual(float(bars[later].raw_spread), 12.5 * 6.71 * 1000 - 83000, places=3)
        self.assertAlmostEqual(float(bars[later].foreign_rate), 6.71, places=6)
        # Через 5 часов после последней сделки CNH — дольше CROSS_FILL, час пропущен.
        self.assertNotIn(stale, bars)
        # Пришла свеча CNH — пересчёт хвоста берёт факт.
        candle(cnh, later, Decimal("6.72"), Decimal("6.72"))
        rebuild.rebuild_spread("CRCNH", since=later)
        self.assertAlmostEqual(float(SpreadBar.objects.get(pair=pair, ts=later).raw_spread), 12.5 * 6.72 * 1000 - 83000, places=3)

    def test_moex_leg_rebuilds_cross(self):
        make_cross()
        rebuild._dirty.clear()
        rebuild.mark_dirty("USD", CROSS_TS)
        self.assertIn("CRCNH", rebuild.flush_dirty())


NG_TS = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)


class ListedSpreadTests(TestCase):
    def test_ng_calendar_is_one_quote_with_absolute_levels(self):
        from market import ngcal
        from charts.views import _levels
        pair = Pair.objects.create(code="NGCAL", title="NG", future_root="NG", perp_code="", perp_symbol="", spot_code="", spot_symbol="", foreign_source="LISTED", lot=100, quote="USD")
        ngcal.ensure(pair, datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 20, tzinfo=UTC))
        spread = Instrument.objects.get(code="NGX6NGZ6")
        self.assertEqual(spread.finam_symbol, "NGX6NGZ6@RTSX")
        # Ног календарь не заводит: цена инструмента и есть спред.
        self.assertFalse(Instrument.objects.filter(code="NGX2026").exists())
        candle(spread, NG_TS - timedelta(hours=1), Decimal("-0.30"), Decimal("-0.31"))
        candle(spread, NG_TS, Decimal("-0.31"), Decimal("-0.35"))
        self.assertEqual(rebuild.rebuild_spread("NGCAL"), 2)
        bars = list(SpreadBar.objects.filter(pair=pair).order_by("ts"))
        self.assertAlmostEqual(float(bars[1].raw_spread), -0.35, places=6)
        self.assertAlmostEqual(float(bars[1].raw_open), -0.31, places=6)
        self.assertEqual((float(bars[0].spot), float(bars[0].fair)), (1.0, 0.0))
        # Уровни абсолютные: 0.07 — это 0.07 $/MMBtu, а не 7 % цены.
        Pair.objects.filter(pk=pair.pk).update(short_levels={"signed": True, "values": [0.07]})
        pair.refresh_from_db()
        payload = _levels(pair)
        self.assertTrue(payload["absolute"])
        self.assertAlmostEqual(payload["short"][0], 0.07, places=9)


class TriangleSpotTests(TestCase):
    def test_spot_gold_instead_of_perpetual(self):
        make_usd()
        gold = Pair.objects.create(
            code="GOLD", title="золото", future_root="GL", perp_code="GLDRUBF", perp_symbol="GLDRUBF@RTSX",
            spot_code="GLDRUB_TOM", spot_symbol="GLDRUB_TOM@MISX", foreign_source="NONE", lot=1,
        )
        perp = Instrument.objects.create(pair=gold, code="GLDRUBF", finam_symbol="GLDRUBF@RTSX", kind="perp")
        spot = Instrument.objects.create(pair=gold, code="GLDRUB_TOM", finam_symbol="GLDRUB_TOM@MISX", kind="spot")
        candle(perp, BEFORE_ROLL, Decimal("9000"), Decimal("9100"))
        candle(spot, BEFORE_ROLL, Decimal("9050"), Decimal("9080"))
        tri = Pair.objects.create(
            code="TRIGD", title="GD + SI − GLDRUBF", future_root="GD", perp_code="GLDRUBF", perp_symbol="",
            spot_code="SI", spot_symbol="", foreign_source="TRI", lot=1,
        )
        make_quarters(tri, "GD", {"Z2026": [(BEFORE_ROLL, "2900", "2950")]})
        spot_tri = Pair.objects.create(
            code="TRIGDS", title="GD + SI − GLDRUB_TOM", future_root="GD", perp_code="GLDRUB_TOM", perp_symbol="",
            spot_code="SI", spot_symbol="", foreign_source="TRI", lot=1,
        )
        self.assertEqual(rebuild.rebuild_spread("TRIGDS"), 1)
        rebuild.rebuild_spread("TRIGD")
        on_spot = SpreadBar.objects.get(pair=spot_tri)
        on_perp = SpreadBar.objects.get(pair=tri)
        self.assertAlmostEqual(float(on_spot.raw_spread), rebuild._tri_values(2950, 95.5, 9080, 16.0, 4.0, 1)[0], places=5)
        self.assertAlmostEqual(float(on_perp.raw_spread), rebuild._tri_values(2950, 95.5, 9100, 16.0, 4.0, 1)[0], places=5)
        self.assertEqual(on_spot.contract.code, "GDZ2026")
        from strategy.runner import funding_of
        self.assertEqual(funding_of(spot_tri), ([], "daily"))
        self.assertEqual(spot_tri.quarters_code, "TRIGD")
        rebuild._dirty.clear()
        rebuild.mark_dirty("GOLD", BEFORE_ROLL)
        self.assertIn("TRIGDS", rebuild.flush_dirty())

    def test_spot_silver_pair_from_command(self):
        from io import StringIO
        from django.core.management import call_command
        make_usd()
        # Серебро заведено со спотом = вечный: команда переводит его на SLVRUB_TOM@MISX.
        silver = Pair.objects.create(
            code="SILVER", title="серебро", future_root="S2", perp_code="SLVRUBF", perp_symbol="SLVRUBF@RTSX",
            spot_code="SLVRUBF", spot_symbol="SLVRUBF@RTSX", foreign_source="NONE", lot=100,
        )
        perp = Instrument.objects.create(pair=silver, code="SLVRUBF", finam_symbol="SLVRUBF@RTSX", kind="perp")
        trisv = Pair.objects.create(
            code="TRISV", title="SV + SI − SLVRUBF", future_root="SV", perp_code="SLVRUBF", perp_symbol="",
            spot_code="SI", spot_symbol="", foreign_source="TRI", lot=10,
            long_levels={"signed": True, "values": [-0.004]},
        )
        make_quarters(trisv, "SV", {"Z2026": [(BEFORE_ROLL, "38", "38.5")]})
        call_command("add_trisvs", stdout=StringIO())
        silver.refresh_from_db()
        self.assertEqual((silver.spot_code, silver.spot_symbol), ("SLVRUB_TOM", "SLVRUB_TOM@MISX"))
        spot = Instrument.objects.get(code="SLVRUB_TOM")
        self.assertEqual((spot.kind, spot.pair.code), ("spot", "SILVER"))
        pair = Pair.objects.get(code="TRISVS")
        self.assertEqual((pair.perp_code, pair.lot, pair.quarters_code, pair.long_levels["values"], pair.viewer),
                         ("SLVRUB_TOM", 10, "TRISV", [], True))
        candle(perp, BEFORE_ROLL, Decimal("118"), Decimal("119"))
        candle(spot, BEFORE_ROLL, Decimal("118.5"), Decimal("118.8"))
        self.assertEqual(rebuild.rebuild_spread("TRISVS"), 1)
        bar = SpreadBar.objects.get(pair=pair)
        # Третья нога — спот 118.8, а не вечный 119.
        self.assertAlmostEqual(float(bar.raw_spread), rebuild._tri_values(38.5, 95.5, 118.8, 16.0, 4.0, 1)[0], places=5)
        self.assertEqual(bar.contract.code, "SVZ2026")
        from strategy.runner import funding_of
        self.assertEqual(funding_of(pair), ([], "daily"))
        rebuild._dirty.clear()
        rebuild.mark_dirty("SILVER", BEFORE_ROLL)
        self.assertIn("TRISVS", rebuild.flush_dirty())


class GasNymexTests(TestCase):
    def test_moex_minus_nymex_next_month_with_own_moex_leg(self):
        from market import ngnymex
        start, end = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 20, tzinfo=UTC)
        pair = Pair.objects.create(code="NGNYMEX", title="NG MOEX − NG NYMEX", future_root="NG", perp_code="", perp_symbol="", spot_code="", spot_symbol="", foreign_source="NGNYM", lot=100, quote="USD")
        ngnymex.ensure(pair, start, end)
        window = Instrument.objects.get(code="NGX2026-NYM")
        moex = Instrument.objects.get(code="NGX2026")
        # Нога Мосбиржи — своя у NGNYMEX, с тем же окном.
        self.assertEqual((window.finam_symbol, moex.finam_symbol, moex.pair.code, moex.kind),
                         ("NGZ26@XNYM", "NGX6@RTSX", "NGNYMEX", "foreign"))
        self.assertEqual(moex.roll_at, window.roll_at)
        self.assertEqual(window.roll_at, datetime(2026, 11, 30, 20, 50, tzinfo=UTC))
        candle(moex, NG_TS, Decimal("3.40"), Decimal("3.45"))
        candle(window, NG_TS, Decimal("3.38"), Decimal("3.41"))
        candle(window, NG_TS + timedelta(hours=1), Decimal("3.40"), Decimal("3.42"))
        self.assertEqual(rebuild.rebuild_spread("NGNYMEX"), 1)
        bar = SpreadBar.objects.get(pair=pair)
        self.assertAlmostEqual(float(bar.raw_spread), 0.04, places=6)
        self.assertAlmostEqual(float(bar.raw_open), 0.02, places=6)
        self.assertEqual((float(bar.fair), float(bar.spot)), (0.0, 3.41))
        rebuild._dirty.clear()
        rebuild.mark_dirty("NGNYMEX", NG_TS)
        self.assertEqual(rebuild.flush_dirty(), {"NGNYMEX": 1})

    def test_second_pair_takes_next_contracts_of_both_legs(self):
        from market import ngnymex
        from charts.views import _labels
        from django.core.management import call_command
        start, end = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 20, tzinfo=UTC)
        base = Pair.objects.create(code="NGNYMEX", title="NG MOEX − NG NYMEX", future_root="NG", perp_code="", perp_symbol="", spot_code="", spot_symbol="", foreign_source="NGNYM", lot=100, quote="USD")
        ngnymex.ensure(base, start, end)
        call_command("add_seconds", stdout=StringIO())
        second = Pair.objects.get(code="NGNYMEX2")
        self.assertEqual((second.base, second.foreign_source), ("NGNYMEX", "NGNYM"))
        # В окне ноября (NGX6 ↔ NGZ26) второй спред — NGZ6 (NGZ2026) минус NGF27 (окно NGZ2026-NYM).
        moex_next = Instrument.objects.get(code="NGZ2026")
        nymex_next = Instrument.objects.get(code="NGZ2026-NYM")
        self.assertEqual((moex_next.finam_symbol, nymex_next.finam_symbol), ("NGZ6@RTSX", "NGF27@XNYM"))
        candle(Instrument.objects.get(code="NGX2026"), NG_TS, Decimal("3.40"), Decimal("3.45"))
        candle(Instrument.objects.get(code="NGX2026-NYM"), NG_TS, Decimal("3.38"), Decimal("3.41"))
        candle(moex_next, NG_TS, Decimal("3.70"), Decimal("3.75"))
        candle(nymex_next, NG_TS, Decimal("3.60"), Decimal("3.62"))
        self.assertEqual(rebuild.rebuild_spread("NGNYMEX2"), 1)
        bar = SpreadBar.objects.get(pair=second)
        self.assertAlmostEqual(float(bar.raw_spread), 0.13, places=6)
        self.assertAlmostEqual(float(bar.raw_open), 0.10, places=6)
        # Окно и склейка — фронта, ноги не переехали к NGNYMEX2.
        self.assertEqual(bar.contract.code, "NGX2026-NYM")
        self.assertEqual(Instrument.objects.filter(pair=second).count(), 0)
        self.assertEqual(_labels(second, ["NGX2026-NYM"]), {"NGX2026-NYM": "NGZ6/NGF27"})
        self.assertEqual(ngnymex.front_symbols(second, NG_TS), ["NGF27@XNYM", "NGZ6@RTSX"])
        self.assertEqual(Instrument.objects.filter(pair=second).count(), 0)
        rebuild._dirty.clear()
        rebuild.mark_dirty("NGNYMEX", NG_TS)
        self.assertEqual(rebuild.flush_dirty(), {"NGNYMEX": 1, "NGNYMEX2": 1})


class HistoryBarsTests(TestCase):
    """Режим истории аналитики: окна перекрываются, в базу ничего не пишется."""

    def test_quarter_pair_gets_bars_of_next_quarter_before_its_window(self):
        usd, _calendar, quarters = make_usd()
        perp = Instrument.objects.create(pair=usd, code="USDRUBF", finam_symbol="USDRUBF@RTSX", kind="perp")
        candle(perp, BEFORE_ROLL, Decimal("95"), Decimal("95.2"))
        candle(perp, AFTER_ROLL, Decimal("95"), Decimal("95.3"))
        self.assertEqual(rebuild.rebuild_spread("USD"), 2)
        stored = SpreadBar.objects.filter(pair=usd).count()
        rows = rebuild.history_bars(usd)
        self.assertEqual(SpreadBar.objects.filter(pair=usd).count(), stored)
        by_contract = {(row.ts, row.contract.code): row for row in rows}
        # До склейки SiZ2026 есть и бар SiH2027: за два квартала до своей склейки он уже в истории.
        self.assertIn((BEFORE_ROLL, "SiZ2026"), by_contract)
        early = by_contract[(BEFORE_ROLL, "SiH2027")]
        self.assertAlmostEqual(float(early.raw_spread), 97.8 - 95.2, places=6)
        self.assertGreater(early.days_left, 80)
        self.assertEqual(rebuild.history_span(usd), rebuild.HISTORY_QUARTERLY)


class GasLegOwnerTests(TestCase):
    def test_fix_moves_legs_to_gas_pair(self):
        from io import StringIO
        from django.core.management import call_command
        from market import ngcal
        gas = Pair.objects.create(code="NGNYMEX", title="NG − NYMEX", future_root="NG", perp_code="", perp_symbol="", spot_code="", spot_symbol="", foreign_source="NGNYM", lot=100)
        calendar = Pair.objects.create(code="NGCAL", title="NG", future_root="NG", perp_code="", perp_symbol="", spot_code="", spot_symbol="", foreign_source="LISTED", lot=100, quote="USD")
        # Как после старого import_tv: одна нога у календаря, другая у NGNYMEX без окна.
        old = Instrument.objects.create(pair=calendar, code="NGX2026", finam_symbol="NGX6@RTSX", kind="foreign")
        Instrument.objects.create(pair=gas, code="NGF2025", finam_symbol="NGF5@RTSX", kind="foreign")
        ngcal.ensure(calendar, datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 11, 20, tzinfo=UTC))
        spread = Instrument.objects.get(code="NGX6NGZ6")
        candle(old, NG_TS, Decimal("3.40"), Decimal("3.45"))
        candle(spread, NG_TS, Decimal("-0.31"), Decimal("-0.35"))
        out = StringIO()
        call_command("fix_ng_legs", "--dry-run", stdout=out)
        self.assertIn("у NGCAL: NGX2026", out.getvalue())
        self.assertIn("у NGNYMEX: NGF2025 (без окна)", out.getvalue())
        call_command("fix_ng_legs", stdout=StringIO())
        old.refresh_from_db()
        early = Instrument.objects.get(code="NGF2025")
        self.assertEqual((old.pair, early.pair), (gas, gas))
        self.assertEqual(early.roll_at, datetime(2025, 1, 31, 20, 50, tzinfo=UTC))
        # Календарю ноги не нужны: он строится из своей котировки.
        self.assertEqual(rebuild.rebuild_spread("NGCAL"), 1)
        self.assertAlmostEqual(float(SpreadBar.objects.get(pair=calendar).raw_spread), -0.35, places=6)


class CryptoMonthlyTests(TestCase):
    """BT − BTCUSDF: месячные Мосбиржи, склейка в последнюю пятницу 15:00 UTC, fair от ставки ФРС, фандинг вечного."""

    def setUp(self):
        from django.core.management import call_command
        call_command("add_crypto", stdout=StringIO())
        self.pair = Pair.objects.get(code="BTCMOEX")

    def test_monthly_windows_last_friday(self):
        from market.roll import crypto_month_points
        rows = {row["code"]: row for row in crypto_month_points("BT", datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))}
        z = rows["BTZ2026"]
        self.assertEqual((z["secid"], z["listed_at"], z["roll_at"]),
                         ("BTZ6", datetime(2026, 11, 27, 15, 0, tzinfo=UTC), datetime(2026, 12, 25, 15, 0, tzinfo=UTC)))
        self.assertEqual(rows["BTF2027"]["roll_at"], datetime(2027, 1, 29, 15, 0, tzinfo=UTC))

    def test_pairs_and_contracts(self):
        eth = Pair.objects.get(code="ETHMOEX")
        self.assertEqual((self.pair.perp_symbol, self.pair.future_root, eth.future_root, eth.perp_symbol),
                         ("BTCUSDF@RTSX", "BT", "EH", "ETHUSDF@RTSX"))
        self.assertTrue(self.pair.crypto)
        self.assertFalse(self.pair.zero_fair)
        futures = Instrument.objects.filter(pair=self.pair, kind="future")
        self.assertTrue(futures.exists())
        self.assertTrue(all(item.finam_symbol == f"BT{item.code[2]}{item.code[-1]}@RTSX" for item in futures))
        # Вперёд — не дальше трёх месяцев: дальних серий в торгах нет.
        ahead = futures.filter(roll_at__gt=datetime.now(UTC)).count()
        self.assertLessEqual(ahead, 4)

    def test_spread_is_future_minus_perp_with_zero_fair(self):
        future = Instrument.objects.update_or_create(code="BTZ2026", defaults={
            "pair": self.pair, "kind": "future", "finam_symbol": "BTZ6@RTSX",
            "listed_at": datetime(2026, 11, 27, 15, 0, tzinfo=UTC), "roll_at": datetime(2026, 12, 25, 15, 0, tzinfo=UTC)})[0]
        perp = Instrument.objects.get(code="BTCUSDF")
        ts = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)
        RateDay.objects.create(date=ts.date() - timedelta(days=3), ruonia=Decimal("16"), dfedtaru=Decimal("4"))
        candle(perp, ts, Decimal("90000"), Decimal("90100"))
        candle(future, ts, Decimal("90400"), Decimal("90550"))
        self.assertEqual(rebuild.rebuild_spread("BTCMOEX"), 1)
        bar = SpreadBar.objects.get(pair=self.pair)
        self.assertAlmostEqual(float(bar.raw_spread), 450.0, places=4)
        self.assertEqual(bar.days_left, 23)
        # Очищенный = сырой: ставка ФРС в базе есть, но в fair не идёт.
        self.assertEqual(float(bar.fair), 0.0)
        self.assertAlmostEqual(float(bar.spread_rate), 450.0, places=4)
        self.assertEqual(rebuild.history_span(self.pair), rebuild.HISTORY_MONTHLY)

    def test_live_subscribes_monthly_front_and_import_tv_owner(self):
        from market.live import quarter_symbols
        from market.management.commands.import_tv import find_instrument
        self.assertEqual(quarter_symbols(self.pair, datetime(2026, 12, 2, tzinfo=UTC), 1), ["BTZ6@RTSX"])
        Instrument.objects.filter(code="BTX2025").delete()
        instrument, code, make, owner = find_instrument("RUS_BTX2025, 60_abc.csv")
        self.assertEqual((instrument, code, owner), (None, "BTX2025", "BTCMOEX"))
        make()
        made = Instrument.objects.get(code="BTX2025")
        self.assertEqual((made.finam_symbol, made.roll_at), ("BTX5@RTSX", datetime(2025, 11, 28, 15, 0, tzinfo=UTC)))


class CryptoFundingTests(TestCase):
    def test_perp_funding_series_per_coin(self):
        from io import StringIO
        from unittest import mock
        from django.core.management import call_command
        from rates.models import FundingDay
        from strategy.runner import entry_rules, funding_of
        call_command("add_crypto", stdout=StringIO())
        calls = []

        def fake(secid, start, end, lot):
            calls.append((secid, lot))
            return [(datetime(2026, 11, 13).date(), Decimal("12.5") * lot)]

        with mock.patch("rates.funding.fetch_swap", side_effect=fake):
            call_command("sync_funding", "--from", "2025-01-01", "--only", "BTC,ETH", stdout=StringIO())
        self.assertEqual(calls, [("BTCUSDF", Decimal("1")), ("ETHUSDF", Decimal("1"))])
        self.assertEqual(FundingDay.objects.get().swaprate_btc, Decimal("12.5"))
        rows, mode = funding_of(Pair.objects.get(code="BTCMOEX"))
        self.assertEqual((rows, mode), ([(datetime(2026, 11, 13).date(), 12.5)], "daily"))
        # fair = 0: правило знака выключено, но фандинг выше — учитывается.
        self.assertEqual(entry_rules(Pair.objects.get(code="BTCMOEX")), {"long_needs_sign": False, "min_spread": 0.0})


def to_minutes(shift_minutes=(0,)):
    """Часовые свечи тестов → 5-минутки: каждая свеча в ts + сдвиги (минуты)."""
    from market.models import MinuteCandle
    rows = []
    for candle_row in Candle.objects.all():
        for shift in shift_minutes:
            rows.append(MinuteCandle(instrument_id=candle_row.instrument_id, ts=candle_row.ts + timedelta(minutes=shift),
                                     open=candle_row.open, high=candle_row.high, low=candle_row.low, close=candle_row.close))
    MinuteCandle.objects.bulk_create(rows)


class FiveMinuteRebuildTests(TestCase):
    """Тот же пересчёт на MinuteCandle → SpreadBarM5; часовые бары не трогаются."""

    def test_regular_pair_on_five_minutes(self):
        from strategy.models import SpreadBarM5
        make_cny()
        to_minutes((0, 5, 10))
        hourly = rebuild.rebuild_spread("CNY")
        count = rebuild.rebuild_spread("CNY", frame="M5")
        self.assertEqual(count, 3 * hourly)
        self.assertEqual(SpreadBar.objects.count(), hourly)
        first = SpreadBarM5.objects.order_by("ts").first()
        same_hour = SpreadBar.objects.order_by("ts").first()
        self.assertEqual((first.ts, first.raw_spread), (same_hour.ts, same_hour.raw_spread))
        # Хвост: с since переписываются только поздние 5-минутки.
        since = SpreadBarM5.objects.order_by("-ts").first().ts
        self.assertEqual(rebuild.rebuild_spread("CNY", since=since, frame="M5"), 1)
        self.assertEqual(SpreadBarM5.objects.count(), count)

    def test_spot_triangle_fills_spot_only_in_its_session(self):
        from market.models import MinuteCandle
        from strategy.models import SpreadBarM5
        make_usd()
        gold = Pair.objects.create(
            code="GOLD", title="золото", future_root="GL", perp_code="GLDRUBF", perp_symbol="GLDRUBF@RTSX",
            spot_code="GLDRUB_TOM", spot_symbol="GLDRUB_TOM@MISX", foreign_source="NONE", lot=1,
        )
        spot = Instrument.objects.create(pair=gold, code="GLDRUB_TOM", finam_symbol="GLDRUB_TOM@MISX", kind="spot")
        tri = Pair.objects.create(code="TRIGD", title="GD", future_root="GD", perp_code="GLDRUBF", perp_symbol="",
                                  spot_code="SI", spot_symbol="", foreign_source="TRI", lot=1)
        quarters = make_quarters(tri, "GD", {})
        Pair.objects.create(code="TRIGDS", title="GD + SI − GLDRUB_TOM", future_root="GD", perp_code="GLDRUB_TOM",
                            perp_symbol="", spot_code="SI", spot_symbol="", foreign_source="TRI", lot=1)
        si = Instrument.objects.get(code="SiZ2026")
        day = BEFORE_ROLL.replace(hour=0)
        rows = [MinuteCandle(instrument=spot, ts=day.replace(hour=10), open=9050, high=9050, low=9050, close=9080)]
        # GD и Si торгуются в 10:00, 10:05 (спот был в 10:00), 11:30 (спот старше часа), 17:00 (спот закрыт).
        for hour, minute in ((10, 0), (10, 5), (11, 30), (17, 0)):
            ts = day.replace(hour=hour, minute=minute)
            rows.append(MinuteCandle(instrument=quarters["GDZ2026"], ts=ts, open=2950, high=2950, low=2950, close=2950))
            rows.append(MinuteCandle(instrument=si, ts=ts, open=95500, high=95500, low=95500, close=95500))
        MinuteCandle.objects.bulk_create(rows)
        self.assertEqual(rebuild.rebuild_spread("TRIGDS", frame="M5"), 2)
        stamps = list(SpreadBarM5.objects.filter(pair__code="TRIGDS").order_by("ts").values_list("ts", flat=True))
        self.assertEqual(stamps, [day.replace(hour=10), day.replace(hour=10, minute=5)])

    def test_cross_pair_fills_cme_leg_for_an_hour(self):
        from market.models import MinuteCandle
        from strategy.models import SpreadBarM5
        pair, cnh = make_cross()
        cr, si = Instrument.objects.get(code="CRZ2026.T"), Instrument.objects.get(code="SiZ2026")
        rows = [MinuteCandle(instrument=cnh, ts=CROSS_TS, open=6.7, high=6.7, low=6.7, close=6.7)]
        for minutes in (0, 5, 90):
            ts = CROSS_TS + timedelta(minutes=minutes)
            rows += [MinuteCandle(instrument=cr, ts=ts, open=12.4, high=12.4, low=12.4, close=12.4),
                     MinuteCandle(instrument=si, ts=ts, open=82900, high=82900, low=82900, close=82900)]
        MinuteCandle.objects.bulk_create(rows)
        self.assertEqual(rebuild.rebuild_spread("CRCNH", frame="M5"), 2)
        bar = SpreadBarM5.objects.get(pair=pair, ts=CROSS_TS + timedelta(minutes=5))
        self.assertAlmostEqual(float(bar.foreign_rate), 6.7, places=6)

    def test_dirty_five_minutes_separate_from_hours(self):
        rebuild._dirty.clear()
        rebuild._dirty5.clear()
        rebuild.mark_dirty("CNY", BASE, "M5")
        self.assertEqual((rebuild._dirty, list(rebuild._dirty5)), ({}, ["CNY"]))
        rebuild._dirty5.clear()


class TimeframeApiTests(TestCase):
    """/api/spread/?tf=: 5м и 15м из SpreadBarM5, 1ч и 4ч из SpreadBar; на 5м/15м не больше 3 контрактов."""

    def setUp(self):
        from charts import views
        views._spread_cache.clear()
        make_cny(hours=8)
        to_minutes((0, 5, 10))
        rebuild.rebuild_spread("CNY")
        rebuild.rebuild_spread("CNY", frame="M5")

    def body(self, tf, extra=""):
        return self.client.get(f"/api/spread/?pair=CNY&tf={tf}&from=CRZ2026&to=CRZ2026{extra}").json()

    def test_fifteen_minutes_built_from_five(self):
        from strategy.models import SpreadBarM5
        five, fifteen = self.body("M5"), self.body("M15")
        self.assertEqual((five["tf"], len(five["points"])), ("M5", 24))
        self.assertEqual(len(fifteen["points"]), 8)  # 3 пятиминутки → одна 15-минутка
        first = fifteen["points"][0]
        bars = list(SpreadBarM5.objects.filter(pair__code="CNY").order_by("ts")[:3])
        self.assertEqual(first["t"], bars[0].ts.isoformat())
        self.assertAlmostEqual(first["raw"], float(bars[-1].raw_spread), places=6)
        parts = [point["candle"] for point in five["points"][:3]]
        self.assertEqual(first["candle"]["o"], parts[0]["o"])
        self.assertEqual(first["candle"]["c"], parts[-1]["c"])
        self.assertEqual(first["candle"]["h"], max(part["h"] for part in parts))

    def test_four_hours_from_hours(self):
        hours, four = self.body("H1"), self.body("H4")
        self.assertEqual(len(hours["points"]), 8)
        # BASE 05:00 → интервалы 04:00 (05–07), 08:00 (08–11), 12:00 (12).
        self.assertEqual([point["t"][11:16] for point in four["points"]], ["04:00", "08:00", "12:00"])
        self.assertAlmostEqual(four["points"][0]["raw"], hours["points"][2]["raw"], places=6)

    def test_short_frames_keep_three_contracts(self):
        pair = Pair.objects.get(code="CNY")
        base_roll = datetime(2026, 12, 17, 20, 50, tzinfo=UTC)
        codes = []
        for index, code in enumerate(("CRU2025", "CRZ2025", "CRH2026", "CRM2026", "CRU2026")):
            roll = base_roll - timedelta(days=91 * (5 - index))
            Instrument.objects.create(pair=pair, code=code, finam_symbol=f"X{index}@RTSX", kind="future",
                                      roll_at=roll, listed_at=roll - timedelta(days=91))
            codes.append(code)
        body = self.client.get("/api/spread/?pair=CNY&tf=M5&from=CRU2025&to=CRZ2026").json()
        self.assertEqual((body["from"], body["to"]), ("CRM2026", "CRZ2026"))
        hourly = self.client.get("/api/spread/?pair=CNY&tf=H1&from=CRU2025&to=CRZ2026").json()
        self.assertEqual(hourly["from"], "CRU2025")

    def test_strategy_runs_on_frame_with_quiet_zone_in_its_bars(self):
        from unittest import mock
        from charts import frames
        self.assertEqual((frames.quiet_bars("H1"), frames.quiet_bars("M5"), frames.quiet_bars("H4")), (26, 312, 6))
        with mock.patch("strategy.runner.run", wraps=rebuild_run_spy()) as spy:
            self.client.get("/api/spread/?pair=CNY&tf=M15&from=CRZ2026&to=CRZ2026")
        bars, kwargs = spy.call_args[0][0], spy.call_args[1]
        self.assertEqual((len(bars), kwargs["no_trade_bars"]), (8, 104))


def rebuild_run_spy():
    from strategy.engine import run as real
    return real


class CandleTests(TestCase):
    """Свечи графика из свечей ног."""

    def test_currency_bar_uses_its_own_quarter(self):
        from charts.views import _points
        pair, future = make_cny(hours=1)
        rebuild.rebuild_spread("CNY")
        # Секонд торгуется в тот же час по совсем другой цене — свеча бара Z2026 его не видит.
        second = Instrument.objects.create(pair=pair, code="CRH2027", finam_symbol="CRH7@RTSX", kind="future",
                                           listed_at=future.roll_at, roll_at=datetime(2027, 3, 18, 20, 50, tzinfo=UTC))
        candle(second, BASE, Decimal("20"), Decimal("21"))
        point = _points(pair, "CRZ2026", "CRH2027")[0]
        bar = SpreadBar.objects.get(pair=pair, ts=BASE)
        self.assertAlmostEqual(point["candle"]["c"], float(bar.raw_spread), places=6)
        self.assertLess(abs(point["candle"]["h"]), 1)

    def test_triangle_candle_wicks_only_from_five_minute_spread(self):
        from charts.views import _points
        from strategy.models import SpreadBarM5
        make_usd()
        gold = Pair.objects.create(code="GOLD", title="золото", future_root="GL", perp_code="GLDRUBF", perp_symbol="GLDRUBF@RTSX",
                                   spot_code="GLDRUB_TOM", spot_symbol="GLDRUB_TOM@MISX", foreign_source="NONE", lot=1)
        perp = Instrument.objects.create(pair=gold, code="GLDRUBF", finam_symbol="GLDRUBF@RTSX", kind="perp")
        Candle.objects.create(instrument=perp, ts=BEFORE_ROLL, open=9000, high=9150, low=8950, close=9100)
        tri = Pair.objects.create(code="TRIGD", title="GD + SI − GLDRUBF", future_root="GD", perp_code="GLDRUBF",
                                  perp_symbol="", spot_code="SI", spot_symbol="", foreign_source="TRI", lot=1)
        quarters = make_quarters(tri, "GD", {})
        Candle.objects.create(instrument=quarters["GDZ2026"], ts=BEFORE_ROLL, open=2900, high=2990, low=2880, close=2950)
        self.assertEqual(rebuild.rebuild_spread("TRIGD"), 1)
        bar = SpreadBar.objects.get(pair=tri)
        opened, closed = float(bar.raw_open), float(bar.raw_spread)
        # Без 5-минуток спреда — только тело: широкие диапазоны ног тень не оценивают.
        body = _points(tri, "GDZ2026", "GDZ2026")[0]["candle"]
        self.assertEqual((body["o"], body["h"], body["l"], body["c"]), (opened, max(opened, closed), min(opened, closed), closed))
        # С 5-минутками — настоящий ход спреда внутри часа.
        SpreadBarM5.objects.create(pair=tri, ts=BEFORE_ROLL + timedelta(minutes=10), contract=quarters["GDZ2026"], future_close=1,
                                   perp_close=1, spot=1, raw_spread=closed + 3, raw_open=closed - 4, days_left=1)
        candle_ = _points(tri, "GDZ2026", "GDZ2026")[0]["candle"]
        self.assertAlmostEqual(candle_["h"], max(closed + 3, opened, closed), places=4)
        self.assertAlmostEqual(candle_["l"], min(closed - 4, opened, closed), places=4)

    def test_hour_wicks_from_five_minute_spread(self):
        from charts.views import _points
        from strategy.models import SpreadBarM5
        pair, future = make_cny(hours=1)
        rebuild.rebuild_spread("CNY")
        bar = SpreadBar.objects.get(pair=pair)
        for minutes, (opened, closed) in enumerate([(0.25, 0.31), (0.31, 0.45), (0.45, 0.20), (0.20, 0.30)]):
            SpreadBarM5.objects.create(pair=pair, ts=BASE + timedelta(minutes=5 * minutes), contract=future, future_close=1,
                                       perp_close=1, spot=1, raw_spread=closed, raw_open=opened, days_left=1)
        candle_ = _points(pair, "CRZ2026", "CRZ2026")[0]["candle"]
        # Тени — настоящий ход спреда внутри часа: 0.45 вверху, 0.20 внизу; тело — бара часа.
        self.assertAlmostEqual(candle_["h"], max(0.45, float(bar.raw_open), float(bar.raw_spread)), places=6)
        self.assertAlmostEqual(candle_["l"], min(0.20, float(bar.raw_open), float(bar.raw_spread)), places=6)
        self.assertAlmostEqual(candle_["c"], float(bar.raw_spread), places=6)


class SpotFxTests(TestCase):
    """CRSISPOT: CR × USDCNY × 1000 − Si, спот — из сервиса котировок и import_tv."""

    def setUp(self):
        from market import spotfx
        roll = datetime(2026, 12, 17, 15, 45, tzinfo=UTC)
        listed = datetime(2026, 9, 17, 15, 45, tzinfo=UTC)
        # USD и CNY могут уже быть (миграция с парами по умолчанию).
        self.usd, _ = Pair.objects.get_or_create(code="USD", defaults={"title": "доллар", "future_root": "Si", "foreign_source": "DFEDTARU", "future_scale": 1000})
        self.cny, _ = Pair.objects.get_or_create(code="CNY", defaults={"title": "юань", "future_root": "CR", "foreign_source": "SHIBOR"})
        Instrument.objects.filter(code__in=["SiZ2026", "CRZ2026"]).delete()
        self.si = Instrument.objects.create(pair=self.usd, code="SiZ2026", finam_symbol="SiZ6@RTSX", kind="future", listed_at=listed, roll_at=roll)
        self.cr = Instrument.objects.create(pair=self.cny, code="CRZ2026", finam_symbol="CRZ6@RTSX", kind="future", listed_at=listed, roll_at=roll)
        self.pair = Pair.objects.create(code="CRSISPOT", title="CR × USDCNY − Si", future_root="Si", perp_code="", perp_symbol="", spot_code="USDCNY", spot_symbol="", foreign_source="SPOTFX", lot=1)
        self.spot = spotfx.ensure(self.pair)

    def test_spread_with_spot_filled_from_last_quote(self):
        self.assertTrue(self.pair.spotfx and self.pair.zero_fair)
        # График делит ряд по кварталам Si пары USD: своих кварталов у пары нет.
        from charts.views import _contracts
        self.assertEqual(self.pair.quarters_code, "USD")
        self.assertEqual(_contracts(self.pair), ["SiZ2026"])
        ts = datetime(2026, 11, 10, 10, 0, tzinfo=UTC)
        candle(self.cr, ts, Decimal("12.24"), Decimal("12.25"))
        candle(self.si, ts, Decimal("81600"), Decimal("81650"))
        # В часе спота нет: берётся закрытие часом раньше (не старше CROSS_FILL).
        candle(self.spot, ts - timedelta(hours=1), Decimal("6.66"), Decimal("6.665"))
        self.assertEqual(rebuild.rebuild_spread("CRSISPOT"), 1)
        bar = SpreadBar.objects.get(pair=self.pair)
        self.assertAlmostEqual(float(bar.raw_spread), 12.25 * 6.665 * 1000 - 81650, places=4)
        self.assertAlmostEqual(float(bar.raw_open), 12.24 * 6.665 * 1000 - 81600, places=4)
        self.assertEqual((bar.contract.code, float(bar.fair), float(bar.foreign_rate)), ("SiZ2026", 0.0, 6.665))
        rebuild._dirty.clear()
        rebuild.mark_dirty("CNY", ts)
        self.assertIn("CRSISPOT", rebuild.flush_dirty())

    def test_cross_rates_and_second_contracts_on_all_frames(self):
        from importlib import import_module

        from django.apps import apps
        from django.db import connection

        from charts import frames
        from market import spotfx
        from market.models import MinuteCandle

        eur = Pair.objects.create(code="EUR", title="Eu", future_root="Eu")
        front = Pair.objects.create(code="SIEUSPOT", foreign_source="SPOTFX", spot_code="EURUSD")
        spotfx.ensure(front)
        register = import_module("market.migrations.0015_spot_crosses").register_pairs
        editor = SimpleNamespace(connection=connection)
        register(apps, editor)
        register(apps, editor)
        ts = datetime(2026, 11, 10, 10, tzinfo=UTC)
        prices = [(self.cr, 12), (self.si, 80000), (self.spot, 7),
                  (Instrument.objects.get(code="EURUSD"), Decimal("1.2"))]
        for owner, code, price, roll in (
            (eur, "EuZ2026", 95000, self.si.roll_at),
            (eur, "EuH2027", 97000, self.si.roll_at + timedelta(days=91)),
            (self.usd, "SiH2027", 81000, self.si.roll_at + timedelta(days=91)),
            (self.cny, "CRH2027", 13, self.cr.roll_at + timedelta(days=91)),
        ):
            instrument = Instrument.objects.create(pair=owner, code=code, kind="future",
                                                   listed_at=self.si.listed_at if roll == self.si.roll_at else self.si.roll_at, roll_at=roll)
            prices.append((instrument, price))
        for instrument, price in prices:
            for model in (MinuteCandle, Candle):
                model.objects.create(instrument=instrument, ts=ts, open=price, high=price, low=price, close=price)
        for code, expected, contract in (
            ("CREUSPOT", 5800, "EuZ2026"), ("CRSISPOT2", 10000, "SiZ2026"),
            ("SIEUSPOT2", 200, "EuZ2026"), ("CREUSPOT2", 12200, "EuZ2026"),
        ):
            pair = Pair.objects.get(code=code)
            for frame in ("H1", "M5"):
                self.assertEqual(rebuild.rebuild_spread(code, frame=frame), 1)
            for frame in frames.MINUTES:
                row, = frames.rows(pair, frame)
                self.assertEqual((row.raw_open, row.raw_spread, row.contract__code), (expected, expected, contract))
                result = self.client.get("/api/spread/", {
                    "pair": code, "tf": frame, "from": contract, "to": contract,
                }).json()
                self.assertEqual((result["pair"], result["points"][0]["raw"]), (code, expected))
                for key in ("long", "short", "long_tp", "short_tp"):
                    self.assertEqual(result["levels"][key], [])
        # После склейки H становится фронтом, M — новым секондом.
        after_roll = datetime(2026, 12, 18, 10, tzinfo=UTC)
        for owner, code, price in ((self.cny, "CRM2027", 14), (eur, "EuM2027", 98000)):
            instrument = Instrument.objects.create(pair=owner, code=code, kind="future",
                                                   listed_at=self.si.roll_at + timedelta(days=91),
                                                   roll_at=self.si.roll_at + timedelta(days=182))
            candle(instrument, after_roll, price, price)
        for instrument, price in prices:
            candle(instrument, after_roll, price, price)
        for code, expected in (("CREUSPOT", 12200), ("CREUSPOT2", 19600)):
            rebuild.rebuild_spread(code, since=after_roll)
            bar = SpreadBar.objects.get(pair__code=code, ts=after_roll)
            self.assertEqual((bar.raw_spread, bar.contract.code), (expected, "EuH2027"))
        dependencies = rebuild._dependencies()["CREUSPOT2"]
        self.assertTrue({"CRSISPOT", "SIEUSPOT", "CNY", "EUR"}.issubset(dependencies))
        self.spot.refresh_from_db()
        self.assertEqual(self.spot.pair_id, self.pair.pk)

    def test_check_quotes_go_to_book_once(self):
        from unittest import mock

        from market import live, spotfx
        payload = [
            {"msg": "quote", "ticker": "USDCNY", "bid": "6.665", "ask": "6.670", "utcdt": "19-11-2026 11:04:01.000000"},
            {"msg": "quote", "ticker": "USDCNY", "bid": "6.660", "ask": "6.670", "utcdt": "19-11-2026 11:04:19.500000"},
            {"msg": "quote", "ticker": "EURUSD", "bid": "1.101", "ask": "1.102", "utcdt": "19-11-2026 11:08:02.000000"},
            {"msg": "quote", "ticker": "gold", "bid": "x", "ask": "1", "utcdt": "bad"},
        ]
        quotes = spotfx.parse_check(payload, {"USDCNY"})
        self.assertEqual(list(quotes), ["USDCNY"])
        self.assertEqual(quotes["USDCNY"][-1], (datetime(2026, 11, 19, 11, 4, 19, 500000, tzinfo=UTC), Decimal("6.665")))
        booked, seen = [], {}
        with mock.patch.object(spotfx, "fetch", return_value=payload), \
                mock.patch.object(live, "book_quote", side_effect=lambda inst, ts, price: booked.append((inst.code, price))):
            self.assertEqual(live._fx_once(seen), 2)
            # Повторный опрос с теми же котировками ничего не пишет.
            self.assertEqual(live._fx_once(seen), 0)
        self.assertEqual(booked, [("USDCNY", Decimal("6.6675")), ("USDCNY", Decimal("6.665"))])

    def test_import_tv_finds_spot_by_ticker(self):
        from market.management.commands.import_tv import find_instrument
        instrument, code, make, owner = find_instrument("FX_IDC_USDCNY, 5")
        self.assertEqual((instrument, code, make, owner), (self.spot, "USDCNY", None, "CRSISPOT"))
        Pair.objects.create(code="SIEUSPOT", title="Si × EURUSD − Eu", future_root="Eu", perp_code="", perp_symbol="", spot_code="EURUSD", spot_symbol="", foreign_source="SPOTFX", lot=1)
        instrument, code, make, owner = find_instrument("OANDA_EURUSD, 60")
        self.assertEqual((instrument, code, owner), (None, "EURUSD", "SIEUSPOT"))
        make()
        made = Instrument.objects.get(code="EURUSD")
        self.assertEqual((made.pair.code, made.kind, made.finam_symbol), ("SIEUSPOT", "spot", ""))


class SpotLookbackTests(TestCase):
    """Спот — последний известный, даже старше окна LOOKBACK (выходные, праздники)."""

    def test_last_spot_before_window_is_kept(self):
        pair = Pair.objects.create(code="XSP", title="x", future_root="X", perp_code="", perp_symbol="", spot_code="XTOM", spot_symbol="")
        spot = Instrument.objects.create(pair=pair, code="XTOM", finam_symbol="", kind="spot")
        friday = datetime(2026, 11, 13, 15, 0, tzinfo=UTC)
        candle(spot, friday - timedelta(hours=1), Decimal("12.29"), Decimal("12.30"))
        candle(spot, friday, Decimal("12.30"), Decimal("12.3005"))
        load_from = friday + timedelta(days=5)  # окно начинается позже последнего спота
        rows = rebuild._spot_ohlc(spot, load_from)
        self.assertEqual(rows, {friday: (Decimal("12.300000"), Decimal("12.300500"))})
        self.assertEqual(rebuild._ohlc(spot, load_from), {})
        self.assertEqual(rebuild.LOOKBACK, timedelta(days=4))


class CocoaTests(TestCase):
    """CCSI: CC MOEX × 1 000 000 / CC@IFUS − Si (market/cocoa.py)."""

    def test_roll_after_first_business_day(self):
        from datetime import date

        from market import cocoa
        # Склейка — вечер первого рабочего дня месяца контракта Мосбиржи.
        self.assertEqual(cocoa.first_business_day(2026, 11), date(2026, 11, 2))
        self.assertEqual(cocoa.first_business_day(2027, 8), date(2027, 8, 2))  # 1.08.2027 — воскресенье
        rows = cocoa.windows(datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
        self.assertEqual([(row["code"], row["symbol"]) for row in rows], [("CCG2027", "CCG7@RTSX")])
        self.assertEqual((rows[0]["listed_at"], rows[0]["roll_at"]),
                         (datetime(2026, 11, 2, 23, 0, tzinfo=UTC), datetime(2027, 2, 1, 23, 0, tzinfo=UTC)))
        # Мосбиржа истекает раньше — склейка по её экспирации (19:00 МСК).
        early = cocoa.windows(datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC), {"CCG7@RTSX": date(2027, 1, 29)})
        self.assertEqual(early[0]["roll_at"], datetime(2027, 1, 29, 16, 0, tzinfo=UTC))

    def test_spread_with_si_after_roll_and_stale_ice(self):
        from market import cocoa, live
        usd, _ = Pair.objects.get_or_create(code="USD", defaults={"title": "доллар", "future_root": "Si", "foreign_source": "DFEDTARU", "future_scale": 1000})
        Instrument.objects.filter(code__in=["SiZ2026", "SiH2027"]).delete()
        si_z = Instrument.objects.create(pair=usd, code="SiZ2026", finam_symbol="SiZ6@RTSX", kind="future",
                                         listed_at=datetime(2026, 9, 17, tzinfo=UTC), roll_at=datetime(2026, 12, 17, 15, 45, tzinfo=UTC))
        si_h = Instrument.objects.create(pair=usd, code="SiH2027", finam_symbol="SiH7@RTSX", kind="future",
                                         listed_at=datetime(2026, 12, 17, 15, 45, tzinfo=UTC), roll_at=datetime(2027, 3, 18, 15, 45, tzinfo=UTC))
        pair = Pair.objects.create(code="CCSI", title=cocoa.TITLE, future_root="CC", perp_code="", perp_symbol="", spot_code="", spot_symbol="", foreign_source=cocoa.SOURCE, lot=1)
        # Ноги CJ от прежнего варианта — ensure их убирает.
        Instrument.objects.create(pair=pair, code="CJH2027", finam_symbol="CJH27@XNYM", kind="foreign")
        cocoa.ensure(pair, datetime(2026, 12, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC))
        self.assertFalse(Instrument.objects.filter(code="CJH2027").exists())
        cc = Instrument.objects.get(code="CCG2027")
        ice = Instrument.objects.get(code=cocoa.ICE_CODE)
        self.assertEqual((cc.pair, cc.finam_symbol, ice.finam_symbol, ice.kind, ice.roll_at), (pair, "CCG7@RTSX", "CC@IFUS", "foreign", None))
        ts = datetime(2026, 11, 25, 10, 0, tzinfo=UTC)
        candle(cc, ts, Decimal("492"), Decimal("495"))
        candle(si_z, ts, Decimal("81900"), Decimal("82000"))
        candle(si_h, ts, Decimal("83100"), Decimal("83200"))
        # ICE — вчерашнее закрытие: виртуальная нога, давность не важна.
        candle(ice, ts - timedelta(hours=20), Decimal("5990"), Decimal("6000"))
        self.assertEqual(rebuild.rebuild_spread("CCSI"), 1)
        bar = SpreadBar.objects.get(pair=pair)
        # Si — SiH7: первый квартал после склейки окна (1.02.2027), а не фронт SiZ6.
        self.assertAlmostEqual(float(bar.raw_spread), 495 * 1_000_000 / 6000 - 83200, places=3)
        self.assertAlmostEqual(float(bar.raw_open), 492 * 1_000_000 / 6000 - 83100, places=3)
        self.assertEqual((float(bar.fair), float(bar.foreign_rate), bar.contract.code), (0.0, 6000.0, "CCG2027"))
        # Утро после склейки (2.11 23:00): последняя свеча ICE — ещё прошлого окна, бара нет.
        morning = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
        Candle.objects.filter(instrument=ice).delete()
        candle(ice, datetime(2026, 11, 2, 18, 0, tzinfo=UTC), Decimal("5390"), Decimal("5392"))
        for item, price in ((cc, "444"), (si_h, "83000")):
            candle(item, morning, Decimal(price), Decimal(price))
        rebuild.rebuild_spread("CCSI")
        self.assertFalse(SpreadBar.objects.filter(pair=pair, ts=morning).exists())
        candle(ice, morning + timedelta(hours=3), Decimal("5468"), Decimal("5469"))
        candle(cc, morning + timedelta(hours=3), Decimal("446"), Decimal("446.8"))
        candle(si_h, morning + timedelta(hours=3), Decimal("83100"), Decimal("83100"))
        rebuild.rebuild_spread("CCSI")
        self.assertTrue(SpreadBar.objects.filter(pair=pair, ts=morning + timedelta(hours=3)).exists())
        rebuild._dirty.clear()
        rebuild.mark_dirty("USD", ts)
        self.assertIn("CCSI", rebuild.flush_dirty())
        # Символы live: CC, CC@IFUS, Si после склейки окна; в ногах алертов CC@IFUS нет.
        symbols = live.pair_symbols(pair, ts)
        self.assertEqual(symbols[:2], ["CCG7@RTSX", "CC@IFUS"])
        self.assertIn("SiH7@RTSX", symbols)
        live._legs_cache.clear()
        names = [leg.name for leg in live.pair_legs(pair, ts, memory=False)]
        live._legs_cache.clear()
        self.assertNotIn("CC", names)
        self.assertIn("CCG7", names)
