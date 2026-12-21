import hashlib
import random
import sys
import time
from datetime import datetime
from pathlib import Path

from ai_analyzer import analyze_chat_context
from browser_manager import ShadBrowserManager, _is_today_label
from notifier import Notifier
from settings_manager import SettingsError, get_version, load_settings
from state_manager import StateManager

STOP_FLAG = Path(__file__).parent / "bot_stop.flag"


def _stop_requested() -> bool:
    return STOP_FLAG.exists()


def _smart_sleep(seconds: float) -> bool:
    """صبر به ثانیه با چک کردن لحظه‌ای دستور توقف از UI. True اگر دستور توقف آمد."""
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        if _stop_requested():
            return True
        time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
    return _stop_requested()


def _parse_hhmm(value: str) -> tuple[int, int]:
    parts = value.strip().split(":")
    return int(parts[0]), int(parts[1])


def is_within_active_schedule(cfg: dict) -> bool:
    if cfg["IGNORE_SCHEDULE"]:
        return True
    now = datetime.now()
    if now.weekday() not in cfg["ACTIVE_DAYS"]:
        return False
    sh, sm = _parse_hhmm(cfg["ACTIVE_START_TIME"])
    eh, em = _parse_hhmm(cfg["ACTIVE_END_TIME"])
    now_mins = now.hour * 60 + now.minute
    return (sh * 60 + sm) <= now_mins < (eh * 60 + em)


def _stable_target_id(raw_id: str | None, messages: list[dict], poll: dict | None) -> str:
    if raw_id and str(raw_id).strip():
        return str(raw_id).strip()
    if poll and poll.get("msg_id"):
        return str(poll["msg_id"]).strip()
    if messages:
        last = messages[-1]
        seed = f"{last.get('sender','')}|{last.get('time','')}|{last.get('text','')}"
        return "hash_" + hashlib.md5(seed.encode("utf-8")).hexdigest()[:12]
    return "empty"


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass

    # حذف فلگ توقف قدیمی اگر مانده باشد
    if STOP_FLAG.exists():
        try:
            STOP_FLAG.unlink()
        except OSError:
            pass

    try:
        cfg = load_settings(strict=True)
    except SettingsError as exc:
        print(f"❌ خطای تنظیمات:\n{exc}")
        sys.exit(1)

    print(f"🚀 در حال راه‌اندازی دستیار هوشمند شاد (v{get_version()})...")
    state = StateManager("bot_state.db")
    notifier = Notifier()
    browser = ShadBrowserManager(session_dir="./shad_session", headless=False)

    last_chat_fingerprint: dict[str, str] = {}
    safe_mode_alerted: set[str] = set()

    try:
        browser.start()
        if not browser.is_ready:
            print("❌ مرورگر آماده نشد. خروج.")
            return

        print("✅ اتصال به شاد برقرار شد. مانیتورینگ شروع می‌شود...")
        if cfg["SAFE_MODE"]:
            print("🛡️ توجه: ربات در حالت SAFE_MODE است (فقط آلارم می‌زند و پیامی ارسال نمی‌کند).")

        while not _stop_requested():
            if not is_within_active_schedule(cfg):
                now_str = datetime.now().strftime("%H:%M:%S")
                print(
                    f"💤 [{now_str}] خارج از زمان‌بندی فعال "
                    f"({cfg['ACTIVE_START_TIME']} تا {cfg['ACTIVE_END_TIME']}). بررسی مجدد تا ۳۰ ثانیه..."
                )
                if _smart_sleep(30):
                    break
                continue

            for chat_name in cfg["TARGET_CLASSES"]:
                if _stop_requested():
                    break
                try:
                    now_str = datetime.now().strftime("%H:%M:%S")
                    print(f"\n🔍 [{now_str}] بررسی چت: {chat_name}")

                    if not browser.open_chat(chat_name):
                        print(f"⚠️ چت '{chat_name}' پیدا نشد یا باز نشد.")
                        continue

                    context = browser.get_recent_context(limit=12)
                    messages = context.get("messages", [])
                    active_poll = context.get("active_poll")

                    # فیلتر قطعی: فقط پیام‌ها و نظرسنجی‌های «امروز» بررسی شوند (حضورغیاب دیروز نادیده گرفته شود)
                    all_msgs = context.get("messages", [])
                    if any(m.get("date_label") for m in all_msgs):
                        messages = [m for m in all_msgs if _is_today_label(m.get("date_label", ""))]

                    if active_poll:
                        poll_msg = next(
                            (m for m in all_msgs if str(m.get("msg_id")) == str(active_poll.get("msg_id"))),
                            None,
                        )
                        if poll_msg and poll_msg.get("date_label") and not _is_today_label(poll_msg["date_label"]):
                            active_poll = None

                    if active_poll and active_poll.get("is_voted"):
                        active_poll = None

                    if not messages and not active_poll:
                        if all_msgs:
                            print("   پیام یا نظرسنجی جدیدی مربوط به «امروز» نیست.")
                        else:
                            print("   پیامی در چت یافت نشد.")
                        continue

                    last_msg = messages[-1] if messages else {}
                    last_id = str(last_msg.get("msg_id", ""))
                    last_text = str(last_msg.get("text", ""))[:40]
                    poll_id = str(active_poll["msg_id"]) if active_poll else "none"
                    fingerprint = f"{last_id}|{len(messages)}|{last_text}|{poll_id}"

                    if last_chat_fingerprint.get(chat_name) == fingerprint:
                        print("   تغییر جدیدی از بررسی قبلی رخ نداده است.")
                        continue

                    last_chat_fingerprint[chat_name] = fingerprint

                    if active_poll and state.is_msg_processed(chat_name, str(active_poll["msg_id"])):
                        active_poll = None

                    in_cooldown = state.is_in_cooldown(chat_name, cfg["COOLDOWN_MINUTES"])
                    
                    provider = cfg["AI_PROVIDER"]
                    model_label = cfg.get("LOCAL_LLM_MODEL", "") if provider == "ollama" else cfg.get("GEMINI_MODEL", "")
                    print(f"   🤖 در حال تحلیل پیام‌ها با {provider} ({model_label})...")
                    decision = analyze_chat_context(
                        api_key=cfg.get("GEMINI_API_KEY", ""),
                        model_name=cfg.get("GEMINI_MODEL", ""),
                        chat_name=chat_name,
                        messages=messages,
                        active_poll=active_poll,
                        student_info=cfg["STUDENT_INFO"],
                        in_cooldown=in_cooldown,
                        provider=provider,
                        local_url=cfg.get("LOCAL_LLM_URL", ""),
                        local_model=cfg.get("LOCAL_LLM_MODEL", ""),
                    )

                    is_requested = decision.get("is_attendance_requested", False)
                    confidence = decision.get("confidence", 0)
                    trigger_type = decision.get("trigger_type", "none")
                    reason = decision.get("reason", "")

                    print(f"   📊 نتیجه: requested={is_requested} | type={trigger_type} | conf={confidence}% | دلیل: {reason}")

                    if not is_requested or confidence < 70:
                        continue

                    target_id = _stable_target_id(decision.get("target_msg_id"), messages, active_poll)

                    if state.is_msg_processed(chat_name, target_id):
                        print(f"   ℹ️ مورد {target_id} قبلاً پردازش شده است.")
                        continue

                    safe_key = f"{chat_name}:{target_id}"
                    if cfg["SAFE_MODE"] and safe_key in safe_mode_alerted:
                        continue

                    notifier.send_alert(
                        title=f"اعلام حضور: {chat_name}",
                        message=f"نوع: {trigger_type} | {reason}",
                        urgent=True,
                    )

                    if trigger_type == "poll" and active_poll and decision.get("poll_option_text"):
                        option = decision["poll_option_text"]
                        if cfg["SAFE_MODE"]:
                            print(f"   🛡️ [SAFE_MODE] قصد رأی دادن در نظرسنجی به گزینه «{option}» را داشتم.")
                            safe_mode_alerted.add(safe_key)
                        else:
                            delay = random.uniform(5, 12)
                            print(f"   ⏳ صبر طبیعی {delay:.1f} ثانیه قبل از رأی دادن...")
                            if _smart_sleep(delay):
                                break
                            if browser.vote_poll(active_poll["msg_id"], option):
                                print(f"   ✅ گزینه «{option}» در نظرسنجی ثبت شد.")
                                state.mark_msg_processed(chat_name, str(active_poll["msg_id"]), f"poll:{option}")
                            else:
                                print("   ❌ خطا در ثبت رأی نظرسنجی.")

                    elif trigger_type in ("teacher_text", "student_wave") and decision.get("reply_text"):
                        if in_cooldown:
                            print("   ⏸️ کلاس در Cooldown است؛ پاسخ متنی تکراری ارسال نشد.")
                            continue

                        if not browser.can_send_message():
                            print("   🚫 گروه بسته است (امکان ارسال پیام متنی وجود ندارد)؛ فقط هشدار داده شد.")
                            safe_mode_alerted.add(safe_key)
                            continue

                        reply_text = decision["reply_text"]
                        if cfg["SAFE_MODE"]:
                            print(f"   🛡️ [SAFE_MODE] قصد ارسال پیام «{reply_text}» را داشتم.")
                            safe_mode_alerted.add(safe_key)
                        else:
                            delay = random.uniform(8, 18)
                            print(f"   ⏳ صبر طبیعی {delay:.1f} ثانیه قبل از ارسال پیام...")
                            if _smart_sleep(delay):
                                break
                            if browser.send_text_message(reply_text):
                                print(f"   ✅ پیام «{reply_text}» با موفقیت ارسال شد.")
                                state.mark_msg_processed(chat_name, target_id, f"text:{reply_text}")
                                state.set_cooldown(chat_name)
                            else:
                                print("   ❌ خطا در ارسال پیام متنی.")

                except Exception as exc:
                    print(f"❌ خطا هنگام بررسی چت '{chat_name}': {exc}")

                if _smart_sleep(random.uniform(2, 4)):
                    break

            if _stop_requested():
                break

            wait_sec = random.uniform(cfg["CHECK_INTERVAL_MIN"], cfg["CHECK_INTERVAL_MAX"])
            print(f"\n⏳ استراحت تا چرخه بعدی ({wait_sec:.0f} ثانیه)...")
            if _smart_sleep(wait_sec):
                break

    except KeyboardInterrupt:
        print("\n🛑 برنامه توسط کاربر متوقف شد.")
    finally:
        if STOP_FLAG.exists():
            try:
                STOP_FLAG.unlink()
            except OSError:
                pass
        browser.close()
        print("👋 مرورگر به صورت تمیز بسته شد.")


if __name__ == "__main__":
    main()