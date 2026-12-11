"""Public MSU Sarov schedule reader; never writes to the source."""
from collections import Counter
from datetime import datetime, time, timedelta
from hashlib import sha256
import json
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from rules import RULES_VERSION, apply_skt225_rules, normalize_subject, slot_hold

API_URL = "https://sarov.msu.ru/api/public/schedule"
GROUP = "СКТ-225"
PREFIX = "СКТ"
COURSE = 2
MOSCOW = ZoneInfo("Europe/Moscow")


class ScheduleError(ValueError):
    """Do not publish or apply partially validated schedule data."""


def source_url(day):
    return API_URL + "?" + urlencode({"course": COURSE, "date": day.isoformat()})


def fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode()).hexdigest()


def read_day(day):
    request = Request(source_url(day), headers={"Accept": "application/json"})
    with urlopen(request, timeout=15) as response:
        if response.headers.get_content_type() != "application/json":
            raise ScheduleError("Schedule API did not return JSON")
        return json.load(response)


def category(title):
    title = normalize_subject(title)
    if re.match(r"^(?:рабочая\s+)?встреча\b", title):
        return "meetings"
    if re.match(r"^(?:нир\b|научно[- ]исследовательская работа\b|"
                r"(?:(?:учебная|производственная|преддипломная)\s+)?практика\b)", title):
        return "practice"
    return "classes"


def interval(day, slot):
    start, end = [datetime.combine(day, time.fromisoformat(slot[key]), MOSCOW)
                  for key in ("start", "end")]
    if start >= end:
        raise ScheduleError("Invalid lesson interval")
    return start.isoformat(), end.isoformat()


def parse_day(day, data):
    if data["course"] != COURSE or data["date"] != day.isoformat():
        raise ScheduleError("Schedule API returned the wrong course or day")
    published = datetime.fromisoformat(data["published_at"])
    semester = data["semester"]
    if not semester["id"] or not semester["name"] or not semester["academic_year"]:
        raise ScheduleError("Schedule API has no published semester")
    groups = {g["prefix"]: g["name"] for g in data["groups"]}
    if groups.get(PREFIX) != GROUP or len(groups) != len(data["groups"]):
        raise ScheduleError(f"Schedule API did not confirm {GROUP}")
    slots = {str(s["number"]): interval(day, s) for s in data["slots"]}
    if not slots or len(slots) != len(data["slots"]):
        raise ScheduleError("Schedule API did not confirm the slot grid")
    seen, events = set(), []
    for row in data["lessons"]:
        if row["group"] not in groups or row["group"] not in row["groups"]:
            raise ScheduleError("Inconsistent lesson group")
        if row["group"] != PREFIX:
            continue  # Joint lessons are repeated once per group by the API.
        if str(row["slot"]["number"]) not in slots:
            raise ScheduleError("Unknown lesson slot")
        start, end = interval(day, row["slot"])
        details = row["public_details"].strip()
        subgroups = row["subgroups"]
        if not isinstance(subgroups, list):
            raise ScheduleError("Malformed subgroups")
        if not row["title"].strip() and not subgroups:
            raise ScheduleError("Missing lesson title")
        options = [row] if row["title"].strip() else subgroups
        eligible = 0
        for option in options:
            title = re.sub(r"\s*\(второй курс\)\s*$", "", option["title"], flags=re.I).strip()
            if not title or type(option["online"]) is not bool:
                raise ScheduleError("Malformed lesson")
            cal = category(title)
            if details.casefold() == "семинар" and not title.casefold().endswith("(семинар)"):
                title += " (семинар)"
            room = option["room"].strip()
            if cal == "practice" and not room and details.casefold() in {"внииэф", "нир: внииэф"}:
                room = "ВНИИЭФ"
            key = (start, end, normalize_subject(title), room)
            if key in seen:
                raise ScheduleError("Duplicate or indistinguishable target lesson")
            seen.add(key)
            eligible += apply_skt225_rules(title).include and not slot_hold(start, title)
            events.append({"subject": title, "teacher": option["teacher"].strip(), "room": room,
                           "details": details, "online": option["online"],
                           "subgroups": [option["label"]] if option is not row else subgroups,
                           "start": start, "end": end, "date": day.isoformat(),
                           "calendar": cal, "source_url": source_url(day)})
        if eligible > 1:
            raise ScheduleError("Multiple eligible subgroups at the same time")
    return (semester["id"], semester["name"], semester["academic_year"], published), events, slots


def build_week(monday, reader=read_day):
    if monday.weekday() != 0:
        raise ScheduleError("Week must start on Monday")
    week_id = monday.isoformat()
    events, exclusions, coverage, revisions = [], [], [], set()
    for offset in range(7):
        day = monday + timedelta(days=offset)
        try:
            revision, rows, slots = parse_day(day, reader(day))
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ScheduleError(f"Invalid schedule response for {day}: {type(exc).__name__}") from exc
        revisions.add(revision)
        if rows:
            # Empty target days cannot authorize removal of existing events.
            starts, ends = zip(*slots.values())
            coverage.append({"start": min(starts), "end": max(ends)})
        for row in rows:
            decision = apply_skt225_rules(row["subject"])
            reason = slot_hold(row["start"], row["subject"]) or decision.reason
            if reason:
                exclusions.append(row | {"reason": reason})
            else:
                events.append(row)
    held_days = {row["date"] for row in exclusions if slot_hold(row["start"], row["subject"])}
    coverage = [span for span in coverage if span["start"][:10] not in held_days]
    if len(revisions) != 1:
        raise ScheduleError("Schedule publication changed during the weekly read")
    semester, *_ = next(iter(revisions))
    events.sort(key=lambda e: (e["start"], e["end"], normalize_subject(e["subject"]), e["room"]))
    occurrences = Counter()
    for event in events:
        subject = normalize_subject(event["subject"])
        occurrences[subject] += 1
        event["source_id"] = "skt225-" + fingerprint(
            [GROUP, semester, week_id, subject, occurrences[subject]])[:24]
    window_start = datetime.combine(monday, time.min, MOSCOW).isoformat()
    window_end = datetime.combine(monday + timedelta(days=7), time.min, MOSCOW).isoformat()
    week = {"week_id": week_id, "window_start": window_start, "window_end": window_end,
            "coverage": coverage, "safe_for_deletions": bool(events)}
    week["fingerprint"] = fingerprint([RULES_VERSION, week, events, exclusions])
    return {"week": week, "events": events, "exclusions": exclusions}
