"""Парсер контракту oddinvest/state.

Чистий Python без залежностей від Home Assistant — саме цей модуль
тестується проти фікстур з contract/ репозиторію oddinvest
(рішення №5 концепції: contract-тести через фікстури).

Правила читання контракту:
- schema перевіряється строго (підтримуємо лише відому мажорну версію);
- невідомі ПОЛЯ ігноруються (еволюція «тільки додавання» на боці
  сервіса не має ламати стару інтеграцію).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, timedelta
from typing import Any

# 2 (2026-09-07): із документа ЗНИКЛИ поля, а не додались.
#
# Контракт дозволяє лише додавання, тож видалення йде разом з інкрементом
# мажорної версії — саме для того, щоб інтеграція побачила це явно, а не
# дізналась із мовчазного нуля. Прибрані month_plan.plan_debt_uah і
# settings.debt_fill_from: дострокове погашення боргу більше не забирає
# портфельних грошей, тож числа «скільки з плану дозволено боргу» не буває.
#
# Читачів у цих полів тут не було (debt_uah у CardState — це використаний
# ліміт КАРТКИ, інше поле), тож розбір нижче не змінився ніяк.
#
# ОЗНАЧЕННЯ ТУТ ОДНЕ, і це не випадковість. Дубль жив у const.py і тихо
# розійшовся: інкремент 1 → 2 зробили тут, а там лишилась одиниця. Обійшлось
# лише тому, що імпортерів у дубля не було. Межа контракту звіряється в
# одному місці (from_payload нижче), тож і число мусить бути одне —
# наступний, кому знадобиться схема, імпортує звідси.
# 3 (2026-09-10): усі грошові поля документа — у валюті поля currency
# (валюта звітності, settings.report_currency на сервісі): гривня, долар чи
# євро. Суфікс _uah у назвах лишився історичним; сенс задає currency, і
# саме звідти сенсори беруть одиницю. Поля лише для гривні (реальна
# дохідність, ІСЦ, цілі «у майбутніх грошах») при валюті ≠ UAH можуть
# бути порожніми.
# 4 (2026-10-03): рахунків брокерів більше немає — власник їх не веде, і
# застосунок перестав удавати, що знає, скільки там лежить. Із документа
# зникли account_uah, accounts, reinvest_min(_uah), brokers, idle,
# idle_cost, month_withdrawn_uah, liquidity.now_uah і готівкові поля рядка
# ребалансу. Читачі були лише в перших шести (і в now_uah) — разом із ними
# пішли сенсори account_uah і idle_cost_month_uah, бінарний reinvest_ready і
# сповіщення notify_reinvest. Змінився й СЕНС полів, які лишились:
# capital_uah і net_worth_uah — без готівки на рахунках; uninvested_uah —
# виплати, які ще не вклали й не відклали (меншає від покупки і від
# поповнення резерву чи цілі), без стелі «скільки лежить на рахунку».
SUPPORTED_SCHEMA = 4

# Книжкова валюта: у ній сервіс веде облік і в ній документ приходить, поки
# валюти звітності не задано. Символи — для прози сповіщень.
BOOK_CURRENCY = "UAH"
CURRENCY_SYMBOL = {"UAH": "₴", "USD": "$", "EUR": "€"}


def _age_hours(stamp: str, now: datetime) -> float | None:
    """Вік мітки часу RFC3339 у годинах. None, якщо мітки немає.

    None і 0 тут різні речі: перше означає «сервіс такого не надсилає»
    (старіша версія), друге — «щойно оновлено». Плутати їх означало б
    тихо вважати старий сервіс завжди свіжим.
    """
    if not stamp:
        return None
    try:
        t = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=now.tzinfo)
    return (now - t).total_seconds() / 3600


class ContractError(ValueError):
    """Документ стану не відповідає контракту."""


class SchemaMismatch(ContractError):
    """Сервіс говорить іншою версією контракту.

    Окремий тип, бо лікується інакше за будь-яку іншу поломку документа:
    не правкою даних, а оновленням одного з двох боків. __init__ перетворює
    його на запис у «Ремонтах» Home Assistant — інакше сутності мовчки
    замерзали на останньому значенні, а причина жила рядком у журналі.
    """

    def __init__(self, got: object, want: int) -> None:
        super().__init__(f"непідтримувана версія контракту schema={got}, інтеграція розуміє {want}")
        self.got = got
        self.want = want


@dataclass(frozen=True)
class LadderRow:
    year: int
    uah: float
    usd: float
    eur: float = 0.0


@dataclass(frozen=True)
class PaymentRow:
    date: str
    isin: str
    type: str
    amount: float
    currency: str
    # label — людська назва, коли ISIN мовчить: «вклад» для синтетичного
    # "deposit:<id>", назва фонду для "fund:<назва>". Правило живе в сервісі й приходить готовим — доти
    # воно було записане у фронтенді, і сповіщення тут написали б його
    # втретє, третьою мовою.
    label: str = ""
    # native_* — та сама виплата у власній валюті: стільки прийде в банк.
    # amount перекладено у валюту звітності, і звірити «5 USD» із купоном у
    # гривні не можна. None — старший сервіс цього поля не шле.
    native_amount: float | None = None
    native_currency: str = ""

    def title(self) -> str:
        """Як називати цей рядок людині."""
        return self.label or self.isin

    def sum_text(self) -> str:
        """Сума з копійками, як у виписці банку: «1 081,75 ₴».

        Пробіли нерозривні — ті самі, що в тексті задач сервіса."""
        value, currency = self.amount, self.currency
        if self.native_amount is not None:
            value, currency = self.native_amount, self.native_currency
        number = f"{value:,.2f}".replace(",", "\u00a0").replace(".", ",")
        return f"{number}\u00a0{CURRENCY_SYMBOL.get(currency, currency)}"


def _on_account(p: PaymentRow, rates: dict[str, float]) -> PaymentRow:
    """Рядок фонду — із сумою, яка прийде на рахунок, у валюті звітності.

    Фонд, що сам докуповує сертифікати, частину ренти лишає собі: amount його
    рядка — уся рента, native_amount — решта. Доти «Наступна виплата» показувала
    перше, а сповіщення про ту саму виплату — друге.

    Лише фонд: у решти amount і є сумою на рахунок, а переклад туди й назад
    додав би саме заокруглення. Без курсу — сума документа.
    """
    have, want = rates.get(p.native_currency), rates.get(p.currency)
    if not p.isin.startswith("fund:") or p.native_amount is None or not have or not want:
        return p
    return replace(p, amount=round(p.native_amount * have / want, 2))


def _arrivals(rows: Iterable[PaymentRow]) -> tuple[PaymentRow, ...]:
    """Рядки виплат → надходження: одне на папір і день.

    Останній купон приходить разом із погашенням, відсотки вкладу — разом із
    тілом. У банку це одна сума, і відмітка «отримано» в них одна (ключ — isin
    і дата). Сервіс шле їх двома рядками, і доти з них виходило два сповіщення
    з двома кнопками й дві події, а суми з банку не було в жодному.

    Правило те саме, що в календарі застосунку: рядок, у якому є тіло,
    зветься погашенням.
    """
    out: dict[tuple[str, str], PaymentRow] = {}
    for p in rows:
        had = out.get((p.isin, p.date))
        if had is not None:
            native = None
            if had.native_amount is not None and p.native_amount is not None:
                native = had.native_amount + p.native_amount
            p = replace(
                had,
                type=had.type if p.type == "coupon" else p.type,
                amount=round(had.amount + p.amount, 2),
                native_amount=native,
            )
        out[p.isin, p.date] = p
    return tuple(out.values())


@dataclass(frozen=True)
class Independence:
    """Коли портфель почне утримувати сам себе.

    plan_* — за плановим внеском, actual_* — за тим, скільки справді йде в
    папери (відкладене в резерв і цілі сюди не входить). months == -1
    означає «дохід уже покриває», 0 — «не досягається за 60 років» (в
    actual_* ще й «темп невідомий»); дата в цих випадках порожня.
    """

    target_uah: float = 0.0
    income_now_uah: float = 0.0
    target_from: str = ""
    plan_months: int = 0
    plan_date: str = ""
    actual_months: int = 0
    actual_date: str = ""


@dataclass(frozen=True)
class Liquidity:
    """Коли гроші стають доступні — питання не про дохідність.

    now_uah (гроші на рахунках) пішло разом із рахунками в schema 4. Що
    під рукою сьогодні, тепер каже available_now_uah: готівка подушки плюс
    відкладене під цілі — і більше нічого, бо рахунків застосунок не веде.
    """

    available_now_uah: float = 0.0
    in_30_uah: float = 0.0
    in_90_uah: float = 0.0
    reserve_uah: float = 0.0
    # goals_uah — гроші під цілями накопичення. Не в locked_uah: ламати
    # нічого не треба, вони просто чекають своєї дати.
    goals_uah: float = 0.0
    locked_uah: float = 0.0
    unlock_date: str = ""
    # locked_npf_uah — скільки із замкненого сидить у НПФ. Підполе, а не
    # додаток: unlock_date бере НАЙБЛИЖЧУ дату, тобто вклад, тож без цього
    # числа «замкнено X, розблокується <дата>» читалось би як правда про
    # гроші, недоступні ще двадцять п'ять років.
    locked_npf_uah: float = 0.0


@dataclass(frozen=True)
class Reserve:
    """Матрац: скільки відкладено й на скільки місяців життя цього стане."""

    uah: float = 0.0
    share_pct: float = 0.0
    months: float = 0.0
    target_months: float = 0.0
    target_uah: float = 0.0
    gap_uah: float = 0.0
    monthly_expenses_uah: float = 0.0

    def is_ready(self) -> bool | None:
        """Чи зібрано подушку. None = цілі немає, тобто питання не ставили.

        Три стани, а не два, і середній тут головний. Ціль резерву задають
        не всі: без неї «зібрано» ні з чим порівнювати, і False сказало б
        «не зібрано» тому, хто подушку взагалі не планує. У HA None
        читається як unknown, і це рівно потрібне. Той самий вибір, що в
        ConcentrationBreachSensor: вимір без заданого ліміту не міряють, а
        не підставляють чиюсь уяву про норму.

        Зібрано = розриву немає, а НЕ uah >= target_uah. Розрив рахує
        сервіс, і повторити тут його арифметику означало б завести другу
        відповідь на те саме питання.

        Нуль тут — це ВІДСУТНЄ поле: gap_uah і target_uah у сервіса
        omitempty, тож зібраний резерв приїжджає без gap_uah зовсім, а не
        з нулем.
        """
        if self.target_uah <= 0:
            return None
        return self.gap_uah <= 0


@dataclass(frozen=True)
class DebtCard:
    """Кредитна картка на сьогодні: умови договору й похідні останньої звірки.

    Джерело балансу — звірка з додатком банку, і вік звірки
    (mark_age_days) їде поруч із числами навмисно: сенсор, що показує
    тиждень тому звірене «принести 15 400», каже й те, що йому тиждень.
    Порожня due_date означає, що число місяця в договорі не задане, — тоді
    days_to_due нічого не означає, і читати його не треба.
    """

    name: str = ""
    known: bool = False
    mark_date: str = ""
    mark_age_days: int = 0
    due_date: str = ""
    days_to_due: int = 0
    bring_by_due_uah: float = 0.0
    min_due_uah: float = 0.0
    free_uah: float = 0.0
    debt_uah: float = 0.0
    used_pct: float = 0.0
    exit_by: str = ""

    def due(self) -> date | None:
        return date.fromisoformat(self.due_date) if self.due_date else None


@dataclass(frozen=True)
class DebtPlan:
    """Борг: те, що він змінює в чужих числах, плюс картки поштучно.

    total_uah — лише борг ПІД СТАВКОЮ (розстрочки з комісією й непільгова
    частина картки). Пільговий оборот картки й розстрочки без комісії сюди
    не входять: за них не платять відсотків, тож нуль при живій картці —
    правильна відповідь. Саме тому картки лежать окремим списком:
    «скільки принести до розрахункової дати» — питання про оборот, а не
    про борг, і в total_uah його немає.
    """

    total_uah: float = 0.0
    top_rate_pct: float = 0.0
    top_name: str = ""
    due_this_month_uah: float = 0.0
    cards: tuple[DebtCard, ...] = field(default_factory=tuple)

    def bring_by_due_uah(self) -> float:
        """Скільки принести на всі картки разом, щоб відсотків не було."""
        return sum(c.bring_by_due_uah for c in self.cards if c.known)

    def nearest(self) -> DebtCard | None:
        """Картка з найближчою розрахунковою датою — або None без дат.

        Лише звірені картки: без звірки дата є, а суми немає, і сенсор
        «принести до дати» показував би нуль там, де насправді «не знаю».
        """
        dated = [c for c in self.cards if c.known and c.due_date]
        if not dated:
            return None
        return min(dated, key=lambda c: c.days_to_due)


@dataclass(frozen=True)
class MonthPlan:
    """План доходу на цей місяць: скільки обіцяно і яку частку вже внесено.

    covered_pct рахує сервіс — той самий відсоток, що на плитці «Цей місяць»:
    буває понад 100, а буває й відʼємним, коли забрано більше, ніж внесено.
    Нуль сервіс не шле (omitempty), тож план без covered_pct означає «ще не
    внесено нічого», а не «невідомо».
    """

    plan_uah: float = 0.0
    covered_pct: float = 0.0


# IdleCash і IdleCost (простій вільних грошей брокера та його ціна) прибрано
# в schema 4: простій міряв залишок РАХУНКУ проти квитка, а рахунків
# застосунок більше не веде. Те, що від простою лишилось осмисленого, —
# «виплата прийшла, а її ще не вклали й не відклали», — каже uninvested_uah.


@dataclass(frozen=True)
class CapitalDelta:
    """Рух капіталу за 30 днів; початок сервіс складає із записів, не зі знімка.

    Два числа, а не одне: delta_uah — на скільки змінився капітал,
    contributed_uah — скільки з цього внесено ззовні. Без другого «+12 000
    за місяць» читалось би як заробіток, коли 11 000 — власний внесок.
    """

    from_date: str = ""
    from_uah: float = 0.0
    delta_uah: float = 0.0
    delta_pct: float = 0.0
    contributed_uah: float = 0.0


@dataclass(frozen=True)
class ConcentrationRow:
    """Один вимір концентрації: папір, установа або рік погашень.

    over_uah > 0 означає перевищення заданого ліміту. Ліміт — це стеля,
    а не ціль, і перевищення нічого не забороняє: сервіс порад не дає.
    """

    dimension: str = ""
    key: str = ""
    share_pct: float = 0.0
    limit_pct: float = 0.0
    over_uah: float = 0.0
    label: str = ""


@dataclass(frozen=True)
class Task:
    """Один рядок черги «що робити»: рівно одне рішення, яке чекає.

    Черга приходить ГОТОВОЮ й уже впорядкованою — сервіс складає і порядок,
    і саму прозу (internal/api/state_tasks.go). Інтеграція її не перебирає й
    не переформульовує: те саме питання, зібране двічі, дало б два різні
    списки — у застосунку й тут, — а це рівно та розбіжність, проти якої в
    сервісі існує state/capital.go.

    sev — це ЧАС, а не важливість: "now" (можна зробити сьогодні), "soon"
    (дата в межах місяця), "watch" (стан без дедлайну).

    action — сталий ТОКЕН дії, а не підпис кнопки: натискати тут нічого, і
    саме тому підпису немає. Він потрібен автоматизації, яка хоче реагувати
    на конкретний вид задачі, не розбираючи текст.
    """

    id: str = ""
    sev: str = ""
    kind: str = ""
    title: str = ""
    why: str = ""
    when: str = ""
    action: str = ""
    amount_uah: float = 0.0


@dataclass(frozen=True)
class FXWindowRow:
    """Де стоїть сьогоднішній курс валюти серед власної історії.

    По три рядки на валюту (1, 3 і 10 років) — вони РІЗНІ, бо гривня
    падає стрибками, і коротке вікно ловить або стрибок, або затишшя між
    ними. points каже, скільки точок реально знайшлось: вікно «10 років»
    на базі, якій три місяці, існувати не може.

    ЦЕ ФАКТ, А НЕ СИГНАЛ — сповіщень із цих рядків немає й не буде, з тієї
    ж причини, з якої їх немає з market_yield про кожен рух ринку:
    найвищий за десять років курс був найвищим рівно до наступного тижня.
    Довгий аргумент лежить у сервісі (internal/domain/fxwindow.go).
    """

    currency: str = ""
    years: int = 0
    points: int = 0
    percentile: float = 0.0
    now_rate: float = 0.0
    median_rate: float = 0.0
    min_rate: float = 0.0
    max_rate: float = 0.0
    vs_median_native: float = 0.0


@dataclass(frozen=True)
class MarketYieldRow:
    """Що ПЕРВИННИЙ ринок платить за строк — останнє розміщення Мінфіну.

    vs_portfolio_pp — на скільки п.п. рівень вищий за дохідність портфеля
    в ЦІЙ САМІЙ валюті. Порівняння саме з номінальною дохідністю: рівень
    розміщення йде до податку й до знецінення. Різницю рахує сервіс, щоб
    кожен споживач не обирав базу самотужки.
    """

    currency: str = ""
    bucket: str = ""
    pct: float = 0.0
    date: str = ""
    vs_portfolio_pp: float = 0.0


@dataclass(frozen=True)
class Realized:
    """Результат за фактом по одній валюті — і причина, з якої XIRR поруч
    може мовчати.

    Не дублює xirr, а тримає його порожнечу поясненою: gain нічим не
    ануалізований, тож правдивий з першого дня, а money_days проти
    min_days каже, чого бракує річній ставці. Поріг приходить із сервіса,
    а не вписаний тут: те саме число в двох репозиторіях розійшлося б.
    """

    gain: float = 0.0
    gain_pct: float = 0.0
    money_days: float = 0.0
    min_days: int = 0


@dataclass(frozen=True)
class Settings:
    usd_target_share_pct: float | None = None
    eur_target_share_pct: float | None = None
    # assumed_rate_pct прибрано разом із полем у бекенді: воно не
    # читалось ніким, а ставку проєкції давно дає portfolio_yield.
    goal_amount_uah: float | None = None
    goal_date: str | None = None
    # public_url — адреса, з якої застосунок відкривається ЗЗОВНІ. Її
    # задає сам сервіс, коли власник підключає тунель на сторінці «Доступ
    # ззовні», і саме тому вона приходить документом, а не питається
    # вдруге в майстрі інтеграції: два джерела однієї адреси розійшлися б
    # мовчки, і розійшлися б саме тоді, коли адресу міняли.
    public_url: str | None = None


@dataclass(frozen=True)
class StateDoc:
    generated_at: str
    invested_uah: float
    nominal_uah_eq: float
    usd_share_pct: float
    uninvested_uah: float
    month_invested_uah: float
    month_target_uah: float
    month_progress_pct: int
    month_incoming_uah: float
    next_payment: PaymentRow | None = None
    eur_share_pct: float = 0.0
    # app_version — збірка сервіса (коротке sha): sw_version пристрою й
    # рядок діагностики. Необовʼязкове: старший сервіс його не шле.
    app_version: str = ""
    # funds_uah — сертифікати фондів у грн-екв. Необов'язкове: старіший
    # бекенд поля не надсилає, і інтеграція має пережити це нулем, а не
    # падінням.
    funds_uah: float = 0.0
    # deposits_uah — тіло діючих банківських вкладів у грн-екв. Так само
    # необов'язкове: бекенд без вкладів поля не надсилає.
    deposits_uah: float = 0.0
    # reserve_uah — резерв («матрац»), грн-екв. Частина капіталу, але не
    # інструмент: дохідності в нього немає, і в купівельну спроможність він
    # не входить. Необов'язкове з тієї ж причини, що й попередні два.
    reserve_uah: float = 0.0
    # npf_uah — пенсійні активи (НПФ) у грн-екв. Частина капіталу, але не
    # купівельна спроможність: до 50 років звідси не приходить нічого.
    # Необовʼязкове з тієї ж причини, що й три попередні.
    npf_uah: float = 0.0
    # goals_uah — цілі накопичення разом, грн-екв.: гроші, відкладені на
    # названу річ у названу дату. Як і резерв, частина капіталу, але не
    # купівельна спроможність. Окремо від reserve_uah, бо доля різна:
    # подушку тримають, ЩОБ НЕ витратити, ціль — щоб витратити.
    # Необовʼязкове з тієї ж причини, що й чотири попередні.
    goals_uah: float = 0.0
    # npf_cost_uah — сума внесків. Тримається поруч, бо без неї приріст
    # пенсійної частини не порахувати: вартість і собівартість тут
    # РІЗНІ, на відміну від вкладу чи резерву.
    npf_cost_uah: float = 0.0
    # npf_contrib_due — чи прострочений внесок цього місяця.
    #
    # Єдина дія, якої НПФ вимагає від власника, — вчасно внести, і саме тому
    # це поле, а не пропозиції реінвесту, є його місцем в інтеграції.
    # Самогасне на боці сервіса: щойно внесок за поточний місяць зʼявиться в
    # журналі, поле стає false, тож стану «я вже бачив» тут тримати не треба.
    npf_contrib_due: bool = False
    # capital_uah — УВЕСЬ капітал одним числом від сервіса.
    #
    # None, а НЕ 0.0, і це не педантизм: порожній портфель законно має
    # капітал нуль, тож нулем не відрізнити «сервіс сказав 0» від «сервіс
    # старий і поля не надсилає». Саме на цій різниці стоїть capital()
    # нижче.
    #
    # З schema 4 — без готівки на рахунках: рахунків документ не знає.
    capital_uah: float | None = None
    # account_uah, accounts і reinvest_min(_uah) — баланси рахунків і квиток
    # на папір — прибрано в schema 4 разом із самими рахунками.
    ladder: tuple[LadderRow, ...] = field(default_factory=tuple)
    top_payments: tuple[PaymentRow, ...] = field(default_factory=tuple)
    # v0.2+ сервіса; за старого сервіса 0.1 — порожній
    calendar: tuple[PaymentRow, ...] = field(default_factory=tuple)
    # v0.3+: сирі налаштування сервіса (для number/date-сутностей)
    settings: Settings | None = None
    # v1.0+: річний XIRR по валютах, %; порожній dict = нерахований
    xirr: dict[str, float] = field(default_factory=dict)
    # Результат за фактом по валютах. На відміну від xirr, приходить і
    # тоді, коли річна ставка ще прихована порогом, — саме він дає
    # сутності зміст, доки її стан unknown.
    realized: dict[str, Realized] = field(default_factory=dict)

    # Нижче — те, що доти жило лише у веб-інтерфейсі. Усе необовʼязкове:
    # старіший сервіс цих полів не надсилає, і сутність тоді читається як
    # unknown, що чесніше за нуль.
    #
    # income_monthly_now — скільки портфель приносить ЩОМІСЯЦЯ вже зараз.
    income_monthly_now: float = 0.0
    # accrued_uah — накопичений, ще не виплачений купон.
    accrued_uah: float = 0.0
    # Дохідності. У сутність іде ОДНА (blended_*), решта — атрибутами:
    # три сусідні числа, кожне з яких зветься «моя дохідність», — це рівно
    # та хвороба, від якої лікує capital_uah.
    blended_yield_pct: float = 0.0
    blended_yield_real_pct: float = 0.0
    portfolio_yield_pct: float = 0.0
    funds_yield_pct: float = 0.0
    # nbu_refreshed_at — коли востаннє оновлювався довідник НБУ, RFC3339.
    # Порожній рядок = сервіс поля не надсилає (див. nbu_age_hours).
    nbu_refreshed_at: str = ""
    independence: Independence | None = None
    liquidity: Liquidity | None = None
    reserve: Reserve | None = None
    # net_worth_uah — ЧИСТИЙ капітал: capital_uah мінус усе, що винен,
    # включно з пільговим боргом картки й розстрочками без комісії. None, а
    # не 0.0, з того самого доводу, що в capital_uah: чистий капітал законно
    # буває нулем (і відʼємним), тож нулем не відрізнити «сервіс сказав» від
    # «сервіс старий». Без боргів сервіс поля не надсилає (omitempty), і
    # тоді чистий капітал дорівнює капіталу — див. net_worth().
    net_worth_uah: float | None = None
    # capital_delta_30 — рух капіталу за 30 днів. None, доки в портфелі немає
    # жодного запису або сервіс старший за поле.
    capital_delta_30: CapitalDelta | None = None
    # debt — борг і картки. None = боргів немає або сервіс старший.
    debt: DebtPlan | None = None
    # month_plan — план доходу на цей місяць. None = плану немає або сервіс
    # старший за поле.
    month_plan: MonthPlan | None = None
    concentration: tuple[ConcentrationRow, ...] = field(default_factory=tuple)
    # market_yield — крива первинного ринку. Сутностей із неї немає (це
    # таблиця), але сповіщення читає з неї найсвіжіший рядок.
    market_yield: tuple[MarketYieldRow, ...] = field(default_factory=tuple)
    # fx_window — де стоїть курс серед історії. Сутностей із неї теж немає
    # (це таблиця): рядки йдуть атрибутами до частки валюти, бо саме там
    # їх і читають — поруч із питанням «скільки валюти вже маю».
    fx_window: tuple[FXWindowRow, ...] = field(default_factory=tuple)
    # tasks — черга «що робити», вже впорядкована сервісом.
    #
    # Порожня в двох випадках, і обидва законні: робити справді нічого або
    # бекенд старший за це поле. Розрізняти їх інтеграції нічим, та й
    # незачем: в обох випадках правильна відповідь одна — нуль задач.
    tasks: tuple[Task, ...] = field(default_factory=tuple)
    # currency — валюта, у якій показані ВСІ суми документа (schema 3).
    # Обов'язкове: сенсор із грошима без одиниці брехав би мовчки.
    currency: str = BOOK_CURRENCY

    def currency_symbol(self) -> str:
        """Символ валюти документа для прози сповіщень: ₴, $ чи €."""
        return CURRENCY_SYMBOL.get(self.currency, self.currency)

    def net_worth(self) -> float:
        """Чистий капітал: готове число сервіса, а без нього — капітал.

        Без боргів сервіс net_worth_uah не надсилає (omitempty), і тоді
        чистий капітал дорівнює капіталу за означенням — це не запасний
        шлях для старого бекенда, а відповідь. Старий бекенд без поля
        нічим не відрізнити, і для нього відповідь та сама.
        """
        if self.net_worth_uah is not None:
            return self.net_worth_uah
        return self.capital()

    def capital(self) -> float:
        """Увесь капітал, грн-екв.

        Бере ГОТОВЕ число сервіса, коли воно є. Складання лишається
        запасним шляхом для старішого бекенда — і саме запасним, а не
        основним.

        Різниця тут не косметична. Поле capital_uah зʼявилось у контракті
        рівно тому, що капітал збирали чотирма способами водночас, і плитка
        на екрані казала 57.6%, а картка ребалансу поруч — 0%. У JS цей
        висновок уже застосований (web/js/format.js, capitalUAH: спершу
        готове поле, сума лише як запасний шлях), а тут та сама сума
        складалась заново — тобто та сама вада, відтворена другою мовою.

        Метод живе на StateDoc, а не в sensor.py, щоб правило було в межах
        pytest: у цьому репозиторії тестується парсер, а не сутності.
        """
        if self.capital_uah is not None:
            return self.capital_uah
        # Доданка «рахунок» тут більше немає (schema 4), і він не загубився:
        # сервіс із тієї ж версії рахує capital_uah без готівки рахунків, а
        # запасна сума мусить збігатися з його числом.
        return (
            self.nominal_uah_eq
            + self.funds_uah
            + self.deposits_uah
            + self.reserve_uah
            + self.goals_uah
            + self.npf_uah
        )

    def age_hours(self, now: datetime) -> float | None:
        """Скільки годин минуло відколи сервіс зібрав цей документ."""
        return _age_hours(self.generated_at, now)

    def nbu_age_hours(self, now: datetime) -> float | None:
        """Скільки годин довіднику НБУ. None = сервіс поля не надсилає."""
        return _age_hours(self.nbu_refreshed_at, now)

    def breaches(self) -> tuple[ConcentrationRow, ...]:
        """Виміри, де заданий ліміт концентрації перевищено.

        Перевищення нічого не забороняє й нічого не ховає — сервіс порад
        не дає. Це спостереження, і воно варте сповіщення саме тому, що
        інакше лишається непоміченим до наступного погляду на екран.
        """
        return tuple(c for c in self.concentration if c.over_uah > 0)

    def best_market_offer(self) -> MarketYieldRow | None:
        """Найсвіжіше розміщення, що ВИЩЕ за дохідність портфеля.

        Саме найсвіжіше, а не найвигідніше: сповіщення про подію («Мінфін
        сьогодні розмістив…») мусить казати про те, що щойно сталось.
        Вибір «найбільшого розриву» дав би рядок піврічної давнини й
        повторював би його щодня.

        Рядки з vs_portfolio_pp <= 0 сюди не потрапляють: «ринок дає менше
        за твій портфель» — не привід нікого будити.
        """
        better = [r for r in self.market_yield if r.vs_portfolio_pp > 0 and r.date]
        if not better:
            return None
        return max(better, key=lambda r: (r.date, r.vs_portfolio_pp))

    def redemptions_within(self, days: int, now: date) -> tuple[PaymentRow, ...]:
        """Погашення (паперів і вкладів) у найближчі `days` днів.

        Саме погашення, не купони: купон приходить і йде далі, а погашення
        повертає ТІЛО — і воно або піде за новою ставкою, або ляже мертвим
        вантажем на рахунку. Це рішення, а не подія.
        """
        limit = now + timedelta(days=days)
        out = []
        for p in self.calendar:
            if p.type != "redemption":
                continue
            try:
                d = date.fromisoformat(p.date)
            except ValueError:
                continue
            if now <= d <= limit:
                out.append(p)
        return tuple(out)

    @classmethod
    def from_payload(cls, payload: str | bytes) -> "StateDoc":
        try:
            raw: dict[str, Any] = json.loads(payload)
        except (json.JSONDecodeError, TypeError) as err:
            raise ContractError(f"невалідний JSON: {err}") from err
        if not isinstance(raw, dict):
            raise ContractError("очікували JSON-об'єкт")

        # Окремого переліку обовʼязкових полів немає: обовʼязкові — це поля
        # дата-класу без типового значення плюс raw[...] у _build, і
        # відсутнє дає ContractError із назвою поля нижче. Перелік поруч
        # уже раз розійшовся зі схемою (у ньому бракувало calendar).
        #
        # ДІАПАЗОН, а не рівність. Сервіс каже двома числами, що він шле
        # (schema) і яку найстаршу версію читача це ще не ламає
        # (schema_min); ми читаємо, якщо наша версія між ними. Доти була
        # рівність, а сервіс викладається одним пушем — тож кожен його
        # інкремент клав усі сенсори до ручного оновлення в HACS, навіть
        # коли зміна наших полів не зачіпала. Сервіс без schema_min
        # (старший) читається як раніше: schema_min = schema.
        schema = raw.get("schema")
        schema_min = raw.get("schema_min", schema)
        if not (
            isinstance(schema, int)
            and isinstance(schema_min, int)
            and schema_min <= SUPPORTED_SCHEMA <= schema
        ):
            raise SchemaMismatch(schema, SUPPORTED_SCHEMA)

        # Будь-яке поле не того вигляду (рядок замість числа, null замість
        # обʼєкта, відсутній ключ у вкладеному рядку) — теж порушення
        # контракту, а не падіння інтеграції. Доти TypeError/KeyError звідси
        # летіли повз ContractError: оновлення стану тихо зупинялось зі
        # стеком у журналі, а config_flow показував «невідома помилка»
        # замість «сервіс віддає не той документ».
        try:
            return cls._build(raw)
        except ContractError:
            raise
        except (TypeError, KeyError, ValueError, AttributeError) as err:
            raise ContractError(f"поле не того вигляду: {type(err).__name__}: {err}") from err

    @classmethod
    def _build(cls, raw: dict[str, Any]) -> "StateDoc":
        """Скаляри верхнього рівня — через _dc, вкладене — поштучно."""

        def rows(kind, key: str) -> tuple:
            return tuple(_dc(kind, r) for r in (raw.get(key) or ()) if r)

        def num_map(key: str) -> dict[str, float]:
            return {str(k): float(v) for k, v in (raw.get(key) or {}).items()}

        # ₴ за одиницю валюти; самої гривні сервіс у курсах не шле.
        rates = {BOOK_CURRENCY: 1.0, **num_map("rates")}
        calendar = _arrivals(_on_account(p, rates) for p in rows(PaymentRow, "calendar"))
        arrivals = {(p.isin, p.date): p for p in calendar}

        # next_payment і top_payments — ті самі виплати, але неповні:
        # next_payment — лише перший рядок дня, а top_payments обрізано, і
        # погашення могло лишитись за межею. Тож рядок береться з календаря, а
        # власний лишається тоді, коли календаря старший сервіс не шле.
        def arrival(p: PaymentRow) -> PaymentRow:
            return arrivals.get((p.isin, p.date), p)

        next_payment = _dc(PaymentRow, raw.get("next_payment"))
        top_payments = _arrivals(
            _on_account(_row(PaymentRow, p), rates) for p in raw["top_payments"]
        )

        return replace(
            _dc(cls, raw),
            currency=str(raw["currency"]),
            next_payment=arrival(next_payment) if next_payment else None,
            ladder=tuple(_row(LadderRow, r) for r in raw["ladder"]),
            top_payments=tuple(arrival(p) for p in top_payments),
            calendar=calendar,
            settings=_dc(Settings, raw.get("settings")),
            xirr=num_map("xirr"),
            realized={
                str(k): _dc(Realized, v) for k, v in (raw.get("realized") or {}).items() if v
            },
            independence=_dc(Independence, raw.get("independence")),
            liquidity=_dc(Liquidity, raw.get("liquidity")),
            reserve=_dc(Reserve, raw.get("reserve")),
            capital_delta_30=_dc(CapitalDelta, raw.get("capital_delta_30")),
            debt=_debt(raw.get("debt")),
            month_plan=_dc(MonthPlan, raw.get("month_plan")),
            concentration=rows(ConcentrationRow, "concentration"),
            market_yield=rows(MarketYieldRow, "market_yield"),
            fx_window=rows(FXWindowRow, "fx_window"),
            tasks=rows(Task, "tasks"),
        )


def _debt(raw: dict[str, Any] | None) -> DebtPlan | None:
    """Блок debt. Поля exit і fill_* сервіса тут не читаються: вони проєкція
    плану виходу й стелі дострокового, і сутності з них немає — атрибути без
    читача були б порожнім швом."""
    if not raw:
        return None
    cards = tuple(_dc(DebtCard, c) for c in (raw.get("cards") or ()) if c)
    return replace(_dc(DebtPlan, raw), cards=cards)


def _row(kind, raw: Any):
    """Рядок ОБОВʼЯЗКОВОГО списку: null чи порожній обʼєкт там — порушення
    контракту, а не «сервіс цього не надсилає», як у _dc."""
    if not raw:
        raise TypeError(f"порожній рядок {kind.__name__}")
    return _dc(kind, raw)


# Анотації тут рядкові (from __future__ import annotations), тож тип поля
# впізнається за назвою. Решта — вкладені обʼєкти й колекції — лишається
# типовим значенням, і її заповнює _build.
_SCALAR = {
    "int": int,
    "float": float,
    "str": str,
    "bool": bool,
    "float | None": float,
    "str | None": str,
}


def _dc(cls, raw: dict[str, Any] | None):
    """Обʼєкт контракту → дата-клас, скалярними полями лише з нього.

    Один помічник на всі обʼєкти документа. Робить рівно те, що вимагають
    правила читання контракту в шапці модуля:

    - НЕВІДОМІ поля документа ігноруються (сервіс еволюціонує додаванням,
      і нове поле не має валити стару інтеграцію);
    - ВІДСУТНІ поля лишаються дефолтами дата-класу, тобто старіший сервіс
      теж читається; поле БЕЗ дефолту обовʼязкове, і його відсутність —
      TypeError, який from_payload перетворює на ContractError;
    - тип береться з анотації поля, тож float залишається float навіть
      коли JSON приніс ціле.

    None на вході означає «сервіс цього не надсилає» і дає None на виході —
    відрізнити це від «усі нулі» важливо, бо перше означає старий бекенд,
    а друге — порожній портфель.
    """
    if not raw:
        return None
    kwargs: dict[str, Any] = {}
    for f in fields(cls):
        conv = _SCALAR.get(f.type)
        v = raw.get(f.name)
        if conv is not None and v is not None:
            kwargs[f.name] = conv(v)
    return cls(**kwargs)
