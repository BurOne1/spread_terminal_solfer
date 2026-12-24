"""API графика: уровни и настройки приходят из браузера, в базу ничего не пишется."""

from django.test import TestCase

from strategy.models import EquityPoint, SpreadBar
from strategy.rebuild import rebuild_spread
from strategy.tests import make_cny, make_usd


class SpreadApiTests(TestCase):
    def setUp(self):
        make_cny()
        rebuild_spread("CNY")

    def test_user_levels_and_open_basis(self):
        response = self.client.get(
            "/api/spread/?pair=CNY&long=-1,-1.5&short=1&ltp=0.25&stp=-0.25&entry=reverse&average=0&basis=open"
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["levels"]["long_pcts"], [-0.01, -0.015])
        self.assertEqual(body["levels"]["short_tp_pcts"], [-0.0025])
        self.assertEqual(body["basis"], "open")
        self.assertAlmostEqual(body["points"][0]["raw"], 0.2, places=6)
        self.assertEqual(len(body["pnl"]), 5)
        self.assertIn("position", body)
        self.assertFalse(EquityPoint.objects.exists())

    def test_without_params_uses_pair_levels(self):
        body = self.client.get("/api/spread/?pair=CNY").json()
        self.assertEqual(body["levels"]["long_pcts"], body["pair_levels"]["long_pcts"])
        self.assertAlmostEqual(body["points"][0]["raw"], 0.3, places=6)

    def test_empty_param_means_no_levels(self):
        body = self.client.get("/api/spread/?pair=CNY&long=&short=1&ltp=&stp=").json()
        self.assertEqual(body["levels"]["long_pcts"], [])
        self.assertEqual(body["levels"]["short_pcts"], [0.01])

    def test_watchlist(self):
        body = self.client.get("/api/watchlist/?basis=open").json()
        cny = next(item for item in body["pairs"] if item["code"] == "CNY")
        self.assertEqual(cny["contract"], "CRZ2026")
        self.assertAlmostEqual(cny["raw"], 0.2, places=6)
        self.assertIsNone(cny["change"])
        self.assertEqual(cny["title"], "CR − CNYRUBF")

    def test_spread_reports_venue(self):
        self.assertEqual(self.client.get("/api/spread/?pair=CNY").json()["venue"], "finam")

    def test_home_renders(self):
        response = self.client.get("/?pair=CNY")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="basis"')
        for part in ("topbar", "drawbar", "chart-wrap", "side", "rail", "watchlist", "statusbar", "legend-0", "theme"):
            self.assertContains(response, f'id="{part}"')


class CalendarApiTests(TestCase):
    def setUp(self):
        make_usd()
        rebuild_spread("SICAL")

    def test_calendar_labels_and_candles(self):
        body = self.client.get("/api/spread/?pair=SICAL").json()
        self.assertEqual(body["labels"]["SiZ2026"], "Z2026/H2027")
        self.assertEqual(body["funding"], [])
        self.assertIn("секонд − фронт", body["subtitle"])
        first = body["points"][0]
        self.assertEqual(first["contract"], "SiZ2026")
        self.assertAlmostEqual(first["candle"]["c"], 2.3, places=6)
        self.assertAlmostEqual(first["candle"]["o"], 2.0, places=6)
        self.assertGreater(body["levels"]["spot"], 0)

    def test_watchlist_shows_window_pair(self):
        body = self.client.get("/api/watchlist/").json()
        item = next(row for row in body["pairs"] if row["code"] == "SICAL")
        self.assertEqual(item["contract"], "H2027/M2027")
        self.assertEqual(item["group"], "second")
        self.assertEqual(next(row for row in body["pairs"] if row["code"] == "USD")["group"], "front")


class SingleContractHistoryTests(TestCase):
    def test_second_prices_only_for_single_contract_on_all_frames(self):
        from datetime import timedelta
        from django.core.cache import cache
        from market.models import Candle, Instrument, MinuteCandle
        from strategy.tests import BEFORE_ROLL, AFTER_ROLL
        from charts import views

        usd, _, quarters = make_usd()
        perp = Instrument.objects.create(pair=usd, kind="perp", code=usd.perp_code)
        boundary = quarters["SiZ2026"].listed_at
        start = boundary.replace(minute=0) + timedelta(hours=1)
        before = start - timedelta(hours=1)
        for ts in (before, start, BEFORE_ROLL, AFTER_ROLL):
            Candle.objects.create(instrument=perp, ts=ts, open=94, high=95, low=94, close=95)
            for inst, price in ((perp, 95), (quarters["SiZ2026"], 95500), (quarters["SiH2027"], 97800)):
                MinuteCandle.objects.create(instrument=inst, ts=ts, open=price, high=price, low=price, close=price)
        for ts in (before, start):
            Candle.objects.create(instrument=quarters["SiH2027"], ts=ts, open=97200, high=97800, low=97200, close=97800)
        for frame in ("H1", "M5"):
            rebuild_spread("USD", frame=frame)
        from charts.frames import MINUTES, floor
        from strategy.models import SpreadBarM5
        for model in (SpreadBar, SpreadBarM5):
            self.assertFalse(model.objects.filter(pair=usd, contract=quarters["SiH2027"], ts__lt=AFTER_ROLL).exists())
        cache.clear()
        views._spread_cache.clear()
        for frame in ("M5", "M15", "H1", "H4"):
            query = {"pair": "USD", "from": "SiH2027", "to": "SiH2027", "tf": frame}
            single = self.client.get("/api/spread/", query).json()["points"]
            self.assertEqual([p["contract"] for p in single], ["SiH2027"] * 3)
            self.assertEqual(single[0]["t"], floor(start, MINUTES[frame]).isoformat())
            self.assertAlmostEqual(single[0]["raw"], 2.8)
            self.assertAlmostEqual(single[-2]["raw"], 2.8)
            query["from"] = "SiZ2026"
            combined = self.client.get("/api/spread/", query).json()["points"]
            self.assertEqual([p["contract"] for p in combined if p["contract"] == "SiH2027"], ["SiH2027"])


class SpreadEtagTests(TestCase):
    def setUp(self):
        from charts import views
        views._spread_cache.clear()
        make_cny()
        rebuild_spread("CNY")

    def test_unchanged_bars_give_304_and_rebuild_gives_new_body(self):
        from unittest import mock
        from charts import views
        first = self.client.get("/api/spread/?pair=CNY")
        tag = first["ETag"]
        self.assertEqual(first.json()["version"].strip('"'), tag.strip('"').removeprefix("W/").strip('"'))
        self.assertEqual(self.client.get("/api/spread/?pair=CNY", HTTP_IF_NONE_MATCH=tag).status_code, 304)
        # Другие настройки (уровни, цена часа) — сразу свой расчёт.
        self.assertEqual(self.client.get("/api/spread/?pair=CNY&basis=open", HTTP_IF_NONE_MATCH=tag).status_code, 200)
        rebuild_spread("CNY", since=SpreadBar.objects.order_by("-ts").first().ts)
        # Бары сдвинулись, но с прошлого расчёта меньше SPREAD_MIN_AGE: прежний ответ, 304.
        with mock.patch.object(views, "SPREAD_MIN_AGE", 30):
            self.assertEqual(self.client.get("/api/spread/?pair=CNY", HTTP_IF_NONE_MATCH=tag).status_code, 304)
        fresh = self.client.get("/api/spread/?pair=CNY", HTTP_IF_NONE_MATCH=tag)
        self.assertEqual(fresh.status_code, 200)
        self.assertNotEqual(fresh["ETag"], tag)

    def test_strategy_off_skips_engine_and_gives_funding_for_browser(self):
        from unittest import mock
        with mock.patch("strategy.runner.run", side_effect=AssertionError("движок не нужен")):
            body = self.client.get("/api/spread/?pair=CNY&strategy=off").json()
        self.assertEqual((body["pnl"], body["trades"], body["position"]), ([], 0, None))
        self.assertEqual(body["notional"], 1000)
        self.assertEqual(body["strategy_funding"]["mode"], "daily")
        # С уровнями — точки PnL с частями: фандинг и комиссии.
        row = self.client.get("/api/spread/?pair=CNY").json()["pnl"][-1]
        self.assertIn("fund", row)
        self.assertIn("fee", row)

    def test_default_window_is_current_contract(self):
        from datetime import timedelta
        from django.utils import timezone
        from market.models import Instrument, Pair
        pair = Pair.objects.get(code="CNY")
        now = timezone.now()
        Instrument.objects.create(pair=pair, code="CRPAST", kind="future", roll_at=now - timedelta(days=90))
        Instrument.objects.create(pair=pair, code="CRNEXT", kind="future", roll_at=now + timedelta(days=5))
        Instrument.objects.create(pair=pair, code="CRFAR", kind="future", roll_at=now + timedelta(days=95))
        body = self.client.get("/api/spread/?pair=CNY").json()
        self.assertEqual((body["from"], body["to"]), ("CRNEXT", "CRNEXT"))
        # Свой выбор из адреса — как раньше.
        body = self.client.get("/api/spread/?pair=CNY&from=CRPAST&to=CRFAR").json()
        self.assertEqual((body["from"], body["to"]), ("CRPAST", "CRFAR"))
        # Задан только начальный — до текущего.
        body = self.client.get("/api/spread/?pair=CNY&from=CRPAST").json()
        self.assertEqual((body["from"], body["to"]), ("CRPAST", "CRNEXT"))

    def test_last_pair_from_cookie(self):
        from charts.views import last_pair_code
        from django.test import RequestFactory
        request = RequestFactory().get("/")
        request.COOKIES["spread_pair"] = "CNY"
        self.assertEqual(last_pair_code(request), "CNY")
        request.COOKIES["spread_pair"] = "NOPE"
        self.assertEqual(last_pair_code(request), "")
        # Адрес важнее cookie.
        request = RequestFactory().get("/?pair=CNY")
        request.COOKIES["spread_pair"] = "NOPE"
        self.assertEqual(last_pair_code(request), "CNY")


class UnknownPairTests(TestCase):
    def test_unknown_pair_is_not_replaced_by_first(self):
        response = self.client.get("/api/spread/?pair=NOPE")
        self.assertEqual(response.status_code, 404)
        self.assertIn("NOPE", response.json()["error"])
        self.assertEqual(self.client.get("/api/spread/").status_code, 200)


class BrentApiTests(TestCase):
    def setUp(self):
        from strategy.tests import make_brent
        make_brent()
        rebuild_spread("BRNYMEX")

    def test_labels_candles_and_levels(self):
        body = self.client.get("/api/spread/?pair=BRNYMEX").json()
        self.assertEqual(body["labels"]["BRZ2026"], "BRZ6/BZF27")
        self.assertEqual(body["funding"], [])
        first = body["points"][0]
        self.assertEqual(first["contract"], "BRZ2026")
        self.assertAlmostEqual(first["candle"]["c"], 0.12, places=6)
        self.assertAlmostEqual(first["candle"]["o"], 0.10, places=6)
        self.assertAlmostEqual(body["levels"]["spot"], 72.0, places=6)

    def test_watchlist(self):
        body = self.client.get("/api/watchlist/").json()
        item = next(row for row in body["pairs"] if row["code"] == "BRNYMEX")
        self.assertEqual((item["contract"], item["group"]), ("BRF7/BZG27", "front"))
