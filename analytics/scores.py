"""Групповые оценки сырых валютных спредов по закрытым M15 одной серии."""
from datetime import datetime, timedelta, timezone
import re

import numpy as np
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import render
from django.utils import timezone as dj_timezone

from analytics.term_geometry import TermGeometry
from market.models import Instrument, MinuteCandle

WINDOW = 600
MAX_WINDOW = 5000
ROOTS = {"CNY": "CR", "USD": "Si", "EUR": "Eu"}
SPOTS = ("USDCNY", "EURUSD")
CURVES = (
    ((-2, -1), (1, 0)), ((-2, -1, -.25), (0, 1, 0)),
    ((-1, -.25, .25, 1), (0, 1, 1, 0)),
    ((.25, 1, 2), (0, 1, 0)), ((1, 2), (0, 1)),
)
PEAK = (.25 + 1) / 2
SEVEN_CURVES = (
    CURVES[0], ((-2, -1, -PEAK), (0, 1, 0)), ((-1, -PEAK, -.25), (0, 1, 0)),
    ((-PEAK, -.25, .25, PEAK), (0, 1, 1, 0)), ((.25, PEAK, 1), (0, 1, 0)),
    ((PEAK, 1, 2), (0, 1, 0)), CURVES[-1],
)
MODELS = {len(curves): (curves, TermGeometry(curves, 2)) for curves in (CURVES, SEVEN_CURVES)}


def score_history(prices, window=WINDOW, terms=5):
    """Столбцы цен: CR, Si, Eu (биржевые пункты), USDCNY, EURUSD."""
    cr, si, eu, yuan, euro = prices.T
    a = 10000 * np.log(cr * yuan * 1000 / si)
    b = 10000 * np.log(si * euro / eu)
    c = a + b
    raw = np.column_stack((a + c, b - a, -b - c))
    past = np.lib.stride_tricks.sliding_window_view(raw[:-1], window, axis=0)
    # Ограничиваем временный массив при расчёте квартилей длинной серии.
    batch = max(1, 200_000 // window)
    low, middle, high = np.concatenate([
        np.quantile(past[start:start + batch], [.25, .5, .75], axis=-1)
        for start in range(0, len(past), batch)
    ], axis=1)
    z = (raw[window:] - middle) / np.maximum((high - low) / 1.349, 1)
    curves, geometry = MODELS[terms]
    degrees = np.stack([np.interp(z, xs, ys) for xs, ys in curves], axis=-1)
    centers = geometry.centroid(degrees.reshape(-1, terms)).reshape(z.shape)
    return np.clip(centers / geometry.score_scale, -1, 1)


def series_catalog():
    groups = {}
    rows = Instrument.objects.filter(pair__code__in=ROOTS, kind=Instrument.Kind.FUTURE,
                                     roll_at__isnull=False).values_list("pair__code", "code", "pk", "roll_at")
    for owner, code, pk, roll in rows:
        root = ROOTS[owner]
        match = re.fullmatch(root + r"([HMUZ]\d{4})", code, re.IGNORECASE)
        if match:
            groups.setdefault(match[1].upper(), {})[root] = (pk, roll)
    complete = {key: legs for key, legs in groups.items() if len(legs) == 3}
    return dict(sorted(complete.items(), key=lambda item: item[1]["Si"][1]))


def quarter_closes(instrument_id, start, stop):
    rows = MinuteCandle.objects.filter(instrument_id=instrument_id, ts__gte=start, ts__lt=stop).order_by("ts")
    closes = {}
    for ts, close in rows.values_list("ts", "close").iterator():
        if close > 0:
            stamp = int(ts.timestamp())
            closes[stamp - stamp % 900] = float(close)
    return closes


def snapshot(legs, now, window, terms):
    roll = min(item[1] for item in legs.values())
    end = int(min(now, roll).timestamp()) // 900 * 900
    stop = datetime.fromtimestamp(end, timezone.utc)
    # Сначала пересекаем даты трёх контрактов, затем читаем спот только в их диапазоне.
    start = roll - timedelta(days=370)
    futures = [quarter_closes(legs[root][0], start, stop) for root in ROOTS.values()]
    common = set(futures[0]).intersection(*futures[1:])
    spots = Instrument.objects.in_bulk(SPOTS, field_name="code")
    series = list(futures)
    if common and len(spots) == 2:
        start = datetime.fromtimestamp(min(common), timezone.utc)
        stop = datetime.fromtimestamp(max(common) + 900, timezone.utc)
        for ticker in SPOTS:
            closes = quarter_closes(spots[ticker].pk, start, stop)
            common.intersection_update(closes)
            series.append(closes)
    else:
        common.clear()
    dates = sorted(common)
    points = []
    if len(dates) > window:
        prices = np.array([[values[t] for values in series] for t in dates])
        points = [[stamp, *scores] for stamp, scores in zip(dates[window:], score_history(prices, window, terms).tolist())]
    return {"bars": len(dates), "window": window, "points": points}


def scores_page(request):
    return render(request, "analytics/scores.html")


def scores_json(request):
    try:
        window = int(request.GET.get("window", WINDOW))
        terms = int(request.GET.get("terms", 5))
        if not 2 <= window <= MAX_WINDOW or terms not in MODELS:
            raise ValueError
    except ValueError:
        return JsonResponse({"error": f"Окно от 2 до {MAX_WINDOW}, термов 5 или 7."}, status=400)
    catalog = series_catalog()
    now = dj_timezone.now()
    default = next((key for key, legs in catalog.items() if min(leg[1] for leg in legs.values()) > now),
                   next(reversed(catalog), ""))
    key = request.GET.get("series") or default
    if key and key not in catalog:
        return JsonResponse({"error": "Серия не найдена"}, status=400)
    result = {"bars": 0, "window": window, "points": []}
    if key:
        result = cache.get_or_set(f"contract-scores:v2:{key}:{window}:{terms}",
                                  lambda: snapshot(catalog[key], now, window, terms), 60)
    return JsonResponse({"series": key, "options": list(catalog), **result})
