"""notifier.py — ماژول اعلان و هشدار برای ویندوز

قابلیت‌ها:
    - ثبت پیام با تاریخ/ساعت در فایل لاگ (attendance_log.txt)
    - نمایش نوتیفیکیشن دسکتاپ با plyer (با مدیریت خطا)
    - پخش آلارم صوتی با winsound.Beep در ترد جداگانه
    - ارسال هشدار تلگرام (اختیاری) با urllib.request بدون پکیج اضافه
"""

import sys
import datetime
import threading
import urllib.request
import urllib.parse
from pathlib import Path

# --- کتابخانه‌های اختیاری با محافظت در برابر خطا ---

try:
    from plyer import notification as _plyer_notification
    _PLYER_AVAILABLE = True
except Exception:
    _plyer_notification = None
    _PLYER_AVAILABLE = False

try:
    import winsound
    _WINSOUND_AVAILABLE = True
except ImportError:
    winsound = None
    _WINSOUND_AVAILABLE = False


LOG_FILE = "attendance_log.txt"


class Notifier:
    """کلاس اصلی اعلان‌ها."""

    def __init__(self, log_path: str = LOG_FILE) -> None:
        self.log_path = Path(log_path)

    # ---------- متدهای داخلی ----------

    def _log(self, title: str, message: str, urgent: bool) -> None:
        """ثبت پیام با تاریخ و ساعت دقیق در فایل لاگ."""
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        level = "URGENT" if urgent else "INFO"
        line = f"[{timestamp}] [{level}] {title}: {message}\n"
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError as e:
            print(f"[Notifier] خطا در نوشتن لاگ: {e}", file=sys.stderr)

    def _show_desktop_notification(self, title: str, message: str) -> None:
        """نمایش نوتیفیکیشن دسکتاپ با plyer (بی‌صدا در صورت خطا)."""
        if not _PLYER_AVAILABLE:
            print(
                "[Notifier] plyer نصب نیست؛ نوتیفیکیشن نمایش داده نشد.",
                file=sys.stderr,
            )
            return
        try:
            _plyer_notification.notify(
                title=title,
                message=message,
                app_name="Attendance Notifier",
                timeout=10,
            )
        except Exception as e:
            print(
                f"[Notifier] خطا در نمایش نوتیفیکیشن: {e}",
                file=sys.stderr,
            )

    def _play_alarm(self) -> None:
        """پخش صدای آلارم در یک ترد جداگانه (بدون بلاک کردن برنامه)."""
        if not _WINSOUND_AVAILABLE:
            print(
                "[Notifier] winsound در دسترس نیست (این قابلیت فقط روی ویندوز کار می‌کند).",
                file=sys.stderr,
            )
            return

        def _beep_sequence() -> None:
            try:
                wav_file = Path("alarm.wav")
                if wav_file.exists():
                    winsound.PlaySound(str(wav_file), winsound.SND_FILENAME)
                else:
                    winsound.Beep(1000, 300)
                    winsound.Beep(1500, 300)
                    winsound.Beep(1000, 600)
            except Exception as e:
                print(f"[Notifier] خطا در پخش صدا: {e}", file=sys.stderr)

        t = threading.Thread(target=_beep_sequence, daemon=True)
        t.start()

    # ---------- متدهای عمومی ----------

    def send_alert(self, title: str, message: str, urgent: bool = True) -> None:
        """
        ارسال هشدار کامل:
            1) ثبت در فایل لاگ
            2) نمایش نوتیفیکیشن دسکتاپ
            3) در صورت urgent=True، پخش آلارم صوتی در ترد جداگانه
        """
        self._log(title, message, urgent)
        self._show_desktop_notification(title, message)
        if urgent:
            self._play_alarm()

    @staticmethod
    def send_telegram_alert(bot_token: str, chat_id: str, text: str) -> bool:
        """
        ارسال پیام به تلگرام (اختیاری) با urllib.request.
        خروجی: True در صورت موفقیت، False در غیر این صورت.
        """
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        payload = urllib.parse.urlencode(
            {"chat_id": chat_id, "text": text}
        ).encode("utf-8")
        try:
            with urllib.request.urlopen(url, data=payload, timeout=10) as resp:
                return resp.status == 200
        except Exception as e:
            print(f"[Notifier] خطا در ارسال تلگرام: {e}", file=sys.stderr)
            return False


# ---------- تست سریع ----------

if __name__ == "__main__":
    print("در حال اجرای تست ماژول Notifier...")

    notifier = Notifier()

    notifier.send_alert(
        title="تست اعلان",
        message="این یک پیام تستی برای بررسی نوتیفیکیشن و آلارم است.",
        urgent=True,
    )

    # اگر خواستید تلگرام را هم تست کنید، این خطوط را از کامنت خارج کنید:
    # ok = Notifier.send_telegram_alert(
    #     bot_token="YOUR_BOT_TOKEN",
    #     chat_id="YOUR_CHAT_ID",
    #     text="تست هشدار از Notifier",
    # )
    # print("ارسال تلگرام:", "موفق" if ok else "ناموفق")

    print("تست انجام شد.")
    print("فایل لاگ:", Path(LOG_FILE).resolve())