"""Keeps a local copy of the iCloud calendars and writes changes back."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from urllib.parse import unquote, urlsplit

from homeassistant.components.calendar import CalendarEvent
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import translation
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
    FULL_READ_SECONDS,
    MAX_RETRY_AFTER,
    UPCOMING_DAYS,
)

_LOGGER = logging.getLogger(__name__)


class _SplitHalfSaved(ICloudError):
    """The new series of a split is saved, and the old one may or may not be shortened."""


def _refused(error: ICloudError) -> bool:
    """A clear no from the server: the write was certainly not carried out.

    Anything else (a timeout, a server error) may have been saved all the same.
    """
    return isinstance(
        error,
        ICloudAuthError | ICloudConflictError | ICloudNotFoundError | ICloudPermissionError,
    )


def _update_failed(error: ICloudError) -> UpdateFailed:
    """A failed check. When the server asked for a pause, the next check waits that long."""
    return UpdateFailed(str(error), retry_after=getattr(error, "retry_after", None))


def _event_url(calendar_url: str, uid: str) -> str:
    """Where a new event file goes. A calendar's address does not always end with a slash."""
    return f"{calendar_url.rstrip('/')}/{uid}.ics"


@dataclasses.dataclass
class CalendarState:
    """Everything known about one calendar."""

    info: CalendarInfo
    resources: dict[str, Resource]
    parsed: dict[str, Calendar]
    uids: dict[str, str]
    upcoming: list[CalendarEvent]
    failed: bool = False  # the last attempt to read it did not work: shown as unavailable
    sync_token: str | None = None  # the copy holds everything up to this mark
    read_at: float = 0.0  # when everything was last read (time.monotonic)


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


def _path(url: str) -> str:
    """A file's address in a form that compares equal however the server happens to write it."""
    return unquote(urlsplit(url).path)


def _merged(
    old: CalendarState, changed: list[Resource], removed: list[str]
) -> tuple[dict[str, Resource], dict[str, Calendar], dict[str, str]]:
    """The copy of a calendar with only the changed files read again."""
    resources, parsed, uids = _parse_resources(changed)
    replaced = {_path(url) for url in removed} | {_path(resource.url) for resource in changed}
    for url, calendar in old.parsed.items():
        uid = ics.calendar_uid(calendar)
        if _path(url) in replaced or uid in uids:
            continue
        resources[url] = old.resources[url]
        parsed[url] = calendar
        uids[uid] = url
    return resources, parsed, uids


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


def _parsed(text: str) -> Calendar:
    calendar = ics.parse(text)
    if calendar is None:
        raise ValueError("The event could not be read")
    return calendar


def _deleted(text: str, recurrence_id: str | None, recurrence_range: str | None) -> str | None:
    """An event file after a delete. None when the whole file has to go."""
    calendar = _parsed(text)
    if ics.delete_event(calendar, recurrence_id, recurrence_range):
        return None
    return ics.serialise(calendar)


def _updated(
    text: str, fields: dict[str, Any], recurrence_id: str | None, recurrence_range: str | None
) -> tuple[Calendar, str, str | None, str | None]:
    """An event file after a change, and the id and text of the new series if it was split."""
    calendar = _parsed(text)
    successor = ics.update_event(calendar, fields, recurrence_id, recurrence_range)
    if successor is None:
        return calendar, ics.serialise(calendar), None, None
    return calendar, ics.serialise(calendar), ics.calendar_uid(successor), ics.serialise(successor)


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
        # One lock around reading and writing: a check that began before a change must not
        # finish after it and bring the old events (and their old version marks) back.
        self._lock = asyncio.Lock()
        self._failures = 0
        # calendars that could not be read: how often in a row, and when to try again
        self._unread: dict[str, tuple[int, float]] = {}

    # --- reading ------------------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, CalendarState]:
        try:
            async with self._lock:
                result = await self._check()
        except UpdateFailed as err:
            self._failures += 1
            if err.retry_after is None and self._failures > 1 and self.update_interval:
                # Errors keep coming: wait twice as long before each new try.
                wait = self.update_interval.total_seconds() * 2 ** min(self._failures - 1, 10)
                err.retry_after = min(wait, MAX_RETRY_AFTER)
            raise
        self._failures = 0
        return result

    async def _check(self) -> dict[str, CalendarState]:
        try:
            calendars = await self.client.async_get_calendars()
        except ICloudAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ICloudError as err:
            raise _update_failed(err) from err
        self.all_calendars = calendars

        wanted = set(self.config_entry.options.get(CONF_CALENDARS) or [])
        previous = self.data or {}
        result: dict[str, CalendarState] = {}
        for info in calendars:
            if wanted and info.key not in wanted:
                continue
            old = previous.get(info.key)
            if old is not None and not old.failed and info.ctag and old.info.ctag == info.ctag:
                result[info.key] = dataclasses.replace(old, info=info)
                continue
            if old is not None and old.failed and time.monotonic() < self._unread_until(info.key):
                result[info.key] = dataclasses.replace(old, info=info)
                continue
            if (changed := await self._changed(old, info)) is not None:
                result[info.key] = changed
                continue
            read_at = time.monotonic()
            try:
                resources = await self.client.async_get_resources(info.url)
            except ICloudAuthError as err:
                raise ConfigEntryAuthFailed(str(err)) from err
            except ICloudError as err:
                if getattr(err, "retry_after", None) is not None:
                    # The server asks for a pause: stop asking, for every calendar.
                    raise _update_failed(err) from err
                # The calendar shows as unavailable until it can be read again; what was known
                # about it is kept, and the next check tries again. No name in the log.
                if old is None or not old.failed:
                    _LOGGER.warning(
                        "Could not read one of the calendars; it is unavailable for now: %s", err
                    )
                self._could_not_read(info.key)
                result[info.key] = (
                    dataclasses.replace(old, info=info, failed=True)
                    if old is not None
                    else CalendarState(info, {}, {}, {}, [], failed=True)
                )
                continue
            by_url, parsed, uids = await self.hass.async_add_executor_job(
                _parse_resources, resources
            )
            self._unread.pop(info.key, None)
            result[info.key] = CalendarState(
                info, by_url, parsed, uids, [], sync_token=info.sync_token, read_at=read_at
            )
        # What is "next" changes with the clock even when nothing on the server did.
        for state in result.values():
            state.upcoming = await self.hass.async_add_executor_job(compute_upcoming, state.parsed)
        return result

    def _unread_until(self, key: str) -> float:
        return self._unread.get(key, (0, 0.0))[1]

    def _could_not_read(self, key: str) -> None:
        """The first time it is tried again at the next check, then with longer and longer pauses."""
        times = self._unread.get(key, (0, 0.0))[0] + 1
        wait = 0.0
        if times > 1 and self.update_interval:
            wait = self.update_interval.total_seconds() * 2 ** min(times - 1, 10)
        self._unread[key] = (times, time.monotonic() + min(wait, MAX_RETRY_AFTER))

    async def _changed(self, old: CalendarState | None, info: CalendarInfo) -> CalendarState | None:
        """The calendar brought up to date with only what changed; None to read all of it."""
        if (
            old is None
            or old.failed
            or not old.sync_token
            or time.monotonic() - old.read_at >= FULL_READ_SECONDS
        ):
            return None
        try:
            there, removed, token = await self.client.async_get_changes(info.url, old.sync_token)
            files = await self.client.async_get_listed(info.url, there) if there else []
        except ICloudAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except ICloudError as err:
            if getattr(err, "retry_after", None) is not None:
                raise _update_failed(err) from err
            # a mark the server no longer knows, among other things
            _LOGGER.debug("Could not fetch only the changes, reading everything: %s", err)
            return None
        if {_path(url) for url in there} - {_path(resource.url) for resource in files}:
            return None
        resources, parsed, uids = await self.hass.async_add_executor_job(
            _merged, old, files, removed
        )
        return dataclasses.replace(
            old,
            info=info,
            resources=resources,
            parsed=parsed,
            uids=uids,
            upcoming=[],
            sync_token=token,
        )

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

    async def _error(self, key: str) -> HomeAssistantError:
        """An error in the language Home Assistant is set to (the texts are in translations/)."""
        texts = await translation.async_get_translations(
            self.hass, self.hass.config.language, "exceptions", [DOMAIN]
        )
        message = texts.get(f"component.{DOMAIN}.exceptions.{key}.message") or key
        return HomeAssistantError(message, translation_domain=DOMAIN, translation_key=key)

    async def _edit[T](self, function: Callable[..., T], *args: Any) -> T:
        """Work out a change outside the event loop. Whatever goes wrong is one normal error."""
        try:
            return await self.hass.async_add_executor_job(function, *args)
        except Exception as err:  # noqa: BLE001 - unexpected dates or content in an event
            _LOGGER.debug("An event could not be changed (%s)", type(err).__name__)
            raise await self._error("cannot_change") from err

    async def _write(self, key: str, action: Callable[[CalendarState], Awaitable[None]]) -> None:
        """Run a change, turn server errors into messages, and bring the local copy up to date."""
        try:
            async with self._lock:
                state = (self.data or {}).get(key)
                if state is None or state.failed:
                    raise await self._error("not_available")
                if not state.info.can_write:
                    raise await self._error("read_only")
                await action(state)
        except _SplitHalfSaved as err:
            _LOGGER.warning(
                "A series was split in two, but the old part could not be shortened: "
                "its events may appear twice"
            )
            await self.async_request_refresh()
            raise await self._error("split_half_saved") from err
        except ICloudConflictError as err:
            await self.async_request_refresh()
            raise await self._error("changed_elsewhere") from err
        except ICloudNotFoundError as err:
            await self.async_request_refresh()
            raise await self._error("event_gone") from err
        except ICloudPermissionError as err:
            raise await self._error("refused") from err
        except ICloudError as err:
            _LOGGER.warning("iCloud could not save a change: %s", err)
            raise await self._error("could_not_save") from err

    async def _current(self, state: CalendarState, uid: str) -> Resource:
        """The file an event is in, with the version mark that a safe save needs."""
        url = state.uids.get(uid)
        if url is None or url not in state.resources:
            raise await self._error("not_found")
        resource = state.resources[url]
        if resource.etag:
            return resource
        # Without the mark a save would overwrite whatever another device has changed since.
        # Read the file again: that gives its mark, and the newest content to change.
        resource = await self.client.async_get_resource(url)
        if not resource.etag:
            raise await self._error("no_version")
        return resource

    async def _written(self, key: str, written: dict[str, str], removed: list[str]) -> None:
        """Bring the local copy up to date after a change that the server has accepted.

        The saved files are read back for their new version marks. If that fails the change is
        saved all the same, so it is no error (a second try would make the event twice): what
        was sent is kept without a mark, and the next check fetches it (the server counts it as changed).
        """
        state = self.data[key]
        resources = dict(state.resources)
        for url in removed:
            resources.pop(url, None)
        for url, text in written.items():
            try:
                resources[url] = await self.client.async_get_resource(url)
            except ICloudError as err:
                _LOGGER.debug("A saved event could not be read back: %s", err)
                resources[url] = Resource(url=url, etag="", ics=text)
        by_url, parsed, uids = await self.hass.async_add_executor_job(
            _parse_resources, list(resources.values())
        )
        # The server's own change counter moved too; forget ours so that the next check
        # asks what has changed and also picks up edits from other devices.
        info = dataclasses.replace(state.info, ctag=None)
        new_state = dataclasses.replace(
            state, info=info, resources=by_url, parsed=parsed, uids=uids, upcoming=[]
        )
        new_state.upcoming = await self.hass.async_add_executor_job(compute_upcoming, parsed)
        self.async_set_updated_data({**self.data, key: new_state})

    async def _exists(self, url: str) -> bool:
        try:
            await self.client.async_get_resource(url)
        except ICloudError:
            return False
        return True

    async def async_create_event(self, key: str, fields: dict[str, Any]) -> None:
        async def action(state: CalendarState) -> None:
            uid, text = await self._edit(ics.new_event, fields)
            url = _event_url(state.info.url, uid)
            try:
                await self.client.async_put(url, text, create=True)
            except ICloudError as err:
                # No clear refusal (a timeout, a server error): it may have been saved all the
                # same, and a second try would then make the event twice.
                if _refused(err) or not await self._exists(url):
                    raise
            await self._written(key, {url: text}, [])

        await self._write(key, action)

    async def async_delete_event(
        self, key: str, uid: str, recurrence_id: str | None, recurrence_range: str | None
    ) -> None:
        async def action(state: CalendarState) -> None:
            resource = await self._current(state, uid)
            text = await self._edit(_deleted, resource.ics, recurrence_id, recurrence_range)
            if text is None:
                await self.client.async_delete(resource.url, etag=resource.etag)
                await self._written(key, {}, [resource.url])
            else:
                await self.client.async_put(resource.url, text, etag=resource.etag)
                await self._written(key, {resource.url: text}, [])

        await self._write(key, action)

    async def async_update_event(
        self,
        key: str,
        uid: str,
        fields: dict[str, Any],
        recurrence_id: str | None,
        recurrence_range: str | None,
    ) -> None:
        async def action(state: CalendarState) -> None:
            resource = await self._current(state, uid)
            shortened, text, new_uid, new_text = await self._edit(
                _updated, resource.ics, fields, recurrence_id, recurrence_range
            )
            written = {resource.url: text}
            new_url = None
            if new_uid is not None and new_text is not None:
                # The new series first. If it cannot be created, nothing has changed; the other
                # way round a failure would leave the old series cut short and its future
                # events gone.
                new_url = _event_url(state.info.url, new_uid)
                try:
                    await self.client.async_put(new_url, new_text, create=True)
                except ICloudError as err:
                    if not _refused(err):
                        await self._take_back(new_url)
                    raise
                written[new_url] = new_text
            try:
                await self.client.async_put(resource.url, text, etag=resource.etag)
            except ICloudError as err:
                if new_url is None or not await self._settle_split(
                    resource, shortened, new_url, err
                ):
                    raise
            await self._written(key, written, [])

        await self._write(key, action)

    async def _take_back(self, url: str) -> bool:
        """Delete a file this change created. True when it is certainly not on the server."""
        try:
            await self.client.async_delete(url, etag=None)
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
        raise _SplitHalfSaved from error
