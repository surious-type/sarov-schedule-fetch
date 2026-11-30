"""Build and verify a single snapshot of the official schedule."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator

from fetch_schedule import SCHEDULE_URL, extract_course_pdf_links, fetch_to_directory
from recognizer import (
    GROUP, TIMEZONE, RecognitionError, classify, extract_pdf_geometry, printed_date_range,
    recognize_page_geometry,
)
from rules import RULES_VERSION, apply_skt225_rules, normalize_subject

SCHEMA_VERSION = 2
SCHEMA_PATH = Path(__file__).with_name("schedule.schema.json")
MOSCOW = ZoneInfo(TIMEZONE)
DATA_BRANCH_ROOT = "publish"


def json_bytes(value, *, compact: bool = False) -> bytes:
    return (json.dumps(
        value, ensure_ascii=False, sort_keys=True, indent=None if compact else 2,
        separators=(",", ":") if compact else None,
    ) + "\n").encode("utf-8")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(value) -> str:
    return digest(json_bytes(value, compact=True))


def file_info(path: Path) -> dict:
    data = path.read_bytes()
    return {"size_bytes": len(data), "sha256": digest(data)}


def iso(local_date: str, clock: str) -> str:
    value = datetime.combine(date.fromisoformat(local_date), time.fromisoformat(clock), MOSCOW)
    return value.isoformat(timespec="seconds")


def check_sources(directory: Path, manifest: dict) -> None:
    semester, links = extract_course_pdf_links((directory / "raspisanie.html").read_text(encoding="utf-8"))
    items = manifest["files"]
    if (
        manifest["source"] != SCHEDULE_URL or manifest["course"] != 2
        or manifest["semester"] != semester or manifest["pdf_count"] != len(items)
        or [(i["label"], i["week_number"], i["source_url"]) for i in items] != [
            (i["label"], i["week_number"], i["source_url"]) for i in links
        ]
    ):
        raise RecognitionError("Манифест PDF не соответствует разделу 2 курса расписания")
    seen = set()
    for item in items:
        filename = item["file"]
        if filename in seen or Path(filename).name != filename or not filename.lower().endswith(".pdf"):
            raise RecognitionError(f"Недопустимое или повторное имя PDF: {filename}")
        seen.add(filename)
        path = directory / filename
        data = path.read_bytes()
        trailer = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*\Z", data[-1024:])
        offset = int(trailer[1]) if trailer else 0
        if not data.startswith(b"%PDF-") or not 0 < offset < len(data) or not re.match(
            rb"(?:xref\b|\d+\s+\d+\s+obj\b)", data[offset:offset + 64]
        ):
            raise RecognitionError(f"Повреждён PDF: {filename}")
        if len(data) != item["size_bytes"] or digest(data) != item["sha256"]:
            raise RecognitionError(f"Размер или SHA-256 PDF не совпадает: {filename}")


def event_identity(semester: str, week_id: str, subject: str, occurrence: int) -> str:
    key = [GROUP, normalize_subject(semester), week_id, normalize_subject(subject), occurrence]
    return "skt225-" + fingerprint(key)[:24]


def assign_identities(semester: str, week_id: str, events: list[dict]) -> None:
    occurrences: Counter[str] = Counter()
    for event in events:
        key = normalize_subject(event["subject"])
        occurrences[key] += 1
        event["source_id"] = event_identity(semester, week_id, event["subject"], occurrences[key])


def event_order(event: dict) -> tuple:
    return event["start"], event["end"], normalize_subject(event["subject"]), event["source_locator"]


def week_fingerprint(week: dict, events: list[dict], exclusions: list[dict], ambiguities: list[dict]) -> str:
    return fingerprint({
        "schema_version": SCHEMA_VERSION, "rules_version": RULES_VERSION,
        "week": {key: value for key, value in week.items() if key != "fingerprint"},
        "events": events, "exclusions": exclusions, "ambiguities": ambiguities,
    })


def summarize(weeks: list[dict]) -> dict:
    return {
        "status": "ambiguous" if any(w["status"] == "ambiguous" for w in weeks) else "verified",
        "processed_week_count": len(weeks),
        **{key: sum(w[key] for w in weeks) for key in ("included_count", "excluded_count", "ambiguity_count")},
    }


def page_event(event: dict, item: dict, week_id: str) -> dict:
    calendar = classify(event["subject"])
    return {
        **event, "week_id": week_id, "source_url": item["source_url"],
        "source_pdf_sha256": item["sha256"], "category": calendar, "calendar": calendar,
        "start": iso(event["date"], event["start"]), "end": iso(event["date"], event["end"]),
        "room": re.sub(r"^аудитори[яи]\s*", "", event["room"], flags=re.I) if event["room"] else None,
    }


def build_week(item: dict, semester: str, pages: list) -> tuple:
    filename = item["file"]
    if not pages:
        raise RecognitionError(f"В PDF нет страниц: {filename}")
    results = [recognize_page_geometry(g, semester=semester, source_pdf=filename) for g in pages]
    date_counts = Counter(r.page_date for r in results if r.page_date)
    if not date_counts or not any(r.rows for r in results):
        raise RecognitionError(f"В PDF нет распознанных дат или структуры таблиц: {filename}")
    declared = printed_date_range(pages[0], semester)
    first, last = declared or (min(date_counts), max(date_counts))
    if (last - first).days > 6 or any(not first <= day <= last for day in date_counts):
        raise RecognitionError(f"Даты страниц выходят за границы недели: {filename}")
    week_id = f"{first}/{last}"
    events, exclusions, ambiguities, coverage = [], [], [], []

    def issue(code, detail, *, page=None, day=None, bbox=None, start=None, end=None, **extra):
        ambiguities.append({
            **extra, "code": code, "detail": detail, "page": page, "date": day, "bbox": bbox,
            "start": iso(day, start) if day and start else None,
            "end": iso(day, end) if day and end else None,
            "source_pdf": filename, "source_url": item["source_url"], "week_id": week_id,
        })

    if not declared:
        issue("pdf_date_range_unknown", "В PDF не подтверждены границы недели")
    for offset in range((last - first).days + 1):
        expected = first + timedelta(days=offset)
        if expected not in date_counts:
            issue("missing_day", "Нет распознанной страницы этой даты", day=expected.isoformat())
    for result in results:
        day = result.page_date.isoformat() if result.page_date else None
        for ambiguity in result.ambiguities:
            issue(day=day, **ambiguity)
        if not day:
            continue
        if date_counts[result.page_date] != 1:
            issue("duplicate_day", "Несколько страниц с одной датой", day=day, page=result.page_number)
            continue
        if result.rows and not result.ambiguities:
            coverage.append({
                "date": day, "page": result.page_number,
                "start": iso(day, result.rows[0].start), "end": iso(day, result.rows[-1].end),
            })
        for raw in result.raw_events:
            event = page_event(raw, item, week_id)
            decision = apply_skt225_rules(event["subject"])
            if decision.include:
                events.append(event)
            else:
                exclusions.append({**event, "reason": decision.reason})

    events.sort(key=event_order)
    exclusions.sort(key=event_order)
    assign_identities(semester, week_id, events)
    week = {
        "week_id": week_id, "week_number": item["week_number"], "source_pdf": filename,
        "source_pdf_sha256": item["sha256"], "source_url": item["source_url"],
        "date_start": str(first), "date_end": str(last),
        "window_start": iso(str(first), "00:00"), "window_end": iso(str(last + timedelta(days=1)), "00:00"),
        "page_count": len(pages), "coverage": sorted(coverage, key=lambda i: i["date"]),
        "status": "ambiguous" if ambiguities else "verified", "safe_for_deletions": not ambiguities,
        "included_count": len(events), "excluded_count": len(exclusions), "ambiguity_count": len(ambiguities),
    }
    week["fingerprint"] = week_fingerprint(week, events, exclusions, ambiguities)
    return week, events, exclusions, ambiguities


def build_schedule(directory: Path, manifest: dict, *, geometry_loader=extract_pdf_geometry) -> dict:
    semester = manifest["semester"]
    records = sorted(
        (build_week(item, semester, geometry_loader(directory / item["file"])) for item in manifest["files"]),
        key=lambda result: result[0]["date_start"],
    )
    weeks, events, exclusions, ambiguities = zip(*records)
    schedule = {
        "schema_version": SCHEMA_VERSION, "rules_version": RULES_VERSION, "group": GROUP,
        "timezone": TIMEZONE, "fetched_at": manifest["fetched_at"], "semester": semester,
        "source": manifest["source"], "manifest_fingerprint": fingerprint(manifest["files"]),
        "recognition": summarize(weeks), "weeks": list(weeks),
        "events": [e for items in events for e in items],
        "exclusions": [e for items in exclusions for e in items],
        "ambiguities": [e for items in ambiguities for e in items],
    }
    validate_schedule(schedule, manifest)
    return schedule


def validate_schedule(schedule: dict, manifest: dict) -> None:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER).validate(schedule)
    for key in ("source", "semester", "fetched_at"):
        if schedule[key] != manifest[key]:
            raise RecognitionError(f"Расписание и манифест расходятся в поле {key}")
    if schedule["rules_version"] != RULES_VERSION or schedule["manifest_fingerprint"] != fingerprint(manifest["files"]):
        raise RecognitionError("Расписание не соответствует версии правил или манифесту PDF")
    weeks = schedule["weeks"]
    by_file = {f["file"]: f for f in manifest["files"]}
    if len(weeks) != len(by_file) or {w["source_pdf"] for w in weeks} != set(by_file):
        raise RecognitionError("Расписание не покрывает все PDF манифеста")
    if any(a["date_end"] >= b["date_start"] for a, b in zip(weeks, weeks[1:])):
        raise RecognitionError("Диапазоны учебных недель пересекаются либо не упорядочены")
    ids = {w["week_id"] for w in weeks}
    published_numbers = [w["week_number"] for w in weeks if w["week_number"] is not None]
    if len(published_numbers) != len(set(published_numbers)):
        raise RecognitionError("Повторяющийся номер учебной недели")
    for kind in ("events", "exclusions", "ambiguities"):
        if any(e["week_id"] not in ids for e in schedule[kind]):
            raise RecognitionError(f"Неизвестная неделя в {kind}")
    for week in weeks:
        validate_week(schedule, week, by_file[week["source_pdf"]])
    if schedule["recognition"] != summarize(weeks):
        raise RecognitionError("Сводка распознавания не совпадает с данными")


def validate_week(schedule: dict, week: dict, source: dict) -> None:
    week_id = week["week_id"]
    start, end = (date.fromisoformat(week[key]) for key in ("date_start", "date_end"))
    if (
        week_id != f"{start}/{end}" or not 0 <= (end - start).days <= 6
        or week["window_start"] != iso(str(start), "00:00")
        or week["window_end"] != iso(str(end + timedelta(days=1)), "00:00")
        or week["source_url"] != source["source_url"] or week["source_pdf_sha256"] != source["sha256"]
        or week["week_number"] != source["week_number"]
    ):
        raise RecognitionError(f"Неверный источник или границы недели {week_id}")
    events, exclusions, ambiguities = (
        [e for e in schedule[key] if e["week_id"] == week_id]
        for key in ("events", "exclusions", "ambiguities")
    )
    counts = (len(events), len(exclusions), len(ambiguities))
    if counts != tuple(week[key] for key in ("included_count", "excluded_count", "ambiguity_count")):
        raise RecognitionError(f"Неверное число записей недели {week_id}")
    safe = not ambiguities
    if week["safe_for_deletions"] != safe or week["status"] != ("verified" if safe else "ambiguous"):
        raise RecognitionError(f"Недостоверная отметка полноты недели {week_id}")
    covered = set()
    for interval in week["coverage"]:
        check_interval(interval)
        day = interval["date"]
        if not str(start) <= day <= str(end) or day in covered or interval["page"] > week["page_count"]:
            raise RecognitionError(f"Неверный интервал покрытия недели {week_id}")
        covered.add(day)
    if safe and len(covered) != (end - start).days + 1:
        raise RecognitionError(f"Неделя {week_id} не покрыта целиком")
    occurrences: Counter[str] = Counter()
    for event in events + exclusions:
        check_interval(event)
        title = event["subject"]
        rule = apply_skt225_rules(title)
        calendar = classify(title)
        if (
            not str(start) <= event["date"] <= str(end) or event["page"] > week["page_count"]
            or event["source_pdf_sha256"] != source["sha256"]
            or rule.include != ("reason" not in event) or event["calendar"] != calendar
            or event["category"] != calendar
            or (not rule.include and event["reason"] != rule.reason)
        ):
            raise RecognitionError(f"Несогласованное занятие: {event['source_locator']}")
        if rule.include:
            normalized = normalize_subject(title)
            occurrences[normalized] += 1
            if event["source_id"] != event_identity(schedule["semester"], week_id, title, occurrences[normalized]):
                raise RecognitionError(f"Неверный идентификатор занятия: {event['source_locator']}")
    if len({e["source_locator"] for e in events + exclusions}) != len(events) + len(exclusions):
        raise RecognitionError(f"Повторяющаяся ячейка недели {week_id}")
    for item in events + exclusions + ambiguities:
        if item["source_pdf"] != source["file"] or item["source_url"] != source["source_url"]:
            raise RecognitionError(f"Неверная ссылка на источник недели {week_id}")
        if item["page"] is not None and item["page"] > week["page_count"]:
            raise RecognitionError(f"Неверная страница недели {week_id}")
    if week["fingerprint"] != week_fingerprint(week, events, exclusions, ambiguities):
        raise RecognitionError(f"Неверный отпечаток недели {week_id}")


def check_interval(item: dict) -> None:
    start, end = (datetime.fromisoformat(item[key]) for key in ("start", "end"))
    if (
        not start < end or any(
            value.date().isoformat() != item["date"] or value.utcoffset() != value.astimezone(MOSCOW).utcoffset()
            for value in (start, end)
        )
    ):
        raise RecognitionError(f"Неверный интервал: {item['start']} — {item['end']}")


def ambiguity_report(schedule: dict) -> dict:
    return {
        "schema_version": SCHEMA_VERSION, "rules_version": RULES_VERSION,
        "status": schedule["recognition"]["status"], "items": schedule["ambiguities"],
    }


def validation_report(schedule: dict) -> dict:
    return {
        "status": "passed", "schema_version": SCHEMA_VERSION, "rules_version": RULES_VERSION,
        "fetched_at": schedule["fetched_at"], "snapshot_id": fingerprint(schedule),
        "checks": ["official_source_inventory", "file_sizes_and_sha256", "pdf_geometry", "json_schema", "semantics"],
        "recognition": schedule["recognition"],
    }


def snapshot_files(schedule: dict) -> dict[str, bytes]:
    report = validation_report(schedule)
    files = {
        "schedule.json": json_bytes(schedule),
        "ambiguities.json": json_bytes(ambiguity_report(schedule)),
        "validation.json": json_bytes(report),
    }
    week_index = []
    for week in schedule["weeks"]:
        week_id = week["week_id"]
        relative = f"weeks/{week['date_start']}.json"
        document = {
            "schema_version": SCHEMA_VERSION, "rules_version": RULES_VERSION,
            "snapshot_id": report["snapshot_id"], "week": week,
            **{key: [e for e in schedule[key] if e["week_id"] == week_id]
               for key in ("events", "exclusions", "ambiguities")},
        }
        data = json_bytes(document, compact=True)
        files[f"{DATA_BRANCH_ROOT}/{relative}"] = data
        week_index.append({
            **{key: week[key] for key in (
                "week_id", "week_number", "fingerprint", "source_pdf_sha256",
                "window_start", "window_end", "status",
            )},
            "path": relative, "sha256": digest(data),
        })
    index = {
        "schema_version": SCHEMA_VERSION, "rules_version": RULES_VERSION,
        "group": GROUP, "timezone": TIMEZONE,
        "semester": schedule["semester"], "fetched_at": schedule["fetched_at"],
        "snapshot_id": report["snapshot_id"], "validation": report, "weeks": week_index,
    }
    files[f"{DATA_BRANCH_ROOT}/index.json"] = json_bytes(index, compact=True)
    return files


def verify_output(directory: Path) -> dict:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    check_sources(directory, manifest)
    schedule = json.loads((directory / "schedule.json").read_text(encoding="utf-8"))
    validate_schedule(schedule, manifest)
    report = validation_report(schedule)
    for key in ("schema_version", "rules_version", "snapshot_id"):
        if manifest[key] != report[key]:
            raise RecognitionError(f"Неверное поле {key} в манифесте")
    files = snapshot_files(schedule)
    for relative, data in files.items():
        if (directory / relative).read_bytes() != data:
            raise RecognitionError(f"Файл {relative} не соответствует расписанию")
    expected = {"raspisanie.html", *(item["file"] for item in manifest["files"]), *files}
    actual = {path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file()}
    if actual != expected | {"manifest.json"} or manifest["inventory"] != {
        name: file_info(directory / name) for name in expected
    }:
        raise RecognitionError("Состав, размеры или SHA-256 файлов не совпадают с манифестом")
    return report


def process(directory: Path) -> dict:
    directory = directory.resolve()
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".schedule-", dir=directory.parent) as temp:
        staging = Path(temp) / "snapshot"
        manifest = fetch_to_directory(staging)
        check_sources(staging, manifest)
        schedule = build_schedule(staging, manifest)
        for relative, contents in snapshot_files(schedule).items():
            path = staging / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        report = validation_report(schedule)
        manifest.update({key: report[key] for key in ("schema_version", "rules_version", "snapshot_id")})
        manifest["inventory"] = {
            path.relative_to(staging).as_posix(): file_info(path)
            for path in staging.rglob("*") if path.is_file()
        }
        (staging / "manifest.json").write_bytes(json_bytes(manifest))
        verify_output(staging)
        backup = Path(temp) / "previous"
        if directory.exists():
            directory.rename(backup)
        try:
            staging.rename(directory)
        except OSError:
            if backup.exists():
                shutil.move(backup, directory)
            raise
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("output"))
    parser.add_argument("--verify", action="store_true", help="Проверить существующий артефакт")
    args = parser.parse_args()
    report = verify_output(args.output) if args.verify else process(args.output)
    print(json_bytes(report).decode("utf-8"), end="")


if __name__ == "__main__":
    main()
