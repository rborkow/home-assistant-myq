from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from typing import cast

import voluptuous as vol
from aiohttp import ClientError, ClientSession, CookieJar
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)

from .client import MyQClient
from .config_flow_forms import (
    BROWSER_CALLBACK_SCHEMA,
    BROWSER_START_SCHEMA,
    CREDENTIALS_SCHEMA,
    MFA_SCHEMA,
    REAUTH_MENU_OPTIONS,
    REAUTH_SCHEMA,
    USER_MENU_OPTIONS,
    BrowserCallbackInput,
    BrowserStartInput,
    CredentialsInput,
    MfaInput,
    PasswordInput,
)
from .const import (
    CONF_CAMERA_LAN_ONLY,
    CONF_EMAIL,
    CONF_MFA_METHOD,
    DEFAULT_MFA_METHOD,
    DOMAIN,
)
from .exceptions import MyQError
from .models import OAuthTokens
from .oauth import MyQAuth
from .runtime import MyQConfigData, MyQConfigEntry, tokens_to_data
from .sign_in import MyQSignIn

_LOGGER = logging.getLogger(__name__)


class MyQConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure an account or renew its authorization through supported sign-in flows."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: MyQConfigEntry) -> MyQOptionsFlow:
        """Create the options flow for an existing account entry."""
        return MyQOptionsFlow()

    def __init__(self) -> None:
        self._email: str | None = None
        self._mfa_method: str | None = None
        self._sign_in = MyQSignIn(self._create_login_session)
        self._reauth_entry: MyQConfigEntry | None = None

    @callback
    def async_remove(self) -> None:
        """Release the sign-in session when the flow is dismissed before it finishes."""
        self._sign_in.close()

    async def async_step_user(
        self,
        user_input: dict[str, object] | None = None,
    ) -> ConfigFlowResult:
        """Offer the supported sign-in methods for a new account."""
        del user_input
        return self.async_show_menu(
            step_id="user",
            menu_options=USER_MENU_OPTIONS,
        )

    async def async_step_credentials(
        self,
        user_input: dict[str, object] | None = None,
    ) -> ConfigFlowResult:
        """Reject duplicate accounts before starting credential verification."""
        if user_input is not None:
            credentials = cast(CredentialsInput, user_input)
            self._email = credentials["email"].strip().casefold()
            self._async_abort_entries_match({CONF_EMAIL: self._email})
        return await self._async_credentials_step(
            user_input,
            step_id="credentials",
            schema=CREDENTIALS_SCHEMA,
            mfa_step_id="mfa",
        )

    async def async_step_browser_start(
        self,
        user_input: dict[str, object] | None = None,
    ) -> ConfigFlowResult:
        """Associate browser authorization with the new or reconnecting account."""
        if self._reauth_entry is not None:
            self._sign_in.begin_browser()
            return await self.async_step_browser()

        if user_input is not None:
            browser_input = cast(BrowserStartInput, user_input)
            self._email = browser_input[CONF_EMAIL].strip().casefold()
            self._mfa_method = DEFAULT_MFA_METHOD
            self._async_abort_entries_match({CONF_EMAIL: self._email})
            self._sign_in.begin_browser()
            return await self.async_step_browser()

        return self.async_show_form(
            step_id="browser_start",
            data_schema=BROWSER_START_SCHEMA,
        )

    async def async_step_mfa(
        self,
        user_input: dict[str, object] | None = None,
    ) -> ConfigFlowResult:
        """Continue verification for a new account."""
        return await self._async_mfa_step("mfa", user_input)

    async def async_step_reauth(
        self,
        entry_data: Mapping[str, object],
    ) -> ConfigFlowResult:
        """Load the existing account identity before renewing authorization."""
        del entry_data
        self._reauth_entry = cast(MyQConfigEntry, self._get_reauth_entry())
        data = cast(MyQConfigData, self._reauth_entry.data)
        self._email = data[CONF_EMAIL]
        self._mfa_method = data[CONF_MFA_METHOD]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self,
        user_input: dict[str, object] | None = None,
    ) -> ConfigFlowResult:
        """Offer sign-in methods while retaining the existing account identity."""
        del user_input
        return self.async_show_menu(
            step_id="reauth_confirm",
            menu_options=REAUTH_MENU_OPTIONS,
            description_placeholders={"email": self._required_email()},
        )

    async def async_step_reauth_credentials(
        self,
        user_input: dict[str, object] | None = None,
    ) -> ConfigFlowResult:
        """Verify the current password for the account being reconnected."""
        return await self._async_credentials_step(
            user_input,
            step_id="reauth_credentials",
            schema=REAUTH_SCHEMA,
            mfa_step_id="reauth_mfa",
            description_placeholders={"email": self._required_email()},
        )

    async def async_step_reauth_mfa(
        self,
        user_input: dict[str, object] | None = None,
    ) -> ConfigFlowResult:
        """Continue verification for the account being reconnected."""
        return await self._async_mfa_step("reauth_mfa", user_input)

    async def async_step_browser(
        self,
        user_input: dict[str, object] | None = None,
    ) -> ConfigFlowResult:
        """Accept a matching callback or display the current browser authorization link."""
        errors: dict[str, str] = {}
        if user_input is not None:
            callback_input = cast(BrowserCallbackInput, user_input)
            attempt = await self._sign_in.async_complete_browser(
                callback_input["callback_url"].strip()
            )
            if attempt.tokens is not None:
                return await self._async_finish(attempt.tokens)
            errors["base"] = attempt.error or "unknown"

        return self.async_show_form(
            step_id="browser",
            data_schema=BROWSER_CALLBACK_SCHEMA,
            errors=errors,
            description_placeholders={
                "authorization_url": self._sign_in.browser_url,
                "email": self._required_email(),
            },
        )

    async def _async_credentials_step(
        self,
        user_input: dict[str, object] | None,
        *,
        step_id: str,
        schema: vol.Schema,
        mfa_step_id: str,
        description_placeholders: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            password_input = cast(PasswordInput, user_input)
            self._mfa_method = password_input[CONF_MFA_METHOD]
            attempt = await self._sign_in.async_start(
                self._required_email(), password_input["password"], self._required_mfa_method()
            )
            if attempt.tokens is not None:
                return await self._async_finish(attempt.tokens)
            if attempt.browser_url is not None:
                return await self.async_step_browser()
            if attempt.error is None:
                return await self._async_mfa_step(mfa_step_id, None)
            errors["base"] = attempt.error

        return self.async_show_form(
            step_id=step_id,
            data_schema=schema,
            errors=errors,
            description_placeholders=description_placeholders,
        )

    async def _async_mfa_step(
        self,
        step_id: str,
        user_input: dict[str, object] | None,
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            mfa_input = cast(MfaInput, user_input)
            code = mfa_input["code"].strip()
            if not re.fullmatch(r"\d{6}", code):
                errors["base"] = "invalid_mfa"
            else:
                attempt = await self._sign_in.async_submit_mfa(code)
                if attempt.tokens is not None:
                    return await self._async_finish(attempt.tokens)
                if attempt.browser_url is not None:
                    return await self.async_step_browser()
                errors["base"] = attempt.error or "unknown"

        return self.async_show_form(
            step_id=step_id,
            data_schema=MFA_SCHEMA,
            errors=errors,
        )

    async def _async_finish(self, tokens: OAuthTokens) -> ConfigFlowResult:
        email_address = self._required_email()
        auth = MyQAuth(async_get_clientsession(self.hass), tokens, lambda _: None)
        client = MyQClient(async_get_clientsession(self.hass), auth)
        try:
            devices = await client.async_get_devices()
        except ClientError, TimeoutError:
            self._sign_in.close()
            return self.async_abort(reason="cannot_connect")
        except MyQError:
            _LOGGER.exception("Unexpected MyQ API error during account validation")
            self._sign_in.close()
            return self.async_abort(reason="unknown")
        self._sign_in.close()
        if not devices.doors and not devices.cameras and not devices.lights:
            return self.async_abort(reason="no_devices")

        data = MyQConfigData(
            email=email_address,
            mfa_method=self._required_mfa_method(),
            tokens=tokens_to_data(tokens),
        )
        if self._reauth_entry is not None:
            await self.async_set_unique_id(email_address)
            self._abort_if_unique_id_mismatch()
            return self.async_update_reload_and_abort(
                self._reauth_entry,
                data=data,
            )

        await self.async_set_unique_id(email_address)
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=email_address, data=data)

    def _create_login_session(self) -> ClientSession:
        return async_create_clientsession(
            self.hass,
            auto_cleanup=False,
            cookie_jar=CookieJar(),
        )

    def _required_email(self) -> str:
        if self._email is None:
            raise RuntimeError("The MyQ config flow has no email address")
        return self._email

    def _required_mfa_method(self) -> str:
        if self._mfa_method is None:
            raise RuntimeError("The MyQ config flow has no MFA method")
        return self._mfa_method


class MyQOptionsFlow(config_entries.OptionsFlowWithReload):
    """Configure camera policy and recording, reloading only when the policy changes.

    Data-only updates such as OAuth token refresh do not reload the entry. Recording
    settings are read when each recording starts or cleanup runs, so changing them
    must not interrupt live video either.
    """

    async def async_step_init(
        self, user_input: dict[str, object] | None = None
    ) -> ConfigFlowResult:
        """Retain existing options while updating policy and recording settings."""
        if user_input is not None:
            current = self.config_entry.options
            options = {**current, **user_input}
            if CONF_CAMERA_LAN_ONLY not in current and not options[CONF_CAMERA_LAN_ONLY]:
                # Saving the default policy is not a change and must not reload live video.
                del options[CONF_CAMERA_LAN_ONLY]
            self.automatic_reload = options.get(CONF_CAMERA_LAN_ONLY, False) != current.get(
                CONF_CAMERA_LAN_ONLY, False
            )
            return self.async_create_entry(title="", data=options)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    # Battery-conscious recording defaults, adjustable without reauthorization.
                    vol.Required(
                        "recording_duration",
                        default=self.config_entry.options.get("recording_duration", 30),
                    ): vol.All(vol.Coerce(int), vol.Range(min=5, max=300)),
                    vol.Required(
                        "recording_cooldown",
                        default=self.config_entry.options.get("recording_cooldown", 60),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=3600)),
                    vol.Required(
                        "retention_days",
                        default=self.config_entry.options.get("retention_days", 30),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=365)),
                    vol.Required(
                        CONF_CAMERA_LAN_ONLY,
                        default=self.config_entry.options.get(CONF_CAMERA_LAN_ONLY, False),
                    ): bool,
                }
            ),
        )
