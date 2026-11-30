# Geometry adapted from retr0-pm/sarov-schedule-skt225 (MIT, LICENSE.retr0-pm).
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timezone
from pathlib import Path
from typing import Any, Sequence

from rules import normalize_subject

GROUP = "СКТ-225"
TIMEZONE = "Europe/Moscow"
GROUP_RE = re.compile(r"^[А-ЯЁA-Z]{1,12}-\d{3}$")
DATE_RE = re.compile(r"^(\d{2})\.(\d{2})$")
TIME_RE = re.compile(r"^(\d{1,2})[.:](\d{2})$")
TEACHER_RE = re.compile(r"^(?:[А-ЯЁ]\.){1,2}\s*[А-ЯЁ][А-Яа-яЁё-]+")
ROOM_RE = re.compile(r"\bаудитори[яи]\b", re.IGNORECASE)
LESSON_TYPES = ("лекция", "семинар", "практика", "лабораторная", "зачет", "зачёт", "экзамен")


class RecognitionError(RuntimeError):
    """Ошибка, при которой schedule.json нельзя считать структурно корректным."""


@dataclass(frozen=True)
class WordBox:
    text: str
    x0: float
    x1: float
    top: float
    bottom: float

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.top + self.bottom) / 2


@dataclass(frozen=True)
class VerticalSegment:
    x: float
    top: float
    bottom: float

    def crosses(self, y: float, tolerance: float = 1.0) -> bool:
        return self.top - tolerance <= y <= self.bottom + tolerance


@dataclass(frozen=True)
class HorizontalSegment:
    y: float
    x0: float
    x1: float

    def crosses(self, x: float, tolerance: float = 1.0) -> bool:
        return self.x0 - tolerance <= x <= self.x1 + tolerance


@dataclass(frozen=True)
class PageGeometry:
    page_number: int
    width: float
    height: float
    words: tuple[WordBox, ...]
    verticals: tuple[VerticalSegment, ...]
    horizontals: tuple[HorizontalSegment, ...]
    rasters: tuple[tuple[float, float, float, float], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_number": self.page_number,
            "width": self.width,
            "height": self.height,
            "words": [asdict(item) for item in self.words],
            "verticals": [asdict(item) for item in self.verticals],
            "horizontals": [asdict(item) for item in self.horizontals],
            "rasters": self.rasters,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PageGeometry":
        return cls(
            page_number=int(data["page_number"]),
            width=float(data["width"]),
            height=float(data["height"]),
            words=tuple(WordBox(**item) for item in data["words"]),
            verticals=tuple(VerticalSegment(**item) for item in data["verticals"]),
            horizontals=tuple(HorizontalSegment(**item) for item in data["horizontals"]),
            rasters=tuple(tuple(bbox) for bbox in data.get("rasters", [])),
        )


@dataclass(frozen=True)
class LessonRow:
    lesson_number: int
    top: float
    bottom: float
    start: str
    end: str


@dataclass(frozen=True)
class TextLine:
    text: str
    top: float
    bottom: float


@dataclass
class PageResult:
    page_number: int
    page_date: date | None
    raw_events: list[dict[str, Any]]
    ambiguities: list[dict[str, Any]]
    rows: tuple[LessonRow, ...] = ()


def _round(value: float) -> float:
    return round(float(value), 3)


def geometry_from_pdf_page(page: Any, page_number: int) -> PageGeometry:
    words = tuple(
        WordBox(
            text=str(item["text"]),
            x0=_round(item["x0"]),
            x1=_round(item["x1"]),
            top=_round(item["top"]),
            bottom=_round(item["bottom"]),
        )
        for item in page.extract_words(x_tolerance=1.5, y_tolerance=2.0, keep_blank_chars=False, use_text_flow=False)
    )
    verticals: list[VerticalSegment] = []
    horizontals: list[HorizontalSegment] = []

    for rect in page.rects:
        width = float(rect["width"])
        height = float(rect["height"])
        if width <= 1.25 and height >= 4:
            verticals.append(
                VerticalSegment(_round((rect["x0"] + rect["x1"]) / 2), _round(rect["top"]), _round(rect["bottom"]))
            )
        elif height <= 1.25 and width >= 4:
            horizontals.append(
                HorizontalSegment(_round((rect["top"] + rect["bottom"]) / 2), _round(rect["x0"]), _round(rect["x1"]))
            )

    for line in page.lines:
        x0, x1 = float(line["x0"]), float(line["x1"])
        top, bottom = float(line["top"]), float(line["bottom"])
        if abs(x1 - x0) <= 1.25 and abs(bottom - top) >= 4:
            verticals.append(VerticalSegment(_round((x0 + x1) / 2), _round(min(top, bottom)), _round(max(top, bottom))))
        elif abs(bottom - top) <= 1.25 and abs(x1 - x0) >= 4:
            horizontals.append(HorizontalSegment(_round((top + bottom) / 2), _round(min(x0, x1)), _round(max(x0, x1))))

    return PageGeometry(
        page_number=page_number,
        width=_round(page.width),
        height=_round(page.height),
        words=words,
        verticals=tuple(verticals),
        horizontals=tuple(horizontals),
        rasters=tuple(tuple(_round(item[key]) for key in ("x0", "x1", "top", "bottom")) for item in page.images),
    )


def extract_pdf_geometry(path: Path) -> list[PageGeometry]:
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover - диагностируется установкой пакета
        raise RecognitionError("Для распознавания требуется pdfplumber") from exc

    try:
        with pdfplumber.open(path) as pdf:
            return [geometry_from_pdf_page(page, index) for index, page in enumerate(pdf.pages, start=1)]
    except Exception as exc:
        raise RecognitionError(f"Не удалось прочитать геометрию PDF {path.name}: {exc}") from exc


def _academic_year(semester: str) -> tuple[int, int]:
    years = re.findall(r"\d{4}", semester)
    if len(years) < 2:
        raise RecognitionError(f"Не удалось определить учебный год из {semester!r}")
    return int(years[0]), int(years[1])


def _date_from_page(geometry: PageGeometry, header: WordBox, years: tuple[int, int]) -> date | None:
    candidates: list[tuple[float, WordBox, re.Match[str]]] = []
    for word in geometry.words:
        match = DATE_RE.fullmatch(word.text.strip())
        if not match or word.cx >= header.cx or word.cy > header.bottom + 12:
            continue
        distance = abs(word.cy - header.cy)
        if distance <= max(45.0, geometry.height * 0.08):
            candidates.append((distance, word, match))
    if not candidates:
        return None
    _, _, match = min(candidates, key=lambda item: (item[0], -item[1].top))
    return _academic_date(match[0], years)


def _academic_date(value: str, years: tuple[int, int]) -> date | None:
    day, month = map(int, value.split("."))
    year = years[0] if month >= 8 else years[1]
    try:
        return date(year, month, day)
    except ValueError:
        return None


def printed_date_range(geometry: PageGeometry, semester: str) -> tuple[date, date] | None:
    header_top = min((w.top for w in geometry.words if GROUP_RE.fullmatch(w.text)), default=0)
    words = sorted(
        (w for w in geometry.words if 0 < header_top - w.top < 80),
        key=lambda w: w.top,
    )
    years = _academic_year(semester)
    for word in words:
        if not re.search(r"\d{2}\.\d{2}", word.text):
            continue
        line = _cell_lines(geometry, 0, geometry.width, word.cy - 2, word.cy + 2)
        for text in line:
            match = re.fullmatch(r"(\d{2}\.\d{2})\s*[-–—]\s*(\d{2}\.\d{2})", text.text)
            if match:
                start, end = (_academic_date(m, years) for m in match.groups())
                if start and end and 0 <= (end - start).days <= 6:
                    return start, end
    return None


def _nearest_vertical_bounds(geometry: PageGeometry, x: float, y: float) -> tuple[float, float] | None:
    positions = sorted({segment.x for segment in geometry.verticals if segment.crosses(y)})
    left = [value for value in positions if value < x - 0.5]
    right = [value for value in positions if value > x + 0.5]
    if not left or not right:
        return None
    return max(left), min(right)


def _row_bounds(geometry: PageGeometry, word: WordBox) -> tuple[float, float] | None:
    ys = sorted({segment.y for segment in geometry.horizontals if segment.crosses(word.cx)})
    above = [value for value in ys if value < word.cy]
    below = [value for value in ys if value > word.cy]
    if not above or not below:
        return None
    return max(above), min(below)


def _normalize_clock(value: str) -> str | None:
    match = TIME_RE.fullmatch(value.strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    try:
        return time(hour, minute).strftime("%H:%M")
    except ValueError:
        return None


def _lesson_rows(geometry: PageGeometry, header_bottom: float, first_group_left: float) -> list[LessonRow]:
    rows: list[LessonRow] = []
    for word in geometry.words:
        if word.top <= header_bottom or word.cx >= first_group_left or not re.fullmatch(r"[1-6]", word.text.strip()):
            continue
        bounds = _row_bounds(geometry, word)
        if bounds is None:
            continue
        top, bottom = bounds
        times = []
        for candidate in geometry.words:
            if top <= candidate.cy <= bottom and word.x1 < candidate.cx < first_group_left:
                clock = _normalize_clock(candidate.text)
                if clock:
                    times.append((candidate.x0, clock))
        times.sort()
        unique_times: list[str] = []
        for _, clock in times:
            if clock not in unique_times:
                unique_times.append(clock)
        if len(unique_times) != 2 or unique_times[0] >= unique_times[1]:
            continue
        rows.append(LessonRow(int(word.text), top, bottom, unique_times[0], unique_times[1]))
    return sorted(set(rows), key=lambda item: (item.top, item.lesson_number))


def _has_horizontal_boundary(geometry: PageGeometry, y: float, x: float) -> bool:
    return any(abs(segment.y - y) <= 1.2 and segment.crosses(x, tolerance=1.5) for segment in geometry.horizontals)


def _cell_lines(geometry: PageGeometry, x0: float, x1: float, top: float, bottom: float) -> list[TextLine]:
    words = [
        word
        for word in geometry.words
        if x0 + 0.5 < word.cx < x1 - 0.5 and top + 0.5 < word.cy < bottom - 0.5
    ]
    words.sort(key=lambda item: (item.top, item.x0))
    groups: list[list[WordBox]] = []
    for word in words:
        if not groups or abs(word.top - sum(item.top for item in groups[-1]) / len(groups[-1])) > 2.5:
            groups.append([word])
        else:
            groups[-1].append(word)
    lines: list[TextLine] = []
    for group in groups:
        group.sort(key=lambda item: item.x0)
        text = " ".join(item.text for item in group)
        text = re.sub(r"(?<=\w)-\s+(?=\w)", "-", text)
        text = " ".join(text.split())
        if text:
            lines.append(TextLine(text, min(item.top for item in group), max(item.bottom for item in group)))
    return lines


def _is_room_line(text: str) -> bool:
    normalized = normalize_subject(text)
    return bool(ROOM_RE.search(text)) or normalized == "внииэф"


def _is_teacher_line(text: str) -> bool:
    return bool(TEACHER_RE.search(text))


def _split_entries(lines: Sequence[TextLine]) -> list[list[TextLine]]:
    entries: list[list[TextLine]] = []
    current: list[TextLine] = []
    current_has_room = False
    for line in lines:
        starts_seminar = normalize_subject(line.text).startswith("спецсеминар")
        if current and (current_has_room or (
            starts_seminar and any(_normalize_clock(item.text) is None for item in current)
        )):
            entries.append(current)
            current = []
            current_has_room = False
        current.append(line)
        if _is_room_line(line.text):
            current_has_room = True
    if current:
        entries.append(current)
    return entries


def _parse_entry(lines: Sequence[TextLine]) -> tuple[dict[str, Any] | None, str | None]:
    texts = [line.text for line in lines if line.text.strip()]
    if not texts:
        return None, None

    explicit_start: str | None = None
    while texts and _normalize_clock(texts[0]):
        explicit_start = _normalize_clock(texts.pop(0))

    teacher_index = next((index for index, text in enumerate(texts) if _is_teacher_line(text)), None)
    room_index = next((index for index, text in enumerate(texts) if _is_room_line(text)), None)
    subject_end_candidates = [index for index in (teacher_index, room_index) if index is not None]
    subject_end = min(subject_end_candidates) if subject_end_candidates else len(texts)
    subject_lines = texts[:subject_end]
    if not subject_lines:
        return None, "cell_has_no_subject"

    teacher = None
    if teacher_index is not None:
        end = room_index if room_index is not None and room_index > teacher_index else len(texts)
        teacher = " ".join(texts[teacher_index:end]).strip() or None
    room = None
    if room_index is not None:
        room = " ".join(texts[room_index:]).strip() or None

    raw_subject = " ".join(subject_lines)
    raw_subject = re.sub(r"(?<=\w)-\s+(?=\w)", "-", raw_subject)
    raw_subject = " ".join(raw_subject.split()).strip()
    lesson_type = None
    if re.match(r"^спецсеминар\b", normalize_subject(raw_subject)):
        lesson_type = "спецсеминар"
    else:
        normalized = raw_subject.casefold()
        for candidate in LESSON_TYPES:
            if re.search(rf"\b{re.escape(candidate)}\b", normalized):
                lesson_type = candidate.replace("ё", "е")
                break

    return {
        "subject": raw_subject,
        "teacher": teacher,
        "room": room,
        "lesson_type": lesson_type,
        "explicit_start": explicit_start,
        "raw_text": " | ".join(texts),
    }, None


def recognize_page_geometry(
    geometry: PageGeometry, *, semester: str, source_pdf: str, group: str = GROUP,
) -> PageResult:
    ambiguities: list[dict[str, Any]] = []
    headers = [word for word in geometry.words if word.text.strip().upper() == group]
    if len(headers) != 1:
        ambiguities.append(
            {
                "code": "target_group_header_count",
                "source_pdf": source_pdf,
                "page": geometry.page_number,
                "detail": f"Ожидался один заголовок {group}, найдено {len(headers)}",
            }
        )
        return PageResult(geometry.page_number, None, [], ambiguities)
    header = headers[0]
    years = _academic_year(semester)
    page_date = _date_from_page(geometry, header, years)
    if page_date is None:
        ambiguities.append(
            {
                "code": "page_date_not_found",
                "source_pdf": source_pdf,
                "page": geometry.page_number,
                "detail": "Не удалось однозначно определить дату страницы",
            }
        )

    header_bounds = _nearest_vertical_bounds(geometry, header.cx, header.cy)
    group_headers = [word for word in geometry.words if GROUP_RE.fullmatch(word.text.strip().upper()) and abs(word.cy - header.cy) <= 3]
    if header_bounds is None or not group_headers:
        ambiguities.append(
            {
                "code": "group_columns_not_found",
                "source_pdf": source_pdf,
                "page": geometry.page_number,
                "detail": "Не удалось восстановить границы колонок групп",
            }
        )
        return PageResult(geometry.page_number, page_date, [], ambiguities)

    column_bounds = [_nearest_vertical_bounds(geometry, word.cx, word.cy) for word in group_headers]
    known_edges = {x for bounds in column_bounds if bounds for x in bounds}
    # Some rows below a merged cell shift their dividers slightly. Require the
    # same column geometry, allowing for up to 5% of the narrowest header cell.
    edge_tolerance = min(b[1] - b[0] for b in column_bounds if b) * 0.05
    rows = _lesson_rows(geometry, header.bottom, min(known_edges))
    if [row.lesson_number for row in rows] != list(range(1, 7)) or any(
        abs(a.bottom - b.top) > 1.2 or a.end > b.start for a, b in zip(rows, rows[1:])
    ):
        ambiguities.append({
            "code": "lesson_rows_incomplete",
            "detail": f"Не подтверждена последовательность 6 строк пар: {[r.lesson_number for r in rows]}",
        })
    # An internal horizontal border can split a time row into cells with different widths.
    if rows:
        cuts = sorted({rows[0].top, rows[-1].bottom} | {
            segment.y for segment in geometry.horizontals
            if rows[0].top + 1.2 < segment.y < rows[-1].bottom - 1.2 and segment.crosses(header.cx)
        })
    else:
        cuts = []
    spans = []
    for top, bottom in zip(cuts, cuts[1:]):
        if bottom - top < 2:
            continue
        span_rows = [row for row in rows if min(row.bottom, bottom) - max(row.top, top) > 2]
        bounds = _nearest_vertical_bounds(geometry, header.cx, (top + bottom) / 2)
        bbox = [*(bounds or header_bounds), top, bottom]
        if not span_rows or not bounds or (
            any(not any(abs(x - edge) <= edge_tolerance for edge in known_edges) for x in bounds)
            or any(_nearest_vertical_bounds(geometry, header.cx, y) != bounds
                   for y in (top + 1.5, bottom - 1.5))
            or not all(
                _has_horizontal_boundary(geometry, y, x)
                for y in (top, bottom) for x in (bounds[0] + 2, bounds[1] - 2)
            )
        ):
            ambiguities.append({
                "code": "target_cell_bounds_unverified", "bbox": bbox,
                "start": span_rows[0].start if span_rows else None,
                "end": span_rows[-1].end if span_rows else None,
                "detail": f"Не подтверждены границы ячейки {group}",
            })
            continue
        spans.append((span_rows, *bounds, top, bottom))

    raw_events: list[dict[str, Any]] = []
    for cell_index, (span_rows, x0, x1, top, bottom) in enumerate(spans, start=1):
        context = {
            "bbox": [x0, x1, top, bottom],
            "start": span_rows[0].start,
            "end": span_rows[-1].end,
        }
        if any(
            top + 0.5 < w.cy < bottom - 0.5 and
            any(w.x0 < edge - 1.5 and w.x1 > edge + 1.5 for edge in (x0, x1))
            for w in geometry.words
        ):
            ambiguities.append({
                **context, "code": "text_crosses_cell_border",
                "detail": "Текст пересекает границу колонки",
            })
            continue
        if any(
            min(x1, right) - max(x0, left) > 2 and min(bottom, y1) - max(top, y0) > 2
            for left, right, y0, y1 in geometry.rasters
        ):
            ambiguities.append({
                **context, "code": "raster_in_cell", "detail": "В ячейке есть изображение без текстового разбора",
            })
            continue
        lines = _cell_lines(geometry, x0, x1, top, bottom)
        if any(re.search(r"\(cid:\d+\)|�", line.text) for line in lines):
            ambiguities.append({
                **context, "code": "undecoded_cell_text",
                "detail": " | ".join(line.text for line in lines),
            })
            continue
        if not lines:
            continue
        entries = _split_entries(lines)
        for entry_index, entry_lines in enumerate(entries, start=1):
            parsed, error = _parse_entry(entry_lines)
            if error or parsed is None:
                ambiguities.append(
                    {
                        **context,
                        "code": error or "unparsed_cell",
                        "source_pdf": source_pdf,
                        "page": geometry.page_number,
                        "lesson_number": [row.lesson_number for row in span_rows],
                        "detail": " | ".join(line.text for line in entry_lines),
                    }
                )
                continue
            if page_date is None:
                continue
            lesson_numbers = [row.lesson_number for row in span_rows]
            start = parsed.pop("explicit_start") or span_rows[0].start
            if not span_rows[0].start <= start < span_rows[-1].end:
                ambiguities.append({
                    **context, "code": "explicit_start_outside_slot", "detail": parsed["raw_text"],
                })
                continue
            raw_events.append(
                {
                    "group": group,
                    "date": page_date.isoformat(),
                    "lesson_number": lesson_numbers[0] if len(lesson_numbers) == 1 else lesson_numbers,
                    "start": start,
                    "end": span_rows[-1].end,
                    "timezone": TIMEZONE,
                    **parsed,
                    "source_pdf": source_pdf,
                    "page": geometry.page_number,
                    "source_locator": (
                        f"{source_pdf}:page-{geometry.page_number}:lessons-"
                        f"{'-'.join(str(item) for item in lesson_numbers)}:cell-{cell_index}:entry-{entry_index}"
                    ),
                    "recognition_status": "verified",
                    "bbox": context["bbox"],
                }
            )
    for ambiguity in ambiguities:
        ambiguity.update(source_pdf=source_pdf, page=geometry.page_number)
    return PageResult(geometry.page_number, page_date, raw_events, ambiguities, tuple(rows))


def classify(subject: str) -> str:
    title = normalize_subject(subject)
    if re.match(r"^(?:рабочая\s+)?встреча\b", title):
        return "meetings"
    if re.match(
        r"^(?:нир\b|научно[- ]исследовательская работа\b|"
        r"(?:(?:учебная|производственная|преддипломная)\s+)?практика\b)", title,
    ):
        return "practice"
    return "classes"
