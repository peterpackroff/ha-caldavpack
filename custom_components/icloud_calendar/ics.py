"""Read and change iCalendar text: expand series, build events, edit one or all occurrences."""

from __future__ import annotations

import copy
import logging
import uuid
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import recurring_ical_events
from homeassistant.components.calendar import CalendarEvent
from homeassistant.util import dt as dt_util
from icalendar import Calendar, Event, vRecur

_LOGGER = logging.getLogger(__name__)

THIS_AND_FUTURE = "THISANDFUTURE"
PRODID = "-//Home Assistant//CalDavPack//EN"
MAX_PER_DAY = 48  # a series that repeats more often than this is not expanded
MAX_STEPS = 50_000  # nor one that takes more occurrences than this to get from its start to now
MAX_LISTED = 3_000  # nor an event with more single dates (added, deleted or changed) than this

type Moment = date | datetime


# --- small helpers ---------------------------------------------------------------------------


def _is_date(value: Any) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


def _as_utc(value: datetime) -> datetime:
    """Floating times (no zone) are taken to be in Home Assistant's time zone."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt_util.get_default_time_zone())
    return value.astimezone(UTC)


def moment_key(value: Moment) -> date | datetime:
    """Something that compares equal for the same instant, whatever zone it was written in."""
    return value if _is_date(value) else _as_utc(value)  # type: ignore[arg-type]


def _day_in(value: Moment, zone: Any) -> date:
    """The calendar day of `value` as a clock in `zone` shows it."""
    if _is_date(value):
        return value  # type: ignore[return-value]
    return _as_utc(value).astimezone(zone).date()  # type: ignore[arg-type]


def format_recurrence_id(value: Moment) -> str:
    if _is_date(value):
        return value.strftime("%Y%m%d")  # type: ignore[union-attr]
    return _as_utc(value).strftime("%Y%m%dT%H%M%SZ")  # type: ignore[arg-type]


def parse_recurrence_id(text: str) -> Moment:
    text = text.strip()
    if len(text) == 8 and text.isdigit():
        return datetime.strptime(text, "%Y%m%d").date()
    for pattern in ("%Y%m%dT%H%M%SZ", "%Y%m%dT%H%M%S"):
        try:
            parsed = datetime.strptime(text, pattern)
        except ValueError:
            continue
        return parsed.replace(tzinfo=UTC)
    # Also accept what the frontend may format itself.
    if (parsed_iso := dt_util.parse_datetime(text)) is not None:
        return _as_utc(parsed_iso)
    if (parsed_date := dt_util.parse_date(text)) is not None:
        return parsed_date
    raise ValueError(f"Not a recurrence id: {text!r}")


def parse(text: str) -> Calendar | None:
    """Parse one `.ics` file; a broken file is skipped instead of breaking the whole calendar."""
    try:
        return Calendar.from_ical(text)
    except Exception as err:  # noqa: BLE001 - icalendar raises many kinds of errors
        # Only the kind of error: its text can quote the event.
        _LOGGER.debug("Skipping an event file that could not be read (%s)", type(err).__name__)
        return None


def calendar_uid(calendar: Calendar) -> str | None:
    for component in calendar.walk("VEVENT"):
        if uid := component.get("uid"):
            return str(uid)
    return None


def _split(calendar: Calendar) -> tuple[Event | None, list[Event]]:
    """The master event of the series and its single-occurrence changes."""
    master = None
    overrides: list[Event] = []
    for component in calendar.walk("VEVENT"):
        if component.get("recurrence-id") is not None:
            overrides.append(component)
        elif master is None:
            master = component
    return master, overrides


def _text(component: Event, name: str) -> str | None:
    value = component.get(name)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _rrule_text(component: Event | None) -> str | None:
    if component is None or (rule := component.get("rrule")) is None:
        return None
    rule = rule[0] if isinstance(rule, list) else rule
    return rule.to_ical().decode()


def same_rule(first: Calendar, second: Calendar) -> bool:
    """Whether two versions of a series repeat, and end, in the same way."""
    return _rrule_text(_split(first)[0]) == _rrule_text(_split(second)[0])


def _times(component: Event) -> tuple[Moment, Moment]:
    start = component.decoded("dtstart")
    if component.get("dtend") is not None:
        end = component.decoded("dtend")
    elif component.get("duration") is not None:
        end = start + component.decoded("duration")
    else:
        end = start + timedelta(days=1) if _is_date(start) else start
    if not _is_date(start) and isinstance(start, datetime) and start.tzinfo is None:
        start = start.replace(tzinfo=dt_util.get_default_time_zone())
    if not _is_date(end) and isinstance(end, datetime) and end.tzinfo is None:
        end = end.replace(tzinfo=dt_util.get_default_time_zone())
    return start, end


# --- reading ---------------------------------------------------------------------------------

_DAYS_IN = {"DAILY": 1, "WEEKLY": 7, "MONTHLY": 28, "YEARLY": 365}


def _rules(component: Event) -> list[Any]:
    rules = component.get("rrule") or []
    return [
        rule for rule in (rules if isinstance(rules, list) else [rules]) if hasattr(rule, "get")
    ]


def _listed(component: Event, name: str) -> list[Any]:
    """The values of a date list (EXDATE or RDATE): days, times, or periods as (start, end)."""
    entries = component.get(name)
    if entries is None:
        return []
    return [
        value.dt
        for entry in (entries if isinstance(entries, list) else [entries])
        for value in getattr(entry, "dts", [])
    ]


def _number(rule: Any, part: str) -> int | None:
    try:
        return int(rule[part][0]) if part in rule else None
    except TypeError, ValueError, IndexError:
        return None


def _per_day(rule: Any) -> float | None:
    """At most how many occurrences a day a rule gives. None for "every minute" and the like."""
    frequency = str((rule.get("FREQ") or [""])[0]).upper()
    if frequency in ("SECONDLY", "MINUTELY"):
        return None
    times = 1
    for part in ("BYHOUR", "BYMINUTE", "BYSECOND"):
        if not (part == "BYHOUR" and frequency == "HOURLY"):
            times *= len(rule.get(part, [])) or 1
    if frequency == "HOURLY":
        return 24 * times
    # A rule can pick several days out of each week, month or year, but never more than all.
    by_day, by_month_day = len(rule.get("BYDAY", [])), len(rule.get("BYMONTHDAY", []))
    if frequency == "WEEKLY":
        picked = by_day or 1
    elif frequency == "MONTHLY":
        picked = by_month_day + 5 * by_day or 1
    elif frequency == "YEARLY":
        pickers = by_day or by_month_day or rule.get("BYYEARDAY") or rule.get("BYWEEKNO")
        picked = 365 if pickers else len(rule.get("BYMONTH", [])) or 1
    else:
        picked = 1
    return min(picked / _DAYS_IN.get(frequency, 1), 1) * times


def _steps(rule: Any, per_day: float, start: Moment, until: Moment) -> float:
    """About how many occurrences have to be gone through from `start` to reach `until`."""
    last = rule.get("UNTIL", [None])[0]
    if last is not None and _day_in(last, UTC) < _day_in(until, UTC):
        until = last
    steps = (_day_in(until, UTC) - _day_in(start, UTC)).days * per_day
    steps /= max(_number(rule, "INTERVAL") or 1, 1)
    count = _number(rule, "COUNT")
    return steps if count is None else min(steps, count)


def _too_heavy(calendar: Calendar, until: Moment) -> str | None:
    """Why an event would take too long to work out, if it would.

    A rule like "every second" would be expanded into millions of events; a series that began
    in the year 1 has to be followed all the way to today; and every single date in a very
    long list is looked at each time.
    """
    listed = 0
    for component in calendar.walk("VEVENT"):
        listed += (component.get("recurrence-id") is not None) + sum(
            len(_listed(component, name)) for name in ("rdate", "exdate")
        )
        for rule in _rules(component):
            per_day = _per_day(rule)
            if per_day is None or per_day > MAX_PER_DAY:
                return "that repeats too often"
            try:
                steps = _steps(rule, per_day, component.decoded("dtstart"), until)
            except Exception:  # noqa: BLE001 - a broken start or end: the expander decides
                continue
            if steps > MAX_STEPS:
                return "whose series started too long ago"
    return "with too many single dates" if listed > MAX_LISTED else None


_mentioned: set[tuple[str, str | None]] = set()  # what the log already has


def _mention(calendar: Calendar, reason: str, detail: str = "") -> None:
    """Say that an event is left out: once for each reason, never with its title.

    Which event it is (the UID) only goes to the debug log, once for each event.
    """
    if len(_mentioned) > 10_000:
        _mentioned.clear()
    if (reason, None) not in _mentioned:
        _mentioned.add((reason, None))
        _LOGGER.warning("Skipping an event %s (more of them are not mentioned again)", reason)
    uid = calendar_uid(calendar) or ""
    if (reason, uid) not in _mentioned:
        _mentioned.add((reason, uid))
        _LOGGER.debug("Skipping the event with UID %s, an event %s %s", uid, reason, detail)


def occurrences(calendar: Calendar, start: Moment, end: Moment) -> list[CalendarEvent]:
    """Every occurrence of the events in one file that touches [start, end).

    An occurrence that Home Assistant refuses is left out instead of failing the whole update.
    """
    master, overrides = _split(calendar)
    rrule = _rrule_text(master)
    # Only real series get a recurrence id; the expander stamps one on every occurrence it
    # returns, also on single events.
    is_series = bool(overrides or _is_series(master))
    if reason := _too_heavy(calendar, start):
        _mention(calendar, reason)
        return []
    try:
        found = recurring_ical_events.of(calendar).between(start, end)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not expand an event (%s)", type(err).__name__)
        return []
    events: list[CalendarEvent] = []
    for component in found:
        try:
            event_start, event_end = _times(component)
        except Exception:  # noqa: BLE001
            continue
        try:
            recurrence_id = None
            if is_series:
                original = component.get("recurrence-id")
                recurrence_id = format_recurrence_id(
                    component.decoded("recurrence-id") if original is not None else event_start
                )
            # CalendarEvent checks itself and raises, for example on FREQ=HOURLY.
            events.append(
                CalendarEvent(
                    start=event_start,
                    end=event_end,
                    summary=_text(component, "summary") or "",
                    description=_text(component, "description"),
                    location=_text(component, "location"),
                    uid=_text(component, "uid"),
                    recurrence_id=recurrence_id,
                    rrule=rrule if is_series else None,
                )
            )
        except Exception as err:  # noqa: BLE001 - one faulty event must not take every calendar down
            _mention(
                calendar,
                "that Home Assistant cannot show, for example because it repeats more often "
                "than daily",
                f"({type(err).__name__})",
            )
    return events


# --- writing ---------------------------------------------------------------------------------


def _finish(calendar: Calendar) -> str:
    """Serialise, adding the time zone definitions that iCloud insists on."""
    if hasattr(calendar, "add_missing_timezones"):
        try:
            calendar.add_missing_timezones()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not add time zone definitions (%s)", type(err).__name__)
    return calendar.to_ical().decode()


def serialise(calendar: Calendar) -> str:
    return _finish(calendar)


def _replace(component: Event, name: str, value: Any) -> None:
    component.pop(name, None)
    if value is not None and value != "":
        component.add(name, value)


def _touch(component: Event) -> None:
    now = datetime.now(UTC)
    _replace(component, "dtstamp", now)
    _replace(component, "last-modified", now)
    sequence = component.get("sequence")
    _replace(component, "sequence", (int(sequence) if sequence is not None else 0) + 1)


def _apply_fields(component: Event, fields: dict[str, Any], *, recurring_override: bool) -> None:
    """Copy the fields Home Assistant sent onto an event; fields that are missing stay as they are."""
    if "summary" in fields:
        component.pop("summary", None)
        component.add("summary", fields["summary"] or "")
    for name in ("description", "location"):
        if name in fields:
            _replace(component, name, fields[name])
    if "dtstart" in fields:
        length = None
        if "dtend" not in fields and component.get("dtend") is not None:
            # A new start without a new end keeps the old length.
            start, end = _times(component)
            length = end - start  # type: ignore[operator]
        _replace(component, "dtstart", fields["dtstart"])
        if length is not None:
            _replace(component, "dtend", fields["dtstart"] + length)
    if "dtend" in fields:
        component.pop("duration", None)
        _replace(component, "dtend", fields["dtend"])
    if "rrule" in fields and not recurring_override:
        rule = fields["rrule"]
        component.pop("rrule", None)
        if rule:
            component.add("rrule", vRecur.from_ical(rule))
    _touch(component)


def new_event(fields: dict[str, Any]) -> tuple[str, str]:
    """A brand new single or recurring event: returns (uid, ics text)."""
    uid = f"{uuid.uuid4()}".upper()
    calendar = Calendar()
    calendar.add("prodid", PRODID)
    calendar.add("version", "2.0")
    event = Event()
    event.add("uid", uid)
    event.add("created", datetime.now(UTC))
    _apply_fields(event, fields, recurring_override=False)
    event.pop("sequence", None)
    calendar.add_component(event)
    return uid, _finish(calendar)


def _find_override(overrides: Iterable[Event], rid: Moment) -> Event | None:
    wanted = moment_key(rid)
    for override in overrides:
        if moment_key(override.decoded("recurrence-id")) == wanted:
            return override
    return None


def _remove_from_calendar(calendar: Calendar, component: Event) -> None:
    calendar.subcomponents = [c for c in calendar.subcomponents if c is not component]


def _first(value: Any) -> Moment:
    """The moment a listed value starts at: a period is a pair."""
    return value[0] if isinstance(value, tuple) else value


def _set_listed(component: Event, name: str, values: Iterable[Any]) -> None:
    """Write a date list (EXDATE or RDATE) anew, each value as the kind it is."""
    component.pop(name, None)
    for value in values:
        if isinstance(value, tuple):
            component.add(name, [value], parameters={"VALUE": "PERIOD"})
        elif _is_date(value):
            # A whole day has to say so, or it is read as a time.
            component.add(name, value, parameters={"VALUE": "DATE"})
        else:
            component.add(name, value)


def _add_exdate(component: Event, value: Moment) -> None:
    """Mark one occurrence as deleted."""
    _set_listed(component, "exdate", [*_listed(component, "exdate"), value])


def _on_or_after(value: Moment, rid: Moment) -> bool:
    first, second = moment_key(value), moment_key(rid)
    if _is_date(first) != _is_date(second):  # a date among times: compare the days
        first = first if _is_date(first) else first.date()  # type: ignore[union-attr]
        second = second if _is_date(second) else second.date()  # type: ignore[union-attr]
    return first >= second  # type: ignore[operator]


def _moved(value: Moment, old_start: Moment, new_start: Moment) -> Moment:
    """Where the occurrence at `value` is after its series moved from `old_start` to `new_start`.

    It moves by whole days and takes over the new time of day, so the result is exactly the
    start of an occurrence of the moved series: EXDATE only removes what it matches exactly.
    """
    zone = getattr(old_start, "tzinfo", None) or dt_util.get_default_time_zone()
    new_day = new_start if _is_date(new_start) else new_start.date()  # type: ignore[union-attr]
    moved_day = _day_in(value, zone) + (new_day - _day_in(old_start, zone))
    if _is_date(new_start):
        return moved_day
    return datetime.combine(moved_day, new_start.timetz())  # type: ignore[union-attr]


def _moved_listed(value: Any, old_start: Moment, new_start: Moment) -> Any:
    """The same for a value of a date list, which may be a period."""
    start = _moved(_first(value), old_start, new_start)
    if not isinstance(value, tuple) or _is_date(start):
        return start
    length = value[1] if isinstance(value[1], timedelta) else value[1] - value[0]
    return (start, length if isinstance(value[1], timedelta) else start + length)


def _same_kind(rid: Moment, start: Moment) -> Moment:
    """`rid` as the series itself writes its occurrences: a day for whole days, else a time."""
    if _is_date(start):
        return rid if _is_date(rid) else dt_util.as_local(_as_utc(rid)).date()  # type: ignore[arg-type]
    if _is_date(rid):
        # The occurrence on that day, at the time of day of the series.
        if start.tzinfo is None:  # type: ignore[union-attr]
            start = start.replace(tzinfo=dt_util.get_default_time_zone())  # type: ignore[union-attr, call-arg]
        return datetime.combine(rid, start.timetz())  # type: ignore[union-attr]
    return rid


def _is_series(master: Event | None) -> bool:
    """Repeating by a rule or by a list of dates."""
    return master is not None and bool(master.get("rrule") or master.get("rdate"))


def _until_before(rid: Moment, start: Moment) -> Moment:
    """The last moment a series that stops before `rid` may still have an occurrence on.

    It is written the way the series' own start is: without a time zone when that has none.
    """
    if _is_date(rid):
        return rid - timedelta(days=1)
    last = _as_utc(rid) - timedelta(seconds=1)  # type: ignore[arg-type]
    if not _is_date(start) and start.tzinfo is None:  # type: ignore[union-attr]
        return last.astimezone(dt_util.get_default_time_zone()).replace(tzinfo=None)
    return last


def _truncate(calendar: Calendar, master: Event, overrides: list[Event], rid: Moment) -> None:
    """Make a series end just before the occurrence `rid`."""
    rule = master.get("rrule")
    rule = rule[0] if isinstance(rule, list) else rule
    if rule is not None:
        rule.pop("COUNT", None)
        rule["UNTIL"] = [_until_before(rid, master.decoded("dtstart"))]
        master.pop("rrule", None)
        master.add("rrule", rule)
    for override in overrides:
        if _on_or_after(override.decoded("recurrence-id"), rid):
            _remove_from_calendar(calendar, override)
    # A list of added dates ends there too; deleted dates after the end no longer matter.
    for name in ("rdate", "exdate"):
        if values := _listed(master, name):
            _set_listed(master, name, [v for v in values if not _on_or_after(_first(v), rid)])
    _touch(master)


def _is_first_occurrence(master: Event, rid: Moment) -> bool:
    return moment_key(master.decoded("dtstart")) == moment_key(rid)


def _in_series(overrides: list[Event], recurrence_id: str, range_: str | None) -> list[Event]:
    """The single dates that a change is about, in a file that holds nothing but single dates.

    That is an invitation to some dates of a series that somebody else owns.
    """
    rid = _same_kind(parse_recurrence_id(recurrence_id), overrides[0].decoded("recurrence-id"))
    if range_ == THIS_AND_FUTURE:
        found = [o for o in overrides if _on_or_after(o.decoded("recurrence-id"), rid)]
    else:
        found = [o for o in overrides if moment_key(o.decoded("recurrence-id")) == moment_key(rid)]
    if not found:
        raise ValueError("The event has no such date")
    return found


def delete_event(calendar: Calendar, recurrence_id: str | None, range_: str | None) -> bool:
    """Remove an event or some occurrences, in place. True when the whole file must go."""
    master, overrides = _split(calendar)
    if not recurrence_id or (master is None and not overrides):
        return True
    if master is None:
        doomed = _in_series(overrides, recurrence_id, range_)
        for override in doomed:
            _remove_from_calendar(calendar, override)
        return len(doomed) == len(overrides)
    rid = _same_kind(parse_recurrence_id(recurrence_id), master.decoded("dtstart"))
    if not _is_series(master) and _find_override(overrides, rid) is None:
        return True  # a single event: its only occurrence is the event itself
    if range_ == THIS_AND_FUTURE:
        if _is_first_occurrence(master, rid):
            return True
        _truncate(calendar, master, overrides, rid)
        return False
    if override := _find_override(overrides, rid):
        _remove_from_calendar(calendar, override)
    # The master's own time is the type EXDATE must match.
    _add_exdate(master, rid if _is_date(rid) else _as_utc(rid))  # type: ignore[arg-type]
    _touch(master)
    return False


def update_event(
    calendar: Calendar,
    fields: dict[str, Any],
    recurrence_id: str | None,
    range_: str | None,
) -> Calendar | None:
    """Change an event or some occurrences in place.

    Returns a second file when the change splits a series in two ("this and all future").
    """
    master, overrides = _split(calendar)
    if master is None:
        if not overrides:
            raise ValueError("The file has no event")
        if recurrence_id:
            chosen = _in_series(overrides, recurrence_id, None)
        elif len(overrides) == 1:
            chosen = overrides
        else:
            raise ValueError("The event has several dates and none was chosen")
        _apply_fields(chosen[0], fields, recurring_override=True)
        return None
    if not recurrence_id:
        _change_series(master, overrides, fields)
        return None
    rid = _same_kind(parse_recurrence_id(recurrence_id), master.decoded("dtstart"))
    if not _is_series(master) and _find_override(overrides, rid) is None:
        _apply_fields(master, fields, recurring_override=False)
        return None
    if range_ == THIS_AND_FUTURE:
        if _is_first_occurrence(master, rid):
            _change_series(master, overrides, fields)
            return None
        return _split_series(calendar, master, overrides, fields, rid)
    override = _find_override(overrides, rid)
    if override is None:
        override = _override_from(master, rid)
        calendar.add_component(override)
    _apply_fields(override, fields, recurring_override=True)
    return None


def _same_zone(first: Moment, second: Moment) -> bool:
    zones = [getattr(value, "tzinfo", None) for value in (first, second)]
    keys = [getattr(zone, "key", None) for zone in zones]
    return zones[0] is zones[1] or (keys[0] is not None and keys[0] == keys[1])


def _change_series(master: Event, overrides: list[Event], fields: dict[str, Any]) -> None:
    """Change every occurrence of a series (or a single event).

    When the series moves to another day or time, what was deleted, added or changed one date
    at a time moves along: those exceptions only count while they point exactly at an
    occurrence, so left behind the deleted ones would come back and the changed ones double.
    """
    old_start = _times(master)[0]
    _apply_fields(master, fields, recurring_override=False)
    new_start = _times(master)[0]
    if (
        _is_date(old_start) == _is_date(new_start)
        and moment_key(old_start) == moment_key(new_start)
        and _same_zone(old_start, new_start)
    ):
        return
    for name in ("exdate", "rdate"):
        if values := _listed(master, name):
            _set_listed(master, name, [_moved_listed(v, old_start, new_start) for v in values])
    series_length = _times(master)[1] - new_start  # type: ignore[operator]
    for override in overrides:
        old_rid = override.decoded("recurrence-id")
        new_rid = _moved(old_rid, old_start, new_start)
        start, end = _times(override)
        if _is_date(start) == _is_date(old_rid) and moment_key(start) == moment_key(old_rid):
            # This date was changed but not moved, so it stays at the time of its series. A
            # date that was moved on its own keeps the time it was given.
            kept = _is_date(new_rid) == _is_date(old_rid)
            length = end - start if kept else series_length  # type: ignore[operator]
            _replace(override, "dtstart", new_rid)
            override.pop("dtend", None)
            override.pop("duration", None)
            _replace(override, "dtend", new_rid + length)
        _replace(override, "recurrence-id", new_rid)


def _override_from(master: Event, rid: Moment) -> Event:
    """A one-occurrence copy of the series, anchored at the occurrence that is being changed."""
    override = copy.deepcopy(master)
    for name in ("rrule", "rdate", "exdate", "exrule", "sequence"):
        override.pop(name, None)
    start, end = _times(master)
    # The occurrence starts exactly at `rid`; write it in the series' own time zone.
    new_start = rid if _is_date(start) else _as_utc(rid).astimezone(start.tzinfo)  # type: ignore[union-attr]
    new_end = new_start + (end - start)  # type: ignore[operator]
    _replace(override, "dtstart", new_start)
    override.pop("dtend", None)
    override.pop("duration", None)
    _replace(override, "dtend", new_end)
    _replace(override, "recurrence-id", new_start)
    return override


def _split_series(
    calendar: Calendar,
    master: Event,
    overrides: list[Event],
    fields: dict[str, Any],
    rid: Moment,
) -> Calendar:
    """Stop the old series before `rid` and start a new series there with the new fields."""
    successor_master = copy.deepcopy(master)
    successor_overrides = [
        copy.deepcopy(o) for o in overrides if _on_or_after(o.decoded("recurrence-id"), rid)
    ]
    remaining = _remaining_count(master, rid)
    _truncate(calendar, master, overrides, rid)

    new_uid = f"{uuid.uuid4()}".upper()
    successor = Calendar()
    successor.add("prodid", PRODID)
    successor.add("version", "2.0")
    start, end = _times(master)
    # The edited occurrence defines the new series' start unless the form says otherwise.
    anchor_start = rid if _is_date(start) else _as_utc(rid).astimezone(start.tzinfo)  # type: ignore[union-attr]
    # Dates that were deleted one by one stay deleted in the new series, and added dates stay
    # added: those from the split on (the split itself is where the new series starts).
    for name in ("exdate", "rdate"):
        if values := _listed(successor_master, name):
            later = [
                value
                for value in values
                if _on_or_after(_first(value), rid)
                and not (name == "rdate" and moment_key(_first(value)) == moment_key(rid))
            ]
            _set_listed(successor_master, name, later)
    successor_master.pop("recurrence-id", None)
    _replace(successor_master, "uid", new_uid)
    _replace(successor_master, "dtstart", anchor_start)
    successor_master.pop("dtend", None)
    successor_master.pop("duration", None)
    _replace(successor_master, "dtend", anchor_start + (end - start))  # type: ignore[operator]
    rule = successor_master.get("rrule")
    rule = rule[0] if isinstance(rule, list) else rule
    if rule is not None and remaining is not None:
        rule["COUNT"] = [remaining]
        successor_master.pop("rrule", None)
        successor_master.add("rrule", rule)
    successor_master.pop("sequence", None)
    # The new series may start at another day or time than the old one had there: the dates
    # that were deleted, added or changed one by one after the split move along.
    _change_series(successor_master, successor_overrides, fields)
    successor_master.pop("sequence", None)
    successor.add_component(successor_master)
    for override in successor_overrides:
        _replace(override, "uid", new_uid)
        successor.add_component(override)
    return successor


def _remaining_count(master: Event, rid: Moment) -> int | None:
    """If the series has a COUNT, how many occurrences are left from `rid` on."""
    rule = master.get("rrule")
    rule = rule[0] if isinstance(rule, list) else rule
    if rule is None or "COUNT" not in rule:
        return None
    total = int(rule["COUNT"][0])
    probe = Calendar()
    probe_master = copy.deepcopy(master)
    probe_master.pop("exdate", None)
    probe_rule = probe_master.get("rrule")
    probe_rule = probe_rule[0] if isinstance(probe_rule, list) else probe_rule
    probe_rule.pop("COUNT", None)
    probe_rule["UNTIL"] = [_until_before(rid, master.decoded("dtstart"))]
    probe_master.pop("rrule", None)
    probe_master.add("rrule", probe_rule)
    probe.add_component(probe_master)
    if _too_heavy(probe, rid):
        return None
    start = master.decoded("dtstart")
    begin = start - timedelta(days=1) if _is_date(start) else _as_utc(start) - timedelta(days=1)  # type: ignore[arg-type]
    finish = rid if _is_date(rid) else _as_utc(rid)
    try:
        before = len(recurring_ical_events.of(probe).between(begin, finish))
    except Exception:  # noqa: BLE001
        return None
    return max(total - before, 1)
