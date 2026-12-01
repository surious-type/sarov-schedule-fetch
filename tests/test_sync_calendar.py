import unittest
from datetime import datetime, timezone
from sync_calendar import plan, choose_week, validate_index, managed, payload

START = "2099-12-14T09:00:00+03:00"
END = "2099-12-14T10:35:00+03:00"
URL = "https://sarov.msu.ru/sites/default/files/test.pdf"
NOW = datetime(2099, 12, 1, tzinfo=timezone.utc)
LESSON = {"source_id": "skt225-" + "a"*24, "calendar": "classes",
          "subject": "Параллельные алгоритмы", "teacher": "И.И. Иванов", "room": "Б202",
          "source_url": URL, "date": "2099-12-14", "start": START, "end": END}


def data(ambiguities=None):
    return {"events": [LESSON], "ambiguities": ambiguities or [], "week": {
        "window_start": "2099-12-14T00:00:00+03:00", "window_end": "2099-12-20T00:00:00+03:00",
        "status": "verified", "safe_for_deletions": True,
        "coverage": [{"start": START, "end": "2099-12-14T20:05:00+03:00"}]}}


def event(**changes):
    return {**payload(LESSON), "status": "confirmed", "id": "test", **changes}


def calendars(*events):
    return {"classes": list(events), "practice": [], "meetings": []}


class SyncTests(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(plan(data(), calendars(event()), NOW), ([], [], 1))

    def test_legacy_no_marker_line(self):
        e = event(description="И.И. Иванов Группа: СКТ-225\n" + URL)
        self.assertFalse(managed(e))
        self.assertEqual(plan(data(), calendars(e), NOW), ([], [], 1))

    def test_create(self):
        self.assertEqual(plan(data(), calendars(), NOW)[0][0][0], "create")

    def test_update_preserves_notes(self):
        e = event(location="Б106", description=payload(LESSON)["description"] + "\nМоя заметка")
        ops, issues, _ = plan(data(), calendars(e), NOW)
        self.assertEqual(issues, [])
        self.assertEqual(ops[0][0], "update")
        self.assertIn("Моя заметка", payload(LESSON, e)["description"])

    def test_delete_covered(self):
        extra = event(summary="Лишняя пара", start={"dateTime": "2099-12-14T10:45:00+03:00"},
                      end={"dateTime": "2099-12-14T12:20:00+03:00"})
        self.assertEqual([o[0] for o in plan(data(), calendars(event(), extra), NOW)[0]], ["delete"])
        self.assertEqual(plan(data([{"code": "ambiguous"}]), calendars(event(), extra), NOW)[0], [])

    def test_attendee_does_not_block_managed_delete(self):
        extra = event(summary="Лишняя пара", start={"dateTime": "2099-12-14T10:45:00+03:00"},
                      end={"dateTime": "2099-12-14T12:20:00+03:00"},
                      attendees=[{"email": "student@example.com", "responseStatus": "accepted"}])
        ops, issues, _ = plan(data(), calendars(event(), extra), NOW)
        self.assertEqual([o[0] for o in ops], ["delete"])
        self.assertEqual(issues, [])
        extra["description"] = "Личная заметка"
        self.assertEqual(plan(data(), calendars(event(), extra), NOW)[0], [])

    def test_attendee_does_not_block_update(self):
        e = event(location="Б106", attendees=[{"email": "student@example.com"}])
        ops, issues, _ = plan(data(), calendars(e), NOW)
        self.assertEqual([o[0] for o in ops], ["update"])
        self.assertEqual(issues, [])

    def test_no_delete_without_markers(self):
        extra = event(summary="Личная встреча", description="Моя заметка")
        self.assertEqual(plan(data(), calendars(event(), extra), NOW)[0], [])

    def test_duplicate_conflict(self):
        ops, issues, _ = plan(data(), calendars(event(), event(id="second")), NOW)
        self.assertEqual(ops, [])
        self.assertTrue(issues)

    def test_wrong_calendar_unmanaged_no_duplicate(self):
        e = event(description="Моя заметка")
        c = {"classes": [], "practice": [e], "meetings": []}
        ops, issues, _ = plan(data(), c, NOW)
        self.assertEqual(ops, [])
        self.assertTrue(issues)

    def test_past(self):
        self.assertEqual(plan(data(), calendars(event()), datetime(2100,1,1,tzinfo=timezone.utc)), ([], [], 0))

    def test_prioritize_pending_over_legacy(self):
        first = {"week_id": "a", "week_number": 1, "window_start": START, "window_end": END,
                 "fingerprint": "new", "source_pdf_sha256": "same"}
        second = dict(first, week_id="b", week_number=2)
        index = {"weeks": [first, second], "rules_version": "v1"}
        state = {"weeks": {"1": {"status": "verified", "pdf_sha256": "same"}}}
        self.assertEqual(choose_week(index, state, NOW), second)

    def test_stale(self):
        index = {"schema_version": 2, "group": "СКТ-225", "timezone": "Europe/Moscow",
                 "rules_version": "v1", "fetched_at": "2099-11-29T00:00:00Z", "snapshot_id": "s"}
        index["validation"] = dict(index, status="passed")
        with self.assertRaises(AssertionError):
            validate_index(index, NOW, "v1")


if __name__ == "__main__":
    unittest.main()
