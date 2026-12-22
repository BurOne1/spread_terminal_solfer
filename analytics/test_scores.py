from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase

from analytics.scores import ROOTS, score_history
from market.models import Instrument, MinuteCandle, Pair


class ModelParityTests(SimpleTestCase):
    def test_raw_scores_match_reference_model(self):
        x = np.arange(603)
        prices = np.column_stack((12 + .3*np.sin(x/11), 1000*(92 + np.cos(x/7)),
                                  1000*(102 + .5*np.cos(x/9)), 7 + .02*np.sin(x),
                                  1.1 + .01*np.cos(x/5)))
        # Model().market → rolling → history из best_of_the_SICREU на тех же ценах.
        expected = [[-.2162326982, .3102363963, .0961798066],
                    [-.3310670236, .4338356743, .2020328168],
                    [-.4156372367, .5025208717, .2736187947]]
        np.testing.assert_allclose(score_history(prices), expected, atol=1e-9)
        seven = score_history(prices[:360], window=352, terms=7)
        self.assertEqual(seven.shape, (8, 3))
        np.testing.assert_allclose(seven[-1], [.4539153834, -.3084088405, -.4415931745], atol=1e-9)


class ScorePageTests(TestCase):
    def test_closed_common_bars_in_selected_series(self):
        start = datetime(2026, 12, 1, tzinfo=timezone.utc)
        instruments = []
        for owner, root in ROOTS.items():
            pair, _ = Pair.objects.get_or_create(code=owner)
            instruments.append(Instrument.objects.create(pair=pair, code=root+"H2027", kind="future",
                                                         roll_at=start+timedelta(days=100)))
        for ticker in ("USDCNY", "EURUSD"):
            instruments.append(Instrument.objects.create(code=ticker, kind="spot"))
        candles = []
        for i, instrument in enumerate(instruments):
            for bar in range(603):
                if i == 4 and bar == 3:
                    continue
                ts = start + timedelta(minutes=15*bar + 5)
                candles.append(MinuteCandle(instrument=instrument, ts=ts, open=1, high=1, low=1, close=1))
        MinuteCandle.objects.bulk_create(candles)
        now = start + timedelta(minutes=15*602 + 9)
        for key in ("contract-scores:v2:H2027:600:5", "contract-scores:v2:H2027:352:7"):
            cache.delete(key)
            self.addCleanup(cache.delete, key)
        with patch("analytics.scores.dj_timezone.now", return_value=now):
            result = self.client.get("/api/scores/", {"series":"H2027"}).json()
            shorter = self.client.get("/api/scores/?series=H2027&window=352&terms=7").json()
        self.assertEqual(len(shorter["points"]), 601 - 352)
        self.assertEqual(result["bars"], 601)
        self.assertEqual(result["points"][0][0], int((start+timedelta(minutes=15*601)).timestamp()))
        np.testing.assert_allclose(result["points"][0][1:], [0, 0, 0], atol=1e-9)
        self.assertContains(self.client.get("/scores/"), "Оценка спреда")
        self.assertEqual(self.client.get("/api/scores/?series=unknown").status_code, 400)
        self.assertEqual(self.client.get("/api/scores/?window=1").status_code, 400)
        self.assertEqual(self.client.get("/api/scores/?terms=6").status_code, 400)
