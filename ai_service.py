"""Offline, source-grounded reception assistant for TimeBook.

This module does not call an external model or send user messages outside TimeBook.
It retrieves administrator-approved facts and returns conservative, deterministic answers.
"""
from __future__ import annotations

import re
from typing import Any, Callable

AI_ENABLED = True


class AIUnavailable(RuntimeError):
    """Raised when a requested local lookup cannot be completed."""


def _normalize(value: str) -> str:
    value = str(value or "").lower()
    value = value.translate(str.maketrans({
        "ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه",
        "أ": "ا", "إ": "ا", "ؤ": "و", "ئ": "ی",
        "۰": "0", "۱": "1", "۲": "2", "۳": "3", "۴": "4",
        "۵": "5", "۶": "6", "۷": "7", "۸": "8", "۹": "9",
    }))
    value = re.sub(r"[\u064b-\u065f\u0670]", "", value)
    value = re.sub(r"[^\w/]+", " ", value)
    return " ".join(value.split())


_STOPWORDS = {
    "از", "به", "در", "با", "برای", "که", "را", "و", "یا", "این", "اون",
    "من", "ما", "شما", "لطفا", "لطفاً", "میشه", "میخواستم", "میخوام",
    "چطور", "چگونه", "چی", "چه", "هست", "است", "دارید", "دارم", "کنم",
    "کنید", "کنیم", "یک", "رو", "هم", "تا", "اگر", "آیا",
}


def _tokens(value: str) -> set[str]:
    return {word for word in _normalize(value).split() if len(word) > 1 and word not in _STOPWORDS}


def _select_knowledge(message: str, knowledge: list[dict[str, Any]], limit: int = 4) -> list[dict[str, Any]]:
    query_terms = _tokens(message)
    ranked: list[tuple[int, dict[str, Any]]] = []
    for item in knowledge:
        searchable = " ".join(str(item.get(key, "")) for key in ("title", "category", "content"))
        terms = _tokens(searchable)
        overlap = len(query_terms & terms)
        if overlap:
            ranked.append((overlap, item))
    ranked.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in ranked[:limit]]


_MEDICAL_TERMS = {
    "درد", "دندان درد", "خونریزی", "ورم", "تورم", "تب", "عفونت", "دارو",
    "قرص", "آنتی بیوتیک", "درمان", "تشخیص", "علائم", "علامت", "بی حسی",
    "حساسیت", "شکستگی", "شکسته", "چرک", "اورژانس", "جراحی", "نسخه",
}


def _is_medical_question(message: str) -> bool:
    normalized = _normalize(message)
    terms = _tokens(normalized)
    return any(term in normalized for term in _MEDICAL_TERMS) or bool(
        terms & {"درد", "درمان", "دارو", "تشخیص", "علائم", "تب", "ورم", "خونریزی"}
    )


def _clinic_answer(message: str, clinic: dict[str, Any]) -> str | None:
    text = _normalize(message)
    fields = (
        (("نشانی", "آدرس", "کجا", "موقعیت"), "address", "نشانی مطب"),
        (("شماره", "تلفن", "تماس", "موبایل"), "phone", "شماره تماس مطب"),
        (("نام پزشک", "دکتر", "پزشک"), "doctor", "نام پزشک"),
        (("نام مطب", "اسم مطب"), "clinic_name", "نام مطب"),
        (("تخصص",), "specialty", "تخصص"),
        (("توضیحات", "درباره مطب", "معرفی"), "description", "توضیحات مطب"),
    )
    for phrases, key, label in fields:
        if any(_normalize(phrase) in text for phrase in phrases):
            value = str(clinic.get(key, "")).strip()
            return f"{label}: {value}" if value else f"{label} هنوز در سامانه ثبت نشده است."
    return None


def _hours_answer(hours: list[dict[str, Any]]) -> str:
    day_names = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنجشنبه", "جمعه", "شنبه", "یکشنبه"]
    lines = []
    for item in hours:
        try:
            day = day_names[int(item["weekday"])]
        except (KeyError, ValueError, TypeError, IndexError):
            continue
        if item.get("is_open"):
            lines.append(f"{day}: {item.get('start_time', '')} تا {item.get('end_time', '')}")
        else:
            lines.append(f"{day}: تعطیل")
    return "ساعات کاری ثبت‌شده مطب:\n" + "\n".join(lines) if lines else "ساعات کاری هنوز در سامانه ثبت نشده است."


def _service_answer(services: list[dict[str, Any]]) -> str:
    if not services:
        return "فهرست خدمات هنوز در سامانه ثبت نشده است."
    return "خدمات ثبت‌شده:\n" + "\n".join(
        f"• {item.get('title', 'خدمت')} (مدت تقریبی: {item.get('duration_min', 'نامشخص')} دقیقه)"
        for item in services
    )


def _availability_answer(message: str, services: list[dict[str, Any]],
                         slot_lookup: Callable[[str, str], dict[str, Any]] | None) -> str | None:
    text = _normalize(message)
    if not any(word in text for word in ("زمان آزاد", "ساعت خالی", "نوبت خالی", "وقت خالی", "زمان خالی")):
        return None
    date_match = re.search(r"(14\d{2}/\d{1,2}/\d{1,2})", text)
    if not date_match:
        return "برای بررسی زمان‌های آزاد، تاریخ شمسی را به شکل ۱۴۰۵/۰۹/۲۲ وارد کنید."
    if slot_lookup is None:
        return "بررسی زمان‌های آزاد در حال حاضر در دسترس نیست."
    date = date_match.group(1)
    matched = None
    for service in services:
        title = _normalize(str(service.get("title", "")))
        key = _normalize(str(service.get("service_key", "")))
        if (title and title in text) or (key and key in text):
            matched = service
            break
    if not matched:
        return "نام خدمت موردنظر را هم بنویسید تا زمان‌های آزاد همان خدمت بررسی شود."
    result = slot_lookup(str(matched.get("service_key", "")), date)
    if not result.get("ok"):
        return str(result.get("message") or "بررسی زمان‌های آزاد انجام نشد.")
    times = result.get("available_times") or []
    heading = f"زمان‌های آزاد {result.get('service', matched.get('title', 'خدمت'))} در تاریخ {result.get('date', date)}:"
    if not times:
        return heading + "\nبرای این تاریخ زمان آزادی ثبت نشده است."
    return heading + "\n" + "، ".join(str(value) for value in times[:12])


async def generate_ai_reply(message: str, history: list[dict[str, str]],
                            clinic: dict[str, Any], knowledge: list[dict[str, Any]],
                            services: list[dict[str, Any]], hours: list[dict[str, Any]],
                            slot_lookup: Callable[[str, str], dict[str, Any]] | None = None) -> str:
    """Return a Persian answer using only local TimeBook data."""
    del history  # No conversation history is persisted or sent to a third party.
    clean = str(message or "").strip()
    if not clean:
        return "پیام خالی است. پرسش خود را بنویسید."
    if _is_medical_question(clean):
        return "من فقط برای امور پذیرش و اطلاعات اداری مطب پاسخ می‌دهم و نمی‌توانم درباره علائم، تشخیص یا درمان راهنمایی کنم. لطفاً این موضوع را مستقیماً با پزشک یا کارکنان مطب مطرح کنید. اگر وضعیت فوری است، از خدمات اورژانس محلی کمک بگیرید."
    availability = _availability_answer(clean, services, slot_lookup)
    if availability:
        return availability
    text = _normalize(clean)
    if any(word in text for word in ("ساعت کاری", "چه ساعتی", "کی باز", "چه روزهایی", "روزهای کاری", "تعطیل")):
        return _hours_answer(hours)
    if any(word in text for word in ("خدمات", "چه کار", "چه خدماتی", "سرویس")):
        return _service_answer(services)
    direct = _clinic_answer(clean, clinic)
    if direct:
        return direct
    matches = _select_knowledge(clean, knowledge)
    if matches:
        # Return the approved source text verbatim. No model-generated claims.
        return "\n\n".join(
            f"{item.get('title', 'اطلاعات')}\n{item.get('content', '')}"
            for item in matches
        )[:3000]
    return "برای این پرسش اطلاعات تأییدشده‌ای در سامانه پیدا نکردم. لطفاً با پذیرش مطب تماس بگیرید تا پاسخ دقیق دریافت کنید."
