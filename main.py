import io
import os
import asyncpg
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from aiogram import Bot, Dispatcher, F
from aiogram.types import Update, Message, WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart

BOT_TOKEN = os.getenv("BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

_raw_viewers = os.getenv("ALLOWED_VIEWER_IDS", "")
ALLOWED_VIEWER_IDS = {int(x.strip()) for x in _raw_viewers.split(",") if x.strip().isdigit()}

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
                business_connection_id TEXT
            )
        """)
        await conn.execute("""
            ALTER TABLE chats ADD COLUMN IF NOT EXISTS business_connection_id TEXT
        """)
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id SERIAL PRIMARY KEY,
                chat_id BIGINT,
                tg_message_id BIGINT,
                sender_id BIGINT,
                sender_name TEXT,
                text TEXT,
                date BIGINT,
                media_type TEXT,
                file_id TEXT
            )
        """)
        await conn.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS media_type TEXT")
        await conn.execute("ALTER TABLE messages ADD COLUMN IF NOT EXISTS file_id TEXT")
        await conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_chat_date ON messages (chat_id, date DESC, id DESC)"
        )


async def trim_db(conn, chat_id: int):
    await conn.execute("""
        DELETE FROM messages
        WHERE chat_id = $1 AND id NOT IN (
            SELECT id FROM messages WHERE chat_id = $1 ORDER BY date DESC, id DESC LIMIT $2
        )
    """, chat_id, MAX_MESSAGES)


async def save_message(msg: Message, override_sender_name: str | None = None):
    chat_id = msg.chat.id
    chat_name = msg.chat.full_name or msg.chat.username or str(chat_id)
    chat_username = msg.chat.username.lower() if msg.chat.username else None
    conn_id = msg.business_connection_id

    media_type = None
    file_id = None
    content = ""

    if msg.photo:
        media_type = "photo"
        file_id = msg.photo[-1].file_id
        content = msg.caption or ""
    elif msg.sticker:
        if msg.sticker.is_video:
            media_type = "video_sticker"
            file_id = msg.sticker.file_id
        elif msg.sticker.is_animated:
            # Для анимированных .tgs стикеров берём картинку-превью, если она есть
            if msg.sticker.thumbnail:
                media_type = "sticker"
                file_id = msg.sticker.thumbnail.file_id
            else:
                content = msg.sticker.emoji or "[анимированный стикер]"
        else:
            media_type = "sticker"
            file_id = msg.sticker.file_id
    else:
        content = msg.text or msg.caption or f"[{msg.content_type}]"

    sender_id = msg.from_user.id if msg.from_user else 0
    sender_name = override_sender_name or (msg.from_user.full_name if msg.from_user else "Unknown")

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO chats (chat_id, username, name, business_connection_id)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT (chat_id) DO UPDATE
            SET username = COALESCE(EXCLUDED.username, chats.username),
                name = EXCLUDED.name,
                business_connection_id = COALESCE(EXCLUDED.business_connection_id, chats.business_connection_id)
        """, chat_id, chat_username, chat_name, conn_id)

        await conn.execute("""
            INSERT INTO messages (chat_id, tg_message_id, sender_id, sender_name, text, date, media_type, file_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        """, chat_id, msg.message_id, sender_id, sender_name, content, int(msg.date.timestamp()), media_type, file_id)

        await trim_db(conn, chat_id)


# --- Команда /start ---

@dp.message(CommandStart(), F.chat.type == "private")
async def cmd_start(message: Message):
    if ALLOWED_VIEWER_IDS and message.from_user.id not in ALLOWED_VIEWER_IDS:
        await message.answer("Доступ запрещён.")
        return

    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Открыть чаты",
            web_app=WebAppInfo(url=f"{RENDER_EXTERNAL_URL}/")
        )
    ]])
    await message.answer("Нажмите кнопку ниже, чтобы открыть чаты и отвечать собеседникам:", reply_markup=kb)


# --- Перехват автоматизированных чатов ---

@dp.business_message()
async def handle_business_message(message: Message):
    await save_message(message)


@dp.edited_business_message()
async def handle_edited_business_message(message: Message):
    content = message.text or message.caption or f"[{message.content_type}]"
    async with pool.acquire() as conn:
        await conn.execute("""
            UPDATE messages SET text = $1
            WHERE chat_id = $2 AND tg_message_id = $3
        """, f"{content} (ред.)", message.chat.id, message.message_id)


# --- FastAPI ---

@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    if RENDER_EXTERNAL_URL:
        await bot.set_webhook(
            url=f"{RENDER_EXTERNAL_URL}/webhook",
            allowed_updates=["message", "business_message", "edited_business_message"],
            drop_pending_updates=False,
        )
    yield
    if pool:
        await pool.close()
    await bot.session.close()


app = FastAPI(lifespan=lifespan)


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"status": "ok"}


@app.post("/webhook")
async def telegram_webhook(request: Request):
    data = await request.json()
    update = Update.model_validate(data, context={"bot": bot})
    await dp.feed_update(bot, update)
    return {"ok": True}


@app.get("/api/media/{file_id}")
async def get_media(file_id: str):
    """Проксирует фото и стикеры из Telegram в Mini App."""
    try:
        tg_file = await bot.get_file(file_id)
        buf = io.BytesIO()
        await bot.download_file(tg_file.file_path, destination=buf)
        path = (tg_file.file_path or "").lower()
        if path.endswith(".webp"):
            mime = "image/webp"
        elif path.endswith(".webm"):
            mime = "video/webm"
        elif path.endswith(".png"):
            mime = "image/png"
        else:
            mime = "image/jpeg"
        return Response(
            content=buf.getvalue(),
            media_type=mime,
            headers={"Cache-Control": "public, max-age=86400"},
        )
    except Exception:
        return Response(status_code=404)


@app.get("/api/chats")
async def get_chats():
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT c.chat_id, c.username, c.name,
                   (c.business_connection_id IS NOT NULL) AS can_send,
                   COALESCE(MAX(m.date), 0) AS last_date
            FROM chats c
            LEFT JOIN messages m ON c.chat_id = m.chat_id
            GROUP BY c.chat_id, c.username, c.name, c.business_connection_id
            ORDER BY last_date DESC
        """)
        return JSONResponse([dict(r) for r in rows])


@app.get("/api/messages")
async def get_messages(chat_id: int):
    async with pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT sender_id, sender_name, text, date, media_type, file_id
            FROM messages
            WHERE chat_id = $1
            ORDER BY date ASC, id ASC
            LIMIT $2
        """, chat_id, MAX_MESSAGES)
        return JSONResponse([dict(r) for r in rows])


@app.post("/api/send")
async def send_message_api(request: Request):
    payload = await request.json()
    chat_id = int(payload.get("chat_id", 0))
    text = str(payload.get("text", "")).strip()

    if not chat_id or not text:
        return JSONResponse({"ok": False, "error": "Пустое сообщение"}, status_code=400)

    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT business_connection_id FROM chats WHERE chat_id = $1",
            chat_id,
        )

    conn_id = row["business_connection_id"] if row else None
    if not conn_id:
        return JSONResponse(
            {"ok": False, "error": "Нет связи с чатом. Нужно, чтобы в этом чате прошло хотя бы одно новое сообщение."},
            status_code=400,
        )

    try:
        sent = await bot.send_message(
            chat_id=chat_id,
            text=text,
            business_connection_id=conn_id,
        )
        await save_message(sent, override_sender_name="Вы")
        return {"ok": True}
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"Ошибка Telegram: {e}"}, status_code=500)


@app.post("/api/import")
async def import_history(request: Request):
    payload = await request.json()
    chat_id = int(payload.get("chat_id", 0))
    chat_name = str(payload.get("chat_name", f"ID {chat_id}"))
    items = payload.get("messages", [])

    if not chat_id:
        return JSONResponse({"ok": False, "error": "В файле не найден ID чата"}, status_code=400)

    async with pool.acquire() as conn:
        await conn.execute("""
            INSERT INTO chats (chat_id, name)
            VALUES ($1, $2)
            ON CONFLICT (chat_id) DO UPDATE SET name = EXCLUDED.name
        """, chat_id, chat_name)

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
        <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
        <title>Чаты</title>
        <script src="https://telegram.org/js/telegram-web-app.js"></script>
        <style>
            * { box-sizing: border-box; }
            html, body {
                height: 100%; margin: 0; padding: 0;
                font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
                background: var(--tg-theme-bg-color, #18222d);
                color: var(--tg-theme-text-color, #ffffff);
                display: flex; flex-direction: column; overflow: hidden;
            }
            .header {
                padding: 10px 12px 8px;
                border-bottom: 1px solid rgba(255,255,255,0.1);
                background: var(--tg-theme-bg-color, #18222d);
                flex-shrink: 0;
            }
            .toolbar { display: flex; gap: 8px; align-items: center; }
            select {
                flex: 1; min-width: 120px; padding: 7px 10px; border-radius: 8px;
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
            #status { font-size: 11px; opacity: 0.65; margin-top: 6px; }
            #chat {
                flex: 1; overflow-y: auto; padding: 12px;
                display: flex; flex-direction: column; gap: 8px;
            }
            .msg {
                max-width: 82%; padding: 8px 12px; border-radius: 12px;
                background: var(--tg-theme-secondary-bg-color, #22303c);
                align-self: flex-start; word-wrap: break-word; white-space: pre-wrap;
            }
            .msg.owner {
                background: var(--tg-theme-button-color, #2b5278);
                align-self: flex-end;
            }
            .msg.sticker-msg {
                background: transparent;
                padding: 2px 4px;
            }
            .chat-photo {
                max-width: 100%;
                max-height: 280px;
                border-radius: 8px;
                display: block;
                margin-bottom: 4px;
            }
            .chat-sticker {
                width: 140px;
                height: 140px;
                object-fit: contain;
                display: block;
            }
            .author { font-size: 11px; opacity: 0.7; margin-bottom: 3px; }
            .time { font-size: 10px; opacity: 0.5; text-align: right; margin-top: 4px; }
            .input-bar {
                display: flex; gap: 8px; padding: 8px 12px;
                border-top: 1px solid rgba(255,255,255,0.1);
                background: var(--tg-theme-bg-color, #18222d);
                flex-shrink: 0;
            }
            #msgInput {
                flex: 1; padding: 10px 12px; border-radius: 20px;
                border: 1px solid rgba(255,255,255,0.15);
                background: var(--tg-theme-secondary-bg-color, #22303c);
                color: var(--tg-theme-text-color, #fff);
                font-size: 15px; outline: none;
            }
            #sendBtn {
                padding: 0 16px; border-radius: 20px; border: none;
                background: var(--tg-theme-button-color, #2b5278);
                color: var(--tg-theme-button-text-color, #fff);
                font-size: 15px; font-weight: 600; cursor: pointer;
            }
            #sendBtn:disabled { opacity: 0.5; }
        </style>
    </head>
    <body>
        <div class="header">
            <div class="toolbar">
                <select id="chatSelect"></select>
                <label class="btn">
                    📥 JSON
                    <input type="file" id="fileInput" accept=".json" style="display:none;">
                </label>
            </div>
            <div id="status">Загрузка...</div>
        </div>

        <div id="chat"></div>

        <div class="input-bar">
            <input type="text" id="msgInput" placeholder="Написать сообщение..." autocomplete="off">
            <button id="sendBtn">➤</button>
        </div>

        <script>
            const tg = window.Telegram.WebApp;
            tg.expand();

            let currentChatId = null;
            let lastMessagesJson = "";

            function extractText(m) {
                if (typeof m.text === 'string' && m.text.length) return m.text;
                if (Array.isArray(m.text)) {
                    const joined = m.text.map(p => typeof p === 'string' ? p : (p.text || '')).join('');
                    if (joined.length) return joined;
                }
                return m.media_type ? `[${m.media_type}]` : '[сообщение]';
            }

            function scrollToBottom() {
                const chat = document.getElementById('chat');
                chat.scrollTop = chat.scrollHeight;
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
                    document.getElementById('status').textContent = 'Жду сообщения из автоматизированных чатов';
                    document.getElementById('chat').innerHTML = '';
                    return;
                }

                chats.forEach(c => {
                    const opt = document.createElement('option');
                    opt.value = c.chat_id;
                    opt.textContent = c.name + (c.username ? ` (@${c.username})` : '');
                    sel.appendChild(opt);
                });

                if (prev && chats.some(c => String(c.chat_id) === String(prev))) {
                    sel.value = prev;
                }
                currentChatId = parseInt(sel.value, 10);
                lastMessagesJson = "";
                await loadMessages(true);
            }

            async function loadMessages(forceScroll = false) {
                if (!currentChatId) return;
                const res = await fetch(`/api/messages?chat_id=${currentChatId}`);
                const textRes = await res.text();
                if (textRes === lastMessagesJson && !forceScroll) return;
                lastMessagesJson = textRes;

                const data = JSON.parse(textRes);
                document.getElementById('status').textContent = `Сообщений: ${data.length}`;
                const chat = document.getElementById('chat');
                const wasAtBottom = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 80;

                chat.innerHTML = '';
                if (!data.length) {
                    chat.innerHTML = '<p style="opacity:0.6;text-align:center;">Сообщений пока нет</p>';
                    return;
                }
                data.forEach(m => {
                    const div = document.createElement('div');
                    const isOwner = m.sender_id !== currentChatId;
                    const isSticker = m.media_type === 'sticker' || m.media_type === 'video_sticker';
                    div.className = 'msg' + (isOwner ? ' owner' : '') + (isSticker ? ' sticker-msg' : '');
                    const time = new Date(m.date * 1000).toLocaleString([], {
                        day: '2-digit', month: '2-digit', hour: '2-digit', minute:'2-digit'
                    });

                    let mediaHtml = '';
                    if (m.file_id) {
                        const url = `/api/media/${encodeURIComponent(m.file_id)}`;
                        if (m.media_type === 'photo') {
                            mediaHtml = `<img class="chat-photo" src="${url}" loading="lazy">`;
                        } else if (m.media_type === 'sticker') {
                            mediaHtml = `<img class="chat-sticker" src="${url}" loading="lazy">`;
                        } else if (m.media_type === 'video_sticker') {
                            mediaHtml = `<video class="chat-sticker" src="${url}" autoplay loop muted playsinline></video>`;
                        }
                    }

                    const textHtml = m.text ? `<div>${m.text.replace(/</g, '&lt;')}</div>` : '';
                    div.innerHTML = `
                        <div class="author">${m.sender_name}</div>
                        ${mediaHtml}
                        ${textHtml}
                        <div class="time">${time}</div>
                    `;
                    chat.appendChild(div);
                });

                if (forceScroll || wasAtBottom) scrollToBottom();
            }

            async function sendMessage() {
                const input = document.getElementById('msgInput');
                const btn = document.getElementById('sendBtn');
                const text = input.value.trim();
                if (!text || !currentChatId) return;

                btn.disabled = true;
                try {
                    const res = await fetch('/api/send', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ chat_id: currentChatId, text })
                    });
                    const result = await res.json();
                    if (!result.ok) {
                        alert(result.error || 'Не удалось отправить');
                    } else {
                        input.value = '';
                        await loadMessages(true);
                    }
                } catch (err) {
                    alert('Ошибка сети: ' + err.message);
                } finally {
                    btn.disabled = false;
                    input.focus();
                }
            }

            document.getElementById('sendBtn').addEventListener('click', sendMessage);
            document.getElementById('msgInput').addEventListener('keydown', (e) => {
                if (e.key === 'Enter') sendMessage();
            });

            document.getElementById('chatSelect').addEventListener('change', (e) => {
                currentChatId = parseInt(e.target.value, 10);
                lastMessagesJson = "";
                loadMessages(true);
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
            setInterval(() => { if (currentChatId) loadMessages(false); }, 3000);
        </script>
    </body>
    </html>
    """
