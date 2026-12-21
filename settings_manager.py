import json
import os
import re
from pathlib import Path
from typing import Any

SETTINGS_FILE = Path(__file__).parent / "settings.json"
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class SettingsError(Exception):
    """خطای نبودن یا ناقص بودن تنظیمات در settings.json."""


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def validate_settings(data: Any) -> list[str]:
    """بررسی سخت‌گیرانه‌ی تمام تنظیمات بدون هیچ مقدار پیش‌فرض. لیست خطاها را برمی‌گرداند."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["ساختار فایل settings.json باید یک آبجکت JSON معتبر باشد."]

    # 1. انتخاب ارائه‌دهنده هوش مصنوعی (gemini یا ollama)
    provider = data.get("AI_PROVIDER")
    if provider not in ("gemini", "ollama"):
        errors.append("AI_PROVIDER باید یکی از مقادیر 'gemini' یا 'ollama' باشد.")
    elif provider == "gemini":
        if not _is_nonempty_str(data.get("GEMINI_API_KEY")):
            errors.append("GEMINI_API_KEY تنظیم نشده است.")
        if "GEMINI_PROXY" not in data or not isinstance(data.get("GEMINI_PROXY"), str):
            errors.append("کلید GEMINI_PROXY باید به صورت رشته وجود داشته باشد (در صورت عدم نیاز خالی بگذارید).")
        if not _is_nonempty_str(data.get("GEMINI_MODEL")):
            errors.append("GEMINI_MODEL مشخص نشده است.")
    else:  # ollama
        if not _is_nonempty_str(data.get("LOCAL_LLM_URL")):
            errors.append("LOCAL_LLM_URL مشخص نشده است (مثلاً http://127.0.0.1:11434).")
        if not _is_nonempty_str(data.get("LOCAL_LLM_MODEL")):
            errors.append("LOCAL_LLM_MODEL مشخص نشده است (مثلاً qwen3.5:4b).")

    # 2. مشخصات دانش‌آموز
    student = data.get("STUDENT_INFO")
    if not isinstance(student, dict):
        errors.append("بخش STUDENT_INFO وجود ندارد.")
    else:
        for req_key in ("first_name", "last_name", "full_name", "preferred_format", "default_reply"):
            if not _is_nonempty_str(student.get(req_key)):
                errors.append(f"فیلد STUDENT_INFO.{req_key} خالی است.")
        for opt_key in ("grade_or_field", "student_id"):
            if opt_key not in student or not isinstance(student.get(opt_key), str):
                errors.append(f"کلید STUDENT_INFO.{opt_key} باید به صورت رشته وجود داشته باشد.")

    # 3. کلاس‌های هدف
    classes = data.get("TARGET_CLASSES")
    if not isinstance(classes, list) or not [c for c in classes if _is_nonempty_str(c)]:
        errors.append("حداقل یک کلاس در TARGET_CLASSES باید ثبت شود.")

    # 4. کلیدهای بولی
    for bool_key in ("SAFE_MODE", "IGNORE_SCHEDULE"):
        if not isinstance(data.get(bool_key), bool):
            errors.append(f"فیلد {bool_key} باید مقدار منطقی (true/false) داشته باشد.")

    # 5. زمان‌بندی
    ignore_sched = data.get("IGNORE_SCHEDULE") is True
    days = data.get("ACTIVE_DAYS")
    if not isinstance(days, list) or any(not isinstance(d, int) or isinstance(d, bool) or not (0 <= d <= 6) for d in days):
        errors.append("فیلد ACTIVE_DAYS باید لیستی از اعداد 0 تا 6 باشد.")
    elif not ignore_sched and len(days) == 0:
        errors.append("وقتی زمان‌بندی فعال است، حداقل یک روز در ACTIVE_DAYS باید انتخاب شود.")

    start_t = data.get("ACTIVE_START_TIME")
    end_t = data.get("ACTIVE_END_TIME")
    if not isinstance(start_t, str) or not _TIME_RE.match(start_t.strip()):
        errors.append("ACTIVE_START_TIME باید با فرمت HH:MM (مثلاً 07:00) باشد.")
    if not isinstance(end_t, str) or not _TIME_RE.match(end_t.strip()):
        errors.append("ACTIVE_END_TIME باید با فرمت HH:MM (مثلاً 10:00) باشد.")
    if (
        isinstance(start_t, str)
        and isinstance(end_t, str)
        and _TIME_RE.match(start_t.strip())
        and _TIME_RE.match(end_t.strip())
        and not ignore_sched
        and start_t.strip() >= end_t.strip()
    ):
        errors.append("ساعت پایان (ACTIVE_END_TIME) باید بعد از ساعت شروع (ACTIVE_START_TIME) باشد.")

    # 6. بازه‌های عددی
    c_min = data.get("CHECK_INTERVAL_MIN")
    c_max = data.get("CHECK_INTERVAL_MAX")
    cooldown = data.get("COOLDOWN_MINUTES")

    if not isinstance(c_min, int) or isinstance(c_min, bool) or c_min < 5:
        errors.append("CHECK_INTERVAL_MIN باید عدد صحیح حداقل 5 ثانیه باشد.")
    if not isinstance(c_max, int) or isinstance(c_max, bool) or c_max < 5:
        errors.append("CHECK_INTERVAL_MAX باید عدد صحیح حداقل 5 ثانیه باشد.")
    if isinstance(c_min, int) and isinstance(c_max, int) and not isinstance(c_min, bool) and not isinstance(c_max, bool):
        if c_min > c_max:
            errors.append("CHECK_INTERVAL_MIN نباید از CHECK_INTERVAL_MAX بزرگ‌تر باشد.")

    if not isinstance(cooldown, int) or isinstance(cooldown, bool) or cooldown < 0:
        errors.append("COOLDOWN_MINUTES باید عدد صحیح 0 یا بیشتر باشد.")

    return errors


def load_settings(strict: bool = True) -> dict[str, Any]:
    """خواندن settings.json؛ اگر strict=True باشد و اطلاعات ناقص باشد خطا می‌دهد."""
    if not SETTINGS_FILE.exists():
        if strict:
            raise SettingsError(
                "فایل settings.json پیدا نشد! لطفاً ابتدا پنل وب (ui_server.py) را باز کرده و تنظیمات را ذخیره کنید."
            )
        return {}

    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        if strict:
            raise SettingsError(f"فایل settings.json قابل خواندن نیست: {exc}") from exc
        return {}

    if strict:
        errors = validate_settings(data)
        if errors:
            raise SettingsError("تنظیمات ناقص یا نامعتبر است:\n- " + "\n- ".join(errors))

    # اعمال پروکسی به متغیر محیطی برای استفاده در ai_analyzer (بدون پیش‌فرض هاردکدشده)
    if isinstance(data, dict) and isinstance(data.get("GEMINI_PROXY"), str):
        os.environ["GEMINI_PROXY"] = data["GEMINI_PROXY"].strip()

    return data

VERSION_FILE = Path(__file__).parent / "VERSION"

def get_version() -> str:
    """خواندن شماره نسخه پروژه از فایل VERSION."""
    if VERSION_FILE.exists():
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    return "dev"