"""Чисті правила сповіщень і календаря: коли слати, як назвати, що показати.

Вільний від залежностей HA навмисно, як і models.py та actions.py: саме
тут жили дві вади, які без тестів прожили довго, — місячне нагадування,
що стріляло щодня, і календар, що губив подію дня на межі вікна.
"""

from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import MonthPlan, PaymentRow

# SENT_KEEP_DAYS — скільки днів журнал надісланого памʼятає ключ. Ключ
# несе свій ПЕРІОД (день, місяць, дату погашення), тож «ключ уже є» і
# означає «у цьому періоді вже надіслано». Тридцять пʼять — щоб місячний
# ключ пережив увесь свій місяць навіть надісланим першого числа.
SENT_KEEP_DAYS = 35


def prune_sent(sent: dict[str, str], today: date) -> dict[str, str]:
    """Журнал без записів, старших за SENT_KEEP_DAYS."""
    cutoff = (today - timedelta(days=SENT_KEEP_DAYS)).isoformat()
    return {k: v for k, v in sent.items() if v >= cutoff}


def payment_key(prefix: str, isin: str, pay_type: str, pay_date: str) -> str:
    """Ключ дедупу виплати: з ТИПОМ.

    Рядок на папір і день один: купон, що прийшов разом із погашенням, уже
    всередині нього (models._arrivals), тож двох повідомлень тип тут не
    розрізняє. Він лишився, бо ключі живуть у журналі надісланого: із тим
    самим форматом оновлення посеред дня виплати не шле її вдруге.
    """
    return f"{prefix}:{isin}:{pay_type}:{pay_date}"


PAY_KIND = {"coupon": "Купон", "redemption": "Погашення", "early": "Дострокове погашення"}


def event_title(row: PaymentRow) -> str:
    """Заголовок події календаря: що, скільки й за чим прийде.

    Назва стоїть тут, а не лише в описі: у вигляді місяця видно самий
    заголовок, і дві виплати одного дня без назви були б однаковими.
    """
    return f"{PAY_KIND.get(row.type, row.type)} {row.sum_text()} · {row.title()}"


def card_due_stage(days: int) -> str | None:
    """Рубіж розрахункової дати картки, або None, коли мовчати.

    Чотири рубежі до дати й один після: відʼємне число днів означає, що дата
    минула, а платежу не записано. Цей один на всю дату, а не на кожен день:
    щоденне нагадування привчає не читати жодного.
    """
    if days < 0:
        return "overdue"
    return str(days) if days in (7, 3, 1, 0) else None


def month_plan_lag(plan: MonthPlan | None, threshold: int, today: date) -> str | None:
    """Що сказати про відставання від плану місяця, або None, коли мовчати.

    Міряється планом, а не month_progress_pct: той ділить внесене на всю
    суму, потрібну щомісяця для мети, а план доходу буває набагато меншим за
    неї. Людина, яка внесла все, що збиралась, діставала б докір щомісяця.
    Без плану (або коли він цього місяця нічого не обіцяв) відставати нема
    від чого.

    Лише в останні дні: доти гроші місяця могли ще не прийти. З порогом
    звіряється те саме округлене число, що стоїть у тексті й на плитці
    застосунку, — інакше при порозі 80 прийшло б «внесено 80%».
    """
    if plan is None or plan.plan_uah <= 0:
        return None
    days_left = monthrange(today.year, today.month)[1] - today.day
    pct = int(max(0.0, plan.covered_pct) + 0.5)
    if days_left > 5 or pct >= threshold:
        return None
    when = f"Маєш ще {days_left} дн." if days_left else "Сьогодні останній день"
    return f"Внесено {pct}% плану місяця. {when}, щоб закинути решту."


def prefix_matches_portfolio(prefix: str, portfolio: str) -> bool:
    """Чи дивиться MQTT-префікс на той самий портфель, що й slug для REST.

    Сервіс публікує сателіт під «<prefix>/<slug>» (oddinvestd, main.go), а
    дії шле за X-Portfolio: slug. Запис, де вони розійшлись, показував би
    сенсори одного портфеля, а «Отримано» й «Оновити» відправляв би в
    інший. Порожній slug тут не перевіряється: головний префікс законно
    буває з «/» усередині, і відрізнити його від сателіта нема за чим.
    """
    if not portfolio:
        return True
    return prefix.endswith("/" + portfolio)


def day_overlaps(day: date, start: datetime, end: datetime) -> bool:
    """Чи перетинає вікно [start, end) цілодобову подію дня day.

    start і end — у ЛОКАЛЬНОМУ поясі (dt_util.as_local): подія дня — це
    доба за місцевим годинником. Доти вікно різалось .date() від часу в
    UTC, і вікно, що закінчується в середині дня, відкидало подію цього ж
    дня, а вікно близько опівночі зсувалось на добу.
    """
    tz = start.tzinfo
    lo = datetime(day.year, day.month, day.day, tzinfo=tz)
    hi = lo + timedelta(days=1)
    return lo < end and hi > start
