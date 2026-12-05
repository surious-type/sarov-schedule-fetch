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

    def test_reconcile_imported_classes_on_wrong_day(self):
        fixture = data()
        fixture["week"]["source_url"] = URL
        fixture["week"]["coverage"].append(
            {"start": "2099-12-16T09:00:00+03:00", "end": "2099-12-16T20:05:00+03:00"})
        afternoon = dict(LESSON, start="2099-12-14T15:00:00+03:00",
                         end="2099-12-14T16:35:00+03:00", source_id="skt225-" + "b"*24)
        seminar = dict(LESSON, subject=LESSON["subject"] + " (семинар)",
                       start="2099-12-14T12:30:00+03:00", end="2099-12-14T14:05:00+03:00",
                       source_id="skt225-" + "c"*24)
        fixture["events"] += [afternoon, seminar]
        old = [event(id=f"old-{hour}",
                     start={"dateTime": f"2099-12-16T{hour}:30:00+03:00"},
                     end={"dateTime": f"2099-12-16T{end_hour}:05:00+03:00"},
                     description=f'{LESSON["teacher"]} Группа: СКТ-225 {URL}\n',
                     organizer={"self": True})
               for hour, end_hour in (("12", "14"), ("15", "17"))]
        current_seminar = {**payload(seminar), "id": "seminar"}
        personal = dict(old[0], id="personal", summary="Моя встреча")
        ops, issues, count = plan(fixture, calendars(*old, current_seminar, personal), NOW)
        self.assertEqual((issues, count), ([], 3))
        self.assertCountEqual(
            [(action, entry["id"] if entry else lesson["source_id"])
             for action, _, entry, lesson in ops],
            [("create", LESSON["source_id"]), ("create", afternoon["source_id"]),
             ("delete", "old-12"), ("delete", "old-15")])
        self.assertEqual(plan(fixture, calendars(event(), payload(afternoon),
                                                  current_seminar, personal), NOW), ([], [], 3))
        for changes in ({"description": old[0]["description"] + "Личная заметка"},
                        {"description": old[0]["description"].replace("test.pdf", "other.pdf")},
                        {"attendees": [{"email": "guest@example.com"}]},
                        {"recurringEventId": "parent"}, {"organizer": {"self": False}}):
            with self.subTest(changes=changes):
                ops, issues, _ = plan(fixture, calendars(dict(old[0], **changes), current_seminar), NOW)
                self.assertEqual(ops, [])
                self.assertTrue(issues)
        # Canonical managed descriptions also enter the fuzzy matcher, even
        # when the service account does not identify itself as the organizer.
        canonical_old = [
            dict(entry, description=f'Преподаватель: {LESSON["teacher"]}\nГруппа: СКТ-225\n{URL}',
                 organizer={"self": False})
            for entry in old
        ]
        ops, issues, _ = plan(fixture, calendars(*canonical_old, current_seminar), NOW)
        self.assertEqual(issues, [])
        self.assertCountEqual([op[0] for op in ops], ["create", "create", "delete", "delete"])
        current_source_id = dict(canonical_old[0], description=payload(LESSON)["description"])
        ops, issues, _ = plan(fixture, calendars(current_source_id, canonical_old[1], current_seminar), NOW)
        self.assertFalse(any(action == "delete" and entry["id"] == current_source_id["id"]
                             for action, _, entry, _ in ops))

        fixture["ambiguities"] = [{"code": "ambiguous"}]
        ops, _, _ = plan(fixture, calendars(*old, current_seminar), NOW)
        self.assertFalse(any(action == "delete" for action, *_ in ops))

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
