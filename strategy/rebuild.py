"""Пересчёт strategy_spreadbar из свечей и ставок, которые уже в базе.

Считает выбранную пару или все активные. Окно квартала — listed_at до roll_at.
С since пересчитывается только хвост: бары не раньше since. Свечи читаются
с запасом LOOKBACK назад, чтобы спот и окно контракта были известны.

history_bars считает тот же ряд для аналитики, но окно каждого контракта
начинается за HISTORY_MONTHLY или HISTORY_QUARTERLY до склейки: окна
перекрываются, бары не пишутся в базу.

Живые потоки не пересчитывают на каждый тик: они зовут mark_dirty,
а flush_dirty раз в несколько секунд пересчитывает хвосты отмеченных пар.

Календарь (foreign_source CAL) — секонд минус фронт кварталов базы.
Треугольник с base — тот же треугольник, но все квартальные ноги вторые.
Окно и склейка у обоих — фронта: в третий четверг после склейки SiZ2026
пара переходит с SiZ2026/SiH2027 на SiH2027/SiM2027.
"""

import bisect
import threading
from datetime import timedelta, timezone

from django.db import transaction

from market.models import Candle, Instrument, MinuteCandle, Pair
from market.sessions import CME, FORTS, METAL_SPOT, forts_hour, in_session
from rates.models import RateDay
from strategy.build import build_points, money, stepper
from strategy.models import BAR_FIELDS, SpreadBar, SpreadBarM5

# Окно чтения свечей при пересчёте хвоста: since − LOOKBACK. Спот обычных пар не ограничен им —
# последняя его свеча до окна берётся отдельно (_spot_ohlc): спот не торгуется в выходные и праздники.
LOOKBACK = timedelta(days=4)
# Кросс-пары: последняя цена ноги CME (CNH, 6E) годится для часа Мосбиржи не дольше этого.
CROSS_FILL = timedelta(hours=4)
RATE_LOOKBACK = timedelta(days=30)

# История для аналитики: два месяца у месячных контрактов, два квартала у квартальных.
HISTORY_MONTHLY = timedelta(days=61)
HISTORY_QUARTERLY = timedelta(days=183)

_lock = threading.Lock()
_dirty = {}
_dirty5 = {}
_dirty_lock = threading.Lock()
# Режим истории: span — насколько раньше склейки открыть окно, rows — куда собрать бары.
_history = threading.local()


def history_span(pair):
    """Глубина истории контракта пары: месячные — нефть и газ, остальные квартальные."""
    return HISTORY_MONTHLY if (pair.nymex or pair.listed or pair.ngnymex or pair.crypto) else HISTORY_QUARTERLY


def history_bars(pair, span=None, *, since=None, until=None, frame="H1", contract_id=None):
    """Бары пары с окнами от склейки − span до склейки, без записи в базу.

    Окна соседних контрактов перекрываются: у одного часа может быть
    несколько баров, по одному на контракт.
    """
    _history.span = span or history_span(pair)
    _history.rows = []
    _history.until = until
    _history.contract_id = contract_id
    previous_frame = getattr(_frame, "value", "H1")
    _frame.value = frame
    try:
        _rebuild_one(pair, since)
        return _history.rows
    finally:
        _history.span = None
        _history.rows = None
        _history.until = None
        _history.contract_id = None
        _frame.value = previous_frame


def _span():
    return getattr(_history, "span", None)


# Таймфрейм пересчёта: H1 — Candle → SpreadBar, M5 — MinuteCandle → SpreadBarM5.
# Расчёт пар один и тот же, отличаются источник свечей, таблица баров и проверки сессий.
_frame = threading.local()
FRAMES = ("H1", "M5")
# M5: последняя цена спота или CNH/6E годится не дольше этого (на H1 — CROSS_FILL).
FILL_M5 = timedelta(minutes=60)


def _m5():
    return getattr(_frame, "value", "H1") == "M5"


def rebuild_spread(pair_code="", since=None, frame="H1"):
    pairs = Pair.objects.filter(active=True)
    if pair_code:
        pairs = pairs.filter(code=pair_code)
    if frame == "M5":
        # Bybit (BTC) — свои ряды, 5-минуток Finam у него нет.
        pairs = pairs.exclude(venue="bybit")
    previous = getattr(_frame, "value", "H1")
    _frame.value = frame
    try:
        return sum(_rebuild_one(pair, since) for pair in pairs)
    finally:
        _frame.value = previous


def _rebuild_one(pair, since):
    if pair.foreign_source == "TRI":
        return _rebuild_tri(pair, since)
    if pair.calendar:
        return _rebuild_calendar(pair, since)
    if pair.nymex:
        return _rebuild_nymex(pair, since)
    if pair.cross:
        return _rebuild_cross(pair, since)
    if pair.spotfx:
        return _rebuild_spotfx(pair, since)
    if pair.cocoa:
        return _rebuild_cocoa(pair, since)
    if pair.listed:
        return _rebuild_listed(pair, since)
    if pair.ngnymex:
        return _rebuild_ngnymex(pair, since)
    return _rebuild_pair(pair, since)


# Треугольник собирается из чужих ног: свечи этих пар меняют и его.
TRI_DEPS = {
    "TRIGD": ("TRIGD", "GOLD", "USD"),
    "TRISV": ("TRISV", "SILVER", "USD"),
    "TRIGL": ("TRIGD", "GOLD", "USD"),
}
# Треугольник на споте золота — только если такая пара заведена (add_extra_spreads).
TRI_SPOT_DEPS = {"TRIGDS": ("TRIGD", "GOLD", "USD"), "TRISVS": ("TRISV", "SILVER", "USD")}


def mark_dirty(pair_code, since, frame="H1"):
    """Запомнить, что у пары поменялись свечи (часовые или 5-минутные) начиная с since."""
    if not pair_code:
        return
    target = _dirty5 if frame == "M5" else _dirty
    with _dirty_lock:
        old = target.get(pair_code)
        target[pair_code] = since if old is None or since < old else old


def _dependencies():
    """Пара → пары, чьи свечи её меняют. Календари и секонды — из базы."""
    from market.cross import CROSS
    deps = dict(TRI_DEPS)
    # Кросс-пары берут кварталы Мосбиржи у USD, CNY, EUR.
    crosses = Pair.objects.filter(active=True, foreign_source="CMEFX", code__in=list(CROSS)).values_list("code", flat=True)
    deps.update({code: (code, *CROSS[code]["deps"]) for code in crosses})
    from market.spotfx import SOURCE, SPOTFX, deps as spot_deps
    spot_fx = Pair.objects.filter(active=True, foreign_source=SOURCE, code__in=list(SPOTFX)).values_list("code", flat=True)
    deps.update({code: spot_deps(code) for code in spot_fx})
    # Какао: свои CC и ICE, Si — у пары USD.
    deps.update({code: (code, "USD") for code in Pair.objects.filter(active=True, foreign_source="ICECC").values_list("code", flat=True)})
    spot = Pair.objects.filter(active=True, code__in=list(TRI_SPOT_DEPS)).values_list("code", flat=True)
    deps.update({code: TRI_SPOT_DEPS[code] for code in spot})
    rows = Pair.objects.filter(active=True).exclude(base="").values_list("code", "base", "foreign_source")
    for code, base, source in rows:
        if source != SOURCE:
            deps[code] = TRI_DEPS.get(base, (base,)) if source == "TRI" else (base,)
    return deps


def flush_dirty(frame="H1"):
    """Пересчитать хвосты отмеченных пар и всех, кто из них собран. Вернуть {код: баров}."""
    source = _dirty5 if frame == "M5" else _dirty
    with _dirty_lock:
        batch = dict(source)
        source.clear()
    if not batch:
        return {}
    deps = _dependencies()
    for code, since in list(batch.items()):
        for follower, needs in deps.items():
            if code in needs:
                batch[follower] = min(batch.get(follower, since), since)
    done = {}
    for code, since in sorted(batch.items()):
        try:
            done[code] = rebuild_spread(code, since=since, frame=frame)
        except Exception:
            # Непересчитанные пары остаются отмеченными до следующего раза.
            for left, left_since in batch.items():
                if left not in done:
                    mark_dirty(left, left_since, frame)
            raise
    return done


# Хвост 5-минуток: два дня назад хватает для окна и спота, неделя — лишние десятки тысяч свечей.
LOOKBACK_M5 = timedelta(days=2)


def _load_from(since):
    return None if since is None else since - (LOOKBACK_M5 if _m5() else LOOKBACK)


def _ohlc(instrument, load_from):
    """Час → (open, close). Наличие бара — час этой ноги."""
    if instrument is None:
        return {}
    rows = (MinuteCandle if _m5() else Candle).objects.filter(instrument=instrument)
    if getattr(_history, "until", None) is not None:
        rows = rows.filter(ts__lt=_history.until)
    if load_from is not None:
        rows = rows.filter(ts__gte=load_from)
    return {ts: (open_, close) for ts, open_, close in rows.values_list("ts", "open", "close")}


def _spot_ohlc(instrument, load_from):
    """Свечи спота с load_from плюс последняя до него: спот берётся «последний известный»,
    а в выходные и праздники он не торгуется дольше окна LOOKBACK."""
    rows = _ohlc(instrument, load_from)
    if instrument is not None and load_from is not None:
        model = MinuteCandle if _m5() else Candle
        before = (model.objects.filter(instrument=instrument, ts__lt=load_from).order_by("-ts")
                  .values_list("ts", "open", "close").first())
        if before is not None:
            rows[before[0]] = (before[1], before[2])
    return rows


def _ohlc_many(instruments, load_from):
    """{id инструмента: {час: (open, close)}} одним запросом."""
    found = {instrument.id: {} for instrument in instruments}
    if not found:
        return found
    rows = (MinuteCandle if _m5() else Candle).objects.filter(instrument_id__in=list(found))
    if getattr(_history, "until", None) is not None:
        rows = rows.filter(ts__lt=_history.until)
    if load_from is not None:
        rows = rows.filter(ts__gte=load_from)
    for instrument_id, ts, open_, close in rows.values_list("instrument_id", "ts", "open", "close"):
        found[instrument_id][ts] = (open_, close)
    return found


def _quarters(pair, load_from, scale=1):
    """Кварталы пары по порядку склейки, бары (open, close) / scale.

    Кварталы без баров тоже в списке: по соседству ищется секонд.
    С хвостом пропускаются только склеенные до load_from, порядок не рвётся.
    """
    if pair is None:
        return []
    instruments = Instrument.objects.filter(pair=pair, kind=Instrument.Kind.FUTURE, roll_at__isnull=False)
    if load_from is not None:
        instruments = instruments.filter(roll_at__gt=load_from)
    instruments = list(instruments.order_by("roll_at"))
    bars = _ohlc_many(instruments, load_from)
    span = _span()
    return [
        {
            "id": instrument.id,
            "code": instrument.code,
            "listed_at": instrument.listed_at if span is None else min(
                instrument.roll_at - span, instrument.listed_at or instrument.roll_at,
            ),
            "roll_at": instrument.roll_at,
            "expires": instrument.roll_at,
            "bars": bars[instrument.id] if scale == 1 else {
                ts: (open_ / scale, close / scale) for ts, (open_, close) in bars[instrument.id].items()
            },
        }
        for instrument in instruments
    ]


def _seconds(quarters):
    """Вторые контракты в окнах фронта.

    Окно, id и код — фронта, цены и экспирация — следующего квартала.
    front — бары самого фронта, они нужны календарю.
    """
    return [
        {
            **second,
            "id": front["id"],
            "code": front["code"],
            "listed_at": front["listed_at"],
            "roll_at": front["roll_at"],
            "front": front["bars"],
        }
        for front, second in zip(quarters, quarters[1:])
    ]


def _traded(quarters):
    return [row for row in quarters if row["bars"]]


def _stepper(rows):
    """Последнее непустое значение на ключ или раньше, во float. rows по порядку ключа."""
    return stepper([(key, float(value)) for key, value in rows if value is not None])


def _rate_rows(load_from):
    """Ставки с запасом назад: в праздники берётся последняя известная."""
    rows = RateDay.objects.order_by("date")
    if load_from is not None:
        rows = rows.filter(date__gte=load_from.date() - RATE_LOOKBACK)
    return list(rows)


def _side(rows, index, scale=1):
    return {ts: prices[index] / scale for ts, prices in rows.items()}


def _rebuild_pair(pair, since=None):
    scale = pair.future_scale or 1
    load_from = _load_from(since)
    perp = Instrument.objects.filter(pair=pair, code=pair.perp_code).first()
    if perp is None:
        return 0
    perp_rows = _ohlc(perp, load_from)
    if not perp_rows:
        return 0
    spot = Instrument.objects.filter(pair=pair, code=pair.spot_code).first()
    spot_rows = _spot_ohlc(spot, load_from) if spot is not None else {}
    futures = _traded(_quarters(pair, load_from, scale))
    if getattr(_history, "contract_id", None) is not None:
        futures = [row for row in futures if row["id"] == _history.contract_id]
    if not futures:
        return 0
    funding = None
    rates = []
    if pair.foreign_source == "EWMA14":
        from rates.models import FundingPoint
        funding = list(
            FundingPoint.objects.filter(pair=pair).order_by("ts").values_list("ts", "rate")
        )
    else:
        rates = _pair_rates(pair.foreign_source, _rate_rows(load_from))

    def points_at(index):
        if _span() is not None:
            # Окна перекрываются: каждый контракт отдельно, ключ — (час, контракт).
            found = {}
            for contract in contracts_at(index):
                for item in build_points(
                    _side(perp_rows, index), [contract], rates, _side(spot_rows, index), funding=funding,
                ):
                    found[(item["ts"], item["contract_id"])] = item
            return found
        return {(item["ts"], item["contract_id"]): item for item in build_points(
            _side(perp_rows, index), contracts_at(index), rates, _side(spot_rows, index), funding=funding, since=since,
        )}

    def contracts_at(index):
        return [
            {
                "id": row["id"],
                "code": row["code"],
                "listed_at": row["listed_at"],
                "roll_at": row["roll_at"],
                "candles": _side(row["bars"], index),
            }
            for row in futures
        ]

    closes = points_at(1)
    opens = points_at(0)
    rows = []
    for key in sorted(closes):
        ts = key[0]
        if since is not None and ts < since:
            continue
        item = closes[key]
        opened = opens.get(key) or {}
        rows.append(SpreadBar(
            pair=pair,
            ts=ts,
            contract_id=item["contract_id"],
            future_close=item["future_close"],
            perp_close=item["perp_close"],
            spot=item["spot"],
            raw_spread=money(item["raw_spread"]),
            days_left=item["days_left"],
            ruonia=money(item["ruonia"]),
            foreign_rate=money(item["foreign_rate"]),
            fair=money(item["fair"]),
            spread_rate=money(item["spread_rate"]),
            raw_open=money(opened.get("raw_spread")),
            rate_open=money(opened.get("spread_rate")),
        ))
    return _store(pair, rows, since)


def _pair_rates(source, rate_days):
    """(дата, рублёвая ставка, иностранная) для fair = спот · (r − r_foreign) · t / 365."""
    if source == "NONE":
        return [(row.date, row.ruonia, 0) for row in rate_days]
    if source == "CRYPTO":
        # Срочный и вечный на один индекс: очищенный = сырой. Фандинг — в стратегии.
        return [(row.date, 0, 0) for row in rate_days]
    field = {"DFEDTARU": "dfedtaru", "ESTR": "estr"}.get(source, "shibor")
    return [(row.date, row.ruonia, getattr(row, field)) for row in rate_days]


def _rebuild_calendar(pair, since=None):
    """Секонд минус фронт кварталов базы, в единицах базы.

    fair = спот · (r − r_foreign) / 100 · (t секонда − t фронта) / 365:
    разница двух форвардов от одного спота. Спот — спот базы, его нет — фронт.
    У долларовых GD и SV рублёвой ноги нет: r — ставка ФРС, r_foreign = 0,
    спот — фронт, спред в долларах. В поле ruonia бара лежит r.
    days_left — дни до склейки фронта, когда пара перейдёт на следующие кварталы.
    Час без бара одной из ног пропускается, как у остальных пар.
    """
    base = Pair.objects.filter(code=pair.base).first()
    if base is None:
        return 0
    load_from = _load_from(since)
    windows = [
        row for row in _seconds(_quarters(base, load_from, base.future_scale or 1))
        if row["front"] and row["bars"]
    ]
    if not windows:
        return 0
    rate_days = _rate_rows(load_from)
    spot_rows = {}
    if base.foreign_source == "TRI":
        domestic = _stepper([(row.date, row.dfedtaru) for row in rate_days])
        foreign = _stepper([(row.date, 0) for row in rate_days])
    else:
        rates = _pair_rates(base.foreign_source, rate_days)
        domestic = _stepper([(day, value) for day, value, _other in rates])
        foreign = _stepper([(day, value) for day, _value, value in rates])
        spot = Instrument.objects.filter(pair=base, code=base.spot_code).first()
        spot_rows = _spot_ohlc(spot, load_from)
    spots = [_stepper(sorted(_side(spot_rows, index).items())) for index in (0, 1)]
    rows = []
    for window in windows:
        roll, expires = window["roll_at"], window["expires"]
        tenor = max((expires.date() - roll.date()).days, 1)
        for ts in sorted(window["front"]):
            if since is not None and ts < since:
                continue
            if window["listed_at"] is not None and ts < window["listed_at"]:
                continue
            if ts >= roll:
                continue
            far = window["bars"].get(ts)
            if far is None:
                continue
            near = window["front"][ts]
            day = ts.astimezone(timezone.utc).date()
            r, r_foreign = domestic(day), foreign(day)
            values = []
            for index in (0, 1):
                raw = float(far[index]) - float(near[index])
                spot = spots[index](ts) or float(near[index])
                fair = None if r is None or r_foreign is None else spot * (r - r_foreign) / 100.0 * tenor / 365.0
                values.append((raw, spot, fair, None if fair is None else raw - fair))
            (raw_open, _spot_open, _fair_open, rate_open), (raw, spot, fair, rate) = values
            rows.append(SpreadBar(
                pair=pair,
                ts=ts,
                contract_id=window["id"],
                future_close=money(float(far[1])),
                perp_close=money(float(near[1])),
                spot=money(spot),
                raw_spread=money(raw),
                days_left=_days(roll, ts)[0],
                ruonia=money(r),
                foreign_rate=money(r_foreign),
                fair=money(fair),
                spread_rate=money(rate),
                raw_open=money(raw_open),
                rate_open=money(rate_open),
            ))
    return _store(pair, rows, since)


def _rebuild_nymex(pair, since=None):
    """BR Мосбиржи минус BZ NYMEX того же окна, доллары за баррель.

    Обе ноги рассчитываются по одной цене ICE Brent: fair = 0, spread_rate = raw.
    Бар есть, только если в этот час торговали обе биржи и это часы
    Мосбиржи в будни: выходные сессии, праздники Лондона и Нью-Йорка,
    ночь NYMEX и перерывы пропускаются сами. spot — цена BZ, от неё уровни.
    days_left — дни до экспирации BZ, тогда пара переходит на следующий месяц.
    """
    load_from = _load_from(since)
    windows = _traded(_quarters(pair, load_from))
    if not windows:
        return 0
    legs = Instrument.objects.filter(pair=pair, kind=Instrument.Kind.FOREIGN, roll_at__isnull=False)
    if load_from is not None:
        legs = legs.filter(roll_at__gt=load_from)
    legs = list(legs)
    bars = _ohlc_many(legs, load_from)
    foreign = {leg.roll_at: bars[leg.id] for leg in legs}
    rows = []
    for window in windows:
        roll = window["roll_at"]
        far = foreign.get(roll)
        if not far:
            continue
        for ts in sorted(window["bars"]):
            if since is not None and ts < since:
                continue
            if window["listed_at"] is not None and ts < window["listed_at"]:
                continue
            if ts >= roll or not _common_hour(ts):
                continue
            nymex = far.get(ts)
            if nymex is None:
                continue
            moex = window["bars"][ts]
            raw_open = float(moex[0]) - float(nymex[0])
            raw = float(moex[1]) - float(nymex[1])
            rows.append(SpreadBar(
                pair=pair,
                ts=ts,
                contract_id=window["id"],
                future_close=money(float(moex[1])),
                perp_close=money(float(nymex[1])),
                spot=money(float(nymex[1])),
                raw_spread=money(raw),
                days_left=_days(roll, ts)[0],
                ruonia=None,
                foreign_rate=None,
                fair=money(0.0),
                spread_rate=money(raw),
                raw_open=money(raw_open),
                rate_open=money(raw_open),
            ))
    return _store(pair, rows, since)


def _rebuild_cross(pair, since=None):
    """a × b × mult − c за час, где торговали все три ноги, в будний час Мосбиржи.

    Окна — кварталы CME пары (см. market/cross.py), ноги Мосбиржи — кварталы
    того же месяца у пар USD, CNY, EUR. fair = 0, spread_rate = raw; spot —
    цена c (Si или Eu), от неё уровни. days_left — до экспирации CME.
    """
    from market.cross import CROSS, legs, parse_code

    spec = CROSS.get(pair.code)
    if spec is None:
        return 0
    load_from = _load_from(since)
    windows = _traded(_quarters(pair, load_from))
    if not windows:
        return 0
    wanted = {}
    for window in windows:
        a, _b, c = legs(spec, *parse_code(spec, window["code"]))
        wanted[window["id"]] = (a, c)
    symbols = {symbol for pairs in wanted.values() for symbol in pairs}
    instruments = list(Instrument.objects.filter(finam_symbol__in=symbols))
    bars = _ohlc_many(instruments, load_from)
    by_symbol = {instrument.finam_symbol: bars[instrument.id] for instrument in instruments}
    mult = spec["mult"]
    rows = []
    for window in windows:
        a_symbol, c_symbol = wanted[window["id"]]
        a_bars, c_bars = by_symbol.get(a_symbol), by_symbol.get(c_symbol)
        if not a_bars or not c_bars:
            continue
        roll = window["roll_at"]
        b_bars = window["bars"]
        b_hours = sorted(b_bars)
        # Часы задают ноги Мосбиржи: CNH и 6E на CME торгуются тоньше, и в часе
        # может не быть сделки. Тогда берётся последнее закрытие CME не старше
        # CROSS_FILL; придёт свеча CME — пересчёт хвоста заменит его фактом.
        for ts in sorted(set(a_bars) & set(c_bars)):
            if since is not None and ts < since:
                continue
            if window["listed_at"] is not None and ts < window["listed_at"]:
                continue
            if ts >= roll or not _common_hour(ts):
                continue
            a, c = a_bars[ts], c_bars[ts]
            b = b_bars.get(ts)
            if b is None:
                if _m5():
                    b = _filled(b_bars, b_hours, ts, FILL_M5, CME)
                    if b is None:
                        continue
                else:
                    index = bisect.bisect_left(b_hours, ts)
                    if index == 0 or ts - b_hours[index - 1] > CROSS_FILL:
                        continue
                    last = b_bars[b_hours[index - 1]][1]
                    b = (last, last)
            synthetic = [float(a[index]) * float(b[index]) * mult for index in (0, 1)]
            raw_open, raw = synthetic[0] - float(c[0]), synthetic[1] - float(c[1])
            rows.append(SpreadBar(
                pair=pair, ts=ts, contract_id=window["id"],
                future_close=money(synthetic[1]), perp_close=money(float(c[1])), spot=money(float(c[1])),
                raw_spread=money(raw), days_left=_days(roll, ts)[0], ruonia=None, foreign_rate=money(float(b[1])),
                fair=money(0.0), spread_rate=money(raw), raw_open=money(raw_open), rate_open=money(raw_open),
            ))
    return _store(pair, rows, since)


def _spot_product(series, ts, limit):
    opened = closed = 1
    for bars, times in series:
        prices = bars.get(ts)
        if prices is None:
            index = bisect.bisect_left(times, ts)
            if not index or ts - times[index - 1] > limit:
                return None
            last = bars[times[index - 1]][1]
            prices = (last, last)
        opened *= prices[0]
        closed *= prices[1]
    return opened, closed


def _rebuild_spotfx(pair, since=None):
    """a × курс × mult − c. Для CR/Eu курс равен USDCNY × EURUSD.

    Окна — кварталы c у её пары (Si у USD, Eu у EUR), a — квартал того же месяца
    (склейка в пределах недели). На секондах цены обеих ног следующего квартала.
    Часы задают ноги Мосбиржи; если в часе нет
    котировки спота, берётся последняя не старше CROSS_FILL (на 5 мин — FILL_M5).
    """
    from market.spotfx import SPOTFX, tickers

    spec = SPOTFX.get(pair.code)
    if spec is None:
        return 0
    required = tickers(pair.code)
    spots = list(Instrument.objects.filter(code__in=required))
    owners = {code: Pair.objects.filter(code=code).first() for code in (spec["a_owner"], spec["c_owner"])}
    if len(spots) != len(required) or None in owners.values():
        return 0
    load_from = _load_from(since)
    quarters = _quarters(owners[spec["c_owner"]], load_from)
    windows = _traded(_seconds(quarters) if pair.base else quarters)
    a_quarters = _traded(_quarters(owners[spec["a_owner"]], load_from))
    if not windows or not a_quarters:
        return 0
    spot_rows = _ohlc_many(spots, load_from)
    spot_series = [(bars, sorted(bars)) for bars in spot_rows.values()]
    limit = FILL_M5 if _m5() else CROSS_FILL
    mult = spec["mult"]
    rows = []
    for window in windows:
        roll = window["roll_at"]
        near = [row for row in a_quarters if abs(row["expires"] - window["expires"]) <= timedelta(days=7)]
        if not near:
            continue
        a_bars, c_bars = near[0]["bars"], window["bars"]
        for ts in sorted(set(a_bars) & set(c_bars)):
            if since is not None and ts < since:
                continue
            if window["listed_at"] is not None and ts < window["listed_at"]:
                continue
            if ts >= roll or not _common_hour(ts):
                continue
            b = _spot_product(spot_series, ts, limit)
            if b is None:
                continue
            a, c = a_bars[ts], c_bars[ts]
            synthetic = [float(a[index]) * float(b[index]) * mult for index in (0, 1)]
            raw_open, raw = synthetic[0] - float(c[0]), synthetic[1] - float(c[1])
            rows.append(SpreadBar(
                pair=pair, ts=ts, contract_id=window["id"],
                future_close=money(synthetic[1]), perp_close=money(float(c[1])), spot=money(float(c[1])),
                raw_spread=money(raw), days_left=_days(roll, ts)[0], ruonia=None, foreign_rate=money(float(b[1])),
                fair=money(0.0), spread_rate=money(raw), raw_open=money(raw_open), rate_open=money(raw_open),
            ))
    return _store(pair, rows, since)


def _rebuild_cocoa(pair, since=None):
    """CC MOEX × 1 000 000 / CC@IFUS − Si в пунктах Si, в часы, когда торговали CC и Si.

    Окна — контракты CC Мосбиржи пары (market/cocoa.py), склейка после первого рабочего дня
    их месяца. CC@IFUS — виртуальная нога: последняя известная цена любой давности (_spot_ohlc).
    Si — первый квартал пары USD с экспирацией после склейки окна. fair = 0; spot — цена Si.
    """
    from market import cocoa

    owner = Pair.objects.filter(code="USD").first()
    ice = Instrument.objects.filter(pair=pair, code=cocoa.ICE_CODE).first()
    if owner is None or ice is None:
        return 0
    load_from = _load_from(since)
    windows = _traded(_quarters(pair, load_from))
    si_quarters = _traded(_quarters(owner, load_from))
    if not windows or not si_quarters:
        return 0
    ice_bars = _spot_ohlc(ice, load_from)
    ice_times = sorted(ice_bars)
    rows = []
    for window in windows:
        si = cocoa.si_for(window["roll_at"], si_quarters)
        if si is None:
            continue
        roll = window["roll_at"]
        cc_bars, si_bars = window["bars"], si["bars"]
        for ts in sorted(set(cc_bars) & set(si_bars)):
            if since is not None and ts < since:
                continue
            if window["listed_at"] is not None and ts < window["listed_at"]:
                continue
            if ts >= roll:
                continue
            index = bisect.bisect_right(ice_times, ts)
            if index == 0:
                continue
            # CC@IFUS до склейки — ещё прошлый ICE-месяц: в новом окне ждём его первую свечу.
            opened = window["listed_at"]
            if _span() is None and opened is not None and ice_times[index - 1] < opened:
                continue
            b = ice_bars.get(ts) or (ice_bars[ice_times[index - 1]][1],) * 2
            if not float(b[1]) or not float(b[0]):
                continue
            a, c = cc_bars[ts], si_bars[ts]
            synthetic = [float(a[i]) * cocoa.MULT / float(b[i]) for i in (0, 1)]
            raw_open, raw = synthetic[0] - float(c[0]), synthetic[1] - float(c[1])
            rows.append(SpreadBar(
                pair=pair, ts=ts, contract_id=window["id"],
                future_close=money(synthetic[1]), perp_close=money(float(c[1])), spot=money(float(c[1])),
                raw_spread=money(raw), days_left=_days(roll, ts)[0], ruonia=None, foreign_rate=money(float(b[1])),
                fair=money(0.0), spread_rate=money(raw), raw_open=money(raw_open), rate_open=money(raw_open),
            ))
    return _store(pair, rows, since)


def _rebuild_ngnymex(pair, since=None):
    """NG Мосбиржи минус NG NYMEX месяцем позже, $/MMBtu, только общие будние часы Мосбиржи.

    Окна — ноги NYMEX пары (market/ngnymex.py), ноги Мосбиржи — по символу.
    fair = 0, spread_rate = raw, spot — цена NYMEX, от неё уровни.
    С base (NGNYMEX2) — окна базы, а цены обеих ног — следующего окна (_seconds).
    """
    from market.ngnymex import moex_code

    load_from = _load_from(since)
    if pair.base:
        owner = Pair.objects.filter(code=pair.base).first()
        windows = _traded([
            {**row, "moex": moex_code(row["second"])}
            for row in _seconds([{**window, "second": window["code"]} for window in _quarters(owner, load_from)])
        ]) if owner is not None else []
    else:
        windows = [{**window, "moex": moex_code(window["code"])} for window in _traded(_quarters(pair, load_from))]
    if not windows:
        return 0
    # Нога Мосбиржи — по коду (NGZ2026): символ NGZ6@RTSX повторяется раз в десять лет.
    moex_of = {window["id"]: window["moex"] for window in windows}
    instruments = list(Instrument.objects.filter(code__in=set(moex_of.values())))
    bars = _ohlc_many(instruments, load_from)
    by_symbol = {instrument.code: bars[instrument.id] for instrument in instruments}
    rows = []
    for window in windows:
        moex_bars = by_symbol.get(moex_of[window["id"]])
        if not moex_bars:
            continue
        roll = window["roll_at"]
        for ts in sorted(window["bars"]):
            if since is not None and ts < since:
                continue
            if window["listed_at"] is not None and ts < window["listed_at"]:
                continue
            if ts >= roll or not _common_hour(ts):
                continue
            moex = moex_bars.get(ts)
            if moex is None:
                continue
            nymex = window["bars"][ts]
            raw_open, raw = float(moex[0]) - float(nymex[0]), float(moex[1]) - float(nymex[1])
            rows.append(SpreadBar(
                pair=pair, ts=ts, contract_id=window["id"],
                future_close=money(float(moex[1])), perp_close=money(float(nymex[1])), spot=money(float(nymex[1])),
                raw_spread=money(raw), days_left=_days(roll, ts)[0], ruonia=None, foreign_rate=None,
                fair=money(0.0), spread_rate=money(raw), raw_open=money(raw_open), rate_open=money(raw_open),
            ))
    return _store(pair, rows, since)


def _rebuild_listed(pair, since=None):
    """Готовый спред биржи (NGX6NGZ6@RTSX): raw — его цена, fair = 0.

    Ноги не нужны: Мосбиржа котирует календарь одним инструментом. Уровни
    у такой пары абсолютные, в единицах спреда ($/MMBtu), поэтому spot = 1:
    движок умножает уровень на spot (strategy/engine.py).
    """
    load_from = _load_from(since)
    windows = _traded(_quarters(pair, load_from))
    if not windows:
        return 0
    rows = []
    for window in windows:
        roll = window["roll_at"]
        for ts in sorted(window["bars"]):
            if since is not None and ts < since:
                continue
            if window["listed_at"] is not None and ts < window["listed_at"]:
                continue
            if ts >= roll:
                continue
            opened, closed = (float(value) for value in window["bars"][ts])
            rows.append(SpreadBar(
                pair=pair, ts=ts, contract_id=window["id"],
                future_close=money(closed), perp_close=money(closed), spot=money(1.0),
                raw_spread=money(closed), days_left=_days(roll, ts)[0], ruonia=None, foreign_rate=None,
                fair=money(0.0), spread_rate=money(closed), raw_open=money(opened), rate_open=money(opened),
            ))
    return _store(pair, rows, since)


OZ_GRAMS = 31.1034768
# Чей вечный в треугольнике. Ключ — pair.tri_code: у секондов это база.
TRI_PERP = {"TRIGD": "GOLD", "TRISV": "SILVER", "TRIGL": "GOLD", "TRIGDS": "GOLD", "TRISVS": "SILVER"}
# Треугольники со спотом металла вместо вечного (GLDRUB_TOM, SLVRUB_TOM): фандинга нет.
TRI_SPOT = {"TRIGDS", "TRISVS"}
# Чьи кварталы металла берёт треугольник, если не свои.
TRI_OWNER = {"TRIGDS": "TRIGD", "TRISVS": "TRISV"}


def _common_hour(ts):
    """Будний час ФОРТС 04:00–20:00 UTC: у ног на CME и NYMEX сессий выходного дня нет.

    Пары только из ног ФОРТС (треугольники) берут forts_hour — с выходными.
    На 5 минутах — внутри сессии: 04:00–20:50, бары 20:50+ уже не торговые.
    """
    ts = ts.astimezone(timezone.utc) if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    if ts.weekday() >= 5:
        return False
    if _m5():
        return in_session(FORTS, ts)
    return 4 <= ts.hour <= 20


def _forts_ok(ts):
    """Бар внутри сессии ФОРТС с выходными: час на H1, 5-минутка на M5."""
    return in_session(FORTS, ts) if _m5() else forts_hour(ts)


def _filled(bars, times, ts, limit, kind):
    """Последнее закрытие редкой ноги (спот, CNH, 6E): только в её сессию и не старше limit."""
    if not in_session(kind, ts):
        return None
    index = bisect.bisect_left(times, ts)
    if index == 0 or ts - times[index - 1] > limit:
        return None
    last = bars[times[index - 1]][1]
    return (last, last)


def _window_price(contracts, ts, roll=None):
    """Цена ноги в час ts: контракт, в окне которого этот час.

    В режиме истории окна перекрываются — берётся нога с той же склейкой (roll).
    """
    if roll is not None and _span() is not None:
        for contract in contracts:
            if contract["roll_at"] == roll and ts < roll and (contract["listed_at"] is None or ts >= contract["listed_at"]):
                price = contract["bars"].get(ts)
                if price is not None:
                    return price, contract
        if getattr(_history, "contract_id", None) is not None:
            return None, None  # В истории выбранной серии нельзя подставлять соседний квартал.
    for contract in contracts:
        left = contract["listed_at"]
        if left is not None and ts < left:
            continue
        if ts >= contract["roll_at"]:
            continue
        price = contract["bars"].get(ts)
        if price is not None:
            return price, contract
    return None, None


def _days(roll, ts):
    day = ts.astimezone(timezone.utc).date() if ts.tzinfo else ts.date()
    return max((roll.date() - day).days, 1), day


def _tri_rates(load_from):
    """RUONIA и ставка ФРС на дату, последние известные."""
    rate_days = _rate_rows(load_from)
    return (
        _stepper([(row.date, row.ruonia) for row in rate_days]),
        _stepper([(row.date, row.dfedtaru) for row in rate_days]),
    )


def _si_contracts(usd, load_from):
    scale = usd.future_scale if usd.future_scale and usd.future_scale > 1 else 1000
    return _quarters(usd, load_from, scale)


def _legs(pair, *quarters):
    """Квартальные ноги треугольника: свои или, у пары с base, вторые."""
    if pair.base:
        quarters = [_seconds(rows) for rows in quarters]
    return [_traded(rows) for rows in quarters]


def _tri_values(metal_usd, dollar, perp_rub, ruonia, fed, days):
    """raw, fair и очищенный спред треугольника в рублях за грамм."""
    perp_gram = float(perp_rub)
    raw = (float(metal_usd) * float(dollar) - perp_gram * OZ_GRAMS) / OZ_GRAMS
    # Ставку ФРС можно убрать: у синтетики металл_USD × SI долларовая
    # ставка сокращается, и кэрри остаётся ≈ RUONIA. Оставлена намеренно.
    fair = perp_gram * ((ruonia or 0) + (fed or 0)) / 100.0 * days / 365.0
    return raw, fair, raw - fair


def _tri_row(pair, ts, contract_id, roll, rates, metal_usd, dollar, perp_rub, window_roll=None):
    """SpreadBar треугольника. Цены ног — пары (open, close).

    roll — ближайшая экспирация ног, по ней срок в fair. window_roll —
    склейка окна для days_left. У секондов это склейка фронта, она раньше.
    """
    days = _days(roll, ts)[0]
    day = ts.astimezone(timezone.utc).date() if ts.tzinfo else ts.date()
    ruonia, fed = rates[0](day), rates[1](day)
    raw, fair, cleaned = _tri_values(metal_usd[1], dollar[1], perp_rub[1], ruonia, fed, days)
    raw_open, _fair_open, cleaned_open = _tri_values(metal_usd[0], dollar[0], perp_rub[0], ruonia, fed, days)
    return SpreadBar(
        pair=pair,
        ts=ts,
        contract_id=contract_id,
        future_close=money(float(metal_usd[1]) * float(dollar[1]) / OZ_GRAMS),
        perp_close=money(float(perp_rub[1])),
        spot=money(float(perp_rub[1])),
        raw_spread=money(raw),
        days_left=_days(window_roll or roll, ts)[0],
        ruonia=None if ruonia is None else money(ruonia),
        foreign_rate=money(dollar[1]),
        fair=money(fair),
        spread_rate=money(cleaned),
        raw_open=money(raw_open),
        rate_open=money(cleaned_open),
    )


def _rebuild_tri(pair, since=None):
    """GD+SI−GLDRUBF, SV+SI−SLVRUBF или GD+SI−GL. С base — на вторых кварталах.

    SI — на (RUONIA − ставка ФРС) и свой срок, металл — на ставку ФРС,
    рублёвая нога — на RUONIA. raw остаётся грязным. Склейка — самая ранняя из ног.
    foreign_rate у треугольника хранит курс SI, а не ставку.
    """
    if pair.tri_code == "TRIGL":
        return _rebuild_trigl(pair, since)
    load_from = _load_from(since)
    metal = Pair.objects.filter(code=TRI_PERP.get(pair.tri_code, "")).first()
    usd = Pair.objects.filter(code="USD").first()
    owner = Pair.objects.filter(code=TRI_OWNER.get(pair.tri_code, pair.tri_code)).first()
    if metal is None or usd is None or owner is None:
        return 0
    third = metal.spot_code if pair.tri_code in TRI_SPOT else metal.perp_code
    perp = Instrument.objects.filter(pair=metal, code=third).first()
    perp_bars = _ohlc(perp, load_from)
    perp_times = sorted(perp_bars)
    # На 5 минутах спот металла торгуется реже ног ФОРТС: последняя его цена — в его сессию и не старше FILL_M5.
    fill_spot = _m5() and pair.tri_code in TRI_SPOT
    si_contracts, metal_contracts = _legs(pair, _si_contracts(usd, load_from), _quarters(owner, load_from))
    if not perp_bars or not si_contracts or not metal_contracts:
        return 0
    rates = _tri_rates(load_from)
    rows = []
    for contract in metal_contracts:
        for ts in sorted(contract["bars"]):
            if since is not None and ts < since:
                continue
            if not _forts_ok(ts):
                continue
            left = contract["listed_at"]
            if left is not None and ts < left:
                continue
            if ts >= contract["roll_at"]:
                continue
            metal_usd = contract["bars"].get(ts)
            perp_rub = perp_bars.get(ts)
            if perp_rub is None and fill_spot:
                perp_rub = _filled(perp_bars, perp_times, ts, FILL_M5, METAL_SPOT)
            dollar, si = _window_price(si_contracts, ts, contract["roll_at"])
            if metal_usd is None or perp_rub is None or dollar is None:
                continue
            roll = contract["expires"]
            if si is not None and si["expires"] < roll:
                roll = si["expires"]
            rows.append(_tri_row(
                pair, ts, contract["id"], roll, rates, metal_usd, dollar, perp_rub, contract["roll_at"],
            ))
    return _store(pair, rows, since)


def _rebuild_trigl(pair, since=None):
    """GD+SI−GL. Все три ноги квартальные и уже в базе. С base — все вторые."""
    load_from = _load_from(since)
    gold = Pair.objects.filter(code="GOLD").first()
    gd = Pair.objects.filter(code="TRIGD").first()
    usd = Pair.objects.filter(code="USD").first()
    if gold is None or gd is None or usd is None:
        return 0
    gl_contracts, gd_contracts, si_contracts = _legs(
        pair, _quarters(gold, load_from), _quarters(gd, load_from), _si_contracts(usd, load_from),
    )
    if not gl_contracts or not gd_contracts or not si_contracts:
        return 0
    rates = _tri_rates(load_from)
    rows = []
    for gl in gl_contracts:
        for ts in sorted(gl["bars"]):
            if since is not None and ts < since:
                continue
            if not _forts_ok(ts):
                continue
            left = gl["listed_at"]
            if left is not None and ts < left:
                continue
            if ts >= gl["roll_at"]:
                continue
            gl_rub = gl["bars"].get(ts)
            gd_usd, gd_contract = _window_price(gd_contracts, ts, gl["roll_at"])
            dollar, si = _window_price(si_contracts, ts, gl["roll_at"])
            if gl_rub is None or gd_usd is None or dollar is None:
                continue
            roll = gl["expires"]
            if gd_contract is not None and gd_contract["expires"] < roll:
                roll = gd_contract["expires"]
            if si is not None and si["expires"] < roll:
                roll = si["expires"]
            rows.append(_tri_row(pair, ts, gl["id"], roll, rates, gd_usd, dollar, gl_rub, gl["roll_at"]))
    return _store(pair, rows, since)


def _store(pair, rows, since=None):
    """Без since — заменить ряд пары целиком, с since — только хвост."""
    if _span() is not None:
        wanted = _history.contract_id
        _history.rows.extend(row for row in rows if wanted is None or row.contract_id == wanted)
        return len(rows)
    if not rows and since is None:
        return 0
    by_ts = {}
    for row in rows:
        by_ts[row.ts] = row
    rows = [by_ts[ts] for ts in sorted(by_ts)]
    with _lock, transaction.atomic():
        model = SpreadBarM5 if _m5() else SpreadBar
        if model is SpreadBarM5:
            # Ряды пересчёта одинаковые: на M5 те же поля переносятся в свою таблицу.
            rows = [SpreadBarM5(**{field: getattr(row, field) for field in BAR_FIELDS}) for row in rows]
        stale = model.objects.filter(pair=pair)
        if since is not None:
            stale = stale.filter(ts__gte=since)
        stale.delete()
        model.objects.bulk_create(rows, batch_size=500)
    return len(rows)
