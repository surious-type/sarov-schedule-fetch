import unittest
from datetime import datetime, timezone
from sync_calendar import plan, choose_week, managed, payload, RULES_VERSION

START = "2099-12-14T09:00:00+03:00"
END = "2099-12-14T10:35:00+03:00"
URL = "https://sarov.msu.ru/api/public/schedule?course=2&date=2099-12-14"
NOW = datetime(2099, 12, 1, tzinfo=timezone.utc)
LESSON = {"source_id": "skt225-" + "a"*24, "calendar": "classes",
          "subject": "Параллельные алгоритмы", "teacher": "И.И. Иванов", "room": "Б202",
          "source_url": URL, "date": "2099-12-14", "start": START, "end": END}


def data(coverage=True):
    return {"events": [LESSON], "week": {
        "window_start": "2099-12-14T00:00:00+03:00", "window_end": "2099-12-20T00:00:00+03:00",
        "safe_for_deletions": coverage,
        "coverage": [{"start": START, "end": "2099-12-14T20:05:00+03:00"}]}}


def event(**changes):
    return {**payload(LESSON), "status": "confirmed", "id": "test", **changes}


def calendars(*events):
    return {"classes": list(events), "practice": [], "meetings": []}


class SyncTests(unittest.TestCase):
    def test_exact(self):
        self.assertEqual(plan(data(), calendars(event()), NOW), ([], [], 1))

    def test_preexisting_exact_lesson_needs_no_metadata_update(self):
        new = dict(LESSON, teacher="Иванов Иван Иванович")
        existing = event(description="И.И. Иванов Группа: СКТ-225")
        self.assertFalse(managed(existing))
        self.assertEqual(plan(data() | {"events": [new]}, calendars(existing), NOW), ([], [], 1))

    def test_special_course_prefix_does_not_duplicate_existing_lesson(self):
        new = dict(LESSON, subject="Спецкурс " + LESSON["subject"])
        self.assertEqual(plan(data() | {"events": [new]}, calendars(event()), NOW), ([], [], 1))

    def test_preexisting_owned_lesson_is_not_deleted_without_api_provenance(self):
        existing = event(summary="Ранее импортированная пара",
                         description="Группа: СКТ-225\nID расписания: " + LESSON["source_id"])
        self.assertTrue(managed(existing))
        ops, issues, _ = plan(data() | {"events": []}, calendars(existing), NOW)
        self.assertEqual(ops, [])
        self.assertTrue(issues)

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
        self.assertEqual(plan(data(False), calendars(event(), extra), NOW)[0], [])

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

    def test_chooses_changed_week_before_daily_recheck(self):
        first = {"week": {"week_id": "a", "fingerprint": "same"}}
        second = {"week": {"week_id": "b", "fingerprint": "new"}}
        state = {"processed_weeks": {"a": {"fingerprint": "same", "rules_version": RULES_VERSION,
                                             "checked_at": "2099-11-29T00:00:00+00:00"}}}
        self.assertEqual(choose_week([first, second], state, NOW), second)
        self.assertEqual(choose_week([first], state, NOW), first)

    def test_mixed_online_details_are_saved(self):
        lesson = dict(LESSON, details="Онлайн: И.И. Иванов", online=False)
        self.assertIn("Детали расписания: Онлайн: И.И. Иванов", payload(lesson)["description"])

    def test_recurring_instance_is_never_deleted(self):
        extra = event(summary="Повтор", recurringEventId="parent")
        ops, issues, _ = plan(data(), calendars(event(), extra), NOW)
        self.assertEqual(ops, [])
        self.assertTrue(issues)


if __name__ == "__main__":
    unittest.main()
