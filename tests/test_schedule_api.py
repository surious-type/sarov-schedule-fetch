import copy
import unittest
from datetime import date

from schedule_api import ScheduleError, build_week

MONDAY = date(2026, 12, 21)


def day(d, rows=()):
    return {
        "course": 2, "date": d.isoformat(), "published_at": "2026-12-10 19:25:25",
        "semester": {"id": 1, "name": "Осенний семестр", "academic_year": "2026/2027"},
        "groups": [{"prefix": "СКТ", "name": "СКТ-225"}, {"prefix": "ВМ", "name": "ВМ-225"}],
        "slots": [{"number": "1", "start": "09:00", "end": "10:35"}],
        "lessons": list(rows),
    }


def lesson(title, group="СКТ", **values):
    return {"group": group, "groups": ["СКТ", "ВМ"], "title": title,
            "slot": {"number": "1", "start": "09:00:00", "end": "10:35:00"},
            "teacher": "", "room": "", "public_details": "", "online": False, "subgroups": [],
            **values}


class ScheduleTests(unittest.TestCase):
    def test_selects_target_rows_and_keeps_personal_exclusions(self):
        def read(d):
            rows = {21: [lesson("Научно-исследовательская работа", public_details="ВНИИЭФ")],
                    22: [lesson("Спецсеминар Процессы переноса (второй курс)"),
                         lesson("Чужая пара", group="ВМ")],
                    23: [lesson("Высокопроизводительные вычисления", public_details="Семинар", room="Б106")],
                    24: [lesson("Параллельные вычисления", public_details="Онлайн: И.И. Иванов", room="Б119")] }
            return day(d, rows.get(d.day, []))
        data = build_week(MONDAY, read)
        self.assertEqual([(x["calendar"], x["subject"], x["room"]) for x in data["events"]], [
            ("practice", "Научно-исследовательская работа", "ВНИИЭФ"),
            ("classes", "Высокопроизводительные вычисления (семинар)", "Б106"),
            ("classes", "Параллельные вычисления", "Б119")])
        self.assertEqual(data["events"][-1]["details"], "Онлайн: И.И. Иванов")
        self.assertEqual(len(data["exclusions"]), 1)

    def test_rejects_mismatched_response_date_and_group(self):
        for changes in ({"date": "2026-12-30"}, {"groups": []}, {"published_at": None}):
            with self.subTest(changes=changes):
                with self.assertRaises(ScheduleError):
                    build_week(MONDAY, lambda d: day(d) | changes)

    def test_rejects_duplicates_and_mixed_publications(self):
        row = lesson("Предмет")
        with self.assertRaises(ScheduleError):
            build_week(MONDAY, lambda d: day(d, [row, copy.deepcopy(row)]))
        with self.assertRaises(ScheduleError):
            build_week(MONDAY, lambda d: day(d) | {"published_at": f"2026-12-{d.day} 19:00:00"})

    def test_subgroups_keep_practice_and_exclude_graphs(self):
        row = lesson("", public_details="НИР: ВНИИЭФ", subgroups=[
            {"label": "1 подгруппа", "title": "Научно-исследовательская работа", "teacher": "", "room": "", "online": False},
            {"label": "2 подгруппа", "title": "СПЕЦКУРС Основы теории графов", "teacher": "Селезнева", "room": "Б119", "online": True},
        ])
        result = build_week(MONDAY, lambda d: day(d, [row] if d == MONDAY else []))
        self.assertEqual([(x["calendar"], x["room"]) for x in result["events"]], [("practice", "ВНИИЭФ")])
        self.assertEqual(len(result["exclusions"]), 1)

    def test_confirmed_december_14_discrepancy_is_held_without_hiding_other_practice(self):
        monday = date(2026, 12, 14)
        slot = {"number": "4", "start": "15:00:00", "end": "16:35:00"}
        row = lesson("Научно-исследовательская работа", slot=slot, public_details="ВНИИЭФ")
        def read(d):
            return day(d, [row] if d.day in (14, 15) else []) | {"slots": [slot]}
        actual = build_week(monday, read)
        self.assertEqual([x["date"] for x in actual["events"]], ["2026-12-15"])
        self.assertEqual(actual["exclusions"][0]["date"], "2026-12-14")

    def test_empty_week_has_no_deletion_coverage(self):
        self.assertFalse(build_week(MONDAY, day)["week"]["safe_for_deletions"])
