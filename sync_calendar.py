"""Synchronize one validated schedule week. Dry-run unless --apply."""
import argparse
import base64
import json
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor

from rules import RULES_VERSION
from schedule_api import API_URL, GROUP, MOSCOW, build_week, read_day

CATEGORIES = ("classes", "practice", "meetings")
MARKER = "Группа: " + GROUP
DETAILS = "Детали расписания: "
TEACHER = "Преподаватель: "
SOURCE = "Источник расписания: "


def dt(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("Naive datetime")
    return result


def now():
    return datetime.now(timezone.utc)


def norm(value):
    return " ".join((value or "").casefold().replace("«", "").replace("»", "").replace('"', "").split())


def api_managed(event):
    return managed(event) and any(
        line.startswith(SOURCE + API_URL + "?course=2&date=")
        for line in (event.get("description") or "").splitlines()
    )


def managed(event):
    description = event.get("description") or ""
    return MARKER in description.splitlines() and source_id(event) is not None


def interval(event):
    return tuple(dt(event[key]["dateTime"]) for key in ("start", "end"))


def subject_key(value):
    return re.sub(r"^спецкурс\s+", "", norm(value))


def exact(event, lesson):
    return (subject_key(event.get("summary")) == subject_key(lesson["subject"])
            and interval(event) == (dt(lesson["start"]), dt(lesson["end"])))


def source_id(event):
    match = re.search(r"^ID расписания: (skt225-[a-f0-9]{24})$", (event.get("description") or ""), re.M)
    return match.group(1) if match else None


def covered(event, week):
    start, end = interval(event)
    return any(dt(c["start"]) <= start < end <= dt(c["end"]) for c in week["coverage"])


def protected(event):
    return event.get("locked") or event.get("recurrence") or event.get("recurringEventId")


def safe_delete(event, week, instant):
    return (api_managed(event) and not protected(event) and interval(event)[1] > instant
            and week["safe_for_deletions"] and covered(event, week))


def choose_week(snapshots, state, instant):
    pending, retries = [], []
    for data in snapshots:
        week = data["week"]
        entry = state.get("processed_weeks", {}).get(week["week_id"], {})
        if (entry.get("fingerprint") != week["fingerprint"] or
                entry.get("rules_version") != RULES_VERSION):
            pending.append(data)
        elif instant - dt(entry["checked_at"]) >= timedelta(hours=24):
            retries.append((dt(entry["checked_at"]), data))
    return pending[0] if pending else min(retries, key=lambda x: x[0])[1] if retries else None


def schedule_details(lesson):
    parts = [lesson["details"]] if lesson.get("details") else []
    if lesson.get("online") and not any("онлайн" in p.casefold() for p in parts):
        parts.append("Онлайн")
    if lesson.get("subgroups"):
        parts.append("Подгруппы: " + json.dumps(lesson["subgroups"], ensure_ascii=False))
    return "; ".join(parts)


def payload(lesson, previous=None):
    desc = (previous or {}).get("description") or ""
    lines = [line for line in desc.splitlines() if line.strip() and line != MARKER
             and not line.startswith((TEACHER, "ID расписания: ", SOURCE, DETAILS))]
    if lesson.get("teacher"):
        lines.append(TEACHER + lesson["teacher"])
    if details := schedule_details(lesson):
        lines.append(DETAILS + details)
    lines += [MARKER, SOURCE + lesson["source_url"], "ID расписания: " + lesson["source_id"]]
    return {"summary": lesson["subject"], "location": lesson.get("room") or "",
            "start": {"dateTime": lesson["start"], "timeZone": "Europe/Moscow"},
            "end": {"dateTime": lesson["end"], "timeZone": "Europe/Moscow"},
            "description": "\n".join(lines)}


def matches_fields(event, lesson):
    if not exact(event, lesson) or norm(event.get("location")) != norm(lesson.get("room")):
        return False
    desc = event.get("description") or ""
    if not api_managed(event):
        # Don't rewrite an existing slot just to change provenance/expand initials.
        teacher = lesson.get("teacher") or ""
        names = [name.strip().split()[0] for name in teacher.split(",") if name.strip()]
        return not names or all(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", desc, re.I)
                                for name in names)
    lines = desc.splitlines()
    expected_teacher = [TEACHER + lesson["teacher"]] if lesson.get("teacher") else []
    details = schedule_details(lesson)
    expected_details = [DETAILS + details] if details else []
    return (source_id(event) == lesson["source_id"]
            and [line for line in lines if line.startswith(TEACHER)] == expected_teacher
            and [line for line in lines if line.startswith(DETAILS)] == expected_details
            and SOURCE + lesson["source_url"] in lines)


def plan(data, calendars, instant):
    week = data["week"]
    lessons = [e for e in data["events"] if dt(e["end"]) > instant]
    actual = [(cat, e) for cat, entries in calendars.items() for e in entries
              if e.get("status") != "cancelled" and "dateTime" in e.get("start", {})
              and "dateTime" in e.get("end", {}) and interval(e)[1] > instant
              and dt(week["window_start"]) <= interval(e)[0] < dt(week["window_end"])]
    remaining, operations = list(range(len(actual))), []
    matched, conflicts = {}, []
    blocked = set()
    # Resolve exact matches globally before source IDs, then unique subject.
    for phase in range(3):
        candidates = {}
        for i, lesson in enumerate(lessons):
            if i in matched or i in blocked:
                continue
            def eligible(j):
                cat, event = actual[j]
                if phase == 0:
                    return cat == lesson["calendar"] and exact(event, lesson)
                if phase == 1:
                    return managed(event) and source_id(event) == lesson["source_id"]
                return managed(event) and subject_key(event.get("summary")) == subject_key(lesson["subject"])
            candidates[i] = [j for j in remaining if eligible(j)]
        for i, js in candidates.items():
            if len(js) == 1 and sum(js[0] in other for other in candidates.values()) == 1:
                matched[i] = js[0]
                remaining.remove(js[0])
            elif js:
                blocked.add(i)
                conflicts.append("Ambiguous match: " + lessons[i]["source_id"])
    for i, lesson in enumerate(lessons):
        if i in blocked:
            continue
        if i not in matched:
            if any(subject_key(actual[j][1].get("summary")) == subject_key(lesson["subject"]) for j in remaining):
                conflicts.append("Unmatched candidate: " + lesson["source_id"])
            else:
                operations.append(("create", lesson["calendar"], None, lesson))
            continue
        cat, event = actual[matched[i]]
        if cat != lesson["calendar"]:
            if safe_delete(event, week, instant):
                operations.append(("move", cat, event, lesson))
            else:
                conflicts.append("Unsafe move: " + lesson["source_id"])
        elif not matches_fields(event, lesson):
            if protected(event) or not managed(event):
                conflicts.append("Protected event: " + lesson["source_id"])
            else:
                operations.append(("update", cat, event, lesson))
    for j in remaining:
        cat, event = actual[j]
        if safe_delete(event, week, instant):
            operations.append(("delete", cat, event, None))
        elif managed(event) or any(subject_key(event.get("summary")) == subject_key(e["subject"]) for e in lessons):
            conflicts.append("Unresolved extra in " + cat + " at " + interval(event)[0].isoformat())
    if conflicts:
        # No destructive operations when matching or coverage is uncertain.
        operations = [op for op in operations if op[0] not in ("delete", "move")]
    return operations, conflicts, len(lessons)


class GitHub:
    def __init__(self):
        import requests
        self.session = requests.Session()
        self.session.headers.update({"Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
                                     "Accept": "application/vnd.github+json"})
        self.base = "https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"]

    def call(self, method, path, **kwargs):
        response = self.session.request(method, self.base + path, timeout=30, **kwargs)
        if not response.ok:
            raise RuntimeError("GitHub API HTTP " + str(response.status_code))
        return response.json()

    def file(self, path, ref):
        result = self.call("GET", "/contents/" + path, params={"ref": ref})
        raw = base64.b64decode(result["content"])
        return json.loads(raw), result["sha"], raw

    def save(self, week_id, record):
        state, sha, _ = self.file("sync-state.json", "main")
        state.setdefault("processed_weeks", {})[week_id] = record
        content = base64.b64encode((json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode()).decode()
        self.call("PUT", "/contents/sync-state.json", json={"branch": "main", "sha": sha,
                  "message": "Checkpoint calendar sync", "content": content})
        verified, _, _ = self.file("sync-state.json", "main")
        assert verified["processed_weeks"][week_id] == record, "Checkpoint readback mismatch"


class Calendar:
    def __init__(self):
        from google.oauth2.credentials import Credentials
        from google.auth.transport.requests import AuthorizedSession
        credentials = Credentials(token=os.environ["GOOGLE_CALENDAR_ACCESS_TOKEN"])
        self.session = AuthorizedSession(credentials)
        self.ids = {c: os.environ["CALENDAR_" + c.upper()] for c in CATEGORIES}
        assert len(set(self.ids.values())) == 3 and all(
            re.fullmatch(r"[^@\s]+@group\.calendar\.google\.com", value) for value in self.ids.values())

    def call(self, method, cat, event_id=None, missing=False, **kwargs):
        url = "https://www.googleapis.com/calendar/v3/calendars/" + quote(self.ids[cat], safe="") + "/events"
        if event_id:
            url += "/" + quote(event_id, safe="")
        response = self.session.request(method, url, timeout=30, **kwargs)
        if missing and response.status_code in (404, 410):
            return None
        if not response.ok:
            raise RuntimeError(f"Calendar {cat} {method} HTTP {response.status_code}")
        return response.json() if response.content else None

    def read(self, week):
        result = {}
        for cat in CATEGORIES:
            entries, token = [], None
            while True:
                params = {"timeMin": week["window_start"], "timeMax": week["window_end"],
                          "singleEvents": "true", "showDeleted": "false", "maxResults": 2500}
                if token:
                    params["pageToken"] = token
                page = self.call("GET", cat, params=params)
                entries.extend(page["items"])
                token = page.get("nextPageToken")
                if not token:
                    break
            result[cat] = entries
        return result

    def create(self, lesson):
        cat = lesson["calendar"]
        event = self.call("POST", cat, params={"sendUpdates": "none"}, json=payload(lesson))
        assert matches_fields(self.call("GET", cat, event["id"]), lesson)

    def update(self, cat, event, lesson):
        self.call("PATCH", cat, event["id"], params={"sendUpdates": "none"},
                  headers={"If-Match": event["etag"]}, json=payload(lesson, event))
        assert matches_fields(self.call("GET", cat, event["id"]), lesson)

    def delete(self, cat, event):
        self.call("DELETE", cat, event["id"], params={"sendUpdates": "none"},
                  headers={"If-Match": event["etag"]})
        result = self.call("GET", cat, event["id"], missing=True)
        assert result is None or result.get("status") == "cancelled"


def run(apply, monday=None):
    github = GitHub()
    state, _, _ = github.file("sync-state.json", "main")
    instant = now()
    today = instant.astimezone(MOSCOW).date()
    current_monday = today - timedelta(days=today.weekday())
    if monday is not None and (monday.weekday() != 0 or monday < current_monday):
        raise ValueError("--week must be a Monday in the current or a future week")
    weeks = [monday] if monday else [current_monday + timedelta(weeks=i) for i in range(3)]
    days = [week + timedelta(days=i) for week in weeks for i in range(7)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = dict(zip(days, pool.map(read_day, days), strict=True))
    snapshots = [build_week(week, responses.__getitem__) for week in weeks]
    data = snapshots[0] if monday else choose_week(snapshots, state, instant)
    if data is None:
        print("No week due")
        return
    week = data["week"]
    calendar = Calendar()
    operations, conflicts, count = plan(data, calendar.read(week), instant)
    print(json.dumps({"week": week["week_id"], "expected": count,
                      "excluded": len(data["exclusions"]), "operations": [op[0] for op in operations],
                      "conflicts": conflicts, "dry_run": not apply}, ensure_ascii=False))
    if not apply:
        return
    previous = state.get("processed_weeks", {}).get(week["week_id"], {})
    previous_confirmed = previous.get("confirmed", []) if previous.get("fingerprint") == week["fingerprint"] else []
    record = {"fingerprint": week["fingerprint"], "rules_version": RULES_VERSION,
              "status": "in_progress", "checked_at": now().isoformat(),
              "confirmed": list(previous_confirmed), "expected": count, "issues": conflicts}
    def save():
        record["checked_at"] = now().isoformat()
        github.save(week["week_id"], record)
    save()  # Confirm ability to persist before mutating calendars.
    # Reconcile all ordinary writes before moving or deleting anything.
    operations.sort(key=lambda op: op[0] in ("move", "delete"))
    try:
        for action, cat, event, lesson in operations:
            if lesson and dt(lesson["end"]) <= now() or event and interval(event)[1] <= now():
                continue
            if action in ("delete", "move") and not safe_delete(event, week, now()):
                raise RuntimeError("Deletion guard changed")
            if action in ("create", "move"):
                calendar.create(lesson)
                record["confirmed"].append({"action": "create", "calendar": lesson["calendar"], "source_id": lesson["source_id"]})
                save()
            if action == "update":
                calendar.update(cat, event, lesson)
                record["confirmed"].append({"action": "update", "calendar": cat, "source_id": lesson["source_id"]})
                save()
            if action in ("delete", "move"):
                calendar.delete(cat, event)
                record["confirmed"].append({"action": "delete", "calendar": cat, "source_id": source_id(event),
                                            "start": interval(event)[0].isoformat()})
                save()
    except Exception as exc:
        # Fail closed: retain confirmed progress, never retry a potentially completed write blindly.
        record["issues"] = list(record["issues"]) + ["Operation failed: " + type(exc).__name__]
        if isinstance(exc, RuntimeError) and str(exc).startswith("Calendar "):
            record["issues"].append(str(exc))
        save()
        raise
    remaining, conflicts, count = plan(data, calendar.read(week), now())
    record["issues"] = conflicts
    record["expected"] = count
    record["status"] = ("in_progress" if remaining else "partial" if conflicts else "verified")
    save()
    print("Final status:", record["status"])
    if record["status"] != "verified":
        raise RuntimeError("Week requires further reconciliation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--week", type=date.fromisoformat, help="Monday (YYYY-MM-DD)")
    args = parser.parse_args()
    try:
        run(args.apply, args.week)
    except Exception as exc:
        # Never log HTTP URLs, response bodies, credentials or calendar IDs.
        print("Sync failed:", type(exc).__name__, file=sys.stderr)
        if isinstance(exc, RuntimeError):
            print(str(exc), file=sys.stderr)
        sys.exit(1)
