# -*- coding: utf-8 -*-
"""
telegram_bot.py — ربات مدیریتی تلگرام برای پنل X4G
══════════════════════════════════════════════════════════════════════════════
این ماژول یک ربات تلگرام کامل (به‌صورت Webhook) اضافه می‌کند که با آن می‌شود
بدون نیاز به مرورگر، پنل را مستقیماً از تلگرام مدیریت کرد:

  • ➕ ساخت کانفیگ جدید (لیبل + حجم + مدت اعتبار)
  • 🟢/🔴 فعال یا غیرفعال کردن آنی هر کانفیگ (قطع/وصل)
  • 📋 لیست کامل کانفیگ‌ها با جزئیات هرکدام و متن لینک قابل کپی
  • 🌐 مشاهده اتصالات آنلاین (IP های متصل، حجم مصرفی هر کدام)
  • 🔄 ریست مصرف ترافیک یک کانفیگ
  • 🧾 گرفتن QR Code هر کانفیگ
  • 🗑 حذف کانفیگ (با تاییدیه)
  • 📊 آمار کلی سرور (ترافیک، تعداد اتصالات، آپ‌تایم و ...)
  • 📁 دریافت فایل بکاپ کامل پنل (JSON)
  • 🔎 جستجوی کانفیگ بر اساس لیبل

معماری: به‌جای فراخوانی HTTP به خودِ پنل (که نیاز به مدیریت کوکی/سشن دارد)،
این ماژول مستقیماً همان توابعِ داخلیِ main.py را صدا می‌زند (با یک Request جعلی
برای اندپوینت‌هایی که body دارند). این یعنی هیچ منطقی تکراری نوشته نشده و
همیشه هم‌راستا با چیزی است که در پنل وب هم اتفاق می‌افتد. چون از Webhook
استفاده شده (نه polling)، هم روی Vercel (serverless) و هم روی Railway
(سرور دائمی) کار می‌کند — یک پردازش جدا لازم نیست.

متغیرهای محیطی لازم:
  TELEGRAM_BOT_TOKEN      توکن ربات (از @BotFather)
  TELEGRAM_ADMIN_IDS      آیدی عددی تلگرام مدیر/مدیران، با کاما جدا شود
                          مثال: "111111111,222222222"
  TELEGRAM_WEBHOOK_SECRET (اختیاری) یک رشته دلخواه برای امن‌تر شدن مسیر webhook
                          اگر ست نشود به‌صورت خودکار از SECRET_KEY ساخته می‌شود.
"""
import os
import io
import html
import hashlib
import logging
from typing import Optional

import httpx

logger = logging.getLogger("X4G.telegram")

TELEGRAM_BOT_TOKEN_ENV = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()

_raw_admins_env = os.environ.get("TELEGRAM_ADMIN_IDS", "")
TELEGRAM_ADMIN_IDS_ENV = {
    int(x.strip()) for x in _raw_admins_env.split(",") if x.strip().isdigit()
}

TELEGRAM_WEBHOOK_SECRET = (
    os.environ.get("TELEGRAM_WEBHOOK_SECRET", "").strip()
    or hashlib.sha256(
        (os.environ.get("SECRET_KEY", "x4g-default-static-secret-2010") + ":tg").encode()
    ).hexdigest()[:24]
)

TELEGRAM_WEBHOOK_PATH = f"/telegram/webhook/{TELEGRAM_WEBHOOK_SECRET}"

# حالت گفتگوی چندمرحله‌ای هر کاربر (ساخت کانفیگ / جستجو). فقط در حافظه است.
USER_STATE: dict[int, dict] = {}


# ── منبع تنظیمات: اول چیزی که از پنل (داشبورد وب) ست شده، وگرنه متغیر محیطی ────
# این‌طوری کاربر می‌تواند توکن ربات و آیدی مدیرها را مستقیماً از داخل پنل
# («تنظیمات» → «ربات مدیریتی تلگرام») وارد کند، بدون نیاز به دسترسی به
# متغیرهای محیطی سرویس (Railway/Vercel). اگر از پنل چیزی ست نشده باشد، به
# متغیرهای محیطی TELEGRAM_BOT_TOKEN / TELEGRAM_ADMIN_IDS برمی‌گردد.
def current_token() -> str:
    try:
        import main as m
        t = (m.TELEGRAM_SETTINGS.get("bot_token") or "").strip()
        if t:
            return t
    except Exception:
        pass
    return TELEGRAM_BOT_TOKEN_ENV


def current_admin_ids() -> set:
    try:
        import main as m
        ids = m.TELEGRAM_SETTINGS.get("admin_ids") or []
        if ids:
            return {int(x) for x in ids}
    except Exception:
        pass
    return TELEGRAM_ADMIN_IDS_ENV


def is_enabled() -> bool:
    return bool(current_token()) and bool(current_admin_ids())


def mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 12:
        return token[:2] + "…" + token[-2:]
    return token[:8] + "…" + token[-4:]


def _api_url(method: str) -> str:
    return f"https://api.telegram.org/bot{current_token()}/{method}"


# ── ابزارهای کمکی تماس با Telegram Bot API ────────────────────────────────────
async def _tg_call(method: str, **payload) -> dict:
    async with httpx.AsyncClient(timeout=20.0) as client:
        try:
            r = await client.post(_api_url(method), json=payload)
            data = r.json()
            if not data.get("ok"):
                logger.warning(f"Telegram API {method} failed: {data}")
            return data
        except Exception as e:
            logger.warning(f"Telegram API {method} error: {e}")
            return {"ok": False, "error": str(e)}


async def tg_send_message(chat_id: int, text: str, reply_markup: Optional[dict] = None):
    return await _tg_call(
        "sendMessage",
        chat_id=chat_id,
        text=text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=reply_markup,
    )


async def tg_edit_message(chat_id: int, message_id: int, text: str, reply_markup: Optional[dict] = None):
    result = await _tg_call(
        "editMessageText",
        chat_id=chat_id,
        message_id=message_id,
        text=text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=reply_markup,
    )
    if not result.get("ok"):
        # اگر متن تغییری نکرده بود یا پیام قابل ویرایش نبود، پیام جدید بفرست
        await tg_send_message(chat_id, text, reply_markup)
    return result


async def tg_answer_callback(callback_id: str, text: str = "", show_alert: bool = False):
    return await _tg_call("answerCallbackQuery", callback_query_id=callback_id, text=text, show_alert=show_alert)


async def tg_send_photo_bytes(chat_id: int, photo_bytes: bytes, filename: str, caption: str = ""):
    async with httpx.AsyncClient(timeout=30.0) as client:
        files = {"photo": (filename, photo_bytes, "image/png")}
        data = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
        try:
            await client.post(_api_url("sendPhoto"), data=data, files=files)
        except Exception as e:
            logger.warning(f"sendPhoto error: {e}")


async def tg_send_document_bytes(chat_id: int, doc_bytes: bytes, filename: str, caption: str = ""):
    async with httpx.AsyncClient(timeout=30.0) as client:
        files = {"document": (filename, doc_bytes, "application/json")}
        data = {"chat_id": str(chat_id), "caption": caption, "parse_mode": "HTML"}
        try:
            await client.post(_api_url("sendDocument"), data=data, files=files)
        except Exception as e:
            logger.warning(f"sendDocument error: {e}")


async def get_me() -> dict:
    """توکن را با فراخوانی getMe اعتبارسنجی می‌کند و اطلاعات ربات را برمی‌گرداند."""
    return await _tg_call("getMe")


async def set_webhook_now() -> dict:
    """webhook را با توکن فعلی (هرچه از پنل/env در دسترس باشد) روی دامنه‌ی جاری پنل ست می‌کند."""
    import main as m
    host = m.get_host()
    if not host or host == "localhost":
        return {"ok": False, "error": "هاست عمومی هنوز مشخص نیست"}
    url = f"https://{host}{TELEGRAM_WEBHOOK_PATH}"
    return await _tg_call("setWebhook", url=url, allowed_updates=["message", "callback_query"])


async def delete_webhook_now() -> dict:
    return await _tg_call("deleteWebhook")


async def send_test_message(chat_ids) -> dict:
    """یک پیام تست به لیست آیدی‌های داده‌شده می‌فرستد؛ تعداد موفق/ناموفق را برمی‌گرداند."""
    ok_count, failed = 0, []
    for cid in chat_ids:
        res = await tg_send_message(int(cid), "✅ اتصال ربات مدیریتی X4G با موفقیت تست شد.\nبرای شروع /start را بفرستید.")
        if res.get("ok"):
            ok_count += 1
        else:
            failed.append(int(cid))
    return {"sent": ok_count, "failed": failed}


async def ensure_webhook_on_startup():
    """در startup پنل صدا زده می‌شود تا webhook تلگرام را خودکار روی دامنه‌ی فعلی ست کند."""
    if not is_enabled():
        return
    res = await set_webhook_now()
    if res.get("ok"):
        logger.info("Telegram webhook با موفقیت تنظیم شد.")
    else:
        logger.warning(f"تنظیم Telegram webhook ناموفق بود: {res}")


# ── Fake Request برای استفاده مجدد از منطق اندپوینت‌های موجود در main.py ──────
class _FakeRequest:
    """یک شیء ساده که همان چیزی را برمی‌گرداند که main.py با request.json() انتظار دارد.
    این‌طوری اندپوینت‌های واقعی (create_link/update_link) را بدون تکرار منطقشان
    از داخل ربات صدا می‌زنیم و همیشه رفتار یکسانی با پنل وب خواهیم داشت."""
    def __init__(self, data: dict):
        self._data = data

    async def json(self):
        return self._data


# ── Keyboards ──────────────────────────────────────────────────────────────────
def _kb(rows):
    return {"inline_keyboard": rows}


def main_menu_kb():
    return _kb([
        [{"text": "➕ ساخت کانفیگ جدید", "callback_data": "create_link"}],
        [{"text": "📋 لیست کانفیگ‌ها", "callback_data": "links_list:0:all"},
         {"text": "🔎 جستجو", "callback_data": "search_link"}],
        [{"text": "📁 گروه‌های ساب", "callback_data": "subs_list:0"}],
        [{"text": "🌐 اتصالات آنلاین", "callback_data": "online"},
         {"text": "📊 آمار سرور", "callback_data": "stats"}],
        [{"text": "📁 دریافت بکاپ", "callback_data": "backup"}],
    ])


def back_kb(target="menu"):
    return _kb([[{"text": "⬅️ بازگشت", "callback_data": target}]])


PAGE_SIZE = 8

FILTERS = {
    "all": "همه",
    "active": "🟢 فعال",
    "inactive": "🔴 غیرفعال",
    "expired": "⚫️ منقضی",
}


def apply_link_filter(links: list, filt: str) -> list:
    if filt == "active":
        return [l for l in links if l.get("active") and not l.get("expired")]
    if filt == "inactive":
        return [l for l in links if not l.get("active") and not l.get("expired")]
    if filt == "expired":
        return [l for l in links if l.get("expired")]
    return links


def links_list_kb(links: list, page: int, filt: str = "all"):
    start = page * PAGE_SIZE
    chunk = links[start:start + PAGE_SIZE]
    total_pages = max(1, -(-len(links) // PAGE_SIZE))
    rows = []
    for l in chunk:
        if l.get("expired"):
            dot = "⚫️"
        elif l.get("active"):
            dot = "🟢"
        else:
            dot = "🔴"
        label = l.get("label") or "بدون‌نام"
        limit = l.get("limit_bytes", 0)
        used = l.get("used_bytes", 0)
        pct_txt = "" if not limit else f" · {round(min(used/limit,1.0)*100)}٪"
        rows.append([{"text": f"{dot} {label}{pct_txt}", "callback_data": f"link:{_short(l['uuid'])}:{page}:{filt}"}])
    nav = []
    if page > 0:
        nav.append({"text": "◀️ قبلی", "callback_data": f"links_list:{page-1}:{filt}"})
    nav.append({"text": f"صفحه {page+1}/{total_pages}", "callback_data": "noop"})
    if start + PAGE_SIZE < len(links):
        nav.append({"text": "بعدی ▶️", "callback_data": f"links_list:{page+1}:{filt}"})
    rows.append(nav)
    filter_row = []
    for key, lbl in FILTERS.items():
        text = f"• {lbl} •" if key == filt else lbl
        filter_row.append({"text": text, "callback_data": f"links_list:0:{key}"})
    rows.append(filter_row)
    rows.append([{"text": "⬅️ منوی اصلی", "callback_data": "menu"}])
    return _kb(rows)


def link_detail_kb(uid: str, active: bool, page: int, filt: str = "all"):
    return _kb([
        [{"text": ("🔴 غیرفعال‌سازی" if active else "🟢 فعال‌سازی"), "callback_data": f"link_toggle:{_short(uid)}:{page}:{filt}"},
         {"text": "✏️ ویرایش", "callback_data": f"link_edit:{_short(uid)}:{page}:{filt}"}],
        [{"text": "🔄 ریست مصرف", "callback_data": f"link_reset:{_short(uid)}:{page}:{filt}"},
         {"text": "🧾 QR کد", "callback_data": f"link_qr:{_short(uid)}:{page}:{filt}"}],
        [{"text": "📁 عضویت در گروه‌ها", "callback_data": f"link_subs:{_short(uid)}:{page}:{filt}"}],
        [{"text": "🗑 حذف کانفیگ", "callback_data": f"link_del_ask:{_short(uid)}:{page}:{filt}"}],
        [{"text": "⬅️ بازگشت به لیست", "callback_data": f"links_list:{page}:{filt}"}],
    ])


def link_edit_kb(uid: str, page: int, filt: str = "all"):
    return _kb([
        [{"text": "🔤 ویرایش نام", "callback_data": f"edit_field:label:{_short(uid)}:{page}:{filt}"}],
        [{"text": "📦 ویرایش حجم", "callback_data": f"edit_field:limit:{_short(uid)}:{page}:{filt}"}],
        [{"text": "⏳ ویرایش انقضا", "callback_data": f"edit_field:days:{_short(uid)}:{page}:{filt}"}],
        [{"text": "📝 ویرایش یادداشت", "callback_data": f"edit_field:note:{_short(uid)}:{page}:{filt}"}],
        [{"text": "⬅️ بازگشت", "callback_data": f"link:{_short(uid)}:{page}:{filt}"}],
    ])


def confirm_delete_kb(uid: str, page: int, filt: str = "all"):
    return _kb([
        [{"text": "✅ بله، حذف کن", "callback_data": f"link_del_confirm:{_short(uid)}:{page}:{filt}"},
         {"text": "❌ انصراف", "callback_data": f"link:{_short(uid)}:{page}:{filt}"}],
    ])


def cancel_kb():
    return _kb([[{"text": "❌ لغو", "callback_data": "menu"}]])


def subs_list_kb(subs: list, page: int):
    start = page * PAGE_SIZE
    chunk = subs[start:start + PAGE_SIZE]
    total_pages = max(1, -(-len(subs) // PAGE_SIZE))
    rows = []
    for s in chunk:
        rows.append([{
            "text": f"📁 {s.get('name') or 'بدون‌نام'} ({s.get('links_count', 0)} کانفیگ)",
            "callback_data": f"sub:{_short(s['sub_id'])}:{page}",
        }])
    nav = []
    if page > 0:
        nav.append({"text": "◀️ قبلی", "callback_data": f"subs_list:{page-1}"})
    nav.append({"text": f"صفحه {page+1}/{total_pages}", "callback_data": "noop"})
    if start + PAGE_SIZE < len(subs):
        nav.append({"text": "بعدی ▶️", "callback_data": f"subs_list:{page+1}"})
    rows.append(nav)
    rows.append([{"text": "➕ گروه جدید", "callback_data": "sub_create"}])
    rows.append([{"text": "⬅️ منوی اصلی", "callback_data": "menu"}])
    return _kb(rows)


def sub_detail_kb(sub_id: str, page: int):
    return _kb([
        [{"text": "🗑 حذف گروه", "callback_data": f"sub_del_ask:{_short(sub_id)}:{page}"}],
        [{"text": "⬅️ بازگشت به لیست گروه‌ها", "callback_data": f"subs_list:{page}"}],
    ])


def confirm_sub_delete_kb(sub_id: str, page: int):
    return _kb([
        [{"text": "✅ بله، حذف کن", "callback_data": f"sub_del_confirm:{_short(sub_id)}:{page}"},
         {"text": "❌ انصراف", "callback_data": f"sub:{_short(sub_id)}:{page}"}],
    ])


def link_subs_kb(uid: str, all_subs: list, page: int, filt: str):
    rows = []
    for s in all_subs:
        checked = "✅" if uid in (s.get("link_ids") or []) else "⬜️"
        rows.append([{
            "text": f"{checked} {s.get('name') or 'بدون‌نام'}",
            "callback_data": f"link_sub_toggle:{_short(s['sub_id'])}:{_short(uid)}:{page}:{filt}",
        }])
    if not all_subs:
        rows.append([{"text": "هنوز گروهی ساخته نشده", "callback_data": "noop"}])
    rows.append([{"text": "⬅️ بازگشت", "callback_data": f"link:{_short(uid)}:{page}:{filt}"}])
    return _kb(rows)


# ── فرمت‌کننده‌های متن ──────────────────────────────────────────────────────────
def _esc(s) -> str:
    return html.escape(str(s or ""))


# روی گوشی بیشتر کاربران فارسی‌زبان، صفحه‌کلید پیش‌فرض اعداد را به شکل فارسی
# (۰-۹) یا عربی (٠-٩) می‌فرستد، نه ASCII. int()/float() پایتون این ارقام را
# نمی‌شناسد و ValueError می‌دهد؛ یعنی دقیقاً همان‌جایی که کاربر عدد حجم/روز را
# در «➕ ساخت کانفیگ جدید» می‌فرستد، ربات پیام «عدد معتبر بفرست» را می‌دهد و
# چرخه هیچ‌وقت جلو نمی‌رود — از دید کاربر یعنی «دکمه ساخت کانفیگ کار نمی‌کند».
# این تابع قبل از هر float()/int() روی متن ورودی کاربر صدا زده می‌شود.
_DIGIT_MAP = str.maketrans(
    "۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
    "01234567890123456789",
)


def _normalize_digits(text: str) -> str:
    t = (text or "").translate(_DIGIT_MAP)
    # جداکننده‌ی اعشار فارسی/عربی (٫) و کاما را هم به نقطه تبدیل می‌کنیم
    t = t.replace("٫", ".").replace(",", ".")
    return t.strip()


# تلگرام callback_data را به ۶۴ بایت محدود می‌کند؛ چون UUID کامل ۳۶ کاراکتری
# است (و بعضی دکمه‌ها به دو UUID هم‌زمان نیاز دارند)، به‌جای UUID کامل فقط
# ۸ کاراکتر ابتدایی آن را در callback_data می‌گذاریم و هنگام پردازش کلیک،
# با جستجو در لیست فعلی، UUID کامل متناظر را پیدا می‌کنیم.
def _short(uid: str, n: int = 8) -> str:
    return (uid or "")[:n]


async def _resolve_link_uid(short: str) -> Optional[str]:
    import main as m
    data = await m.list_links()
    for l in data["links"]:
        if l["uuid"].startswith(short):
            return l["uuid"]
    return None


async def _resolve_sub_id(short: str) -> Optional[str]:
    import main as m
    data = await m.list_subs()
    for s in data["subs"]:
        if s["sub_id"].startswith(short):
            return s["sub_id"]
    return None


PROTOCOL_ICON = {
    "vless-ws": "🌊",
    "xhttp-packet-up": "⚡️",
    "xhttp-stream-up": "🚀",
    "xhttp-stream-one": "🎯",
}


def _protocol_label(proto: str) -> str:
    return f"{PROTOCOL_ICON.get(proto, '🔌')} {_esc(proto)}"


def _progress_bar(used: int, limit: int, width: int = 10) -> str:
    """یک نوار پیشرفت گرافیکی (یونیکد) برای نمایش درصد مصرف می‌سازد."""
    if not limit:
        return "♾️ نامحدود"
    ratio = 0.0 if limit <= 0 else min(used / limit, 1.0)
    filled = max(0, min(width, round(ratio * width)))
    bar = "▰" * filled + "▱" * (width - filled)
    pct = round(ratio * 100)
    warn = " ⚠️" if pct >= 90 else ""
    return f"{bar} {pct}%{warn}"


def _days_left_txt(expires_at: Optional[str]) -> str:
    if not expires_at:
        return "♾️ بدون انقضا"
    try:
        from datetime import datetime
        exp = datetime.fromisoformat(expires_at)
        delta = exp - datetime.now()
        days = delta.days
        if days < 0:
            return "⛔️ منقضی‌شده"
        if days == 0:
            return "⏳ امروز منقضی می‌شود"
        return f"⏳ {days} روز مانده"
    except Exception:
        return "—"


def format_link_detail(l: dict) -> str:
    import main as m
    status = "منقضی‌شده ⚫️" if l.get("expired") else ("فعال 🟢" if l.get("active") else "غیرفعال 🔴")
    limit = l.get("limit_bytes", 0)
    used = l.get("used_bytes", 0)
    limit_txt = "نامحدود" if not limit else m.fmt_bytes(limit)
    used_txt = m.fmt_bytes(used)
    expires = l.get("expires_at")
    note = l.get("note") or "—"
    lines = [
        f"🔹 <b>{_esc(l.get('label'))}</b>",
        f"وضعیت: {status}",
        f"مصرف: <code>{used_txt}</code> / <code>{limit_txt}</code>",
        _progress_bar(used, limit),
        f"انقضا: {_days_left_txt(expires)}",
        f"ترابرد: {_protocol_label(l.get('protocol'))}   پورت: <code>{_esc(l.get('port'))}</code>",
        f"👥 اتصال‌های آنلاین: <b>{l.get('connected_ips', 0)}</b>" + (f" / سقف {l.get('ip_limit')}" if l.get("ip_limit") else ""),
        f"📝 یادداشت: {_esc(note)}",
        "",
        "🔗 لینک اتصال (روی متن بزنید تا کپی شود):",
        f"<code>{_esc(l.get('vless_link'))}</code>",
    ]
    return "\n".join(lines)


# ── هندلرهای اصلی ──────────────────────────────────────────────────────────────
async def _show_menu(chat_id: int, message_id: Optional[int] = None):
    import main as m
    try:
        status = await m.api_system_status()
        redis_txt = "🟢 متصل (ذخیره‌سازی پایدار)" if status.get("redis_connected") else (
            "🟡 تنظیم نشده (فقط حافظه‌ی موقت)" if not status.get("redis_configured") else "🔴 قطع"
        )
    except Exception:
        redis_txt = "—"
    try:
        s = await m.get_stats()
        counts_txt = f"🔗 {s['links_count']} کانفیگ · 🟢 {s['active_links']} فعال · 📁 {s['subs_count']} گروه"
    except Exception:
        counts_txt = ""
    text = (
        "🎛 <b>پنل مدیریت X4G</b>\n"
        f"{counts_txt}\n"
        f"💾 Redis: {redis_txt}\n\n"
        "یکی از گزینه‌ها را انتخاب کنید:"
    )
    if message_id:
        await tg_edit_message(chat_id, message_id, text, main_menu_kb())
    else:
        await tg_send_message(chat_id, text, main_menu_kb())


async def _show_links_list(chat_id: int, message_id: Optional[int], page: int, filt: str = "all", filter_label: Optional[str] = None):
    import main as m
    data = await m.list_links()
    links = data["links"]
    if filter_label:
        fl = filter_label.strip().lower()
        links = [l for l in links if fl in (l.get("label") or "").lower()]
    else:
        links = apply_link_filter(links, filt)
    if not links:
        text = "کانفیگی یافت نشد." if filter_label else f"کانفیگی در دسته‌ی «{FILTERS.get(filt, filt)}» یافت نشد."
        kb = back_kb()
        await tg_edit_message(chat_id, message_id, text, kb) if message_id else await tg_send_message(chat_id, text, kb)
        return
    header = f"📋 لیست کانفیگ‌ها ({len(links)} مورد)"
    if filter_label:
        header += f" — جستجو: «{_esc(filter_label)}»"
    kb = links_list_kb(links, page, filt)
    if message_id:
        await tg_edit_message(chat_id, message_id, header, kb)
    else:
        await tg_send_message(chat_id, header, kb)


async def _show_link_detail(chat_id: int, message_id: int, uid: str, page: int, filt: str = "all"):
    import main as m
    data = await m.list_links()
    link = next((l for l in data["links"] if l["uuid"] == uid), None)
    if not link:
        await tg_answer_callback_safe(chat_id, message_id, "این کانفیگ دیگر وجود ندارد.")
        return
    await tg_edit_message(chat_id, message_id, format_link_detail(link), link_detail_kb(uid, link.get("active", True), page, filt))


async def _show_link_edit_menu(chat_id: int, message_id: int, uid: str, page: int, filt: str):
    await tg_edit_message(chat_id, message_id, "✏️ کدام مورد را می‌خواهید ویرایش کنید؟", link_edit_kb(uid, page, filt))


async def tg_answer_callback_safe(chat_id, message_id, text):
    await tg_edit_message(chat_id, message_id, text, back_kb())


async def _show_online(chat_id: int, message_id: Optional[int]):
    import main as m
    data = await m.get_connections()
    conns = data["connections"]
    if not conns:
        text = "🌐 در حال حاضر هیچ اتصال آنلاینی وجود ندارد."
    else:
        lines = [f"🌐 <b>اتصالات آنلاین</b> — {data['count']} آی‌پی یکتا ({data['raw_count']} سشن)\n"]
        for c in conns[:20]:
            lines.append(
                f"• <code>{_esc(c['ip'])}</code> — {_esc(c['label'])}\n"
                f"   {c['sessions']} سشن · {_esc(c['bytes_fmt'])}"
            )
        text = "\n".join(lines)
    if message_id:
        await tg_edit_message(chat_id, message_id, text, back_kb())
    else:
        await tg_send_message(chat_id, text, back_kb())


async def _show_stats(chat_id: int, message_id: Optional[int]):
    import main as m
    s = await m.get_stats()
    text = (
        "📊 <b>آمار سرور</b>\n\n"
        f"⏱ آپ‌تایم: {s['uptime']}\n"
        f"🔌 اتصالات فعال: {s['active_connections']}\n"
        f"📦 کل ترافیک: {s['total_traffic_mb']} MB\n"
        f"📨 کل درخواست‌ها: {s['total_requests']}\n"
        f"⚠️ خطاها: {s['total_errors']}\n\n"
        f"🔗 تعداد کل کانفیگ‌ها: {s['links_count']}\n"
        f"🟢 فعال: {s['active_links']}\n"
        f"⚫️ منقضی‌شده: {s['expired_links']}\n"
        f"📁 گروه‌های ساب: {s['subs_count']}"
    )
    if message_id:
        await tg_edit_message(chat_id, message_id, text, back_kb())
    else:
        await tg_send_message(chat_id, text, back_kb())


async def _send_backup(chat_id: int):
    import main as m
    resp = await m.api_backup()
    body = resp.body if hasattr(resp, "body") else b"{}"
    fname = f"x4g-backup-{chat_id}.json"
    await tg_send_document_bytes(chat_id, body, fname, "📁 فایل بکاپ کامل پنل")


async def _do_toggle(chat_id: int, message_id: int, uid: str, page: int, filt: str = "all"):
    import main as m
    data = await m.list_links()
    link = next((l for l in data["links"] if l["uuid"] == uid), None)
    if not link:
        return
    new_active = not link.get("active", True)
    await m.update_link(uid, _FakeRequest({"active": new_active}))
    await _show_link_detail(chat_id, message_id, uid, page, filt)


async def _do_reset(chat_id: int, message_id: int, uid: str, page: int, filt: str = "all"):
    import main as m
    await m.update_link(uid, _FakeRequest({"reset_usage": True}))
    await _show_link_detail(chat_id, message_id, uid, page, filt)


async def _do_delete(chat_id: int, message_id: int, uid: str, page: int, filt: str = "all"):
    import main as m
    try:
        await m.delete_link(uid)
    except Exception:
        pass
    await _show_links_list(chat_id, message_id, page, filt)


async def _show_link_subs(chat_id: int, message_id: int, uid: str, page: int, filt: str):
    import main as m
    data = await m.list_subs()
    kb = link_subs_kb(uid, data["subs"], page, filt)
    await tg_edit_message(chat_id, message_id, "📁 عضویت این کانفیگ در گروه‌های ساب را انتخاب/لغو کنید:", kb)


async def _do_link_sub_toggle(chat_id: int, message_id: int, sub_id: str, uid: str, page: int, filt: str):
    import main as m
    data = await m.list_subs()
    sub = next((s for s in data["subs"] if s["sub_id"] == sub_id), None)
    action = "remove" if (sub and uid in (sub.get("link_ids") or [])) else "add"
    try:
        await m.assign_link_to_sub(sub_id, _FakeRequest({"link_id": uid, "action": action}))
    except Exception:
        pass
    await _show_link_subs(chat_id, message_id, uid, page, filt)


async def _do_qr(chat_id: int, uid: str):
    import main as m
    import asyncio as _asyncio
    data = await m.list_links()
    link = next((l for l in data["links"] if l["uuid"] == uid), None)
    if not link:
        return
    try:
        import qrcode
    except ImportError:
        await tg_send_message(chat_id, "⚠️ برای ساخت QR باید پکیج qrcode نصب باشد (به requirements.txt اضافه شده، دوباره deploy کنید).")
        return

    def _render() -> bytes:
        img = qrcode.make(link["vless_link"])
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    # رندر QR روی event loop اصلی سنکرون (CPU-bound) اجرا نمی‌شه تا اتصال‌های
    # زنده‌ی VLESS/XHTTP در همون لحظه فریز نشن؛ به‌جاش تو یک ترد جدا اجرا می‌شه.
    png_bytes = await _asyncio.to_thread(_render)
    await tg_send_photo_bytes(chat_id, png_bytes, f"{uid}.png", f"🧾 QR کانفیگ «{_esc(link.get('label'))}»")


async def _create_link_finish(chat_id: int, state: dict):
    import main as m
    label = state["data"].get("label", "کانفیگ جدید")
    limit_gb = state["data"].get("limit_gb", 0)
    days = state["data"].get("days", 0)
    body = {
        "label": label,
        "limit_value": limit_gb,
        "limit_unit": "GB",
        "expires_days": days,
    }
    result = await m.create_link(_FakeRequest(body))
    text = (
        "✅ کانفیگ جدید ساخته شد!\n\n" + format_link_detail({
            **result,
            "expired": False,
            "connected_ips": 0,
        })
    )
    await tg_send_message(chat_id, text, back_kb())


# ── گروه‌های ساب (Sub Groups) ────────────────────────────────────────────────
async def _show_subs_list(chat_id: int, message_id: Optional[int], page: int):
    import main as m
    data = await m.list_subs()
    subs = data["subs"]
    if not subs:
        text = "📁 هنوز هیچ گروه سابی ساخته نشده."
        kb = _kb([[{"text": "➕ گروه جدید", "callback_data": "sub_create"}],
                  [{"text": "⬅️ منوی اصلی", "callback_data": "menu"}]])
        await tg_edit_message(chat_id, message_id, text, kb) if message_id else await tg_send_message(chat_id, text, kb)
        return
    header = f"📁 لیست گروه‌های ساب ({len(subs)} مورد)"
    kb = subs_list_kb(subs, page)
    if message_id:
        await tg_edit_message(chat_id, message_id, header, kb)
    else:
        await tg_send_message(chat_id, header, kb)


def _format_sub_detail(s: dict) -> str:
    import main as m
    used_txt = m.fmt_bytes(s.get("total_used_bytes", 0))
    lines = [
        f"📁 <b>{_esc(s.get('name'))}</b>",
        f"توضیحات: {_esc(s.get('desc') or '—')}",
        f"تعداد کانفیگ‌ها: {s.get('links_count', 0)} (🟢 {s.get('active_count', 0)} فعال)",
        f"مجموع مصرف: <code>{used_txt}</code>",
        f"🔒 رمز عبور: {'دارد' if s.get('has_password') else 'ندارد'}",
        "",
        "🔗 لینک اشتراک گروه:",
        f"<code>{_esc(s.get('sub_url'))}</code>",
    ]
    return "\n".join(lines)


async def _show_sub_detail(chat_id: int, message_id: int, sub_id: str, page: int):
    import main as m
    data = await m.list_subs()
    sub = next((s for s in data["subs"] if s["sub_id"] == sub_id), None)
    if not sub:
        await tg_answer_callback_safe(chat_id, message_id, "این گروه دیگر وجود ندارد.")
        return
    await tg_edit_message(chat_id, message_id, _format_sub_detail(sub), sub_detail_kb(sub_id, page))


async def _do_sub_delete(chat_id: int, message_id: int, sub_id: str, page: int):
    import main as m
    try:
        await m.delete_sub(sub_id)
    except Exception:
        pass
    await _show_subs_list(chat_id, message_id, page)


async def _sub_create_finish(chat_id: int, state: dict):
    import main as m
    name = state["data"].get("name", "گروه جدید")
    result = await m.create_sub(_FakeRequest({"name": name}))
    text = "✅ گروه ساب جدید ساخته شد!\n\n" + _format_sub_detail({**result, "total_used_bytes": 0, "active_count": 0, "links_count": 0, "has_password": False})
    await tg_send_message(chat_id, text, back_kb())


# ── ویرایش کانفیگ ─────────────────────────────────────────────────────────────
EDIT_PROMPTS = {
    "label": "🔤 نام جدید کانفیگ را بفرست:",
    "limit": "📦 حجم مصرفی جدید به گیگابایت (GB) رو بفرست.\nبرای نامحدود عدد 0 رو بفرست:",
    "days": "⏳ مدت اعتبار جدید به روز رو بفرست.\nبرای بدون‌انقضا عدد 0 رو بفرست:",
    "note": "📝 یادداشت جدید را بفرست:",
}


async def _start_edit_field(chat_id: int, message_id: int, field: str, uid: str, page: int, filt: str):
    USER_STATE[chat_id] = {"step": f"edit_{field}", "data": {"uid": uid, "page": page, "filt": filt}, "message_id": message_id}
    await tg_edit_message(chat_id, message_id, EDIT_PROMPTS.get(field, "مقدار جدید را بفرست:"), cancel_kb())


async def _finish_edit_field(chat_id: int, field: str, text: str, state: dict):
    import main as m
    uid = state["data"]["uid"]
    page = state["data"]["page"]
    filt = state["data"].get("filt", "all")
    body = {}
    if field == "label":
        body["label"] = text[:60]
    elif field == "note":
        body["note"] = text[:200]
    elif field == "limit":
        try:
            val = float(_normalize_digits(text))
            if val < 0:
                raise ValueError
        except ValueError:
            await tg_send_message(chat_id, "❗️ یک عدد معتبر بفرست (مثلاً 10 یا 0 برای نامحدود):", cancel_kb())
            return False
        body["limit_value"] = val
        body["limit_unit"] = "GB"
    elif field == "days":
        try:
            val = int(_normalize_digits(text))
            if val < 0:
                raise ValueError
        except ValueError:
            await tg_send_message(chat_id, "❗️ یک عدد صحیح بفرست (مثلاً 30 یا 0 برای بدون انقضا):", cancel_kb())
            return False
        body["expires_days"] = val
    await m.update_link(uid, _FakeRequest(body))
    USER_STATE.pop(chat_id, None)
    data = await m.list_links()
    link = next((l for l in data["links"] if l["uuid"] == uid), None)
    if link:
        text_out = "✅ با موفقیت ویرایش شد.\n\n" + format_link_detail(link)
        await tg_send_message(chat_id, text_out, link_detail_kb(uid, link.get("active", True), page, filt))
    else:
        await tg_send_message(chat_id, "✅ با موفقیت ویرایش شد.", back_kb())
    return True


# ── مسیر ورودی: پردازش هر Update دریافتی از تلگرام ─────────────────────────────
async def handle_telegram_update(update: dict):
    if not is_enabled():
        return

    if "callback_query" in update:
        await _handle_callback(update["callback_query"])
        return

    msg = update.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    user_id = msg.get("from", {}).get("id")
    text = (msg.get("text") or "").strip()

    if user_id not in current_admin_ids():
        await tg_send_message(chat_id, "⛔️ شما اجازه‌ی استفاده از این ربات را ندارید.\nآیدی عددی شما: <code>%s</code>" % _esc(user_id))
        return

    state = USER_STATE.get(chat_id)

    if text in ("/start", "/menu"):
        USER_STATE.pop(chat_id, None)
        await _show_menu(chat_id)
        return

    if state:
        await _handle_fsm_text(chat_id, text, state)
        return

    await _show_menu(chat_id)


async def _handle_fsm_text(chat_id: int, text: str, state: dict):
    step = state["step"]

    if step == "label":
        if not text:
            await tg_send_message(chat_id, "❗️ لیبل نمی‌تواند خالی باشد. دوباره بفرست:", cancel_kb())
            return
        state["data"]["label"] = text[:60]
        state["step"] = "limit"
        await tg_send_message(chat_id, "📦 حجم مصرفی به گیگابایت (GB) رو بفرست.\nبرای نامحدود عدد 0 رو بفرست:", cancel_kb())
        return

    if step == "limit":
        try:
            val = float(_normalize_digits(text))
            if val < 0:
                raise ValueError
        except ValueError:
            await tg_send_message(chat_id, "❗️ یک عدد معتبر بفرست (مثلاً 10 یا 0 برای نامحدود):", cancel_kb())
            return
        state["data"]["limit_gb"] = val
        state["step"] = "days"
        await tg_send_message(chat_id, "⏳ مدت اعتبار به روز رو بفرست.\nبرای بدون‌انقضا عدد 0 رو بفرست:", cancel_kb())
        return

    if step == "days":
        try:
            val = int(_normalize_digits(text))
            if val < 0:
                raise ValueError
        except ValueError:
            await tg_send_message(chat_id, "❗️ یک عدد صحیح بفرست (مثلاً 30 یا 0 برای بدون انقضا):", cancel_kb())
            return
        state["data"]["days"] = val
        USER_STATE.pop(chat_id, None)
        await _create_link_finish(chat_id, state)
        return

    if step == "search":
        USER_STATE.pop(chat_id, None)
        await _show_links_list(chat_id, None, 0, filter_label=text)
        return

    if step == "sub_create_name":
        if not text:
            await tg_send_message(chat_id, "❗️ نام گروه نمی‌تواند خالی باشد. دوباره بفرست:", cancel_kb())
            return
        state["data"]["name"] = text[:60]
        USER_STATE.pop(chat_id, None)
        await _sub_create_finish(chat_id, state)
        return

    if step.startswith("edit_"):
        field = step[len("edit_"):]
        ok = await _finish_edit_field(chat_id, field, text, state)
        if ok:
            USER_STATE.pop(chat_id, None)
        return


async def _handle_callback(cq: dict):
    cq_id = cq["id"]
    user_id = cq.get("from", {}).get("id")
    msg = cq.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    data = cq.get("data") or ""

    if user_id not in current_admin_ids():
        await tg_answer_callback(cq_id, "⛔️ دسترسی ندارید.", show_alert=True)
        return

    await tg_answer_callback(cq_id)
    parts = data.split(":")
    action = parts[0]

    try:
        if action == "menu":
            USER_STATE.pop(chat_id, None)
            await _show_menu(chat_id, message_id)

        elif action == "create_link":
            USER_STATE[chat_id] = {"step": "label", "data": {}}
            await tg_edit_message(chat_id, message_id, "🔹 نام (لیبل) کانفیگ جدید رو بفرست:", cancel_kb())

        elif action == "search_link":
            USER_STATE[chat_id] = {"step": "search", "data": {}}
            await tg_edit_message(chat_id, message_id, "🔎 بخشی از نام کانفیگ مورد نظر رو بفرست:", cancel_kb())

        elif action == "noop":
            pass

        elif action == "links_list":
            page = int(parts[1]) if len(parts) > 1 else 0
            filt = parts[2] if len(parts) > 2 else "all"
            await _show_links_list(chat_id, message_id, page, filt)

        elif action == "link":
            uid = await _resolve_link_uid(parts[1])
            page = int(parts[2])
            filt = parts[3] if len(parts) > 3 else "all"
            if not uid:
                await tg_answer_callback_safe(chat_id, message_id, "این کانفیگ دیگر وجود ندارد.")
            else:
                await _show_link_detail(chat_id, message_id, uid, page, filt)

        elif action == "link_toggle":
            uid = await _resolve_link_uid(parts[1])
            page = int(parts[2])
            filt = parts[3] if len(parts) > 3 else "all"
            if uid:
                await _do_toggle(chat_id, message_id, uid, page, filt)

        elif action == "link_reset":
            uid = await _resolve_link_uid(parts[1])
            page = int(parts[2])
            filt = parts[3] if len(parts) > 3 else "all"
            if uid:
                await _do_reset(chat_id, message_id, uid, page, filt)

        elif action == "link_qr":
            uid = await _resolve_link_uid(parts[1])
            if uid:
                await _do_qr(chat_id, uid)

        elif action == "link_edit":
            uid = await _resolve_link_uid(parts[1])
            page = int(parts[2])
            filt = parts[3] if len(parts) > 3 else "all"
            if uid:
                await _show_link_edit_menu(chat_id, message_id, uid, page, filt)

        elif action == "edit_field":
            field = parts[1]
            uid = await _resolve_link_uid(parts[2])
            page = int(parts[3])
            filt = parts[4] if len(parts) > 4 else "all"
            if uid:
                await _start_edit_field(chat_id, message_id, field, uid, page, filt)

        elif action == "link_subs":
            uid = await _resolve_link_uid(parts[1])
            page = int(parts[2])
            filt = parts[3] if len(parts) > 3 else "all"
            if uid:
                await _show_link_subs(chat_id, message_id, uid, page, filt)

        elif action == "link_sub_toggle":
            sub_id = await _resolve_sub_id(parts[1])
            uid = await _resolve_link_uid(parts[2])
            page = int(parts[3])
            filt = parts[4] if len(parts) > 4 else "all"
            if sub_id and uid:
                await _do_link_sub_toggle(chat_id, message_id, sub_id, uid, page, filt)

        elif action == "link_del_ask":
            uid_short = parts[1]
            uid = await _resolve_link_uid(uid_short)
            page = int(parts[2])
            filt = parts[3] if len(parts) > 3 else "all"
            if uid:
                await tg_edit_message(chat_id, message_id, "⚠️ از حذف این کانفیگ مطمئن هستید؟ این عمل غیرقابل بازگشت است.", confirm_delete_kb(uid, page, filt))

        elif action == "link_del_confirm":
            uid = await _resolve_link_uid(parts[1])
            page = int(parts[2])
            filt = parts[3] if len(parts) > 3 else "all"
            if uid:
                await _do_delete(chat_id, message_id, uid, page, filt)

        elif action == "subs_list":
            page = int(parts[1]) if len(parts) > 1 else 0
            await _show_subs_list(chat_id, message_id, page)

        elif action == "sub":
            sub_id = await _resolve_sub_id(parts[1])
            page = int(parts[2])
            if not sub_id:
                await tg_answer_callback_safe(chat_id, message_id, "این گروه دیگر وجود ندارد.")
            else:
                await _show_sub_detail(chat_id, message_id, sub_id, page)

        elif action == "sub_create":
            USER_STATE[chat_id] = {"step": "sub_create_name", "data": {}}
            await tg_edit_message(chat_id, message_id, "🔤 نام گروه ساب جدید را بفرست:", cancel_kb())

        elif action == "sub_del_ask":
            sub_id = await _resolve_sub_id(parts[1])
            page = int(parts[2])
            if sub_id:
                await tg_edit_message(chat_id, message_id, "⚠️ از حذف این گروه مطمئن هستید؟ کانفیگ‌های آن حذف نمی‌شوند، فقط از گروه خارج می‌شوند.", confirm_sub_delete_kb(sub_id, page))

        elif action == "sub_del_confirm":
            sub_id = await _resolve_sub_id(parts[1])
            page = int(parts[2])
            if sub_id:
                await _do_sub_delete(chat_id, message_id, sub_id, page)

        elif action == "online":
            await _show_online(chat_id, message_id)

        elif action == "stats":
            await _show_stats(chat_id, message_id)

        elif action == "backup":
            await _send_backup(chat_id)

    except Exception as e:
        logger.exception(f"Telegram callback error ({data}): {e}")
        try:
            await tg_edit_message(chat_id, message_id, f"⚠️ خطایی رخ داد: {_esc(e)}", back_kb())
        except Exception:
            pass
