"""Правила сповіщень і календаря — без HA."""

import json
import pathlib
from datetime import date, datetime, timedelta, timezone

import pytest

from . import load_module

rules = load_module("rules")
models = load_module("models")
MonthPlan = models.MonthPlan
FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def test_month_key_sent_once_per_month():
    """Ключ із місяцем, надісланий першого числа, стоїть до кінця місяця:
    доти перевірка «надіслано сьогодні» пропускала його щодня."""
    sent = {"npf:2026-09": "2026-09-01"}
    kept = rules.prune_sent(sent, date(2026, 9, 30))
    assert "npf:2026-09" in kept
    assert "npf:2026-10" not in kept


def test_prune_forgets_old_keys():
    sent = {"coupon:UA1:coupon:2026-07-01": "2026-07-01", "npf:2026-09": "2026-09-01"}
    kept = rules.prune_sent(sent, date(2026, 9, 24))
    assert "coupon:UA1:coupon:2026-07-01" not in kept
    assert "npf:2026-09" in kept


def test_payment_key_format_is_stable():
    """Ключі лежать у журналі надісланого: інший формат після оновлення
    прислав би сьогоднішню виплату вдруге."""
    key = rules.payment_key("coupon", "UA1", "redemption", "2026-09-24")
    assert key == "coupon:UA1:redemption:2026-09-24"


def test_coupon_with_redemption_is_one_message_one_event_one_button():
    """Відсотки вкладу й тіло одного дня: сповіщення, подія й кнопка робляться
    по одній на рядок календаря, тож він мусить бути один і на всю суму."""
    day, isin = "2027-02-01", "deposit:2"
    row = {"date": day, "isin": isin, "currency": "UAH", "label": "вклад", "native_currency": "USD"}
    raw = json.loads((FIXTURES / "basic.json").read_text(encoding="utf-8"))
    raw["calendar"] += [
        row | {"type": "coupon", "amount": 82.31, "native_amount": 1.95},
        row | {"type": "redemption", "amount": 21105, "native_amount": 500},
    ]
    doc = models.StateDoc.from_payload(json.dumps(raw))

    today = [p for p in doc.calendar if p.date == day]
    assert [rules.event_title(p) for p in today] == ["Погашення 501,95\u00a0$ · вклад"]
    assert [rules.payment_key("coupon", p.isin, p.type, p.date) for p in today] == [
        "coupon:deposit:2:redemption:2027-02-01"
    ]
    # «Час вирішити, куди перекласти» — про ту саму суму.
    assert doc.redemptions_within(7, date(2027, 1, 30)) == tuple(today)


def test_event_title_names_the_payment():
    """Дві виплати одного дня в календарі відрізняються назвою."""

    def title(**kw):
        row = {"date": "2026-09-24", "type": "coupon", "currency": "USD"} | kw
        return rules.event_title(models.PaymentRow(**row))

    paper = title(isin="UA4000227748", amount=5, native_amount=200.5, native_currency="UAH")
    assert paper == "Купон 200,50\u00a0₴ · UA4000227748"
    deposit = title(isin="deposit:7", label="вклад", type="redemption", amount=500)
    assert deposit == "Погашення 500,00\u00a0$ · вклад"


KYIV = timezone(timedelta(hours=3))


def test_day_overlaps_window_ending_midday():
    """Вікно до полудня тієї ж доби подію дня бачить (доти — ні)."""
    start = datetime(2026, 9, 24, 0, 0, tzinfo=KYIV)
    end = datetime(2026, 9, 24, 12, 0, tzinfo=KYIV)
    assert rules.day_overlaps(date(2026, 9, 24), start, end)
    assert not rules.day_overlaps(date(2026, 9, 25), start, end)
    assert not rules.day_overlaps(date(2026, 9, 23), start, end)


def test_day_overlaps_in_local_time():
    """Вікно, задане в UTC близько опівночі, міряється місцевою добою."""
    start_utc = datetime(2026, 9, 23, 22, 0, tzinfo=timezone.utc)  # 01:00 24.09 у Києві
    end_utc = datetime(2026, 9, 24, 21, 0, tzinfo=timezone.utc)  # 00:00 25.09 у Києві
    start, end = start_utc.astimezone(KYIV), end_utc.astimezone(KYIV)
    assert rules.day_overlaps(date(2026, 9, 24), start, end)
    assert not rules.day_overlaps(date(2026, 9, 25), start, end)


def test_card_due_stage_does_not_go_silent_after_the_date():
    """Дата минула без платежу — теж рубіж, один на всю дату: доти список
    днів кінчався нулем, і про пропущений платіж не казав ніхто."""
    assert [rules.card_due_stage(d) for d in (8, 7, 3, 2, 1, 0)] == [None, "7", "3", None, "1", "0"]
    assert rules.card_due_stage(-1) == rules.card_due_stage(-40) == "overdue"


@pytest.mark.parametrize(
    "covered, silent",
    [(0, False), (79.4, False), (79.5, True), (80, True), (130, True)],
)
def test_month_plan_lag_threshold(covered, silent):
    """Поріг — проти плану місяця, і звіряється те число, що в тексті:
    79,5 показалось би як 80%, а це вже не менше за поріг."""
    lag = rules.month_plan_lag(MonthPlan(1000, covered), 80, date(2026, 9, 28))
    assert (lag is None) == silent


def test_month_plan_lag_threshold_is_the_option():
    """Поріг задає людина: ті самі 62% при 50 — ще не привід, при 80 — уже."""
    plan, day = MonthPlan(1000, 62), date(2026, 9, 28)
    assert rules.month_plan_lag(plan, 50, day) is None
    assert rules.month_plan_lag(plan, 80, day) is not None


def test_month_plan_lag_silent_without_plan():
    """Плану немає або він цього місяця нічого не обіцяв — відставати нема
    від чого, хай би яким малим був відсоток до мети."""
    day = date(2026, 9, 28)
    assert rules.month_plan_lag(None, 80, day) is None
    assert rules.month_plan_lag(MonthPlan(0, 0), 80, day) is None
    assert rules.month_plan_lag(MonthPlan(-500, 0), 80, day) is None


@pytest.mark.parametrize("month, last", [(2, 28), (9, 30), (12, 31)])
def test_month_plan_lag_only_at_month_end(month, last):
    """Останні дні рахуються від справжнього кінця місяця, а не від 30-го."""
    plan = MonthPlan(1000, 10)
    assert rules.month_plan_lag(plan, 80, date(2026, month, last - 6)) is None
    assert "ще 5 дн." in rules.month_plan_lag(plan, 80, date(2026, month, last - 5))
    assert "останній день" in rules.month_plan_lag(plan, 80, date(2026, month, last))


def test_month_plan_lag_text():
    plan = MonthPlan(1000, 61.6)
    assert rules.month_plan_lag(plan, 80, date(2026, 9, 25)) == (
        "Внесено 62% плану місяця. Маєш ще 5 дн., щоб закинути решту."
    )
    assert rules.month_plan_lag(plan, 80, date(2026, 9, 30)) == (
        "Внесено 62% плану місяця. Сьогодні останній день, щоб закинути решту."
    )
    # Забрано більше, ніж внесено: «внесено −15%» не каже нічого.
    assert rules.month_plan_lag(MonthPlan(1000, -15), 80, date(2026, 9, 30)).startswith(
        "Внесено 0% плану місяця."
    )


def test_prefix_matches_portfolio():
    """Сенсори й дії — про той самий портфель."""
    assert rules.prefix_matches_portfolio("oddinvest", "")
    assert rules.prefix_matches_portfolio("home/oddinvest", "")
    assert rules.prefix_matches_portfolio("oddinvest/peer", "peer")
    assert not rules.prefix_matches_portfolio("oddinvest", "peer")
    assert not rules.prefix_matches_portfolio("oddinvest/else", "peer")
