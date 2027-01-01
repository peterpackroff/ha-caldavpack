"""Run against a real Home Assistant in Docker, with a fake iCloud server. Nothing real is touched."""

import asyncio
import json
import logging
import re
import sys
import tempfile
import threading
import unittest
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from custom_components.icloud_calendar import client as caldav
from custom_components.icloud_calendar import config_flow, coordinator, ics
from custom_components.icloud_calendar.const import DOMAIN
from fake_icloud import HOME, FakeICloud, vevent, wrap
from homeassistant import bootstrap, loader
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.components.calendar import CalendarEvent
from homeassistant.components.calendar.const import DATA_COMPONENT as CALENDAR_DATA
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from homeassistant.util.package import is_installed
from icalendar import Calendar

TZ = ZoneInfo("Europe/Copenhagen")
BASE_URL = "http://127.0.0.1:18123"
MARCH = (datetime(2027, 3, 1, tzinfo=TZ), datetime(2027, 4, 1, tzinfo=TZ))
CPH = "TZID=Europe/Copenhagen"


FOLDER = Path(coordinator.__file__).parent
CREATE = {
    "type": "calendar/event/create",
    "entity_id": "calendar.familie",
    "event": {
        "dtstart": "2027-03-05T18:00:00+01:00",
        "dtend": "2027-03-05T19:00:00+01:00",
        "summary": "Fredagsmad",
    },
}


def at(day, hour=0, minute=0, month=3):
    return datetime(2027, month, day, hour, minute, tzinfo=TZ)


def text_of(key, language="en"):
    """An error text as the integration's own translation file has it."""
    texts = json.loads((FOLDER / f"translations/{language}.json").read_text(encoding="utf-8"))
    return texts["exceptions"][key]["message"]


def seed(server: FakeICloud) -> None:
    server.add_calendar("ellen", "Ellen")
    server.add_calendar("familie", "Familie", color="#1BADF8FF")
    server.add_calendar("astrid", "Astrid", color="#63DA38FF", writable=False)
    server.add_calendar("reminders", "Påmindelser", components=("VTODO",))
    server.put(
        "ellen",
        "dentist",
        wrap(
            vevent(
                "dentist",
                "Tandlæge",
                f"DTSTART;{CPH}:20270310T100000",
                f"DTEND;{CPH}:20270310T110000",
                "DESCRIPTION:Bring kort",
                "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\nDESCRIPTION:Alarm\r\nEND:VALARM",
            )
        ),
    )
    server.put(
        "ellen",
        "holiday",
        wrap(
            vevent("holiday", "Ferie", "DTSTART;VALUE=DATE:20270315", "DTEND;VALUE=DATE:20270318")
        ),
    )
    server.put(
        "ellen",
        "swim",
        wrap(
            vevent(
                "swim",
                "Svømning",
                f"DTSTART;{CPH}:20270302T160000",
                f"DTEND;{CPH}:20270302T170000",
                "RRULE:FREQ=WEEKLY;BYDAY=TU",
            )
        ),
    )
    server.put(
        "ellen",
        "course",
        wrap(
            vevent(
                "course",
                "Kursus",
                f"DTSTART;{CPH}:20270303T090000",
                f"DTEND;{CPH}:20270303T100000",
                "RRULE:FREQ=WEEKLY;COUNT=4;BYDAY=WE",
            )
        ),
    )
    server.put(
        "astrid",
        "school",
        wrap(
            vevent(
                "school", "Skole", f"DTSTART;{CPH}:20270304T080000", f"DTEND;{CPH}:20270304T140000"
            )
        ),
    )


class HaCase(unittest.IsolatedAsyncioTestCase):
    """A real Home Assistant (frontend, HTTP, calendar, auth, storage) plus a fake iCloud."""

    async def asyncSetUp(self):
        self.server = FakeICloud()
        seed(self.server)
        url = await self.server.start()
        patcher = patch.object(config_flow, "CALDAV_URL", url)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.temp = tempfile.TemporaryDirectory()
        self.hass = HomeAssistant(self.temp.name)
        self.hass.loop.set_debug(False)
        loader.async_setup(self.hass)
        config = {
            "homeassistant": {
                "name": "Test",
                "time_zone": "Europe/Copenhagen",
                "latitude": 55.0,
                "longitude": 12.0,
                "elevation": 0,
                "unit_system": "metric",
                "country": "DK",
            },
            "persistent_notification": {},
            "calendar": {},
            "frontend": {},
            "http": {"server_port": 18123},
        }
        self.assertIsNotNone(await bootstrap.async_from_config_dict(config, self.hass))
        await self.hass.async_start()
        await self.hass.async_block_till_done()
        owner = await self.hass.auth.async_create_user("Owner", group_ids=[GROUP_ID_ADMIN])
        refresh = await self.hass.auth.async_create_refresh_token(owner, "http://127.0.0.1/")
        self.token = self.hass.auth.async_create_access_token(refresh)

    async def asyncTearDown(self):
        await self.hass.async_stop()
        await self.server.stop()
        self.temp.cleanup()

    # --- helpers ------------------------------------------------------------------------------

    async def add_account(self, password=None, flow_id=None):
        if flow_id is None:
            result = await self.hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "user"}
            )
            self.assertEqual(result["step_id"], "user")
            flow_id = result["flow_id"]
        result = await self.hass.config_entries.flow.async_configure(
            flow_id,
            {"apple_id": "Family@Example.com", "app_password": password or self.server.password},
        )
        if result["type"] == "create_entry":
            self.entry = result["result"]
            await self.hass.async_block_till_done()
        return result

    async def ready(self):
        result = await self.add_account()
        self.assertEqual(result["type"], "create_entry")
        return self.entry

    def entity(self, entity_id):
        return self.hass.data[CALENDAR_DATA].get_entity(entity_id)

    async def events(self, entity_id, window=MARCH):
        return await self.entity(entity_id).async_get_events(self.hass, *window)

    async def ws(self, message):
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(f"{BASE_URL}/api/websocket") as ws:
                self.assertEqual((await ws.receive_json())["type"], "auth_required")
                await ws.send_json({"type": "auth", "access_token": self.token})
                self.assertEqual((await ws.receive_json())["type"], "auth_ok")
                await ws.send_json({"id": 1, **message})
                return await ws.receive_json()

    async def ws_ok(self, message):
        reply = await self.ws(message)
        self.assertTrue(reply["success"], reply)
        await self.hass.async_block_till_done()
        return reply

    def server_events(self, slug):
        """Every VEVENT on the fake server for one calendar, with its file name."""
        found = []
        for name in self.server.files(slug):
            for component in Calendar.from_ical(self.server.ics(slug, name[:-4])).walk("VEVENT"):
                found.append((name, component))
        return found

    @staticmethod
    def titles(events):
        return sorted((e.start_datetime_local, e.summary) for e in events)


class LoginTests(HaCase):
    async def test_wrong_password_is_refused_and_right_one_creates_the_account(self):
        result = await self.add_account("not-the-password")
        self.assertEqual(result["type"], "form")
        self.assertEqual(result["errors"], {"base": "invalid_auth"})
        result = await self.add_account(flow_id=result["flow_id"])
        self.assertEqual(result["type"], "create_entry")
        self.assertEqual(result["title"], "family@example.com")
        self.assertEqual(self.entry.state, ConfigEntryState.LOADED)

    async def test_same_account_cannot_be_added_twice(self):
        await self.ready()
        result = await self.add_account()
        self.assertEqual(result["type"], "abort")
        self.assertEqual(result["reason"], "already_configured")

    async def test_unreachable_server_gives_a_connection_error(self):
        await self.server.stop()
        result = await self.add_account()
        self.assertEqual(result["errors"], {"base": "cannot_connect"})

    async def test_password_is_only_ever_sent_to_the_configured_server(self):
        await self.ready()
        client = self.entry.runtime_data.client
        self.assertTrue(client._trusted(f"{config_flow.CALDAV_URL}/x"))
        self.assertTrue(client._trusted("https://p12-caldav.icloud.com/1/calendars/"))
        self.assertFalse(client._trusted("http://p12-caldav.icloud.com/1/calendars/"))
        self.assertFalse(client._trusted("https://evil.example.com/"))
        self.assertFalse(client._trusted("https://caldav.icloud.com.evil.example.com/"))


class ReadingTests(HaCase):
    async def test_every_event_calendar_becomes_an_entity_and_reminder_lists_do_not(self):
        await self.ready()
        states = {s.entity_id: s for s in self.hass.states.async_all("calendar")}
        self.assertEqual(sorted(states), ["calendar.astrid", "calendar.ellen", "calendar.familie"])
        self.assertEqual(states["calendar.ellen"].name, "Ellen")
        self.assertEqual(states["calendar.ellen"].attributes["color"], "#FF2968")
        self.assertEqual(states["calendar.familie"].attributes["color"], "#1BADF8")
        self.assertFalse(states["calendar.ellen"].attributes["read_only"])
        self.assertTrue(states["calendar.astrid"].attributes["read_only"])
        self.assertEqual(states["calendar.ellen"].attributes["supported_features"], 7)
        self.assertEqual(states["calendar.astrid"].attributes["supported_features"], 0)

    async def test_series_all_day_events_and_summer_time(self):
        await self.ready()
        events = await self.events("calendar.ellen")
        names = [e.summary for e in sorted(events, key=lambda e: e.start_datetime_local)]
        self.assertEqual(names.count("Svømning"), 5, names)  # Tuesdays 2, 9, 16, 23 and 30 March
        self.assertEqual(names.count("Kursus"), 4)
        self.assertEqual(names.count("Tandlæge"), 1)
        holiday = next(e for e in events if e.summary == "Ferie")
        self.assertEqual((holiday.start, holiday.end), (date(2027, 3, 15), date(2027, 3, 18)))
        self.assertTrue(holiday.all_day)
        swims = sorted((e for e in events if e.summary == "Svømning"), key=lambda e: e.start)
        # Clocks go forward on 28 March: 16:00 stays 16:00 on the wall.
        self.assertEqual(swims[0].start_datetime_local.hour, 16)
        self.assertEqual(swims[-1].start_datetime_local.hour, 16)
        self.assertEqual(swims[-1].start.utcoffset(), timedelta(hours=2))
        self.assertEqual(swims[0].start.utcoffset(), timedelta(hours=1))
        self.assertEqual(swims[0].rrule, "FREQ=WEEKLY;BYDAY=TU")
        self.assertEqual(swims[1].recurrence_id, "20270309T150000Z")
        dentist = next(e for e in events if e.summary == "Tandlæge")
        self.assertIsNone(dentist.recurrence_id)
        self.assertEqual(dentist.description, "Bring kort")

    async def test_the_rest_api_used_by_dashboards_returns_the_events(self):
        await self.ready()
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{BASE_URL}/api/calendars/calendar.ellen",
                params={"start": "2027-03-09T00:00:00+01:00", "end": "2027-03-11T00:00:00+01:00"},
                headers={"Authorization": f"Bearer {self.token}"},
            ) as response:
                self.assertEqual(response.status, 200)
                found = await response.json()
        self.assertEqual(sorted(e["summary"] for e in found), ["Kursus", "Svømning", "Tandlæge"])

    async def test_a_running_event_turns_the_calendar_on(self):
        now = datetime.now(UTC)
        fmt = "%Y%m%dT%H%M%SZ"
        self.server.add_calendar("nu", "Nu")
        self.server.put(
            "nu",
            "now",
            wrap(
                vevent(
                    "now",
                    "Lige nu",
                    f"DTSTART:{(now - timedelta(minutes=30)).strftime(fmt)}",
                    f"DTEND:{(now + timedelta(minutes=30)).strftime(fmt)}",
                )
            ),
        )
        await self.ready()
        state = self.hass.states.get("calendar.nu")
        self.assertEqual(state.state, "on")
        self.assertEqual(state.attributes["message"], "Lige nu")

    async def test_one_event_that_cannot_be_shown_does_not_take_the_calendars_down(self):
        start = datetime.now(UTC) - timedelta(days=2)
        fmt = "%Y%m%dT%H%M%SZ"
        self.server.put(
            "ellen",
            "every-hour",
            wrap(
                vevent(
                    "every-hour",
                    "Hver time",
                    f"DTSTART:{start.strftime(fmt)}",
                    f"DTEND:{(start + timedelta(minutes=10)).strftime(fmt)}",
                    "RRULE:FREQ=HOURLY",
                )
            ),
        )
        ics._mentioned.clear()
        with self.assertLogs(ics._LOGGER, "DEBUG") as logs:
            entry = await self.ready()
            self.assertEqual(entry.state, ConfigEntryState.LOADED)
            for entity_id in ("calendar.ellen", "calendar.familie", "calendar.astrid"):
                self.assertNotEqual(self.hass.states.get(entity_id).state, "unavailable")
            names = {e.summary for e in await self.events("calendar.ellen")}
            self.assertEqual(names, {"Tandlæge", "Ferie", "Svømning", "Kursus"})
            week = await self.events("calendar.ellen", (start, start + timedelta(days=7)))
            self.assertNotIn("every-hour", [e.uid for e in week])
            await entry.runtime_data.async_refresh()
            self.assertTrue(entry.runtime_data.last_update_success)
        warnings = [r.getMessage() for r in logs.records if r.levelno >= logging.WARNING]
        self.assertEqual(len(warnings), 1, "said once, not at every check")
        self.assertNotIn("every-hour", warnings[0], "which event it is only at debug level")
        self.assertIn("every-hour", "".join(logs.output))
        self.assertNotIn("Hver time", "".join(logs.output))

    async def test_a_calendar_that_cannot_be_read_is_unavailable_until_it_can(self):
        self.server.fail("REPORT", "familie")
        with self.assertLogs(coordinator._LOGGER, "WARNING") as logs:
            entry = await self.ready()
        self.assertEqual(self.hass.states.get("calendar.familie").state, "unavailable")
        self.assertNotEqual(self.hass.states.get("calendar.ellen").state, "unavailable")
        self.assertNotIn("Familie", "".join(logs.output), "no calendar name in the log")
        self.assertNotIn("1234567", "".join(logs.output), "no account number in the log")
        reply = await self.ws(CREATE)
        self.assertEqual(reply["error"]["message"], text_of("not_available"))
        await entry.runtime_data.async_refresh()
        self.assertNotEqual(self.hass.states.get("calendar.familie").state, "unavailable")
        # A calendar that was read before keeps what is known of it, and is tried again.
        self.server.put(
            "ellen",
            "party",
            wrap(vevent("party", "Fest", f"DTSTART;{CPH}:20270320T180000", "DURATION:PT5H")),
        )
        self.server.fail("REPORT", "ellen")  # the list of changes
        self.server.fail("REPORT", "ellen")  # and then the whole calendar
        await entry.runtime_data.async_refresh()
        self.assertEqual(self.hass.states.get("calendar.ellen").state, "unavailable")
        self.assertTrue(entry.runtime_data.last_update_success, "the other calendars are fine")
        await entry.runtime_data.async_refresh()
        self.assertNotEqual(self.hass.states.get("calendar.ellen").state, "unavailable")
        self.assertIn("Fest", [e.summary for e in await self.events("calendar.ellen")])

    async def test_icloud_can_ask_for_a_pause_and_repeated_errors_slow_the_checks_down(self):
        entry = await self.ready()
        checks = entry.runtime_data
        self.server.fail("PROPFIND", status=503, headers={"Retry-After": "300"})
        await checks.async_refresh()
        self.assertFalse(checks.last_update_success)
        self.assertEqual(checks.last_exception.retry_after, 300, "what iCloud asked for")
        for wait in (240, 480):  # twice and four times the usual two minutes
            self.server.fail("PROPFIND")
            await checks.async_refresh()
            self.assertEqual(checks.last_exception.retry_after, wait)
        await checks.async_refresh()
        self.assertTrue(checks.last_update_success)
        self.server.fail("PROPFIND")
        await checks.async_refresh()
        self.assertIsNone(checks.last_exception.retry_after, "one error: the usual interval")
        # A pause asked for while one calendar is read stops the whole check.
        await checks.async_refresh()
        self.server.put("ellen", "party", wrap(vevent("party", "Fest", "DTSTART:20270320T180000Z")))
        self.server.fail("REPORT", "ellen", status=429, headers={"Retry-After": "60"})
        await checks.async_refresh()
        self.assertEqual(checks.last_exception.retry_after, 60)

    async def test_the_refresh_service_collects_quick_calls_into_one_check(self):
        await self.ready()
        before = self.server.count("PROPFIND")
        for _ in range(5):
            await self.hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
        self.assertEqual(self.server.count("PROPFIND") - before, 1)

    async def test_a_check_that_began_before_a_change_does_not_undo_it(self):
        entry = await self.ready()
        # Something new from another device, so that the check downloads the calendar.
        self.server.put(
            "familie", "other", wrap(vevent("other", "Andet", "DTSTART:20270320T100000Z"))
        )
        arrived, release = self.server.hold("REPORT")
        check = asyncio.create_task(entry.runtime_data.async_refresh())
        await arrived.wait()
        create = asyncio.create_task(self.ws(CREATE))
        await asyncio.sleep(1)
        release.set()
        await check
        self.assertTrue((await create)["success"])
        await self.hass.async_block_till_done()
        found = await self.events("calendar.familie")
        self.assertEqual(sorted(e.summary for e in found), ["Andet", "Fredagsmad"])
        # The copy is current too: the new event can be changed straight away.
        uid = next(e.uid for e in found if e.summary == "Fredagsmad")
        await self.ws_ok(
            {
                "type": "calendar/event/update",
                "entity_id": "calendar.familie",
                "uid": uid,
                "event": {**CREATE["event"], "summary": "Fredagsmad (ny)"},
            }
        )

    async def test_changes_made_on_another_device_arrive_without_downloading_everything(self):
        await self.ready()
        reports = self.server.count("REPORT")
        coordinator = self.entry.runtime_data
        await coordinator.async_refresh()
        self.assertEqual(self.server.count("REPORT"), reports, "nothing changed: no download")
        self.server.put(
            "ellen",
            "party",
            wrap(
                vevent(
                    "party",
                    "Fest",
                    f"DTSTART;{CPH}:20270320T180000",
                    f"DTEND;{CPH}:20270320T230000",
                )
            ),
        )
        self.assertNotIn("Fest", [e.summary for e in await self.events("calendar.ellen")])
        await self.hass.services.async_call(DOMAIN, "refresh", {}, blocking=True)
        self.assertIn("Fest", [e.summary for e in await self.events("calendar.ellen")])
        self.server.remove("ellen", "party")
        await coordinator.async_refresh()
        self.assertNotIn("Fest", [e.summary for e in await self.events("calendar.ellen")])

    async def test_only_the_changed_events_are_fetched_again(self):
        await self.ready()
        checks = self.entry.runtime_data
        full = self.server.full_reads
        before = self.titles(await self.events("calendar.ellen"))
        self.server.put("ellen", "party", wrap(vevent("party", "Fest", "DTSTART:20270320T180000Z")))
        await checks.async_refresh()
        self.assertEqual(self.server.full_reads, full, "no calendar is downloaded as a whole")
        self.assertEqual(self.server.fetched, ["party.ics"])
        after = self.titles(await self.events("calendar.ellen"))
        self.assertEqual([t for _, t in after if t != "Fest"], [t for _, t in before])
        self.server.remove("ellen", "party")
        await checks.async_refresh()
        self.assertEqual(self.titles(await self.events("calendar.ellen")), before)
        self.assertEqual((self.server.full_reads, self.server.fetched), (full, ["party.ics"]))

    async def test_a_forgotten_mark_and_an_old_copy_are_read_in_full(self):
        await self.ready()
        checks = self.entry.runtime_data
        self.server.forget_marks()
        self.server.put("ellen", "party", wrap(vevent("party", "Fest", "DTSTART:20270320T180000Z")))
        full = self.server.full_reads
        await checks.async_refresh()
        self.assertGreater(self.server.full_reads, full)
        self.assertIn("Fest", [e.summary for e in await self.events("calendar.ellen")])
        full, syncs = self.server.full_reads, self.server.syncs
        self.server.remove("ellen", "party")
        with patch.object(coordinator, "FULL_READ_SECONDS", 0):
            await checks.async_refresh()
        self.assertEqual((self.server.full_reads, self.server.syncs), (full + 1, syncs))

    async def test_a_calendar_that_keeps_failing_is_asked_less_often(self):
        await self.ready()
        checks = self.entry.runtime_data
        self.server.put("ellen", "party", wrap(vevent("party", "Fest", "DTSTART:20270320T180000Z")))
        with self.assertLogs(coordinator._LOGGER, "WARNING"):
            self.server.fail("REPORT", "ellen")  # the list of changes
            self.server.fail("REPORT", "ellen")  # and then the whole calendar
            await checks.async_refresh()
            self.server.fail("REPORT", "ellen")  # tried again at the very next check
            await checks.async_refresh()
        asked = self.server.count("REPORT")
        await checks.async_refresh()
        self.assertEqual(self.server.count("REPORT"), asked, "not before the pause is over")
        checks._unread = {key: (times, 0.0) for key, (times, _) in checks._unread.items()}
        await checks.async_refresh()
        self.assertIn("Fest", [e.summary for e in await self.events("calendar.ellen")])
        self.assertEqual(checks._unread, {})


class CreatingTests(HaCase):
    async def test_service_creates_timed_and_all_day_events_that_iphones_can_read(self):
        await self.ready()
        await self.hass.services.async_call(
            "calendar",
            "create_event",
            {
                "entity_id": "calendar.familie",
                "summary": "Middag hos mormor",
                "description": "Tag kage med",
                "location": "Aarhus",
                "start_date_time": "2027-03-12 17:00:00",
                "end_date_time": "2027-03-12 20:00:00",
            },
            blocking=True,
        )
        await self.hass.services.async_call(
            "calendar",
            "create_event",
            {
                "entity_id": "calendar.familie",
                "summary": "Fridag",
                "start_date": "2027-03-20",
                "end_date": "2027-03-21",
            },
            blocking=True,
        )
        await self.hass.async_block_till_done()
        self.assertEqual(len(self.server.files("familie")), 2)
        texts = [self.server.ics("familie", name[:-4]) for name in self.server.files("familie")]
        timed = next(t for t in texts if "Middag" in t)
        self.assertIn("BEGIN:VTIMEZONE", timed, "iCloud needs the zone definition")
        self.assertIn("DTSTART;TZID=Europe/Copenhagen:20270312T170000", timed)
        self.assertIn("LOCATION:Aarhus", timed)
        allday = next(t for t in texts if "Fridag" in t)
        self.assertIn("DTSTART;VALUE=DATE:20270320", allday)
        events = await self.events("calendar.familie")
        self.assertEqual(
            self.titles(events),
            [(at(12, 17), "Middag hos mormor"), (at(20), "Fridag")],
        )

    async def test_a_recurring_event_can_be_created_from_the_dashboard(self):
        await self.ready()
        await self.ws_ok(
            {
                "type": "calendar/event/create",
                "entity_id": "calendar.familie",
                "event": {
                    "dtstart": "2027-03-05T18:00:00+01:00",
                    "dtend": "2027-03-05T19:00:00+01:00",
                    "summary": "Fredagsmad",
                    "rrule": "FREQ=WEEKLY;COUNT=3",
                },
            }
        )
        events = await self.events("calendar.familie")
        self.assertEqual([e.summary for e in events], ["Fredagsmad"] * 3)
        self.assertEqual(events[0].rrule, "FREQ=WEEKLY;COUNT=3")

    async def test_a_saved_event_is_not_reported_as_failed_when_it_cannot_be_read_back(self):
        await self.ready()
        self.server.fail("GET")
        await self.ws_ok(CREATE)
        self.assertEqual(len(self.server.files("familie")), 1)
        (event,) = await self.events("calendar.familie")
        self.assertEqual(event.summary, "Fredagsmad")
        # The copy has no version mark yet: it is read again before it is changed.
        await self.ws_ok(
            {
                "type": "calendar/event/update",
                "entity_id": "calendar.familie",
                "uid": event.uid,
                "event": {**CREATE["event"], "summary": "Fredagsmad (ny)"},
            }
        )
        self.assertEqual(self.server.unconditional, [])
        (name,) = self.server.files("familie")
        self.assertIn("SUMMARY:Fredagsmad (ny)", self.server.ics("familie", name[:-4]))

    async def test_an_event_that_was_saved_although_the_answer_got_lost_is_not_made_twice(self):
        await self.ready()
        self.server.fail("PUT", new=True, saved=True)
        await self.ws_ok(CREATE)
        self.assertEqual(len(self.server.files("familie")), 1)
        self.assertEqual([e.summary for e in await self.events("calendar.familie")], ["Fredagsmad"])
        # One that really was not saved is an error, and nothing is there.
        self.server.fail("PUT", new=True)
        reply = await self.ws(CREATE)
        self.assertEqual(reply["error"]["message"], text_of("could_not_save"))
        self.assertEqual(len(self.server.files("familie")), 1)

    async def test_a_calendar_address_without_a_slash_at_the_end_still_gets_new_events(self):
        self.server.slashes = False
        await self.ready()
        await self.ws_ok(CREATE)
        self.assertEqual(len(self.server.files("familie")), 1)
        self.assertEqual([e.summary for e in await self.events("calendar.familie")], ["Fredagsmad"])

    async def test_read_only_calendars_cannot_be_changed(self):
        await self.ready()
        before = list(self.server.log)
        reply = await self.ws(
            {
                "type": "calendar/event/create",
                "entity_id": "calendar.astrid",
                "event": {
                    "dtstart": "2027-03-05T18:00:00+01:00",
                    "dtend": "2027-03-05T19:00:00+01:00",
                    "summary": "Nej",
                },
            }
        )
        self.assertFalse(reply["success"])
        with self.assertRaises(HomeAssistantError):
            await self.entry.runtime_data.async_delete_event(
                "/1234567/calendars/astrid/", "school", None, None
            )
        self.assertFalse([m for m, _ in self.server.log[len(before) :] if m in ("PUT", "DELETE")])


class EditingTests(HaCase):
    async def update(
        self, uid, event, recurrence_id=None, recurrence_range=None, entity="calendar.ellen"
    ):
        message = {"type": "calendar/event/update", "entity_id": entity, "uid": uid, "event": event}
        if recurrence_id:
            message["recurrence_id"] = recurrence_id
        if recurrence_range:
            message["recurrence_range"] = recurrence_range
        return await self.ws_ok(message)

    async def delete(self, uid, recurrence_id=None, recurrence_range=None, entity="calendar.ellen"):
        message = {"type": "calendar/event/delete", "entity_id": entity, "uid": uid}
        if recurrence_id:
            message["recurrence_id"] = recurrence_id
        if recurrence_range:
            message["recurrence_range"] = recurrence_range
        return await self.ws_ok(message)

    async def test_editing_a_single_event_keeps_everything_else_on_it(self):
        await self.ready()
        await self.update(
            "dentist",
            {
                "dtstart": "2027-03-10T13:00:00+01:00",
                "dtend": "2027-03-10T14:30:00+01:00",
                "summary": "Tandlæge (flyttet)",
                "description": "Bring kort",
                "location": "Skolegade 1",
            },
        )
        text = self.server.ics("ellen", "dentist")
        self.assertIn("SUMMARY:Tandlæge (flyttet)", text)
        self.assertIn("LOCATION:Skolegade 1", text)
        self.assertIn("BEGIN:VALARM", text, "reminders are kept")
        self.assertIn("SEQUENCE:1", text)
        events = [e for e in await self.events("calendar.ellen") if e.uid == "dentist"]
        self.assertEqual(
            [(e.start_datetime_local, e.end_datetime_local) for e in events],
            [(at(10, 13), at(10, 14, 30))],
        )

    async def test_clearing_description_and_location_removes_them(self):
        await self.ready()
        await self.update(
            "dentist",
            {
                "dtstart": "2027-03-10T10:00:00+01:00",
                "dtend": "2027-03-10T11:00:00+01:00",
                "summary": "Tandlæge",
                "description": "",
                "location": "",
            },
        )
        text = self.server.ics("ellen", "dentist")
        self.assertNotIn("DESCRIPTION:Bring kort", text)
        self.assertNotIn("LOCATION", text)

    async def test_changing_one_occurrence_leaves_the_rest_of_the_series_alone(self):
        await self.ready()
        await self.update(
            "swim",
            {
                "dtstart": "2027-03-09T17:00:00+01:00",
                "dtend": "2027-03-09T18:00:00+01:00",
                "summary": "Svømning (lang)",
            },
            recurrence_id="20270309T150000Z",
        )
        components = [c for _, c in self.server_events("ellen") if str(c["uid"]) == "swim"]
        self.assertEqual(len(components), 2)
        self.assertEqual(sum(1 for c in components if c.get("recurrence-id") is not None), 1)
        swims = sorted(
            (e for e in await self.events("calendar.ellen") if e.uid == "swim"),
            key=lambda e: e.start,
        )
        self.assertEqual(len(swims), 5)
        self.assertEqual(
            [(e.start_datetime_local.day, e.start_datetime_local.hour, e.summary) for e in swims],
            [
                (2, 16, "Svømning"),
                (9, 17, "Svømning (lang)"),
                (16, 16, "Svømning"),
                (23, 16, "Svømning"),
                (30, 16, "Svømning"),
            ],
        )
        # The changed occurrence keeps its original identity, so it can be changed again.
        again = next(e for e in swims if e.summary == "Svømning (lang)")
        self.assertEqual(again.recurrence_id, "20270309T150000Z")
        await self.update(
            "swim",
            {
                "dtstart": "2027-03-09T18:00:00+01:00",
                "dtend": "2027-03-09T19:00:00+01:00",
                "summary": "Svømning (sen)",
            },
            recurrence_id=again.recurrence_id,
        )
        self.assertEqual(
            len([c for _, c in self.server_events("ellen") if str(c["uid"]) == "swim"]), 2
        )

    async def test_deleting_one_occurrence_skips_just_that_day(self):
        await self.ready()
        await self.delete("swim", recurrence_id="20270316T150000Z")
        self.assertIn("EXDATE", self.server.ics("ellen", "swim"))
        days = sorted(
            e.start_datetime_local.day
            for e in await self.events("calendar.ellen")
            if e.uid == "swim"
        )
        self.assertEqual(days, [2, 9, 23, 30])

    async def test_this_and_all_future_splits_the_series(self):
        await self.ready()
        await self.update(
            "swim",
            {
                "dtstart": "2027-03-16T16:30:00+01:00",
                "dtend": "2027-03-16T17:30:00+01:00",
                "summary": "Svømning (nyt hold)",
            },
            recurrence_id="20270316T150000Z",
            recurrence_range="THISANDFUTURE",
        )
        self.assertEqual(len(self.server.files("ellen")), 5, "the new series is its own file")
        swims = sorted(
            (e for e in await self.events("calendar.ellen") if e.summary.startswith("Svømning")),
            key=lambda e: e.start,
        )
        self.assertEqual(
            [
                (e.start_datetime_local.day, e.start_datetime_local.strftime("%H:%M"), e.summary)
                for e in swims
            ],
            [
                (2, "16:00", "Svømning"),
                (9, "16:00", "Svømning"),
                (16, "16:30", "Svømning (nyt hold)"),
                (23, "16:30", "Svømning (nyt hold)"),
                (30, "16:30", "Svømning (nyt hold)"),
            ],
        )
        self.assertEqual(len({e.uid for e in swims}), 2)

    async def test_this_and_all_future_keeps_deleted_occurrences_deleted(self):
        await self.ready()
        await self.delete("swim", recurrence_id="20270309T150000Z")
        await self.delete("swim", recurrence_id="20270323T150000Z")
        await self.ws_ok(self.SPLIT)
        self.assertEqual(
            await self.swims(),
            [
                (2, "16:00", "Svømning"),
                (16, "16:30", "Svømning (nyt hold)"),
                (30, "16:30", "Svømning (nyt hold)"),
            ],
        )

    SPLIT = {
        "type": "calendar/event/update",
        "entity_id": "calendar.ellen",
        "uid": "swim",
        "event": {
            "dtstart": "2027-03-16T16:30:00+01:00",
            "dtend": "2027-03-16T17:30:00+01:00",
            "summary": "Svømning (nyt hold)",
        },
        "recurrence_id": "20270316T150000Z",
        "recurrence_range": "THISANDFUTURE",
    }
    UNTOUCHED = [(day, "16:00", "Svømning") for day in (2, 9, 16, 23, 30)]
    DONE = UNTOUCHED[:2] + [(day, "16:30", "Svømning (nyt hold)") for day in (16, 23, 30)]

    async def swims(self, check=True):
        """(day, time, title) of every swim in March, as Home Assistant shows them."""
        if check:
            await self.entry.runtime_data.async_refresh()
        return sorted(
            (e.start_datetime_local.day, e.start_datetime_local.strftime("%H:%M"), e.summary)
            for e in await self.events("calendar.ellen")
            if e.summary.startswith("Svømning")
        )

    async def split_fails(self):
        reply = await self.ws(self.SPLIT)
        self.assertFalse(reply["success"])
        await self.hass.async_block_till_done()
        return reply["error"]["message"]

    async def test_a_split_whose_new_series_cannot_be_saved_changes_nothing(self):
        await self.ready()
        before = self.server.ics("ellen", "swim")
        # The second time the new series is saved and only the answer gets lost.
        for saved in (False, True):
            self.server.fail("PUT", new=True, saved=saved)
            self.assertIn("could not save", await self.split_fails())
            self.assertEqual(len(self.server.files("ellen")), 4)
            self.assertEqual(self.server.ics("ellen", "swim"), before, "the series is whole")
            self.assertEqual(await self.swims(), self.UNTOUCHED)

    async def test_a_split_whose_old_series_cannot_be_shortened_changes_nothing(self):
        await self.ready()
        before = self.server.ics("ellen", "swim")
        self.server.fail("PUT", "swim")
        self.assertIn("could not save", await self.split_fails())
        self.assertEqual(len(self.server.files("ellen")), 4, "the new series was taken away")
        self.assertEqual(self.server.ics("ellen", "swim"), before)
        self.assertEqual(await self.swims(), self.UNTOUCHED)

    async def test_a_split_of_a_series_changed_on_another_device_changes_nothing(self):
        await self.ready()
        text = self.server.ics("ellen", "swim").replace("Svømning", "Svømning (iPhone)")
        self.server.put("ellen", "swim", text)
        self.assertIn("changed on another device", await self.split_fails())
        self.assertEqual(len(self.server.files("ellen")), 4)
        self.assertEqual(self.server.ics("ellen", "swim"), text)
        self.assertEqual(
            await self.swims(), [(day, "16:00", "Svømning (iPhone)") for day in (2, 9, 16, 23, 30)]
        )

    async def test_a_split_that_was_saved_although_the_answer_got_lost_is_a_success(self):
        await self.ready()
        self.server.fail("PUT", "swim", saved=True)
        await self.ws_ok(self.SPLIT)
        self.assertEqual(len(self.server.files("ellen")), 5)
        self.assertEqual(await self.swims(check=False), self.DONE)
        self.assertEqual(await self.swims(), self.DONE)

    async def test_a_split_that_stays_half_saved_says_so_and_loses_nothing(self):
        await self.ready()
        self.server.fail("PUT", "swim")
        self.server.fail("DELETE")
        self.assertEqual(await self.split_fails(), text_of("split_half_saved"))
        self.assertEqual(len(self.server.files("ellen")), 5)
        # Home Assistant shows what is on the server now: the events from the 16th on twice.
        self.assertEqual(await self.swims(check=False), sorted(self.UNTOUCHED + self.DONE[2:]))

    async def test_a_split_with_an_unknown_outcome_keeps_both_series_and_says_so(self):
        await self.ready()
        self.server.fail("PUT", "swim")
        self.server.fail("GET", "swim")
        deletes = self.server.count("DELETE")
        self.assertEqual(await self.split_fails(), text_of("split_half_saved"))
        self.assertEqual(self.server.count("DELETE"), deletes, "nothing is deleted on a guess")
        self.assertEqual(len(self.server.files("ellen")), 5)
        self.assertEqual(await self.swims(), sorted(self.UNTOUCHED + self.DONE[2:]))

    async def test_this_and_all_future_takes_changed_dates_along(self):
        await self.ready()
        await self.update(
            "swim",
            {
                "dtstart": "2027-03-23T16:00:00+01:00",
                "dtend": "2027-03-23T17:00:00+01:00",
                "summary": "Svømning (stævne)",
            },
            recurrence_id="20270323T150000Z",
        )
        await self.ws_ok(self.SPLIT)
        expected = list(self.DONE)
        expected[3] = (23, "16:30", "Svømning (stævne)")
        self.assertEqual(await self.swims(), expected, "the changed date moved along, once")

    DENTIST = {
        "type": "calendar/event/update",
        "entity_id": "calendar.ellen",
        "uid": "dentist",
        "event": {
            "dtstart": "2027-03-10T13:00:00+01:00",
            "dtend": "2027-03-10T14:00:00+01:00",
            "summary": "Tandlæge (flyttet)",
        },
    }

    async def test_an_event_without_a_version_mark_is_read_again_before_it_is_saved(self):
        self.server.etags_in_lists = False
        await self.ready()
        text = self.server.ics("ellen", "dentist")
        text = text.replace(
            "DESCRIPTION:Bring kort", "DESCRIPTION:Bring kort\r\nLOCATION:Fra iPhone"
        )
        self.server.put("ellen", "dentist", text)
        await self.ws_ok(self.DENTIST)
        saved = self.server.ics("ellen", "dentist")
        self.assertIn("SUMMARY:Tandlæge (flyttet)", saved)
        self.assertIn("LOCATION:Fra iPhone", saved, "what the other device changed is kept")
        await self.delete("holiday")
        await self.delete("swim", recurrence_id="20270316T150000Z")
        self.assertEqual(self.server.unconditional, [], "nothing was saved without a condition")

    async def test_nothing_is_saved_when_the_server_gives_no_version_marks(self):
        self.server.etags = False
        await self.ready()
        reply = await self.ws(self.DENTIST)
        self.assertEqual(reply["error"]["message"], text_of("no_version"))
        self.assertEqual(self.server.count("PUT"), 0)

    async def test_an_occurrence_id_that_makes_no_sense_gives_the_normal_error(self):
        await self.ready()
        reply = await self.ws({**self.SPLIT, "recurrence_id": "garbage"})
        self.assertEqual(reply["error"]["message"], text_of("cannot_change"))
        self.assertEqual(self.server.count("PUT"), 0)
        # A day as the id of an occurrence of a timed series is understood.
        await self.delete("swim", recurrence_id="20270316", recurrence_range="THISANDFUTURE")
        self.assertEqual(await self.swims(), self.UNTOUCHED[:2])

    async def test_errors_come_in_the_language_home_assistant_is_set_to(self):
        await self.ready()
        self.hass.config.language = "da"
        self.server.put("ellen", "dentist", self.server.ics("ellen", "dentist"))
        reply = await self.ws(self.DENTIST)
        self.assertEqual(reply["error"]["message"], text_of("changed_elsewhere", "da"))
        self.hass.config.language = "sv"  # no translation: English
        self.server.put("ellen", "dentist", self.server.ics("ellen", "dentist"))
        reply = await self.ws(self.DENTIST)
        self.assertEqual(reply["error"]["message"], text_of("changed_elsewhere"))

    async def test_one_date_of_an_invitation_to_single_dates_can_be_deleted(self):
        self.server.put(
            "ellen",
            "invited",
            wrap(
                *(
                    vevent(
                        "invited",
                        "Forældremøde",
                        f"RECURRENCE-ID:202703{day}T180000Z",
                        f"DTSTART:202703{day}T180000Z",
                        f"DTEND:202703{day}T190000Z",
                    )
                    for day in ("11", "18")
                )
            ),
        )
        await self.ready()
        await self.delete("invited", recurrence_id="20270311T180000Z")
        self.assertIn("invited.ics", self.server.files("ellen"), "the other date is still there")
        days = [e.start.day for e in await self.events("calendar.ellen") if e.uid == "invited"]
        self.assertEqual(days, [18])

    async def test_the_heavy_work_is_done_outside_the_event_loop(self):
        await self.ready()
        seen = []

        def watched(function):
            def wrapper(*args, **kwargs):
                on_loop = threading.current_thread() is threading.main_thread()
                seen.append((function.__name__, on_loop))
                return function(*args, **kwargs)

            return wrapper

        with (
            patch.object(ics, "parse", watched(ics.parse)),
            patch.object(ics, "serialise", watched(ics.serialise)),
            patch.object(ics, "new_event", watched(ics.new_event)),
            patch.object(ics, "update_event", watched(ics.update_event)),
            patch.object(ics, "delete_event", watched(ics.delete_event)),
            patch.object(caldav, "_parse_multistatus", watched(caldav._parse_multistatus)),
        ):
            await self.ws_ok(CREATE)
            await self.ws_ok(self.DENTIST)
            await self.delete("swim", recurrence_id="20270316T150000Z")
            await self.entry.runtime_data.async_refresh()
        self.assertEqual(
            {name for name, _ in seen},
            {
                "parse",
                "serialise",
                "new_event",
                "update_event",
                "delete_event",
                "_parse_multistatus",
            },
        )
        self.assertEqual([name for name, on_loop in seen if on_loop], [])

    async def test_this_and_all_future_on_the_first_occurrence_changes_the_whole_series(self):
        await self.ready()
        await self.update(
            "swim",
            {
                "dtstart": "2027-03-02T15:00:00+01:00",
                "dtend": "2027-03-02T16:00:00+01:00",
                "summary": "Svømning tidligt",
            },
            recurrence_id="20270302T150000Z",
            recurrence_range="THISANDFUTURE",
        )
        self.assertEqual(len(self.server.files("ellen")), 4)
        swims = [e for e in await self.events("calendar.ellen") if e.uid == "swim"]
        self.assertEqual({e.summary for e in swims}, {"Svømning tidligt"})
        self.assertEqual({e.start_datetime_local.hour for e in swims}, {15})

    async def test_deleting_this_and_all_future_ends_the_series_and_a_counted_series_too(self):
        await self.ready()
        await self.delete(
            "swim", recurrence_id="20270316T150000Z", recurrence_range="THISANDFUTURE"
        )
        await self.delete(
            "course", recurrence_id="20270317T080000Z", recurrence_range="THISANDFUTURE"
        )
        days = sorted(
            e.start_datetime_local.day
            for e in await self.events("calendar.ellen")
            if e.uid == "swim"
        )
        self.assertEqual(days, [2, 9])
        course = sorted(
            e.start_datetime_local.day
            for e in await self.events("calendar.ellen")
            if e.uid == "course"
        )
        self.assertEqual(course, [3, 10])
        self.assertNotIn("COUNT", self.server.ics("ellen", "course"))

    async def test_splitting_a_counted_series_keeps_the_total_number_of_occurrences(self):
        await self.ready()
        await self.update(
            "course",
            {
                "dtstart": "2027-03-17T10:00:00+01:00",
                "dtend": "2027-03-17T11:00:00+01:00",
                "summary": "Kursus (senere)",
            },
            recurrence_id="20270317T080000Z",
            recurrence_range="THISANDFUTURE",
        )
        courses = sorted(
            (e for e in await self.events("calendar.ellen") if e.summary.startswith("Kursus")),
            key=lambda e: e.start,
        )
        self.assertEqual(
            [(e.start_datetime_local.day, e.start_datetime_local.hour, e.summary) for e in courses],
            [
                (3, 9, "Kursus"),
                (10, 9, "Kursus"),
                (17, 10, "Kursus (senere)"),
                (24, 10, "Kursus (senere)"),
            ],
        )

    async def test_deleting_a_whole_event_removes_its_file(self):
        await self.ready()
        await self.delete("holiday")
        self.assertNotIn("holiday.ics", self.server.files("ellen"))
        self.assertNotIn("Ferie", [e.summary for e in await self.events("calendar.ellen")])

    async def test_an_all_day_event_can_become_a_timed_event(self):
        await self.ready()
        await self.update(
            "holiday",
            {
                "dtstart": "2027-03-15T09:00:00+01:00",
                "dtend": "2027-03-15T10:00:00+01:00",
                "summary": "Ferie",
            },
        )
        holiday = next(e for e in await self.events("calendar.ellen") if e.summary == "Ferie")
        self.assertFalse(holiday.all_day)
        self.assertEqual(holiday.start_datetime_local, at(15, 9))

    async def test_a_clash_with_another_device_is_reported_and_nothing_is_overwritten(self):
        await self.ready()
        self.server.put(
            "ellen",
            "dentist",
            wrap(
                vevent(
                    "dentist",
                    "Tandlæge (ændret på iPhone)",
                    f"DTSTART;{CPH}:20270310T100000",
                    f"DTEND;{CPH}:20270310T110000",
                )
            ),
        )
        reply = await self.ws(
            {
                "type": "calendar/event/update",
                "entity_id": "calendar.ellen",
                "uid": "dentist",
                "event": {
                    "dtstart": "2027-03-10T10:00:00+01:00",
                    "dtend": "2027-03-10T11:00:00+01:00",
                    "summary": "Min ændring",
                },
            }
        )
        self.assertFalse(reply["success"])
        self.assertIn("changed on another device", reply["error"]["message"])
        self.assertIn("ændret på iPhone", self.server.ics("ellen", "dentist"))
        await self.hass.async_block_till_done()
        titles = [e.summary for e in await self.events("calendar.ellen")]
        self.assertIn("Tandlæge (ændret på iPhone)", titles, "the copy was reloaded")


class AccountTests(HaCase):
    async def test_a_changed_password_asks_for_a_new_one_and_recovers(self):
        entry = await self.ready()
        self.server.password = "new-new-new-new"
        await entry.runtime_data.async_refresh()
        await self.hass.async_block_till_done()
        flows = [
            f
            for f in self.hass.config_entries.flow.async_progress()
            if f["context"]["source"] == "reauth"
        ]
        self.assertEqual(len(flows), 1)
        result = await self.hass.config_entries.flow.async_configure(
            flows[0]["flow_id"], {"app_password": "wrong-wrong-wrong-wrong"}
        )
        self.assertEqual(result["errors"], {"base": "invalid_auth"})
        logins = self.server.log.count(("PROPFIND", "/"))
        with self.assertNoLogs("homeassistant.helpers.frame", "WARNING"):
            result = await self.hass.config_entries.flow.async_configure(
                flows[0]["flow_id"], {"app_password": "new-new-new-new"}
            )
            self.assertEqual(result["type"], "abort")
            self.assertEqual(result["reason"], "reauth_successful")
            await self.hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.data["app_password"], "new-new-new-new")
        self.assertEqual(
            self.server.log.count(("PROPFIND", "/")) - logins, 2, "the check and one reload"
        )

    async def test_options_choose_which_calendars_are_shown_and_how_often_to_check(self):
        entry = await self.ready()
        result = await self.hass.config_entries.options.async_init(entry.entry_id)
        self.assertEqual(result["type"], "menu")
        result = await self.hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "general"}
        )
        self.assertEqual(result["step_id"], "general")
        logins = self.server.log.count(("PROPFIND", "/"))
        result = await self.hass.config_entries.options.async_configure(
            result["flow_id"],
            {"scan_interval": 300, "calendars": [f"{HOME}ellen/"]},
        )
        self.assertEqual(result["type"], "create_entry")
        await self.hass.async_block_till_done()
        # "on" while an event is running: Tuesdays 16-17 from March 2027.
        self.assertIn(self.hass.states.get("calendar.ellen").state, ("on", "off"))
        for gone in ("calendar.familie", "calendar.astrid"):
            self.assertEqual(self.hass.states.get(gone).state, "unavailable")
        self.assertEqual(entry.runtime_data.update_interval, timedelta(seconds=300))
        self.assertEqual(self.server.log.count(("PROPFIND", "/")) - logins, 1, "one reload")

    async def test_saving_while_the_calendars_are_not_loaded_keeps_the_choice(self):
        entry = await self.ready()
        flows = self.hass.config_entries.options
        for answer in (
            {"scan_interval": 300, "calendars": [f"{HOME}ellen/"]},
            {"scan_interval": 600},
        ):
            result = await flows.async_init(entry.entry_id)
            result = await flows.async_configure(result["flow_id"], {"next_step_id": "general"})
            self.assertEqual(
                "calendars" in answer, "calendars" in map(str, result["data_schema"].schema)
            )
            result = await flows.async_configure(result["flow_id"], answer)
            self.assertEqual(result["type"], "create_entry")
            await self.hass.async_block_till_done()
            # From here on as when iCloud could not be reached: no calendars to choose from.
            entry.runtime_data.all_calendars = []
        self.assertEqual(entry.options["scan_interval"], 600)
        self.assertEqual(entry.options["calendars"], [f"{HOME}ellen/"])

    async def test_removing_the_account_removes_the_calendars(self):
        entry = await self.ready()
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.async_all("calendar"), [])


class ProfileTests(HaCase):
    ELLEN = f"{HOME}ellen/"
    FAMILIE = f"{HOME}familie/"

    async def options_step(self, entry, step):
        flows = self.hass.config_entries.options
        result = await flows.async_init(entry.entry_id)
        self.assertEqual(result["type"], "menu")
        return await flows.async_configure(result["flow_id"], {"next_step_id": step})

    async def test_calendars_start_as_persons_with_icloud_name_and_colour(self):
        await self.ready()
        attributes = self.hass.states.get("calendar.ellen").attributes
        self.assertEqual(attributes["kind"], "person")
        self.assertEqual(attributes["display_name"], "Ellen")
        self.assertEqual(attributes["color"], "#FF2968")
        self.assertFalse(attributes["default_for_new_events"])
        self.assertNotIn("icon", attributes)
        self.assertNotIn("entity_picture", attributes)

    async def test_a_calendar_can_become_a_person_with_name_colour_icon_picture(self):
        entry = await self.ready()
        flows = self.hass.config_entries.options
        result = await self.options_step(entry, "profiles")
        self.assertEqual(result["step_id"], "profiles")
        result = await flows.async_configure(result["flow_id"], {"calendar": self.ELLEN})
        self.assertEqual(result["step_id"], "profile")
        self.assertEqual(result["description_placeholders"]["calendar"], "Ellen")
        result = await flows.async_configure(
            result["flow_id"], {"kind": "person", "picture": "ellen.jpg"}
        )
        self.assertEqual(result["errors"], {"picture": "invalid_picture"})
        result = await flows.async_configure(
            result["flow_id"],
            {
                "kind": "person",
                "name": "Mor",
                "color": [10, 132, 255],
                "icon": "mdi:face-woman",
                "picture": "/local/ellen.jpg",
                "default_new": True,
            },
        )
        self.assertEqual(result["step_id"], "profiles", "back to the list to set up another")
        result = await flows.async_configure(result["flow_id"], {"calendar": self.FAMILIE})
        result = await flows.async_configure(result["flow_id"], {"kind": "category"})
        self.assertEqual(result["step_id"], "profiles")
        result = await flows.async_configure(result["flow_id"], {})
        self.assertEqual(result["type"], "create_entry")
        await self.hass.async_block_till_done()

        ellen = self.hass.states.get("calendar.ellen")
        self.assertEqual(ellen.attributes["kind"], "person")
        self.assertEqual(ellen.attributes["display_name"], "Mor")
        self.assertEqual(ellen.attributes["color"], "#0A84FF")
        self.assertEqual(ellen.attributes["icon"], "mdi:face-woman")
        self.assertEqual(ellen.attributes["entity_picture"], "/local/ellen.jpg")
        self.assertTrue(ellen.attributes["default_for_new_events"])
        self.assertEqual(ellen.name, "Ellen", "the entity keeps the iCloud name")
        familie = self.hass.states.get("calendar.familie").attributes
        self.assertEqual(familie["kind"], "category")
        self.assertEqual(familie["color"], "#1BADF8")
        self.assertFalse(familie["default_for_new_events"])
        self.assertEqual(self.hass.states.get("calendar.astrid").attributes["kind"], "person")

    async def test_the_profile_form_remembers_and_the_interval_form_keeps_profiles(self):
        entry = await self.ready()
        flows = self.hass.config_entries.options
        result = await self.options_step(entry, "profiles")
        result = await flows.async_configure(result["flow_id"], {"calendar": self.ELLEN})
        result = await flows.async_configure(result["flow_id"], {"kind": "person", "name": "Mor"})
        result = await flows.async_configure(result["flow_id"], {})
        await self.hass.async_block_till_done()

        result = await self.options_step(entry, "profiles")
        result = await flows.async_configure(result["flow_id"], {"calendar": self.ELLEN})
        schema = {str(key): key for key in result["data_schema"].schema}
        self.assertEqual(schema["name"].description["suggested_value"], "Mor")
        flows.async_abort(result["flow_id"])

        result = await self.options_step(entry, "general")
        result = await flows.async_configure(
            result["flow_id"], {"scan_interval": 60, "calendars": []}
        )
        self.assertEqual(result["type"], "create_entry")
        await self.hass.async_block_till_done()
        self.assertEqual(entry.options["scan_interval"], 60)
        self.assertEqual(entry.options["profiles"][self.ELLEN]["name"], "Mor")
        self.assertEqual(self.hass.states.get("calendar.ellen").attributes["kind"], "person")

    async def test_the_list_names_the_type_in_the_language_home_assistant_is_set_to(self):
        entry = await self.ready()
        flows = self.hass.config_entries.options
        for language, label in (("en", "Familie (Category)"), ("da", "Familie (Kategori)")):
            self.hass.config.language = language
            result = await self.options_step(entry, "profiles")
            result = await flows.async_configure(result["flow_id"], {"calendar": self.FAMILIE})
            result = await flows.async_configure(result["flow_id"], {"kind": "category"})
            (field,) = result["data_schema"].schema.values()
            labels = [option["label"] for option in field.config["options"]]
            self.assertEqual(labels, ["Ellen", label, "Astrid"])
            flows.async_abort(result["flow_id"])

    async def test_clearing_a_profile_field_removes_it(self):
        entry = await self.ready()
        flows = self.hass.config_entries.options
        result = await self.options_step(entry, "profiles")
        result = await flows.async_configure(result["flow_id"], {"calendar": self.ELLEN})
        result = await flows.async_configure(
            result["flow_id"], {"kind": "person", "name": "Mor", "icon": "mdi:account"}
        )
        await flows.async_configure(result["flow_id"], {})
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get("calendar.ellen").attributes["icon"], "mdi:account")

        result = await self.options_step(entry, "profiles")
        result = await flows.async_configure(result["flow_id"], {"calendar": self.ELLEN})
        result = await flows.async_configure(result["flow_id"], {"kind": "person"})
        await flows.async_configure(result["flow_id"], {})
        await self.hass.async_block_till_done()
        attributes = self.hass.states.get("calendar.ellen").attributes
        self.assertEqual(attributes["display_name"], "Ellen")
        self.assertNotIn("icon", attributes)


class IcsUnitTests(unittest.TestCase):
    def setUp(self):
        dt_util.set_default_time_zone(TZ)

    def test_recurrence_ids_round_trip(self):
        for value in (date(2027, 3, 9), datetime(2027, 3, 9, 15, 0, tzinfo=UTC)):
            self.assertEqual(ics.parse_recurrence_id(ics.format_recurrence_id(value)), value)
        self.assertEqual(ics.format_recurrence_id(at(9, 16)), "20270309T150000Z")

    def test_a_series_without_a_time_zone_ends_without_one_too(self):
        calendar = ics.parse(
            wrap(
                vevent(
                    "a",
                    "Hold",
                    "DTSTART:20270301T100000",
                    "DTEND:20270301T110000",
                    "RRULE:FREQ=DAILY",
                )
            )
        )
        ics.delete_event(calendar, ics.format_recurrence_id(at(4, 10)), "THISANDFUTURE")
        self.assertIn("UNTIL=20270304T095959\r\n", ics.serialise(calendar))
        self.assertEqual(len(ics.occurrences(calendar, *MARCH)), 3)

    def test_a_broken_file_is_skipped(self):
        self.assertIsNone(ics.parse("this is not a calendar"))

    def test_a_series_with_a_changed_occurrence_expands_correctly(self):
        calendar = ics.parse(
            wrap(
                vevent(
                    "a",
                    "Hold",
                    "DTSTART;VALUE=DATE:20270301",
                    "DTEND;VALUE=DATE:20270302",
                    "RRULE:FREQ=DAILY;COUNT=3",
                ),
                vevent(
                    "a",
                    "Hold (ændret)",
                    "RECURRENCE-ID;VALUE=DATE:20270302",
                    "DTSTART;VALUE=DATE:20270302",
                    "DTEND;VALUE=DATE:20270303",
                ),
            )
        )
        found = ics.occurrences(calendar, date(2027, 3, 1), date(2027, 3, 10))
        self.assertEqual([e.summary for e in found], ["Hold", "Hold (ændret)", "Hold"])
        self.assertEqual([e.recurrence_id for e in found], ["20270301", "20270302", "20270303"])

    def test_a_series_that_repeats_every_second_is_not_expanded(self):
        for rule in (
            "FREQ=SECONDLY",
            "FREQ=MINUTELY",
            "FREQ=DAILY;BYHOUR=1,2,3,4,5,6,7;BYMINUTE=0,1,2,3,4,5,6",
        ):
            calendar = ics.parse(
                wrap(
                    vevent(
                        "dense",
                        "Tæt",
                        "DTSTART:20270301T000000Z",
                        "DTEND:20270301T000001Z",
                        f"RRULE:{rule}",
                    )
                )
            )
            ics._mentioned.discard(("that repeats too often", None))
            with self.assertLogs(ics._LOGGER, "DEBUG") as logs:
                for _ in range(3):
                    found = ics.occurrences(calendar, date(2027, 3, 1), date(2027, 4, 1))
                    self.assertEqual(found, [])
            warnings = [r.getMessage() for r in logs.records if r.levelno >= logging.WARNING]
            self.assertEqual(len(warnings), 1, "said once, not at every check")
            self.assertNotIn("dense", warnings[0])

    def test_an_event_home_assistant_refuses_is_skipped_and_mentioned_once(self):
        ics._mentioned.clear()
        with self.assertLogs(ics._LOGGER, "DEBUG") as logs:
            for uid in ("four-a-day", "also-four-a-day", "four-a-day"):
                calendar = ics.parse(
                    wrap(
                        vevent(
                            uid,
                            "Hemmelig titel",
                            "DTSTART:20270301T080000Z",
                            "DTEND:20270301T081500Z",
                            "RRULE:FREQ=HOURLY;INTERVAL=6",
                        )
                    )
                )
                self.assertEqual(ics.occurrences(calendar, date(2027, 3, 1), date(2027, 3, 8)), [])
        warnings = [r.getMessage() for r in logs.records if r.levelno >= logging.WARNING]
        self.assertEqual(len(warnings), 1, "once, however many such events there are")
        self.assertNotIn("four-a-day", warnings[0], "which event it is only at debug level")
        self.assertIn("also-four-a-day", "".join(logs.output))
        self.assertNotIn("Hemmelig", "".join(logs.output))

    def test_a_file_that_cannot_be_read_is_not_quoted_in_the_log(self):
        with self.assertLogs(ics._LOGGER, "DEBUG") as logs:
            self.assertIsNone(ics.parse("Hemmelig titel"))
        self.assertNotIn("Hemmelig", "".join(logs.output))

    def test_one_refused_occurrence_leaves_the_rest_of_the_series(self):
        calendar = ics.parse(
            wrap(
                vevent(
                    "b",
                    "Hold",
                    "DTSTART;VALUE=DATE:20270301",
                    "DTEND;VALUE=DATE:20270302",
                    "RRULE:FREQ=DAILY;COUNT=3",
                ),
                vevent(
                    "b",
                    "Hold (ødelagt)",
                    "RECURRENCE-ID;VALUE=DATE:20270302",
                    "DTSTART;VALUE=DATE:20270302",
                    "DTEND;VALUE=DATE:20270303",
                ),
            )
        )

        def picky(**fields):
            if fields["summary"] == "Hold (ødelagt)":
                raise HomeAssistantError("Failed to validate CalendarEvent")
            return CalendarEvent(**fields)

        ics._mentioned.clear()
        with patch.object(ics, "CalendarEvent", picky), self.assertLogs(ics._LOGGER, "WARNING"):
            found = ics.occurrences(calendar, date(2027, 3, 1), date(2027, 3, 10))
        self.assertEqual([e.recurrence_id for e in found], ["20270301", "20270303"])

    def test_an_event_that_ends_before_it_starts_does_not_break_reading(self):
        calendar = ics.parse(
            wrap(
                vevent("backwards", "Baglæns", "DTSTART:20270301T100000Z", "DTEND:20270301T090000Z")
            )
        )
        self.assertLessEqual(len(ics.occurrences(calendar, date(2027, 3, 1), date(2027, 3, 8))), 1)

    @staticmethod
    def starts(calendar, titles=False):
        found = ics.occurrences(calendar, date(2027, 3, 1), date(2027, 4, 10))
        found.sort(key=lambda e: e.start_datetime_local)
        if titles:
            return [f"{e.start_datetime_local:%d/%m %H:%M} {e.summary}" for e in found]
        return [e.start_datetime_local.strftime("%d/%m %H:%M") for e in found]

    def test_splitting_a_series_keeps_its_deleted_occurrences_deleted(self):
        calendar = ics.parse(
            wrap(
                vevent(
                    "c",
                    "Hold",
                    f"DTSTART;{CPH}:20270302T160000",
                    f"DTEND;{CPH}:20270302T170000",
                    "RRULE:FREQ=WEEKLY;BYDAY=TU",
                    f"EXDATE;{CPH}:20270309T160000",
                    # After the clocks went forward, and written in UTC as some devices do.
                    "EXDATE:20270330T140000Z",
                )
            )
        )
        # Moved from Tuesdays at 16:00 to Wednesdays at 17:30 from the third occurrence on.
        successor = ics.update_event(
            calendar,
            {"dtstart": at(17, 17, 30), "dtend": at(17, 18, 30), "rrule": "FREQ=WEEKLY;BYDAY=WE"},
            "20270316T150000Z",
            ics.THIS_AND_FUTURE,
        )
        self.assertEqual(self.starts(calendar), ["02/03 16:00"])
        self.assertEqual(self.starts(successor), ["17/03 17:30", "24/03 17:30", "07/04 17:30"])
        text = ics.serialise(successor)
        self.assertIn("EXDATE;TZID=Europe/Copenhagen:20270331T173000", text)
        self.assertNotIn("20270309", text, "a date before the new series is not carried along")

    def test_splitting_an_all_day_series_keeps_its_deleted_days_deleted(self):
        def series():
            return ics.parse(
                wrap(
                    vevent(
                        "d",
                        "Vagt",
                        "DTSTART;VALUE=DATE:20270301",
                        "DTEND;VALUE=DATE:20270302",
                        "RRULE:FREQ=DAILY;COUNT=8",
                        "EXDATE;VALUE=DATE:20270302",
                        "EXDATE;VALUE=DATE:20270306",
                    )
                )
            )

        calendar = series()
        successor = ics.update_event(
            calendar,
            {"dtstart": date(2027, 3, 4), "dtend": date(2027, 3, 5), "summary": "Vagt (ny)"},
            "20270304",
            ics.THIS_AND_FUTURE,
        )
        self.assertEqual(self.starts(calendar), ["01/03 00:00", "03/03 00:00"])
        self.assertEqual(
            self.starts(successor), ["04/03 00:00", "05/03 00:00", "07/03 00:00", "08/03 00:00"]
        )
        self.assertIn("EXDATE;VALUE=DATE:20270302", ics.serialise(calendar))
        self.assertIn("EXDATE;VALUE=DATE:20270306", ics.serialise(successor))
        # The same when the days become timed events.
        successor = ics.update_event(
            series(), {"dtstart": at(4, 9), "dtend": at(4, 10)}, "20270304", ics.THIS_AND_FUTURE
        )
        self.assertEqual(
            self.starts(successor), ["04/03 09:00", "05/03 09:00", "07/03 09:00", "08/03 09:00"]
        )

    def test_every_error_text_is_there_in_english_and_in_danish(self):
        used = set(re.findall(r'_error\("([a-z_]+)"\)', (FOLDER / "coordinator.py").read_text()))
        files = {
            name: json.loads((FOLDER / name).read_text(encoding="utf-8"))["exceptions"]
            for name in ("strings.json", "translations/en.json", "translations/da.json")
        }
        self.assertEqual(files["strings.json"], files["translations/en.json"])
        for name, texts in files.items():
            self.assertEqual(set(texts), used, name)
            self.assertTrue(all(text["message"] for text in texts.values()), name)

    def test_the_manifest_names_its_home_and_asks_for_packages_this_home_assistant_has(self):
        manifest = json.loads((FOLDER / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["documentation"].startswith("https://github.com/"))
        self.assertEqual(manifest["issue_tracker"], manifest["documentation"] + "/issues")
        for requirement in manifest["requirements"]:
            self.assertIn("<", requirement, "an upper bound")
            self.assertTrue(is_installed(requirement), requirement)
        self.assertIn("MIT License", (FOLDER.parents[1] / "LICENSE").read_text(encoding="utf-8"))

    # --- finding 2: events that would take too long to work out ---------------------------------

    def test_a_series_that_would_take_too_long_to_work_out_is_not_expanded(self):
        def found(*lines):
            calendar = ics.parse(wrap(vevent("heavy", "Tung", *lines)))
            return len(ics.occurrences(calendar, date(2027, 3, 1), date(2027, 3, 8)))

        self.assertEqual(found("DTSTART;VALUE=DATE:00010101", "RRULE:FREQ=DAILY"), 0, "year 1")
        self.assertEqual(found("DTSTART;VALUE=DATE:19000305", "RRULE:FREQ=YEARLY"), 1, "birthday")
        self.assertEqual(found("DTSTART;VALUE=DATE:19900101", "RRULE:FREQ=DAILY"), 7)
        self.assertEqual(
            found("DTSTART;VALUE=DATE:19000101", "RRULE:FREQ=DAILY;UNTIL=19100101"), 0, "long over"
        )
        days = [f"{date(2027, 3, 1) + timedelta(days=n):%Y%m%d}" for n in range(1, 3200)]
        start = "DTSTART;VALUE=DATE:20270301"
        self.assertEqual(found(start, "RDATE;VALUE=DATE:" + ",".join(days)), 0, "3199 dates")
        self.assertEqual(found(start, "RDATE;VALUE=DATE:" + ",".join(days[:5])), 6)

    # --- finding 8: a series that moves takes its exceptions along ------------------------------

    def test_moving_a_whole_series_takes_its_deleted_and_changed_dates_along(self):
        def series():
            return ics.parse(
                wrap(
                    vevent(
                        "e",
                        "Hold",
                        f"DTSTART;{CPH}:20270302T160000",
                        f"DTEND;{CPH}:20270302T170000",
                        "RRULE:FREQ=WEEKLY;COUNT=5",
                        f"EXDATE;{CPH}:20270309T160000",
                    ),
                    vevent(
                        "e",
                        "Hold (note)",
                        f"RECURRENCE-ID;{CPH}:20270316T160000",
                        f"DTSTART;{CPH}:20270316T160000",
                        f"DTEND;{CPH}:20270316T170000",
                    ),
                    vevent(
                        "e",
                        "Hold (sen)",
                        f"RECURRENCE-ID;{CPH}:20270323T160000",
                        f"DTSTART;{CPH}:20270323T190000",
                        f"DTEND;{CPH}:20270323T200000",
                    ),
                )
            )

        moved = {"dtstart": at(2, 17, 30), "dtend": at(2, 18, 30)}
        for recurrence_id, range_ in ((None, None), ("20270302T150000Z", ics.THIS_AND_FUTURE)):
            calendar = series()
            self.assertIsNone(ics.update_event(calendar, moved, recurrence_id, range_))
            self.assertEqual(
                self.starts(calendar, titles=True),
                [
                    "02/03 17:30 Hold",
                    # The 9th was deleted and stays deleted.
                    "16/03 17:30 Hold (note)",  # changed but not moved: follows the series
                    "23/03 19:00 Hold (sen)",  # moved on its own: keeps its own time, once
                    "30/03 17:30 Hold",
                ],
            )

    def test_splitting_a_series_takes_the_changed_dates_after_the_split_along(self):
        calendar = ics.parse(
            wrap(
                vevent(
                    "k",
                    "Hold",
                    f"DTSTART;{CPH}:20270302T160000",
                    f"DTEND;{CPH}:20270302T170000",
                    "RRULE:FREQ=WEEKLY;COUNT=5",
                ),
                vevent(
                    "k",
                    "Hold (note)",
                    f"RECURRENCE-ID;{CPH}:20270323T160000",
                    f"DTSTART;{CPH}:20270323T160000",
                    f"DTEND;{CPH}:20270323T170000",
                ),
            )
        )
        successor = ics.update_event(
            calendar,
            {"dtstart": at(16, 16, 30), "dtend": at(16, 17, 30), "summary": "Hold (nyt)"},
            "20270316T150000Z",
            ics.THIS_AND_FUTURE,
        )
        self.assertEqual(self.starts(calendar), ["02/03 16:00", "09/03 16:00"])
        self.assertEqual(
            self.starts(successor, titles=True),
            ["16/03 16:30 Hold (nyt)", "23/03 16:30 Hold (note)", "30/03 16:30 Hold (nyt)"],
        )

    # --- finding 9: single dates of other kinds of series ---------------------------------------

    def test_one_date_of_an_invitation_to_single_dates_can_be_deleted_or_changed(self):
        def invitation():
            return ics.parse(
                wrap(
                    *(
                        vevent(
                            "f",
                            f"Møde {number}",
                            f"RECURRENCE-ID:202703{day}T090000Z",
                            f"DTSTART:202703{day}T090000Z",
                            f"DTEND:202703{day}T100000Z",
                        )
                        for number, day in ((1, "09"), (2, "16"), (3, "23"))
                    )
                )
            )

        calendar = invitation()
        self.assertFalse(ics.delete_event(calendar, "20270316T090000Z", None))
        self.assertEqual(
            self.starts(calendar, titles=True), ["09/03 10:00 Møde 1", "23/03 10:00 Møde 3"]
        )
        self.assertFalse(ics.delete_event(calendar, "20270323T090000Z", ics.THIS_AND_FUTURE))
        self.assertEqual(self.starts(calendar, titles=True), ["09/03 10:00 Møde 1"])
        self.assertTrue(ics.delete_event(calendar, "20270309T090000Z", None), "the last: all goes")
        calendar = invitation()
        self.assertIsNone(
            ics.update_event(calendar, {"summary": "Flyttet"}, "20270316T090000Z", None)
        )
        self.assertEqual(
            self.starts(calendar, titles=True),
            ["09/03 10:00 Møde 1", "16/03 10:00 Flyttet", "23/03 10:00 Møde 3"],
        )
        with self.assertRaises(ValueError):
            ics.delete_event(invitation(), "20270401T090000Z", None)

    def test_one_date_of_a_series_with_a_list_of_dates_can_be_deleted_or_changed(self):
        def listed():
            return ics.parse(
                wrap(
                    vevent(
                        "g",
                        "Træning",
                        "DTSTART:20270302T170000Z",
                        "DTEND:20270302T180000Z",
                        "RDATE:20270304T170000Z,20270309T170000Z",
                        "RDATE:20270311T170000Z",
                    )
                )
            )

        calendar = listed()
        self.assertFalse(ics.delete_event(calendar, "20270309T170000Z", None))
        self.assertEqual(self.starts(calendar), ["02/03 18:00", "04/03 18:00", "11/03 18:00"])
        calendar = listed()
        self.assertFalse(ics.delete_event(calendar, "20270309T170000Z", ics.THIS_AND_FUTURE))
        self.assertEqual(self.starts(calendar), ["02/03 18:00", "04/03 18:00"])
        calendar = listed()
        self.assertIsNone(ics.update_event(calendar, {"summary": "Kamp"}, "20270304T170000Z", None))
        self.assertEqual(
            self.starts(calendar, titles=True),
            [
                "02/03 18:00 Træning",
                "04/03 18:00 Kamp",
                "09/03 18:00 Træning",
                "11/03 18:00 Træning",
            ],
        )
        calendar = listed()
        successor = ics.update_event(
            calendar,
            {"dtstart": at(9, 19), "dtend": at(9, 20), "summary": "Ny tid"},
            "20270309T170000Z",
            ics.THIS_AND_FUTURE,
        )
        self.assertEqual(self.starts(calendar), ["02/03 18:00", "04/03 18:00"])
        self.assertEqual(self.starts(successor), ["09/03 19:00", "11/03 19:00"])

    def test_deleting_days_of_an_all_day_series_marks_them_as_days(self):
        calendar = ics.parse(
            wrap(
                vevent(
                    "h",
                    "Vagt",
                    "DTSTART;VALUE=DATE:20270301",
                    "DTEND;VALUE=DATE:20270302",
                    "RRULE:FREQ=DAILY;COUNT=6",
                )
            )
        )
        self.assertFalse(ics.delete_event(calendar, "20270302", None))
        self.assertIn("EXDATE;VALUE=DATE:20270302", ics.serialise(calendar))
        # An id written as a time means the day it falls on here, not the day before.
        self.assertFalse(
            ics.delete_event(calendar, "2027-03-05T00:00:00+01:00", ics.THIS_AND_FUTURE)
        )
        self.assertEqual(self.starts(calendar), ["01/03 00:00", "03/03 00:00", "04/03 00:00"])

    def test_a_day_among_times_does_not_stop_a_series_from_being_shortened(self):
        calendar = ics.parse(
            wrap(
                vevent(
                    "i",
                    "Hold",
                    "DTSTART:20270301T100000Z",
                    "DTEND:20270301T110000Z",
                    "RRULE:FREQ=DAILY;COUNT=8",
                    "EXDATE;VALUE=DATE:20270307",
                )
            )
        )
        self.assertFalse(ics.delete_event(calendar, "20270305T100000Z", ics.THIS_AND_FUTURE))
        # A day as the id of an occurrence of a timed series: the occurrence on that day.
        self.assertFalse(ics.delete_event(calendar, "20270303", None))
        self.assertEqual(self.starts(calendar), ["01/03 11:00", "02/03 11:00", "04/03 11:00"])

    def test_a_new_start_without_a_new_end_keeps_the_length(self):
        calendar = ics.parse(
            wrap(
                vevent(
                    "j", "Møde", f"DTSTART;{CPH}:20270310T100000", f"DTEND;{CPH}:20270310T113000"
                )
            )
        )
        ics.update_event(calendar, {"dtstart": at(10, 14)}, None, None)
        (event,) = ics.occurrences(calendar, date(2027, 3, 1), date(2027, 4, 1))
        self.assertEqual(
            (event.start_datetime_local, event.end_datetime_local), (at(10, 14), at(10, 15, 30))
        )


class ClientTests(unittest.IsolatedAsyncioTestCase):
    """The CalDAV client on its own, against the fake iCloud (no Home Assistant)."""

    async def asyncSetUp(self):
        self.server = FakeICloud()
        seed(self.server)
        self.url = await self.server.start()
        self.session = aiohttp.ClientSession()
        self.client = caldav.ICloudClient(
            self.session, self.server.apple_id, self.server.password, self.url
        )
        self.dentist = f"{self.url}{HOME}ellen/dentist.ics"

    async def asyncTearDown(self):
        await self.session.close()
        await self.server.stop()

    async def test_the_password_never_travels_unencrypted(self):
        real = caldav.ICloudClient(self.session, "a@example.com", "x", "https://caldav.icloud.com")
        self.assertTrue(real._trusted("https://caldav.icloud.com/1/"))
        self.assertTrue(real._trusted("https://p12-caldav.icloud.com/1/"))
        for address in (
            "http://caldav.icloud.com/1/",
            "http://p12-caldav.icloud.com/1/",
            "http://127.0.0.1/1/",
            "https://caldav.icloud.com:x/",
            "https://example.com/1/",
            "ftp://caldav.icloud.com/1/",
        ):
            self.assertFalse(real._trusted(address), address)
        # Only the stand-in on this machine itself is reached without encryption.
        self.assertTrue(self.client._trusted(f"{self.url}/1/"))
        self.assertFalse(self.client._trusted(f"http://localhost:{self.server.port}/1/"))
        self.assertFalse(self.client._trusted(f"http://127.0.0.1:{self.server.port + 1}/1/"))
        elsewhere = caldav.ICloudClient(self.session, "a@example.com", "x", "http://example.com")
        self.assertFalse(elsewhere._trusted("http://example.com/1/"))

    async def test_an_answer_that_is_too_large_is_refused(self):
        calendars = await self.client.async_get_calendars()
        ellen = next(c for c in calendars if c.name == "Ellen")
        self.assertEqual(len(await self.client.async_get_resources(ellen.url)), 4)
        with patch.object(caldav, "MAX_RESPONSE_BYTES", 1000):
            with self.assertRaises(caldav.ICloudError):
                await self.client.async_get_resources(ellen.url)

    async def test_bytes_that_are_not_text_do_not_break_reading(self):
        self.server.garbled = True
        resource = await self.client.async_get_resource(self.dentist)
        self.assertIn("SUMMARY:Tandlæge", resource.ics)

    async def test_a_busy_server_says_how_long_to_wait(self):
        self.server.fail("PROPFIND", status=503, headers={"Retry-After": "120"})
        with self.assertRaises(caldav.ICloudBusyError) as caught:
            await self.client.async_get_calendars()
        self.assertEqual(caught.exception.retry_after, 120)
        self.assertEqual(caldav._retry_after("999999"), 3600, "never longer than an hour")
        self.assertIsNone(caldav._retry_after("soon"))
        later = format_datetime(datetime.now(UTC) + timedelta(seconds=90), usegmt=True)
        self.assertAlmostEqual(caldav._retry_after(later), 90, delta=5)

    async def test_errors_do_not_name_the_address(self):
        with self.assertRaises(caldav.ICloudNotFoundError) as caught:
            await self.client.async_get_resource(self.dentist.replace("dentist", "missing"))
        self.assertNotIn("1234567", str(caught.exception))
        await self.server.stop()
        with self.assertRaises(caldav.ICloudError) as caught:
            await self.client.async_get_resource(self.dentist)
        self.assertNotIn("1234567", str(caught.exception))
        self.assertNotIn("127.0.0.1", str(caught.exception))

    async def test_nothing_is_saved_without_a_version_mark(self):
        for etag in (None, ""):
            with self.assertRaises(caldav.ICloudError):
                await self.client.async_put(self.dentist, "BEGIN:VCALENDAR", etag=etag)
        self.assertEqual(self.server.count("PUT"), 0)


if __name__ == "__main__":
    unittest.main()
