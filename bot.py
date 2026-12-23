import asyncio
import io
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

from PIL import Image
import qrcode
from supabase import Client, create_client
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# States
(
    WAIT_TEXT_QR,
    WAIT_WIFI_SSID,
    WAIT_WIFI_PASS,
    WAIT_VCARD_NAME,
    WAIT_VCARD_PHONE,
    WAIT_VCARD_EMAIL,
    WAIT_LOGO_IMAGE,
    WAIT_ADMIN_WELCOME,
) = range(8)

COLORS = {
    "black": ("مشکی", "#000000"),
    "navy": ("سرمه‌ای", "#0f172a"),
    "emerald": ("سبز زمردی", "#065f46"),
    "crimson": ("زرشکی", "#991b1b"),
    "indigo": ("نیلی", "#3730a3"),
}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"OK"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        body = b"OK"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    logger.info("🌐 سرور سلامت روی پورت %s فعال شد.", port)


def get_env(name: str, required: bool = True) -> str:
    val = os.getenv(name, "").strip()
    if required and not val:
        raise RuntimeError(f"متغیر محیطی {name} تنظیم نشده است.")
    return val


def init_supabase() -> Client:
    url = get_env("SUPABASE_URL")
    key = get_env("SUPABASE_KEY")
    client = create_client(url, key)
    logger.info("✅ اتصال به Supabase برقرار شد.")
    return client


def is_admin(user_id: Optional[int], admin_id: int) -> bool:
    return user_id is not None and user_id == admin_id


def upsert_user(supabase: Client, user) -> None:
    if not user:
        return
    try:
        payload = {
            "user_id": user.id,
            "username": user.username or "",
            "first_name": user.first_name or "",
        }
        supabase.table("users").upsert(payload, on_conflict="user_id").execute()
    except Exception as exc:
        logger.warning("خطا در ثبت کاربر: %s", exc)


def get_setting(supabase: Client, key: str, default: str = "") -> str:
    try:
        res = (
            supabase.table("bot_settings")
            .select("value")
            .eq("key", key)
            .limit(1)
            .execute()
        )
        if res.data:
            return str(res.data[0].get("value", default))
    except Exception as exc:
        logger.warning("خطا در خواندن تنظیم %s: %s", key, exc)
    return default


def set_setting(supabase: Client, key: str, value: str) -> None:
    supabase.table("bot_settings").upsert(
        {"key": key, "value": value}, on_conflict="key"
    ).execute()


def log_qr(
    supabase: Client,
    user_id: int,
    kind: str,
    content: str,
    color_key: str,
    has_logo: bool,
) -> None:
    try:
        supabase.table("qr_logs").insert(
            {
                "user_id": user_id,
                "kind": kind,
                "content": content[:1000],
                "color_key": color_key,
                "has_logo": has_logo,
            }
        ).execute()
    except Exception as exc:
        logger.warning("خطا در ثبت لاگ QR: %s", exc)


def build_qr_image(
    data: str,
    color_key: str = "black",
    logo_bytes: Optional[bytes] = None,
) -> bytes:
    _, fill_color = COLORS.get(color_key, COLORS["black"])
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=10,
        border=4,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(fill_color=fill_color, back_color="#ffffff").convert("RGBA")

    if logo_bytes:
        try:
            logo = Image.open(io.BytesIO(logo_bytes)).convert("RGBA")
            qr_w, qr_h = img.size
            max_logo = int(qr_w * 0.22)
            logo.thumbnail((max_logo, max_logo), Image.Resampling.LANCZOS)
            pos = ((qr_w - logo.width) // 2, (qr_h - logo.height) // 2)
            img.paste(logo, pos, mask=logo)
        except Exception as exc:
            logger.warning("خطا در افزودن لوگو: %s", exc)

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG")
    return out.getvalue()


def main_menu_keyboard(is_user_admin: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("📝 QR متن / لینک", callback_data="menu:text"),
            InlineKeyboardButton("📶 QR Wi-Fi", callback_data="menu:wifi"),
        ],
        [
            InlineKeyboardButton("👤 کارت ویزیت", callback_data="menu:vcard"),
            InlineKeyboardButton("🎨 تنظیمات رنگ و لوگو", callback_data="menu:style"),
        ],
    ]
    if is_user_admin:
        rows.append([InlineKeyboardButton("🛠 پنل ادمین", callback_data="menu:admin")])
    return InlineKeyboardMarkup(rows)


def style_keyboard(current_color: str, has_logo: bool) -> InlineKeyboardMarkup:
    color_row_1 = [
        InlineKeyboardButton(
            f"{'✅ ' if k == current_color else ''}{label}",
            callback_data=f"color:{k}",
        )
        for k, (label, _) in list(COLORS.items())[:3]
    ]
    color_row_2 = [
        InlineKeyboardButton(
            f"{'✅ ' if k == current_color else ''}{label}",
            callback_data=f"color:{k}",
        )
        for k, (label, _) in list(COLORS.items())[3:]
    ]
    logo_text = "🖼 تغییر لوگو" if has_logo else "➕ آپلود لوگو"
    rows = [
        color_row_1,
        color_row_2,
        [
            InlineKeyboardButton(logo_text, callback_data="logo:upload"),
            InlineKeyboardButton("🗑 حذف لوگو", callback_data="logo:clear"),
        ],
        [InlineKeyboardButton("🔙 بازگشت به منو", callback_data="menu:home")],
    ]
    return InlineKeyboardMarkup(rows)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    supabase: Client = context.bot_data["supabase"]
    admin_id: int = context.bot_data["admin_id"]
    user = update.effective_user

    upsert_user(supabase, user)

    maintenance = get_setting(supabase, "maintenance", "off")
    if maintenance == "on" and not is_admin(user.id if user else None, admin_id):
        await update.message.reply_text("ربات موقتاً در حال بروزرسانی است.")
        return

    welcome = get_setting(
        supabase,
        "welcome_text",
        "به <b>QR Studio</b> خوش آمدید! نوع QR موردنظرت را انتخاب کن:",
    )
    await update.message.reply_text(
        welcome,
        parse_mode=ParseMode.HTML,
        reply_markup=main_menu_keyboard(is_admin(user.id if user else None, admin_id)),
    )


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    supabase: Client = context.bot_data["supabase"]
    admin_id: int = context.bot_data["admin_id"]
    user = update.effective_user
    if not is_admin(user.id if user else None, admin_id):
        await update.message.reply_text("دسترسی ادمین نداری.")
        return

    users_count = len(supabase.table("users").select("user_id").execute().data or [])
    logs_count = len(supabase.table("qr_logs").select("id").execute().data or [])
    maintenance = get_setting(supabase, "maintenance", "off")

    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"حالت تعمیر: {'روشن ✅' if maintenance == 'on' else 'خاموش ❌'}",
                    callback_data="admin:toggle_maint",
                )
            ],
            [InlineKeyboardButton("✏️ تغییر پیام خوشامد", callback_data="admin:set_welcome")],
            [InlineKeyboardButton("🔙 بازگشت به منو", callback_data="menu:home")],
        ]
    )
    await update.message.reply_text(
        f"<b>پنل ادمین bot.tm</b>\n"
        f"• کاربران: <code>{users_count}</code>\n"
        f"• QRهای ساخته شده: <code>{logs_count}</code>",
        parse_mode=ParseMode.HTML,
        reply_markup=kb,
    )


async def send_qr_result(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    kind: str,
    payload: str,
    caption: str,
) -> None:
    if not update.message:
        return
    supabase: Client = context.bot_data["supabase"]
    user = update.effective_user
    color_key = context.user_data.get("color_key", "black")
    logo_bytes: Optional[bytes] = context.user_data.get("logo_bytes")

    png_bytes = build_qr_image(payload, color_key=color_key, logo_bytes=logo_bytes)
    if user:
        log_qr(supabase, user.id, kind, payload, color_key, bool(logo_bytes))

    await update.message.reply_photo(
        photo=io.BytesIO(png_bytes),
        caption=caption,
        reply_markup=main_menu_keyboard(
            is_admin(user.id if user else None, context.bot_data["admin_id"])
        ),
    )


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    query = update.callback_query
    if not query:
        return ConversationHandler.END
    await query.answer()
    data = query.data or ""
    user = update.effective_user
    user_id = user.id if user else None
    supabase: Client = context.bot_data["supabase"]
    admin_id: int = context.bot_data["admin_id"]

    if data == "menu:home":
        await query.edit_message_text(
            "منوی اصلی <b>QR Studio</b>:",
            parse_mode=ParseMode.HTML,
            reply_markup=main_menu_keyboard(is_admin(user_id, admin_id)),
        )
        return ConversationHandler.END

    if data == "menu:text":
        await query.edit_message_text("متن یا لینک موردنظرت را بفرست:")
        return WAIT_TEXT_QR

    if data == "menu:wifi":
        await query.edit_message_text("نام شبکه Wi-Fi (SSID) را بفرست:")
        return WAIT_WIFI_SSID

    if data == "menu:vcard":
        await query.edit_message_text("نام و نام خانوادگی برای کارت ویزیت را بفرست:")
        return WAIT_VCARD_NAME

    if data == "menu:style":
        color_key = context.user_data.get("color_key", "black")
        has_logo = bool(context.user_data.get("logo_bytes"))
        await query.edit_message_text(
            f"رنگ فعلی: <b>{COLORS[color_key][0]}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=style_keyboard(color_key, has_logo),
        )
        return ConversationHandler.END

    if data.startswith("color:"):
        color_key = data.split(":", 1)[1]
        if color_key in COLORS:
            context.user_data["color_key"] = color_key
        active_color = context.user_data.get("color_key", "black")
        has_logo = bool(context.user_data.get("logo_bytes"))
        await query.edit_message_text(
            f"رنگ انتخاب شد: <b>{COLORS[active_color][0]}</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=style_keyboard(active_color, has_logo),
        )
        return ConversationHandler.END

    if data == "logo:upload":
        await query.edit_message_text("عکس لوگو را به‌صورت تصویر بفرست:")
        return WAIT_LOGO_IMAGE

    if data == "logo:clear":
        context.user_data.pop("logo_bytes", None)
        color_key = context.user_data.get("color_key", "black")
        await query.edit_message_text(
            "لوگو حذف شد.",
            reply_markup=style_keyboard(color_key, False),
        )
        return ConversationHandler.END

    if data == "menu:admin" and is_admin(user_id, admin_id):
        users_count = len(supabase.table("users").select("user_id").execute().data or [])
        logs_count = len(supabase.table("qr_logs").select("id").execute().data or [])
        maintenance = get_setting(supabase, "maintenance", "off")
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        f"حالت تعمیر: {'روشن ✅' if maintenance == 'on' else 'خاموش ❌'}",
                        callback_data="admin:toggle_maint",
                    )
                ],
                [InlineKeyboardButton("✏️ تغییر پیام خوشامد", callback_data="admin:set_welcome")],
                [InlineKeyboardButton("🔙 بازگشت به منو", callback_data="menu:home")],
            ]
        )
        await query.edit_message_text(
            f"<b>پنل ادمین bot.tm</b>\n"
            f"• کاربران: <code>{users_count}</code>\n"
            f"• QRهای ساخته شده: <code>{logs_count}</code>",
            parse_mode=ParseMode.HTML,
            reply_markup=kb,
        )
        return ConversationHandler.END

    if data == "admin:toggle_maint" and is_admin(user_id, admin_id):
        current = get_setting(supabase, "maintenance", "off")
        next_val = "off" if current == "on" else "on"
        set_setting(supabase, "maintenance", next_val)
        await query.edit_message_text(
            f"حالت تعمیر روی <b>{next_val}</b> تنظیم شد.",
            parse_mode=ParseMode.HTML,
        )
        return ConversationHandler.END

    if data == "admin:set_welcome" and is_admin(user_id, admin_id):
        await query.edit_message_text("متن جدید پیام خوشامد را بفرست:")
        return WAIT_ADMIN_WELCOME

    return ConversationHandler.END


async def handle_text_qr(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    text = (update.message.text or "").strip()
    if not text:
        await update.message.reply_text("متن خالی است؛ لطفاً متن یا لینک معتبر بفرست.")
        return WAIT_TEXT_QR
    await send_qr_result(update, context, "text", text, "✅ QR متن/لینک آماده شد.")
    return ConversationHandler.END


async def handle_wifi_ssid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    context.user_data["wifi_ssid"] = (update.message.text or "").strip()
    await update.message.reply_text("رمز Wi-Fi را بفرست (اگر بدون رمز است `-` بزن):")
    return WAIT_WIFI_PASS


async def handle_wifi_pass(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    ssid = context.user_data.pop("wifi_ssid", "")
    password = (update.message.text or "").strip()
    auth = "nopass" if password == "-" else "WPA"
    payload = f"WIFI:T:{auth};S:{ssid};P:{'' if auth == 'nopass' else password};;"
    await send_qr_result(update, context, "wifi", payload, f"✅ QR Wi-Fi برای «{ssid}» آماده شد.")
    return ConversationHandler.END


async def handle_vcard_name(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    context.user_data["vcard_name"] = (update.message.text or "").strip()
    await update.message.reply_text("شماره تماس را بفرست:")
    return WAIT_VCARD_PHONE


async def handle_vcard_phone(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    context.user_data["vcard_phone"] = (update.message.text or "").strip()
    await update.message.reply_text("ایمیل را بفرست (یا `-` بزن):")
    return WAIT_VCARD_EMAIL


async def handle_vcard_email(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    name = context.user_data.pop("vcard_name", "")
    phone = context.user_data.pop("vcard_phone", "")
    email = (update.message.text or "").strip()
    email_line = "" if email == "-" else f"EMAIL:{email}\n"
    payload = (
        "BEGIN:VCARD\n"
        "VERSION:3.0\n"
        f"FN:{name}\n"
        f"TEL:{phone}\n"
        f"{email_line}"
        "END:VCARD"
    )
    await send_qr_result(update, context, "vcard", payload, f"✅ کارت ویزیت {name} آماده شد.")
    return ConversationHandler.END


async def handle_logo_image(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message or not update.message.photo:
        return ConversationHandler.END
    photo = update.message.photo[-1]
    file = await photo.get_file()
    raw = await file.download_as_bytearray()
    context.user_data["logo_bytes"] = bytes(raw)
    user = update.effective_user
    await update.message.reply_text(
        "✅ لوگو ذخیره شد.",
        reply_markup=main_menu_keyboard(
            is_admin(user.id if user else None, context.bot_data["admin_id"])
        ),
    )
    return ConversationHandler.END


async def handle_admin_welcome(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    if not update.message:
        return ConversationHandler.END
    supabase: Client = context.bot_data["supabase"]
    text = (update.message.text or "").strip()
    set_setting(supabase, "welcome_text", text)
    await update.message.reply_text("✅ پیام خوشامد بروزرسانی شد.")
    return ConversationHandler.END


def main() -> None:
    token = get_env("BOT_TOKEN")
    admin_id = int(get_env("ADMIN_ID"))
    supabase = init_supabase()

    start_health_server()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    app = Application.builder().token(token).build()
    app.bot_data["supabase"] = supabase
    app.bot_data["admin_id"] = admin_id

    conv = ConversationHandler(
        entry_points=[CallbackQueryHandler(callback_router)],
        states={
            WAIT_TEXT_QR: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_qr)],
            WAIT_WIFI_SSID: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_wifi_ssid)],
            WAIT_WIFI_PASS: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_wifi_pass)],
            WAIT_VCARD_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_vcard_name)],
            WAIT_VCARD_PHONE: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_vcard_phone)],
            WAIT_VCARD_EMAIL: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_vcard_email)],
            WAIT_LOGO_IMAGE: [MessageHandler(filters.PHOTO, handle_logo_image)],
            WAIT_ADMIN_WELCOME: [MessageHandler(filters.TEXT & ~filters.COMMAND, handle_admin_welcome)],
        },
        fallbacks=[CommandHandler("start", start_cmd)],
        per_message=False,
    )

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(conv)

    logger.info("🚀 ربات bot.tm در حال اجراست...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
