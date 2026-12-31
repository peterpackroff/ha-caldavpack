"""Keeps a local copy of the iCloud calendars and writes changes back."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import timedelta
from typing import Any

from homeassistant.components.calendar import CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from icalendar import Calendar

from . import ics
from .client import (
    CalendarInfo,
    ICloudAuthError,
    ICloudClient,
    ICloudConflictError,
    ICloudError,
    ICloudNotFoundError,
    ICloudPermissionError,
    Resource,
)
from .const import (
    CONF_CALENDARS,
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    UPCOMING_DAYS,
)

_LOGGER = logging.getLogger(__name__)

# Also in strings.json and translations/ (exceptions → split_half_saved).
SPLIT_HALF_SAVED = (
    "The change was only partly saved, so the events from this date on may now appear twice. "
    "Nothing was lost. Check the calendar: if they appear twice, delete the old ones from "
    'this date on ("This and all future events").'
)


def _refused(error: ICloudError) -> bool:
    """A clear no from the server: the write was certainly not carried out.

    Anything else (a timeout, a server error) may have been saved all the same.
    """
    return isinstance(
        error,
        ICloudAuthError | ICloudConflictError | ICloudNotFoundError | ICloudPermissionError,
    )


@dataclasses.dataclass
class CalendarState:
    """Everything known about one calendar."""

    info: CalendarInfo
    resources: dict[str, Resource]
    parsed: dict[str, Calendar]
    uids: dict[str, str]
    upcoming: list[CalendarEvent]


def _parse_resources(
    resources: list[Resource],
) -> tuple[dict[str, Resource], dict[str, Calendar], dict[str, str]]:
    by_url: dict[str, Resource] = {}
    parsed: dict[str, Calendar] = {}
    uids: dict[str, str] = {}
    for resource in resources:
        calendar = ics.parse(resource.ics)
        if calendar is None or (uid := ics.calendar_uid(calendar)) is None:
            continue
        by_url[resource.url] = resource
        parsed[resource.url] = calendar
        uids[uid] = resource.url
    return by_url, parsed, uids


def compute_upcoming(parsed: dict[str, Calendar]) -> list[CalendarEvent]:
    """Events that are running now or start within the next UPCOMING_DAYS, earliest first."""
    now = dt_util.now()
    found: list[CalendarEvent] = []
    for calendar in parsed.values():
        found.extend(
            event
            for event in ics.occurrences(
                calendar, now - timedelta(days=1), now + timedelta(days=UPCOMING_DAYS)
            )
            if event.end_datetime_local > now
        )
    found.sort(key=lambda event: (event.start_datetime_local, event.end_datetime_local))
    return found[:200]


class ICloudCoordinator(DataUpdateCoordinator[dict[str, CalendarState]]):
    """One per Apple ID. Data is keyed by the calendar's path on the server."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: ICloudClient) -> None:
        interval = int(entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=interval),
        )
        self.client = client
        self.all_calendars: list[CalendarInfo] = []
        self._locks: dict[str, asyncio.Lock] = {}

    # --- reading ------------------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, CalendarState]:
        try:
            calendars = await self.client.async_get_calendars()
        except ICloudAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ICloudError as err:
            raise UpdateFailed(str(err)) from err
        self.all_calendars = calendars

        wanted = set(self.config_entry.options.get(CONF_CALENDARS) or [])
        previous = self.data or {}
        result: dict[str, CalendarState] = {}
        for info in calendars:
            if wanted and info.key not in wanted:
                continue
            old = previous.get(info.key)
            if old is not None and info.ctag and old.info.ctag == info.ctag:
                result[info.key] = dataclasses.replace(old, info=info)
                continue
            try:
                resources = await self.client.async_get_resources(info.url)
            except ICloudAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except ICloudError as err:
                _LOGGER.warning("Could not read calendar %s: %s", info.name, err)
                if old is not None:
                    result[info.key] = dataclasses.replace(old, info=info)
                continue
            by_url, parsed, uids = await self.hass.async_add_executor_job(
                _parse_resources, resources
            )
            result[info.key] = CalendarState(info, by_url, parsed, uids, [])
        # What is "next" changes with the clock even when nothing on the server did.
        for state in result.values():
            state.upcoming = await self.hass.async_add_executor_job(compute_upcoming, state.parsed)
        return result

    async def async_events_between(self, key: str, start: Any, end: Any) -> list[CalendarEvent]:
        """Every occurrence in [start, end) of one calendar, expanded from the local copy."""
        state = (self.data or {}).get(key)
        if state is None:
            return []

        def _expand() -> list[CalendarEvent]:
            events: list[CalendarEvent] = []
            for calendar in list(state.parsed.values()):
                events.extend(ics.occurrences(calendar, start, end))
            events.sort(key=lambda event: event.start_datetime_local)
            return events

        return await self.hass.async_add_executor_job(_expand)

    # --- writing ------------------------------------------------------------------------------

    def _lock(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())

    def _writable(self, key: str) -> CalendarState:
        state = (self.data or {}).get(key)
        if state is None:
            raise HomeAssistantError("The calendar is not available right now")
        if not state.info.can_write:
            raise HomeAssistantError(
                "This calendar is shared with you as read-only and cannot be changed"
            )
        return state

    async def _write(self, key: str, action: Any) -> None:
        """Run a change, turn server errors into messages, and bring the local copy up to date."""
        try:
            await action()
        except ICloudConflictError as err:
            await self.async_request_refresh()
            raise HomeAssistantError(
                "The event was changed on another device. It has been reloaded: try again."
            ) from err
        except ICloudNotFoundError as err:
            await self.async_request_refresh()
            raise HomeAssistantError("The event no longer exists.") from err
        except ICloudPermissionError as err:
            raise HomeAssistantError(
                "iCloud refused the change: you may only read this calendar."
            ) from err
        except ICloudError as err:
            raise HomeAssistantError(f"iCloud could not save the change: {err}") from err

    async def _reload_resources(self, key: str, changed: list[str], removed: list[str]) -> None:
        """Fetch the files that changed (and drop those that are gone) without a full download."""
        state = self.data[key]
        resources = dict(state.resources)
        for url in removed:
            resources.pop(url, None)
        for url in changed:
            resources[url] = await self.client.async_get_resource(url)
        by_url, parsed, uids = await self.hass.async_add_executor_job(
            _parse_resources, list(resources.values())
        )
        # The server's own change counter moved too; leave ours stale on purpose so the next
        # check downloads the calendar again and also picks up edits from other devices.
        new_state = CalendarState(state.info, by_url, parsed, uids, [])
        new_state.upcoming = await self.hass.async_add_executor_job(compute_upcoming, parsed)
        self.async_set_updated_data({**self.data, key: new_state})

    def _resource_for(self, state: CalendarState, uid: str) -> Resource:
        url = state.uids.get(uid)
        if url is None or url not in state.resources:
            raise HomeAssistantError("The event was not found. Reload the calendar and try again.")
        return state.resources[url]

    async def async_create_event(self, key: str, fields: dict[str, Any]) -> None:
        state = self._writable(key)
        uid, text = ics.new_event(fields)
        url = f"{state.info.url}{uid}.ics"

        async def action() -> None:
            await self.client.async_put(url, text, create=True)
            await self._reload_resources(key, [url], [])

        async with self._lock(key):
            await self._write(key, action)
        self._expire_ctag(key)

    async def async_delete_event(
        self, key: str, uid: str, recurrence_id: str | None, recurrence_range: str | None
    ) -> None:
        state = self._writable(key)
        resource = self._resource_for(state, uid)
        calendar = ics.parse(resource.ics)
        if calendar is None:
            raise HomeAssistantError("The event could not be read")
        whole = ics.delete_event(calendar, recurrence_id, recurrence_range)

        async def action() -> None:
            if whole:
                await self.client.async_delete(resource.url, etag=resource.etag or None)
                await self._reload_resources(key, [], [resource.url])
            else:
                await self.client.async_put(
                    resource.url, ics.serialise(calendar), etag=resource.etag or None
                )
                await self._reload_resources(key, [resource.url], [])

        async with self._lock(key):
            await self._write(key, action)
        self._expire_ctag(key)

    async def async_update_event(
        self,
        key: str,
        uid: str,
        fields: dict[str, Any],
        recurrence_id: str | None,
        recurrence_range: str | None,
    ) -> None:
        state = self._writable(key)
        resource = self._resource_for(state, uid)
        calendar = ics.parse(resource.ics)
        if calendar is None:
            raise HomeAssistantError("The event could not be read")
        successor = ics.update_event(calendar, fields, recurrence_id, recurrence_range)

        async def action() -> None:
            changed = [resource.url]
            new_url = None
            if successor is not None:
                # The new series first. If it cannot be created, nothing has changed; the other
                # way round a failure would leave the old series cut short and its future
                # events gone.
                new_url = f"{state.info.url}{ics.calendar_uid(successor)}.ics"
                try:
                    await self.client.async_put(new_url, ics.serialise(successor), create=True)
                except ICloudError as err:
                    if not _refused(err):
                        await self._take_back(new_url)
                    raise
                changed.append(new_url)
            try:
                await self.client.async_put(
                    resource.url, ics.serialise(calendar), etag=resource.etag or None
                )
            except ICloudError as err:
                if new_url is None or not await self._settle_split(
                    resource, calendar, new_url, err
                ):
                    raise
            await self._reload_resources(key, changed, [])

        async with self._lock(key):
            await self._write(key, action)
        self._expire_ctag(key)

    async def _take_back(self, url: str) -> bool:
        """Delete a file this change created. True when it is certainly not on the server."""
        try:
            await self.client.async_delete(url)
        except ICloudNotFoundError:
            return True
        except ICloudError:
            return False
        return True

    async def _settle_split(
        self, resource: Resource, shortened: Calendar, new_url: str, error: ICloudError
    ) -> bool:
        """The new series is saved, but saving the shortened old one failed: find out where we are.

        True when the old series was saved after all. False when the new series was taken away
        again, so that nothing has changed. When neither is certain, both are left in place and
        the user is told: events that appear twice can be deleted, lost ones cannot be brought
        back.
        """
        untouched = _refused(error)
        if not untouched:
            try:
                current = await self.client.async_get_resource(resource.url)
            except ICloudError:
                current = None
            if current is not None:
                if resource.etag and current.etag == resource.etag:
                    untouched = True
                else:
                    saved = await self.hass.async_add_executor_job(ics.parse, current.ics)
                    if saved is not None and ics.same_rule(saved, shortened):
                        return True
        if untouched and await self._take_back(new_url):
            return False
        _LOGGER.warning(
            "A series was split in two, but the old part could not be shortened: "
            "its events may appear twice"
        )
        await self.async_request_refresh()
        raise HomeAssistantError(
            SPLIT_HALF_SAVED, translation_domain=DOMAIN, translation_key="split_half_saved"
        ) from error

    def _expire_ctag(self, key: str) -> None:
        """Forget the server's change counter so the next check re-downloads this calendar."""
        if self.data and key in self.data:
            state = self.data[key]
            state.info = dataclasses.replace(state.info, ctag=None)
