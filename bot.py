import os
import asyncio
import logging
import sqlite3
import time
from contextlib import closing

from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)

# ============================================================
# SOZLAMALAR
# Render'da BOT_TOKEN va ADMIN_ID Environment Variables bo'ladi.
# Mahalliy kompyuterda ham shu o'zgaruvchilarni muhitga kiriting.
# ============================================================
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
PORT = int(os.getenv("PORT", "10000"))
DB_PATH = os.getenv("DB_PATH", "/var/data/animelar.db" if os.getenv("RENDER") else "animelar.db")

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN topilmadi. Render Environment Variables bo'limiga kiriting.")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    handlers=[logging.StreamHandler(), logging.FileHandler("bot.log", encoding="utf-8")]
)
log = logging.getLogger("ANIMELAR")

bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# -------------------- Ma'lumotlar bazasi --------------------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    with closing(db()) as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            joined_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS anime(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL,
            title TEXT NOT NULL,
            description TEXT DEFAULT '',
            category TEXT DEFAULT 'Boshqa',
            file_id TEXT NOT NULL,
            added_at INTEGER NOT NULL,
            views INTEGER DEFAULT 0,
            rating_sum INTEGER DEFAULT 0,
            rating_count INTEGER DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_anime_code ON anime(code);
        CREATE TABLE IF NOT EXISTS settings(
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)
        con.commit()

def setting(key, default=""):
    with closing(db()) as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

def set_setting(key, value):
    with closing(db()) as con:
        con.execute("INSERT INTO settings(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
        con.commit()

def register_user(user):
    with closing(db()) as con:
        con.execute(
            "INSERT OR IGNORE INTO users(user_id,username,full_name,joined_at) VALUES(?,?,?,?)",
            (user.id, user.username or "", user.full_name, int(time.time()))
        )
        con.commit()

def get_channels():
    raw = setting("channels", "")
    return [x.strip() for x in raw.split(",") if x.strip()]

def add_anime(code, title, description, category, file_id):
    with closing(db()) as con:
        con.execute(
            "INSERT INTO anime(code,title,description,category,file_id,added_at) VALUES(?,?,?,?,?,?)",
            (code, title, description, category, file_id, int(time.time()))
        )
        con.commit()

def get_anime_by_code(code):
    with closing(db()) as con:
        return con.execute("SELECT * FROM anime WHERE code=? ORDER BY id ASC", (code,)).fetchall()

def is_admin(user_id):
    return ADMIN_ID != 0 and user_id == ADMIN_ID

# -------------------- Tugmalar --------------------
def main_keyboard(user_id=None):
    rows = [
        [KeyboardButton(text="🔎 Anime qidirish"), KeyboardButton(text="🔥 Mashhur animelar")],
        [KeyboardButton(text="🆕 So'nggi qo'shilganlar"), KeyboardButton(text="📚 Kategoriyalar")],
        [KeyboardButton(text="ℹ️ Yordam")]
    ]
    if user_id and is_admin(user_id):
        rows.append([KeyboardButton(text="👑 Admin panel")])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

def admin_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Anime qo'shish", callback_data="admin:add"),
         InlineKeyboardButton(text="🗑 Anime o'chirish", callback_data="admin:delete")],
        [InlineKeyboardButton(text="📊 Statistika", callback_data="admin:stats"),
         InlineKeyboardButton(text="📢 Xabar yuborish", callback_data="admin:broadcast")],
        [InlineKeyboardButton(text="📡 Kanallarni sozlash", callback_data="admin:channels")]
    ])

def subscribe_keyboard(channels):
    rows = []
    for i, channel in enumerate(channels, 1):
        link = channel if channel.startswith("https://") else "https://t.me/" + channel.lstrip("@")
        rows.append([InlineKeyboardButton(text=f"📢 Kanal {i} ga obuna bo'lish", url=link)])
    rows.append([InlineKeyboardButton(text="✅ Tekshirish", callback_data="check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def subscription_ok(user_id):
    for channel in get_channels():
        try:
            member = await bot.get_chat_member(chat_id=channel, user_id=user_id)
            if member.status in ("left", "kicked"):
                return False
        except Exception:
            log.exception("Obuna tekshirishda xatolik: %s", channel)
            return False
    return True

async def require_subscription(message: Message):
    channels = get_channels()
    if not channels or await subscription_ok(message.from_user.id):
        return True
    await message.answer(
        "🔒 <b>Botdan foydalanish uchun quyidagi kanal(lar)ga obuna bo'ling.</b>\n"
        "Obuna bo'lgach, «✅ Tekshirish» tugmasini bosing.",
        reply_markup=subscribe_keyboard(channels)
    )
    return False

# -------------------- FSM holatlari --------------------
class AddAnime(StatesGroup):
    code = State()
    title = State()
    description = State()
    category = State()
    video = State()

class DeleteAnime(StatesGroup):
    code = State()

class Broadcast(StatesGroup):
    content = State()

class Channels(StatesGroup):
    value = State()

# -------------------- Umumiy komandalar --------------------
@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    register_user(message.from_user)
    if not await require_subscription(message):
        return
    await message.answer(
        "✨ <b>ANIMELAR botiga xush kelibsiz!</b>\n\n"
        "🎬 Anime kodini yuboring — shu kodga biriktirilgan barcha qismlar "
        "qo'shilgan tartibda ketma-ket yuboriladi.\n\n"
        "🔎 Qidiruv va bo'limlardan ham foydalanishingiz mumkin.",
        reply_markup=main_keyboard(message.from_user.id)
    )

@dp.callback_query(F.data == "check_sub")
async def check_sub(call: CallbackQuery):
    if await subscription_ok(call.from_user.id):
        await call.message.edit_text("✅ Obuna tasdiqlandi! Botdan foydalanishingiz mumkin.")
        await call.message.answer("🎬 ANIMELAR bosh menyusi:", reply_markup=main_keyboard(call.from_user.id))
    else:
        await call.answer("❌ Hali barcha kanallarga obuna bo'lmagansiz.", show_alert=True)

@dp.message(Command("cancel"))
async def cancel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("❎ Amal bekor qilindi.", reply_markup=main_keyboard(message.from_user.id))

@dp.message(F.text == "ℹ️ Yordam")
async def help_message(message: Message):
    if not await require_subscription(message):
        return
    await message.answer(
        "ℹ️ <b>Yordam</b>\n\n"
        "1️⃣ Anime kodini yuboring (masalan: <code>11</code>).\n"
        "2️⃣ Shu kodga biriktirilgan videolar ketma-ket keladi.\n"
        "3️⃣ Anime nomi bo'yicha qidirish uchun «🔎 Anime qidirish» tugmasini bosing.\n\n"
        "⭐ Baholash uchun video ostidagi yulduzlardan foydalaning."
    )

# -------------------- Anime yuborish va reyting --------------------
async def send_anime_list(message: Message, code: str):
    rows = get_anime_by_code(code)
    if not rows:
        await message.answer("😕 Bu kod bo'yicha anime topilmadi. Kodni tekshirib qayta yuboring.")
        return
    await message.answer(f"🎬 <b>{code}</b> kodi bo'yicha {len(rows)} ta video topildi.")
    for item in rows:
        caption = (
            f"🍿 <b>{item['title']}</b>\n"
            f"📝 {item['description'] or 'Tavsif kiritilmagan.'}\n"
            f"🏷 Kategoriya: {item['category']}\n"
            f"🎞 Qism: {rows.index(item)+1}/{len(rows)}"
        )
        rating_kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f"⭐ {n}", callback_data=f"rate:{item['id']}:{n}")
            for n in range(1, 6)
        ]])
        with closing(db()) as con:
            con.execute("UPDATE anime SET views=views+1 WHERE id=?", (item["id"],))
            con.commit()
        await message.answer_video(item["file_id"], caption=caption, reply_markup=rating_kb)

@dp.callback_query(F.data.startswith("rate:"))
async def rate_anime(call: CallbackQuery):
    try:
        _, anime_id, score = call.data.split(":")
        with closing(db()) as con:
            con.execute("UPDATE anime SET rating_sum=rating_sum+?, rating_count=rating_count+1 WHERE id=?",
                        (int(score), int(anime_id)))
            con.commit()
        await call.answer("⭐ Bahoyingiz qabul qilindi. Rahmat!")
    except Exception:
        log.exception("Reyting xatosi")
        await call.answer("Xatolik yuz berdi.", show_alert=True)

# -------------------- Admin panel --------------------
@dp.message(F.text == "👑 Admin panel")
async def admin_panel(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer("👑 <b>ANIMELAR — Admin panel</b>", reply_markup=admin_keyboard())

@dp.callback_query(F.data.startswith("admin:"))
async def admin_actions(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer("Ruxsat yo'q.", show_alert=True)
        return
    action = call.data.split(":")[1]
    if action == "add":
        await state.set_state(AddAnime.code)
        await call.message.answer("➕ Anime kodini yuboring (masalan: 11).")
    elif action == "delete":
        await state.set_state(DeleteAnime.code)
        await call.message.answer("🗑 O'chiriladigan anime kodini yuboring. Shu koddagi barcha videolar o'chadi.")
    elif action == "stats":
        with closing(db()) as con:
            users = con.execute("SELECT COUNT(*) n FROM users").fetchone()["n"]
            videos = con.execute("SELECT COUNT(*) n FROM anime").fetchone()["n"]
            codes = con.execute("SELECT COUNT(DISTINCT code) n FROM anime").fetchone()["n"]
            views = con.execute("SELECT COALESCE(SUM(views),0) n FROM anime").fetchone()["n"]
        await call.message.answer(
            f"📊 <b>Statistika</b>\n\n👥 Foydalanuvchilar: {users}\n"
            f"🎬 Anime kodlari: {codes}\n🎞 Videolar: {videos}\n👁 Ko'rishlar: {views}"
        )
    elif action == "broadcast":
        await state.set_state(Broadcast.content)
        await call.message.answer("📢 Barcha foydalanuvchilarga yuboriladigan xabarni yozing yoki forward qiling.")
    elif action == "channels":
        await state.set_state(Channels.value)
        current = ", ".join(get_channels()) or "Sozlanmagan"
        await call.message.answer(
            f"📡 Hozirgi kanallar: <code>{current}</code>\n\n"
            "Kanal username yoki ID larini vergul bilan yuboring.\n"
            "Masalan: <code>@kanal1, @kanal2, -100123456789</code>\n"
            "O'chirish uchun: <code>0</code>"
        )
    await call.answer()

@dp.message(AddAnime.code)
async def add_code(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    code = message.text.strip()
    if len(code) > 40:
        await message.answer("Kod juda uzun. Qayta yuboring.")
        return
    await state.update_data(code=code)
    await state.set_state(AddAnime.title)
    await message.answer("🎬 Anime nomini yuboring:")

@dp.message(AddAnime.title)
async def add_title(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    await state.update_data(title=message.text.strip())
    await state.set_state(AddAnime.description)
    await message.answer("📝 Anime tavsifini yuboring (bo'lmasa «-» yozing):")

@dp.message(AddAnime.description)
async def add_description(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    await state.update_data(description="" if message.text.strip() == "-" else message.text.strip())
    await state.set_state(AddAnime.category)
    await message.answer("🏷 Kategoriyasini yuboring (masalan: Sarguzasht, Fantastika):")

@dp.message(AddAnime.category)
async def add_category(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    await state.update_data(category=message.text.strip())
    await state.set_state(AddAnime.video)
    await message.answer("📹 Endi anime videosini yuboring. Bitta kodga ko'p video qo'shish uchun shu jarayonni takrorlang.")

@dp.message(AddAnime.video, F.video)
async def add_video(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    data = await state.get_data()
    add_anime(data["code"], data["title"], data["description"], data["category"], message.video.file_id)
    await state.clear()
    await message.answer(
        f"✅ Video bazaga qo'shildi!\n\n🎬 {data['title']}\n🔢 Kod: <code>{data['code']}</code>\n\n"
        "Yana video qo'shish uchun «➕ Anime qo'shish» tugmasini bosing.",
        reply_markup=admin_keyboard()
    )

@dp.message(AddAnime.video)
async def add_video_wrong(message: Message):
    await message.answer("❗ Iltimos, videoni Telegram video ko'rinishida yuboring.")

@dp.message(DeleteAnime.code)
async def delete_code(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    code = message.text.strip()
    with closing(db()) as con:
        cur = con.execute("DELETE FROM anime WHERE code=?", (code,))
        con.commit()
        count = cur.rowcount
    await state.clear()
    await message.answer(f"🗑 {count} ta video o'chirildi (kod: {code}).", reply_markup=admin_keyboard())

@dp.message(Channels.value)
async def save_channels(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    value = message.text.strip()
    set_setting("channels", "" if value == "0" else value)
    await state.clear()
    await message.answer("✅ Majburiy obuna kanallari yangilandi.", reply_markup=admin_keyboard())

@dp.message(Broadcast.content)
async def broadcast(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id): return
    with closing(db()) as con:
        users = con.execute("SELECT user_id FROM users").fetchall()
    sent = failed = 0
    status = await message.answer("⏳ Xabar yuborilmoqda...")
    for row in users:
        try:
            await message.copy_to(chat_id=row["user_id"])
            sent += 1
        except Exception:
            failed += 1
        await asyncio.sleep(0.04)
    await state.clear()
    await status.edit_text(f"📢 Yuborish yakunlandi.\n✅ Yetkazildi: {sent}\n❌ Xatolik: {failed}")

# -------------------- Qidiruv va katalog --------------------
@dp.message(F.text == "🔎 Anime qidirish")
async def search_prompt(message: Message, state: FSMContext):
    if not await require_subscription(message):
        return
    await state.set_state("search")
    await message.answer("🔎 Anime nomini yoki kodini yuboring. Bekor qilish: /cancel")

@dp.message(F.text == "🔥 Mashhur animelar")
async def popular(message: Message):
    if not await require_subscription(message):
        return
    with closing(db()) as con:
        rows = con.execute(
            "SELECT code,title,SUM(views) views FROM anime GROUP BY code,title ORDER BY views DESC LIMIT 10"
        ).fetchall()
    if not rows:
        await message.answer("Hozircha anime mavjud emas.")
        return
    text = "🔥 <b>Eng mashhur animelar</b>\n\n" + "\n".join(
        f"🎬 <b>{r['title']}</b> — kod: <code>{r['code']}</code> | ko'rish: {r['views']}"
        for r in rows
    )
    await message.answer(text)

@dp.message(F.text == "🆕 So'nggi qo'shilganlar")
async def latest(message: Message):
    if not await require_subscription(message):
        return
    with closing(db()) as con:
        rows = con.execute("SELECT code,title,added_at FROM anime ORDER BY id DESC LIMIT 10").fetchall()
    if not rows:
        await message.answer("Hozircha anime mavjud emas.")
        return
    await message.answer("🆕 <b>So'nggi qo'shilgan animelar</b>\n\n" + "\n".join(
        f"🎞 {r['title']} — kod: <code>{r['code']}</code>" for r in rows
    ))

@dp.message(F.text == "📚 Kategoriyalar")
async def categories(message: Message):
    if not await require_subscription(message):
        return
    with closing(db()) as con:
        rows = con.execute("SELECT DISTINCT category FROM anime ORDER BY category").fetchall()
    if not rows:
        await message.answer("📭 Kategoriyalar hali mavjud emas.")
        return
    buttons = [[InlineKeyboardButton(text=f"📁 {r['category']}", callback_data="cat:" + r["category"])]
               for r in rows]
    await message.answer("📚 <b>Kategoriyani tanlang:</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@dp.callback_query(F.data.startswith("cat:"))
async def category_items(call: CallbackQuery):
    category = call.data[4:]
    with closing(db()) as con:
        rows = con.execute("SELECT code,title FROM anime WHERE category=? GROUP BY code,title ORDER BY id DESC LIMIT 30",
                           (category,)).fetchall()
    if rows:
        await call.message.answer(f"📁 <b>{category}</b>\n\n" + "\n".join(
            f"🎬 {r['title']} — <code>{r['code']}</code>" for r in rows))
    else:
        await call.message.answer("Bu kategoriyada anime topilmadi.")
    await call.answer()

@dp.message(F.text, lambda m: m.text and not m.text.startswith("/"))
async def text_router(message: Message, state: FSMContext):
    current = await state.get_state()
    if current == "search":
        if not await require_subscription(message):
            return
        await state.clear()
        query = message.text.strip()
        if query.isdigit():
            await send_anime_list(message, query)
            return
        with closing(db()) as con:
            rows = con.execute(
                "SELECT code,title FROM anime WHERE title LIKE ? GROUP BY code,title ORDER BY id DESC LIMIT 20",
                (f"%{query}%",)
            ).fetchall()
        if rows:
            await message.answer("🔎 <b>Qidiruv natijalari:</b>\n\n" + "\n".join(
                f"🎬 {r['title']} — kod: <code>{r['code']}</code>" for r in rows))
        else:
            await message.answer("😕 Hech narsa topilmadi.")
        return

    if current is not None:
        return
    if not await require_subscription(message):
        return
    if message.text.strip().isdigit():
        await send_anime_list(message, message.text.strip())
    else:
        await message.answer("🤔 Men bu buyruqni tushunmadim. Anime kodini yuboring yoki menyudan tanlang.")


# -------------------- Web-server va ishga tushirish --------------------
async def health(request):
    return web.json_response({"status": "ok", "bot": "ANIMELAR"})

async def run_web_server():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    log.info("Web-server ishga tushdi: 0.0.0.0:%s", PORT)
    return runner

async def run_bot():
    init_db()
    log.info("ANIMELAR bot ishga tushmoqda...")
    await dp.start_polling(bot)

async def main():
    runner = await run_web_server()
    try:
        await run_bot()
    finally:
        await runner.cleanup()
        await bot.session.close()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        log.info("ANIMELAR to'xtatildi.")
    except Exception:
        log.exception("Bot ishida kutilmagan xatolik")
        raise
