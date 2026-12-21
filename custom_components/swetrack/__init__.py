"""The SweTrack integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import SweTrackApiClient, SweTrackApiError, SweTrackAuthError
from .const import (
    API_BASE_URL,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_LANGUAGE,
    CONF_ACCOUNT_NAME,
    CONF_API_KEY,
    DOMAIN,
    ISSUE_API_QUOTA_EXHAUSTED,
    PLATFORMS,
)
from .coordinator import SweTrackCoordinator
from .entity import account_device_info
from .models import derive_account_identity


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up SweTrack from a config entry."""
    api = SweTrackApiClient(
        async_get_clientsession(hass),
        entry.data[CONF_API_KEY],
        API_BASE_URL,
    )
    if CONF_ACCOUNT_ID not in entry.data:
        try:
            account = await api.async_get_account()
        except SweTrackAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SweTrackApiError as err:
            raise ConfigEntryNotReady(str(err)) from err

        account_id, account_name, account_language = derive_account_identity(
            account.data, entry.data[CONF_API_KEY]
        )
        hass.config_entries.async_update_entry(
            entry,
            data={
                **entry.data,
                CONF_ACCOUNT_ID: account_id,
                CONF_ACCOUNT_NAME: account_name,
                CONF_ACCOUNT_LANGUAGE: account_language,
            },
            unique_id=account_id,
            title=account_name,
        )

    coordinator = SweTrackCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()

    # Register the parent before any platform can add tracker entities.
    account_info = account_device_info(entry)
    # HA 2026.8–2026.10 returns a dict; newer versions require as_dict().
    account_fields = (
        account_info if isinstance(account_info, dict) else account_info.as_dict()
    )
    account_device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        **account_fields,
    )
    coordinator.account_device_id = account_device.id

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a SweTrack config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unloaded


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload after options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clean up persistent Repairs issues when an entry is removed."""
    ir.async_delete_issue(
        hass,
        DOMAIN,
        f"{ISSUE_API_QUOTA_EXHAUSTED}_{entry.entry_id}",
    )
