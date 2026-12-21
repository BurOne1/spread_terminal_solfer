"""5-минутные свечи из Finam по актуальным ногам: фронт, секонд, вечный, спот каждой пары.

Первый запуск — вся история инструмента (Finam хранит её на всю жизнь контракта),
окнами по 28 дней. Повторный — только с последней свечи (минус час: её перепишет бар биржи).
--full — заново всю глубину. Bybit (BTC) сюда не входит.

python manage.py sync_m5
python manage.py sync_m5 --pair USD
python manage.py sync_m5 --full
python manage.py sync_m5 --days 90   (только последние 90 дней)
python manage.py sync_m5 --pair CCSI --past 400   (и истёкшие контракты пары за 400 дней — только их окна)
"""

from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from market.finam import FinamClient
from market.minutes import current_instruments, last_minute, leg_start, load_history
from market.models import Instrument, Pair

# Истёкший контракт: его окно плюс столько до открытия (на пересчёт хвоста) и после склейки.
PAST_BEFORE = timedelta(days=7)
PAST_AFTER = timedelta(days=1)


class Command(BaseCommand):
    help = "Загружает 5-минутные свечи из Finam по фронтам, секондам, вечным и спотам активных пар."

    def add_arguments(self, parser):
        parser.add_argument("--pair", default="", help="код пары, пусто — все активные")
        parser.add_argument("--full", action="store_true", help="заново всю историю, а не с последней свечи")
        parser.add_argument("--dry-run", action="store_true", help="только показать список инструментов")
        parser.add_argument("--past", type=int, default=0,
                            help="ещё истёкшие контракты пары со склейкой за последние N дней — только их окна "
                                 "(сначала ensure_contracts, чтобы окна были заведены)")
        parser.add_argument("--days", type=int, default=0,
                            help="не глубже N дней назад (на ВМ: например 90); 0 — вся история актуальных контрактов")

    def handle(self, *args, **options):
        now = datetime.now(timezone.utc)
        rows = [(item, pair, None) for item, pair in current_instruments(now, options["pair"])]
        if options["past"]:
            rows = self.past(now, options["pair"], options["past"]) + rows
        if not rows:
            raise CommandError("нет инструментов: проверьте --pair и что у пар заведены контракты")
        self.stdout.write(f"инструментов: {len(rows)}")
        if options["dry_run"]:
            for instrument, pair, end in rows:
                mark = f" — истёк, окно {instrument.listed_at:%Y-%m-%d} → {instrument.roll_at:%Y-%m-%d}" if end else ""
                self.stdout.write(f"  {pair.code:8} {instrument.code:14} {instrument.finam_symbol}{mark}")
            return
        if not settings.FINAM_API_SECRET:
            raise CommandError("нет FINAM_API_SECRET в .env")
        total = 0
        with FinamClient(settings.FINAM_API_SECRET, settings.FINAM_BASE_URL) as client:
            for instrument, pair, end in rows:
                last = None if options["full"] else last_minute(instrument)
                if end is not None:
                    # Истёкший: только его окно. Грузится назад от конца окна, а не от сегодня —
                    # иначе пустые окна после экспирации остановили бы загрузку раньше данных.
                    start = (instrument.listed_at or instrument.roll_at - timedelta(days=120)) - PAST_BEFORE
                elif last is not None:
                    start = last - timedelta(hours=1)
                elif instrument.kind in ("future", "foreign"):
                    # Квартал или месяц: от начала его торгов, Finam сам скажет, где история кончается.
                    start = (instrument.listed_at or now) - timedelta(days=400)
                else:
                    start = leg_start(pair, now)
                if options["days"]:
                    start = max(start, now - timedelta(days=options["days"]))
                count = load_history(client, instrument, start, end or now, self.stdout.write)
                total += count
                self.stdout.write(f"  {pair.code:8} {instrument.code:14} {count:>7} свечей с {start:%Y-%m-%d}")
        self.stdout.write(f"итого {total} свечей 5 мин")
        if options["past"]:
            self.stdout.write("Дальше: python manage.py hours_from_m5 --days N --pair … (часы из 5-минуток), потом build_spread")

    def past(self, now, pair_code, days):
        """Истёкшие контракты пары (или всех) со склейкой за последние days дней: [(инструмент, пара, конец)]."""
        pairs = Pair.objects.filter(active=True).exclude(venue="bybit")
        if pair_code:
            pairs = pairs.filter(code=pair_code)
        out = []
        for pair in pairs:
            expired = (Instrument.objects.filter(pair=pair, kind__in=(Instrument.Kind.FUTURE, Instrument.Kind.FOREIGN),
                                                 roll_at__lte=now, roll_at__gt=now - timedelta(days=days))
                       .exclude(finam_symbol="").order_by("roll_at"))
            out += [(item, pair, min(now, item.roll_at + PAST_AFTER)) for item in expired]
        return out
