"""Manual connection fallback used by the first chain milestone."""

import asyncio
import hashlib
import ipaddress
import logging
import re
import secrets
from contextlib import suppress
from urllib.parse import urlsplit
from uuid import uuid4

import voluptuous as vol
from aiohttp import ClientError
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.instance_id import async_get as async_instance_id
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .client import LocalClient
from .const import CONF_EXPLICIT_BATTERY_DISPATCH, DOMAIN, RELEASE, projection_id

PAIRING_CREDENTIAL_ENTROPY_BYTES = 32
PAIRING_VERIFICATION_CODE_LENGTH = 16
MAX_PEER_NAME_LENGTH = 80
MAX_CONSENT_POLLS = 150
DEFAULT_HTTPS_PORT = 443

DISCOVERY_RETRY_SECONDS = 2

MAX_TCP_PORT = 65535
IPV6_VERSION = 6


def _discovery_identity(properties):
    """Read the advertised identity and pin without trusting either as authority."""
    instance = properties["instance_id"]
    pin = properties["fingerprint"]
    if not isinstance(instance, str) or not re.fullmatch(r"[a-f0-9-]{36}", instance):
        raise ValueError()
    if not isinstance(pin, str) or not re.fullmatch(r"[a-f0-9]{64}", pin):
        raise ValueError()
    return instance, pin


def _discovery_target(host, port, properties):
    """Validate advertisement hints and normalize the pinned HTTPS endpoint."""
    instance, pin = _discovery_identity(properties)
    if (
        properties.get("release") != RELEASE
        or type(port) is not int
        or not 1 <= port <= MAX_TCP_PORT
    ):
        raise ValueError()
    address = ipaddress.ip_address(host)
    if address.is_unspecified or address.is_multicast:
        raise ValueError()
    url_host = f"[{address}]" if address.version == IPV6_VERSION else address
    return instance, pin, f"https://{url_host}:{port}"


def _can_resume_binding(entry, entries, instance, data):
    """Require the same enabled pending entry and its saved pin and peer token."""
    if entry not in entries or entry.disabled_by:
        return False
    if entry.unique_id != instance or not entry.data.get("replacement_pending"):
        return False
    return (
        entry.data.get("fingerprint") == data["fingerprint"]
        and entry.data.get("token") == data["token"]
    )


def _can_replace_binding(entry, data, replacing):
    """Allow automatic replacement only at the saved Supervisor destination."""
    if not replacing or not data.get("supervisor"):
        return True
    return entry.data.get("supervisor") and data["ui_url"] == entry.data.get("ui_url")


def _binding_projection(entry, data, replacing):
    """Retain a same-installation projection and its pending recovery marker."""
    if replacing or not entry.data.get("projection_id"):
        return data
    connection = {**data, "projection_id": projection_id(entry)}
    if entry.data.get("replacement_pending"):
        connection["replacement_pending"] = True
    return connection


class PlannerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Configure a local app connection after verifying its release and installation identity."""

    VERSION = 1

    @classmethod
    @callback
    def async_get_supported_subentry_types(cls, config_entry):
        """Expose native planning groups while keeping their membership app-owned."""
        return {"planning_group": PlanningGroupFlow}

    async def async_step_zeroconf(self, discovery_info):
        """Start consent for a discovered TLS endpoint. An advertisement cannot authorize a peer."""
        from .supervisor import register

        register(self.hass)
        return await self._discovered(
            str(discovery_info.ip_address), discovery_info.port, discovery_info.properties
        )

    async def async_step_hassio(self, discovery_info):
        """Load authenticated bootstrap. Supervisor metadata alone is not authority."""
        from .supervisor import register

        register(self.hass)
        return self.async_abort(reason="supervisor_connecting")

    async def async_step_integration_discovery(self, discovery_info):
        """Finish the private administrator-authenticated handshake without user steps."""
        return await self._discovered(
            discovery_info.get("host"),
            discovery_info.get("port"),
            {**discovery_info, "release": RELEASE},
            automatic_secret=discovery_info.get("secret"),
        )

    async def _discovered(self, host, port, properties, *, automatic_secret=None):
        """Validate identity hints, keep existing certificate pins and deduplicate pending flows."""
        try:
            instance, pin, url = _discovery_target(host, port, properties)
        except (KeyError, ValueError, TypeError):
            return self.async_abort(reason="invalid_discovery")
        await self.async_set_unique_id(instance)
        resume = not getattr(self, "_repair", False) and automatic_secret is None
        existing = await self._reconcile_discovered_entry(instance, pin, url, resume=resume)
        if existing is not None:
            return existing
        self._pair_url, self._pair_pin, self._pair_instance = url, pin, instance
        self._pair_secret = secrets.token_urlsafe(PAIRING_CREDENTIAL_ENTROPY_BYTES)
        proof = hashlib.sha256(self._pair_secret.encode()).hexdigest()
        self._pair_code = hashlib.sha256((proof + pin).encode()).hexdigest()[
            :PAIRING_VERIFICATION_CODE_LENGTH
        ]
        self._pair_result = None
        self._automatic_secret = automatic_secret
        if automatic_secret is not None:
            await self._wait_for_consent()
            return await self.async_step_paired()
        self._pair_task = self.hass.async_create_background_task(
            self._wait_for_consent(), "OEP app consent"
        )
        return await self.async_step_pairing()

    async def _reconcile_discovered_entry(self, instance, pin, url, *, resume):
        """Keep a saved pin authoritative and resume or refresh an existing entry when allowed."""
        for entry in self._async_current_entries():
            if entry.unique_id != instance or not entry.data.get("fingerprint"):
                continue
            if entry.data["fingerprint"] != pin:
                return self.async_abort(reason="identity_changed")
            if resume:
                if entry.data.get("replacement_pending") and not entry.disabled_by:
                    return await self._bind(
                        instance, {**entry.data, "url": url}, reconnect_entry=entry
                    )
                return await self._refresh_discovered_address(entry, instance, url)
        return None

    async def _refresh_discovered_address(self, entry, instance, url):
        """Confirm a changed endpoint before updating an existing paired connection."""
        current = entry.data
        updates = None
        if url != current.get("url") and not entry.disabled_by:
            try:
                await self._verify_binding(instance, {**current, "url": url})
            except (ClientError, TimeoutError, ValueError, KeyError):
                return self.async_abort(reason="pairing_failed")
            if (
                entry.data is not current
                or entry.disabled_by
                or self.hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, instance)
                is not entry
            ):
                return self.async_abort(reason="pairing_failed")
            updates = {"url": url}
        self._abort_if_unique_id_configured(updates=updates)
        return self.async_abort(reason="already_configured")

    async def _wait_for_consent(self):
        """Prove request ownership over pinned TLS. No integration entry exists until app approval."""
        client = LocalClient(async_get_clientsession(self.hass), self._pair_url, "", self._pair_pin)
        try:
            info = await client.request("GET", "/pair/info")
            if info.get("instance_id") != self._pair_instance or info.get("release") != RELEASE:
                raise ValueError("Discovered identity mismatch")
            secret = self._pair_secret
            automatic = self._automatic_secret is not None
            peer = {
                "peer_id": await async_instance_id(self.hass),
                "name": self.hass.config.location_name[:MAX_PEER_NAME_LENGTH] or "Home Assistant",
            }
            if automatic:
                result = await client.request(
                    "POST",
                    "/pair/supervisor",
                    {**peer, "secret": self._automatic_secret},
                )
            else:
                result = await self._claim_app_consent(client, peer, secret)
                if result is None:
                    return
            paired = {
                "url": self._pair_url,
                "token": result["token"],
                "fingerprint": self._pair_pin,
                "ui_url": info["ui_url"],
            }
            if automatic:
                paired["supervisor"] = True
            self._pair_result = paired
        except (ClientError, TimeoutError, ValueError, KeyError):
            logging.getLogger(__name__).debug("App pairing failed", exc_info=True)

    @staticmethod
    async def _claim_app_consent(client, peer, secret):
        """Poll the exact standalone request until app approval or the retry limit."""
        pending = await client.request("POST", "/pair/request", {**peer, "secret": secret})
        for _ in range(MAX_CONSENT_POLLS):
            result = await client.request(
                "POST", "/pair/claim", {"request_id": pending["request_id"], "secret": secret}
            )
            if result.get("status") == "approved":
                return result
            await asyncio.sleep(DISCOVERY_RETRY_SECONDS)
        return None

    async def async_step_pairing(self, user_input=None):
        """Wait without another confirmation, then bind or migrate the existing installation entry."""
        if not self._pair_task.done():
            return self.async_show_progress(
                step_id="pairing",
                progress_action="app_consent",
                progress_task=self._pair_task,
                description_placeholders={"verification": self._pair_code},
            )
        self.hass.async_create_background_task(self._complete_pairing(), "OEP complete consent")
        return self.async_show_progress_done(next_step_id="paired")

    async def _complete_pairing(self):
        """Advance progress_done even when no HA browser has the discovery dialog open."""
        # Let HA's frontend consume progress_done first when its dialog is open.
        # The fallback finishes unattended discovery when there is no frontend.
        await asyncio.sleep(DISCOVERY_RETRY_SECONDS)
        with suppress(UnknownFlow):
            await self.hass.config_entries.flow.async_configure(self.flow_id)

    async def async_step_paired(self, user_input=None):
        """Finish only after the progress step has made its required completion transition."""
        if self._pair_result is None:
            return self.async_abort(reason="pairing_failed")
        return await self._bind(self._pair_instance, self._pair_result)

    async def _bind(self, instance, data, *, reconnect_entry=None):
        """Apply verified peer credentials with one shared binding lock per Home Assistant.

        The lock serializes pairing completions. A replacement unloads the entry,
        clears its previous projection and reloads it before retiring duplicates.

        Args:
            instance: The verified app installation UUID.
            data: Connection settings and credentials for the verified peer.
            reconnect_entry: Existing entry to authenticate with its saved TLS pin and token.

        Returns:
            A create result for the first entry, or an abort result for an existing
            entry. A successful update reports already_configured. Failed verification
            or a lifecycle operation that needs retry reports pairing_failed.
        """
        lock = self.hass.data.setdefault(f"{DOMAIN}_binding_lock", asyncio.Lock())
        async with lock:
            entries = self.hass.config_entries.async_entries(DOMAIN, include_ignore=False)
            if reconnect_entry is not None and not _can_resume_binding(
                reconnect_entry, entries, instance, data
            ):
                return self.async_abort(reason="pairing_failed")
            if not entries:
                if self._async_in_progress(
                    include_uninitialized=True, match_context={"oep_creating_entry": True}
                ):
                    return self.async_abort(reason="pairing_failed")
                self.context["oep_creating_entry"] = True
                return self.async_create_entry(
                    title="Open Energy Planner",
                    data=data,
                    options={CONF_EXPLICIT_BATTERY_DISPATCH: True},
                )
            entry = reconnect_entry or next(
                (item for item in entries if item.unique_id == instance), entries[0]
            )
            return await self._bind_existing(
                entry,
                entries,
                instance,
                data,
                verify_update=reconnect_entry is not None or len(entries) > 1,
            )

    async def _bind_existing(self, entry, entries, instance, data, *, verify_update):
        """Reconcile an existing binding while the caller holds the binding lock."""
        replacing = entry.unique_id != instance
        if not _can_replace_binding(entry, data, replacing):
            return self.async_abort(reason="pairing_failed")
        if not data.get("fingerprint") and entry.data.get("fingerprint"):
            return self.async_abort(reason="already_configured")
        data = _binding_projection(entry, data, replacing)
        manager = self.hass.config_entries
        try:
            loaded = await self._load_binding(
                manager, entry, instance, data, replacing=replacing, verify_update=verify_update
            )
            if not loaded or not await self._complete_binding(manager, entries, entry):
                return self.async_abort(reason="pairing_failed")
        except (ClientError, TimeoutError, ValueError, HomeAssistantError, OSError):
            logging.getLogger(__name__).debug("App connection update failed", exc_info=True)
            return self.async_abort(reason="pairing_failed")
        return self.async_abort(reason="already_configured")

    async def _load_binding(self, manager, entry, instance, data, *, replacing, verify_update):
        """Verify when required before installing a replacement or updating the same entry."""
        if replacing or verify_update:
            await self._verify_binding(instance, data)
        if replacing:
            return await self._replace_entry(manager, entry, instance, data)
        return await self._update_entry(manager, entry, data)

    async def _verify_binding(self, instance, data):
        """Verify the live identity before resuming setup or withdrawing any devices."""
        await LocalClient(
            async_get_clientsession(self.hass),
            data["url"],
            data["token"],
            data.get("fingerprint"),
            expected_instance_id=instance,
        ).plan_status()

    @staticmethod
    async def _complete_binding(manager, entries, entry):
        """Retire obsolete entries before clearing the replacement retry marker."""
        if len(entries) > 1 and entry.state is not config_entries.ConfigEntryState.LOADED:
            return False
        for obsolete in entries:
            if obsolete is entry:
                continue
            if not await manager.async_unload(obsolete.entry_id):
                return False
            await manager.async_remove(obsolete.entry_id)
        if "replacement_pending" in entry.data:
            completed = dict(entry.data)
            completed.pop("replacement_pending")
            manager.async_update_entry(entry, data=completed)
        return True

    async def _replace_entry(self, manager, entry, instance, data):
        """Replace a verified peer under the entry setup lock and report whether binding can continue."""
        from .connection_lifecycle import reset_projection

        async with entry.setup_lock:
            if not await manager.async_unload(entry.entry_id, _lock=False):
                return False
            await reset_projection(self.hass, entry)
            data = {**data, "projection_id": uuid4().hex}
            if data.get("fingerprint") and not data.get("supervisor"):
                data["replacement_pending"] = True
            manager.async_update_entry(entry, data=data, options={}, unique_id=instance)
            if not entry.disabled_by and not await manager.async_setup(entry.entry_id, _lock=False):
                return False
        return True

    @staticmethod
    async def _update_entry(manager, entry, data):
        """Persist connection settings, reloading enabled entries that changed or are not loaded."""
        changed = manager.async_update_entry(entry, data=data)
        if not entry.disabled_by and (
            changed or entry.state is not config_entries.ConfigEntryState.LOADED
        ):
            return await manager.async_reload(entry.entry_id)
        return True

    async def async_step_reauth(self, entry_data):
        """Recover a revoked credential through fresh app consent while retaining the pinned server identity."""
        if entry_data.get("supervisor"):
            return self.async_abort(reason="supervisor_connecting")
        if not entry_data.get("fingerprint"):
            return await self.async_step_user()
        self._repair = True
        entry = self._get_reauth_entry()
        address = urlsplit(entry_data["url"])
        return await self._discovered(
            address.hostname,
            address.port or DEFAULT_HTTPS_PORT,
            {
                "instance_id": entry.unique_id,
                "release": RELEASE,
                "fingerprint": entry_data["fingerprint"],
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Link an existing connection to its app-owned setup interface."""
        return PlannerOptionsFlow()

    async def async_step_user(self, user_input=None):
        """Validate the local URL/token and prevent duplicate installation entries."""
        errors = {}
        if user_input:
            try:
                url = urlsplit(user_input["url"])
                if url.scheme not in ("http", "https") or not url.hostname or url.username:
                    raise ValueError("Invalid local URL")
                data = await LocalClient(
                    async_get_clientsession(self.hass), user_input["url"], user_input["token"]
                ).plan_status()
                if data.get("release") != RELEASE:
                    raise ValueError("Release mismatch")
                await self.async_set_unique_id(data["instance_id"])
                return await self._bind(data["instance_id"], user_input)
            except (ClientError, TimeoutError, ValueError, KeyError):
                logging.getLogger(__name__).debug(
                    "Local EMS connection check failed", exc_info=True
                )
                errors["base"] = "cannot_connect"
        return self.async_show_form(
            step_id="user",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required("url", default="http://open-energy-planner:8099"): str,
                    vol.Required("token"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
        )


class PlanningGroupFlow(config_entries.ConfigSubentryFlow):
    """Explain managed groups without offering duplicate installation settings."""

    async def async_step_user(self, user_input=None):
        """Direct group additions to the app's existing configuration pages."""
        return self.async_abort(reason="managed_by_app")


class PlannerOptionsFlow(config_entries.OptionsFlow):
    """Link to app-owned setup and let existing automations opt into the new command contract."""

    async def async_step_init(self, user_input=None):
        """Keep legacy automations active until the user explicitly changes their command contract."""
        if user_input is not None:
            return self.async_create_entry(
                title="", data={**self.config_entry.options, **user_input}
            )
        return self.async_show_form(
            step_id="init",
            description_placeholders={
                "url": self.config_entry.data.get(
                    "ui_url", self.config_entry.data["url"].rstrip("/") + "/setup"
                )
            },
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_EXPLICIT_BATTERY_DISPATCH,
                        default=self.config_entry.options.get(
                            CONF_EXPLICIT_BATTERY_DISPATCH, False
                        ),
                    ): bool
                }
            ),
        )
