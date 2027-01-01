"""A small async CalDAV client that speaks to iCloud (and to any server with the same basics)."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import aiohttp

from .const import CALDAV_URL, HISTORY_DAYS, MAX_RESPONSE_BYTES, MAX_RETRY_AFTER

_LOGGER = logging.getLogger(__name__)

NS_D = "DAV:"
NS_C = "urn:ietf:params:xml:ns:caldav"
NS_CS = "http://calendarserver.org/ns/"
NS_IC = "http://apple.com/ns/ical/"

_XML_HEAD = '<?xml version="1.0" encoding="utf-8"?>'
_NAMESPACES = f'xmlns:d="{NS_D}" xmlns:c="{NS_C}" xmlns:cs="{NS_CS}" xmlns:ic="{NS_IC}"'
_XML_HEADERS = {"Content-Type": "application/xml; charset=utf-8"}
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")
_REDIRECTS = (301, 302, 307, 308)
_BUSY = (429, 503)
_THIS_MACHINE = ("127.0.0.1", "localhost", "::1")
_MULTIGET_BATCH = 100  # event files asked for in one request
_MAX_PAGES = 100  # a list of changes that never ends is not followed for ever


class ICloudError(Exception):
    """Something went wrong talking to the calendar server."""


class ICloudAuthError(ICloudError):
    """Wrong Apple ID or app-specific password."""


class ICloudPermissionError(ICloudError):
    """The account may not change this calendar (a read-only shared calendar)."""


class ICloudConflictError(ICloudError):
    """The event was changed somewhere else since it was read."""


class ICloudNotFoundError(ICloudError):
    """The calendar or event does not exist any more."""


class ICloudBusyError(ICloudError):
    """The server asks to be left alone for a while."""

    def __init__(self, message: str, retry_after: float | None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _q(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}"


@dataclass(frozen=True)
class CalendarInfo:
    """One calendar in the account."""

    url: str
    name: str
    color: str | None
    ctag: str | None
    can_write: bool
    sync_token: str | None = None  # where a later "what has changed?" starts from

    @property
    def key(self) -> str:
        """The path, which stays the same even if iCloud moves the account to another server."""
        return urlsplit(self.url).path


@dataclass(frozen=True)
class Resource:
    """One `.ics` file on the server: a series (or single event) with all its changes."""

    url: str
    etag: str
    ics: str


def _normalise_color(value: str | None) -> str | None:
    if value and _COLOR_RE.match(value.strip()):
        return value.strip()[:7].upper()
    return None


def _decode(raw: bytes, charset: str | None) -> str:
    """Bytes that are not valid text become replacement characters instead of an error."""
    try:
        return raw.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def _retry_after(value: str | None) -> float | None:
    """What a Retry-After header asks for, in seconds: it holds a number or a date."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except TypeError, ValueError:
            return None
    return min(max(seconds, 0.0), float(MAX_RETRY_AFTER))


def _parse_multistatus(text: str) -> list[tuple[str, dict[str, ET.Element]]]:
    """Return (href, properties that the server answered with status 200) per response."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as err:
        raise ICloudError("The server sent something that is not valid XML") from err
    out: list[tuple[str, dict[str, ET.Element]]] = []
    for response in root.iter(_q(NS_D, "response")):
        href = (response.findtext(_q(NS_D, "href")) or "").strip()
        props: dict[str, ET.Element] = {}
        for propstat in response.findall(_q(NS_D, "propstat")):
            status = propstat.findtext(_q(NS_D, "status")) or ""
            if "200" not in status.split():
                continue
            prop = propstat.find(_q(NS_D, "prop"))
            if prop is not None:
                for child in prop:
                    props[child.tag] = child
        out.append((href, props))
    return out


def _href_in(text: str, base: str, namespace: str, name: str) -> str | None:
    """The address inside one property of a PROPFIND answer."""
    found = None
    for _href, props in _parse_multistatus(text):
        node = props.get(_q(namespace, name))
        if node is not None and (href := node.findtext(_q(NS_D, "href"))):
            found = urljoin(base, href.strip())
    return found


def _calendars_in(text: str, home: str) -> list[CalendarInfo]:
    """The calendars with events (not reminder lists) in the answer to a PROPFIND on the home."""
    calendars: list[CalendarInfo] = []
    for href, props in _parse_multistatus(text):
        kind = props.get(_q(NS_D, "resourcetype"))
        if kind is None or kind.find(_q(NS_C, "calendar")) is None:
            continue
        components = props.get(_q(NS_C, "supported-calendar-component-set"))
        if (
            components is not None
            and len(components)
            and not any(c.get("name") == "VEVENT" for c in components)
        ):
            continue
        name_node = props.get(_q(NS_D, "displayname"))
        color_node = props.get(_q(NS_IC, "calendar-color"))
        ctag_node = props.get(_q(NS_CS, "getctag"))
        privileges = props.get(_q(NS_D, "current-user-privilege-set"))
        can_write = True
        if privileges is not None:
            granted = {child.tag for privilege in privileges for child in privilege}
            can_write = bool(
                granted & {_q(NS_D, "write-content"), _q(NS_D, "write"), _q(NS_D, "all")}
            )
        token_node = props.get(_q(NS_D, "sync-token"))
        calendars.append(
            CalendarInfo(
                url=urljoin(home, href),
                name=((name_node.text or "").strip() if name_node is not None else "")
                or "Calendar",
                color=_normalise_color(color_node.text if color_node is not None else None),
                ctag=(ctag_node.text or "").strip() if ctag_node is not None else None,
                can_write=can_write,
                sync_token=(
                    (token_node.text or "").strip() or None if token_node is not None else None
                ),
            )
        )
    return calendars


def _resources_in(text: str, calendar_url: str) -> list[Resource]:
    """The event files in the answer to a calendar-query REPORT."""
    resources: list[Resource] = []
    for href, props in _parse_multistatus(text):
        data = props.get(_q(NS_C, "calendar-data"))
        if data is None or not (data.text or "").strip():
            continue
        etag_node = props.get(_q(NS_D, "getetag"))
        resources.append(
            Resource(
                url=urljoin(calendar_url, href),
                etag=(etag_node.text or "").strip() if etag_node is not None else "",
                ics=data.text or "",
            )
        )
    return resources


def _changes_in(text: str, calendar_url: str) -> tuple[list[str], list[str], str, bool]:
    """A sync-collection answer: changed files, removed files, the new mark, and if more follows."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as err:
        raise ICloudError("The server sent something that is not valid XML") from err
    token = (root.findtext(_q(NS_D, "sync-token")) or "").strip()
    if not token:
        raise ICloudError("The server did not say where the next list of changes starts")
    own = urlsplit(calendar_url).path.rstrip("/")
    changed: list[str] = []
    removed: list[str] = []
    more = False
    for response in root.findall(_q(NS_D, "response")):
        url = urljoin(calendar_url, (response.findtext(_q(NS_D, "href")) or "").strip())
        status = (response.findtext(_q(NS_D, "status")) or "").split()
        if urlsplit(url).path.rstrip("/") == own:
            more = more or "507" in status  # the list is cut off: ask again from the mark
        elif "404" in status:
            removed.append(url)
        else:
            changed.append(url)
    return changed, removed, token, more


async def _in_background[T](function: Callable[..., T], *args: Any) -> T:
    """Read a (possibly very large) answer outside the event loop.

    Whatever is wrong with what the server sent becomes the usual error.
    """
    try:
        return await asyncio.get_running_loop().run_in_executor(None, function, *args)
    except ICloudError:
        raise
    except Exception as err:  # noqa: BLE001 - a broken answer must not surface as a crash
        raise ICloudError("The server sent something unexpected") from err


class ICloudClient:
    """CalDAV over aiohttp with Apple ID + app-specific password."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        apple_id: str,
        app_password: str,
        server: str = CALDAV_URL,
    ) -> None:
        self._session = session
        token = base64.b64encode(f"{apple_id}:{app_password}".encode()).decode()
        self._auth = f"Basic {token}"
        self._server = server.rstrip("/")
        parts = urlsplit(self._server)
        self._server_host = parts.hostname
        # Only the tests' stand-in for iCloud, on this machine itself, may be reached without
        # encryption.
        self._plain_origin = (
            (parts.hostname, parts.port)
            if parts.scheme == "http" and parts.hostname in _THIS_MACHINE
            else None
        )
        self._home: str | None = None

    # --- plumbing -----------------------------------------------------------------------------

    def _trusted(self, url: str) -> bool:
        """The password only goes out encrypted, to the configured server and Apple's own hosts."""
        try:
            parts = urlsplit(url)
            host = parts.hostname or ""
            port = parts.port
        except ValueError:
            return False
        if parts.scheme == "https":
            return host == self._server_host or host.endswith(".icloud.com")
        return parts.scheme == "http" and (host, port) == self._plain_origin

    @staticmethod
    async def _read(response: aiohttp.ClientResponse) -> str:
        """The body as text, refusing an answer that is larger than anything reasonable."""
        too_large = ICloudError("The server sent more data than this integration accepts")
        if (response.content_length or 0) > MAX_RESPONSE_BYTES:
            raise too_large
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.content.iter_chunked(64 * 1024):
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise too_large
            chunks.append(chunk)
        return _decode(b"".join(chunks), response.charset)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        body: str | None = None,
        headers: dict[str, str] | None = None,
        ok: tuple[int, ...] = (200, 201, 204, 207),
    ) -> tuple[int, aiohttp.typedefs.LooseHeaders, str]:
        request_headers = {"Authorization": self._auth, **(headers or {})}
        data = body.encode() if body is not None else None
        for _ in range(6):
            if not self._trusted(url):
                raise ICloudError("The server redirected to an address that is not trusted")
            try:
                async with self._session.request(
                    method,
                    url,
                    data=data,
                    headers=request_headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as response:
                    if response.status in _REDIRECTS:
                        location = response.headers.get("Location")
                        if not location:
                            raise ICloudError("The server sent a redirect without an address")
                        url = urljoin(url, location)
                        continue
                    status, response_headers = response.status, response.headers
                    text = await self._read(response) if status in ok else ""
            except (aiohttp.ClientError, TimeoutError, ValueError) as err:
                # Only the kind of error: its text can hold the whole address, and with it the
                # account number.
                raise ICloudError(
                    f"Cannot reach the calendar server ({type(err).__name__})"
                ) from err
            if status in ok:
                return status, response_headers, text
            if status == 401:
                raise ICloudAuthError("Apple ID or app-specific password was refused")
            if status == 403:
                raise ICloudPermissionError("This account may not change that calendar")
            if status == 404:
                raise ICloudNotFoundError(f"{method} answered that it was not found")
            if status in (409, 412):
                raise ICloudConflictError("The event was changed somewhere else")
            if status in _BUSY:
                raise ICloudBusyError(
                    f"{method} answered {status}: the server asks to wait",
                    _retry_after(response_headers.get("Retry-After")),
                )
            raise ICloudError(f"{method} answered {status}")
        raise ICloudError("Too many redirects")

    # --- discovery ----------------------------------------------------------------------------

    async def async_discover_home(self) -> str:
        """Find the URL that holds all of the account's calendars."""
        if self._home:
            return self._home
        body = (
            f"{_XML_HEAD}<d:propfind {_NAMESPACES}><d:prop>"
            "<d:current-user-principal/></d:prop></d:propfind>"
        )
        root_url = f"{self._server}/"
        _, _, text = await self._request(
            "PROPFIND", root_url, body=body, headers={**_XML_HEADERS, "Depth": "0"}
        )
        principal = await _in_background(_href_in, text, root_url, NS_D, "current-user-principal")
        if principal is None:
            raise ICloudError("The server did not tell who the user is")
        body = (
            f"{_XML_HEAD}<d:propfind {_NAMESPACES}><d:prop>"
            "<c:calendar-home-set/></d:prop></d:propfind>"
        )
        _, _, text = await self._request(
            "PROPFIND", principal, body=body, headers={**_XML_HEADERS, "Depth": "0"}
        )
        home = await _in_background(_href_in, text, principal, NS_C, "calendar-home-set")
        if home is None:
            raise ICloudError("The server did not tell where the calendars are")
        self._home = home
        return home

    async def async_get_calendars(self) -> list[CalendarInfo]:
        """All calendars with events (not reminder lists), including the ones shared with you."""
        home = await self.async_discover_home()
        body = (
            f"{_XML_HEAD}<d:propfind {_NAMESPACES}><d:prop>"
            "<d:resourcetype/><d:displayname/><ic:calendar-color/><cs:getctag/>"
            "<c:supported-calendar-component-set/><d:current-user-privilege-set/><d:sync-token/>"
            "</d:prop></d:propfind>"
        )
        _, _, text = await self._request(
            "PROPFIND", home, body=body, headers={**_XML_HEADERS, "Depth": "1"}
        )
        return await _in_background(_calendars_in, text, home)

    # --- events -------------------------------------------------------------------------------

    async def async_get_resources(self, calendar_url: str) -> list[Resource]:
        """Download every event file in a calendar (back to HISTORY_DAYS ago)."""
        start = (datetime.now(UTC) - timedelta(days=HISTORY_DAYS)).strftime("%Y%m%dT%H%M%SZ")
        body = (
            f"{_XML_HEAD}<c:calendar-query {_NAMESPACES}><d:prop><d:getetag/>"
            "<c:calendar-data/></d:prop><c:filter>"
            '<c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT">'
            f'<c:time-range start="{start}"/></c:comp-filter></c:comp-filter>'
            "</c:filter></c:calendar-query>"
        )
        _, _, text = await self._request(
            "REPORT", calendar_url, body=body, headers={**_XML_HEADERS, "Depth": "1"}
        )
        return await _in_background(_resources_in, text, calendar_url)

    async def async_get_changes(
        self, calendar_url: str, token: str
    ) -> tuple[list[str], list[str], str]:
        """Which event files have changed or gone since `token`, and the mark for next time."""
        changed: dict[str, bool] = {}  # url -> still there; the last word about a file counts
        for _ in range(_MAX_PAGES):
            body = (
                f"{_XML_HEAD}<d:sync-collection {_NAMESPACES}>"
                f"<d:sync-token>{escape(token)}</d:sync-token><d:sync-level>1</d:sync-level>"
                "<d:prop><d:getetag/></d:prop></d:sync-collection>"
            )
            _, _, text = await self._request(
                "REPORT", calendar_url, body=body, headers={**_XML_HEADERS, "Depth": "0"}
            )
            there, gone, token, more = await _in_background(_changes_in, text, calendar_url)
            changed.update(dict.fromkeys(there, True))
            changed.update(dict.fromkeys(gone, False))
            if not more:
                return (
                    [url for url, present in changed.items() if present],
                    [url for url, present in changed.items() if not present],
                    token,
                )
        raise ICloudError("The list of changes does not end")

    async def async_get_listed(self, calendar_url: str, urls: list[str]) -> list[Resource]:
        """Download just these event files of a calendar."""
        resources: list[Resource] = []
        for first in range(0, len(urls), _MULTIGET_BATCH):
            hrefs = "".join(
                f"<d:href>{escape(urlsplit(url).path)}</d:href>"
                for url in urls[first : first + _MULTIGET_BATCH]
            )
            body = (
                f"{_XML_HEAD}<c:calendar-multiget {_NAMESPACES}><d:prop><d:getetag/>"
                f"<c:calendar-data/></d:prop>{hrefs}</c:calendar-multiget>"
            )
            _, _, text = await self._request(
                "REPORT", calendar_url, body=body, headers={**_XML_HEADERS, "Depth": "1"}
            )
            resources += await _in_background(_resources_in, text, calendar_url)
        return resources

    async def async_get_resource(self, url: str) -> Resource:
        _, headers, text = await self._request("GET", url, ok=(200,))
        return Resource(url=url, etag=str(headers.get("ETag", "")), ics=text)

    async def async_put(
        self, url: str, ics: str, *, etag: str | None = None, create: bool = False
    ) -> None:
        """Create a new event file, or replace one (only if it is still the version we read)."""
        headers = {"Content-Type": "text/calendar; charset=utf-8"}
        if create:
            headers["If-None-Match"] = "*"
        elif etag:
            headers["If-Match"] = etag
        else:
            # Without the version mark the server would overwrite whatever is there now.
            raise ICloudError("Not saved: the version of the event on the server is not known")
        await self._request("PUT", url, body=ics, headers=headers, ok=(200, 201, 204))

    async def async_delete(self, url: str, *, etag: str | None) -> None:
        """Delete an event file. Without `etag` whatever is there goes: only for our own new file."""
        headers = {"If-Match": etag} if etag else {}
        await self._request("DELETE", url, headers=headers, ok=(200, 202, 204))
