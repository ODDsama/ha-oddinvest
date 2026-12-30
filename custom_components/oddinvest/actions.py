"""Дії в сповіщенні: як кнопка називає себе і як її потім упізнати.

Вільний від залежностей HA навмисно, як і models.py: розбір рядка дії
тестується без встановленого homeassistant.

Механізм — лише mobile_app. Застосунок HA на телефоні приймає
data.actions[] у notify і, коли людина натискає кнопку, кидає подію
mobile_app_notification_action з полем action. Telegram має інший
механізм (inline_keyboard + telegram_callback), і його тут немає: власник
користується mobile_app, а кнопки для сервісу, яким не користуються,
були б порожнім швом.

ОДНА дія з наслідком — «отримано» для виплати. Решта кнопок — URI, тобто
«відкрити застосунок на потрібному екрані»: задачі сервіса називають ДІЮ,
а не сутність (tasks.js: «бекенд називає дію, веб знає місця»), тож
«розкласти» чи «внести на картку» з кнопки виконати нема чим — там
потрібні числа, які людина вводить сама.
"""

from __future__ import annotations

import json

ACTION_RECEIVED = "oi_received"

# Slug головного портфеля в сервісі; у запису інтеграції він порожній.
MAIN_PORTFOLIO = "main"


def received_action(isin: str, pay_date: str, entry_id: str) -> str:
    """Ідентифікатор кнопки «Отримано» для виплати по isin у день pay_date.

    entry_id — запис інтеграції (портфель), якому належить виплата. Доти
    кнопка його не несла, і натискання розсилалось УСІМ записам: з двома
    портфелями «отримано» лягало й туди, де цієї виплати немає. Запис —
    одразу після префікса через «@»: id записів HA не містять ні «@», ні
    «:», тож розбір лишається однозначним.

    isin може бути синтетичним («deposit:7») — двокрапка всередині
    законна, і саме тому розбір нижче ріже з КІНЦЯ: дата двокрапок не
    містить, а все до неї — isin, скільки б двокрапок у ньому не було.
    """
    return f"{ACTION_RECEIVED}@{entry_id}:{isin}:{pay_date}"


def parse_received(action: str) -> tuple[str, str, str] | None:
    """(entry_id, isin, pay_date) з рядка дії або None, якщо це не наша кнопка.

    Кнопок старого формату («oi_received:isin:дата», без запису) більше не
    розбираємо: вони йшли в усі записи разом, а сповіщення з ними давно
    зʼїхали з телефонів.
    """
    if not action.startswith(ACTION_RECEIVED + "@"):
        return None
    entry, sep, body = action[len(ACTION_RECEIVED) + 1 :].partition(":")
    if not sep or not entry:
        return None
    isin, sep, pay_date = body.rpartition(":")
    if not sep or not isin or len(pay_date) != 10:
        return None
    return entry, isin, pay_date


def app_url(base: str, portfolio: str) -> str:
    """Адреса застосунку, відкритого на портфелі цього запису.

    Без ?p= браузер показує той портфель, який відкривали останнім, і кнопка
    зі сповіщення другого портфеля вела б у перший. Головний називається
    теж: після чужого сповіщення памʼять браузера стоїть на чужому.
    Сторінку дописують хешем, після портфеля: «…/?p=peer#/plan/debts/state».
    """
    return f"{base}/?p={portfolio or MAIN_PORTFOLIO}"


def pick_targets(entry_ids: list[str], wanted: str) -> list[str]:
    """Які записи інтеграції виконують дію.

    Названий — лише він; неназваний — єдиний. Із кількома записами без
    назви — відмова (ValueError), а не розсилка всім: доти refresh і
    mark_payment ішли в кожен запис, і позначка «отримано» лягала в
    портфель, якому ця виплата не належить.
    """
    if wanted:
        if wanted not in entry_ids:
            raise ValueError(f"запису інтеграції {wanted} немає серед завантажених")
        return [wanted]
    if len(entry_ids) > 1:
        raise ValueError("записів інтеграції кілька — вкажи config_entry_id, якому портфелю це")
    return list(entry_ids)


# ---------------------------------------------------------------- REST
#
# Заголовки потрібні і діям (__init__._request), і перевірці в config flow
# (_probe), а тест вантажить цей файл напряму — тож перевіряє саме той код,
# що їде в запит, а не копію. Доти вони жили окремим модулем rest.py з
# однією функцією.

# Назва заголовка — з боку сервіса internal/api/hub.go (portfolioHeader).
PORTFOLIO_HEADER = "X-Portfolio"


def rest_headers(token: str, portfolio: str) -> dict[str, str]:
    """Bearer, коли сервіс закритий паролем, і X-Portfolio, коли запис
    дивиться на НЕ головний портфель.

    Без другого заголовка сервіс вважає запит головним. Запис, що читає
    MQTT другого портфеля (префікс «oddinvest/<slug>»), слав би «Отримано»
    й «Оновити» в головний — дія мовчки змінювала б не той портфель, який
    людина бачить у сенсорах.
    """
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if portfolio:
        headers[PORTFOLIO_HEADER] = portfolio
    return headers


def refusal(status: int, body: str) -> str:
    """Відмова сервіса його ж словами.

    Сервіс пояснює її сам, полем error, а людина бачила код і JSON із дужками.
    confirm — не відмова, а питання («готівки стане менше нуля»): у застосунку на
    нього відповідають кнопкою, звідси ж відповісти нічим, тож так і сказано.
    """
    try:
        doc = json.loads(body)
        text = str(doc["error"])
    except (ValueError, TypeError, KeyError):
        return f"oddinvestd відповів {status}: {body[:200]}"
    if doc.get("confirm"):
        return f"{text} Нічого не записано: підтвердити це можна лише в застосунку."
    return f"oddinvestd відмовив: {text}"
