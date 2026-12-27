"""Config flow tests for EVECCA reauthentication and manual reconfiguration."""

import asyncio
import base64
import importlib
import json
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from custom_components.evecca.api import EveccaAuthError
from custom_components.evecca.const import (
    CONF_FAMILY_ID,
    CONF_FAMILY_NAME,
    CONF_HW_ID,
    CONF_MQTT_HOST,
    CONF_MQTT_PASSWORD,
    CONF_MQTT_PORT,
    CONF_MQTT_TOPIC,
    CONF_MQTT_USERNAME,
    CONF_TOKEN,
    CONF_USER_ID,
)
from custom_components.evecca.models import (
    EveccaFamily,
    EveccaMqttConfig,
    EveccaSession,
)


class _AbortFlow(Exception):
    """Minimal stand-in for Home Assistant's AbortFlow."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _StubConfigFlow:
    """Minimal ConfigFlow harness matching Home Assistant's reauth/reconfigure API."""

    def __init_subclass__(cls, *, domain: str | None = None, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        cls.domain = domain

    hass: Any = None
    source: str = "user"
    _unique_id: str | None = None
    _target_entry: Any = None
    updated_entry: Any = None
    updated_data: dict[str, Any] | None = None

    def async_show_menu(
        self, *, step_id: str, menu_options: list[str]
    ) -> dict[str, Any]:
        return {"type": "menu", "step_id": step_id, "menu_options": menu_options}

    def async_show_form(
        self,
        *,
        step_id: str,
        data_schema: Any,
        errors: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": errors or {},
        }

    def async_abort(self, *, reason: str) -> dict[str, Any]:
        return {"type": "abort", "reason": reason}

    def async_create_entry(
        self, *, title: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        return {"type": "create_entry", "title": title, "data": data}

    async def async_set_unique_id(self, unique_id: str) -> None:
        self._unique_id = unique_id

    def _abort_if_unique_id_configured(self) -> None:
        return None

    def _get_reauth_entry(self) -> Any:
        assert self.source == "reauth"
        return self._target_entry

    def _get_reconfigure_entry(self) -> Any:
        assert self.source == "reconfigure"
        return self._target_entry

    def _abort_if_unique_id_mismatch(
        self, *, reason: str = "unique_id_mismatch"
    ) -> None:
        if self._target_entry.unique_id != self._unique_id:
            raise _AbortFlow(reason)

    def async_update_reload_and_abort(
        self,
        entry: Any,
        *,
        data_updates: dict[str, Any],
    ) -> dict[str, Any]:
        self.updated_entry = entry
        self.updated_data = dict(data_updates)
        reason = (
            "reauth_successful"
            if self.source == "reauth"
            else "reconfigure_successful"
        )
        return {"type": "abort", "reason": reason}


def _load_config_flow_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Import config_flow with lightweight Home Assistant stubs."""
    vol = ModuleType("voluptuous")
    vol.Schema = lambda schema: schema  # type: ignore[attr-defined]
    vol.Required = lambda key, default=None: (key, default)  # type: ignore[attr-defined]

    ha = ModuleType("homeassistant")
    config_entries = ModuleType("homeassistant.config_entries")
    config_entries.SOURCE_REAUTH = "reauth"  # type: ignore[attr-defined]
    config_entries.SOURCE_RECONFIGURE = "reconfigure"  # type: ignore[attr-defined]
    config_entries.ConfigEntry = type(  # type: ignore[attr-defined]
        "ConfigEntry",
        (),
        {"__class_getitem__": classmethod(lambda cls, _item: cls)},
    )
    config_entries.ConfigFlow = _StubConfigFlow  # type: ignore[attr-defined]
    config_entries.ConfigFlowResult = dict[str, Any]  # type: ignore[attr-defined]

    const = ModuleType("homeassistant.const")
    const.CONF_CODE = "code"  # type: ignore[attr-defined]
    const.CONF_PASSWORD = "password"  # type: ignore[attr-defined]
    const.CONF_USERNAME = "username"  # type: ignore[attr-defined]

    helpers = ModuleType("homeassistant.helpers")
    aiohttp_client = ModuleType("homeassistant.helpers.aiohttp_client")
    aiohttp_client.async_get_clientsession = lambda _hass: SimpleNamespace()  # type: ignore[attr-defined]

    selector = ModuleType("homeassistant.helpers.selector")
    selector.SelectSelector = lambda cfg: cfg  # type: ignore[attr-defined]
    selector.SelectSelectorConfig = lambda **kwargs: kwargs  # type: ignore[attr-defined]
    selector.SelectSelectorMode = SimpleNamespace(DROPDOWN="dropdown")  # type: ignore[attr-defined]
    selector.TextSelector = lambda cfg: cfg  # type: ignore[attr-defined]
    selector.TextSelectorConfig = lambda **kwargs: kwargs  # type: ignore[attr-defined]
    selector.TextSelectorType = SimpleNamespace(PASSWORD="password")  # type: ignore[attr-defined]

    stubs = {
        "voluptuous": vol,
        "homeassistant": ha,
        "homeassistant.config_entries": config_entries,
        "homeassistant.const": const,
        "homeassistant.helpers": helpers,
        "homeassistant.helpers.aiohttp_client": aiohttp_client,
        "homeassistant.helpers.selector": selector,
    }
    for name, module in stubs.items():
        monkeypatch.setitem(sys.modules, name, module)
    sys.modules.pop("custom_components.evecca.config_flow", None)
    return importlib.import_module("custom_components.evecca.config_flow")


class _FakeApi:
    """Deterministic EVECCA API stand-in for config flow tests."""

    def __init__(
        self,
        session: EveccaSession,
        families: list[EveccaFamily],
        *,
        password_error: Exception | None = None,
    ) -> None:
        self._session = session
        self._families = families
        self._password_error = password_error
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def async_password_login(
        self, username: str, password: str, hw_id: str
    ) -> EveccaSession:
        self.calls.append(("password", (username, password, hw_id)))
        if self._password_error is not None:
            raise self._password_error
        return self._session

    async def async_token_login(
        self, token: str, user_id: int, hw_id: str
    ) -> EveccaSession:
        self.calls.append(("token", (token, user_id, hw_id)))
        return self._session

    async def async_families(self, session: EveccaSession) -> list[EveccaFamily]:
        self.calls.append(("families", (session.token, session.user_id)))
        return self._families


def _sample_entry() -> SimpleNamespace:
    return SimpleNamespace(
        unique_id="12345:9001",
        data={
            "username": "13800000000",
            CONF_HW_ID: "stored-hw-id",
            CONF_TOKEN: "old-token",
            CONF_USER_ID: 12345,
            CONF_FAMILY_ID: 9001,
            CONF_FAMILY_NAME: "博雅园",
            CONF_MQTT_HOST: "old.evecca.cn",
            CONF_MQTT_PORT: 5623,
            CONF_MQTT_USERNAME: "old-u",
            CONF_MQTT_PASSWORD: "old-p",
            CONF_MQTT_TOPIC: "9001",
        },
    )


def _sample_session(user_id: int = 12345) -> EveccaSession:
    mqtt = EveccaMqttConfig(
        host="mqtt2.evecca.cn",
        port=5623,
        username="new-u",
        password="new-p",
        topic="session-topic",
    )
    return EveccaSession(token="fresh-token", user_id=user_id, mqtt=mqtt)


def _sample_family(family_id: int = 9001) -> EveccaFamily:
    mqtt = EveccaMqttConfig(
        host="mqtt2.evecca.cn",
        port=5623,
        username="new-u",
        password="new-p",
        topic=str(family_id),
    )
    return EveccaFamily(family_id=family_id, name="博雅园", mqtt=mqtt)


def _make_flow(
    monkeypatch: pytest.MonkeyPatch,
    mod: ModuleType,
    api: _FakeApi,
    *,
    source: str,
) -> Any:
    async def fake_discover(_session: Any) -> str:
        return "https://whaleapp.evecca.cn:5707/test_v001"

    monkeypatch.setattr(mod, "async_discover_base_url", fake_discover)
    flow = mod.EveccaConfigFlow()
    flow.hass = SimpleNamespace()
    flow.source = source
    flow._target_entry = _sample_entry()
    monkeypatch.setattr(flow, "_api", lambda: api)
    return flow


def test_reconfigure_updates_credentials_via_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Manual reconfigure exposes all login methods and reloads the updated entry."""
    mod = _load_config_flow_module(monkeypatch)
    api = _FakeApi(_sample_session(), [_sample_family()])
    flow = _make_flow(monkeypatch, mod, api, source="reconfigure")

    async def scenario() -> None:
        menu = await flow.async_step_reconfigure()
        assert menu == {
            "type": "menu",
            "step_id": "reconfigure",
            "menu_options": ["password", "sms", "session"],
        }
        result = await flow.async_step_password(
            {"username": "13800000000", "password": "secret"}
        )
        assert result == {"type": "abort", "reason": "reconfigure_successful"}
        assert flow.updated_entry is flow._target_entry
        assert flow.updated_data is not None
        assert flow.updated_data[CONF_TOKEN] == "fresh-token"
        assert flow.updated_data[CONF_HW_ID] == "stored-hw-id"
        assert flow.updated_data[CONF_MQTT_PASSWORD] == "new-p"
        assert api.calls[0] == ("password", ("13800000000", "secret", "stored-hw-id"))

    asyncio.run(scenario())


def test_reconfigure_session_import_preserves_username_and_updates_hw_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfiguring via App session import updates hwId without clearing username."""
    mod = _load_config_flow_module(monkeypatch)
    api = _FakeApi(_sample_session(), [_sample_family()])
    flow = _make_flow(monkeypatch, mod, api, source="reconfigure")

    auth_header = base64.b64encode(
        json.dumps({"token": "captured-token", "userId": 12345}).encode()
    ).decode()

    async def scenario() -> None:
        await flow.async_step_reconfigure()
        result = await flow.async_step_session(
            {"authorization": auth_header, CONF_HW_ID: "phone-hw-id"}
        )
        assert result == {"type": "abort", "reason": "reconfigure_successful"}
        assert flow.updated_data is not None
        assert flow.updated_data["username"] == "13800000000"
        assert flow.updated_data[CONF_HW_ID] == "phone-hw-id"
        assert flow.updated_data[CONF_TOKEN] == "fresh-token"

    asyncio.run(scenario())


def test_reconfigure_aborts_on_wrong_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reconfiguring with a different EVECCA user account aborts cleanly."""
    mod = _load_config_flow_module(monkeypatch)
    api = _FakeApi(_sample_session(user_id=99999), [_sample_family()])
    flow = _make_flow(monkeypatch, mod, api, source="reconfigure")

    async def scenario() -> None:
        await flow.async_step_reconfigure()
        with pytest.raises(_AbortFlow) as err:
            await flow.async_step_password(
                {"username": "13900000000", "password": "secret"}
            )
        assert err.value.reason == "wrong_account"

    asyncio.run(scenario())


def test_reconfigure_aborts_when_family_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconfiguring aborts cleanly when the configured family is absent."""
    mod = _load_config_flow_module(monkeypatch)
    api = _FakeApi(_sample_session(), [_sample_family(family_id=8888)])
    flow = _make_flow(monkeypatch, mod, api, source="reconfigure")

    async def scenario() -> None:
        await flow.async_step_reconfigure()
        result = await flow.async_step_password(
            {"username": "13800000000", "password": "secret"}
        )
        assert result == {"type": "abort", "reason": "family_not_found"}

    asyncio.run(scenario())


def test_reauth_updates_credentials_and_shows_invalid_auth_on_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reauth surfaces invalid_auth on rejected credentials and succeeds once valid."""
    mod = _load_config_flow_module(monkeypatch)
    api = _FakeApi(
        _sample_session(),
        [_sample_family()],
        password_error=EveccaAuthError("账号或密码错误"),
    )
    flow = _make_flow(monkeypatch, mod, api, source="reauth")

    async def scenario() -> None:
        menu = await flow.async_step_reauth(flow._target_entry.data)
        assert menu == {
            "type": "menu",
            "step_id": "reauth_confirm",
            "menu_options": ["password", "sms", "session"],
        }
        form = await flow.async_step_password(
            {"username": "13800000000", "password": "wrong"}
        )
        assert form["type"] == "form"
        assert form["errors"] == {"base": "invalid_auth"}

        api._password_error = None
        result = await flow.async_step_password(
            {"username": "13800000000", "password": "correct"}
        )
        assert result == {"type": "abort", "reason": "reauth_successful"}
        assert flow.updated_data is not None
        assert flow.updated_data[CONF_TOKEN] == "fresh-token"

    asyncio.run(scenario())
