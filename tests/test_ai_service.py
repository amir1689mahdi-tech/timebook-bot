import unittest

from ai_service import (
    AI_ENABLED, _is_medical_question, _select_knowledge,
    _availability_answer, generate_ai_reply,
)


class KnowledgeRetrievalTests(unittest.TestCase):
    def test_assistant_is_enabled_without_api_key(self):
        self.assertTrue(AI_ENABLED)

    def test_selects_entries_related_to_question(self):
        entries = [
            {"title": "ساعات کاری", "category": "پذیرش", "content": "مطب شنبه تا چهارشنبه باز است."},
            {"title": "هزینه خدمات", "category": "مالی", "content": "هزینه جرم‌گیری را از پذیرش بپرسید."},
            {"title": "نشانی", "category": "تماس", "content": "نشانی مطب در خیابان اصلی است."},
        ]
        selected = _select_knowledge("هزینه جرم‌گیری چقدر است؟", entries)
        self.assertEqual(selected[0]["title"], "هزینه خدمات")

    def test_persian_arabic_variants_match(self):
        entries = [{"title": "آدرس", "category": "تماس", "content": "خیابان اصلی"}]
        selected = _select_knowledge("آدرس مطب کجاست؟", entries)
        self.assertEqual(len(selected), 1)

    def test_unrelated_question_does_not_return_random_knowledge(self):
        entries = [{"title": "هزینه", "category": "مالی", "content": "هزینه خدمت"}]
        self.assertEqual(_select_knowledge("پرسش نامرتبط", entries), [])

    def test_medical_question_is_referred_to_human(self):
        self.assertTrue(_is_medical_question("برای دندان درد چه دارویی بخورم؟"))

    def test_unknown_question_does_not_invent_answer(self):
        import asyncio
        answer = asyncio.run(generate_ai_reply(
            "سؤال ناشناخته", [], {}, [], [], [], None
        ))
        self.assertIn("اطلاعات تأییدشده", answer)

    def test_slot_lookup_requires_date_and_service(self):
        self.assertIn("تاریخ شمسی", _availability_answer(
            "زمان آزاد جرم گیری", [{"service_key": "cleaning", "title": "جرم گیری"}], lambda *_: {}
        ))
        self.assertIn("نام خدمت", _availability_answer(
            "زمان آزاد 1405/10/01", [{"service_key": "cleaning", "title": "جرم گیری"}], lambda *_: {}
        ))


if __name__ == "__main__":
    unittest.main()
