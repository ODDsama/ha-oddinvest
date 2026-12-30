"""Дії в сповіщенні: рядок кнопки читається назад без втрат."""

from . import load_module

actions = load_module("actions")


def test_received_round_trip():
    a = actions.received_action("UA4000227748", "2026-07-20", "01JABC")
    assert actions.parse_received(a) == ("01JABC", "UA4000227748", "2026-07-20")


def test_received_keeps_synthetic_isin_with_colon():
    """«deposit:7» — двокрапка всередині isin не ламає розбір: дата ріжеться з кінця."""
    a = actions.received_action("deposit:7", "2026-07-18", "01JABC")
    assert actions.parse_received(a) == ("01JABC", "deposit:7", "2026-07-18")


def test_received_legacy_button_ignored():
    """Кнопку старого формату (без запису) не розбираємо: вона йшла в усі
    записи разом."""
    assert actions.parse_received("oi_received:deposit:7:2026-07-18") is None


def test_pick_targets():
    """Дія йде в ОДИН запис: названий, або єдиний. Із кількома без назви —
    помилка, а не розсилка всім (позначка «отримано» в чужому портфелі)."""
    assert actions.pick_targets(["a"], "") == ["a"]
    assert actions.pick_targets(["a", "b"], "b") == ["b"]
    assert actions.pick_targets([], "") == []
    for entries, wanted in ((["a", "b"], ""), (["a"], "zzz")):
        try:
            actions.pick_targets(entries, wanted)
        except ValueError:
            continue
        raise AssertionError(f"pick_targets({entries}, {wanted!r}) мало відмовити")


def test_parse_ignores_foreign_actions():
    assert actions.parse_received("URI") is None
    assert actions.parse_received("oi_received:") is None
    assert actions.parse_received("oi_received:UA4000227748") is None
    assert actions.parse_received("other:UA4000227748:2026-07-20") is None


def test_app_url_names_the_portfolio():
    """Кнопка відкриває портфель свого запису; головний теж названий —
    браузер памʼятає останній відкритий, і це міг бути інший."""
    assert actions.app_url("http://host:8080", "peer") == "http://host:8080/?p=peer"
    assert actions.app_url("https://oi.example", "") == "https://oi.example/?p=main"


# ---- заголовки REST: дія з запису другого портфеля мусить іти в ТОЙ портфель


def test_main_portfolio_sends_no_portfolio_header():
    """Порожній slug = головний: сервіс так і поводиться без заголовка."""
    assert actions.rest_headers("", "") == {}
    assert actions.rest_headers("tok", "") == {"Authorization": "Bearer tok"}


def test_other_portfolio_sends_its_slug():
    assert actions.rest_headers("tok", "peer") == {
        "Authorization": "Bearer tok",
        "X-Portfolio": "peer",
    }


def test_portfolio_without_token():
    """Сервіс без пароля: токена немає, а портфель однаково мусить дійти."""
    assert actions.rest_headers("", "peer") == {"X-Portfolio": "peer"}


# ---- відмова сервіса: людина мусить прочитати причину, а не JSON


def test_refusal_speaks_with_the_words_of_the_service():
    body = '{"error":"дата мети: 0026-01-01 — перевір рік"}'
    assert actions.refusal(400, body) == "oddinvestd відмовив: дата мети: 0026-01-01 — перевір рік"


def test_refusal_that_is_a_question_says_where_to_answer():
    """Довге питання не обрізається, і сказано, що запису не сталось."""
    ask = "У резерві 13 987,31 ₴, а стане −11 500,00 ₴. " * 9
    got = actions.refusal(409, '{"confirm":true,"error":"%s"}' % ask.strip())
    assert got.startswith(ask.strip())
    assert "Нічого не записано" in got and "в застосунку" in got


def test_refusal_from_something_else_keeps_the_code():
    """Відповів проксі, а не сервіс: пояснення немає, тож лишається код."""
    for body in ("<html>502</html>", "", "[]", '{"detail":"x"}'):
        assert actions.refusal(502, body) == f"oddinvestd відповів 502: {body}"
