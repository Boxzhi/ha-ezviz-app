"""Independent China EZVIZ App account configuration, with SMS MFA."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .cn_client import (
    CNAuthError, CNResourceVerificationError, cn_login, list_cn_cameras,
    verify_fresh_cn_session,
)
from .const import DOMAIN, CONF_SERIAL, CONF_CHANNEL, CONF_VERIFY_CODE


class EzvizAppConfigFlow(ConfigFlow, domain=DOMAIN):
    """One authenticated account, several independently configured cameras."""
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return EzvizAppOptionsFlow()

    def __init__(self):
        self._username = ""
        self._password = ""
        self._token = None
        self._cameras = []
        self._devices = []
        self._pending = []
        self._manual = False

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            self._username = str(user_input["username"]).strip()
            self._password = user_input["password"]
            if self._username and self._password:
                outcome = await self._login()
                if outcome == "mfa_required":
                    return await self.async_step_mfa()
                if outcome is None:
                    return await self.async_step_devices()
                errors["base"] = outcome
            else:
                errors["base"] = "missing_credentials"
        schema = vol.Schema({
            vol.Required("username", default=self._username): str,
            vol.Required("password"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def _login(self, sms_code: str | None = None) -> str | None:
        try:
            token = await cn_login(
                async_get_clientsession(self.hass), self._username, self._password, sms_code
            )
        except CNAuthError as err:
            return err.reason
        self._token = token
        # Do not retain a second copy of the raw password after login.
        self._password = ""
        try:
            self._cameras = await self.hass.async_add_executor_job(list_cn_cameras, token)
        except Exception:
            self._cameras = []
        return None

    async def async_step_mfa(self, user_input: dict | None = None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            code = str(user_input["sms_code"]).strip()
            if not code or len(code) > 12:
                errors["base"] = "invalid_mfa"
            else:
                outcome = await self._login(code)
                if outcome is None:
                    return await self.async_step_devices()
                errors["base"] = outcome
        schema = vol.Schema({
            vol.Required("sms_code"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        })
        return self.async_show_form(step_id="mfa", data_schema=schema, errors=errors)

    async def async_step_devices(self, user_input=None):
        if not self._token:
            return await self.async_step_user()
        username = str(self._token.get("username") or self._username).strip().casefold()
        await self.async_set_unique_id("cn:" + hashlib.sha256(username.encode()).hexdigest())
        self._abort_if_unique_id_configured()
        if not self._cameras:
            self._manual = True
            return await self.async_step_camera()
        from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig
        choices = {str(c["serial"]).upper(): str(c["name"]) for c in self._cameras if valid_serial(c.get("serial", ""))}
        if not choices:
            self._manual = True
            return await self.async_step_camera()
        errors = {}
        if user_input is not None:
            selected = list(dict.fromkeys(user_input.get("devices", [])))
            if any(s not in choices for s in selected):
                errors["base"] = "invalid_serial"
            elif selected or user_input.get("manual"):
                self._pending = selected
                self._manual = bool(user_input.get("manual"))
                return await self.async_step_camera()
            else:
                errors["base"] = "select_devices"
        return self.async_show_form(step_id="devices", errors=errors, data_schema=vol.Schema({
            vol.Optional("devices", default=list(choices)): SelectSelector(SelectSelectorConfig(
                options=[{"value": s, "label": device_label(n, s)} for s,n in choices.items()], multiple=True)),
            vol.Optional("manual", default=False): bool,
        }))

    async def async_step_camera(self, user_input=None):
        if not self._token:
            return await self.async_step_user()
        errors = {}
        selected = self._pending[0] if self._pending else ""
        if user_input is not None:
            device = camera_data(user_input, selected)
            if device is None:
                errors["base"] = "invalid_serial"
            elif duplicate_device(self.hass, device, self._devices):
                errors["base"] = "duplicate_device"
            else:
                found = next((c for c in self._cameras if c["serial"].upper() == device[CONF_SERIAL]), {})
                device["name"] = preferred_name(found.get("name"), device[CONF_SERIAL])
                for key in ("model", "sw_version", "product_image"):
                    if found.get(key):
                        device[key] = found[key]
                self._devices.append(device)
                if self._pending:
                    self._pending.pop(0)
                    if self._pending or self._manual:
                        return await self.async_step_camera()
                elif user_input.get("add_another"):
                    return await self.async_step_camera()
                self._manual = False
                token, self._token = self._token, None
                return self.async_create_entry(title=f"EZVIZ App · {self._username[-4:]}",
                    data={"username": self._username, "token": token,
                          "token_refreshed_at": datetime.now(timezone.utc).isoformat()},
                    options={"devices": self._devices})
        return self.async_show_form(step_id="camera", errors=errors,
            data_schema=device_schema(selected, manual=not bool(selected)),
            description_placeholders={"camera": selected or "手动添加"})

    async def async_step_reauth(self, entry_data: dict) -> ConfigFlowResult:
        """Native Home Assistant reauthentication for the EXISTING entry."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Only request the password; the previously configured account is fixed."""
        errors = {}
        if user_input is not None:
            password = str(user_input.get("password") or "")
            if not password:
                errors["base"] = "missing_credentials"
            else:
                self._password = password
                outcome = await self._reauth_login_and_verify()
                if outcome == "mfa_required":
                    return await self.async_step_reauth_mfa()
                if outcome is None:
                    return await self._finish_reauth()
                self._password = ""
                errors["base"] = outcome
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required("password"): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }),
            errors=errors,
        )

    async def async_step_reauth_mfa(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Use the native SMS-MFA endpoint, without ever disabling MFA."""
        errors = {}
        if not self._password:
            return await self.async_step_reauth_confirm()
        if user_input is not None:
            code = str(user_input.get("sms_code") or "").strip()
            if not code or len(code) > 12:
                errors["base"] = "invalid_mfa"
            else:
                outcome = await self._reauth_login_and_verify(code)
                if outcome is None:
                    return await self._finish_reauth()
                if outcome == "mfa_required":
                    errors["base"] = "invalid_mfa"
                elif outcome == "invalid_mfa":
                    errors["base"] = outcome
                else:
                    self._password = ""
                    # Do not loop password or SMS requests automatically.
                    return self.async_show_form(
                        step_id="reauth_confirm",
                        data_schema=vol.Schema({
                            vol.Required("password"): TextSelector(
                                TextSelectorConfig(type=TextSelectorType.PASSWORD)
                            ),
                        }),
                        errors={"base": outcome},
                    )
        return self.async_show_form(
            step_id="reauth_mfa",
            data_schema=vol.Schema({
                vol.Required("sms_code"): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }),
            errors=errors,
        )

    async def _reauth_login_and_verify(self, sms_code: str | None = None) -> str | None:
        """Keep candidate session only in flow memory until verified."""
        entry = self._get_reauth_entry()
        username = str(entry.data.get("username") or "").strip()
        if not username:
            return "missing_credentials"
        try:
            token = await cn_login(
                async_get_clientsession(self.hass), username, self._password, sms_code
            )
        except CNAuthError as err:
            return err.reason
        old_token = entry.data.get("token") or {}
        old_user = str(old_token.get("username") or "").strip().casefold()
        new_user = str(token.get("username") or "").strip().casefold()
        if old_user and new_user and old_user != new_user:
            return "account_mismatch"

        try:
            for device in entry.options.get("devices", []):
                await self.hass.async_add_executor_job(
                    verify_fresh_cn_session, token, device[CONF_SERIAL], device[CONF_CHANNEL])
        except CNResourceVerificationError as err:
            return err.reason
        except Exception:
            # Never display raw exception text, response bodies or credentials.
            return "resource_unavailable"
        self._token = token
        self._password = ""
        return None

    async def _finish_reauth(self) -> ConfigFlowResult:
        """Atomically update this entry only after login AND resource verification."""
        entry = self._get_reauth_entry()
        if not self._token:
            return self.async_abort(reason="reauth_not_verified")
        if entry.unique_id:
            await self.async_set_unique_id(entry.unique_id)
            self._abort_if_unique_id_mismatch()
        token = self._token
        self._token = None
        return self.async_update_reload_and_abort(
            entry, data_updates={"token": token, "token_refreshed_at": datetime.now(timezone.utc).isoformat()}
        )


def preferred_name(name, serial):
    name = str(name or "").strip()
    return name if name and name.casefold() != serial.casefold() else f"萤石摄像头 · {serial[-4:]}"


def device_label(name, serial):
    name = str(name or "").strip()
    return f"{name} ({serial})" if name and name.casefold() != serial.casefold() and name != f"萤石摄像头 · {serial[-4:]}" else serial


def valid_serial(value):
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{4,64}", str(value)))


def camera_data(data, selected=""):
    serial = str(data.get(CONF_SERIAL) or selected).strip().upper()
    try:
        channel = int(data.get(CONF_CHANNEL, 1))
    except (ValueError, TypeError):
        return None
    code = str(data.get(CONF_VERIFY_CODE) or "").strip()
    if not valid_serial(serial) or not 1 <= channel <= 255 or len(code) > 128 or (selected and serial != selected):
        return None
    return {CONF_SERIAL: serial, CONF_CHANNEL: channel, CONF_VERIFY_CODE: code}


def duplicate_device(hass, device, local, excluding=None):
    key = (device[CONF_SERIAL], device[CONF_CHANNEL])
    others = list(local)
    entries = hass.config_entries.async_entries(DOMAIN) if hasattr(hass, "config_entries") else []
    for entry in entries:
        if entry.entry_id != excluding:
            others.extend(entry.options.get("devices", []))
    return any((d[CONF_SERIAL], d[CONF_CHANNEL]) == key for d in others)


def device_schema(selected="", *, manual=True, repeat=True):
    fields = {}
    if manual:
        fields[vol.Required(CONF_SERIAL, default=selected)] = str
    fields[vol.Required(CONF_CHANNEL, default=1)] = vol.All(vol.Coerce(int), vol.Range(min=1, max=255))
    fields[vol.Optional(CONF_VERIFY_CODE)] = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
    if manual and repeat:
        fields[vol.Optional("add_another", default=False)] = bool
    return vol.Schema(fields)


class EzvizAppOptionsFlow(OptionsFlow):
    """Device management, no protocol test settings."""
    def _devices(self):
        return [dict(d) for d in self.config_entry.options.get("devices", [])]

    async def async_step_init(self, user_input=None):
        devices = self._devices()
        if user_input is not None:
            action = user_input["action"]
            if action == "reauth":
                self.config_entry.async_start_reauth(self.hass)
                return self.async_abort(reason="reauth_started")
            if action == "add":
                return await self.async_step_add()
            self._action = action
            return await self.async_step_manage()
        return self.async_show_form(step_id="init", data_schema=vol.Schema({
            vol.Required("action", default="edit"): vol.In({"edit":"修改设备验证码", "add":"添加设备", "remove":"删除设备", "reauth":"重新认证"})
        }))

    async def async_step_add(self, user_input=None):
        devices = self._devices()
        errors = {}
        if user_input is not None:
            device = camera_data(user_input)
            if device is None:
                errors["base"] = "invalid_serial"
            elif duplicate_device(self.hass, device, devices, self.config_entry.entry_id):
                errors["base"] = "duplicate_device"
            else:
                device["name"] = preferred_name(None, device[CONF_SERIAL])
                return self.async_create_entry(title="", data={"devices": devices + [device]})
        return self.async_show_form(step_id="add", errors=errors, data_schema=device_schema(manual=True, repeat=False))

    async def async_step_manage(self, user_input=None):
        devices = self._devices()
        choices = {str(i): f"{d.get('name', d[CONF_SERIAL])} ({d[CONF_SERIAL]}:{d[CONF_CHANNEL]})" for i,d in enumerate(devices)}
        errors = {}
        if user_input is not None:
            key = str(user_input.get("device"))
            if key not in choices:
                errors["base"] = "invalid_serial"
            elif self._action == "remove":
                if len(devices) <= 1:
                    errors["base"] = "last_device"
                else:
                    devices.pop(int(key))
                    return self.async_create_entry(title="", data={"devices": devices})
            else:
                code = str(user_input.get(CONF_VERIFY_CODE) or "").strip()
                clear = bool(user_input.get("clear_verify_code"))
                if code and clear:
                    errors["base"] = "choose_one"
                elif len(code) > 128:
                    errors["base"] = "invalid_serial"
                else:
                    if code or clear:
                        devices[int(key)][CONF_VERIFY_CODE] = code
                    return self.async_create_entry(title="", data={"devices": devices})
        fields = {vol.Required("device"): vol.In(choices)}
        if self._action == "edit":
            fields[vol.Optional(CONF_VERIFY_CODE)] = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
            fields[vol.Optional("clear_verify_code", default=False)] = bool
        return self.async_show_form(step_id="manage", data_schema=vol.Schema(fields), errors=errors)
