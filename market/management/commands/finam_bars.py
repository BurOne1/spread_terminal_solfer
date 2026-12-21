"""Сколько баров Finam отдаёт по символам: часовые и 5-минутные за последние дни.

Проверка, живой ли инструмент, до того как заводить его в пару.

python manage.py finam_bars CJZ26@XNYM CJH27@XNYM CCG7@RTSX
python manage.py finam_bars CJH27@XNYM --days 60
"""

from datetime import datetime, timedelta, timezone

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from market.finam import FinamClient, FinamError

FRAMES = ("TIME_FRAME_H1", "TIME_FRAME_M5")
# Finam отдаёт не больше ~30 дней за запрос: дальше — окнами.
WINDOW = timedelta(days=28)


class Command(BaseCommand):
    help = "Число часовых и 5-минутных баров Finam по символам за последние дни."

    def add_arguments(self, parser):
        parser.add_argument("symbols", nargs="+", help="символы Finam: CJH27@XNYM CCG7@RTSX")
        parser.add_argument("--days", type=int, default=28, help="за сколько дней, по умолчанию 28")

    def handle(self, *args, **options):
        if not settings.FINAM_API_SECRET:
            raise CommandError("нет FINAM_API_SECRET в .env")
        now = datetime.now(timezone.utc)
        start = now - timedelta(days=options["days"])
        with FinamClient(settings.FINAM_API_SECRET, settings.FINAM_BASE_URL) as client:
            for symbol in options["symbols"]:
                for frame in FRAMES:
                    bars, error = [], ""
                    cursor = start
                    while cursor < now and not error:
                        end = min(cursor + WINDOW, now)
                        try:
                            bars += client.bars(symbol, cursor, end, frame)
                        except FinamError as exc:
                            error = str(exc)[:150]
                        cursor = end
                    name = "1ч" if frame.endswith("H1") else "5м"
                    if error and not bars:
                        self.stdout.write(f"{symbol:14} {name}: ошибка — {error}")
                        continue
                    if not bars:
                        self.stdout.write(f"{symbol:14} {name}: пусто")
                        continue
                    days = len({bar["ts"].date() for bar in bars})
                    last = max(bar["ts"] for bar in bars)
                    self.stdout.write(
                        f"{symbol:14} {name}: {len(bars):5} баров, дней с барами {days:2}, "
                        f"первая {min(bar['ts'] for bar in bars):%d.%m %H:%M}, последняя {last:%d.%m %H:%M} UTC"
                    )
