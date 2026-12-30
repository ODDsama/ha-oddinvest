"""Contract-тести: парсер інтеграції проти фікстур з oddinvest.

У CI фікстури перезавантажуються з main-гілки репозиторію сервіса —
локальна копія в tests/fixtures потрібна лише для офлайн-розробки.
"""

import json
import pathlib
from datetime import date, datetime, timezone

import pytest

from . import load_module

models = load_module("models")

ContractError = models.ContractError
StateDoc = models.StateDoc

FIXTURES = pathlib.Path(__file__).parent / "fixtures"


def load(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_fixture_matches_schema():
    """Фікстура сервіса валідна проти його ж JSON Schema (самоперевірка)."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(load("oddinvest-state.schema.json"))
    doc = json.loads(load("basic.json"))
    jsonschema.validate(doc, schema)


def test_parse_tasks():
    """Черга задач читається з фікстури й лишається в порядку сервіса.

    Порядок тут перевіряється навмисно: інтеграція його НЕ відтворює, вона
    його ДОВІРЯЄ — сервіс уже впорядкував (спершу sev, далі rank). Якби
    парсер колись почав сортувати сам, HA й застосунок показували б різні
    «найтерміновіші» задачі, і помітили б це не одразу.
    """
    doc = StateDoc.from_payload(load("basic.json"))
    assert len(doc.tasks) == 2
    first, second = doc.tasks
    assert first.id == "reserve-fill"
    assert first.sev == "now"
    assert first.kind == "reserve"
    assert first.action == "fill-reserve"
    assert first.amount_uah == 12400
    # Друга — без kind: задача про довідник НБУ не про інструмент, і
    # порожній рядок тут означає саме це, а не «забули заповнити».
    assert second.id == "nbu"
    assert second.sev == "watch"
    assert second.kind == ""


@pytest.mark.parametrize(
    "key, empty",
    [
        ("tasks", ()),
        ("independence", None),
        ("liquidity", None),
        ("reserve", None),
        ("concentration", ()),
        ("market_yield", ()),
        ("fx_window", ()),
        ("xirr", {}),
        ("realized", {}),
        ("settings", None),
        ("calendar", ()),
        ("debt", None),
        ("month_plan", None),
    ],
)
def test_absent_on_old_service(key, empty):
    """Поле, якого старіший сервіс не надсилає, — порожнє, а не помилка.

    Порожнє саме свого роду: обʼєкт — None (сутність читає його як unknown,
    а обʼєкт із нулями показав би «резерв на 0 місяців» там, де про резерв
    просто не питали), колекція — порожня. Черга задач порожня законно
    й тоді, коли робити нічого.
    """
    raw = json.loads(load("basic.json"))
    raw.pop(key, None)
    assert getattr(StateDoc.from_payload(json.dumps(raw)), key) == empty


def test_parse_basic_fixture():
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.invested_uah == 137305.57
    assert doc.nominal_uah_eq == 138246.8
    assert doc.month_progress_pct == 90
    assert doc.uninvested_uah == 0
    assert doc.eur_share_pct == 0

    # Найближча виплата у фікстурі — відсотки ВКЛАДУ, а не купон паперу.
    # Вклад ходить у розкладі під синтетичним "deposit:<id>", і саме на
    # ньому схема сервіса колись сама себе не проходила (вимагала від isin
    # патерн UA[0-9A-Z]{10}). Тепер цей випадок у фікстурі є, тож
    # test_fixture_matches_schema вище його й перевіряє.
    assert doc.next_payment is not None
    assert doc.next_payment.date == "2026-07-18"
    assert doc.next_payment.isin == "deposit:1"
    assert doc.next_payment.type == "coupon"
    assert doc.next_payment.amount == 300
    assert doc.next_payment.currency == "UAH"

    assert len(doc.ladder) == 1
    assert doc.ladder[0].year == 2027
    assert doc.ladder[0].uah == 50000
    assert doc.ladder[0].usd == 2000
    assert doc.ladder[0].eur == 0

    assert len(doc.top_payments) == 4
    assert doc.top_payments[-1].type == "redemption"

    # v0.2: повний календар (у фікстурі збігається з top_payments)
    assert len(doc.calendar) == 4
    assert doc.calendar[0].date == "2026-07-18"


def test_capital_uah_parsed():
    """Капітал приходить готовим числом і береться саме воно."""
    doc = StateDoc.from_payload(load("basic.json"))
    # 138 246.80 номіналу + 60 000 резерву + 30 000 цілей + 45 000 НПФ.
    #
    # Число переїжджало ДВІЧІ, і обидва рази не регресією фікстури, а тим,
    # заради чого сутність і заводили на боці сервіса: з 198 246.80 на
    # 243 246.80, коли в капітал увійшов НПФ, і звідти на 273 246.80, коли
    # ввійшли цілі накопичення. Доти будь-яка частка при наявних цілях була
    # завищеною.
    assert doc.capital_uah == 273246.8
    assert doc.capital() == 273246.8


def test_capital_falls_back_to_sum():
    """Без capital_uah капітал складається з частин — але лише тоді.

    Це шлях для СТАРІШОГО сервіса. Перевіряємо його на тій самій фікстурі
    з видаленим полем, щоб сума звірялась із числом, яке сервіс і сам
    порахував: якщо вони розійдуться, розійшлись саме визначення капіталу,
    а це рівно та вада, заради якої поле й зʼявилось у контракті.
    """
    raw = json.loads(load("basic.json"))
    expected = raw.pop("capital_uah")
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.capital_uah is None
    assert doc.capital() == expected


def test_capital_zero_is_not_absent():
    """Нуль від сервіса — це нуль, а не «поля немає».

    Порожній портфель законно має капітал 0. Якби capital_uah зберігалось
    як 0.0 замість None, цей випадок був би невідрізнимий від старого
    сервіса, і сенсор мовчки перейшов би на складання частин — тобто на
    друге визначення капіталу, саме там, де перевірити його найважче.
    """
    raw = json.loads(load("basic.json"))
    raw["capital_uah"] = 0
    # Частини лишаємо ненульовими: сума дала б 243 246.80, і якби запасний
    # шлях увімкнувся помилково, це було б видно.
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.capital_uah == 0
    assert doc.capital() == 0


def test_payment_label_parsed():
    """Підпис виплати читається з документа, а не вигадується клієнтом."""
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.next_payment.label == "вклад"
    # В облігації підпис порожній: її ISIN і є назвою.
    bond = next(p for p in doc.calendar if p.isin.startswith("UA"))
    assert bond.label == ""


def test_payment_label_absent_on_old_service():
    """Старіший сервіс label не надсилає — рядок лишається без підпису."""
    raw = json.loads(load("basic.json"))
    for p in raw["calendar"] + raw["top_payments"]:
        p.pop("label", None)
    raw["next_payment"].pop("label", None)
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.next_payment.label == ""
    assert all(p.label == "" for p in doc.calendar)


def test_payment_sum_is_what_the_bank_shows():
    """Документ у доларах, а купон гривневий: у прозі — гривня з копійками."""
    raw = json.loads(load("basic.json"))
    raw["currency"] = "USD"
    bond = next(p for p in raw["calendar"] if p["isin"].startswith("UA"))
    bond |= {"amount": 93.77, "currency": "USD"}
    doc = StateDoc.from_payload(json.dumps(raw))
    got = next(p for p in doc.calendar if p.isin == bond["isin"])
    assert got.sum_text() == "4\u00a0137,50\u00a0₴"

    # Старший сервіс рідної суми не шле — тоді сума документа.
    del bond["native_amount"], bond["native_currency"]
    doc = StateDoc.from_payload(json.dumps(raw))
    got = next(p for p in doc.calendar if p.isin == bond["isin"])
    assert got.sum_text() == "93,77\u00a0$"


REDEMPTION_DAY = "2027-03-17"


def _with_last_coupon() -> dict:
    """Фікстура, де останній купон приходить у день погашення — двома
    рядками, купон першим, як їх шле сервіс; звітність у доларах."""
    raw = json.loads(load("basic.json"))
    body = next(p for p in raw["calendar"] if p["date"] == REDEMPTION_DAY)
    body |= {"amount": 1133.21, "currency": "USD"}
    coupon = body | {"type": "coupon", "amount": 93.4, "native_amount": 4137.5}
    raw["calendar"].insert(raw["calendar"].index(body), coupon)
    return raw


@pytest.mark.parametrize("coupon_first", [True, False])
def test_last_coupon_and_redemption_are_one_payment(coupon_first):
    """У банк приходить одна сума — і рядок один, на всю неї, в обох валютах.
    Порядок рядків одного дня сервіс не обіцяє."""
    raw = _with_last_coupon()
    if not coupon_first:
        raw["calendar"][-2:] = raw["calendar"][:-3:-1]
    doc = StateDoc.from_payload(json.dumps(raw))
    (row,) = [p for p in doc.calendar if p.date == REDEMPTION_DAY]
    assert row.type == "redemption"
    assert row.sum_text() == "54\u00a0137,50\u00a0₴"
    assert (row.amount, row.currency) == (1226.61, "USD")
    # Решта рядків лишилась на місці, і зведення нічого не загубило.
    assert [p.date for p in doc.calendar] == sorted({p["date"] for p in raw["calendar"]})
    total = sum(p["native_amount"] for p in raw["calendar"])
    assert sum(p.native_amount for p in doc.calendar) == total


def test_payments_merge_only_within_one_paper_and_day():
    """Два папери одного дня — два надходження, і купони різних днів теж."""
    raw = json.loads(load("basic.json"))
    coupons = [p for p in raw["calendar"] if p["type"] == "coupon"]
    raw["calendar"] += [p | {"isin": "UA4000999999"} for p in coupons]
    doc = StateDoc.from_payload(json.dumps(raw))
    assert len(doc.calendar) == len(raw["calendar"])


def test_sensors_see_the_same_payment_as_the_calendar():
    """next_payment — перший рядок дня, а top_payments обрізано сервісом: обидва
    могли б показати сам купон, коли сповіщення каже всю суму."""
    raw = _with_last_coupon()
    coupon = next(p for p in raw["calendar"] if p["date"] == REDEMPTION_DAY)
    raw["next_payment"] = {k: v for k, v in coupon.items() if not k.startswith("native_")}
    raw["top_payments"] = raw["calendar"][: raw["calendar"].index(coupon) + 1]
    doc = StateDoc.from_payload(json.dumps(raw))
    row = doc.calendar[-1]
    assert (row.date, row.amount) == (REDEMPTION_DAY, 1226.61)
    assert doc.next_payment == row
    assert doc.top_payments == doc.calendar
    # Місяць рахує сервіс, і зведення рядків його не чіпає.
    assert doc.month_incoming_uah == raw["month_incoming_uah"]


@pytest.mark.parametrize("currency, amount", [("UAH", 320.5), ("USD", 7.26)])
def test_fund_that_reinvests_shows_only_what_reaches_the_account(currency, amount):
    """Рента 1 400 ₴, з них на рахунок 320,50 ₴: датчик каже те саме, що й
    сповіщення, у валюті звітності."""
    raw = json.loads(load("basic.json"))
    raw |= {"currency": currency, "rates": {"USD": 44.12}}
    fund = {
        "date": "2026-07-01",
        "isin": "fund:Вигаданий",
        "type": "coupon",
        "amount": 1400 if currency == "UAH" else 31.73,
        "currency": currency,
        "label": "Вигаданий",
        "native_amount": 320.5,
        "native_currency": "UAH",
    }
    raw["next_payment"] = {k: v for k, v in fund.items() if not k.startswith("native_")}
    raw["calendar"].insert(0, fund)
    raw["top_payments"].insert(0, fund)
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.next_payment.amount == amount
    assert doc.top_payments[0].amount == amount
    assert doc.next_payment.sum_text() == "320,50\u00a0₴"
    # Решта рядків — як прийшли.
    assert doc.calendar[1:] == StateDoc.from_payload(load("basic.json")).calendar

    # Без курсів (старший сервіс) — сума документа.
    del raw["rates"]
    if currency == "USD":
        assert StateDoc.from_payload(json.dumps(raw)).next_payment.amount == 31.73


def test_payments_merge_on_old_service():
    """Старший сервіс не шле ні рідної суми, ні календаря."""
    raw = _with_last_coupon()
    for p in raw["calendar"]:
        del p["native_amount"], p["native_currency"]
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.calendar[-1].sum_text() == "1\u00a0226,61\u00a0$"

    raw["top_payments"] = raw.pop("calendar")
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.top_payments[-1].amount == 1226.61
    assert doc.next_payment.isin == "deposit:1"


def test_rich_scalars_parsed():
    """Показники, що доти жили лише у веб-інтерфейсі."""
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.income_monthly_now == 1240.5
    assert doc.accrued_uah == 812.33
    assert doc.blended_yield_pct == 14.10
    assert doc.blended_yield_real_pct == 6.85
    assert doc.portfolio_yield_pct == 14.93
    assert doc.funds_yield_pct == 11.20
    assert doc.nbu_refreshed_at == "2026-07-15T06:10:00Z"


def test_nested_objects_parsed():
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.independence is not None
    assert doc.independence.plan_date == "2044-05-15"
    assert doc.independence.target_from == "expenses"
    # plan_months — саме int, хоч JSON не розрізняє цілих і дробових.
    assert isinstance(doc.independence.plan_months, int)

    assert doc.liquidity is not None
    assert doc.liquidity.in_30_uah == 94137.5
    assert doc.liquidity.locked_uah == 120000

    assert doc.reserve is not None
    assert doc.reserve.months == 2
    assert doc.reserve.gap_uah == 30000

    assert len(doc.concentration) == 2
    over = [c for c in doc.concentration if c.over_uah > 0]
    assert len(over) == 1
    assert over[0].dimension == "isin"
    assert over[0].label == "валютні військові"


def test_nested_object_ignores_unknown_fields():
    """Нове поле сервіса всередині вкладеного обʼєкта не валить парсер.

    Правило «тільки додавання» на боці сервіса стосується й вкладених
    обʼєктів, а не лише верхнього рівня.
    """
    raw = json.loads(load("basic.json"))
    raw["liquidity"]["in_7_uah"] = 123.45
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.liquidity.in_30_uah == 94137.5


def test_empty_fixture_has_no_nested_objects():
    """Порожній портфель: обʼєктів немає, і це не помилка."""
    doc = StateDoc.from_payload(load("empty.json"))
    assert doc.independence is None
    assert doc.reserve is None
    assert doc.income_monthly_now == 0


def test_age_hours_distinguishes_absent_from_fresh():
    """Немає мітки — це None, а не «нуль годин».

    Плутати їх означало б тихо вважати старіший сервіс, який
    nbu_refreshed_at не надсилає, вічно свіжим — тобто сенсор
    «дані застаріли» ніколи б на ньому не спрацював.
    """
    doc = StateDoc.from_payload(load("basic.json"))
    now = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    # generated_at = 2026-07-15T10:00:00Z → дві години
    assert doc.age_hours(now) == pytest.approx(2.0)
    # nbu_refreshed_at = 06:10 того ж дня
    assert doc.nbu_age_hours(now) == pytest.approx(5.833, abs=0.01)

    raw = json.loads(load("basic.json"))
    raw.pop("nbu_refreshed_at")
    old = StateDoc.from_payload(json.dumps(raw))
    assert old.nbu_age_hours(now) is None
    assert old.age_hours(now) == pytest.approx(2.0)


def test_age_hours_survives_garbage_stamp():
    """Зіпсована мітка не валить інтеграцію — вона просто невідома."""
    raw = json.loads(load("basic.json"))
    raw["nbu_refreshed_at"] = "не-дата"
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.nbu_age_hours(datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)) is None


def test_breaches_only_over_limit():
    """Перевищення — це over_uah > 0, а не «є ліміт»."""
    doc = StateDoc.from_payload(load("basic.json"))
    assert len(doc.concentration) == 2
    br = doc.breaches()
    assert len(br) == 1
    assert br[0].key == "UA4000230114"
    # Рядок у межах ліміту показується, але порушенням не рахується:
    # «45% при ліміті 50%» теж варте знання.
    assert any(c.over_uah == 0 for c in doc.concentration)


def test_reserve_not_ready_while_gap_open():
    """Фікстура: 60 000 ₴ при цілі 90 000 ₴ — розрив 30 000, тобто НЕ зібрано."""
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.reserve is not None
    assert doc.reserve.gap_uah == 30000
    assert doc.reserve.is_ready() is False


def test_reserve_ready_when_gap_closed():
    """Зібраний резерв приїжджає БЕЗ gap_uah, а не з нулем: у сервіса omitempty."""
    raw = json.loads(load("basic.json"))
    raw["reserve"].pop("gap_uah", None)
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.reserve.is_ready() is True


def test_reserve_ready_unknown_without_target():
    """Цілі немає — питання не ставили. None, а не False.

    False сказало б «не зібрано» тому, хто резерв не планує, і в HA це
    світило б сталим off замість чесного unknown.
    """
    raw = json.loads(load("basic.json"))
    raw["reserve"].pop("target_uah", None)
    raw["reserve"].pop("gap_uah", None)
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.reserve.is_ready() is None


def test_redemptions_within_ignores_coupons():
    """Погашення ≠ купон.

    Купон приходить і йде далі; погашення повертає ТІЛО, і воно або піде
    за новою ставкою, або ляже мертвим вантажем. Сповіщати варто про друге.
    """
    doc = StateDoc.from_payload(load("basic.json"))
    # У фікстурі погашення одне — 2027-03-17.
    assert doc.redemptions_within(7, date(2026, 7, 15)) == ()
    soon = doc.redemptions_within(7, date(2027, 3, 15))
    assert len(soon) == 1
    assert soon[0].type == "redemption"
    assert soon[0].date == "2027-03-17"
    # Купони в найближчі дні є, але сюди не потрапляють.
    assert doc.redemptions_within(400, date(2026, 7, 15))[0].type == "redemption"


def test_best_market_offer_takes_newest_not_biggest():
    """Сповіщення про подію бере НАЙСВІЖІШЕ розміщення, а не найвигідніше.

    Інакше воно щодня переказувало б той самий піврічної давнини рядок із
    найбільшим розривом — і перестало б означати «щойно сталось».
    """
    raw = json.loads(load("basic.json"))
    raw["market_yield"] = [
        # Найбільший розрив, але давно.
        {
            "currency": "UAH",
            "bucket": "3y",
            "pct": 20.0,
            "date": "2026-01-10",
            "isin": "UA1",
            "vs_portfolio_pp": 5.0,
        },
        # Найсвіжіше.
        {
            "currency": "UAH",
            "bucket": "2y",
            "pct": 16.1,
            "date": "2026-07-14",
            "isin": "UA2",
            "vs_portfolio_pp": 1.2,
        },
    ]
    doc = StateDoc.from_payload(json.dumps(raw))
    best = doc.best_market_offer()
    assert best.date == "2026-07-14"
    assert best.bucket == "2y"


def test_best_market_offer_ignores_worse_than_portfolio():
    """«Ринок дає менше за твій портфель» — не привід нікого будити."""
    raw = json.loads(load("basic.json"))
    raw["market_yield"] = [
        {
            "currency": "USD",
            "bucket": "2y",
            "pct": 3.15,
            "date": "2026-07-14",
            "isin": "UA3",
            "vs_portfolio_pp": -0.4,
        },
    ]
    assert StateDoc.from_payload(json.dumps(raw)).best_market_offer() is None


def test_market_yield_parsed_from_fixture():
    """У фікстурі є і вищий за портфель рядок, і нижчий."""
    doc = StateDoc.from_payload(load("basic.json"))
    assert len(doc.market_yield) == 2
    assert doc.best_market_offer().currency == "UAH"
    assert doc.best_market_offer().vs_portfolio_pp == 0.72


def test_fx_window_parsed_from_fixture():
    """Три вікна однієї валюти, і vs_median_native є не в кожному.

    Порожнє поле в рядку «10 років» — не недогляд фікстури: різниця до
    медіани існує лише тоді, коли задано валютну ціль і є дефіцит, і
    споживач мусить побачити обидва випадки.
    """
    doc = StateDoc.from_payload(load("basic.json"))
    assert len(doc.fx_window) == 3
    assert {r.years for r in doc.fx_window} == {1, 3, 10}
    year = next(r for r in doc.fx_window if r.years == 1)
    assert year.currency == "USD"
    assert year.percentile == 91.67
    assert year.points == 12
    assert year.vs_median_native == -42.19
    assert next(r for r in doc.fx_window if r.years == 10).vs_median_native == 0.0


def test_settings_parsed():
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.settings is not None
    assert doc.settings.usd_target_share_pct == 50


def test_xirr_parsed():
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.xirr == {"UAH": 16.51, "USD": 3.22}


def test_realized_parsed():
    doc = StateDoc.from_payload(load("basic.json"))
    uah = doc.realized["UAH"]
    assert uah.gain == 1240.55
    assert uah.gain_pct == 3.31
    assert uah.money_days == 74.2
    assert uah.min_days == 30


def test_realized_present_without_xirr():
    """Суть поля: долар не дотягнув до порога, тож річної ставки в нього
    немає — а результат за фактом є, і разом із ним причина мовчання."""
    raw = json.loads(load("basic.json"))
    del raw["xirr"]["USD"]
    doc = StateDoc.from_payload(json.dumps(raw))
    assert "USD" not in doc.xirr
    usd = doc.realized["USD"]
    assert usd.gain == -12.40
    assert usd.money_days < usd.min_days


def test_empty_portfolio_fixture():
    """Свіжа інсталяція: нуль лотів, все по нулях — нічого не падає."""
    doc = StateDoc.from_payload(load("empty.json"))
    assert doc.invested_uah == 0
    assert doc.next_payment is None
    assert doc.calendar == ()
    assert doc.ladder == ()
    assert doc.settings is None
    assert doc.xirr == {}
    assert doc.realized == {}


def test_settings_partial():
    raw = json.loads(load("basic.json"))
    raw["settings"] = {"goal_amount_uah": 4000}
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.settings.goal_amount_uah == 4000
    assert doc.settings.goal_date is None


def test_unknown_fields_are_ignored():
    """Сервіс має право додавати поля — стара інтеграція не ламається."""
    raw = json.loads(load("basic.json"))
    raw["brand_new_field"] = {"anything": 1}
    raw["next_payment"]["extra"] = True
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.next_payment.isin == "deposit:1"


def test_wrong_schema_rejected():
    """Чужа мажорна версія — відмова, і в ОБИДВА боки.

    Число тут навмисно НЕ «на одиницю більше»: 5 стереже майбутнє, 3 —
    минуле. Друге важливіше: після інкременту 3 → 4 стара публікація з
    ретейненого топіка (а вона лежить у брокері, доки її не перезапишуть)
    мусить бути відкинута, а не розібрана як нова — її капітал рахує
    готівку рахунків, якої в schema 4 немає, і графік капіталу стрибнув би
    на суму рахунку туди й назад.

    schema_min прибрано: так шле сервіс, старший за діапазон версій, і тоді
    межа читається як сама schema — тобто лишається рівність, як і доти.
    Що робить діапазон, перевіряють test_schema_range_* нижче.
    """
    for bad in (3, 5):
        raw = json.loads(load("basic.json"))
        raw["schema"] = bad
        raw.pop("schema_min", None)
        with pytest.raises(ContractError, match=f"schema={bad}"):
            StateDoc.from_payload(json.dumps(raw))


def test_missing_required_field_rejected():
    raw = json.loads(load("basic.json"))
    del raw["invested_uah"]
    with pytest.raises(ContractError, match="invested_uah"):
        StateDoc.from_payload(json.dumps(raw))


def test_currency_is_the_unit_of_every_sum():
    """Валюта документа (schema 3): суми в ній, символ — для прози.

    Обов'язкове поле: сенсор із грошима без одиниці брехав би мовчки —
    751 $ читались би як 751 ₴.
    """
    raw = json.loads(load("basic.json"))
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.currency == "UAH"
    assert doc.currency_symbol() == "₴"

    raw["currency"], raw["currency_note"] = "USD", ""
    usd = StateDoc.from_payload(json.dumps(raw))
    assert usd.currency == "USD"
    assert usd.currency_symbol() == "$"

    del raw["currency"]
    with pytest.raises(ContractError, match="currency"):
        StateDoc.from_payload(json.dumps(raw))


def test_garbage_rejected():
    with pytest.raises(ContractError):
        StateDoc.from_payload("не json взагалі")
    with pytest.raises(ContractError):
        StateDoc.from_payload("[1,2,3]")


def test_null_next_payment():
    raw = json.loads(load("basic.json"))
    raw["next_payment"] = None
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.next_payment is None


def test_npf_parsed():
    """Пенсійні поля доїжджають з документа цілими.

    Усі три разом, бо кожне має свого споживача: npf_uah іде в атрибути
    капіталу й у резервну суму capital(), npf_cost_uah — у пару приросту
    (у НПФ вартість і собівартість РІЗНІ, на відміну від вкладу), а
    npf_contrib_due — у власний binary_sensor.
    """
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.npf_uah == 45_000
    assert doc.npf_cost_uah == 40_000
    assert doc.npf_contrib_due is True
    # Замкнене в НПФ — ПІДПОЛЕ locked_uah, а не додаток до нього: сума
    # понад locked_uah описувала б неможливий портфель.
    assert doc.liquidity is not None
    assert doc.liquidity.locked_npf_uah == 45_000
    assert doc.liquidity.locked_npf_uah <= doc.liquidity.locked_uah


def test_npf_absent_on_old_service():
    """Сервіс без НПФ не валить парсер — поля просто нулі.

    Той самий контракт, що з фондами, вкладами й резервом: усе, що
    зʼявилось у схемі пізніше, читається за замовчуванням. Для
    npf_contrib_due це саме False, тобто нагадування мовчить, а не
    спрацьовує на порожньому місці.
    """
    raw = json.loads(load("basic.json"))
    for k in ("npf_uah", "npf_cost_uah", "npf_contrib_due"):
        raw.pop(k, None)
    raw["liquidity"].pop("locked_npf_uah", None)
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.npf_uah == 0.0
    assert doc.npf_cost_uah == 0.0
    assert doc.npf_contrib_due is False
    assert doc.liquidity.locked_npf_uah == 0.0


def test_capital_fallback_includes_npf():
    """Резервна сума не має губити пенсійну частину.

    Окремо від test_capital_falls_back_to_sum, хоч той і звіряється з
    числом сервіса: цей ловить ІНШУ помилку — коли npf_uah забули додати в
    capital(), але фікстуру ще не оновили, тож обидва числа збігаються й
    перший тест лишається зеленим, будучи хибним.

    Тут різниця вимірюється прямо: сума без НПФ мусить бути МЕНШОЮ рівно на
    пенсійний баланс.
    """
    raw = json.loads(load("basic.json"))
    expected = raw.pop("capital_uah")
    with_npf = StateDoc.from_payload(json.dumps(raw))
    assert with_npf.capital() == expected

    raw_no_npf = dict(raw)
    raw_no_npf["npf_uah"] = 0
    without = StateDoc.from_payload(json.dumps(raw_no_npf))
    assert expected - without.capital() == with_npf.npf_uah


def test_debt_parsed():
    """Блок debt читається: скаляри й картки поштучно, known — справжній bool."""
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.debt is not None
    assert doc.debt.total_uah == 5000
    assert doc.debt.top_name == "Моя кредитка"
    assert len(doc.debt.cards) == 1
    card = doc.debt.cards[0]
    assert card.known is True
    assert card.due_date == "2026-07-30"
    assert card.days_to_due == 15
    assert isinstance(card.days_to_due, int)
    assert card.bring_by_due_uah == 15400
    assert card.free_uah == -15400
    assert card.due() == date(2026, 7, 30)
    # Похідні для сенсорів: сума «принести» і найближча картка.
    assert doc.debt.bring_by_due_uah() == 15400
    assert doc.debt.nearest() is card


def test_month_plan_parsed():
    """План без covered_pct — це «внесено нуль»: сервіс нуля не шле, і читати
    пропуск як «невідомо» означало б мовчати саме тоді, коли не внесено нічого."""
    raw = json.loads(load("basic.json"))
    raw["month_plan"] = {"month": "2026-07", "plan_uah": 5000, "covered_pct": 62.5}
    plan = StateDoc.from_payload(json.dumps(raw)).month_plan
    assert (plan.plan_uah, plan.covered_pct) == (5000, 62.5)

    del raw["month_plan"]["covered_pct"]
    plan = StateDoc.from_payload(json.dumps(raw)).month_plan
    assert (plan.plan_uah, plan.covered_pct) == (5000, 0)


def test_debt_nearest_skips_unknown_and_undated():
    """Незвірена картка й картка без числа місяця в «найближчі» не йдуть.

    Без звірки дата є, а суми немає; без числа місяця немає й дати. Обидві
    показали б «принести 0 до …» там, де насправді «не знаю».
    """
    raw = json.loads(load("basic.json"))
    known = dict(raw["debt"]["cards"][0])
    raw["debt"]["cards"] = [
        {**known, "name": "незвірена", "known": False, "days_to_due": 1},
        {**known, "name": "без дати", "due_date": "", "days_to_due": 0},
        {**known, "name": "далека", "days_to_due": 20},
    ]
    doc = StateDoc.from_payload(json.dumps(raw))
    assert doc.debt.nearest().name == "далека"
    # А в суму «принести» незвірена не входить, картка без дати — входить:
    # сума виписки в неї відома, невідомо лише коли.
    assert doc.debt.bring_by_due_uah() == 2 * known["bring_by_due_uah"]


def test_net_worth_parsed_and_falls_back_to_capital():
    """Чистий капітал — готове число; без нього дорівнює капіталу."""
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.net_worth_uah is not None
    assert doc.net_worth() == doc.net_worth_uah
    assert doc.net_worth() < doc.capital()

    raw = json.loads(load("basic.json"))
    raw.pop("net_worth_uah", None)
    plain = StateDoc.from_payload(json.dumps(raw))
    assert plain.net_worth_uah is None
    assert plain.net_worth() == plain.capital()


def test_capital_delta_parsed():
    """Дельта за 30 днів — двома числами: рух і внесене ззовні."""
    doc = StateDoc.from_payload(load("basic.json"))
    d = doc.capital_delta_30
    assert d is not None
    assert d.from_date == "2026-06-15"
    assert d.delta_uah == 5000
    assert d.contributed_uah == 4500

    raw = json.loads(load("basic.json"))
    raw.pop("capital_delta_30", None)
    assert StateDoc.from_payload(json.dumps(raw)).capital_delta_30 is None


def test_public_url_comes_from_document():
    """Публічна адреса приходить документом, а не полем інтеграції: її
    задає сам сервіс при підключенні тунелю."""
    doc = StateDoc.from_payload(load("basic.json"))
    assert doc.settings is not None
    assert doc.settings.public_url == "https://oddinvest.example.com"

    raw = json.loads(load("basic.json"))
    raw["settings"].pop("public_url", None)
    plain = StateDoc.from_payload(json.dumps(raw))
    assert plain.settings is not None and plain.settings.public_url is None


def test_accounts_gone_in_schema_4():
    """Рахунків у schema 4 немає — і парсер про них не памʼятає.

    Не лише фікстура без полів (вона й так їх не має), а й документ, у
    якого вони раптом є: невідоме поле ігнорується, і жоден атрибут
    StateDoc не воскресає. Ловить напівзроблений відкат — коли поле
    повернули в дата-клас, а сенсора вже немає, і число тихо їздить
    в нікуди.
    """
    raw = json.loads(load("basic.json"))
    raw.update(account_uah=5000, accounts={"UAH": 5000}, idle={"investable_uah": 1})
    raw["liquidity"]["now_uah"] = 5000
    doc = StateDoc.from_payload(json.dumps(raw))
    for gone in ("account_uah", "accounts", "reinvest_min", "reinvest_min_uah", "idle"):
        assert not hasattr(doc, gone), gone
    assert not hasattr(doc.liquidity, "now_uah")
    # Що під рукою сьогодні, тепер каже available_now_uah: подушка + цілі.
    assert doc.liquidity.available_now_uah == 90000


def test_schema_mismatch_carries_versions_for_repairs():
    """Несумісна версія — окремий тип із версіями: з нього __init__ робить
    запис у «Ремонтах», а не лише рядок у журналі."""
    raw = json.loads(load("basic.json"))
    raw["schema"] = raw["schema_min"] = models.SUPPORTED_SCHEMA + 1
    with pytest.raises(models.SchemaMismatch) as exc:
        StateDoc.from_payload(json.dumps(raw))
    assert exc.value.got == models.SUPPORTED_SCHEMA + 1
    assert exc.value.want == models.SUPPORTED_SCHEMA
    assert isinstance(exc.value, ContractError)


def test_malformed_field_is_contract_error():
    """Поле не того вигляду — ContractError із назвою причини, а не
    TypeError/KeyError повз обробник оновлення."""
    cases = []
    raw = json.loads(load("basic.json"))
    raw["ladder"] = [{"year": "не рік"}]
    cases.append(raw)
    raw = json.loads(load("basic.json"))
    raw["top_payments"] = [None]
    cases.append(raw)
    raw = json.loads(load("basic.json"))
    raw["invested_uah"] = {"не": "число"}
    cases.append(raw)
    for bad in cases:
        with pytest.raises(ContractError, match="поле не того вигляду"):
            StateDoc.from_payload(json.dumps(bad))


def test_schema_range_accepts_newer_service_that_still_supports_us():
    """Сервіс пішов уперед (schema більша), але каже, що читач нашої версії
    його ще читає (schema_min) — документ приймається без релізу інтеграції."""
    raw = json.loads(load("basic.json"))
    raw["schema"] = models.SUPPORTED_SCHEMA + 2
    raw["schema_min"] = models.SUPPORTED_SCHEMA
    assert StateDoc.from_payload(json.dumps(raw)).generated_at


def test_schema_range_rejects_when_service_dropped_us():
    raw = json.loads(load("basic.json"))
    raw["schema"] = models.SUPPORTED_SCHEMA + 2
    raw["schema_min"] = models.SUPPORTED_SCHEMA + 1
    with pytest.raises(models.SchemaMismatch):
        StateDoc.from_payload(json.dumps(raw))


def test_schema_range_rejects_older_service():
    """Сервіс старший за інтеграцію: полів, на які ми спираємось, у нього
    може не бути, і schema_min цього не лікує."""
    raw = json.loads(load("basic.json"))
    raw["schema"] = models.SUPPORTED_SCHEMA - 1
    raw["schema_min"] = 1
    with pytest.raises(models.SchemaMismatch):
        StateDoc.from_payload(json.dumps(raw))


def test_app_version_is_optional():
    raw = json.loads(load("basic.json"))
    raw.pop("app_version", None)
    assert StateDoc.from_payload(json.dumps(raw)).app_version == ""
    raw["app_version"] = "e471b04"
    assert StateDoc.from_payload(json.dumps(raw)).app_version == "e471b04"
