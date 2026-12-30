"""Інтеграція ODD Invest: стан з MQTT (push), команди через REST."""

from __future__ import annotations

import logging

import aiohttp
import voluptuous as vol
from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_BASE_URL,
    CONF_PORTFOLIO,
    CONF_TOKEN,
    CONF_TOPIC_PREFIX,
    DOMAIN,
    SERVICE_MARK_PAYMENT,
    SERVICE_REFRESH,
)
from .actions import app_url, parse_received, pick_targets, rest_headers
from .alerts import STORE_VERSION, NotificationManager
from .models import ContractError, SchemaMismatch, StateDoc

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "binary_sensor", "calendar", "button", "number", "date"]

type OddInvestConfigEntry = ConfigEntry[OddInvestData]

# Сутності, яких інтеграція більше не створює: (платформа, ключ unique_id).
#
# HA сам записів реєстру не прибирає — сутність, яку платформа перестала
# додавати, лишається в ньому назавжди «недоступною», з тим самим іменем і
# з усіма автоматизаціями, що на неї дивляться. Людина бачила б сірий
# «Рахунок» і не знала б, що він не зламався, а пішов. Тому сироти
# прибираються при кожному старті запису: дешево, ідемпотентно, і
# наздоганяє запис, який пропустив кілька версій.
#
# schema 4 (2026-10-03): рахунків брокерів застосунок більше не веде, і з
# ними пішли баланс рахунку, ціна простою та «можна реінвестувати».
REMOVED_ENTITIES: tuple[tuple[str, str], ...] = (
    ("sensor", "account_uah"),
    ("sensor", "idle_cost_month_uah"),
    ("binary_sensor", "reinvest_ready"),
)


class OddInvestData(DataUpdateCoordinator[StateDoc | None]):
    """Спільний стан інтеграції для всіх платформ.

    Координатор без опитування (update_interval немає): документ ПРИХОДИТЬ
    з MQTT, і state_received кладе його сюди async_set_updated_data. Доти
    те саме робили два глобальні сигнали dispatcher-а з назвою на весь
    домен — тобто з двома портфелями кожна сутність кожного запису
    перемальовувалась на оновлення будь-якого з них, — плюс список
    відписок, який треба було не забути пройти при вивантаженні.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}")
        self.base_url: str = entry.data[CONF_BASE_URL].rstrip("/")
        self.prefix: str = entry.data[CONF_TOPIC_PREFIX]
        # token — Bearer для REST, коли на сервісі стоїть замок; порожньо =
        # без заголовка (сервіс без пароля). Довід у const.py.
        self.token = str(entry.data.get(CONF_TOKEN, ""))
        # portfolio — slug НЕ головного портфеля; порожньо = головний.
        # Довід — у const.py (CONF_PORTFOLIO).
        self.portfolio = str(entry.data.get(CONF_PORTFOLIO, ""))
        # available — LWT сервіса («online»/«offline»), окремо від того, чи
        # документ уже приходив.
        self.available = False
        # incompatible — останній документ був чужої версії контракту. Тоді
        # сутності НЕДОСТУПНІ, а не застиглі на останньому значенні: число
        # тижневої давнини, показане як сьогоднішнє, гірше за його
        # відсутність. Причину каже запис у «Ремонтах».
        self.incompatible = False

    @property
    def state(self) -> StateDoc | None:
        return self.data

    async def _async_update_data(self) -> StateDoc | None:
        # Тягнути нічого: ручне «оновити сутність» лишає те, що вже прийшло.
        return self.data

    @property
    def open_url(self) -> str:
        """Звідки застосунок відкриває ЛЮДИНА — на портфелі цього запису.

        Публічна адреса приходить ДОКУМЕНТОМ (settings.public_url): її
        задає сам сервіс, коли власник підключає тунель на сторінці
        «Доступ ззовні». Питати ту саму адресу вдруге, полем інтеграції,
        означало б два джерела однієї правди — і друге лишалось би старим
        рівно тоді, коли адресу міняли. Немає тунелю — лишається локальна
        адреса REST.
        """
        s = self.state.settings if self.state else None
        return app_url((s.public_url if s else "") or self.base_url, self.portfolio)


@callback
def _note_app_version(hass: HomeAssistant, entry: ConfigEntry, version: str) -> None:
    """Версія сервіса → sw_version пристрою.

    Через реєстр, а не через DeviceInfo сутності: той читається один раз,
    при її створенні, а версія міняється кожним деплоєм сервіса."""
    if not version:
        return
    reg = dr.async_get(hass)
    # Пристрій у запису один (entity.py), тож шукати його за ключем не треба.
    # async_get_device зникає в HA 2027.8, а його заміни немає у версіях до
    # 2026.8; перелік пристроїв запису є в усіх, з якими інтеграція працює.
    for device in dr.async_entries_for_config_entry(reg, entry.entry_id):
        if device.sw_version != version:
            reg.async_update_device(device.id, sw_version=version)


async def async_setup_entry(hass: HomeAssistant, entry: OddInvestConfigEntry) -> bool:
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("MQTT-інтеграція недоступна")

    data = OddInvestData(hass, entry)
    entry.runtime_data = data

    issue_id = f"unsupported_schema_{entry.entry_id}"

    @callback
    def state_received(msg: mqtt.ReceiveMessage) -> None:
        # Порожній retained — сервіс стер стан видаленого портфеля
        # (mqtt.Publisher.Retire). Це не поломка контракту, а кінець
        # портфеля: сутності лишаються недоступними, лог не засмічується.
        if not msg.payload:
            _LOGGER.info("Стан %s стерто сервісом — портфель видалено?", msg.topic)
            return
        try:
            doc = StateDoc.from_payload(msg.payload)
        except SchemaMismatch as err:
            # У «Ремонти», а не лише в журнал: сутності від цього мовчки
            # замерзають на останньому значенні, і шукати причину в лозі —
            # останнє, що людина здогадається зробити.
            ir.async_create_issue(
                hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="unsupported_schema",
                translation_placeholders={"got": str(err.got), "want": str(err.want)},
            )
            _LOGGER.error("Повідомлення %s не відповідає контракту: %s", msg.topic, err)
            data.incompatible = True
            data.async_update_listeners()
            return
        except ContractError as err:
            _LOGGER.error("Повідомлення %s не відповідає контракту: %s", msg.topic, err)
            return
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        data.incompatible = False
        _note_app_version(hass, entry, doc.app_version)
        data.async_set_updated_data(doc)

    @callback
    def availability_received(msg: mqtt.ReceiveMessage) -> None:
        data.available = msg.payload == "online"
        data.async_update_listeners()

    # retained-повідомлення прилетять одразу після підписки
    for topic, handler in (("state", state_received), ("availability", availability_received)):
        entry.async_on_unload(
            await mqtt.async_subscribe(hass, f"{data.prefix}/{topic}", handler, qos=1)
        )

    _remove_orphans(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _register_services(hass)

    await NotificationManager(hass, entry).async_setup()
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    return True


def _remove_orphans(hass: HomeAssistant, entry: OddInvestConfigEntry) -> None:
    """Прибрати з реєстру сутності з REMOVED_ENTITIES. unique_id будується
    так само, як в OddInvestEntity: «<entry_id>_<ключ>»."""
    reg = er.async_get(hass)
    for platform, key in REMOVED_ENTITIES:
        entity_id = reg.async_get_entity_id(platform, DOMAIN, f"{entry.entry_id}_{key}")
        if entity_id is not None:
            _LOGGER.info("Прибрано сутність, якої більше немає: %s", entity_id)
            reg.async_remove(entity_id)


async def _options_updated(hass: HomeAssistant, entry: OddInvestConfigEntry) -> None:
    """Зміна опцій (сповіщення) → перезавантажити запис."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: OddInvestConfigEntry) -> bool:
    # Підписки MQTT і слухачі сповіщень знімає сам HA (entry.async_on_unload).
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: OddInvestConfigEntry) -> None:
    """Запис видалено — прибрати його файл сповіщень із .storage.

    Доти файл oddinvest_notify_<entry_id> лишався назавжди: HA прибирає
    сутності й пристрої видаленого запису, але про чуже сховище не знає."""
    await Store(hass, STORE_VERSION, f"{DOMAIN}_notify_{entry.entry_id}").async_remove()


async def _request(
    hass: HomeAssistant,
    data: OddInvestData,
    method: str,
    path: str,
    json_body: dict | None = None,
    timeout_s: int = 120,
) -> None:
    """Запит у REST oddinvestd з нормальними помилками для UI.

    Один на POST і PUT: доти їх було два близнюки, і токен довелося б
    додавати в обидва. 401 названий окремо — «сервіс відповів 401» читалось
    би як його поломка, а це наш токен не той (або сервіс щойно закрили
    паролем, а інтеграцію не переналаштували)."""
    session = async_get_clientsession(hass)
    url = data.base_url + path
    headers = rest_headers(data.token, data.portfolio)
    try:
        async with session.request(
            method,
            url,
            json=json_body,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_s),
        ) as resp:
            if resp.status == 401:
                raise HomeAssistantError(
                    "oddinvestd не приймає токен: сервіс закритий паролем. "
                    "Візьми токен у застосунку («Налаштування → Доступ ззовні») "
                    "і встав його в «Переналаштувати» цієї інтеграції"
                )
            if resp.status >= 400:
                body = await resp.text()
                raise HomeAssistantError(f"oddinvestd відповів {resp.status}: {body[:200]}")
    except aiohttp.ClientError as err:
        raise HomeAssistantError(f"Не досягли oddinvestd за {url}: {err}") from err


async def async_refresh_service(hass: HomeAssistant, data: OddInvestData) -> None:
    await _request(hass, data, "POST", "/api/refresh")


async def _mark_payment(hass: HomeAssistant, data: OddInvestData, body: dict) -> None:
    await _request(hass, data, "POST", "/api/payments/status", json_body=body, timeout_s=30)


async def async_put_setting(hass: HomeAssistant, data: OddInvestData, key: str, value: str) -> None:
    """PUT одного налаштування; сервіс сам перепублікує стан у MQTT."""
    await _request(hass, data, "PUT", "/api/settings", json_body={key: value}, timeout_s=30)


def _loaded_entries(hass: HomeAssistant) -> list[OddInvestConfigEntry]:
    return [
        e for e in hass.config_entries.async_entries(DOMAIN) if e.state is ConfigEntryState.LOADED
    ]


def _targets(hass: HomeAssistant, wanted: str) -> list[OddInvestConfigEntry]:
    """Записи, які виконують дію сервісу: названий або єдиний.

    Доти дія йшла в УСІ завантажені записи: з двома портфелями mark_payment
    ставив «отримано» й туди, де цієї виплати немає. Правило — у
    actions.pick_targets (тестується без HA); тут лише переклад помилки в
    ту, яку HA покаже людині біля виклику.
    """
    loaded = {e.entry_id: e for e in _loaded_entries(hass)}
    try:
        ids = pick_targets(list(loaded), wanted)
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    return [loaded[i] for i in ids]


_REFRESH_SCHEMA = vol.Schema({vol.Optional("config_entry_id"): cv.string})
_MARK_PAYMENT_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Required("isin"): cv.string,
        vol.Required("pay_date"): cv.date,
        vol.Required("status"): vol.In(["received", "none"]),
    }
)


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_REFRESH):
        return

    async def handle_refresh(call: ServiceCall) -> None:
        """oddinvest.refresh — оновити довідник НБУ і курс на боці сервіса."""
        for entry in _targets(hass, str(call.data.get("config_entry_id", ""))):
            await async_refresh_service(hass, entry.runtime_data)

    async def handle_mark_payment(call: ServiceCall) -> None:
        """oddinvest.mark_payment — позначити виплату отриманою (received)
        або зняти позначку (none).

        Статусу «reinvested» більше немає: сервіс скасував його міграцією
        0017 і від того часу відповідає на нього помилкою. Аргумент
        записаний у самій міграції, коротко — купон на 82 ₴ не купує
        нічого, тож у покупку він потрапляє змішаним із власними
        внесками, а «не перевкладено» тепер рахується само (uninvested_uah)."""
        body = {
            "isin": call.data["isin"],
            "pay_date": str(call.data["pay_date"]),
            "status": call.data["status"],
        }
        for entry in _targets(hass, str(call.data.get("config_entry_id", ""))):
            await _mark_payment(hass, entry.runtime_data, body)

    # Зі схемами: services.yaml описує лише форму в UI й нічого не
    # перевіряє, тож виклик із YAML без isin доти падав KeyError-ом у
    # журнал замість зрозумілої відмови біля самого виклику.
    hass.services.async_register(DOMAIN, SERVICE_REFRESH, handle_refresh, schema=_REFRESH_SCHEMA)
    hass.services.async_register(
        DOMAIN, SERVICE_MARK_PAYMENT, handle_mark_payment, schema=_MARK_PAYMENT_SCHEMA
    )

    async def handle_notification_action(event: Event) -> None:
        """Кнопка в сповіщенні mobile_app — та сама ручка, що mark_payment.

        Слухач один на домен (реєструється разом із сервісами) і чужі
        кнопки пропускає мовчки: подія спільна для всіх інтеграцій, і
        сюди прилітає кожна натиснута кнопка кожного застосунку. Своя
        впізнається за префіксом (actions.py); URI-кнопки подію не
        кидають узагалі — їх обробляє сам застосунок HA.
        """
        parsed = parse_received(str(event.data.get("action", "")))
        if parsed is None:
            return
        entry_id, isin, pay_date = parsed
        body = {"isin": isin, "pay_date": pay_date, "status": "received"}
        # Кнопка несе свій запис — і йде лише в нього.
        for entry in (e for e in _loaded_entries(hass) if e.entry_id == entry_id):
            try:
                await _mark_payment(hass, entry.runtime_data, body)
            except HomeAssistantError as err:
                # Кнопка — не сервіс: помилку нема кому показати, крім журналу.
                _LOGGER.warning("«Отримано» по %s за %s не записано: %s", isin, pay_date, err)

    hass.bus.async_listen("mobile_app_notification_action", handle_notification_action)
