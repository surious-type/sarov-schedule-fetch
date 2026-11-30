import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pypdfium2
from jsonschema import Draft202012Validator, ValidationError

from fetch_schedule import SCHEDULE_URL
from process_schedule import (
    SCHEMA_PATH, assign_identities, build_schedule, digest, file_info, process,
    snapshot_files, validate_schedule, verify_output,
)

from recognizer import PageGeometry, RecognitionError, WordBox, classify, recognize_page_geometry
from rules import apply_skt225_rules

FIXTURES = Path(__file__).parent / "fixtures" / "geometry"
SEMESTER = "Осенний семестр 2026/2027 учебного года"


def recognize_fixture(day):
    data = json.loads((FIXTURES / f"{day}.json").read_text())
    return recognize_page_geometry(
        PageGeometry.from_dict(data["geometry"]), semester=SEMESTER,
        source_pdf=data["derived_from"],
    )


class ProcessingTests(unittest.TestCase):
    def test_rules(self):
        for subject in (
            "Основы теории графов", "Спецсеминар «Вычислительная\u00a0гидродинамика»",
            "Спецсеминар\nВычислительные технологии",
            "Спец. семинар: Процессы переноса", "Решение нелинейных дифференциальных уравнений",
            "Численные методы механики сплошных сред (семинар)",
        ):
            with self.subTest(subject=subject):
                self.assertFalse(apply_skt225_rules(subject).include)
        for subject in (
            "Спецсеминар «Параллельные вычисления и анализ алгоритмов»",
            "Особенности практического использования нейронных сетей",
            "Спецсеминар «Особенности нейронных сетей»",
            "Введение в основы теории графов",
        ):
            with self.subTest(subject=subject):
                self.assertTrue(apply_skt225_rules(subject).include)

    def test_categories(self):
        for subject, target in (
            ("НИР", "practice"),
            ("Научно-исследовательская работа", "practice"),
            ("Производственная практика", "practice"),
            ("Встреча с руководителем", "meetings"),
            ("Математика (практика)", "classes"),
            ("Параллельные вычисления и анализ алгоритмов", "classes"),
        ):
            self.assertEqual(classify(subject), target)

    def test_neighbor_and_merged_cells(self):
        page = recognize_fixture("2026-12-24")
        self.assertEqual(page.ambiguities, [])
        self.assertEqual([e["lesson_number"] for e in page.raw_events], [4, 5, 6])
        self.assertFalse(any("исследовательская работа" in e["subject"].casefold() for e in page.raw_events))
        page = recognize_fixture("2026-11-26")
        self.assertFalse(any(e["lesson_number"] in {1, 2, 3} for e in page.raw_events))

    def test_special_cases_from_historical_geometry(self):
        page = recognize_fixture("2026-12-03")
        subjects = [e["subject"] for e in page.raw_events if e["lesson_number"] == 6]
        self.assertEqual(len(subjects), 2)
        self.assertEqual(sum(apply_skt225_rules(title).include for title in subjects), 1)
        page = recognize_fixture("2026-12-25")
        self.assertEqual([
            e["lesson_number"] for e in page.raw_events
            if e["subject"].startswith("Высокопроизводительные вычисления")
        ], [3, 4])
        page = recognize_fixture("2026-12-28")
        self.assertEqual(sum(e["lesson_number"] == 5 for e in page.raw_events), 2)

    def test_cell_divided_across_width_and_height(self):
        page = recognize_fixture("2026-10-29")
        row = [e for e in page.raw_events if e["lesson_number"] == 3]
        self.assertEqual([e["subject"] for e in row], [
            "Нелинейные дифференциальные уравнения", "Научно-исследовательская работа",
        ])
        self.assertEqual(row[0]["teacher"], "А.И. Аристов")
        self.assertEqual(row[1]["room"], "ВНИИЭФ")

    def test_online_qualifier_does_not_override_exclusion(self):
        self.assertFalse(apply_skt225_rules("Основы теории графов (семинар) online").include)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.base = Path("unused")
        self.pages = {}
        self.manifest = {
            "semester": SEMESTER, "source": SCHEDULE_URL, "course": 2,
            "fetched_at": "2026-11-30T12:00:00Z", "files": [],
        }
        for number in range(13, 19):
            fixture = json.loads((FIXTURES / "weeks" / f"week-{number}.json").read_text())
            name = fixture["derived_from"]
            self.manifest["files"].append({
                "file": name, "source_url": f"{SCHEDULE_URL.rsplit('/', 1)[0]}/sites/default/files/week-{number}.pdf",
                "sha256": fixture["source_pdf_sha256"], "week_number": number,
            })
            self.pages[name] = [PageGeometry.from_dict(page) for page in fixture["pages"]]

    def schedule(self):
        return build_schedule(self.base, self.manifest, geometry_loader=lambda path: self.pages[path.name])

    def test_determinism_and_week_level_changes(self):
        first = self.schedule()
        self.assertEqual(first, self.schedule())
        self.manifest["fetched_at"] = "2026-11-30T13:00:00Z"
        unchanged = self.schedule()
        self.assertEqual(first["weeks"], unchanged["weeks"])
        self.assertEqual(first["events"], unchanged["events"])
        self.manifest["files"][4]["sha256"] = "a" * 64
        modified = self.schedule()
        self.assertEqual([
            a["week_number"] for a, b in zip(first["weeks"], modified["weeks"]) if a["fingerprint"] != b["fingerprint"]
        ], [17])

    def test_times_rooms_and_teachers_do_not_form_identity(self):
        schedule = self.schedule()
        week = schedule["weeks"][0]
        event = next(e for e in schedule["events"] if e["week_id"] == week["week_id"])
        changed = {**event, "start": "16:45", "end": "18:20", "room": "Новая", "teacher": "Преподаватель"}
        original = event.copy()
        assign_identities(SEMESTER, week["week_id"], [original])
        assign_identities(SEMESTER, week["week_id"], [changed])
        self.assertEqual(original["source_id"], changed["source_id"])
        self.assertEqual(len({e["source_id"] for e in schedule["events"]}), len(schedule["events"]))

    def test_missing_page_invalidates_deletion_without_losing_other_events(self):
        item = self.manifest["files"][3]
        pages = self.pages[item["file"]]
        pages.pop(2)
        pages[:] = [replace(page, page_number=i) for i, page in enumerate(pages, start=1)]
        schedule = self.schedule()
        week = schedule["weeks"][3]
        self.assertEqual(week["week_number"], 16)
        self.assertGreater(week["included_count"], 0)
        self.assertFalse(week["safe_for_deletions"])
        self.assertTrue(any(
            a["code"] == "missing_day" and a["date"] == "2026-12-16" for a in schedule["ambiguities"]
        ))
        self.pages[item["file"]] = []
        with self.assertRaises(RecognitionError):
            self.schedule()

    def test_ambiguity_preserves_provenance_and_other_cells(self):
        item = self.manifest["files"][5]
        page = self.pages[item["file"]][0]
        original = recognize_page_geometry(page, semester=SEMESTER, source_pdf=item["file"])
        event = next(e for e in original.raw_events if e["lesson_number"] == 4)
        x0, x1, top, bottom = event["bbox"]
        center = (top + bottom) / 2
        self.pages[item["file"]][0] = replace(page, words=(
            *page.words, WordBox("crosses", x1 - 8, x1 + 8, center - 2, center + 2),
        ))
        schedule = self.schedule()
        self.assertTrue(any(e["date"] == "2026-12-28" for e in schedule["events"]))
        issue = next(a for a in schedule["ambiguities"] if a["code"] == "text_crosses_cell_border")
        self.assertEqual(issue["page"], 1)
        self.assertEqual(issue["bbox"], [x0, x1, top, bottom])
        self.assertEqual(issue["source_url"], item["source_url"])
        self.assertEqual(issue["start"], "2026-12-28T15:00:00+03:00")
        self.assertFalse(schedule["weeks"][-1]["safe_for_deletions"])

    def test_raster_filled_cell_is_not_assumed_empty(self):
        item = self.manifest["files"][5]
        page = self.pages[item["file"]][0]
        original = recognize_page_geometry(page, semester=SEMESTER, source_pdf=item["file"])
        x0, x1, top, bottom = original.raw_events[0]["bbox"]
        self.pages[item["file"]][0] = replace(page, rasters=((x0 + 3, x1 - 3, top + 3, bottom - 3),))
        schedule = self.schedule()
        self.assertTrue(any(a["code"] == "raster_in_cell" for a in schedule["ambiguities"]))
        self.assertFalse(schedule["weeks"][-1]["safe_for_deletions"])

    def test_schema_and_semantic_validation(self):
        schedule = self.schedule()
        Draft202012Validator.check_schema(json.loads(SCHEMA_PATH.read_text()))
        invalid = deepcopy(schedule)
        invalid["events"][0]["start"] = "09:00"
        with self.assertRaises(ValidationError):
            validate_schedule(invalid, self.manifest)
        invalid = deepcopy(schedule)
        invalid["events"][0]["end"] = invalid["events"][0]["start"]
        with self.assertRaises(RecognitionError):
            validate_schedule(invalid, self.manifest)

    def test_compact_documents_are_bound_to_same_snapshot(self):
        schedule = self.schedule()
        files = snapshot_files(schedule)
        index = json.loads(files["publish/index.json"])
        self.assertEqual(index["snapshot_id"], index["validation"]["snapshot_id"])
        for week in index["weeks"]:
            raw = files[f"publish/{week['path']}"]
            self.assertEqual(week["sha256"], digest(raw))
            data = json.loads(raw)
            self.assertEqual(data["snapshot_id"], index["snapshot_id"])
            self.assertEqual(data["week"]["fingerprint"], week["fingerprint"])

    def test_artifact_checksums_and_state_preservation(self):
        def fixture_fetch(directory):
            directory.mkdir()
            html = (
                f"<h3>{SEMESTER}</h3><p>2 курс</p>"
                '<a href="/sites/default/files/week-18.pdf">Неделя 18</a>'
            )
            (directory / "raspisanie.html").write_text(html)
            item = self.manifest["files"][-1].copy()
            with pypdfium2.PdfDocument.new() as pdf:
                pdf.new_page(100, 100).close()
                pdf.save(directory / item["file"])
            item.update(file_info(directory / item["file"]))
            return {**self.manifest, "files": [item | {"label": "Неделя 18"}], "pdf_count": 1}

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            state = directory / "sync-state.json"
            state.write_bytes(b'{"weeks": {"14": {"status": "verified"}}}')
            legacy_state = directory / ".automation" / "skt225-sync-state.json"
            legacy_state.parent.mkdir()
            legacy_state.write_bytes(b'{"schema_version":1}')
            checkpoint_before = state.read_bytes(), legacy_state.read_bytes()
            output = directory / "output"

            def load_fixture(staging, manifest):
                return build_schedule(staging, manifest, geometry_loader=lambda path: self.pages[path.name])

            with patch("process_schedule.fetch_to_directory", fixture_fetch), patch(
                "process_schedule.build_schedule", load_fixture,
            ):
                process(output)
            self.assertEqual(verify_output(output)["status"], "passed")
            self.assertEqual((state.read_bytes(), legacy_state.read_bytes()), checkpoint_before)
            pdf_path = next(output.glob("*.pdf"))
            original = pdf_path.read_bytes()
            pdf_path.write_bytes(original.replace(b"%PDF-", b"%PDX-", 1))
            with self.assertRaisesRegex(RecognitionError, "Повреждён PDF"):
                verify_output(output)
            pdf_path.write_bytes(original + b" ")
            with self.assertRaisesRegex(RecognitionError, "SHA-256"):
                verify_output(output)
            pdf_path.write_bytes(original)
            (output / "raspisanie.html").write_text((output / "raspisanie.html").read_text() + "\n")
            with self.assertRaisesRegex(RecognitionError, "SHA-256"):
                verify_output(output)
