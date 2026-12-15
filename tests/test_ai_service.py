import unittest

from ai_service import _parse_slot_arguments, _select_knowledge


class KnowledgeRetrievalTests(unittest.TestCase):
    def test_selects_entries_related_to_question(self):
        entries = [
            {"title": "ساعات کاری", "category": "پذیرش", "content": "مطب شنبه تا چهارشنبه باز است."},
            {"title": "هزینه خدمات", "category": "مالی", "content": "هزینه جرم‌گیری را از پذیرش بپرسید."},
            {"title": "نشانی", "category": "تماس", "content": "نشانی مطب در خیابان اصلی است."},
        ]
        selected = _select_knowledge("هزینه جرم‌گیری چقدر است؟", entries)
        self.assertEqual(selected[0]["title"], "هزینه خدمات")

    def test_persian_word_matching_is_case_insensitive(self):
        entries = [
            {"title": "ساعات کاری", "category": "پذیرش", "content": "شنبه تا چهارشنبه"},
            {"title": "نشانی", "category": "تماس", "content": "خیابان اصلی"},
        ]
        selected = _select_knowledge("ساعات کاری مطب", entries)
        self.assertEqual(selected[0]["title"], "ساعات کاری")

    def test_parses_valid_slot_lookup_arguments(self):
        service_key, jalali_date = _parse_slot_arguments('{"service_key":"cleaning","jalali_date":"1405/10/01"}')
        self.assertEqual(service_key, "cleaning")
        self.assertEqual(jalali_date, "1405/10/01")

    def test_rejects_invalid_slot_lookup_date(self):
        with self.assertRaises(ValueError):
            _parse_slot_arguments('{"service_key":"cleaning","jalali_date":"tomorrow"}')

    def test_falls_back_to_small_subset_when_no_terms_match(self):
        entries = [{"title": f"عنوان {i}", "category": "عمومی", "content": "متن"} for i in range(12)]
        selected = _select_knowledge("xyzabc", entries, limit=5)
        self.assertEqual(len(selected), 4)


if __name__ == "__main__":
    unittest.main()
