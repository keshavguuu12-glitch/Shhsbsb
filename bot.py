import os, sys, re, time, uuid, threading
from http.server import HTTPServer, BaseHTTPRequestHandler
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton
from pymongo import MongoClient
from bson.objectid import ObjectId

sys.stdout.reconfigure(line_buffering=True)

# ---------- CONFIG (sirf environment variables se) ----------
BOT_TOKEN = os.environ["BOT_TOKEN"]
MONGO_URI = os.environ["MONGO_URI"]
DB_CHANNEL = int(os.environ["DB_CHANNEL"])      # jaise -1001234567890
ADMIN_ID = int(os.environ["ADMIN_ID"])
FORCE_CHANNEL = os.environ.get("FORCE_CHANNEL", "")  # @username (optional)
PORT = int(os.environ.get("PORT", 8080))
PER_PAGE = 6
# ------------------------------------------------------------

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="Markdown")
db = MongoClient(MONGO_URI)["AutoFilterDB"]
files_col, users_col = db["files"], db["users"]
settings_col, queries_col = db["settings"], db["queries"]
files_col.create_index("file_id", unique=True)
files_col.create_index("file_name")
queries_col.create_index("created", expireAfterSeconds=3600)


class Health(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot is live")
    def log_message(self, *a):
        pass


def fmt_size(n):
    if not n:
        return "N/A"
    for u in ["B", "KB", "MB", "GB"]:
        if n < 1024:
            return f"{n:.2f} {u}"
        n /= 1024
    return f"{n:.2f} TB"


def is_subscribed(uid):
    if not FORCE_CHANNEL:
        return True
    try:
        m = bot.get_chat_member(FORCE_CHANNEL, uid)
        return m.status in ("member", "administrator", "creator")
    except Exception as e:
        print(f"[FORCE-SUB ERROR] bot ko channel me admin banao: {e}")
        return False


# 1. Auto-index: DB channel me jo file aaye wo save
@bot.channel_post_handler(content_types=["document", "video", "audio"])
def index_files(m):
    if m.chat.id != DB_CHANNEL:
        return
    media = m.document or m.video or m.audio
    name = getattr(media, "file_name", None) or m.caption or "Untitled"
    files_col.update_one(
        {"file_id": media.file_id},
        {"$set": {"file_name": name, "file_size": fmt_size(media.file_size),
                  "file_type": m.content_type}},
        upsert=True)
    print(f"[INDEXED] {name}")


# 2. /start
@bot.message_handler(commands=["start"])
def start(m):
    users_col.update_one({"user_id": m.from_user.id},
                         {"$set": {"name": m.from_user.first_name}}, upsert=True)
    custom = settings_col.find_one({"key": "start_msg"})
    text = custom["value"] if custom else (
        f"👋 *Namaste {m.from_user.first_name}!*\n\n"
        "🎬 Movie ya series ka naam likh kar bhejo (jaise: Animal, Loki)")
    kb = InlineKeyboardMarkup()
    kb.row(InlineKeyboardButton("⚡ Help", callback_data="help"),
           InlineKeyboardButton("📊 Stats", callback_data="stats"))
    bot.reply_to(m, text, reply_markup=kb)


# 3. Admin commands
@bot.message_handler(commands=["setstart", "total", "broadcast", "delete"])
def admin(m):
    if m.from_user.id != ADMIN_ID:
        return
    cmd, _, arg = m.text.partition(" ")
    cmd, arg = cmd.split("@")[0], arg.strip()
    if cmd == "/setstart":
        if not arg:
            return bot.reply_to(m, "Usage: `/setstart naya message`")
        settings_col.update_one({"key": "start_msg"}, {"$set": {"value": arg}}, upsert=True)
        bot.reply_to(m, "✅ Start message update ho gaya")
    elif cmd == "/total":
        bot.reply_to(m, f"📁 Files: `{files_col.count_documents({})}`\n"
                        f"👤 Users: `{users_col.count_documents({})}`")
    elif cmd == "/delete":
        if not arg:
            return bot.reply_to(m, "Usage: `/delete file name`")
        r = files_col.delete_many({"file_name": {"$regex": re.escape(arg), "$options": "i"}})
        bot.reply_to(m, f"🗑 `{r.deleted_count}` files delete hui")
    elif cmd == "/broadcast":
        if not arg:
            return bot.reply_to(m, "Usage: `/broadcast message`")
        sent = 0
        for u in users_col.find({}):
            try:
                bot.send_message(u["user_id"], arg)
                sent += 1
            except Exception:
                pass
            time.sleep(0.05)  # flood limit se bachne ke liye
        bot.reply_to(m, f"✅ `{sent}` users ko bheja")


# 4. Search + pagination (query DB me save, callback me sirf chhota id)
def build_filter(query):
    words = query.split()
    return {"$and": [{"file_name": {"$regex": re.escape(w), "$options": "i"}} for w in words]}


def show_page(chat_id, msg_id, qid, page):
    q = queries_col.find_one({"_id": qid})
    if not q:
        return bot.edit_message_text("⏳ Result expire ho gaya, dobara search karo.", chat_id, msg_id)
    query = q["query"]
    flt = build_filter(query)
    total = files_col.count_documents(flt)
    if total == 0:
        return bot.edit_message_text(f"❌ `{query}` ki koi file nahi mili.\nSpelling check karo.",
                                     chat_id, msg_id)
    skip = page * PER_PAGE
    kb = InlineKeyboardMarkup()
    for d in files_col.find(flt).skip(skip).limit(PER_PAGE):
        label = f"📁 [{d['file_size']}] {d['file_name']}"
        kb.row(InlineKeyboardButton(label[:60], callback_data=f"get_{d['_id']}"))
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Back", callback_data=f"pg_{qid}_{page-1}"))
    if skip + PER_PAGE < total:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"pg_{qid}_{page+1}"))
    if nav:
        kb.row(*nav)
    bot.edit_message_text(
        f"🍿 *Results:* `{query}`\n📊 Total: `{total}` (Page {page+1})\n\n👇 File par click karo",
        chat_id, msg_id, reply_markup=kb)


@bot.message_handler(func=lambda m: bool(m.text) and not m.text.startswith("/"))
def search(m):
    if not is_subscribed(m.from_user.id):
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton("📢 Join Channel",
                                    url=f"https://t.me/{FORCE_CHANNEL.lstrip('@')}"))
        return bot.reply_to(m, "⚠️ Pehle channel join karo:", reply_markup=kb)
    query = m.text.strip()[:100]
    qid = uuid.uuid4().hex[:8]
    from datetime import datetime
    queries_col.insert_one({"_id": qid, "query": query, "created": datetime.utcnow()})
    status = bot.reply_to(m, f"🔍 Searching `{query}`...")
    show_page(m.chat.id, status.message_id, qid, 0)


# 5. Callbacks
@bot.callback_query_handler(func=lambda c: c.data.startswith("pg_"))
def paginate(c):
    _, qid, page = c.data.split("_")
    bot.answer_callback_query(c.id)
    show_page(c.message.chat.id, c.message.message_id, qid, int(page))


@bot.callback_query_handler(func=lambda c: c.data.startswith("get_"))
def send_file(c):
    d = files_col.find_one({"_id": ObjectId(c.data[4:])})
    if not d:
        return bot.answer_callback_query(c.id, "❌ File nahi mili")
    bot.answer_callback_query(c.id, "📤 Bhej raha hu...")
    cap = f"🎬 *{d['file_name']}*\n📦 `{d['file_size']}`"
    send = {"video": bot.send_video, "audio": bot.send_audio}.get(d["file_type"], bot.send_document)
    send(c.message.chat.id, d["file_id"], caption=cap)


@bot.callback_query_handler(func=lambda c: c.data in ("help", "stats"))
def info(c):
    if c.data == "help":
        bot.answer_callback_query(c.id, "Movie ya series ka naam likh kar bhejo!", show_alert=True)
    else:
        bot.answer_callback_query(c.id, f"Total files: {files_col.count_documents({})}", show_alert=True)


if __name__ == "__main__":
    bot.remove_webhook()
    threading.Thread(target=lambda: HTTPServer(("0.0.0.0", PORT), Health).serve_forever(),
                     daemon=True).start()
    print(">>> Bot running...")
    bot.infinity_polling(timeout=20, long_polling_timeout=20)
  
