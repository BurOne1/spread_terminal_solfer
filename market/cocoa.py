"""Какао Мосбиржи против ICE: CC MOEX × 1 000 000 / CC@IFUS − Si, в пунктах Si.

CC Мосбиржи — рубли за 1 кг (лот 10 кг), CC@IFUS (ICE) — доллары за тонну. Отношение
× 1 000 000 — рубли за 1000 долларов, как у Si: спред — расхождение курса, заложенного
в какао, и Si.

Ноги:
- CC Мосбиржи — окно пары, сам контракт (инструмент пары, код CCG2027). Месяцы Мосбиржи —
  G, J, M, Q, X (февраль, апрель, июнь, август, ноябрь): на месяц раньше ICE (H, K, N, U, Z).
- CC@IFUS — непрерывный ряд Finam без месяцев (месячных CC ICE и NYMEX CJ у Finam нет).
  Виртуальная нога: в спред идёт последняя известная цена любой давности; в проверке ног
  алертов (возраст, «сегодня», стакан) её нет. Инструмент пары, вид FOREIGN, код CC.IFUS.
- Si — первый квартал пары USD, который истекает после склейки окна (вариант B):
  внутри окна Si не меняется, все ноги переходят разом.

Склейка окна — после первого рабочего дня месяца контракта Мосбиржи (CCX2026 — вечер 2.11.2026,
CCG2027 — вечер 1.02.2027). Так ряд CC@IFUS переходит на следующий ICE-месяц: по данным
ноября 2026 весь первый рабочий день он ещё старый, новый — со следующего утра (ROLL_HOUR).
Рабочий день — будни без праздников Мосбиржи (market.expiry.MOEX_HOLIDAYS). Контракт
Мосбиржи истёк раньше — склейка по его экспирации. Дату окна можно поправить в админке.

Стратегия: лот пары — 1 контракт Si (PnL в рублях на 1 Si), ICE — только пересчёт валюты.
Лотов CC на 1 Si — 100 000 / CC@IFUS (лот CC 10 кг); вкладка «Лоты» считает это сама.
"""

from datetime import date, datetime, timedelta, timezone

from market.models import Instrument

SOURCE = "ICECC"
CODE = "CCSI"
TITLE = "CC MOEX / CC ICE − Si"
ROOT = "CC"
MULT = 1_000_000
ICE_SYMBOL = "CC@IFUS"
ICE_CODE = "CC.IFUS"
MONTHS = "FGHJKMNQUVXZ"
# Месяцы контрактов CC Мосбиржи: февраль, апрель, июнь, август, ноябрь.
MOEX_MONTHS = (2, 4, 6, 8, 11)
# Склейка — в конце первого рабочего дня месяца контракта (23:00 UTC, после ICE и вечерней сессии
# ФОРТС): первый день ещё старое окно. Склеивать с утра первого дня — поставить 4 (04:00 UTC).
ROLL_HOUR = 23
# Экспирация Мосбиржи: торги прекращаются в 19:00 МСК.
MOEX_EXPIRY_HOUR = 16


def first_business_day(year, month):
    """Первый рабочий день месяца на Мосбирже: будни без MOEX_HOLIDAYS."""
    from market.expiry import MOEX_HOLIDAYS
    day = date(year, month, 1)
    while day.weekday() >= 5 or day in MOEX_HOLIDAYS:
        day += timedelta(days=1)
    return day


def roll_of(year, month):
    """Склейка окна контракта Мосбиржи (year, month): конец его первого рабочего дня."""
    day = first_business_day(year, month)
    return datetime(day.year, day.month, day.day, ROLL_HOUR, 0, tzinfo=timezone.utc)


def window_code(year, month):
    """Код окна — контракт Мосбиржи: CCG2027."""
    return f"{ROOT}{MONTHS[month - 1]}{year}"


def moex_symbol(code):
    """CCG2027 → CCG7@RTSX."""
    return f"{code[:-4]}{code[-1]}@RTSX"


def is_ice(symbol):
    return symbol == ICE_SYMBOL


def windows(start, end, expiries=None):
    """Окна, задевающие [start, end): код, символ Мосбиржи, начало и склейка.

    expiries — {символ Мосбиржи: дата экспирации} (Finam); склейка — раньшая из правила и её.
    """
    expiries = expiries or {}
    points = []
    for year in range(start.year - 1, end.year + 2):
        for month in MOEX_MONTHS:
            code = window_code(year, month)
            roll = roll_of(year, month)
            expiry = expiries.get(moex_symbol(code))
            if expiry is not None:
                roll = min(roll, datetime(expiry.year, expiry.month, expiry.day, MOEX_EXPIRY_HOUR, 0, tzinfo=timezone.utc))
            points.append((roll, code))
    points.sort()
    covered = []
    for (opened, _code), (roll, code) in zip(points, points[1:]):
        if opened < end and roll > start:
            covered.append({"code": code, "symbol": moex_symbol(code), "listed_at": opened, "roll_at": roll})
    return covered


def ice_leg(pair):
    """Нога CC@IFUS: у пары, вид FOREIGN, без окна — один непрерывный ряд."""
    leg, _created = Instrument.objects.update_or_create(
        code=ICE_CODE, defaults={"pair": pair, "kind": Instrument.Kind.FOREIGN, "finam_symbol": ICE_SYMBOL, "lot": 1},
    )
    return leg


def ensure(pair, start, end, client=None, update=False):
    """Окна (контракты CC Мосбиржи) и нога CC@IFUS в базе. client — Finam для дат экспирации Мосбиржи."""
    from market.expiry import finam_expiry
    expiries = {}
    if client is not None:
        for row in windows(start, end):
            found = finam_expiry(client, row["symbol"])
            if found:
                expiries[row["symbol"]] = found
    rows = windows(start, end, expiries)
    for row in rows:
        defaults = {
            "pair": pair, "kind": Instrument.Kind.FUTURE, "finam_symbol": row["symbol"], "lot": 1,
            "listed_at": row["listed_at"], "roll_at": row["roll_at"],
        }
        if update:
            Instrument.objects.update_or_create(code=row["code"], defaults=defaults)
        else:
            Instrument.objects.get_or_create(code=row["code"], defaults=defaults)
    ice_leg(pair)
    # Ноги CJ NYMEX (прежний вариант) у Finam не нашлись — если заводились, убрать.
    Instrument.objects.filter(pair=pair, code__startswith="CJ", finam_symbol__endswith="@XNYM").delete()
    return rows


def si_for(roll, usd_quarters):
    """Si для окна: первый квартал пары USD с экспирацией после склейки окна (вариант B)."""
    later = [row for row in usd_quarters if row["roll_at"] > roll]
    return min(later, key=lambda row: row["roll_at"]) if later else None


def front_symbols(pair, now, owner=None):
    """Символы текущего окна: CC Мосбиржи, CC@IFUS, Si (первый квартал после склейки окна)."""
    from market.live import quarter_symbols
    from market.models import Pair

    def current():
        return (Instrument.objects.filter(pair=pair, kind=Instrument.Kind.FUTURE, roll_at__gt=now)
                .order_by("roll_at").first())
    window = current()
    if window is None:
        ensure(pair, now - timedelta(days=1), now + timedelta(days=200))
        window = current()
    if window is None:
        return [ICE_SYMBOL]
    usd = (owner or (lambda code: Pair.objects.filter(code=code).first()))("USD")
    # Ближайшие кварталы Si заводятся по правилу, если их ещё нет; берётся первый после склейки окна.
    quarter_symbols(usd, now, 3)
    si = (Instrument.objects.filter(pair=usd, kind=Instrument.Kind.FUTURE, roll_at__gt=window.roll_at)
          .exclude(finam_symbol="").order_by("roll_at").first()) if usd is not None else None
    return [window.finam_symbol, ICE_SYMBOL] + ([si.finam_symbol] if si is not None else [])
