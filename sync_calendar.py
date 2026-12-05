"""Synchronize one validated schedule week. Dry-run unless --apply."""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

CATEGORIES = ("classes", "practice", "meetings")
MOSCOW = ZoneInfo("Europe/Moscow")
MARKER = "Группа: СКТ-225"
PDF = re.compile(r"https://sarov\.msu\.ru/sites/default/files/[^\s<>]+\.pdf", re.I)


def dt(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("Naive datetime")
    return result


def now():
    return datetime.now(timezone.utc)


def norm(value):
    return " ".join((value or "").casefold().replace("«", "").replace("»", "").replace('"', "").split())


def managed(event):
    description = event.get("description", "")
    return MARKER in description.splitlines() and bool(PDF.search(description))


def interval(event):
    return tuple(dt(event[key]["dateTime"]) for key in ("start", "end"))


def exact(event, lesson):
    return (norm(event.get("summary")) == norm(lesson["subject"])
            and interval(event) == (dt(lesson["start"]), dt(lesson["end"])))


def source_id(event):
    match = re.search(r"^ID расписания: (skt225-[a-f0-9]{24})$", event.get("description", ""), re.M)
    return match.group(1) if match else None


def covered(event, week):
    start, end = interval(event)
    return any(dt(c["start"]) <= start < end <= dt(c["end"]) for c in week["coverage"])


def safe_delete(event, week, ambiguities):
    return (managed(event) and not event.get("locked")
            and not event.get("recurrence") and interval(event)[1] > now()
            and week["safe_for_deletions"] is True and week["status"] == "verified"
            and not ambiguities and covered(event, week))


def safe_delete_stale_import(event, cat, data):
    """Recognize obsolete imports before the matcher looks at titles alone."""
    week = data["week"]
    url = week.get("source_url", "")
    if (cat != "classes" or not PDF.fullmatch(url) or week["status"] != "verified"
            or not week["safe_for_deletions"] or data["ambiguities"]
            or event.get("locked") or event.get("recurrence")
            or event.get("recurringEventId") or event.get("attendees")
            or interval(event)[1] <= now() or not covered(event, week)):
        return False

    description = event.get("description", "").rstrip("\r\n")
    event_day = interval(event)[0].astimezone(MOSCOW).date().isoformat()
    subject = norm(event.get("summary"))
    same_subject = [e for e in data["events"] if norm(e["subject"]) == subject]
    old_source_id = source_id(event)
    if (any(e["date"] == event_day for e in same_subject)
            or (old_source_id and any(e["source_id"] == old_source_id for e in data["events"]))):
        return False

    # The service account can see a canonical marker where other clients
    # expose an inline legacy description. Keep both paths narrowly scoped.
    if safe_delete(event, week, data["ambiguities"]) and url in PDF.findall(description):
        return any(e["calendar"] == cat and e["source_url"] == url
                   and e.get("room") and norm(event.get("location")) == norm(e["room"])
                   for e in same_subject)
    if not (event.get("organizer") or {}).get("self"):
        return False
    return any(
        e["calendar"] == cat and e["source_url"] == url and e.get("teacher")
        and bool(e.get("room")) and norm(event.get("location")) == norm(e["room"])
        and description == f'{e["teacher"]} {MARKER} {url}'
        for e in same_subject
    )


def choose_week(index, state, instant):
    primary, migration, retry = [], [], []
    for week in sorted(index["weeks"], key=lambda w: w["window_start"]):
        if dt(week["window_end"]) <= instant:
            continue
        entry = state.get("processed_weeks", {}).get(week["week_id"])
        old = state.get("weeks", {}).get(str(week["week_number"]), {})
        if entry and entry.get("fingerprint") == week["fingerprint"] and entry.get("rules_version") == index["rules_version"]:
            if instant - dt(entry["checked_at"]) >= timedelta(hours=24):
                retry.append((dt(entry["checked_at"]), week))
        elif not entry and old.get("status") == "verified" and old.get("pdf_sha256") == week["source_pdf_sha256"]:
            migration.append(week)
        else:
            primary.append(week)
    if primary or migration:
        return (primary or migration)[0]
    return min(retry, key=lambda x: x[0])[1] if retry else None


def validate_index(index, instant, rules_version):
    assert index["schema_version"] == 2 and index["group"] == "СКТ-225"
    assert index["timezone"] == "Europe/Moscow" and index["rules_version"] == rules_version
    validation = index["validation"]
    assert validation["status"] == "passed"
    for field in ("snapshot_id", "schema_version", "rules_version", "fetched_at"):
        assert index[field] == validation[field], field
    assert timedelta(0) <= instant - dt(index["fetched_at"]) <= timedelta(hours=24), "Stale/future snapshot"


def validate_week(index, record, data):
    for field in ("snapshot_id", "schema_version", "rules_version"):
        assert data[field] == index[field], field
    week = data["week"]
    for field in ("week_id", "fingerprint", "status", "source_pdf_sha256", "window_start", "window_end"):
        assert week[field] == record[field], field
    assert len(data["events"]) == week["included_count"]
    assert len(data["exclusions"]) == week["excluded_count"]
    assert len(data["ambiguities"]) == week["ambiguity_count"]
    ids = set()
    for e in data["events"]:
        assert e["group"] == "СКТ-225" and e["timezone"] == "Europe/Moscow"
        assert e["week_id"] == week["week_id"] and e["source_pdf_sha256"] == week["source_pdf_sha256"]
        assert e["source_url"] == week["source_url"] and PDF.fullmatch(e["source_url"])
        assert e["calendar"] in CATEGORIES and e["recognition_status"] == "verified"
        assert dt(week["window_start"]) <= dt(e["start"]) < dt(e["end"]) <= dt(week["window_end"])
        assert e["source_id"] not in ids
        ids.add(e["source_id"])
    assert not ids.intersection(e.get("source_id") for e in data["exclusions"])


def payload(lesson, previous=None):
    desc = (previous or {}).get("description", "")
    # Preserve user notes, including legacy descriptions. Replace only known metadata.
    lines = []
    for line in desc.splitlines():
        if line.startswith(("Преподаватель: ", "ID расписания: ")) or line == MARKER or PDF.fullmatch(line.strip()):
            continue
        if line.strip():
            lines.append(line)
    if lesson.get("teacher"):
        lines.append("Преподаватель: " + lesson["teacher"])
    lines += [MARKER, lesson["source_url"], "ID расписания: " + lesson["source_id"]]
    return {"summary": lesson["subject"], "location": lesson.get("room") or "",
            "start": {"dateTime": lesson["start"], "timeZone": "Europe/Moscow"},
            "end": {"dateTime": lesson["end"], "timeZone": "Europe/Moscow"},
            "description": "\n".join(lines)}


def matches_fields(event, lesson):
    desc = event.get("description", "")
    return (exact(event, lesson) and norm(event.get("location")) == norm(lesson.get("room"))
            and (not lesson.get("teacher") or norm(lesson["teacher"]) in norm(desc))
            and lesson["source_url"] in desc)


def plan(data, calendars, instant):
    week = data["week"]
    lessons = [e for e in data["events"] if dt(e["end"]) > instant and e["date"] != "2026-11-23"]
    actual = [(cat, e) for cat, entries in calendars.items() for e in entries
              if e.get("status") != "cancelled" and "dateTime" in e.get("start", {})
              and "dateTime" in e.get("end", {}) and interval(e)[1] > instant
              and dt(week["window_start"]) <= interval(e)[0] < dt(week["window_end"])]
    remaining, operations = [], []
    for j, (cat, event) in enumerate(actual):
        if safe_delete_stale_import(event, cat, data):
            operations.append(("delete", cat, event, None))
        else:
            remaining.append(j)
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
                return managed(event) and norm(event.get("summary")) == norm(lesson["subject"])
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
            if any(norm(actual[j][1].get("summary")) == norm(lesson["subject"]) for j in remaining):
                conflicts.append("Unmatched candidate: " + lesson["source_id"])
            else:
                operations.append(("create", lesson["calendar"], None, lesson))
            continue
        cat, event = actual[matched[i]]
        if cat != lesson["calendar"]:
            if safe_delete(event, week, data["ambiguities"]):
                operations.append(("move", cat, event, lesson))
            else:
                conflicts.append("Unsafe move: " + lesson["source_id"])
        elif not matches_fields(event, lesson):
            if event.get("locked") or event.get("recurrence"):
                conflicts.append("Protected event: " + lesson["source_id"])
            else:
                operations.append(("update", cat, event, lesson))
    for j in remaining:
        cat, event = actual[j]
        if safe_delete(event, week, data["ambiguities"]):
            operations.append(("delete", cat, event, None))
        elif managed(event) or any(norm(event.get("summary")) == norm(e["subject"]) for e in lessons):
            conflicts.append("Unresolved extra in " + cat + " at " + interval(event)[0].isoformat())
    if conflicts or data["ambiguities"]:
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


def run(apply):
    github = GitHub()
    sha = github.call("GET", "/git/ref/heads/schedule-data")["object"]["sha"]
    index, _, _ = github.file("index.json", sha)
    rules = json.load(open("rules.json", encoding="utf-8"))
    validate_index(index, now(), rules["version"])
    state, _, _ = github.file("sync-state.json", "main")
    github.file(".automation/skt225-sync-state.json", "main")
    selected = choose_week(index, state, now())
    if selected is None:
        print("No week due")
        return
    data, _, raw = github.file(selected["path"], sha)
    assert hashlib.sha256(raw).hexdigest() == selected["sha256"]
    validate_week(index, selected, data)
    excluded = {norm(name) for key, aliases in rules["exclusions"].items() for name in [key, *aliases]}
    assert not any(norm(e["subject"].split(" (")[0]) in excluded for e in data["events"])
    week = data["week"]
    calendar = Calendar()
    operations, conflicts, count = plan(data, calendar.read(week), now())
    print(json.dumps({"week": week["week_id"], "expected": count,
                      "operations": [op[0] for op in operations], "conflicts": conflicts,
                      "ambiguities": len(data["ambiguities"]), "dry_run": not apply}, ensure_ascii=False))
    if not apply:
        return
    previous = state.get("processed_weeks", {}).get(week["week_id"], {})
    previous_confirmed = previous.get("confirmed", []) if previous.get("fingerprint") == week["fingerprint"] else []
    record = {"fingerprint": week["fingerprint"], "rules_version": index["rules_version"],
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
            if action in ("delete", "move"):
                if not (safe_delete(event, week, data["ambiguities"])
                        or (action == "delete" and safe_delete_stale_import(event, cat, data))):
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
    record["status"] = ("in_progress" if remaining else "partial" if conflicts or data["ambiguities"] or week["status"] != "verified" else "verified")
    save()
    print("Final status:", record["status"])
    if record["status"] != "verified":
        raise RuntimeError("Week requires further reconciliation")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    try:
        run(parser.parse_args().apply)
    except Exception as exc:
        # Never log HTTP URLs, response bodies, credentials or calendar IDs.
        print("Sync failed:", type(exc).__name__, file=sys.stderr)
        if isinstance(exc, RuntimeError):
            print(str(exc), file=sys.stderr)
        sys.exit(1)
