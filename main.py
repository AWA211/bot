import os
import aiosqlite
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from aiogram import Bot, Dispatcher
from aiogram.types import Update, Message, WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart

BOT_TOKEN = os.getenv("BOT_TOKEN")
TARGET_USER_ID = int(os.getenv("TARGET_USER_ID", "0"))
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

DB_PATH = "messages.db"
MAX_MESSAGES = 1000

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tg_message_id INTEGER,
                sender_id INTEGER,
                sender_name TEXT,
                text TEXT,
                date INTEGER
            )
        """)
        await db.commit()


async def trim_db(db):
    await db.execute(f"""
        DELETE FROM messages
        WHERE id NOT IN (
            SELECT id FROM messages ORDER BY date DESC, id DESC LIMIT {MAX_MESSAGES}
        )
    """)


async def save_message(msg: Message):
    content = msg.text or msg.caption or f"[{msg.content_type}]"
    sender_name = msg.from_user.full_name if msg.from_user else "Unknown"
    sender_id = msg.from_user.id if msg.from_user else 0

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO messages (tg_message_id, sender_id, sender_name, text, date) VALUES (?, ?, ?, ?, ?)",
            (msg.message_id, sender_id, sender_name, content, int(msg.date.timestamp())),
        )
        await trim_db(db)
        await db.commit()


@dp.message(CommandStart())
async def cmd_start(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Открыть историю чата",
            web_app=WebAppInfo(url=f"{RENDER_EXTERNAL_URL}/")
        )
    ]])
    await message.answer("Нажмите кнопку ниже, чтобы открыть Mini App:", reply_markup=kb)


@dp.business_message()
async def handle_business_message(message: Message):
    if TARGET_USER_ID and message.chat.id != TARGET_USER_ID:
        return
    await save_message(message)


@dp.edited_business_message()
async def handle_edited_business_message(message: Message):
    if TARGET_USER_ID and message.chat.id != TARGET_USER_ID:
        return
    content = message.text or message.caption or f"[{message.content_type}]"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE messages SET text = ? WHERE tg_message_id = ?",
            (f"{content} (ред.)", message.message_id),
        )
        await db.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if RENDER_EXTERNAL_URL:
        await bot.set_webhook(
            url=f"{RENDER_EXTERNAL_URL}/webhook",
            allowed_updates=["message", "business_message", "edited_business_message"],
            drop_pending_updates=True,
        )
    yield
    await bot.session.close()


app = FastAPI(lifespan=lifespan)


@app.post("/webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    update = Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}


@app.post("/api/import")
async def import_history(request: Request):
    """Принимает массив из последних 1000 сообщений из result.json."""
    items = await request.json()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM messages")
        for m in items[-MAX_MESSAGES:]:
            await db.execute(
                "INSERT INTO messages (tg_message_id, sender_id, sender_name, text, date) VALUES (?, ?, ?, ?, ?)",
                (
                    int(m.get("tg_message_id", 0)),
                    int(m.get("sender_id", 0)),
                    str(m.get("sender_name", "Unknown")),
                    str(m.get("text", "")),
                    int(m.get("date", 0)),
                ),
            )
        await trim_db(db)
        await db.commit()
    return {"ok": True, "imported": len(items[-MAX_MESSAGES:])}


@app.get("/api/messages")
async def get_messages():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT sender_id, sender_name, text, date FROM messages ORDER BY date ASC, id ASC LIMIT {MAX_MESSAGES}"
        )
        rows = await cursor.fetchall()
        return JSONResponse([dict(row) for row in rows])


@app.get("/", response_class=HTMLResponse)
async def mini_app():
    return f"""
    <!DOCTYPE html>
    <html lang="ru">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>История чата</title>
        <script src="https://telegram.org/js/telegram-web-app.js"></script>
        <style>
            body {{
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                background: var(--tg-theme-bg-color, #18222d);
                color: var(--tg-theme-text-color, #ffffff);
                margin: 0; padding: 12px;
            }}
            .toolbar {{
                display: flex; justify-content: space-between; align-items: center;
                margin-bottom: 12px; padding-bottom: 8px;
                border-bottom: 1px solid rgba(255,255,255,0.1);
            }}
            .btn {{
                background: var(--tg-theme-button-color, #2b5278);
                color: var(--tg-theme-button-text-color, #fff);
                border: none; padding: 6px 12px; border-radius: 8px;
                font-size: 13px; cursor: pointer;
            }}
            #chat {{ display: flex; flex-direction: column; gap: 8px; }}
            .msg {{
                max-width: 80%; padding: 8px 12px; border-radius: 12px;
                background: var(--tg-theme-secondary-bg-color, #22303c);
                align-self: flex-start; word-wrap: break-word;
            }}
            .msg.mine {{
                background: var(--tg-theme-button-color, #2b5278);
                align-self: flex-end;
            }}
            .author {{ font-size: 11px; opacity: 0.7; margin-bottom: 3px; }}
            .time {{ font-size: 10px; opacity: 0.5; text-align: right; margin-top: 4px; }}
        </style>
    </head>
    <body>
        <div class="toolbar">
            <span id="count" style="font-size:13px;opacity:0.7;">Загрузка...</span>
            <label class="btn">
                📥 Загрузить result.json
                <input type="file" id="fileInput" accept=".json" style="display:none;">
            </label>
        </div>
        <div id="chat"></div>

        <script>
            const tg = window.Telegram.WebApp;
            tg.expand();
            const targetId = {TARGET_USER_ID};

            function extractText(m) {{
                if (typeof m.text === 'string' && m.text.length) return m.text;
                if (Array.isArray(m.text)) {{
                    const joined = m.text.map(p => typeof p === 'string' ? p : (p.text || '')).join('');
                    if (joined.length) return joined;
                }}
                return m.media_type ? `[${{m.media_type}}]` : '[сообщение]';
            }}

            document.getElementById('fileInput').addEventListener('change', async (e) => {{
                const file = e.target.files[0];
                if (!file) return;
                document.getElementById('count').textContent = 'Импорт...';
                try {{
                    const raw = JSON.parse(await file.text());
                    const msgs = (raw.messages || [])
                        .filter(m => m.type === 'message')
                        .slice(-1000)
                        .map(m => ({{
                            tg_message_id: m.id || 0,
                            sender_id: parseInt(String(m.from_id || '0').replace(/\\D/g, ''), 10) || 0,
                            sender_name: m.from || 'Unknown',
                            text: extractText(m),
                            date: parseInt(m.date_unixtime || '0', 10)
                        }}));

                    await fetch('/api/import', {{
                        method: 'POST',
                        headers: {{ 'Content-Type': 'application/json' }},
                        body: JSON.stringify(msgs)
                    }});
                    await loadMessages();
                }} catch (err) {{
                    alert('Ошибка чтения файла: ' + err.message);
                }}
            }});

            async function loadMessages() {{
                const res = await fetch('/api/messages');
                const data = await res.json();
                document.getElementById('count').textContent = `Сообщений: ${{data.length}}`;
                const chat = document.getElementById('chat');
                chat.innerHTML = '';
                if (!data.length) {{
                    chat.innerHTML = '<p style="opacity:0.6;text-align:center;">Сообщений пока нет</p>';
                    return;
                }}
                data.forEach(m => {{
                    const div = document.createElement('div');
                    const isMine = m.sender_id !== targetId;
                    div.className = 'msg' + (isMine ? ' mine' : '');
                    const time = new Date(m.date * 1000).toLocaleString([], {{
                        day: '2-digit', month: '2-digit', hour: '2-digit', minute:'2-digit'
                    }});
                    div.innerHTML = `
                        <div class="author">${{m.sender_name}}</div>
                        <div>${{m.text.replace(/</g, '&lt;')}}</div>
                        <div class="time">${{time}}</div>
                    `;
                    chat.appendChild(div);
                }});
            }}

            loadMessages();
            setInterval(loadMessages, 3000);
        </script>
    </body>
    </html>
    """
