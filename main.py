import os
import asyncpg
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from aiogram import Bot, Dispatcher, F
from aiogram.types import Update, Message, WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

MAX_MESSAGES = 1000

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()
pool: asyncpg.Pool | None = None


async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL)
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                chat_id BIGINT PRIMARY KEY,
                username TEXT,
                name TEXT,
                chat_type TEXT DEFAULT 'private'
            )
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                chat_id BIGINT,
                tg_message_id BIGINT,
                sender_id BIGINT,
                sender_name TEXT,
                text TEXT,
                date BIGINT
            )
        """)
        await conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_chat_date ON messages (chat_id, date DESC, id DESC)")


async def trim_db(conn, chat_id: int):
    await conn.execute("""
        DELETE FROM messages
        WHERE chat_id = $1 AND id NOT IN (
            SELECT id FROM messages WHERE chat_id = $1 ORDER BY date DESC, id DESC LIMIT $2
        )
    """, chat_id, MAX_MESSAGES)


async def save_message(msg: Message):
    chat_id = msg.chat.id
    chat_type = msg.chat.type
    chat_name = msg.chat.title or msg.chat.full_name or msg.chat.username or str(chat_id)
    chat_username = msg.chat.username.lower() if msg.chat.username else None

    content = msg.text or msg.caption or f"[{msg.content_type}]"
    if msg.from_user:
        sender_id = msg.from_user.id
        sender_name = msg.from_user.full_name
    else:
        sender_id = chat_id
        sender_name = chat_name

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO chats (chat_id, username, name, chat_type)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (chat_id) DO UPDATE
            SET username = COALESCE(EXCLUDED.username, chats.username),
                name = EXCLUDED.name,
                chat_type = EXCLUDED.chat_type
        """, chat_id, chat_username, chat_name, chat_type)

        await conn.execute("""
            INSERT INTO messages (chat_id, tg_message_id, sender_id, sender_name, text, date)
            VALUES ($1, $2, $3, $4, $5, $6)
        """, chat_id, msg.message_id, sender_id, sender_name, content, int(msg.date.timestamp()))

        await trim_db(conn, chat_id)


async def update_edited_message(msg: Message):
    content = msg.text or msg.caption or f"[{msg.content_type}]"
    async with pool.acquire() as conn:
        await conn.execute("""
            UPDATE messages SET text = $1
            WHERE chat_id = $2 AND tg_message_id = $3
        """, f"{content} (ред.)", msg.chat.id, msg.message_id)


# --- Команды бота ---

@dp.message(CommandStart(), F.chat.type == "private")
async def cmd_start(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Открыть все чаты",
            web_app=WebAppInfo(url=f"{RENDER_EXTERNAL_URL}/")
        )
    ]])
    await message.answer(
        "Все личные чаты (через Business) и группы, куда добавлен бот, сохраняются автоматически в PostgreSQL.",
        reply_markup=kb,
    )


# --- Перехват всех чатов ---

@dp.business_message()
async def handle_business_message(message: Message):
    await save_message(message)


@dp.edited_business_message()
async def handle_edited_business_message(message: Message):
    await update_edited_message(message)


@dp.message(F.chat.type.in_({"group", "supergroup"}))
async def handle_group_message(message: Message):
    await save_message(message)


@dp.edited_message(F.chat.type.in_({"group", "supergroup"}))
async def handle_edited_group_message(message: Message):
    await update_edited_message(message)


@dp.channel_post()
async def handle_channel_post(message: Message):
    await save_message(message)


@dp.edited_channel_post()
async def handle_edited_channel_post(message: Message):
    await update_edited_message(message)


# --- FastAPI ---

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if RENDER_EXTERNAL_URL:
        await bot.set_webhook(
            url=f"{RENDER_EXTERNAL_URL}/webhook",
            allowed_updates=[
                "message", "edited_message",
                "channel_post", "edited_channel_post",
                "business_message", "edited_business_message"
            ],
            drop_pending_updates=True,
        )
    yield
    if pool:
        await pool.close()
    await bot.session.close()


app = FastAPI(lifespan=lifespan)


@app.post("/webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    update = Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}


@app.get("/api/chats")
async def get_chats():
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT c.chat_id, c.username, c.name, c.chat_type,
                   COALESCE(MAX(m.date), 0) AS last_date
            FROM chats c
            LEFT JOIN messages m ON c.chat_id = m.chat_id
            GROUP BY c.chat_id, c.username, c.name, c.chat_type
            ORDER BY last_date DESC
        """)
        return JSONResponse([dict(r) for r in rows])


@app.get("/api/messages")
async def get_messages(chat_id: int):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT sender_id, sender_name, text, date
            FROM messages
            WHERE chat_id = $1
            ORDER BY date ASC, id ASC
            LIMIT $2
        """, chat_id, MAX_MESSAGES)
        return JSONResponse([dict(r) for r in rows])


@app.post("/api/import")
async def import_history(request: Request):
    payload = await request.json()
    chat_id = int(payload.get("chat_id", 0))
    chat_name = str(payload.get("chat_name", f"ID {chat_id}"))
    chat_type = str(payload.get("chat_type", "private"))
    items = payload.get("messages", [])

    if not chat_id:
        return JSONResponse({"ok": False, "error": "В файле не найден ID чата"}, status_code=400)

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO chats (chat_id, name, chat_type)
            VALUES ($1, $2, $3)
            ON CONFLICT (chat_id) DO UPDATE SET name = EXCLUDED.name
        """, chat_id, chat_name, chat_type)

        await conn.execute("DELETE FROM messages WHERE chat_id = $1", chat_id)
        records = [
            (
                chat_id,
                int(m.get("tg_message_id", 0)),
                int(m.get("sender_id", 0)),
                str(m.get("sender_name", "Unknown")),
                str(m.get("text", "")),
                int(m.get("date", 0)),
            )
            for m in items[-MAX_MESSAGES:]
        ]
        if records:
            await conn.executemany("""
                INSERT INTO messages (chat_id, tg_message_id, sender_id, sender_name, text, date)
                VALUES ($1, $2, $3, $4, $5, $6)
            """, records)
        await trim_db(conn, chat_id)

    return {"ok": True, "chat_id": chat_id, "chat_name": chat_name, "imported": len(records)}


@app.get("/", response_class=HTMLResponse)
async def mini_app():
    return """
    <!DOCTYPE html>
    <html lang="ru">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Все чаты</title>
        <script src="https://telegram.org/js/telegram-web-app.js"></script>
        <style>
            body {
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                background: var(--tg-theme-bg-color, #18222d);
                color: var(--tg-theme-text-color, #ffffff);
                margin: 0; padding: 12px;
            }
            .toolbar {
                display: flex; gap: 8px; align-items: center; flex-wrap: wrap;
                margin-bottom: 12px; padding-bottom: 8px;
                border-bottom: 1px solid rgba(255,255,255,0.1);
            }
            select {
                flex: 1; min-width: 140px; padding: 7px 10px; border-radius: 8px;
                background: var(--tg-theme-secondary-bg-color, #22303c);
                color: var(--tg-theme-text-color, #fff); border: 1px solid rgba(255,255,255,0.15);
                font-size: 14px;
            }
            .btn {
                background: var(--tg-theme-button-color, #2b5278);
                color: var(--tg-theme-button-text-color, #fff);
                border: none; padding: 7px 12px; border-radius: 8px;
                font-size: 13px; cursor: pointer; white-space: nowrap;
            }
            #status { font-size: 12px; opacity: 0.7; margin-bottom: 10px; }
            #chat { display: flex; flex-direction: column; gap: 8px; }
            .msg {
                max-width: 80%; padding: 8px 12px; border-radius: 12px;
                background: var(--tg-theme-secondary-bg-color, #22303c);
                align-self: flex-start; word-wrap: break-word;
            }
            .msg.mine {
                background: var(--tg-theme-button-color, #2b5278);
                align-self: flex-end;
            }
            .author { font-size: 11px; opacity: 0.7; margin-bottom: 3px; }
            .time { font-size: 10px; opacity: 0.5; text-align: right; margin-top: 4px; }
        </style>
    </head>
    <body>
        <div class="toolbar">
            <select id="chatSelect"></select>
            <label class="btn">
                📥 Загрузить JSON
                <input type="file" id="fileInput" accept=".json" style="display:none;">
            </label>
        </div>
        <div id="status">Загрузка...</div>
        <div id="chat"></div>

        <script>
            const tg = window.Telegram.WebApp;
            tg.expand();
            const myId = tg.initDataUnsafe?.user?.id || null;

            let currentChatId = null;

            function typeIcon(t) {
                if (t === 'group' || t === 'supergroup') return '👥 ';
                if (t === 'channel') return '📢 ';
                return '👤 ';
            }

            function extractText(m) {
                if (typeof m.text === 'string' && m.text.length) return m.text;
                if (Array.isArray(m.text)) {
                    const joined = m.text.map(p => typeof p === 'string' ? p : (p.text || '')).join('');
                    if (joined.length) return joined;
                }
                return m.media_type ? `[${m.media_type}]` : '[сообщение]';
            }

            async function loadChats(selectId = null) {
                const res = await fetch('/api/chats');
                const chats = await res.json();
                const sel = document.getElementById('chatSelect');
                const prev = selectId || currentChatId;
                sel.innerHTML = '';

                if (!chats.length) {
                    sel.innerHTML = '<option value="">Нет чатов</option>';
                    currentChatId = null;
                    document.getElementById('status').textContent = 'Жду новые сообщения или result.json';
                    document.getElementById('chat').innerHTML = '';
                    return;
                }

                chats.forEach(c => {
                    const opt = document.createElement('option');
                    opt.value = c.chat_id;
                    opt.textContent = typeIcon(c.chat_type) + c.name + (c.username ? ` (@${c.username})` : '');
                    sel.appendChild(opt);
                });

                if (prev && chats.some(c => String(c.chat_id) === String(prev))) {
                    sel.value = prev;
                }
                currentChatId = parseInt(sel.value, 10);
                await loadMessages();
            }

            async function loadMessages() {
                if (!currentChatId) return;
                const res = await fetch(`/api/messages?chat_id=${currentChatId}`);
                const data = await res.json();
                document.getElementById('status').textContent = `Сообщений: ${data.length}`;
                const chat = document.getElementById('chat');
                chat.innerHTML = '';
                if (!data.length) {
                    chat.innerHTML = '<p style="opacity:0.6;text-align:center;">Сообщений пока нет</p>';
                    return;
                }
                data.forEach(m => {
                    const div = document.createElement('div');
                    const isMine = myId ? (m.sender_id === myId) : (m.sender_id !== currentChatId);
                    div.className = 'msg' + (isMine ? ' mine' : '');
                    const time = new Date(m.date * 1000).toLocaleString([], {
                        day: '2-digit', month: '2-digit', hour: '2-digit', minute:'2-digit'
                    });
                    div.innerHTML = `
                        <div class="author">${m.sender_name}</div>
                        <div>${m.text.replace(/</g, '&lt;')}</div>
                        <div class="time">${time}</div>
                    `;
                    chat.appendChild(div);
                });
            }

            document.getElementById('chatSelect').addEventListener('change', (e) => {
                currentChatId = parseInt(e.target.value, 10);
                loadMessages();
            });

            document.getElementById('fileInput').addEventListener('change', async (e) => {
                const file = e.target.files[0];
                if (!file) return;
                document.getElementById('status').textContent = 'Импорт...';
                try {
                    const raw = JSON.parse(await file.text());
                    if (!raw.id) throw new Error('В файле нет поля id');

                    const msgs = (raw.messages || [])
                        .filter(m => m.type === 'message')
                        .slice(-1000)
                        .map(m => ({
                            tg_message_id: m.id || 0,
                            sender_id: parseInt(String(m.from_id || '0').replace(/\D/g, ''), 10) || 0,
                            sender_name: m.from || 'Unknown',
                            text: extractText(m),
                            date: parseInt(m.date_unixtime || '0', 10)
                        }));

                    const res = await fetch('/api/import', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            chat_id: raw.id,
                            chat_name: raw.name || `ID ${raw.id}`,
                            chat_type: raw.type === 'personal_chat' ? 'private' : 'supergroup',
                            messages: msgs
                        })
                    });
                    const result = await res.json();
                    if (!result.ok) throw new Error(result.error || 'Ошибка импорта');

                    await loadChats(result.chat_id);
                    document.getElementById('status').textContent = `✅ Загружено ${result.imported} сообщений для ${result.chat_name}`;
                } catch (err) {
                    alert('Ошибка: ' + err.message);
                } finally {
                    e.target.value = '';
                }
            });

            loadChats();
            setInterval(() => { if (currentChatId) loadMessages(); }, 3000);
        </script>
    </body>
    </html>
    """
