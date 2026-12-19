#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
browser_manager.py
==================
کنترل پیام‌رسان شاد وب (https://web.shad.ir) با Playwright (sync API).

قابلیت‌ها:
    * باز کردن مرورگر با پروفایل پایدار (لاگین فقط یک بار لازم است)
    * لیست چت‌ها (عنوان، زمان آخرین پیام، تعداد خوانده‌نشده)
    * باز کردن یک چت/گروه بر اساس نام
    * خواندن پیام‌ها با نوع (متن/عکس/ویس/ویدیو/فایل/نظرسنجی/سایر)، ساعت و برچسب تاریخ
    * خواندن همه‌ی پیام‌های «امروز» و گرفتن آیدی آخرین پیام
    * بررسی اجازه‌ی ارسال و آماده بودن دکمه‌ی ارسال (جلوگیری از ضبط ویس اشتباهی)
    * تایپ پیش‌نویس، کلیک ارسال، ارسال کامل پیام
    * رأی دادن در نظرسنجی و ورود به «کلاس مجازی»

نکته‌ی بسیار مهم: شاد چت‌های قبلی را در DOM نگه می‌دارد؛ بنابراین همه‌ی
سلکتورهای مربوط به پیام‌ها و ارسال، به `div.conv-tab.active` محدود شده‌اند.

نصب:
    pip install playwright
    playwright install chromium

اجرای تست خواندن (هیچ پیامی ارسال نمی‌شود):
    python browser_manager.py            # چت اول لیست
    python browser_manager.py "نام گروه"  # یک چت مشخص
"""

from __future__ import annotations

import functools
import json
import logging
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from playwright.sync_api import (
    BrowserContext,
    Error as PlaywrightError,
    Page,
    Playwright,
    TimeoutError as PlaywrightTimeout,
    sync_playwright,
)

log = logging.getLogger("shad.browser")

# --------------------------------------------------------------------------- #
# ثابت‌ها
# --------------------------------------------------------------------------- #
SHAD_URL = "https://web.shad.ir"
LOGIN_WAIT_SECONDS = 120          # حداکثر زمان انتظار برای لاگین دستی
DEFAULT_TIMEOUT_MS = 15_000       # تایم‌اوت پیش‌فرض عملیات‌ها
TYPING_DELAY_MS = 40              # تاخیر بین کاراکترها هنگام تایپ
MAX_CHATLIST_SCROLLS = 40         # سقف اسکرول لیست چت‌ها هنگام جستجو
SEND_READY_WAIT_SECONDS = 2.5     # مهلت تغییر دکمه از «ضبط» به «ارسال» پس از تایپ
GO_DOWN_SETTLE_SECONDS = 0.8      # صبر بعد از کلیک روی دکمه‌ی پرش به آخر
CLASS_PAGE_TIMEOUT_MS = 10_000    # مهلت باز شدن تب کلاس مجازی
LOAD_ALL_MAX_SCROLLS = 400        # سقف اسکرول list_chats(load_all=True)
DEFAULT_ROLE_KEYWORD = "دانش آموز"

FALLBACK_SENDER_IN = "هم‌گروهی"
SENDER_OUT = "من"

# پیشوند متن برای انواع پیام (تا خط زمانی چت کامل بماند)
TYPE_PREFIX = {
    "text": "",
    "photo": "[عکس] ",
    "voice": "[ویس] ",
    "video": "[ویدیو] ",
    "file": "[فایل] ",
    "poll": "[نظرسنجی] ",
    "other": "[پیام نامشخص] ",
}

# «ایران» ساعت تابستانی ندارد؛ برای تشخیص «امروز» از UTC+03:30 ثابت استفاده می‌شود.
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))


class Sel:
    """سلکتورهای دقیق DOM شاد (دست نزنید مگر اینکه شاد تغییر کند)."""

    # --- لیست چت‌ها ---
    CHATLIST = "ul.chatlist"
    CHAT_ITEM = "ul.chatlist li[rb-chat-item]"
    # توجه: نشانگر `i.rbico-voice-chat` در همه‌ی چت‌ها ثابت is-visible است؛ استفاده نمی‌شود.

    # --- چت فعال (همه چیز زیر این کانتینر) ---
    ACTIVE = "div.conv-tab.active"
    BUBBLE = ".bubble"
    BUBBLES_GROUP = ".bubbles-group"

    # --- نظرسنجی ---
    POLL = "[rb-message-poll]"
    POLL_ELEMENT = ".poll-element"
    POLL_ANSWER = ".poll-answer"
    POLL_ANSWER_TEXT = ".poll-answer-text"
    POLL_CIRCLE = ".circle-hover"

    # --- ارسال ---
    COMPOSER = f'{ACTIVE} div.composer_rich_textarea[contenteditable="true"]'
    SEND_BTN = f"{ACTIVE} button.btn-send"

    # --- کلاس مجازی ---
    CHAT_HEADER = "div.sidebar-header.topbar .chat-info-container > div.chat-info"
    RIGHT_SHOWN = "body.is-right-column-shown"
    CHAT_INFO_PANEL = "#column-right modal-chat-info"
    VCLASS_ROW = f"{CHAT_INFO_PANEL} rb-link-items div.row.row-clickable"
    ROW_TITLE = ".row-title"
    RIGHT_CLOSE = f"{CHAT_INFO_PANEL} .sidebar-header button.btn-icon.sidebar-close-button"

    # --- پاپ‌آپ انتخاب نقش بعد از «کلاس مجازی» ---
    SUPERLINK = "#modal-superlink"
    SUPERLINK_ROWS = f"{SUPERLINK} ul.chatlist.contacts-container li.rp"

    # --- دکمه‌ی پرش به آخرین پیام (فقط وقتی اسکرول پایین نیست نمایان می‌شود) ---
    GO_DOWN = f"{ACTIVE} button.bubbles-go-down"


VCLASS_TITLE_RE = re.compile(r"[کك]لاس\s*مجاز[یي]")
# ردیف‌های پاپ‌آپ نقش که «نقش» نیستند (به‌عنوان fallback و در تطبیق کلیدواژه نادیده گرفته می‌شوند)
VCLASS_SKIP_TITLES = ("افزودن کاربر", "ورود مهمان", "راهنما")


# --------------------------------------------------------------------------- #
# اسکریپت‌های JS (اجرا داخل صفحه برای سرعت و یکپارچگی داده)
# --------------------------------------------------------------------------- #
_JS_LIST_CHATS = r"""
(items) => items.map((li, idx) => {
    if (li.offsetParent === null) return null;            // لیست‌های پنهان (فولدرهای دیگر)
    const t = li.querySelector('span.peer-title');
    const tm = li.querySelector('.message-time > span[format="duration"]')
        || li.querySelector('.message-time');
    const badge = li.querySelector('.dialog-subtitle-badge.unread');
    const num = badge ? badge.querySelector(':scope > span') : null;
    return {
        idx,
        title: (t ? t.textContent : '').replace(/\s+/g, ' ').trim(),
        last_msg_time: (tm ? tm.textContent : '').replace(/\s+/g, ' ').trim(),
        has_unread: !!badge,
        unread_raw: num ? num.textContent.trim() : '',
    };
}).filter(Boolean)
"""

# delta: عدد (پیکسل) برای اسکرول؛ مقدار منفی خیلی بزرگ = رفتن به بالا
# خروجی: 1 = اسکرول جابه‌جا شد، 0 = جابه‌جا نشد (ته/سر لیست)، -1 = المان اسکرول‌پذیر پیدا نشد
_JS_SCROLL_CHATLIST = r"""
(delta) => {
    const ul = Array.from(document.querySelectorAll('ul.chatlist'))
        .find(u => u.offsetParent !== null);
    if (!ul) return -1;
    let el = ul;
    while (el && el !== document.documentElement) {
        const cs = getComputedStyle(el);
        if (/(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 1) {
            const before = el.scrollTop;
            el.scrollTop = before + delta;
            return el.scrollTop !== before ? 1 : 0;
        }
        el = el.parentElement;
    }
    return -1;
}
"""

# اسکرول‌پذیرِ حاوی حباب‌ها را از روی `.bubbles-group` به سمت بالا پیدا می‌کند.
# direction: 'bottom' | 'top'
# خروجی: {height, bubbles} یا null اگر چیزی پیدا نشد.
_JS_SCROLL_MESSAGES = r"""
(root, direction) => {
    const anchor = root.querySelector('.bubbles-group') || root.querySelector('.bubble');
    if (!anchor) return null;
    let el = anchor.parentElement;
    while (el && el !== root.parentElement) {
        const cs = getComputedStyle(el);
        if (/(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 1) {
            el.scrollTop = direction === 'top' ? 0 : el.scrollHeight;
            return { height: el.scrollHeight, bubbles: root.querySelectorAll('.bubble').length };
        }
        el = el.parentElement;
    }
    return null;
}
"""

# برچسب همه‌ی جداکننده‌های تاریخ لودشده در چت فعال
_JS_DATE_LABELS = r"""
(root) => Array.from(root.querySelectorAll('.bubble.service.is-date .service-msg > span'))
    .map(s => (s.textContent || '').replace(/\s+/g, ' ').trim())
    .filter(Boolean)
"""

# آیدی آخرین پیام (پایین‌ترین حبابِ غیرسرویس)
_JS_LATEST_MSG_ID = r"""
(root) => {
    let best = null, bestBottom = -Infinity;
    for (const b of root.querySelectorAll('.bubble:not(.service)')) {
        if (b.closest('.conv-tab') !== root) continue;
        const r = b.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) continue;
        if (r.bottom >= bestBottom) { best = b; bestBottom = r.bottom; }
    }
    if (!best) return '';
    const g = best.closest('.bubbles-group');
    return best.getAttribute('data-msg-id') || (g ? g.getAttribute('data-msg-id') : '') || '';
}
"""

# اجازه‌ی ارسال: کادر تایپ باید وجود داشته باشد و مخفی نشده باشد
_JS_CAN_SEND = r"""
(root) => {
    const composer = root.querySelector('div.composer_rich_textarea[contenteditable="true"]');
    if (!composer) return false;
    const ci = composer.closest('.chat-input');
    if (ci && ci.classList.contains('is-hidden')) return false;
    const bubbles = root.querySelector('.bubbles');
    if (bubbles && bubbles.classList.contains('is-chat-input-hidden')) return false;
    return true;
}
"""

# دکمه فقط وقتی «ارسال» حساب می‌شود که حالت `send` باشد (نه `record` / میکروفون)
_JS_SEND_READY = r"""
(root) => {
    const b = root.querySelector('button.btn-send');
    if (!b) return false;
    if (b.classList.contains('record') || !b.classList.contains('send')) return false;
    const ico = b.querySelector('.rbico-send');
    if (!ico || ico.hasAttribute('hidden')) return false;
    const mic = b.querySelector('.rbico-microphone');
    if (mic && !mic.hasAttribute('hidden')) return false;
    return true;
}
"""

_JS_COMPOSER_EMPTY = r"""
(el) => !((el.innerText || '').trim()) && !el.querySelector('img')
"""

_JS_LIST_ROLE_ROWS = r"""
(items) => items.map((li, idx) => {
    const t = li.querySelector('span.peer-title');
    return { idx, title: (t ? t.textContent : '').replace(/\s+/g, ' ').trim() };
})
"""

# استخراج همه‌ی پیام‌های چت فعال (از قدیمی به جدید) در یک رفت‌وبرگشت.
_JS_READ_MESSAGES = r"""
(root, cfg) => {
    const NAME_SELECTORS = ['.name .peer-title', '.name', '.bubble-title', '.peer-title', '.bubbles-group-name'];
    const EXCLUDE = '.reply, .reply-title, .reply-content, .forward, .quote, .webpage, .pinned-message, [rb-message-poll], .poll-element';
    const SKIP_IN_TEXT = ['time', 'time-inner', 'reactions', 'reactions-block'];
    const TIME_RE = /[0-9۰-۹٠-٩]{1,2}:[0-9۰-۹٠-٩]{2}/;

    const clean = (s) => (s || '').replace(/ /g, ' ').replace(/[ \t]+\n/g, '\n').trim();

    // متن را می‌خواند؛ ایموجی‌های تصویری (img[alt]) را هم نگه می‌دارد
    const textOf = (node) => {
        if (!node) return '';
        let out = '';
        const walk = (n) => {
            for (const c of n.childNodes) {
                if (c.nodeType === 3) { out += c.textContent; continue; }
                if (c.nodeType !== 1) continue;
                const tag = c.tagName;
                if (tag === 'BR') out += '\n';
                else if (tag === 'IMG') out += c.getAttribute('alt') || '';
                else if (tag === 'SCRIPT' || tag === 'STYLE') continue;
                else if (SKIP_IN_TEXT.some(k => c.classList.contains(k))) continue;
                else walk(c);
            }
        };
        walk(node);
        return clean(out);
    };

    const nameFrom = (scope, outsideBubblesOnly) => {
        for (const sel of NAME_SELECTORS) {
            for (const el of scope.querySelectorAll(sel)) {
                if (el.closest(EXCLUDE)) continue;
                if (outsideBubblesOnly && el.closest('.bubble')) continue;
                const t = clean(el.innerText || el.textContent).split('\n')[0].trim();
                if (t) return t.slice(0, 80);
            }
        }
        return '';
    };

    const dateLabelOfGroup = (dg) => {
        if (!dg) return '';
        const s = dg.querySelector(':scope > .bubble.service.is-date .service-msg > span')
            || dg.querySelector('.bubble.service.is-date .service-msg > span');
        return s ? clean(s.textContent) : '';
    };

    const timeOf = (b) => {
        const t = b.querySelector('span[rb-message-time]');
        if (!t) return '';
        const direct = Array.from(t.children).find(c => c.tagName === 'SPAN');
        const m = (direct ? direct.textContent : '').match(TIME_RE) || (t.textContent || '').match(TIME_RE);
        return m ? m[0] : '';
    };

    // کپشن عکس/ویدیو: divهای مستقیم داخل .message (به‌جز خود مدیا و reactions)
    const mediaCaption = (b) => {
        const msg = b.querySelector('.message-wrapper > .message') || b.querySelector('.message');
        if (!msg) return '';
        const parts = [];
        for (const c of msg.children) {
            if (c.tagName !== 'DIV') continue;
            if (c.classList.contains('reactions')) continue;
            if (c.hasAttribute('rb-message-photo') || c.hasAttribute('rb-message-video')) continue;
            if (c.querySelector('.media-container, img.media-photo, video')) continue;
            const t = textOf(c);
            if (t) parts.push(t);
        }
        return parts.join('\n');
    };

    // ترتیب زمانی را از موقعیت عمودی می‌گیریم تا به ترتیب DOM
    // (که ممکن است با column-reverse معکوس باشد) وابسته نباشیم.
    const rows = [];
    Array.from(root.querySelectorAll('.bubble')).forEach((b, domIdx) => {
        if (b.closest('.conv-tab') !== root) return;
        const r = b.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) return;      // رندر نشده
        rows.push({ b, top: r.top, domIdx });
    });
    rows.sort((x, y) => (x.top - y.top) || (x.domIdx - y.domIdx));

    const lastName = new Map();     // آخرین نام دیده‌شده در هر .bubbles-group
    let runningDate = '';           // فقط fallback (جداکننده‌ی تاریخ sticky است و جایش ثابت نیست)
    const out = [];

    for (const { b } of rows) {
        if (b.classList.contains('service')) {
            if (b.classList.contains('is-date')) {
                const s = b.querySelector('.service-msg > span');
                runningDate = s ? clean(s.textContent) : runningDate;
            }
            continue;                                      // پیام‌های سیستمی در خروجی نمی‌آیند
        }

        const group = b.closest('.bubbles-group');
        const isOut = b.classList.contains('is-out');

        const msgId = b.getAttribute('data-msg-id')
            || (group ? group.getAttribute('data-msg-id') : '')
            || '';

        let sender;
        if (isOut) {
            sender = cfg.senderOut;
        } else {
            let n = nameFrom(b, false);
            if (n && group) lastName.set(group, n);
            if (!n && group) n = lastName.get(group) || '';
            if (!n && group) { n = nameFrom(group, true); if (n) lastName.set(group, n); }
            sender = n || cfg.fallbackSender;
        }

        const dateLabel = dateLabelOfGroup(b.closest('.bubbles-date-group')) || runningDate;

        const has = (sel) => !!b.querySelector(sel);
        const textEl = b.querySelector('[rb-message-text] [rb-copyable]')
            || b.querySelector('[rb-message-text]');
        const pollEl = b.matches('[rb-message-poll]') ? b : b.querySelector('[rb-message-poll]');

        // --- تشخیص نوع ---
        let type = 'other';
        if (pollEl || b.classList.contains('poll-bubble')) type = 'poll';
        else if (b.classList.contains('voice')) type = 'voice';
        else if (b.classList.contains('photo') || has('[rb-message-photo]')) type = 'photo';
        else if (b.classList.contains('video') || has('[rb-message-video]') || has('video, .media-video')) type = 'video';
        else if (b.classList.contains('file') || has('[rb-message-file]') || has('[rb-message-audio]')) type = 'file';
        else if (textEl && textOf(textEl)) type = 'text';

        // --- متن / کپشن ---
        let caption = '';
        let poll = null;
        if (type === 'text') {
            caption = textOf(textEl);
        } else if (type === 'photo' || type === 'video') {
            caption = textOf(textEl) || mediaCaption(b);
        } else if (type === 'file' || type === 'voice') {
            caption = textOf(b.querySelector('.document-wrapper .document-message'))
                || textOf(b.querySelector('.document-wrapper .message-text'))
                || textOf(textEl)
                || (type === 'voice' ? textOf(b.querySelector('.transcribe-text')) : '');
        } else if (type === 'poll') {
            const root_ = pollEl || b;
            const pe = root_.querySelector('.poll-element') || root_.closest('.poll-element') || root_;
            const question = textOf(pe.querySelector('.poll-title'));
            const options = Array.from(pe.querySelectorAll('.poll-answer'))
                .map(a => {
                    const t = a.querySelector('.poll-answer-text');
                    return clean(t ? (t.innerText || t.textContent) : '');
                })
                .filter(Boolean);
            poll = {
                question, options,
                is_voted: pe.classList.contains('is-voted'),
                is_closed: pe.classList.contains('is-closed'),
            };
            caption = question;
        } else {
            caption = clean(textOf(b.querySelector('.message')));
        }

        const text = (cfg.prefix[type] + caption).trim();
        out.push({
            msg_id: msgId, sender, text, is_incoming: !isOut,
            msg_type: type, time: timeOf(b), date_label: dateLabel, poll,
        });
    }
    return out.slice(-cfg.limit);
}
"""


# --------------------------------------------------------------------------- #
# ابزارهای کمکی
# --------------------------------------------------------------------------- #
class _NotReady(RuntimeError):
    """مرورگر هنوز start نشده یا بسته شده است."""


def _sleep(lo: float = 0.5, hi: float = 1.5) -> None:
    """تاخیر تصادفی کوتاه برای رفتار طبیعی‌تر."""
    time.sleep(random.uniform(lo, hi))


_PERSIAN_FIX = str.maketrans({"ي": "ی", "ك": "ک", "ۀ": "ه", "ة": "ه"})
_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_INVISIBLES = re.compile("[​‌‍‎‏‪-‮⁦-⁩﻿]")


def _norm(text: str) -> str:
    """نرمال‌سازی متن فارسی برای مقایسه (ی/ک عربی، نیم‌فاصله، فاصله‌های اضافه)."""
    text = (text or "").translate(_PERSIAN_FIX)
    text = _INVISIBLES.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip().casefold()


def _to_int(text: str) -> int:
    """'۱٬۲۳' → 123 ؛ رشته‌ی بدون رقم → 0."""
    digits = re.sub(r"\D", "", (text or "").translate(_DIGITS))
    return int(digits) if digits else 0


def _first_line(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [exc.__class__.__name__])[0]


def _css_str(value: str) -> str:
    """رشته‌ی امن برای قرار گرفتن در سلکتور صفت CSS."""
    return json.dumps(str(value), ensure_ascii=False)


# ---- تاریخ شمسی (برای تشخیص «امروز» از روی برچسب جداکننده‌ی تاریخ) ---- #
_JALALI_MONTHS = {
    _norm(name): i
    for i, name in enumerate(
        ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور",
         "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"],
        start=1,
    )
}
_TODAY_WORDS = {_norm("امروز"), "today"}
_DATE_LABEL_RE = re.compile(r"(\d{1,2})\s+([^\d\s,،:]+)\s+(\d{4})")


def _gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = (355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 + gd + g_d_m[gm - 1])
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm, jd = 1 + days // 31, 1 + days % 31
    else:
        jm, jd = 7 + (days - 186) // 30, 1 + (days - 186) % 30
    return jy, jm, jd


def _today_jalali(now: Optional[datetime] = None) -> tuple[int, int, int]:
    now = now or datetime.now(TEHRAN_TZ)
    return _gregorian_to_jalali(now.year, now.month, now.day)


def _is_today_label(label: str, now: Optional[datetime] = None) -> bool:
    """آیا برچسب جداکننده‌ی تاریخ («امروز» یا «چهارشنبه، 25 آذر 1405») مربوط به امروز است؟"""
    if not label:
        return False
    if _norm(label) in _TODAY_WORDS:
        return True
    m = _DATE_LABEL_RE.search(label.translate(_DIGITS))
    if not m:
        return False
    month = _JALALI_MONTHS.get(_norm(m.group(2)))
    if month is None:
        return False
    return (int(m.group(3)), month, int(m.group(1))) == _today_jalali(now)


def _safe(default_factory: Callable[[], Any] = lambda: None) -> Callable:
    """
    دکوراتور مدیریت خطا: هر استثنای Playwright یا غیرمنتظره لاگ می‌شود و
    به‌جای کرش، مقدار پیش‌فرض برگردانده می‌شود.
    """

    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(self: "ShadBrowserManager", *args: Any, **kwargs: Any) -> Any:
            try:
                return fn(self, *args, **kwargs)
            except _NotReady as exc:
                log.warning("[%s] %s", fn.__name__, exc)
            except PlaywrightTimeout as exc:
                log.warning("[%s] تایم‌اوت: %s", fn.__name__, _first_line(exc))
            except PlaywrightError as exc:
                log.warning("[%s] خطای Playwright: %s", fn.__name__, _first_line(exc))
            except Exception:  # noqa: BLE001 - عمداً همه‌چیز گرفته می‌شود
                log.exception("[%s] خطای پیش‌بینی‌نشده", fn.__name__)
            return default_factory()

        return wrapper

    return decorator


# --------------------------------------------------------------------------- #
# کلاس اصلی
# --------------------------------------------------------------------------- #
class ShadBrowserManager:
    """مدیریت مرورگر و تعامل با شاد وب."""

    def __init__(self, session_dir: str = "./shad_session", headless: bool = False) -> None:
        self.session_dir = str(Path(session_dir).expanduser().resolve())
        self.headless = headless
        self._pw: Optional[Playwright] = None
        self._context: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._class_page: Optional[Page] = None   # تب کلاس مجازی (اگر باز شده باشد)

    # ---- context manager (اختیاری، برای استفاده‌ی تمیزتر) ---- #
    def __enter__(self) -> "ShadBrowserManager":
        self.start()
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()

    # ---- دسترسی‌ها ---- #
    @property
    def is_ready(self) -> bool:
        """آیا مرورگر باز و صفحه‌ی شاد آماده است؟"""
        return self._page is not None and not self._page.is_closed()

    @property
    def page(self) -> Page:
        if not self.is_ready:
            raise _NotReady("مرورگر آماده نیست؛ ابتدا start() را صدا بزنید.")
        return self._page  # type: ignore[return-value]

    @property
    def _active(self):
        """لوکیتور چت فعال؛ همه‌ی کوئری‌های پیام باید از اینجا شروع شوند."""
        return self.page.locator(Sel.ACTIVE)

    # ------------------------------------------------------------------ #
    # start / close
    # ------------------------------------------------------------------ #
    @_safe()
    def start(self) -> None:
        """باز کردن Chromium با پروفایل پایدار و انتظار برای لیست چت‌ها."""
        if self.is_ready:
            log.info("مرورگر از قبل باز است.")
            return

        Path(self.session_dir).mkdir(parents=True, exist_ok=True)
        try:
            self._pw = sync_playwright().start()
            kwargs: dict[str, Any] = dict(
                user_data_dir=self.session_dir,
                channel="chrome",              # کروم نصب‌شده روی سیستم (نه Chromium دانلودی)
                headless=self.headless,
                locale="fa-IR",
                args=["--no-first-run", "--no-default-browser-check"],
            )
            if self.headless:
                kwargs["viewport"] = {"width": 1366, "height": 850}
            else:
                kwargs["no_viewport"] = True
            self._context = self._pw.chromium.launch_persistent_context(**kwargs)
            self._context.set_default_timeout(DEFAULT_TIMEOUT_MS)

            pages = self._context.pages
            self._page = pages[0] if pages else self._context.new_page()
            self._page.goto(SHAD_URL, wait_until="domcontentloaded", timeout=60_000)

            try:
                self._page.wait_for_selector(Sel.CHATLIST, timeout=20_000)
            except PlaywrightTimeout:
                print(
                    f"⚠️  لطفاً یک بار وارد حساب شاد خود شوید "
                    f"(تا {LOGIN_WAIT_SECONDS} ثانیه منتظر می‌مانم)..."
                )
                try:
                    self._page.wait_for_selector(
                        Sel.CHATLIST, timeout=LOGIN_WAIT_SECONDS * 1000
                    )
                except PlaywrightTimeout:
                    print("❌ ورود به حساب انجام نشد؛ مرورگر بسته می‌شود.")
                    self.close()
                    return

            # صبر برای رندر شدن حداقل یک چت (بهترین تلاش)
            try:
                self._page.wait_for_selector(Sel.CHAT_ITEM, timeout=30_000)
            except PlaywrightTimeout:
                log.warning("لیست چت‌ها باز شد ولی هنوز چتی رندر نشده است.")
            log.info("شاد آماده است.")
        except Exception:
            self.close()
            raise

    @_safe()
    def close(self) -> None:
        """بستن مرورگر و آزادسازی منابع (چند بار صدا زدنش بی‌خطر است)."""
        for label, closer in (
            ("context", lambda: self._context and self._context.close()),
            ("playwright", lambda: self._pw and self._pw.stop()),
        ):
            try:
                closer()
            except Exception as exc:  # noqa: BLE001
                log.debug("خطا هنگام بستن %s: %s", label, _first_line(exc))
        self._context = self._pw = self._page = self._class_page = None

    # ------------------------------------------------------------------ #
    # لیست چت‌ها
    # ------------------------------------------------------------------ #
    def _visible_chats(self) -> list[dict[str, Any]]:
        """چت‌های قابل‌مشاهده‌ی لیست فعلی (idx نسبت به همه‌ی li[rb-chat-item])."""
        return self.page.eval_on_selector_all(Sel.CHAT_ITEM, _JS_LIST_CHATS)

    def _scroll_chatlist(self, delta: int) -> int:
        return self.page.evaluate(_JS_SCROLL_CHATLIST, delta)

    @staticmethod
    def _chat_info(c: dict[str, Any]) -> dict[str, Any]:
        return {
            "title": c["title"],
            "last_msg_time": c["last_msg_time"],
            "unread_count": _to_int(c["unread_raw"]),
            "has_unread": bool(c["has_unread"]),
        }

    @_safe(list)
    def list_chats(self, limit: int = 30, load_all: bool = False) -> list[dict[str, Any]]:
        """
        چت‌های لیست را برمی‌گرداند:
        [{"title": str, "last_msg_time": str, "unread_count": int, "has_unread": bool}, ...]
        `unread_count` اگر نشانگر خوانده‌نشده نباشد (یا عددی نداشته باشد) 0 است.

        load_all=False: فقط چت‌های رندرشده‌ی بالای لیست (سریع، حداکثر `limit` تا).
        load_all=True : لیست را تا انتها اسکرول می‌کند، چت‌های دیده‌شده در هر مرحله را بر
                        اساس `title` جمع می‌کند (برای اسکرول مجازی)، در پایان لیست را به
                        بالا برمی‌گرداند و همه را می‌دهد؛ `limit` نادیده گرفته می‌شود.
                        (چت‌های هم‌نام یکی حساب می‌شوند.)
        """
        if not load_all:
            return [self._chat_info(c) for c in self._visible_chats()[: max(1, limit)]]

        seen: dict[str, dict[str, Any]] = {}
        try:
            self._scroll_chatlist(-10**7)
            _sleep(0.3, 0.6)
            stale_rounds = 0
            for _ in range(LOAD_ALL_MAX_SCROLLS):
                before = len(seen)
                for c in self._visible_chats():
                    if c["title"]:
                        seen[c["title"]] = self._chat_info(c)    # آخرین مقدار؛ ترتیب اولین دیدن
                moved = self._scroll_chatlist(500)
                _sleep(0.4, 0.9)                                  # فرصت برای لود چت‌های بیشتر
                if moved == 1 or len(seen) != before:
                    stale_rounds = 0
                else:
                    stale_rounds += 1
                    if stale_rounds >= 2:                         # ته لیست
                        break
            else:
                log.warning("سقف اسکرول لیست چت‌ها (%d) پر شد.", LOAD_ALL_MAX_SCROLLS)
        finally:
            try:                                                  # همیشه به بالا برگرد
                self._scroll_chatlist(-10**7)
            except Exception as exc:  # noqa: BLE001
                log.debug("برگشت به بالای لیست ناموفق: %s", _first_line(exc))
        return list(seen.values())

    @_safe(lambda: False)
    def open_chat(self, chat_name: str) -> bool:
        """
        چت/گروهی را که `span.peer-title` آن برابر یا شامل `chat_name` است باز می‌کند.
        مقایسه نرمال‌شده است (ی/ک عربی، نیم‌فاصله و ...). در هر مرحله‌ی اسکرول،
        تطابق کامل بر تطابق جزئی ارجحیت دارد.
        """
        target = _norm(chat_name)
        if not target:
            log.warning("نام چت خالی است.")
            return False
        page = self.page

        self._scroll_chatlist(-10**7)          # از بالای لیست شروع کن
        _sleep(0.3, 0.6)

        found_idx: Optional[int] = None
        stale_rounds = 0
        for _ in range(MAX_CHATLIST_SCROLLS):
            chats = self._visible_chats()
            exact = next((c for c in chats if _norm(c["title"]) == target), None)
            partial = next((c for c in chats if target in _norm(c["title"])), None)
            hit = exact or partial
            if hit is not None:
                found_idx = hit["idx"]
                break

            moved = self._scroll_chatlist(500)
            _sleep(0.4, 0.9)                   # فرصت برای لود شدن چت‌های بیشتر
            if moved == 1:
                stale_rounds = 0
            else:
                stale_rounds += 1
                if stale_rounds >= 2:          # ته لیست
                    break

        if found_idx is None:
            log.warning("چتی با نام «%s» پیدا نشد.", chat_name)
            return False

        # علامت‌گذاری تب فعلی تا بفهمیم تب جدید جایگزین شده یا نه
        page.evaluate(
            "() => { const a = document.querySelector('div.conv-tab.active'); if (a) a.__shadPrev = true; }"
        )

        item = page.locator(Sel.CHAT_ITEM).nth(found_idx)
        item.scroll_into_view_if_needed()
        _sleep()
        item.click()

        try:
            page.wait_for_function(
                "() => { const a = document.querySelector('div.conv-tab.active');"
                " return !!a && !a.__shadPrev; }",
                timeout=4_000,
            )
        except PlaywrightTimeout:
            # یا همین چت از قبل باز بوده یا تب قبلی دوباره استفاده شده
            log.debug("تب فعال عوض نشد؛ فرض: چت از قبل باز بوده.")

        self._active.first.wait_for(state="visible", timeout=DEFAULT_TIMEOUT_MS)
        try:
            self._active.locator(Sel.BUBBLE).first.wait_for(state="attached", timeout=8_000)
        except PlaywrightTimeout:
            log.info("چت باز شد ولی هنوز حبابی دیده نمی‌شود (چت خالی؟).")

        self._scroll_messages_to_bottom()
        return True

    def _click_go_down(self) -> bool:
        """
        اگر دکمه‌ی پرش به آخر (`button.bubbles-go-down`) نمایان است کلیکش می‌کند و
        کمی صبر می‌کند. خروجی: آیا کلیک شد؟ (هرگز استثنا پرتاب نمی‌کند.)
        """
        try:
            btn = self.page.locator(Sel.GO_DOWN).first
            if not btn.is_visible():
                return False
            btn.click(timeout=3_000)
            time.sleep(GO_DOWN_SETTLE_SECONDS)
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("کلیک روی دکمه‌ی پرش به آخر ناموفق: %s", _first_line(exc))
            return False

    def _jump_to_latest_if_needed(self) -> None:
        """قبل از خواندن پیام‌ها: اگر اسکرول پایین نیست، به جدیدترین پیام‌ها برو."""
        if self._click_go_down():
            self._scroll_messages_to_bottom()

    def _scroll_messages_to_bottom(self, max_rounds: int = 6) -> None:
        """
        کلیک روی دکمه‌ی پرش به آخر (اگر نمایان بود) و سپس اسکرول پیام‌های چت فعال
        تا پایین‌ترین نقطه (تا زمانی که ارتفاع ثابت شود).
        """
        self._click_go_down()
        previous = None
        for _ in range(max_rounds):
            info = self._active.first.evaluate(_JS_SCROLL_MESSAGES, "bottom")
            _sleep(0.4, 0.8)
            height = info["height"] if info else None
            if height is None or height == previous:
                break
            previous = height

    # ------------------------------------------------------------------ #
    # خواندن پیام‌ها
    # ------------------------------------------------------------------ #
    def _read_messages(self, limit: int) -> list[dict[str, Any]]:
        """
        پیام‌های چت فعال (قدیمی ← جدید) با ساختار کامل. هر عنصر:
        msg_id, sender, text, is_incoming, msg_type, time, date_label, poll
        (poll فقط برای نوع "poll" دیکشنری {question, options, is_voted} است، وگرنه None).
        کلید داخلی `_poll_closed` برای انتخاب نظرسنجی فعال استفاده و سپس حذف می‌شود.
        """
        self._active.first.wait_for(state="visible", timeout=DEFAULT_TIMEOUT_MS)
        raw: list[dict[str, Any]] = self._active.first.evaluate(
            _JS_READ_MESSAGES,
            {
                "limit": limit,
                "senderOut": SENDER_OUT,
                "fallbackSender": FALLBACK_SENDER_IN,
                "prefix": TYPE_PREFIX,
            },
        )
        messages: list[dict[str, Any]] = []
        for row in raw:
            poll = row.get("poll")
            messages.append(
                {
                    "msg_id": str(row["msg_id"]),
                    "sender": row["sender"],
                    "text": row["text"],
                    "is_incoming": bool(row["is_incoming"]),
                    "msg_type": row["msg_type"],
                    "time": row["time"],
                    "date_label": row["date_label"],
                    "poll": (
                        {
                            "question": poll["question"],
                            "options": list(poll["options"]),
                            "is_voted": bool(poll["is_voted"]),
                        }
                        if poll
                        else None
                    ),
                    "_poll_closed": bool(poll and poll.get("is_closed")),
                }
            )
        return messages

    @staticmethod
    def _strip_internal(messages: list[dict[str, Any]]) -> None:
        for m in messages:
            m.pop("_poll_closed", None)

    @staticmethod
    def _pick_active_poll(messages: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """آخرین نظرسنجیِ رأی‌داده‌نشده (و باز)؛ وگرنه آخرین نظرسنجی."""
        polls = [m for m in messages if m["poll"]]
        if not polls:
            return None
        open_unvoted = [
            m for m in polls if not m["poll"]["is_voted"] and not m["_poll_closed"]
        ]
        chosen = (open_unvoted or polls)[-1]
        return {"msg_id": chosen["msg_id"], **chosen["poll"]}

    @_safe(lambda: {"messages": [], "active_poll": None})
    def get_recent_context(self, limit: int = 12) -> dict:
        """
        آخرین `limit` پیام چت فعال (از قدیمی به جدید) + نظرسنجی فعال.

        {
            "messages": [{"msg_id", "sender", "text", "is_incoming",
                          "msg_type", "time", "date_label", "poll"}, ...],
            "active_poll": {"msg_id", "question", "options", "is_voted"} | None,
        }

        * msg_type یکی از: text / photo / voice / video / file / poll / other
        * برای رسانه‌ها کپشن (اگر باشد) با پیشوند [عکس] / [ویس] / [ویدیو] / [فایل] در text می‌آید.
        * پیام‌های سیستمی (جداکننده‌ی تاریخ، ورود/خروج اعضا) در خروجی نیستند.
        * نظرسنجی فعال = آخرین نظرسنجیِ رأی‌نداده و باز؛ اگر نبود، آخرین نظرسنجی.
        """
        self._jump_to_latest_if_needed()
        messages = self._read_messages(max(1, int(limit)))
        active_poll = self._pick_active_poll(messages)
        self._strip_internal(messages)
        return {"messages": messages, "active_poll": active_poll}

    @_safe(list)
    def get_today_messages(self, max_scrolls: int = 25) -> list[dict]:
        """
        همه‌ی پیام‌های «امروز» چت فعال (قدیمی ← جدید، با همان ساختار get_recent_context).

        تا زمانی که جداکننده‌ی تاریخِ غیر از امروز لود شود (یا سقف `max_scrolls`
        برسد، یا دیگر پیام قدیمی‌تری لود نشود) به بالا اسکرول می‌کند.
        «امروز» از روی برچسب «امروز» یا تاریخ شمسیِ روز (به وقت تهران) تشخیص داده می‌شود.
        در پایان چت دوباره به پایین اسکرول می‌شود.
        """
        active = self._active.first
        active.wait_for(state="visible", timeout=DEFAULT_TIMEOUT_MS)
        self._jump_to_latest_if_needed()

        previous: Optional[tuple[int, int]] = None
        stable_rounds = 0
        for _ in range(max(0, int(max_scrolls))):
            labels = active.evaluate(_JS_DATE_LABELS)
            if any(not _is_today_label(lbl) for lbl in labels):
                break                                   # به روزهای قبل رسیدیم

            info = active.evaluate(_JS_SCROLL_MESSAGES, "top")
            if info is None:
                break
            _sleep(0.7, 1.3)                            # صبر برای لود پیام‌های قدیمی‌تر
            state = (info["height"], active.locator(Sel.BUBBLE).count())
            stable_rounds = stable_rounds + 1 if state == previous else 0
            previous = state
            if stable_rounds >= 2:                      # دیگر چیزی لود نمی‌شود: ابتدای چت
                break

        messages = self._read_messages(10**9)
        today = [m for m in messages if _is_today_label(m["date_label"])]
        self._strip_internal(today)
        self._scroll_messages_to_bottom()
        return today

    @_safe(lambda: "")
    def get_latest_msg_id(self) -> str:
        """آیدی آخرین پیام چت فعال (رشته‌ی خالی اگر چتی/پیامی نبود)."""
        return str(self._active.first.evaluate(_JS_LATEST_MSG_ID) or "")

    # ------------------------------------------------------------------ #
    # ارسال پیام
    # ------------------------------------------------------------------ #
    @_safe(lambda: False)
    def can_send_message(self) -> bool:
        """
        آیا در چت فعال اجازه‌ی ارسال هست؟ False برای گروه بسته/فقط‌خواندنی
        (`.chat-input.is-hidden` یا `.bubbles.is-chat-input-hidden`).
        """
        self._active.first.wait_for(state="attached", timeout=DEFAULT_TIMEOUT_MS)
        return bool(self._active.first.evaluate(_JS_CAN_SEND))

    @_safe(lambda: False)
    def is_send_button_ready(self) -> bool:
        """
        True فقط وقتی دکمه در حالت «ارسال متن» است (`.send` + آیکون `rbico-send` نمایان).
        در حالت `record` (میکروفون) False است تا کلیک اشتباهی ویس ضبط نکند.
        """
        return bool(self._active.first.evaluate(_JS_SEND_READY))

    def _composer_is_empty(self, composer) -> bool:
        return bool(composer.evaluate(_JS_COMPOSER_EMPTY))

    def _clear_composer(self, composer) -> bool:
        """پیش‌نویس را کامل پاک می‌کند و از خالی شدن مطمئن می‌شود."""
        for _ in range(3):
            if self._composer_is_empty(composer):
                return True
            composer.click()
            self.page.keyboard.press("ControlOrMeta+A")
            self.page.keyboard.press("Backspace")
            _sleep(0.2, 0.5)
        if self._composer_is_empty(composer):
            return True
        # آخرین راه: پاک کردن مستقیم DOM + اطلاع به Angular
        composer.evaluate(
            "el => { el.innerHTML = ''; el.dispatchEvent(new Event('input', {bubbles: true})); }"
        )
        _sleep(0.2, 0.5)
        return self._composer_is_empty(composer)

    @_safe(lambda: False)
    def type_draft(self, text: str) -> bool:
        """
        فقط تایپ (بدون ارسال): اجازه‌ی ارسال را چک می‌کند، هر پیش‌نویس قبلی را
        کاملاً پاک می‌کند و متن جدید را با تاخیر انسانی تایپ می‌کند.
        (مستقیم fill نمی‌شود تا Angular تغییر را تشخیص دهد.)

        نکته‌ی مهم: Playwright برای کاراکترهای غیرلاتین (فارسی) رویداد `keyup` نمی‌فرستد
        و فقط `Space` keyup دارد؛ پس Angular (`rb-composer`) متن را تا آخرین فاصله
        همگام می‌کند و کلمه‌ی آخر در `draftMessage` نمی‌ماند. به همین دلیل بعد از تایپ،
        `Space` + `Backspace` و رویدادهای `input` / `change` / `keyup` به‌صورت اجباری فرستاده
        می‌شود و سپس متن کادر با متن مورد انتظار مقایسه می‌شود؛ در صورت عدم تطابق
        پیش‌نویس پاک می‌شود و False برمی‌گردد (تا متن ناقص ارسال نشود).
        """
        text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not text:
            log.warning("متن پیام خالی است.")
            return False
        if not self.can_send_message():
            log.warning("در این چت اجازه‌ی ارسال پیام وجود ندارد.")
            return False

        page = self.page
        composer = page.locator(Sel.COMPOSER).first
        composer.wait_for(state="visible", timeout=DEFAULT_TIMEOUT_MS)

        _sleep()
        composer.click()
        if not self._clear_composer(composer):
            log.warning("پاک کردن پیش‌نویس قبلی ممکن نشد؛ تایپ لغو شد.")
            return False

        lines = text.split("\n")
        for i, line in enumerate(lines):
            if line:
                composer.press_sequentially(line, delay=TYPING_DELAY_MS)
            if i < len(lines) - 1:
                page.keyboard.press("Shift+Enter")     # خط جدید بدون ارسال

        # ---- همگام‌سازی اجباری کلمه‌ی آخر با Angular ----
        # (۱) Space + Backspace: keyup واقعی می‌فرستد، بدون تغییر نهایی در متن
        page.keyboard.press("Space")
        time.sleep(0.05)
        page.keyboard.press("Backspace")
        # (۲) رویدادهای DOM به‌صورت صریح، برای اطمینان
        composer.evaluate(
            """el => {
                for (const t of ['input', 'change']) el.dispatchEvent(new Event(t, {bubbles: true}));
                el.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: 'Backspace', code: 'Backspace'}));
            }"""
        )
        time.sleep(0.3)

        # ---- تطبیق متن کادر با متن مورد انتظار (ایموجی تصویری با alt شمرده می‌شود) ----
        actual: str = composer.evaluate(
            """el => {
                let out = '';
                const walk = n => {
                    for (const c of n.childNodes) {
                        if (c.nodeType === 3) { out += c.textContent; continue; }
                        if (c.nodeType !== 1) continue;
                        if (c.tagName === 'BR') out += '\\n';
                        else if (c.tagName === 'IMG') out += c.getAttribute('alt') || '';
                        else {
                            if (/^(DIV|P)$/.test(c.tagName) && out && !out.endsWith('\\n')) out += '\\n';
                            walk(c);
                        }
                    }
                };
                walk(el);
                return out;
            }"""
        )

        def squash(s: str) -> str:
            return re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip()

        if squash(actual) != squash(text):
            log.warning(
                "متن کادر با متن مورد انتظار نمی‌خواند (انتظار %d کاراکتر، موجود %d)؛ پیش‌نویس پاک شد.",
                len(squash(text)), len(squash(actual)),
            )
            self._clear_composer(composer)
            return False
        return True

    @_safe(lambda: False)
    def click_send(self) -> bool:
        """
        کلیک روی دکمه‌ی ارسال، فقط اگر در حالت ارسال متن باشد؛ وگرنه False و هیچ کلیکی
        انجام نمی‌شود (جلوگیری از ضبط ویس). خروجی True یعنی ارسال تأیید شد
        (خالی شدن کادر یا اضافه شدن حباب خروجی).
        """
        deadline = time.monotonic() + SEND_READY_WAIT_SECONDS
        while not self.is_send_button_ready():
            if time.monotonic() >= deadline:
                log.warning("دکمه‌ی ارسال در حالت «ارسال» نیست (حالت ضبط ویس یا کادر خالی)؛ کلیک نشد.")
                return False
            time.sleep(0.2)

        page = self.page
        composer = page.locator(Sel.COMPOSER).first
        out_bubbles = self._active.locator(f"{Sel.BUBBLE}.is-out")
        out_before = out_bubbles.count()

        page.locator(Sel.SEND_BTN).first.click()

        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if self._composer_is_empty(composer) or out_bubbles.count() > out_before:
                return True
            time.sleep(0.3)
        log.warning("ارسال پیام تأیید نشد (کادر هنوز پر است).")
        return False

    @_safe(lambda: False)
    def send_text_message(self, text: str) -> bool:
        """تایپ (type_draft) + کلیک ارسال (click_send). اگر ارسال نشد، پیش‌نویس پاک می‌شود."""
        if not self.type_draft(text):
            return False
        time.sleep(0.5)
        if self.click_send():
            return True
        try:                                            # پیش‌نویس باقی‌مانده نباید بعداً ارسال شود
            self._clear_composer(self.page.locator(Sel.COMPOSER).first)
        except Exception as exc:  # noqa: BLE001
            log.debug("پاک‌سازی پیش‌نویس ناموفق: %s", _first_line(exc))
        return False

    # ------------------------------------------------------------------ #
    # رأی دادن
    # ------------------------------------------------------------------ #
    @_safe(lambda: False)
    def vote_poll(self, msg_id: str, option_text: str) -> bool:
        """
        رأی دادن به گزینه‌ی `option_text` در نظرسنجی پیام `msg_id`.
        اگر قبلاً رأی داده شده باشد False برمی‌گردد.
        True فقط وقتی برمی‌گردد که کلاس `is-voted` بعد از کلیک ظاهر شود
        (نظرسنجی‌های چندگزینه‌ای که دکمه‌ی «ثبت» دارند False می‌دهند).
        """
        wanted_raw = (option_text or "").strip()
        wanted_norm = _norm(wanted_raw)
        if not wanted_raw:
            log.warning("متن گزینه خالی است.")
            return False

        quoted = _css_str(msg_id)
        bubble = self._active.locator(f"{Sel.BUBBLE}[data-msg-id={quoted}]")
        if bubble.count() == 0:
            # آیدی ممکن است روی .bubbles-group بوده باشد
            bubble = self._active.locator(
                f"{Sel.BUBBLES_GROUP}[data-msg-id={quoted}] {Sel.BUBBLE}"
            ).filter(has=self.page.locator(Sel.POLL))
        if bubble.count() == 0:
            log.warning("حباب با msg_id=%s در چت فعال پیدا نشد.", msg_id)
            return False
        bubble = bubble.first

        poll_el = bubble.locator(Sel.POLL_ELEMENT).first
        if poll_el.count() == 0:
            log.warning("نظرسنجی داخل پیام %s پیدا نشد.", msg_id)
            return False

        def voted() -> bool:
            return bool(poll_el.evaluate("e => e.classList.contains('is-voted')"))

        if voted():
            log.info("در نظرسنجی %s قبلاً رأی داده شده است.", msg_id)
            return False
        if poll_el.evaluate("e => e.classList.contains('is-closed')"):
            log.info("نظرسنجی %s بسته شده است.", msg_id)
            return False

        answers = poll_el.locator(Sel.POLL_ANSWER)
        target = None
        for i in range(answers.count()):
            answer = answers.nth(i)
            label = (answer.locator(Sel.POLL_ANSWER_TEXT).first.inner_text() or "").strip()
            if label == wanted_raw or _norm(label) == wanted_norm:
                target = answer
                break
        if target is None:
            log.warning("گزینه‌ی «%s» در نظرسنجی %s پیدا نشد.", wanted_raw, msg_id)
            return False

        target.scroll_into_view_if_needed()
        _sleep()
        try:
            target.click(timeout=5_000)
        except PlaywrightError:
            target.locator(Sel.POLL_CIRCLE).first.click(timeout=5_000)

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if voted():
                return True
            time.sleep(0.3)
        log.warning("کلیک انجام شد ولی ثبت رأی تأیید نشد (نظرسنجی چندگزینه‌ای؟).")
        return False

    # ------------------------------------------------------------------ #
    # کلاس مجازی
    # ------------------------------------------------------------------ #
    def _right_panel_open(self) -> bool:
        return self.page.locator(Sel.RIGHT_SHOWN).count() > 0

    def _close_right_panel(self) -> None:
        """بستن پنل اطلاعات گروه (بهترین تلاش؛ هرگز استثنا پرتاب نمی‌کند)."""
        try:
            if not self._right_panel_open():
                return
            btn = self.page.locator(Sel.RIGHT_CLOSE).first
            if btn.count() and btn.is_visible():
                btn.click(timeout=3_000)
                self.page.wait_for_selector(
                    "body:not(.is-right-column-shown)", state="attached", timeout=4_000
                )
        except Exception as exc:  # noqa: BLE001
            log.debug("بستن پنل اطلاعات ناموفق: %s", _first_line(exc))

    @property
    def class_page(self) -> Optional[Page]:
        """تب کلاس مجازی که آخرین‌بار توسط enter_virtual_class باز شد (یا None)."""
        p = self._class_page
        return p if p is not None and not p.is_closed() else None

    @staticmethod
    def _pick_role_row(rows: list[dict[str, Any]], role_keyword: str) -> Optional[dict[str, Any]]:
        """
        ردیفی که عنوانش شامل `role_keyword` است (نرمال‌شده)؛ وگرنه اولین ردیفی که
        «افزودن کاربر» / «ورود مهمان» / «راهنما» نیست. این سه ردیف در تطبیق کلیدواژه هم
        نادیده گرفته می‌شوند (مثلاً «ورود مهمان (دانش آموز)» انتخاب نشود).
        """
        skip = [_norm(s) for s in VCLASS_SKIP_TITLES]
        candidates = [
            r for r in rows
            if r["title"] and not any(s in _norm(r["title"]) for s in skip)
        ]
        want = _norm(role_keyword)
        if want:
            for r in candidates:
                if want in _norm(r["title"]):
                    return r
            log.warning("ردیفی با «%s» پیدا نشد؛ اولین نقش ممکن انتخاب می‌شود.", role_keyword)
        return candidates[0] if candidates else None

    def _cleanup_after_class(self) -> None:
        """بستن پاپ‌آپ نقش (اگر هنوز باز است) و پنل اطلاعات گروه؛ هرگز استثنا پرتاب نمی‌کند."""
        try:
            modal = self.page.locator(Sel.SUPERLINK).first
            if modal.is_visible():
                self.page.keyboard.press("Escape")
                modal.wait_for(state="hidden", timeout=3_000)
        except Exception as exc:  # noqa: BLE001
            log.debug("بستن پاپ‌آپ نقش ناموفق: %s", _first_line(exc))
        self._close_right_panel()

    def _click_role_row(self, idx: int) -> bool:
        """
        کلیک روی ردیف نقش با نگه داشتن `self._page` روی تب اصلی شاد.
        True اگر تب کلاس باز شد، یا (در صورت نبودن تب جدید) پاپ‌آپ بسته شد.
        """
        context = self._context
        if context is None:
            raise _NotReady("مرورگر آماده نیست؛ ابتدا start() را صدا بزنید.")
        main_page = self.page
        row = main_page.locator(Sel.SUPERLINK_ROWS).nth(idx)
        before = list(context.pages)

        new_page: Optional[Page] = None
        _sleep()
        try:
            with context.expect_page(timeout=CLASS_PAGE_TIMEOUT_MS) as info:
                row.click()
            new_page = info.value
        except PlaywrightTimeout:
            log.info("تب جدیدی اعلام نشد؛ بررسی می‌کنم کلاس باز شده یا نه.")
            created = [p for p in context.pages if p not in before]
            new_page = created[0] if created else None

        self._page = main_page                      # تب اصلی شاد هرگز عوض نمی‌شود
        if new_page is not None:
            self._class_page = new_page
            try:
                new_page.wait_for_load_state("domcontentloaded", timeout=15_000)
            except PlaywrightError as exc:
                log.debug("لود تب کلاس کامل نشد: %s", _first_line(exc))
            log.info("تب کلاس مجازی باز شد: %s", new_page.url)
            return True

        try:                                        # شاید کلاس بدون تب جدید باز شده و پاپ‌آپ بسته شده
            main_page.locator(Sel.SUPERLINK).first.wait_for(state="hidden", timeout=3_000)
            log.info("پاپ‌آپ نقش بسته شد ولی تب جدیدی ثبت نشد.")
            return True
        except PlaywrightTimeout:
            log.warning("کلیک روی نقش انجام شد ولی باز شدن کلاس تأیید نشد.")
            return False

    @_safe(lambda: False)
    def enter_virtual_class(self, role_keyword: str = DEFAULT_ROLE_KEYWORD) -> bool:
        """
        کلیک روی هدر چت فعال ← پنل اطلاعات گروه ← «کلاس مجازی» ← پاپ‌آپ نقش
        (`#modal-superlink`) ← کلیک روی ردیفی که عنوانش شامل `role_keyword` است.

        تب کلاس در یک تب جدید باز می‌شود و در `self.class_page` در دسترس است؛
        `self._page` همیشه روی تب web.shad.ir می‌ماند. اگر «کلاس مجازی» نبود یا نقش
        پیدا نشد، پاپ‌آپ/پنل بسته می‌شود و False برمی‌گردد.
        """
        page = self.page
        entered = False
        try:
            if self._right_panel_open():               # پنل قبلی (احتمالاً چت دیگر) را ببند
                self._close_right_panel()
                _sleep(0.4, 0.8)

            header = self._active.locator(Sel.CHAT_HEADER)
            if header.count() == 0:                     # هدر خارج از conv-tab باشد
                header = page.locator(f"{Sel.CHAT_HEADER}:visible")
            header = header.first
            header.wait_for(state="visible", timeout=DEFAULT_TIMEOUT_MS)
            _sleep()
            header.click()

            page.wait_for_selector(Sel.RIGHT_SHOWN, state="attached", timeout=8_000)
            page.locator(Sel.CHAT_INFO_PANEL).first.wait_for(state="visible", timeout=8_000)

            row = page.locator(Sel.VCLASS_ROW).filter(
                has=page.locator(Sel.ROW_TITLE, has_text=VCLASS_TITLE_RE)
            )
            try:
                row.first.wait_for(state="visible", timeout=4_000)
            except PlaywrightTimeout:
                log.info("گزینه‌ی «کلاس مجازی» در این چت وجود ندارد.")
                return False

            _sleep()
            row.first.click()

            page.locator(Sel.SUPERLINK).first.wait_for(state="visible", timeout=8_000)
            page.locator(Sel.SUPERLINK_ROWS).first.wait_for(state="visible", timeout=5_000)
            rows = page.eval_on_selector_all(Sel.SUPERLINK_ROWS, _JS_LIST_ROLE_ROWS)
            pick = self._pick_role_row(rows, role_keyword)
            if pick is None:
                log.warning("هیچ ردیف نقشی در پاپ‌آپ پیدا نشد: %s", [r["title"] for r in rows])
                return False
            log.info("انتخاب نقش: «%s»", pick["title"])

            entered = self._click_role_row(pick["idx"])
            return entered
        finally:
            self._cleanup_after_class()


# --------------------------------------------------------------------------- #
# تست دستی خواندن (بدون ارسال هیچ پیامی)
# --------------------------------------------------------------------------- #
def _demo(chat_name: Optional[str] = None) -> int:
    mgr = ShadBrowserManager()
    try:
        mgr.start()
        if not mgr.is_ready:
            print("❌ مرورگر آماده نشد.")
            return 1

        chats = mgr.list_chats(limit=8)
        if not chats:
            print("❌ هیچ چتی در لیست پیدا نشد.")
            return 1
        print("📋 چت‌های بالای لیست:")
        for c in chats:
            print(f"  - {c['title']}  | {c['last_msg_time']}  | خوانده‌نشده: {c['unread_count']}")

        chat_name = chat_name or chats[0]["title"]
        print(f"\n📂 باز کردن چت: {chat_name}")
        if not mgr.open_chat(chat_name):
            print("❌ باز کردن چت ناموفق بود.")
            return 1

        print(f"✍️  اجازه‌ی ارسال: {mgr.can_send_message()} | "
              f"دکمه در حالت ارسال: {mgr.is_send_button_ready()} | "
              f"آخرین msg_id: {mgr.get_latest_msg_id()!r}")

        ctx = mgr.get_recent_context(limit=12)
        print(f"\n💬 {len(ctx['messages'])} پیام آخر (قدیمی ← جدید):")
        for m in ctx["messages"]:
            arrow = "←" if m["is_incoming"] else "→"
            text = m["text"].replace("\n", " ⏎ ")
            print(f"  [{m['msg_id']}] {m['date_label']} {m['time']} {arrow} "
                  f"{m['sender']} ({m['msg_type']}): {text}")

        print("\n📊 نظرسنجی فعال:")
        print(json.dumps(ctx["active_poll"], ensure_ascii=False, indent=2))

        today = mgr.get_today_messages()
        print(f"\n📅 تعداد پیام‌های امروز: {len(today)}")
        print("\n✅ پایان تست (هیچ پیامی ارسال نشد).")
        return 0
    except KeyboardInterrupt:
        print("\nلغو شد.")
        return 130
    finally:
        mgr.close()


if __name__ == "__main__":
    try:  # نمایش درست فارسی در ترمینال ویندوز
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001
        pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sys.exit(_demo(sys.argv[1] if len(sys.argv) > 1 else None))