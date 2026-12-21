from dotenv import load_dotenv
load_dotenv()
import argparse
import json
import logging
import os
import socket
import time
import urllib.error
import urllib.request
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

        poll_msg_id = str(active_poll.get("msg_id", "")) or decision.target_msg_id or None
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


DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
OLLAMA_TIMEOUT_SECONDS = 300

# پرامپت فشرده انگلیسی مخصوص Ollama روی CPU (~۲۰۰ توکن به‌جای ~۱۸۰۰ توکن فارسی)
# تمام قوانین اصلی حفظ شده‌اند تا سرعت چند برابر شود و در حافظه Ollama کش (Prompt Cache) شود.

SYSTEM_INSTRUCTION_OLLAMA = (
    "You detect live attendance in Iranian school chats (Persian, Shad). "
    "Return ONLY valid JSON:\n"
    '{"is_attendance_requested":bool,"trigger_type":"none"|"teacher_text"|"student_wave"|"poll",'
    '"confidence":0-100,"reason":"short Persian reason","reply_text":string|null,'
    '"poll_option_text":string|null,"target_msg_id":string|null}\n'
    "Rules:\n"
    "- poll: If `poll` is present and asks about attendance (حضور/غیاب), return true, trigger_type='poll', "
    "poll_option_text=<exact present option from poll.options, never joke/absent>, reply_text=null, target_msg_id=poll.id.\n"
    "- teacher_text: If a recent message clearly asks students to mark attendance "
    "(اعلام حضور / حاضر بزنید / نام بنویسید), return true, trigger_type='teacher_text', "
    "reply_text=student.preferred_format (full name, never first name only, unless asked strictly for number/emoji).\n"
    "- student_wave: If the last 2+ messages from DIFFERENT students say حاضر / اسم+حاضر / حاضر✅ "
    "(even if teacher didn't ask in text, e.g. only sent live link), return true, trigger_type='student_wave', "
    "reply_text=student.preferred_format, target_msg_id=<last msg id>.\n"
    "- false (trigger_type='none', reply_text=null, poll_option_text=null) ONLY for: "
    "one student saying حاضر alone without teacher request, casual talk about past absence "
    "(دیروز غایب بودی / دیروز حاضر بودم), or non-attendance polls."
)

def _normalize_ollama_url(local_url: str) -> str:
    """نرمال‌سازی آدرس سرور Ollama (افزودن http:// در صورت نبود و حذف / انتهایی)."""
    url = (local_url or "").strip() or DEFAULT_OLLAMA_URL
    if "://" not in url:
        url = f"http://{url}"
    return url.rstrip("/")


def _build_compact_ollama_prompt(
    chat_name: str,
    messages: list[dict],
    active_poll: dict | None,
    student_info: dict,
    in_cooldown: bool,
) -> str:
    """ساخت ورودی بسیار فشرده برای Ollama (حداکثر ۶ پیام آخر، بدون فاصله اضافه)."""
    recent = (messages or [])[-6:]
    msgs = [
        {
            "id": str(m.get("msg_id", "")),
            "from": str(m.get("sender", "ناشناس")),
            "txt": str(m.get("text", ""))[:180],
            "in": bool(m.get("is_incoming", True)),
        }
        for m in recent
    ]
    poll = None
    if active_poll and isinstance(active_poll, dict) and active_poll.get("options"):
        poll = {
            "id": str(active_poll.get("msg_id", "")),
            "q": str(active_poll.get("question", "")),
            "options": [str(opt) for opt in active_poll.get("options", [])],
        }
    payload = {
        "chat": chat_name,
        "student": {
            "full_name": (student_info or {}).get("full_name", ""),
            "preferred_format": (student_info or {}).get("preferred_format")
            or (student_info or {}).get("default_reply")
            or (student_info or {}).get("full_name", ""),
        },
        "poll": poll,
        "msgs": msgs,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _describe_ollama_error(exc: Exception, base_url: str, model: str) -> str:
    """تبدیل خطاهای فنی ارتباط با Ollama به پیام شفاف فارسی."""
    if isinstance(exc, urllib.error.HTTPError):
        detail = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw)
                detail = str(parsed.get("error", raw)) if isinstance(parsed, dict) else raw
            except ValueError:
                detail = raw
        except Exception:
            detail = ""
        if exc.code == 404 and "not found" in detail.lower():
            return (
                f"مدل «{model}» روی سرور Ollama نصب نیست. "
                f"ابتدا دستور `ollama pull {model}` را اجرا کنید."
            )
        return f"سرور Ollama ({base_url}) با کد HTTP {exc.code} خطا داد: {detail or exc.reason}"

    if isinstance(exc, urllib.error.URLError):
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            return (
                f"سرور Ollama ({base_url}) در {OLLAMA_TIMEOUT_SECONDS} ثانیه پاسخ نداد. "
                "مدل سنگین است؛ مدل کوچک‌تری انتخاب کنید."
            )
        return (
            f"اتصال به سرور Ollama در آدرس {base_url} برقرار نشد ({exc.reason}). "
            "مطمئن شوید Ollama اجرا شده است."
        )

    if isinstance(exc, (socket.timeout, TimeoutError)):
        return (
            f"سرور Ollama ({base_url}) در {OLLAMA_TIMEOUT_SECONDS} ثانیه پاسخ نداد. "
            "مدل سنگین است؛ مدل کوچک‌تری انتخاب کنید."
        )

    if isinstance(exc, ValueError):
        return f"پاسخ Ollama معتبر یا مطابق ساختار AttendanceDecision نبود: {exc}"

    return f"خطای ناشناخته در ارتباط با Ollama: {exc}"


def _ollama_chat_once(endpoint: str, payload: dict[str, Any]) -> AttendanceDecision:
    """یک درخواست POST به /api/chat و پارس خروجی به AttendanceDecision."""
    request = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=OLLAMA_TIMEOUT_SECONDS) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    # لاگ آمار واقعی سرعت و کش شدن پرامپت
    p_tok = data.get("prompt_eval_count", 0)
    c_tok = data.get("prompt_eval_cached_count", 0)
    e_tok = data.get("eval_count", 0)
    logger.info(
        "آمار Ollama -> ورودی: %s توکن (کش‌شده: %s) | خروجی: %s توکن",
        p_tok, c_tok, e_tok,
    )

    content = ((data.get("message") or {}).get("content") or "").strip()
    if not content:
        raise ValueError("بخش message.content در پاسخ Ollama خالی بود.")
    return AttendanceDecision.model_validate_json(content)


def _analyze_with_ollama(
    local_url: str,
    local_model: str,
    chat_name: str,
    messages: list[dict],
    active_poll: dict | None,
    student_info: dict,
    in_cooldown: bool,
) -> dict:
    """تحلیل بافتار چت با مدل محلی Ollama (بهینه‌شده برای CPU لپ‌تاپ)."""
    model = (local_model or "").strip()
    if not model:
        return _make_fallback_decision("نام مدل محلی (local_model) مشخص نشده است.")

    has_poll = bool(active_poll and isinstance(active_poll, dict) and active_poll.get("options"))
    if not messages and not has_poll:
        return _make_fallback_decision("هیچ پیام یا نظرسنجی فعالی برای تحلیل وجود ندارد.")

    base_url = _normalize_ollama_url(local_url)
    endpoint = f"{base_url}/api/chat"

    if not has_poll and messages and messages[-1].get("is_incoming") is False:
        return _make_fallback_decision("آخرین پیام از سمت خودمان است؛ بررسی مجدد لازم نیست.")
    try:
        user_prompt = _build_compact_ollama_prompt(
            chat_name=chat_name,
            messages=messages,
            active_poll=active_poll,
            student_info=student_info,
            in_cooldown=in_cooldown,
        )

        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_INSTRUCTION_OLLAMA},
                {"role": "user", "content": user_prompt},
            ],
            "stream": False,
            "think": False,
            "format": "json",
            "keep_alive": "30m",
            "options": {"num_ctx": 2048, "num_predict": 180, "temperature": 0.0},
        }

        try:
            decision = _ollama_chat_once(endpoint, payload)
        except urllib.error.HTTPError as http_exc:
            # فقط اگر سرور Ollama قدیمی باشد و کلید think را نشناسد، بدون آن تکرار کن (روی Timeout تکرار نکن!)
            body_text = ""
            try:
                body_text = http_exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            if http_exc.code == 400 and "think" in body_text.lower():
                logger.warning("این نسخه Ollama فیلد think را نمی‌پذیرد؛ تلاش بدون think...")
                payload.pop("think", None)
                decision = _ollama_chat_once(endpoint, payload)
            else:
                raise urllib.error.HTTPError(
                    http_exc.url, http_exc.code, body_text or http_exc.reason, http_exc.headers, None
                ) from http_exc

        final_decision = _apply_safety_guards(
            decision=decision,
            messages=messages,
            active_poll=active_poll,
            in_cooldown=in_cooldown,
        )
        return final_decision.model_dump()

    except Exception as exc:
        reason = _describe_ollama_error(exc, base_url, model)
        logger.error("خطا هنگام تحلیل بافتار چت '%s' با Ollama: %s", chat_name, reason)
        return _make_fallback_decision(f"خطا در تحلیل با Ollama: {reason}")

def analyze_chat_context(
    api_key: str,
    model_name: str,
    chat_name: str,
    messages: list[dict],
    active_poll: dict | None,
    student_info: dict,
    in_cooldown: bool,
    provider: str = "gemini",
    local_url: str = "",
    local_model: str = "",
) -> dict:
    """
    تحلیل بافتار چت مدرسه (شاد) با Gemini یا Ollama محلی و برگرداندن تصمیم ساختاریافته حضورغیاب.

    - provider="gemini" (پیش‌فرض): از google-genai با `api_key` و `model_name` استفاده می‌کند.
    - provider="ollama": فقط از `local_url` و `local_model` استفاده می‌شود و `api_key` لازم نیست.

    خروجی یک dict معادل مدل Pydantic `AttendanceDecision` است.
    """
    provider_name = (provider or "gemini").strip().lower()

    if provider_name == "ollama":
        return _analyze_with_ollama(
            local_url=local_url,
            local_model=local_model,
            chat_name=chat_name,
            messages=messages,
            active_poll=active_poll,
            student_info=student_info,
            in_cooldown=in_cooldown,
        )

    if provider_name != "gemini":
        return _make_fallback_decision(
            f"ارائه‌دهنده ناشناخته «{provider}» است؛ مقادیر مجاز: gemini یا ollama."
        )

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


# برای اجرای تست‌ها روی Ollama محلی این مقدار را True کنید (یا برنامه را با آرگومان --ollama اجرا کنید)
USE_OLLAMA = False


def _parse_cli_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="تست تحلیلگر حضورغیاب شاد (Gemini یا Ollama محلی)")
    parser.add_argument(
        "--ollama",
        action="store_true",
        help="اجرای تست‌ها روی مدل محلی Ollama به‌جای Gemini",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("OLLAMA_MODEL", "gemma4:12b"),
        help="نام مدل Ollama (پیش‌فرض: gemma4:12b یا متغیر OLLAMA_MODEL)",
    )
    parser.add_argument(
        "--url",
        default=os.getenv("OLLAMA_URL", DEFAULT_OLLAMA_URL),
        help="آدرس سرور Ollama (پیش‌فرض: متغیر OLLAMA_URL یا http://localhost:11434)",
    )
    return parser.parse_args()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    args = _parse_cli_args()
    use_ollama = USE_OLLAMA or args.ollama

    # برای تست واقعی، کلید API خود را در متغیر محیطی GEMINI_API_KEY قرار دهید
    API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
    MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")  # یا "gemini-flash-latest" / "gemini-3.5-flash-lite"

    sample_student = {
        "first_name": "امیرحسین",
        "last_name": "رضایی",
        "full_name": "امیرحسین رضایی",
        "preferred_format": "امیرحسین رضایی - حاضر",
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

    def _run(scenario: dict) -> dict:
        common: dict[str, Any] = dict(
            chat_name=scenario["chat_name"],
            messages=scenario["messages"],
            active_poll=scenario["active_poll"],
            student_info=sample_student,
            in_cooldown=scenario["in_cooldown"],
        )
        if use_ollama:
            return analyze_chat_context(
                api_key="",
                model_name="",
                provider="ollama",
                local_url=args.url,
                local_model=args.model,
                **common,
            )
        return analyze_chat_context(api_key=API_KEY, model_name=MODEL_NAME, **common)

    if not use_ollama and not API_KEY:
        print("⚠️ متغیر محیطی GEMINI_API_KEY تنظیم نشده است. اجرای نمونه برای نمایش مدیریت خطا:")
        demo_result = _run(test_scenarios[0])
        print(json.dumps(demo_result, ensure_ascii=False, indent=2))
    else:
        if use_ollama:
            print(f"🖥️ اجرای تست‌ها روی Ollama محلی — مدل: {args.model} — آدرس: {args.url}")
        for scenario in test_scenarios:
            print(f"\n{'=' * 60}\n{scenario['title']}")
            started = time.perf_counter()
            result = _run(scenario)
            elapsed = time.perf_counter() - started
            print(json.dumps(result, ensure_ascii=False, indent=2))
            print(f"⏱️ زمان پاسخ: {elapsed:.1f} ثانیه")
