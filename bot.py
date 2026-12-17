"""VPN-бот: пробный ключ, оплата CrystalPay (карта/СБП), ключи создаются в панели 3x-ui.

Переменные окружения (или файл .env / env.txt рядом с ботом):
  BOT_TOKEN, CP_LOGIN, CP_SECRET, PANEL_URL, PANEL_USER, PANEL_PASS,
  INBOUND_ID (по умолчанию 1), ADMIN_ID (можно несколько через запятую),
  SUPPORT (ник поддержки), SERVER_HOST (необязательно, IP/домен для ссылки),
  DATA_DIR или DB_PATH (необязательно, где хранить базу)

Установка: pip install -U aiogram aiohttp
"""
import asyncio
import html
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlparse

import aiohttp
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import InlineKeyboardButton as B
from aiogram.types import InlineKeyboardMarkup as KB

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vpn-bot")

# месяцев: (название, цена в рублях, дней доступа)
PLANS = {
    1: ("1 месяц", 100, 30),
    3: ("3 месяца", 250, 90),
    12: ("1 год", 700, 365),
}
TRIAL_DAYS = 3
KEY_NAME = "VPN-Техник"
DIR = Path(__file__).parent

# Читаем .env / env.txt, если они есть. Переменные хостинга имеют приоритет.
for env_name in (".env", "env.txt"):
    env_path = DIR / env_name
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                name, value = line.split("=", 1)
                value = value.strip().strip('"').strip("'")
                os.environ.setdefault(name.strip(), value)
        break

SUPPORT = os.environ.get("SUPPORT", "Am36036").lstrip("@")
REQUIRED_ENV = ["BOT_TOKEN", "CP_LOGIN", "CP_SECRET", "PANEL_URL", "PANEL_USER", "PANEL_PASS", "ADMIN_ID"]

# Папка для базы: DB_PATH, затем DATA_DIR, затем /data (постоянное хранилище), затем папка бота
if os.environ.get("DB_PATH"):
    DB_PATH = Path(os.environ["DB_PATH"])
else:
    data_dir = Path(os.environ.get("DATA_DIR") or ("/data" if Path("/data").is_dir() else DIR))
    data_dir.mkdir(parents=True, exist_ok=True)
    DB_PATH = data_dir / "bot.db"

db = sqlite3.connect(DB_PATH)
db.execute("CREATE TABLE IF NOT EXISTS keys(key TEXT PRIMARY KEY, user INTEGER, kind TEXT, expires REAL)")
db.execute("CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, user INTEGER, created REAL, plan INTEGER)")
db.commit()

dp = Dispatcher()

MENU = KB(inline_keyboard=[
    [B(text="🎁 Попробовать бесплатно", callback_data="trial", style="success")],
    *[[B(text=f"💳 {title}: {price} ₽", callback_data=f"buy:{plan}", style="success")]
      for plan, (title, price, _days) in PLANS.items()],
    [B(text="🔑 Мои ключи", callback_data="my", style="success")],
    [B(text="📖 Как подключиться", callback_data="help", style="success")],
    [B(text="🆘 Поддержка", url=f"https://t.me/{SUPPORT}", style="success")],
])

HELP_TEXT = (
    "📖 <b>Как подключиться к VPN</b>\n\n"
    "1️⃣ Скачайте приложение (подойдёт любое из списка):\n"
    "🤖 <b>Android:</b> Hiddify или v2rayNG (Google Play)\n"
    "🍏 <b>iPhone / iPad:</b> Streisand, V2Box или Happ (App Store)\n"
    "💻 <b>Windows / Mac:</b> Hiddify (hiddify.com) или v2rayN\n\n"
    "2️⃣ Получите ключ в боте: нажмите <b>«🎁 Попробовать бесплатно»</b> или выберите тариф.\n\n"
    "3️⃣ Нажмите на ключ в сообщении бота — он скопируется автоматически. "
    "Ключ начинается с <code>vless://</code>\n\n"
    "4️⃣ Откройте приложение и нажмите <b>«Добавить из буфера обмена»</b> "
    "(или значок <b>«+»</b> → <b>«Импорт из буфера»</b>).\n\n"
    "5️⃣ Выберите добавленный сервер и нажмите кнопку подключения. Готово!\n\n"
    f"Не получается? Напишите в поддержку: @{html.escape(SUPPORT)}"
)
HINT = "\n\n<i>Нажмите на ключ выше, чтобы скопировать его.\nИнструкция: /start → «📖 Как подключиться».</i>"


def fmt_key(key: str) -> str:
    return f"<code>{html.escape(key)}</code>"


# ---------- общие функции ----------

def check_config():
    missing = [name for name in REQUIRED_ENV if not os.environ.get(name)]
    if missing:
        raise SystemExit("Не заполнены переменные окружения: " + ", ".join(missing))


def admin_ids():
    """ADMIN_ID может содержать несколько ID через запятую, точку с запятой или пробел."""
    raw = os.environ.get("ADMIN_ID", "")
    return [int(x) for x in raw.replace(";", ",").replace(" ", ",").split(",") if x.strip().isdigit()]


async def who(bot, user):
    try:
        chat = await bot.get_chat(user)
        name = f"@{chat.username}" if chat.username else (chat.full_name or "")
    except Exception:
        name = ""
    return f"{user} {name}".strip()


async def notify_admin(bot, text):
    for admin in admin_ids():
        try:
            await bot.send_message(admin, html.escape(text))
        except Exception:
            log.exception("Не удалось написать администратору %s", admin)


# ---------- панель 3x-ui ----------

def panel_session():
    return aiohttp.ClientSession(
        cookie_jar=aiohttp.CookieJar(unsafe=True),
        timeout=aiohttp.ClientTimeout(total=20),
        connector=aiohttp.TCPConnector(ssl=False),
    )


def panel_bases(raw):
    """Формирует список возможных адресов панели (с /panel, без него и с разными протоколами)."""
    raw = raw.strip().rstrip("/")
    candidates = []
    if "://" in raw:
        scheme, rest = raw.split("://", 1)
        other = "https" if scheme == "http" else "http"
        candidates.extend([f"{scheme}://{rest}", f"{other}://{rest}"])
    else:
        candidates.extend([f"https://{raw}", f"http://{raw}"])

    result = []
    for url in candidates:
        if url not in result:
            result.append(url)
        if not url.endswith("/panel"):
            with_panel = f"{url}/panel"
            if with_panel not in result:
                result.append(with_panel)
        else:
            without_panel = url[:-6]
            if without_panel not in result:
                result.append(without_panel)
    return result


async def panel_json(response, what):
    text = await response.text()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise RuntimeError(
            f"панель ({what}) ответила HTTP {response.status} и не JSON. "
            "Проверьте адрес в PANEL_URL."
        )
    if not data.get("success"):
        raise RuntimeError(f"панель ({what}): {data.get('msg') or 'ошибка без описания'}")
    return data


def parse(value):
    if isinstance(value, (str, bytes, bytearray)):
        return json.loads(value) if value else {}
    return value or {}


def find_csrf(html_text, session):
    patterns = [
        r'name=["\']csrf-token["\']\s+content=["\']([^"\']+)',
        r'content=["\']([^"\']+)["\']\s+name=["\']csrf-token',
        r'name=["\']_?csrf["\'][^>]*value=["\']([^"\']+)',
        r'value=["\']([^"\']+)["\'][^>]*name=["\']_?csrf',
        r'csrf[_-]?token["\']?\s*[:=]\s*["\']([^"\']+)',
    ]
    for pattern in patterns:
        m = re.search(pattern, html_text, re.IGNORECASE)
        if m:
            return m.group(1)
    for cookie in session.cookie_jar:
        if "csrf" in cookie.key.lower():
            return cookie.value
    return None


async def open_panel(session):
    """Пробует войти в панель по всем вариантам адреса (с CSRF-токеном и без него)."""
    creds = {"username": os.environ["PANEL_USER"], "password": os.environ["PANEL_PASS"]}
    errors = []
    for base in panel_bases(os.environ["PANEL_URL"]):
        try:
            page = ""
            async with session.get(f"{base}/login") as r:
                if r.status == 200:
                    page = await r.text()
            token = find_csrf(page, session) if page else None

            headers = {"Referer": f"{base}/login", "Origin": base}
            data = dict(creds)
            if token:
                headers["X-CSRF-Token"] = token
                data["_csrf"] = token
                data["csrf_token"] = token

            async with session.post(f"{base}/login", data=data, headers=headers) as r:
                await panel_json(r, "вход")
            return base
        except Exception as e:
            errors.append(f"{base}: {e}")
            log.warning("Попытка входа по %s не удалась: %s", base, e)
    raise RuntimeError("не удалось войти в панель. " + " | ".join(errors[-2:]))


async def build_link(s, base, tag, days):
    inbound_id = int(os.environ.get("INBOUND_ID", "1"))

    async with s.get(f"{base}/panel/api/inbounds/get/{inbound_id}") as r:
        inbound = (await panel_json(r, "получение подключения")).get("obj")
    if not inbound:
        raise RuntimeError(f"подключение (inbound) №{inbound_id} не найдено в панели")
    if inbound.get("protocol") != "vless":
        raise RuntimeError("бот умеет только VLESS")

    stream = parse(inbound.get("streamSettings"))
    if stream.get("security") != "reality":
        raise RuntimeError("бот умеет только VLESS + Reality")
    reality = stream.get("realitySettings") or {}
    inner = reality.get("settings") or {}
    pbk = inner.get("publicKey") or reality.get("publicKey")
    if not pbk:
        raise RuntimeError("в подключении не найден publicKey для Reality")
    fp = inner.get("fingerprint") or reality.get("fingerprint") or "chrome"
    sni = (reality.get("serverNames") or [""])[0]
    sid = (reality.get("shortIds") or [""])[0]
    network = stream.get("network", "tcp")

    clients = parse(inbound.get("settings")).get("clients") or [{}]
    flow = clients[0].get("flow", "")

    client_id = str(uuid.uuid4())
    client = {
        "id": client_id,
        "flow": flow,
        "email": f"{tag}-{int(time.time())}",
        "limitIp": 0,
        "totalGB": 0,
        "expiryTime": int((time.time() + days * 86400) * 1000),
        "enable": True,
        "tgId": "",
        "subId": uuid.uuid4().hex[:16],
        "comment": "",
        "reset": 0,
    }
    data = {"id": inbound_id, "settings": json.dumps({"clients": [client]})}
    async with s.post(f"{base}/panel/api/inbounds/addClient", data=data) as r:
        await panel_json(r, "создание клиента")

    host = os.environ.get("SERVER_HOST") or urlparse(base).hostname
    params = f"type={network}&security=reality&pbk={pbk}&fp={fp}&sni={sni}&sid={sid}&spx=%2F"
    if flow:
        params += f"&flow={flow}"
    return f"vless://{client_id}@{host}:{inbound['port']}?{params}#{quote(KEY_NAME)}"


async def create_key(days, tag):
    async with panel_session() as s:
        base = await open_panel(s)
        return await build_link(s, base, tag, days)


async def issue_key(user, kind, days):
    link = await create_key(days, f"u{user}")
    db.execute("INSERT INTO keys VALUES(?,?,?,?)", (link, user, kind, time.time() + days * 86400))
    db.commit()
    return link


async def check_panel():
    async with panel_session() as s:
        base = await open_panel(s)
        inbound_id = int(os.environ.get("INBOUND_ID", "1"))
        async with s.get(f"{base}/panel/api/inbounds/get/{inbound_id}") as r:
            inbound = (await panel_json(r, "получение подключения")).get("obj")
        if not inbound:
            raise RuntimeError(f"подключение №{inbound_id} не найдено")
        return (
            f"✅ Панель доступна: {html.escape(base)}\n"
            f"Подключение №{inbound_id}: {html.escape(inbound.get('remark', ''))} ({inbound.get('protocol')})"
        )


# ---------- оплата CrystalPay ----------

async def crystalpay(method, **data):
    data.update(auth_login=os.environ["CP_LOGIN"], auth_secret=os.environ["CP_SECRET"])
    url = f"https://api.crystalpay.io/v3/invoice/{method}/"
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=data) as response:
            result = await response.json(content_type=None)
    if result.get("error"):
        raise RuntimeError(result.get("errors"))
    return result


# ---------- бот ----------

@dp.message(CommandStart())
async def start(message):
    await message.answer(
        "🛡 <b>VPN Техник</b>\n\nБыстрый и безопасный доступ без ограничений.\nВыберите действие:",
        reply_markup=MENU,
    )


@dp.callback_query(F.data == "help")
async def help_cb(call):
    await call.message.answer(HELP_TEXT, disable_web_page_preview=True)
    await call.answer()


@dp.callback_query(F.data == "trial")
async def trial(call):
    user = call.from_user.id
    if db.execute("SELECT 1 FROM keys WHERE user=? AND kind='trial'", (user,)).fetchone():
        await call.answer("Пробный ключ вы уже получали", show_alert=True)
        return
    await call.answer()
    try:
        key = await issue_key(user, "trial", TRIAL_DAYS)
    except Exception as e:
        log.exception("Не удалось создать пробный ключ")
        await call.message.answer(f"Не получилось выдать ключ, напишите в поддержку: @{html.escape(SUPPORT)}")
        await notify_admin(call.bot, f"❌ Пробный ключ не создан для {user}\nПричина: {e}")
        return
    await call.message.answer(f"🎁 <b>Ваш пробный ключ на {TRIAL_DAYS} дня:</b>\n\n{fmt_key(key)}{HINT}")
    await notify_admin(call.bot, f"🎁 Пробный ключ\nПользователь: {await who(call.bot, user)}")


@dp.callback_query(F.data == "my")
async def my_keys(call):
    rows = db.execute("SELECT key, expires FROM keys WHERE user=?", (call.from_user.id,)).fetchall()
    lines = []
    for key, expires in rows:
        until = time.strftime("%d.%m.%Y", time.localtime(expires)) if expires else "?"
        lines.append(f"⏳ <b>Активен до {until}:</b>\n{fmt_key(key)}")
    await call.message.answer("\n\n".join(lines) or "У вас пока нет активных ключей.")
    await call.answer()


@dp.callback_query(F.data.startswith("buy:"))
async def buy(call):
    await call.answer()
    plan = int(call.data.split(":")[1])
    title, price, _days = PLANS[plan]
    try:
        invoice = await crystalpay("create", amount=price, type="purchase", lifetime=30)
    except Exception:
        log.exception("Не удалось создать счёт")
        await call.message.answer("Оплата сейчас недоступна, попробуйте позже.")
        return
    db.execute("INSERT INTO orders VALUES(?,?,?,?)", (invoice["id"], call.from_user.id, time.time(), plan))
    db.commit()
    await call.message.answer(
        f"💳 <b>Тариф:</b> {title} ({price} ₽)\n\n"
        "Оплатите счёт по кнопке ниже (доступны СБП и банковская карта).\n"
        "Ключ придёт автоматически сразу после оплаты.",
        reply_markup=KB(inline_keyboard=[[B(text="💳 Оплатить", url=invoice["url"], style="success")]]),
    )


@dp.message(Command("panel"))
async def panel_status(message):
    if message.from_user.id not in admin_ids():
        return
    try:
        text = await check_panel()
    except Exception as e:
        log.exception("Проверка панели не прошла")
        text = f"❌ Панель недоступна: {html.escape(str(e))}"
    await message.answer(text)


@dp.message(Command("give"))
async def give(message, command: CommandObject):
    if message.from_user.id not in admin_ids():
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not all(p.isdigit() for p in parts) or not 1 <= int(parts[1]) <= 3650:
        await message.answer("Формат: <code>/give ID дни</code>\nПример: <code>/give 123456789 30</code>")
        return
    user, days = int(parts[0]), int(parts[1])
    try:
        key = await issue_key(user, "gift", days)
    except Exception as e:
        log.exception("Не удалось создать подарочный ключ")
        await message.answer(f"Не получилось создать ключ: {html.escape(str(e))}")
        return
    try:
        await message.bot.send_message(user, f"🎁 <b>Вам выдан ключ на {days} дн.:</b>\n\n{fmt_key(key)}{HINT}")
        status = "и отправлен пользователю"
    except Exception:
        status = "но пользователю отправить не удалось (он не запускал бота), перешлите ему сами"
    await message.answer(f"✅ Ключ на {days} дн. создан {status}:\n\n{fmt_key(key)}")


async def watch_payments(bot):
    warned = set()
    while True:
        for invoice_id, user, created, plan in db.execute("SELECT * FROM orders").fetchall():
            try:
                info = await crystalpay("info", id=invoice_id)
                if info.get("state") == "payed":
                    title, price, days = PLANS[plan]
                    try:
                        key = await issue_key(user, "paid", days)
                    except Exception as e:
                        log.exception("Не удалось создать ключ для оплаченного заказа %s", invoice_id)
                        if invoice_id not in warned:
                            warned.add(invoice_id)
                            await bot.send_message(
                                user,
                                f"Оплата получена, ключ пришлём чуть позже. Поддержка: @{html.escape(SUPPORT)}",
                            )
                            await notify_admin(
                                bot,
                                f"⚠️ Оплачено, но ключ НЕ создан!\nТариф: {title}, {price} ₽\n"
                                f"Покупатель: {await who(bot, user)}\nСчёт: {invoice_id}\nПричина: {e}",
                            )
                        continue
                    db.execute("DELETE FROM orders WHERE id=?", (invoice_id,))
                    db.commit()
                    warned.discard(invoice_id)
                    await bot.send_message(user, f"✅ <b>Оплачено! Ваш ключ:</b>\n\n{fmt_key(key)}{HINT}")
                    await notify_admin(
                        bot,
                        f"💰 Новая покупка\nТариф: {title} ({days} дн.)\nСумма: {price} ₽\n"
                        f"Покупатель: {await who(bot, user)}",
                    )
                elif time.time() - created > 3600:
                    db.execute("DELETE FROM orders WHERE id=?", (invoice_id,))
                    db.commit()
            except Exception:
                log.exception("Ошибка проверки счёта %s", invoice_id)
            await asyncio.sleep(1)
        await asyncio.sleep(10)


async def main():
    check_config()
    bot = Bot(
        os.environ["BOT_TOKEN"],
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    watcher = asyncio.create_task(watch_payments(bot))
    try:
        await dp.start_polling(bot)
    finally:
        watcher.cancel()


if __name__ == "__main__":
    asyncio.run(main())
