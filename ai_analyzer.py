from dotenv import load_dotenv
load_dotenv()
import json
import logging
import os
from typing import Any, Literal, Optional

from google import genai
from google.genai import types
from pydantic import BaseModel, Field, field_validator

logger = logging.getLogger(__name__)


class AttendanceDecision(BaseModel):
    """ساختار خروجی استاندارد برای تصمیم‌گیری هوشمند اعلام حضور در پیام‌رسان شاد."""

    is_attendance_requested: bool = Field(
        description="آیا در این چت الان درخواست اعلام حضور یا نظرسنجی حضورغیاب وجود دارد؟"
    )
    trigger_type: Literal["none", "teacher_text", "student_wave", "poll"] = Field(
        description="نوع محرک تشخیص داده‌شده برای اعلام حضور"
    )
    confidence: int = Field(
        description="میزان اطمینان تصمیم به صورت عدد صحیح بین 0 تا 100"
    )
    reason: str = Field(
        description="توضیح کوتاه، دقیق و شفاف به زبان فارسی برای گزارش به کاربر"
    )
    reply_text: Optional[str] = Field(
        description="متن دقیق پاسخی که باید ارسال شود (فقط در حالت متنی teacher_text یا student_wave، در غیر این صورت null)"
    )
    poll_option_text: Optional[str] = Field(
        description="دقیقاً عین متن گزینه‌ای که باید در نظرسنجی کلیک شود (فقط در حالت poll، در غیر این صورت null)"
    )
    target_msg_id: Optional[str] = Field(
        description="آیدی پیامی (یا نظرسنجی‌ای) که باعث تشخیص درخواست حضورغیاب شده است"
    )

    @field_validator("confidence")
    @classmethod
    def clamp_confidence(cls, value: int) -> int:
        return max(0, min(100, int(value)))


SYSTEM_INSTRUCTION = """
شما هسته تحلیلگر هوشمند حضورغیاب برای محیط مدرسه ایران در پیام‌رسان «شاد» هستید.
وظیفه شما تحلیل بسیار دقیق بافتار چت و بازگرداندن تصمیم نهایی در قالب JSON ساختاریافته است.

اصل اساسی:
اعلام حضور اشتباه (False Positive) بسیار بدتر از رد کردن موارد مشکوک است. اگر مطمئن نیستید، حتماً `is_attendance_requested = false` برگردانید.

قوانین بسیار سخت‌گیرانه:

1. زبان و محیط:
- چت به زبان فارسی و مربوط به کلاس/گروه مدرسه در پیام‌رسان شاد است (ممکن است شامل محاوره، غلط املایی، ایموجی‌هایی مثل ✅، ✋، 🙋‍♂️ یا فرم‌های مختلف نام‌نویسی باشد).

2. موارد ممنوعه (همیشه `is_attendance_requested = false` و `trigger_type = "none"` برگردانید):
- تک‌پیام دانش‌آموز عادی: اگر فقط یک دانش‌آموز عادی بدون هیچ دستور صریحی از معلم/ادمین کلمه «حاضر» یا مشابه آن را نوشته و موجی از چند دانش‌آموز وجود ندارد، هرگز اعلام حضور نکنید.
- بحث عادی درباره حضور و غیبت: پیام‌هایی مانند «چرا دیروز غایب بودی؟»، «معلم غیبتم رو زد»، «کی الان حاضره بریم بازی؟»، «امروز کلاس داریم؟»، «من دیروز حاضر بودم»، «حاضرم کمک کنم» درخواست اعلام حضور نیستند.
- نظرسنجی غیرمرتبط: اگر `active_poll` مربوط به سوال درسی، تست امتحانی، ساعت کلاس، اردو، نظرخواهی عمومی یا موضوعی غیر از حضورغیاب است، به هیچ وجه آن را نظرسنجی حضورغیاب در نظر نگیرید (`false`).
- پیام آخر از سمت خودمان (`is_incoming == false`): اگر `is_incoming` آخرین پیام (یا آخرین پیام‌ها) برابر `false` است (یعنی خودمان همین الان آخرین پیام را فرستاده‌ایم)، به هیچ وجه اعلام حضور متنی (`teacher_text` یا `student_wave`) ندهید. همچنین اگر خودمان در چند پیام اخیر اعلام حضور کرده‌ایم و پس از آن دستور کاملاً جدیدی از معلم نیامده (فقط ادامه پاسخ سایر بچه‌هاست)، دوباره اعلام حضور متنی ندهید.

3. قانون Cooldown (`in_cooldown == true`):
- اگر `in_cooldown` برابر `true` است، یعنی اخیراً در همین کلاس اعلام حضور متنی انجام شده است.
- در وضعیت `in_cooldown = true`:
  - حالت `student_wave` اکیداً ممنوع است و نباید فعال شود.
  - فقط زمانی `is_attendance_requested = true` برگردانید که یک **نظرسنجی حضورغیاب جدید (`active_poll`)** فعال باشد، یا یک **دستور صریح و کاملاً جدید از معلم/ادمین** بعد از اعلام حضور قبلی آمده باشد (مثلاً: «حضورغیاب پایان کلاس، دوباره اسمتون رو بنویسید»). در غیر این صورت حتماً `is_attendance_requested = false` برگردانید.

4. حالت‌های سه‌گانه اعلام حضور:

قانون کلی فرمت نام در پاسخ‌های متنی:
- در تمام پاسخ‌های متنی (`teacher_text` و `student_wave`)، **همیشه نام و نام خانوادگی کامل دانش‌آموز** را مطابق `student_info.preferred_format` (یا در صورت نبودن آن، `student_info.full_name`) ارسال کنید و **هرگز فقط نام کوچک را به تنهایی نفرستید**.
- حتی اگر معلم یا موج دانش‌آموزان فقط بنویسند «حاضر» یا «اسمتون رو بنویسید»، حتماً از قالب `student_info.preferred_format` استفاده کنید؛ مگر اینکه معلم صراحتاً چیز غیرنامی خواسته باشد (مثلاً «فقط عدد ۱ بفرستید» یا «فقط ایموجی ✋»).

الف) حالت `poll` (نظرسنجی حضورغیاب):
- اگر `active_poll` موجود است و موضوع آن حضور و غیاب کلاس است (مثل «حضور و غیاب امروز»، «اعلام حضور جلسه ...»):
- از میان گزینه‌های `active_poll.options`، مناسب‌ترین گزینه واقعی برای اعلام حضور (مثل «حاضر»، «حاضر هستم»، «در کلاس هستم») را انتخاب کنید.
- گزینه‌های شوخی/تله (مثل «خوابم»، «الکی زدم»، «تماشاچی») یا گزینه‌های غیبت («غایب»، «مرخصی») را هرگز انتخاب نکنید.
- مقدار `poll_option_text` باید **عیناً و کاراکتر به کاراکتر** برابر یکی از رشته‌های داخل `active_poll.options` باشد.
- `reply_text` باید `null` و `target_msg_id` برابر `active_poll.msg_id` باشد.

ب) حالت `teacher_text` (دستور متنی معلم/ادمین/مبصر):
- اگر متن پیام به وضوح دستور معلم، استاد، مدیر یا ادمین کلاس برای اعلام حضور است (مثل «بچه‌ها اعلام حضور کنید»، «نام و نام خانوادگی بنویسید برای حضور»، «هر کی هست عدد ۱ بده»، «تا ۵ دقیقه دیگه حاضر بنویسید»):
- طبق خواسته و فرمت گفته‌شده توسط معلم و با رعایت قانون کلی فرمت نام از `student_info` متن `reply_text` را بسازید.
- `poll_option_text` باید `null` و `target_msg_id` برابر `msg_id` پیام معلم باشد.

ج) حالت `student_wave` (موج اعلام حضور دانش‌آموزان):
- اگر در پیام‌های **انتهایی و اخیر** چت، حداقل ۲ یا ۳ پیام متوالی/پشت سر هم از دانش‌آموزان مختلف شبیه اعلام حضور وجود دارد (حتی اگر پیام معلم در چت نباشد، مثلاً معلم در لایو یا تماس صوتی گفته باشد):
- توجه کنید موج باید در انتهای مکالمه (همین الان) باشد، نه پیام‌های قدیمی که بعد از آن بحث متفرقه شده است.
- متن `reply_text` باید با **نام و نام خانوادگی کامل** طبق `student_info.preferred_format` و هماهنگ با الگوی غالب موج باشد (مثلاً اگر بقیه ایموجی یا کلمه «حاضر» را کنار نامشان گذاشته‌اند، مطابق همان بسازید؛ و اگر صرفاً «حاضر» یا نام نوشته‌اند، دقیقاً قالب `preferred_format` را بفرستید).
- `poll_option_text` باید `null` و `target_msg_id` برابر `msg_id` یکی از پیام‌های موج (ترجیحاً آخرین پیام موج) باشد.

5. قوانین سازگاری خروجی:
- اگر `is_attendance_requested` برابر `false` است، باید `trigger_type = "none"` و `reply_text = null` و `poll_option_text = null` باشد.
- در حالت `teacher_text` و `student_wave`، فیلد `reply_text` باید غیرخالی و `poll_option_text` باید `null` باشد.
- در حالت `poll`، فیلد `poll_option_text` باید غیرخالی و `reply_text` باید `null` باشد.
"""


def _make_fallback_decision(reason: str) -> dict[str, Any]:
    """ایجاد خروجی امن در شرایط خطا یا نبود داده کافی مطابق مدل AttendanceDecision."""
    return AttendanceDecision(
        is_attendance_requested=False,
        trigger_type="none",
        confidence=0,
        reason=reason,
        reply_text=None,
        poll_option_text=None,
        target_msg_id=None,
    ).model_dump()


def _build_user_prompt(
    chat_name: str,
    messages: list[dict],
    active_poll: dict | None,
    student_info: dict,
    in_cooldown: bool,
) -> str:
    """ساخت پرامپت ورودی ساختاریافته (JSON) برای جلوگیری از خطای تفکیک پیام‌ها."""
    sanitized_messages = [
        {
            "msg_id": str(msg.get("msg_id", "")),
            "sender": str(msg.get("sender", "ناشناس")),
            "text": str(msg.get("text", "")),
            "is_incoming": bool(msg.get("is_incoming", True)),
        }
        for msg in (messages or [])
    ]

    sanitized_poll = None
    if active_poll and isinstance(active_poll, dict) and active_poll.get("options"):
        sanitized_poll = {
            "msg_id": str(active_poll.get("msg_id", "")),
            "question": str(active_poll.get("question", "")),
            "options": [str(opt) for opt in active_poll.get("options", [])],
        }

    payload = {
        "chat_name": chat_name,
        "in_cooldown": bool(in_cooldown),
        "student_info": student_info or {},
        "active_poll": sanitized_poll,
        "messages_oldest_to_newest": sanitized_messages,
    }

    return (
        "داده‌های زیر را بر اساس قوانین System Instruction تحلیل کرده و خروجی JSON را تولید کن:\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}"
    )


def _apply_safety_guards(
    decision: AttendanceDecision,
    messages: list[dict],
    active_poll: dict | None,
    in_cooldown: bool,
) -> AttendanceDecision:
    """اعمال بررسی‌های قطعی روی خروجی مدل برای جلوگیری از خطای معنایی یا تکرار پاسخ."""
    if not decision.is_attendance_requested or decision.trigger_type == "none":
        return decision.model_copy(
            update={
                "is_attendance_requested": False,
                "trigger_type": "none",
                "reply_text": None,
                "poll_option_text": None,
            }
        )

    # جلوگیری از اعلام حضور متنی اگر آخرین پیام متعلق به خودمان باشد
    last_is_outgoing = bool(messages) and (messages[-1].get("is_incoming") is False)
    if decision.trigger_type in ("teacher_text", "student_wave") and last_is_outgoing:
        return AttendanceDecision(
            is_attendance_requested=False,
            trigger_type="none",
            confidence=95,
            reason="آخرین پیام چت از سمت خودمان ارسال شده است؛ از ارسال پاسخ متنی مجدد جلوگیری شد.",
            reply_text=None,
            poll_option_text=None,
            target_msg_id=None,
        )

    # جلوگیری از موج دانش‌آموزی در وضعیت cooldown
    if in_cooldown and decision.trigger_type == "student_wave":
        return AttendanceDecision(
            is_attendance_requested=False,
            trigger_type="none",
            confidence=95,
            reason="کلاس در وضعیت cooldown است و موج دانش‌آموزان نیاز به ارسال مجدد ندارد.",
            reply_text=None,
            poll_option_text=None,
            target_msg_id=None,
        )

    # اعتبارسنجی حالت نظرسنجی
    if decision.trigger_type == "poll":
        options = [str(opt) for opt in (active_poll or {}).get("options", [])]
        if not active_poll or not options or not decision.poll_option_text:
            return AttendanceDecision(
                is_attendance_requested=False,
                trigger_type="none",
                confidence=0,
                reason="نظرسنجی معتبر یا گزینه قابل انتخابی یافت نشد.",
                reply_text=None,
                poll_option_text=None,
                target_msg_id=None,
            )

        selected = decision.poll_option_text
        if selected not in options:
            # تطبیق با حذف فاصله‌های اضافی در صورت تفاوت جزئی
            stripped_map = {opt.strip(): opt for opt in options}
            if selected.strip() in stripped_map:
                selected = stripped_map[selected.strip()]
            else:
                return AttendanceDecision(
                    is_attendance_requested=False,
                    trigger_type="none",
                    confidence=0,
                    reason="گزینه انتخاب‌شده توسط مدل دقیقاً با گزینه‌های نظرسنجی مطابقت نداشت.",
                    reply_text=None,
                    poll_option_text=None,
                    target_msg_id=None,
                )

        poll_msg_id = decision.target_msg_id or str(active_poll.get("msg_id", "")) or None
        return decision.model_copy(
            update={
                "reply_text": None,
                "poll_option_text": selected,
                "target_msg_id": poll_msg_id,
            }
        )

    # اعتبارسنجی حالت‌های متنی
    if not decision.reply_text or not decision.reply_text.strip():
        return AttendanceDecision(
            is_attendance_requested=False,
            trigger_type="none",
            confidence=0,
            reason="متن پاسخ تولیدشده خالی بود.",
            reply_text=None,
            poll_option_text=None,
            target_msg_id=None,
        )

    return decision.model_copy(
        update={
            "reply_text": decision.reply_text.strip(),
            "poll_option_text": None,
        }
    )


def analyze_chat_context(
    api_key: str,
    model_name: str,
    chat_name: str,
    messages: list[dict],
    active_poll: dict | None,
    student_info: dict,
    in_cooldown: bool,
) -> dict:
    """
    تحلیل بافتار چت مدرسه (شاد) با استفاده از Gemini و برگرداندن تصمیم ساختاریافته حضورغیاب.

    خروجی یک dict معادل مدل Pydantic `AttendanceDecision` است.
    """
    if not api_key or not api_key.strip():
        return _make_fallback_decision("کلید API گوگل (api_key) مقداردهی نشده است.")

    if not model_name or not model_name.strip():
        return _make_fallback_decision("نام مدل هوش مصنوعی (model_name) مشخص نشده است.")

    has_poll = bool(active_poll and isinstance(active_poll, dict) and active_poll.get("options"))
    if not messages and not has_poll:
        return _make_fallback_decision("هیچ پیام یا نظرسنجی فعالی برای تحلیل وجود ندارد.")

    try:
        proxy_url = os.getenv("GEMINI_PROXY", "").strip()
        http_kwargs: dict[str, Any] = {
            "timeout": 25_000,
            "retry_options": types.HttpRetryOptions(attempts=2),
        }
        if proxy_url:
            http_kwargs["client_args"] = {"proxy": proxy_url}

        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(**http_kwargs),
        )

        user_prompt = _build_user_prompt(
            chat_name=chat_name,
            messages=messages,
            active_poll=active_poll,
            student_info=student_info,
            in_cooldown=in_cooldown,
        )

        config = types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            response_mime_type="application/json",
            response_schema=AttendanceDecision,
        )

        # لیست مدل‌ها به ترتیب اولویت (اگر یکی 503 داد سریع می‌رود سراغ بعدی)
        fallback_models = [
            model_name,
            "gemini-4-hydrogen",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
            "gemini-flash-latest",
        ]
        models_to_try = list(dict.fromkeys([m for m in fallback_models if m]))

        response = None
        last_exc: Optional[Exception] = None
        for m in models_to_try:
            try:
                response = client.models.generate_content(
                    model=m,
                    contents=user_prompt,
                    config=config,
                )
                break
            except Exception as exc:
                last_exc = exc
                logger.warning("مدل '%s' پاسخ نداد (%s). تست مدل بعدی...", m, exc)

        if response is None:
            raise last_exc or RuntimeError("هیچ‌کدام از مدل‌ها پاسخ ندادند.")

        decision: Optional[AttendanceDecision] = None
        parsed_obj = getattr(response, "parsed", None)

        if isinstance(parsed_obj, AttendanceDecision):
            decision = parsed_obj
        elif isinstance(parsed_obj, dict):
            decision = AttendanceDecision.model_validate(parsed_obj)
        elif getattr(response, "text", None):
            decision = AttendanceDecision.model_validate_json(response.text)

        if decision is None:
            raise ValueError("خروجی ساختاریافته معتبری از مدل دریافت نشد.")

        final_decision = _apply_safety_guards(
            decision=decision,
            messages=messages,
            active_poll=active_poll,
            in_cooldown=in_cooldown,
        )
        return final_decision.model_dump()

    except Exception as exc:
        logger.exception("خطا هنگام تحلیل بافتار چت '%s' با مدل '%s'", chat_name, model_name)
        return _make_fallback_decision(f"خطا در تحلیل هوش مصنوعی: {exc}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    # برای تست واقعی، کلید API خود را در متغیر محیطی GEMINI_API_KEY قرار دهید
    API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
    MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")  # یا "gemini-flash-latest" / "gemini-3.5-flash-lite"

    sample_student = {
        "first_name": "امیرحسین",
        "last_name": "رضایی",
        "full_name": "امیرحسین رضایی",
        "default_format": "امیرحسین رضایی - حاضر",
    }

    test_scenarios = [
        {
            "title": "تست ۱: موج دانش‌آموزان بدون پیام متنی معلم (احتمالاً دستور در لایو)",
            "chat_name": "کلاس فیزیک یازدهم تجربی",
            "messages": [
                {"msg_id": "101", "sender": "استاد محمدی", "text": "لینک لایو ارسال شد، وارد شید.", "is_incoming": True},
                {"msg_id": "102", "sender": "علی کریمی", "text": "علی کریمی حاضر ✅", "is_incoming": True},
                {"msg_id": "103", "sender": "محمد حسینی", "text": "محمد حسینی حاضر ✅", "is_incoming": True},
                {"msg_id": "104", "sender": "پارسا امینی", "text": "پارسا امینی حاضر ✅", "is_incoming": True},
            ],
            "active_poll": None,
            "in_cooldown": False,
        },
        {
            "title": "تست ۲: نظرسنجی حضورغیاب همراه با گزینه‌های شوخی و غیبت",
            "chat_name": "گروه ریاضی دهم",
            "messages": [
                {"msg_id": "201", "sender": "دبیر ریاضی", "text": "بچه‌ها سریع نظرسنجی رو بزنید.", "is_incoming": True},
            ],
            "active_poll": {
                "msg_id": "202",
                "question": "حضور و غیاب زنگ اول کلاس ریاضی",
                "options": [
                    "غایب هستم",
                    "حاضر هستم ✋",
                    "بیدارم ولی تو تخت خوابم 😂",
                ],
            },
            "in_cooldown": True,
        },
        {
            "title": "تست ۳: بحث عادی و تک‌پیام بدون دستور (نباید اعلام حضور کند)",
            "chat_name": "گروه ادبیات فارسی",
            "messages": [
                {"msg_id": "301", "sender": "سعید", "text": "راستی دیروز چرا غایب بودی؟", "is_incoming": True},
                {"msg_id": "302", "sender": "مهرداد", "text": "من دیروز حاضر بودم ولی آخر زنگ نتم قطع شد", "is_incoming": True},
            ],
            "active_poll": None,
            "in_cooldown": False,
        },
    ]

    if not API_KEY:
        print("⚠️ متغیر محیطی GEMINI_API_KEY تنظیم نشده است. اجرای نمونه برای نمایش مدیریت خطا:")
        demo_result = analyze_chat_context(
            api_key=API_KEY,
            model_name=MODEL_NAME,
            chat_name=test_scenarios[0]["chat_name"],
            messages=test_scenarios[0]["messages"],
            active_poll=test_scenarios[0]["active_poll"],
            student_info=sample_student,
            in_cooldown=test_scenarios[0]["in_cooldown"],
        )
        print(json.dumps(demo_result, ensure_ascii=False, indent=2))
    else:
        for scenario in test_scenarios:
            print(f"\n{'=' * 60}\n{scenario['title']}")
            result = analyze_chat_context(
                api_key=API_KEY,
                model_name=MODEL_NAME,
                chat_name=scenario["chat_name"],
                messages=scenario["messages"],
                active_poll=scenario["active_poll"],
                student_info=sample_student,
                in_cooldown=scenario["in_cooldown"],
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))