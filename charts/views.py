"""Страница графика и её JSON.

Уровни, режим входа и база цены живут в браузере у каждого пользователя
и приходят параметрами запроса. Стратегия считается на лету и в базу
ничего не пишет. Без параметров берутся уровни, сохранённые у пары.
"""

import hashlib
import json
import threading
import time
from collections import OrderedDict

from django.db.models import Count, Max
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.http import HttpResponse, HttpResponseNotModified, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_http_methods
from django.shortcuts import render

from access.groups import ANALYST, TITLES, group_of, is_viewer
from charts import frames
from charts.models import PublishedChannel
from market.models import Candle, Instrument, Pair
from strategy.models import SpreadBar
from strategy.runner import BASES, notional_of, priced, spread_rows

# Ответ /api/spread/ без изменений в барах отдаётся как 304 без пересчёта.
# Раз в столько секунд он всё равно пересчитывается: ставки, фандинг и
# уровни пары в админке меняются без новых баров.
ETAG_TTL = 600


def viewer_pairs(request):
    """Активные пары группы: «Просмотру» — только отмеченные «для просмотра» в админке."""
    pairs = Pair.objects.filter(active=True)
    return pairs.filter(viewer=True) if is_viewer(request) else pairs


def _pair(code, request=None):
    pairs = Pair.objects.filter(active=True) if request is None else viewer_pairs(request)
    if code:
        return pairs.filter(code=code).first() or pairs.order_by("code").first()
    return pairs.order_by("code").first()


def _contracts(pair):
    """Кварталы, чьи окна делят ряд пары. У календаря и секондов это фронты базы."""
    if pair is None:
        return []
    owner = pair
    if pair.quarters_code != pair.code:
        owner = Pair.objects.filter(code=pair.quarters_code).first() or pair
    return list(
        Instrument.objects.filter(pair=owner, kind=Instrument.Kind.FUTURE, roll_at__isnull=False)
        .order_by("roll_at")
        .values_list("code", flat=True)
    )


def _labels(pair, codes):
    """Подписи окон у календаря и секондов: Z2026/H2027 — фронт и второй квартал.

    У BRNYMEX — коды обеих бирж: BRZ6/BZF27.
    """
    if pair is not None and pair.nymex:
        return {
            moex: f"{moex_symbol.split('@')[0]}/{nymex_symbol.split('@')[0]}"
            for moex, moex_symbol, nymex_symbol in _nymex_windows(pair, codes)
        }
    if pair is None or not pair.base:
        return {}
    if pair.ngnymex:
        # NGNYMEX2: ноги следующего окна, NGF7/NGG27.
        from market.ngnymex import next_legs
        return {code: "/".join(symbol.split("@")[0] for symbol in next_legs(code)[1:]) for code in codes}
    root = pair.future_root

    def short(code):
        return code[len(root):] if root and code.startswith(root) else code
    return {code: f"{short(code)}/{short(second)}" for code, second in zip(codes, codes[1:])}


def _nymex_windows(pair, codes):
    """(код BR, символ BR, символ BZ) окон из codes. Ноги одного окна — с одним roll_at."""
    legs = Instrument.objects.filter(pair=pair, roll_at__isnull=False)
    foreign = {
        roll: symbol for roll, symbol in
        legs.filter(kind=Instrument.Kind.FOREIGN).values_list("roll_at", "finam_symbol")
    }
    return [
        (code, symbol, foreign[roll])
        for code, symbol, roll in legs.filter(kind=Instrument.Kind.FUTURE, code__in=codes)
        .values_list("code", "finam_symbol", "roll_at")
        if roll in foreign
    ]


def _window(codes, start, end):
    if start and end and start in codes and end in codes:
        left, right = codes.index(start), codes.index(end)
        if left > right:
            left, right = right, left
        return codes[left:right + 1]
    return codes


def _ohlc(instrument, since, scale=1, model=Candle):
    rows = model.objects.filter(instrument=instrument)
    if since is not None:
        rows = rows.filter(ts__gte=since)
    return {
        ts: (float(open_) / scale, float(high) / scale, float(low) / scale, float(close) / scale)
        for ts, open_, high, low, close in rows.values_list("ts", "open", "high", "low", "close")
    }


def _points(pair, start="", end="", basis="close", rows=None, model=Candle):
    """rows — бары пары, если уже прочитаны; model — свечи ног (Candle или MinuteCandle на 5м/15м)."""
    if pair is None:
        return []
    codes = _window(_contracts(pair), start, end)
    allowed = set(codes)
    bars = [bar for bar in (spread_rows(pair) if rows is None else rows) if bar.contract__code in allowed]
    if not bars:
        return []
    since = bars[0].ts
    perp_ohlc = {}
    # Свечи кварталов — по контрактам: у фронта и секонда бывают свечи в одни и те же часы,
    # и слитые в один словарь они давали свечу бара по чужому кварталу.
    future_ohlc = {}
    legs = {}
    inner = _inner_range(pair, codes, since) if model is Candle else {}
    if pair.calendar:
        legs = _calendar_legs(pair, codes, since, model)
    elif pair.nymex:
        legs = _nymex_legs(pair, codes, since, model)
    elif pair.foreign_source != "TRI" and not pair.cross and not pair.listed and not pair.ngnymex and not pair.spotfx and not pair.cocoa:
        scale = pair.future_scale or 1
        perp = Instrument.objects.filter(pair=pair, code=pair.perp_code).first()
        if perp is not None:
            perp_ohlc = _ohlc(perp, since, model=model)
        for instrument in Instrument.objects.filter(pair=pair, kind=Instrument.Kind.FUTURE, code__in=codes):
            future_ohlc[instrument.code] = _ohlc(instrument, since, scale, model)
    points = []
    for bar in bars:
        raw, rate = priced(bar, basis)
        future = future_ohlc.get(bar.contract__code, {}).get(bar.ts)
        perp_bar = perp_ohlc.get(bar.ts)
        if legs:
            near, far = legs.get(bar.contract__code, ({}, {}))
            perp_bar, future = near.get(bar.ts), far.get(bar.ts)
        # Треугольники сюда не входят: их синтетическая нога — произведение независимых
        # цен (золото в $ × курс), «максимум × максимум» тени не оценивает. Их тени — только
        # из настоящего хода спреда по 5-минуткам (inner ниже), иначе свеча — одно тело.
        if future and perp_bar:
            # Ноги — один актив и двигаются вместе: максимум спреда ≈ максимум − максимум,
            # минимум ≈ минимум − минимум. «Максимум − минимум» складывал диапазоны ног
            # и давал тени шире любого реального хода спреда.
            opened = future[0] - perp_bar[0]
            closed = future[3] - perp_bar[3]
            high = max(future[1] - perp_bar[1], future[2] - perp_bar[2], opened, closed)
            low = min(future[1] - perp_bar[1], future[2] - perp_bar[2], opened, closed)
        else:
            closed = float(bar.raw_spread)
            opened = closed if bar.raw_open is None else float(bar.raw_open)
            high, low = max(opened, closed), min(opened, closed)
        inside = inner.get((bar.contract__code, bar.ts))
        if inside is not None:
            # Настоящий ход спреда внутри часа — по его 5-минутным барам.
            high, low = max(inside[0], opened, closed), min(inside[1], opened, closed)
        points.append({
            "t": bar.ts.isoformat(),
            "contract": bar.contract__code,
            "raw": raw,
            "rate": rate,
            "days": bar.days_left,
            "price": float(bar.spot or bar.perp_close or 0),
            "candle": {"o": opened, "h": high, "l": low, "c": closed},
        })
    return points


def _inner_range(pair, codes, since):
    """(контракт, час) → (максимум, минимум) сырого спреда по его 5-минутным барам внутри часа.

    Тени часовой свечи из настоящего хода спреда; где 5-минуток спреда нет — пусто,
    и тени оцениваются по свечам ног.
    """
    from strategy.models import SpreadBarM5
    found = {}
    rows = (SpreadBarM5.objects.filter(pair=pair, ts__gte=since, contract__code__in=list(codes))
            .values_list("contract__code", "ts", "raw_open", "raw_spread"))
    for code, ts, opened, closed in rows:
        key = (code, ts.replace(minute=0, second=0, microsecond=0))
        values = [float(closed)] + ([] if opened is None else [float(opened)])
        old = found.get(key)
        found[key] = (max(values), min(values)) if old is None else (max(old[0], *values), min(old[1], *values))
    return found


def _calendar_legs(pair, codes, since, model=Candle):
    """Фронт → (свечи фронта, свечи второго квартала) в единицах базы."""
    base = Pair.objects.filter(code=pair.base).first()
    if base is None:
        return {}
    scale = base.future_scale or 1
    quarters = list(
        Instrument.objects.filter(pair=base, kind=Instrument.Kind.FUTURE, roll_at__isnull=False).order_by("roll_at")
    )
    wanted = set(codes)
    return {
        front.code: (_ohlc(front, since, scale, model), _ohlc(second, since, scale, model))
        for front, second in zip(quarters, quarters[1:])
        if front.code in wanted
    }


def _nymex_legs(pair, codes, since, model=Candle):
    """BR → (свечи BZ, свечи BR): свеча спреда BR − BZ, как у календаря."""
    legs = Instrument.objects.filter(pair=pair, roll_at__isnull=False)
    foreign = {leg.roll_at: leg for leg in legs.filter(kind=Instrument.Kind.FOREIGN)}
    return {
        moex.code: (_ohlc(foreign[moex.roll_at], since, model=model), _ohlc(moex, since, model=model))
        for moex in legs.filter(kind=Instrument.Kind.FUTURE, code__in=codes)
        if moex.roll_at in foreign
    }


def _percents(request, key):
    """Список процентов из параметра запроса. Нет параметра — None."""
    if key not in request.GET:
        return None
    values = []
    for item in request.GET.get(key, "").split(","):
        item = item.strip().replace(",", ".")
        if not item:
            continue
        try:
            values.append(float(item) / 100)
        except ValueError:
            continue
    return values


def _user_levels(request, pair):
    """Уровни из браузера: доли спота со знаком. Не прислал ни одного — уровни пары."""
    from strategy.engine import pair_levels
    sent = [_percents(request, key) for key in ("long", "short", "ltp", "stp")]
    if all(item is None for item in sent):
        return pair_levels(pair)
    return tuple(item or [] for item in sent)


def _settings(request):
    basis = request.GET.get("basis", "close")
    return {
        "entry_mode": "reverse" if request.GET.get("entry") == "reverse" else "touch",
        "average": request.GET.get("average", "1") != "0",
        "basis": basis if basis in BASES else "close",
        "tp_all": request.GET.get("tp") == "all",
    }


def _strategy(pair, request, codes, rows=None, frame="H1"):
    """PNL, число сделок и открытая позиция для выбранного окна контрактов на таймфрейме frame."""
    from strategy.runner import pass_pair
    options = _settings(request)
    points, trades, opened = pass_pair(pair, levels=_user_levels(request, pair), rows=rows,
                                       no_trade_bars=frames.quiet_bars(frame), **options)
    allowed = set(codes)
    pnl = [point for point in points if point["contract"] in allowed]
    stamps = {point["t"] for point in pnl}
    closed = sum(1 for trade in trades if trade["exit"].isoformat() in stamps)
    summary = None
    if opened is not None:
        summary = {
            "side": opened["side"],
            "n": opened["n"],
            "contract": opened["contract"],
            "entry": opened["entry"].isoformat() if opened["entry"] else "",
            "price": opened["price"],
            "fund": opened["fund"],
        }
    return pnl, closed, summary


def _levels(pair, chosen=None):
    from strategy.engine import pair_levels
    empty = {
        "long": [], "short": [], "long_tp": [], "short_tp": [],
        "long_pcts": [], "short_pcts": [], "long_tp_pcts": [], "short_tp_pcts": [],
        "pcts": [], "tp_pcts": [], "tp": [], "spot": None,
    }
    if pair is None:
        return empty
    long_pcts, short_pcts, long_tp, short_tp = chosen or pair_levels(pair)
    last = _level_spot(pair)
    payload = {
        "long_pcts": list(long_pcts),
        "short_pcts": list(short_pcts),
        "long_tp_pcts": list(long_tp),
        "short_tp_pcts": list(short_tp),
        "pcts": list(long_pcts),
        "tp_pcts": list(long_tp),
        "spot": last,
        "absolute": pair.absolute_levels,
    }
    if last is None:
        payload.update({"long": [], "short": [], "long_tp": [], "short_tp": [], "tp": []})
        return payload
    price = float(last)
    payload.update({
        "long": [price * pct for pct in long_pcts],
        "short": [price * pct for pct in short_pcts],
        "long_tp": [price * pct for pct in long_tp],
        "short_tp": [price * pct for pct in short_tp],
        "tp": [price * pct for pct in long_tp] + [price * pct for pct in short_tp],
    })
    return payload


def _level_spot(pair):
    """Цена, от которой уровни — проценты.

    У треугольника это вечный металл, руб/грамм. У календаря — спот
    последнего бара: спот базы или, у GD и SV, фронт. У BRNYMEX — цена BZ,
    у кросс-пар — Si или Eu. У календаря NG уровни абсолютные: 1.
    """
    if pair.absolute_levels:
        return 1.0
    if pair.calendar or pair.zero_fair:
        last = SpreadBar.objects.filter(pair=pair).order_by("-ts").values_list("spot", flat=True).first()
        return None if last is None else float(last)
    if pair.foreign_source == "TRI":
        from strategy.rebuild import TRI_PERP, TRI_SPOT
        metal = Pair.objects.filter(code=TRI_PERP.get(pair.tri_code, "")).first()
        if metal is None:
            return None
        third = metal.spot_code if pair.tri_code in TRI_SPOT else metal.perp_code
        perp = Instrument.objects.filter(pair=metal, code=third).first()
    else:
        perp = Instrument.objects.filter(pair=pair, code=pair.spot_code).first()
        if perp is None:
            perp = Instrument.objects.filter(pair=pair, code=pair.perp_code).first()
    if perp is None:
        return None
    last = Candle.objects.filter(instrument=perp).order_by("-ts").values_list("close", flat=True).first()
    return None if last is None else float(last)


def _funding(pair):
    if pair is not None and pair.foreign_source == "EWMA14":
        from rates.models import FundingPoint
        return [
            {"d": ts.date().isoformat(), "v": float(rate)}
            for ts, rate in FundingPoint.objects.filter(pair=pair).order_by("ts").values_list("ts", "rate")
        ]
    from rates.models import FundingDay
    from rates.funding import funding_field
    if pair is not None and (pair.calendar or pair.zero_fair):
        return []
    if pair is not None and pair.foreign_source == "TRI":
        from strategy.rebuild import TRI_SPOT
        if pair.tri_code == "TRIGL" or pair.tri_code in TRI_SPOT:
            return []
        from strategy.rebuild import TRI_PERP
        metal = Pair.objects.filter(code=TRI_PERP.get(pair.tri_code, "")).first()
        field = funding_field(metal)
    else:
        field = funding_field(pair)
    return [
        {"d": day.isoformat(), "v": float(value)}
        for day, value in FundingDay.objects.order_by("date").values_list("date", field)
        if value is not None
    ]


def _funding_scale(pair):
    """Во сколько единиц спреда записан один фандинг.

    Валюта — за контракт 1000, золото — за грамм, серебро — за контракт
    100 граммов при цене за грамм. Треугольник берёт шкалу своего металла,
    чтобы фандинг и контанго были в одних рублях за грамм.
    """
    if pair is None:
        return 1000
    if pair.calendar or pair.zero_fair:
        return 1
    if pair.foreign_source == "TRI":
        return 100 if pair.tri_code == "TRISV" else 1
    if pair.code == "SILVER":
        return 100
    if pair.code == "GOLD":
        return 1
    return pair.lot or 1000


def _current(pair, contracts):
    """Текущий контракт: первый, чья склейка ещё впереди; все склеились — последний."""
    if not contracts:
        return ""
    owner = pair
    if pair.quarters_code != pair.code:
        owner = Pair.objects.filter(code=pair.quarters_code).first() or pair
    ahead = (
        Instrument.objects.filter(pair=owner, kind=Instrument.Kind.FUTURE, code__in=contracts, roll_at__gt=timezone.now())
        .order_by("roll_at").values_list("code", flat=True).first()
    )
    return ahead or contracts[-1]


def _range(request, contracts, pair=None):
    """Окно контрактов из адреса. Не задано — только текущий контракт, а не вся история.

    Задан один край — второй тоже текущий, но окно не переворачивается.
    """
    if not contracts:
        return "", ""
    start = request.GET.get("from", "")
    end = request.GET.get("to", "")
    current = _current(pair, contracts) if pair is not None else contracts[-1]
    if start not in contracts:
        start = current if end not in contracts else min(current, end, key=contracts.index)
    if end not in contracts:
        end = max(current, start, key=contracts.index)
    return start, end
    current = _current(pair, contracts) if pair is not None else (contracts[-1] if contracts else "")
    if start not in contracts:
        start = current if end not in contracts or contracts.index(end) >= contracts.index(current) else end
    if end not in contracts:
        end = current if contracts.index(start) <= contracts.index(current) else start
    return start, end


LAST_PAIR_COOKIE = "spread_pair"


def last_pair_code(request):
    """Пара из адреса, иначе последняя выбранная (cookie ставят страницы спредов и аналитики)."""
    code = request.GET.get("pair", "") or request.COOKIES.get(LAST_PAIR_COOKIE, "")
    return code if viewer_pairs(request).filter(code=code).exists() else ""


@ensure_csrf_cookie
def home(request):
    """Каркас страницы. Данные с настройками браузера приходят первым же /api/spread/.

    Зрителю — только его пары, без рисования, стратегий и индикаторов (viewer в шаблоне).
    """
    pairs = list(viewer_pairs(request).order_by("code"))
    pair = _pair(last_pair_code(request), request)
    contracts = _contracts(pair)
    start, end = _range(request, contracts, pair)
    return render(request, "charts/home.html", {
        "pairs": pairs,
        "pair": pair,
        "contracts": contracts,
        "start": start,
        "end": end,
        "points": [],
        "pnl": [],
        "funding": [],
        "funding_scale": _funding_scale(pair),
        "funding_kind": "rate" if pair is not None and pair.foreign_source == "EWMA14" else "ruble",
        "levels": _levels(pair),
        "count": 0,
        "title": _title(pair),
        "subtitle": _subtitle(pair),
        "viewer": is_viewer(request),
        "group_title": TITLES.get(group_of(request), ""),
    })


def _title(pair):
    if pair is None:
        return ""
    if pair.foreign_source == "TRI" or pair.calendar or pair.zero_fair:
        return pair.title
    return f"{pair.future_root} − {pair.perp_code}"


def _subtitle(pair):
    if pair is None:
        return ""
    if pair.foreign_source == "TRI":
        return f"руб/грамм, {_rate_label(pair)}"
    if pair.calendar:
        return f"{_rate_label(pair)}, {pair.quote}"
    if pair.nymex:
        return "месячные, только общие часы бирж, справедливый 0, $/барр."
    if pair.cross:
        from market.cross import CROSS
        return f"{CROSS[pair.code]['note']}, третья нога CME, справедливый 0"
    if pair.spotfx:
        from market.spotfx import SPOTFX, tickers
        spec = SPOTFX[pair.code]
        return f"{spec['note']}, спот {' × '.join(tickers(pair.code))}, справедливый 0"
    if pair.cocoa:
        return "пункты Si: курс в какао (руб/кг ÷ $/т) против Si; ICE — CC@IFUS, последняя цена, склейка после 1-го рабочего дня месяца CC, справедливый 0"
    if pair.listed:
        return "календарь биржи одним инструментом, $/MMBtu, уровни в $/MMBtu"
    if pair.ngnymex:
        second = "следующие контракты обеих ног, " if pair.base else ""
        return f"месячные, {second}NYMEX месяцем позже, только общие часы бирж, справедливый 0, $/MMBtu"
    if pair.crypto:
        return f"месячный {pair.future_root} − вечный {pair.perp_code}, справедливый 0, фандинг вечного, $"
    rate = "только RUONIA" if pair.foreign_source == "NONE" else _rate_label(pair)
    return f"Спот {pair.spot_code}, ставка {rate}, {pair.quote}"


def watchlist_json(request):
    """Последний бар каждой активной пары и изменение spread_rate за сутки."""
    from datetime import timedelta
    basis = _settings(request)["basis"]
    rows = []
    # Ждущие алерты пар — точка в списке. Только отделу трейдинга: у «Просмотра» алертов нет.
    alerts = {}
    if group_of(request) == ANALYST:
        from charts.models import Alert
        alerts = dict(Alert.objects.filter(status=Alert.ACTIVE).values_list("pair__code").annotate(n=Count("id")))
    for pair in viewer_pairs(request).order_by("code"):
        bars = SpreadBar.objects.filter(pair=pair).select_related("contract").order_by("-ts")
        last = bars.first()
        labels = _labels(pair, _contracts(pair)) if last is not None and (pair.base or pair.nymex) else {}
        # second — пары на вторых кварталах: календари и треугольники с base.
        item = {
            "code": pair.code, "title": _title(pair), "name": pair.title, "venue": pair.venue,
            "group": "second" if pair.base else "front",
            "alerts": alerts.get(pair.code, 0),
        }
        if last is not None:
            raw, rate = priced(last, basis)
            before = bars.filter(ts__lte=last.ts - timedelta(days=1)).first()
            old_rate = None if before is None else priced(before, basis)[1]
            item.update({
                "t": last.ts.isoformat(),
                "contract": labels.get(last.contract.code, last.contract.code),
                "raw": raw,
                "rate": rate,
                "days": last.days_left,
                "change": None if rate is None or old_rate is None else rate - old_rate,
            })
        rows.append(item)
    return JsonResponse({"basis": basis, "pairs": rows})


def _rate_label(pair):
    if pair is None:
        return ""
    if pair.foreign_source == "TRI":
        seconds = " на секондах" if pair.base else ""
        if pair.tri_code == "TRIGL":
            return f"треугольник{seconds}, ноги чистятся отдельно"
        if pair.code in ("TRIGDS", "TRISVS"):
            spot = "GLDRUB_TOM" if pair.code == "TRIGDS" else "SLVRUB_TOM"
            return f"треугольник на споте {spot}, RUONIA + ставка ФРС, без фандинга"
        return f"треугольник{seconds}, RUONIA и фандинг вечного"
    if pair.calendar:
        base = Pair.objects.filter(code=pair.base).first()
        if base is None or base.foreign_source == "TRI":
            return "секонд − фронт, ставка ФРС"
        foreign = "" if base.foreign_source == "NONE" else f" − {base.foreign_source}"
        return f"секонд − фронт, RUONIA{foreign}"
    if pair.foreign_source == "EWMA14":
        return "EWMA14 фандинга"
    if pair.nymex:
        return "BR MOEX − BZ NYMEX"
    if pair.cross or pair.listed or pair.ngnymex or pair.spotfx or pair.cocoa:
        return pair.title
    if pair.crypto:
        return "справедливый 0"
    return pair.foreign_source


def _spread_etag(request):
    """Версия ответа: пара, настройки из запроса, бары пары и фандинг.

    Пересчёт хвоста удаляет и заново вставляет бары, поэтому любое
    изменение ряда двигает число или последний id.
    """
    from rates.models import FundingDay
    pair = _pair(request.GET.get("pair", ""), request)
    if pair is None:
        return None
    bars = frames.bar_model(frames.frame_of(request)).objects.filter(pair=pair).aggregate(n=Count("id"), last=Max("id"))
    funding = FundingDay.objects.aggregate(n=Count("id"), last=Max("date"))
    key = "|".join(str(item) for item in (
        pair.code, request.GET.urlencode(), bars["n"], bars["last"], funding["n"], funding["last"],
        int(time.time() // ETAG_TTL), is_viewer(request), published_version(pair),
    ))
    request.spread_version = hashlib.md5(key.encode()).hexdigest()
    return request.spread_version


# Готовые ответы /api/spread/: страница опрашивает раз в 5 с, а run_live двигает бары
# почти каждый опрос. Без кэша каждый опрос читал всю историю пары и гонял стратегию
# по всем барам. Теперь те же настройки пересчитываются не чаще SPREAD_MIN_AGE секунд,
# между пересчётами браузер получает 304. Кэш — байты JSON, лимит по объёму на процесс.
SPREAD_MIN_AGE = getattr(settings, "SPREAD_MIN_AGE", 30)
SPREAD_CACHE_BYTES = 32 * 1024 * 1024
_spread_cache = OrderedDict()
_spread_lock = threading.Lock()


def spread_json(request):
    code = request.GET.get("pair", "")
    pair = _pair(code, request)
    if code and (pair is None or pair.code != code):
        # Не подменять молча первой парой: пользователь увидел бы чужой спред.
        return JsonResponse({"error": f"пары {code} нет среди доступных"}, status=404)
    version = _spread_etag(request) or ""
    key = ("" if pair is None else pair.code, request.GET.urlencode(), is_viewer(request))
    now = time.monotonic()
    with _spread_lock:
        entry = _spread_cache.get(key)
        if entry is not None:
            _spread_cache.move_to_end(key)
    if entry is None or (entry[0] != version and now - entry[1] >= SPREAD_MIN_AGE):
        data = json.dumps(_spread_body(request, pair, version), cls=DjangoJSONEncoder,
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        entry = (version, now, data)
        with _spread_lock:
            _spread_cache[key] = entry
            _spread_cache.move_to_end(key)
            while len(_spread_cache) > 1 and sum(len(item[2]) for item in _spread_cache.values()) > SPREAD_CACHE_BYTES:
                _spread_cache.popitem(last=False)
    etag = f'"{entry[0]}"'
    if etag in request.headers.get("If-None-Match", ""):
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(entry[2], content_type="application/json")
    response["ETag"] = etag
    # Браузер переспрашивает с If-None-Match и без изменений получает 304.
    response["Cache-Control"] = "no-cache"
    return response


def _spread_body(request, pair, version):
    contracts = _contracts(pair)
    start, end = _range(request, contracts, pair)
    options = _settings(request)
    frame = frames.frame_of(request)
    window = _window(contracts, start, end)
    if frame in frames.SHORT and len(window) > frames.MAX_SHORT:
        # 5м и 15м — не больше трёх контрактов: и на графике, и в стратегии.
        window = frames.short_window(window)
        start = window[0]
    rows = points = None
    if pair is not None:
        base = frames.base(frame)
        # 5м/15м — только бары окна; 1ч/4ч — вся история (стратегия идёт по ней, как раньше).
        earlier = frames.second_rows(pair, window[0], base) if len(window) == 1 else []
        base_rows = frames.rows(pair, base, window if earlier or frame in frames.SHORT else None)
        if earlier:
            # Для стратегии и агрегации нужен один и тот же ряд без параллельного фронта.
            by_time = {row.ts: row for row in earlier}
            by_time.update((row.ts, row) for row in base_rows)
            base_rows = [by_time[ts] for ts in sorted(by_time)]
        points = _points(pair, start, end, options["basis"], base_rows, frames.candle_model(frame))
        rows = base_rows
        if frame != base:
            rows = frames.aggregate_rows(base_rows, frames.MINUTES[frame])
            allowed = set(window)
            points = frames.aggregate_points(points, [row for row in rows if row.contract__code in allowed],
                                             frames.MINUTES[frame], options["basis"])
    points = points or []
    pnl, trades, opened = [], 0, None
    # strategy=off — стратегию считает браузер (канал) или она выключена. У зрителя её нет вовсе.
    if pair is not None and request.GET.get("strategy") != "off" and not is_viewer(request):
        pnl, trades, opened = _strategy(pair, request, window, rows, frame)
    return {
        "version": version,
        "pair": "" if pair is None else pair.code,
        "title": _title(pair),
        "subtitle": _subtitle(pair),
        "venue": "" if pair is None else pair.venue,
        "spot": "" if pair is None else pair.spot_code,
        "rate": _rate_label(pair),
        "quote": "" if pair is None else pair.quote,
        "root": "" if pair is None else pair.future_root,
        "contracts": contracts,
        "labels": _labels(pair, contracts),
        "from": start,
        "to": end,
        "tf": frames.frame_of(request),
        "basis": options["basis"],
        "count": len(points),
        "points": points,
        "funding": _funding(pair),
        "funding_scale": _funding_scale(pair),
        "funding_kind": "rate" if pair is not None and pair.foreign_source == "EWMA14" else "ruble",
        "pnl": pnl,
        "trades": trades,
        "position": opened,
        "levels": _levels(pair, None if pair is None else _user_levels(request, pair)),
        "pair_levels": _levels(pair),
        "notional": None if pair is None else notional_of(pair),
        "published": None if pair is None else published_version(pair),
        "strategy_funding": _strategy_funding(pair),
    }


def _strategy_funding(pair):
    """Фандинг в том виде, в каком его берёт движок: для стратегии канала в браузере.

    daily — [дата, деньги на контракт за день], interval — [время, ставка за 8 ч].
    """
    if pair is None:
        return {"mode": "daily", "rows": []}
    from strategy.runner import funding_of
    rows, mode = funding_of(pair)
    return {"mode": mode, "rows": [[stamp.isoformat(), value] for stamp, value in rows]}


def published_version(pair):
    """Версия опубликованных каналов пары: меняется при публикации и снятии."""
    rows = PublishedChannel.objects.filter(pair=pair).aggregate(n=Count("id"), last=Max("published_at"))
    return f"{rows['n']}-{rows['last'].timestamp() if rows['last'] else 0}"


def _channel_json(item):
    return {
        "id": item.drawing_id, "data": item.data, "lines": item.lines, "frame": item.frame,
        "published_at": item.published_at.isoformat(),
    }


@require_http_methods(["GET", "POST", "DELETE"])
def published_json(request):
    """Каналы для зрителей.

    GET ?pair= — опубликованные каналы пары (обеим группам).
    POST {pair, drawing, lines} — опубликовать или обновить рисунок (аналитики).
    DELETE {pair, id} — снять с публикации (аналитики).
    """
    if request.method == "GET":
        pair = _pair(request.GET.get("pair", ""), request)
        if pair is None or pair.code != request.GET.get("pair", ""):
            return JsonResponse({"error": "нет такой пары"}, status=404)
        # Каналы видны на всех таймфреймах; frame — где нарисован (по нему оповещения).
        items = PublishedChannel.objects.filter(pair=pair).order_by("published_at")
        return JsonResponse({"pair": pair.code, "version": published_version(pair), "channels": [_channel_json(item) for item in items]})
    if group_of(request) != ANALYST:
        return JsonResponse({"error": "публикует только отдел трейдинга"}, status=403)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "нужен JSON"}, status=400)
    pair = Pair.objects.filter(active=True, code=body.get("pair", "")).first()
    if pair is None:
        return JsonResponse({"error": "нет такой пары"}, status=404)
    if request.method == "DELETE":
        removed, _ = PublishedChannel.objects.filter(pair=pair, drawing_id=str(body.get("id", ""))).delete()
        return JsonResponse({"removed": removed, "version": published_version(pair)})
    drawing = body.get("drawing") or {}
    points = drawing.get("points") or []
    if drawing.get("kind") != "parallel-channel" or len(points) < 3 or not drawing.get("id"):
        return JsonResponse({"error": "публикуются только параллельные каналы"}, status=400)
    if not all(isinstance(point, dict) and isinstance(point.get("time"), (int, float)) and isinstance(point.get("price"), (int, float)) for point in points[:3]):
        return JsonResponse({"error": "у канала нет точек время/цена"}, status=400)
    lines = "raw" if body.get("lines") == "raw" else "rate"
    frame = body.get("tf") if body.get("tf") in frames.MINUTES else "H1"
    item, _created = PublishedChannel.objects.update_or_create(
        pair=pair, drawing_id=str(drawing["id"])[:64],
        # Переопубликовали — оповещения начинают с чистого листа.
        defaults={"data": drawing, "lines": lines, "frame": frame, "zone": "", "event": "", "event_at": None},
    )
    return JsonResponse({"channel": _channel_json(item), "version": published_version(pair)})


def _alert_json(item):
    return {
        "id": item.drawing_id, "pair": item.pair.code, "pair_title": item.pair.title, "kind": item.kind,
        "data": item.data, "lines": item.lines, "frame": item.frame, "status": item.status, "target": item.target,
        "repeat": item.repeat, "pause_minutes": item.pause_minutes,
        "created_at": item.created_at.isoformat(), "updated_at": item.updated_at.isoformat(),
        "fired_at": item.fired_at.isoformat() if item.fired_at else None,
        "fired_value": item.fired_value, "fired_text": item.fired_text,
    }


@require_http_methods(["GET", "POST", "PATCH", "DELETE"])
def alerts_json(request):
    """Личные алерты отдела трейдинга (charts/user_alerts.py). Зрителям — 403.

    GET [?pair=] — алерты (все пары или одной); ?fired_after=ISO — только сработавшие позже.
    POST {pair, drawing, lines, tf} — создать алерт из рисунка или обновить его точки;
    POST {pair, level: {share}, lines} — уровень в % спота (share — доля со знаком: 0.0015 = 0.15 %).
    PATCH {pair, id} — включить сработавший заново; {pair, id, lines} — сменить ряд (raw / rate);
    {pair, id, target} — на что срабатывает канал; {pair, id, paused} — выключить / включить;
    {pair, id, repeat, pause_minutes} — повторять (канал, трендовая линия, луч);
    {pair, id, share} — новый уровень в % спота.
    DELETE {pair, id} — удалить алерт вместе с рисунком.
    """
    from charts.models import Alert
    from charts.user_alerts import KINDS
    if group_of(request) != ANALYST:
        return JsonResponse({"error": "алерты — только у отдела трейдинга"}, status=403)
    if request.method == "GET":
        items = Alert.objects.select_related("pair").filter(pair__active=True)
        if request.GET.get("pair"):
            items = items.filter(pair__code=request.GET["pair"])
        after = request.GET.get("fired_after")
        if after:
            from django.utils.dateparse import parse_datetime
            moment = parse_datetime(after)
            if moment is None:
                return JsonResponse({"error": "fired_after — время ISO"}, status=400)
            items = items.filter(status=Alert.FIRED, fired_at__gt=moment)
        return JsonResponse({"alerts": [_alert_json(item) for item in items], "now": timezone.now().isoformat()})
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "нужен JSON"}, status=400)
    pair = Pair.objects.filter(active=True, code=body.get("pair", "")).first()
    if pair is None:
        return JsonResponse({"error": "нет такой пары"}, status=404)
    if request.method == "DELETE":
        removed, _ = Alert.objects.filter(pair=pair, drawing_id=str(body.get("id", ""))).delete()
        return JsonResponse({"removed": removed})
    if request.method == "PATCH":
        item = Alert.objects.filter(pair=pair, drawing_id=str(body.get("id", ""))).first()
        if item is None:
            return JsonResponse({"error": "нет такого алерта"}, status=404)
        if "lines" in body:
            # Другой ряд — другая сторона: первая проверка заново только запомнит её.
            Alert.objects.filter(pk=item.pk).update(lines="raw" if body["lines"] == "raw" else "rate", side="")
        elif "target" in body:
            if body["target"] not in (Alert.EDGES, Alert.MIDDLE, Alert.BOTH):
                return JsonResponse({"error": "target — edges, middle или both"}, status=400)
            Alert.objects.filter(pk=item.pk).update(target=body["target"])
        elif "repeat" in body:
            from charts.user_alerts import REPEATABLE
            if item.kind not in REPEATABLE:
                return JsonResponse({"error": "повторяются только канал, трендовая линия и луч"}, status=400)
            pause = body.get("pause_minutes", item.pause_minutes)
            if not isinstance(pause, int) or not 1 <= pause <= 24 * 60:
                return JsonResponse({"error": "pause_minutes — от 1 до 1440"}, status=400)
            # Включили повтор у сработавшего — он снова ждёт.
            fields = {"repeat": bool(body["repeat"]), "pause_minutes": pause}
            if body["repeat"] and item.status == Alert.FIRED:
                fields.update(status=Alert.ACTIVE, side="")
            Alert.objects.filter(pk=item.pk).update(**fields)
        elif "share" in body:
            share = body["share"]
            if item.kind != "level-pct" or not isinstance(share, (int, float)) or not -1 < share < 1:
                return JsonResponse({"error": "share — доля спота со знаком, у уровня в %"}, status=400)
            Alert.objects.filter(pk=item.pk).update(data={**item.data, "share": share}, side="")
        elif "paused" in body:
            # Выключить — не проверять, но не удалять; включить — с чистого листа, сторона заново.
            if body["paused"]:
                Alert.objects.filter(pk=item.pk).exclude(status=Alert.FIRED).update(status=Alert.PAUSED)
            else:
                Alert.objects.filter(pk=item.pk).update(status=Alert.ACTIVE, side="", fired_at=None, fired_value=None, fired_text="")
        else:
            Alert.objects.filter(pk=item.pk).update(status=Alert.ACTIVE, side="", fired_at=None, fired_value=None, fired_text="")
        item.refresh_from_db()
        return JsonResponse({"alert": _alert_json(item)})
    level = body.get("level")
    if isinstance(level, dict):
        share = level.get("share")
        if not isinstance(share, (int, float)) or not -1 < share < 1:
            return JsonResponse({"error": "share — доля спота со знаком"}, status=400)
        import uuid
        drawing_id = "lvl-" + uuid.uuid4().hex[:12]
        item = Alert.objects.create(
            pair=pair, drawing_id=drawing_id, kind="level-pct", lines="raw" if body.get("lines") == "raw" else "rate",
            data={"id": drawing_id, "kind": "level-pct", "share": share},
        )
        return JsonResponse({"alert": _alert_json(item)})
    drawing = body.get("drawing") or {}
    points = drawing.get("points") or []
    if drawing.get("kind") not in KINDS or drawing.get("kind") == "level-pct" or not drawing.get("id") or not points:
        return JsonResponse({"error": "алерт — канал, трендовая или горизонтальная линия, луч или прямоугольник"}, status=400)
    if not all(isinstance(point, dict) and isinstance(point.get("price"), (int, float)) for point in points):
        return JsonResponse({"error": "у рисунка нет точек время/цена"}, status=400)
    drawing_id = str(drawing["id"])[:64]
    item = Alert.objects.filter(pair=pair, drawing_id=drawing_id).first()
    lines = "raw" if body.get("lines") == "raw" else "rate"
    frame = body.get("tf") if body.get("tf") in frames.MINUTES else "H1"
    if item is None:
        item = Alert.objects.create(pair=pair, drawing_id=drawing_id, kind=drawing["kind"], data=drawing, lines=lines, frame=frame)
    else:
        moved = (item.data or {}).get("points") != points
        fields = {"data": drawing}
        if moved:
            # Рисунок сдвинули — сторона считается заново: первая проверка только запомнит её.
            fields["side"] = ""
        Alert.objects.filter(pk=item.pk).update(**fields)
        item.refresh_from_db()
    return JsonResponse({"alert": _alert_json(item)})


def lots_json(request):
    """Соотношение лотов ног пары для сделки (charts/lots.py). Только отделу трейдинга."""
    if group_of(request) != ANALYST:
        return JsonResponse({"error": "только у отдела трейдинга"}, status=403)
    pair = Pair.objects.filter(active=True, code=request.GET.get("pair", "")).first()
    if pair is None:
        return JsonResponse({"error": "нет такой пары"}, status=404)
    from charts.lots import table
    try:
        found = table(pair)
    except Exception as exc:
        found = {"legs": [], "note": f"Мосбиржа не ответила: {type(exc).__name__}"}
    return JsonResponse({"pair": pair.code, **found})


def funding_json(request):
    """Фандинг вечного пары: ожидаемый на сегодня (ISS), последний день и средние (rates/expected.py)."""
    if group_of(request) != ANALYST:
        return JsonResponse({"error": "только у отдела трейдинга"}, status=403)
    pair = Pair.objects.filter(active=True, code=request.GET.get("pair", "")).first()
    if pair is None:
        return JsonResponse({"error": "нет такой пары"}, status=404)
    from rates.expected import panel
    return JsonResponse({"pair": pair.code, **panel(pair)})
