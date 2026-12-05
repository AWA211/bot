import os
import aiosqlite
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from aiogram import Bot, Dispatcher, F
from aiogram.types import Update, Message, WebAppInfo, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.filters import CommandStart, Command

BOT_TOKEN = os.getenv("BOT_TOKEN")
RENDER_EXTERNAL_URL = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")

DB_PATH = "messages.db"
MAX_MESSAGES = 1000

bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS chats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER UNIQUE,
                username TEXT UNIQUE,
                name TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                tg_message_id INTEGER,
                sender_id INTEGER,
                sender_name TEXT,
                text TEXT,
                date INTEGER
            )
        """)
        await db.commit()


async def trim_db(db, chat_id: int):
    await db.execute(f"""
        DELETE FROM messages
        WHERE chat_id = ? AND id NOT IN (
            SELECT id FROM messages WHERE chat_id = ? ORDER BY date DESC, id DESC LIMIT {MAX_MESSAGES}
        )
    """, (chat_id, chat_id))


async def is_tracked_and_sync(chat_id: int, username: str | None, full_name: str) -> bool:
    """Проверяет, отслеживается ли чат, и обновляет его ID/имя в базе."""
    uname = username.lower() if username else None
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT id, chat_id, username FROM chats WHERE chat_id = ? OR (username IS NOT NULL AND username = ?)",
            (chat_id, uname),
        )
        rows = await cursor.fetchall()
        if not rows:
            return False

        # Если были отдельные записи (по username и по chat_id из JSON), объединяем их
        if len(rows) > 1:
            await db.execute("DELETE FROM chats WHERE username = ? AND chat_id IS NULL", (uname,))

        await db.execute(
            "UPDATE chats SET chat_id = ?, username = COALESCE(?, username), name = ? WHERE chat_id = ? OR username = ?",
            (chat_id, uname, full_name, chat_id, uname),
        )
        await db.commit()
        return True


async def save_message(msg: Message):
    chat_id = msg.chat.id
    content = msg.text or msg.caption or f"[{msg.content_type}]"
    sender_name = msg.from_user.full_name if msg.from_user else "Unknown"
    sender_id = msg.from_user.id if msg.from_user else 0

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO messages (chat_id, tg_message_id, sender_id, sender_name, text, date) VALUES (?, ?, ?, ?, ?, ?)",
            (chat_id, msg.message_id, sender_id, sender_name, content, int(msg.date.timestamp())),
        )
        await trim_db(db, chat_id)
        await db.commit()


# --- Команды бота ---

@dp.message(CommandStart())
async def cmd_start(message: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Открыть историю чатов",
            web_app=WebAppInfo(url=f"{RENDER_EXTERNAL_URL}/")
        )
    ]])
    await message.answer(
        "Отправьте мне `@username` человека, чтобы начать сохранять переписку с ним.\n\n"
        "Команды:\n"
        "• `/list` — список отслеживаемых\n"
        "• `/del @username` — убрать из списка",
        parse_mode="Markdown",
        reply_markup=kb,
    )


@dp.message(Command("list"))
async def cmd_list(message: Message):
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT name, username, chat_id FROM chats ORDER BY id DESC")
        rows = await cursor.fetchall()
    if not rows:
        await message.answer("Список пока пуст. Отправьте `@username`, чтобы добавить.", parse_mode="Markdown")
        return
    lines = []
    for name, uname, cid in rows:
        u_str = f"@{uname}" if uname else f"ID {cid}"
        lines.append(f"• {name or u_str} ({u_str})")
    await message.answer("Отслеживаемые чаты:\n" + "\n".join(lines))


@dp.message(Command("del"))
async def cmd_del(message: Message):
    parts = (message.text or "").split()
    if len(parts) < 2:
        await message.answer("Напишите так: `/del @username`", parse_mode="Markdown")
        return
    uname = parts[1].lstrip("@").lower()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM chats WHERE username = ?", (uname,))
        await db.commit()
    await message.answer(f"Пользователь @{uname} удалён из отслеживания.")


@dp.message(F.text.startswith("@"))
async def add_username(message: Message):
    uname = message.text.strip().split()[0].lstrip("@").lower()
    if not uname:
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR IGNORE INTO chats (username, name) VALUES (?, ?)",
            (uname, f"@{uname}"),
        )
        await db.commit()
    await message.answer(f"✅ Добавил @{uname}. Все новые сообщения в этом чате будут сохраняться в Mini App.")


# --- Перехват бизнес-сообщений ---

@dp.business_message()
async def handle_business_message(message: Message):
    full_name = message.chat.full_name or message.chat.username or str(message.chat.id)
    if await is_tracked_and_sync(message.chat.id, message.chat.username, full_name):
        await save_message(message)


@dp.edited_business_message()
async def handle_edited_business_message(message: Message):
    full_name = message.chat.full_name or message.chat.username or str(message.chat.id)
    if not await is_tracked_and_sync(message.chat.id, message.chat.username, full_name):
        return
    content = message.text or message.caption or f"[{message.content_type}]"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE messages SET text = ? WHERE chat_id = ? AND tg_message_id = ?",
            (f"{content} (ред.)", message.chat.id, message.message_id),
        )
        await db.commit()


# --- FastAPI ---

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


@app.get("/api/chats")
async def get_chats():
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT chat_id, username, name FROM chats WHERE chat_id IS NOT NULL ORDER BY id DESC"
        )
        rows = await cursor.fetchall()
        return JSONResponse([dict(row) for row in rows])


@app.get("/api/messages")
async def get_messages(chat_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            f"SELECT sender_id, sender_name, text, date FROM messages WHERE chat_id = ? ORDER BY date ASC, id ASC LIMIT {MAX_MESSAGES}",
            (chat_id,),
        )
        rows = await cursor.fetchall()
        return JSONResponse([dict(row) for row in rows])


@app.post("/api/import")
async def import_history(request: Request):
    """Автоматически привязывает result.json к нужному пользователю по chat_id из файла."""
    payload = await request.json()
    chat_id = int(payload.get("chat_id", 0))
    chat_name = str(payload.get("chat_name", f"ID {chat_id}"))
    items = payload.get("messages", [])

    if not chat_id:
        return JSONResponse({"ok": False, "error": "В файле не найден ID чата"}, status_code=400)

    async with aiosqlite.connect(DB_PATH) as db:
        # Создаём или обновляем чат (он автоматически становится отслеживаемым)
        await db.execute(
            "INSERT INTO chats (chat_id, name) VALUES (?, ?) ON CONFLICT(chat_id) DO UPDATE SET name = excluded.name",
            (chat_id, chat_name),
        )
        # Обновляем историю именно для этого пользователя
        await db.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
        for m in items[-MAX_MESSAGES:]:
            await db.execute(
                "INSERT INTO messages (chat_id, tg_message_id, sender_id, sender_name, text, date) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    chat_id,
                    int(m.get("tg_message_id", 0)),
                    int(m.get("sender_id", 0)),
                    str(m.get("sender_name", "Unknown")),
                    str(m.get("text", "")),
                    int(m.get("date", 0)),
                ),
            )
        await trim_db(db, chat_id)
        await db.commit()

    return {"ok": True, "chat_id": chat_id, "chat_name": chat_name, "imported": len(items[-MAX_MESSAGES:])}


@app.get("/", response_class=HTMLResponse)
async def mini_app():
    return """
    <!DOCTYPE html>
    <html lang="ru">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>История чатов</title>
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

            let currentChatId = null;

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
                    document.getElementById('status').textContent = 'Отправьте @username боту или загрузите result.json';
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
                    const isMine = m.sender_id !== currentChatId;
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
                    if (!raw.id) throw new Error('Это не файл экспорта личного чата (нет поля id)');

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
            setInterval(() => { if (currentChatId) loadMessages(); }, 3000);
        </script>
    </body>
    </html>
    """
