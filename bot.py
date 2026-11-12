import asyncio
import base64
import html
import json
import logging
import os
import random
import re
import sys
import time
from urllib.parse import quote

import aiohttp
from aiohttp import web
from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    PollAnswer,
)

TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_IDS = {
    int(x) for x in os.environ.get("ADMIN_IDS", "5273553942,8512871505").split(",") if x.strip()
}
OWNER_ID = int(os.environ.get("OWNER_ID", "5273553942"))          # только он получает ответ «Служу Мармеладу»
PACKS_DIR = os.environ.get("PACKS_DIR", "packs")                  # паки из репозитория GitHub
UPLOAD_DIR = os.environ.get("UPLOAD_DIR", "uploaded_packs")       # паки, присланные в ЛС
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
MAX_PACK_BYTES = 2 * 1024 * 1024

# Сохранение присланных паков в репозиторий (чтобы не пропадали после редеплоя)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")                     # fine-grained, Contents: read/write
GITHUB_REPO = os.environ.get("GITHUB_REPO")                       # например "viktor/quizbot"
GITHUB_BRANCH = os.environ.get("GITHUB_BRANCH", "master")
GITHUB_PACKS_PATH = os.environ.get("GITHUB_PACKS_PATH", PACKS_DIR).strip("/")
OPEN_PERIOD = 15
QUIET_SECONDS = 5
DELETE_ADMIN_MESSAGES = False
FINAL_TO_CHAT = True
MAX_LEADERBOARD_ROWS = 50
PAUSE_MIN, PAUSE_MAX = 3, 60
MAX_QUESTION_LEN = 288
MAX_BONUS = 1000          # максимум баллов за один вызов /add

# Баллы
FIRST_POINTS = 2          # первый правильный ответ
OTHER_POINTS = 1          # остальные правильные
SOLO_POINTS = 3           # единственный правильный ответ на вопрос
SOLO_REQUIRES_WRONG = True  # +3 только если кто-то ещё ответил (и ошибся)
SOLO_ANNOUNCE = True      # писать в чат, кто забрал +3

if not TOKEN:
    print("❌ Ошибка: переменная окружения BOT_TOKEN не задана!")
    sys.exit(1)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("quizbot")

bot = Bot(token=TOKEN)
dp = Dispatcher()

next_lock = asyncio.Lock()
background_tasks = set()
automod_task = None
PORT = int(os.environ.get("PORT", 10000))


async def health_check(request):
    return web.Response(text="OK")


async def start_web_server():
    app = web.Application()
    app.router.add_get("/", health_check)
    app.router.add_get("/health", health_check)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host="0.0.0.0", port=PORT)
    await site.start()
    log.info("HTTP-сервер запущен на порту %s", PORT)
    return runner


def default_settings() -> dict:
    return {"automod": False, "pause": 7, "shuffle": False}


def default_state() -> dict:
    return {
        "pack_name": None, "questions": [], "order": [], "current_index": 0,
        "active_poll_id": None, "active_chat_id": None, "active_message_id": None,
        "active_correct": None, "active_until": 0.0, "quiet_until": 0.0,
        "first_blood_taken": False, "automod_chat_id": None,
        "active_correct_users": [], "active_wrong_count": 0, "active_finalized": False,
        "settings": default_settings(), "scores": {},
    }


quiz_state = default_state()


def save_state() -> None:
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(quiz_state, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        log.error("Не удалось сохранить состояние: %s", e)


def load_state() -> None:
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log.error("Не удалось прочитать состояние, начинаю с нуля: %s", e)
        return
    if not isinstance(saved, dict):
        return

    for key, value in saved.items():
        if key == "settings" and isinstance(value, dict):
            quiz_state["settings"].update(
                {k: v for k, v in value.items() if k in quiz_state["settings"]}
            )
        elif key in quiz_state:
            quiz_state[key] = value

    if not isinstance(quiz_state["questions"], list):
        quiz_state["questions"] = []
    if not isinstance(quiz_state["scores"], dict):
        quiz_state["scores"] = {}
    if not isinstance(quiz_state["settings"], dict):
        quiz_state["settings"] = default_settings()

    quiz_state["settings"]["pause"] = max(
        PAUSE_MIN, min(PAUSE_MAX, int(quiz_state["settings"].get("pause", 7)))
    )
    quiz_state["settings"]["automod"] = bool(quiz_state["settings"].get("automod", False))
    quiz_state["settings"]["shuffle"] = bool(quiz_state["settings"].get("shuffle", False))

    if len(quiz_state["order"]) != len(quiz_state["questions"]):
        quiz_state["order"] = list(range(len(quiz_state["questions"])))

    log.info("Состояние восстановлено: вопросов %d, игроков %d",
             len(quiz_state["questions"]), len(quiz_state["scores"]))


def is_admin(message: Message) -> bool:
    return message.from_user is not None and message.from_user.id in ADMIN_IDS


def poll_is_active() -> bool:
    return bool(quiz_state["active_poll_id"]) and time.time() < quiz_state["active_until"]


def automod_on() -> bool:
    return quiz_state["settings"]["automod"]


def validate_pack(data) -> list:
    if not isinstance(data, list):
        return ["JSON должен содержать список вопросов (массив)."]
    if not data:
        return ["Пак пустой."]

    errors = []
    for i, q in enumerate(data, 1):
        if not isinstance(q, dict):
            errors.append(f"Вопрос №{i}: это не объект.")
            continue

        question = q.get("question")
        if not isinstance(question, str) or not (1 <= len(question) <= MAX_QUESTION_LEN):
            errors.append(
                f"Вопрос №{i}: question должен быть строкой до {MAX_QUESTION_LEN} символов "
                f"(остальное резервируется под номер вопроса)."
            )

        options = q.get("options")
        if not isinstance(options, list) or not (2 <= len(options) <= 10):
            errors.append(f"Вопрос №{i}: options должен быть списком из 2–10 вариантов.")
        elif any(not isinstance(o, str) or not (1 <= len(o) <= 100) for o in options):
            errors.append(f"Вопрос №{i}: каждый вариант — строка до 100 символов.")

        idx = q.get("correct_index")
        if isinstance(idx, bool) or not isinstance(idx, int):
            errors.append(f"Вопрос №{i}: correct_index должен быть целым числом.")
        elif isinstance(options, list) and not (0 <= idx < len(options)):
            errors.append(f"Вопрос №{i}: correct_index={idx} выходит за границы вариантов.")
    return errors


def format_errors(errors: list) -> str:
    shown = "\n".join(f"• {html.escape(e)}" for e in errors[:10])
    more = f"\n…и ещё ошибок: {len(errors) - 10}" if len(errors) > 10 else ""
    return f"❌ Пак не загружен, найдены ошибки:\n{shown}{more}"


# ---------- Паки: GitHub-папка + присланные в ЛС ----------

def safe_filename(name: str) -> str:
    base = os.path.basename(name or "").strip()
    base = re.sub(r"[^\w.\-]", "_", base)
    if not base or base == ".json":
        base = f"pack_{int(time.time())}.json"
    if not base.lower().endswith(".json"):
        base += ".json"
    return base


def json_files(folder: str) -> list:
    try:
        return sorted(f for f in os.listdir(folder) if f.lower().endswith(".json"))
    except OSError:
        return []


def find_pack(filename: str):
    """Сначала ищем среди присланных (они свежее), потом в папке репозитория."""
    for folder in (UPLOAD_DIR, PACKS_DIR):
        path = os.path.join(folder, filename)
        if os.path.isfile(path):
            return path
    return None


async def github_save_pack(filename: str, data: list):
    """Коммитит пак в репозиторий. Возвращает None при успехе или текст ошибки."""
    if not GITHUB_TOKEN or not GITHUB_REPO:
        return "GitHub не настроен (нет GITHUB_TOKEN / GITHUB_REPO)"

    url = (f"https://api.github.com/repos/{GITHUB_REPO}/contents/"
           f"{quote(GITHUB_PACKS_PATH)}/{quote(filename)}")
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    content = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as s:
            sha = None
            async with s.get(url, headers=headers, params={"ref": GITHUB_BRANCH}) as r:
                if r.status == 200:
                    sha = (await r.json()).get("sha")
                elif r.status != 404:
                    return f"GitHub GET {r.status}: {(await r.text())[:200]}"

            payload = {
                # [skip render] — Render не будет передеплоить бота посреди игры
                "message": f"[skip render] {'Update' if sha else 'Add'} pack {filename} (via bot)",
                "content": base64.b64encode(content).decode("ascii"),
                "branch": GITHUB_BRANCH,
            }
            if sha:
                payload["sha"] = sha

            async with s.put(url, headers=headers, json=payload) as r:
                if r.status in (200, 201):
                    return None
                return f"GitHub PUT {r.status}: {(await r.text())[:200]}"
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return f"Сеть: {e}"


def pack_blocked_reason():
    if automod_on():
        return "⚠️ Сначала выключи AutoMod: /automod"
    if poll_is_active():
        return "⚠️ Сейчас идёт опрос. Дождись его закрытия и повтори."
    return None


def apply_pack(data: list, filename: str) -> None:
    quiz_state["questions"] = data
    quiz_state["order"] = list(range(len(data)))
    quiz_state["pack_name"] = filename
    quiz_state["current_index"] = 0
    quiz_state["active_poll_id"] = None
    quiz_state["active_chat_id"] = None
    quiz_state["active_message_id"] = None
    quiz_state["active_correct"] = None
    quiz_state["active_until"] = 0.0
    quiz_state["quiet_until"] = 0.0
    quiz_state["first_blood_taken"] = False
    quiz_state["active_correct_users"] = []
    quiz_state["active_wrong_count"] = 0
    quiz_state["active_finalized"] = False
    quiz_state["scores"] = {}
    save_state()


def player_label(user_id: str, p: dict) -> str:
    if p.get("username"):
        return "@" + html.escape(p["username"])
    return f'<a href="tg://user?id={user_id}">{html.escape(p.get("name") or "Игрок")}</a>'


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def bonus_total(p: dict) -> int:
    return sum(b.get("points", 0) for b in p.get("bonus", []))


def build_bonus_block() -> str:
    rows = [(uid, p, bonus_total(p)) for uid, p in quiz_state["scores"].items()]
    rows = [r for r in rows if r[2] > 0]
    if not rows:
        return ""
    rows.sort(key=lambda r: (-r[2], (r[1].get("name") or "").lower()))
    lines = ["", "➕ <b>Добавленные баллы:</b>"]
    for uid, p, total in rows[:MAX_LEADERBOARD_ROWS]:
        word = plural(total, "дополнительный балл", "дополнительных балла", "дополнительных баллов")
        lines.append(f"{player_label(uid, p)} — получил {total} {word}")
    return "\n" + "\n".join(lines)


def build_leaderboard(title: str = "🏆 <b>Таблица лидеров:</b>") -> str:
    if not quiz_state["scores"]:
        return "🤷‍♂️ Пока никто не заработал баллов."

    rows = sorted(
        quiz_state["scores"].items(),
        key=lambda kv: (-kv[1]["score"], (kv[1].get("name") or "").lower()),
    )
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [title, ""]
    for place, (uid, p) in enumerate(rows[:MAX_LEADERBOARD_ROWS], 1):
        mark = medals.get(place, f"{place}.")
        lines.append(f"{mark} {player_label(uid, p)} — {p['score']} "
                     f"{plural(p['score'], 'балл', 'балла', 'баллов')}")
    if len(rows) > MAX_LEADERBOARD_ROWS:
        lines.append(f"…и ещё {len(rows) - MAX_LEADERBOARD_ROWS}")
    return "\n".join(lines) + build_bonus_block()


async def finalize_active_poll() -> None:
    """Подводит итог вопроса: если правильный ответ один — доначисляет до SOLO_POINTS."""
    if not quiz_state["active_poll_id"] or quiz_state.get("active_finalized"):
        return
    quiz_state["active_finalized"] = True

    correct = quiz_state.get("active_correct_users") or []
    wrong = quiz_state.get("active_wrong_count", 0)
    if len(correct) == 1 and (wrong > 0 or not SOLO_REQUIRES_WRONG):
        uid = correct[0]
        player = quiz_state["scores"].get(uid)
        if player:
            player["score"] += SOLO_POINTS - FIRST_POINTS
            save_state()
            if SOLO_ANNOUNCE and quiz_state["active_chat_id"]:
                try:
                    await bot.send_message(
                        quiz_state["active_chat_id"],
                        f"🎯 Единственный правильный ответ! {player_label(uid, player)} "
                        f"получает +{SOLO_POINTS}",
                        parse_mode="HTML",
                    )
                except (TelegramBadRequest, TelegramForbiddenError) as e:
                    log.warning("Не удалось объявить бонус: %s", e)
    save_state()


async def poll_timer(poll_id: str) -> None:
    await asyncio.sleep(OPEN_PERIOD + 1.5)
    if quiz_state["active_poll_id"] == poll_id:
        await finalize_active_poll()


async def close_active_poll() -> None:
    await finalize_active_poll()
    if quiz_state["active_poll_id"]:
        try:
            await bot.stop_poll(
                chat_id=quiz_state["active_chat_id"],
                message_id=quiz_state["active_message_id"],
            )
        except (TelegramBadRequest, TelegramForbiddenError):
            pass
    quiz_state["active_poll_id"] = None
    quiz_state["active_chat_id"] = None
    quiz_state["active_message_id"] = None
    quiz_state["active_correct"] = None
    quiz_state["active_until"] = 0.0
    quiz_state["quiet_until"] = 0.0
    save_state()


async def send_final_results(chat_id: int, poll_id: str) -> None:
    await asyncio.sleep(OPEN_PERIOD + 2)
    if quiz_state["active_poll_id"] != poll_id:
        return
    await finalize_active_poll()
    text = build_leaderboard("🏁 <b>Викторина окончена! Итоги:</b>")
    target = chat_id if FINAL_TO_CHAT else next(iter(ADMIN_IDS))
    try:
        await bot.send_message(target, text, parse_mode="HTML")
    except (TelegramBadRequest, TelegramForbiddenError) as e:
        log.error("Не удалось отправить итоги: %s", e)


async def send_next_question(chat_id: int):
    async with next_lock:
        await close_active_poll()

        total = len(quiz_state["questions"])
        if quiz_state["current_index"] >= total:
            return "finished", "🏁 Вопросы закончились! Введи /stats для подведения итогов."

        number = quiz_state["current_index"] + 1
        q = quiz_state["questions"][quiz_state["order"][quiz_state["current_index"]]]

        try:
            sent = await bot.send_poll(
                chat_id=chat_id,
                question=f"[{number}/{total}] {q['question']}",
                options=q["options"],
                type="quiz",
                correct_option_id=q["correct_index"],
                is_anonymous=False,
                open_period=OPEN_PERIOD,
            )
        except TelegramBadRequest as e:
            quiz_state["current_index"] += 1
            save_state()
            return "error", f"❌ Вопрос №{number} не отправился и пропущен: {html.escape(str(e))}"

        quiz_state["active_poll_id"] = sent.poll.id
        quiz_state["active_chat_id"] = sent.chat.id
        quiz_state["active_message_id"] = sent.message_id
        quiz_state["active_correct"] = q["correct_index"]
        quiz_state["active_until"] = time.time() + OPEN_PERIOD
        quiz_state["quiet_until"] = time.time() + QUIET_SECONDS
        quiz_state["first_blood_taken"] = False
        quiz_state["active_correct_users"] = []
        quiz_state["active_wrong_count"] = 0
        quiz_state["active_finalized"] = False
        quiz_state["current_index"] += 1
        save_state()

        timer = asyncio.create_task(poll_timer(sent.poll.id))
        background_tasks.add(timer)
        timer.add_done_callback(background_tasks.discard)

        if quiz_state["current_index"] >= total:
            task = asyncio.create_task(send_final_results(sent.chat.id, sent.poll.id))
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)
            return "sent_last", ""
        return "sent", ""


async def automod_sleep(seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if not automod_on():
            return False
        await asyncio.sleep(max(0.05, min(1.0, end - time.time())))
    return automod_on()


async def automod_loop() -> None:
    log.info("AutoMod запущен")
    try:
        while automod_on():
            try:
                chat_id = quiz_state["automod_chat_id"]
                pause = quiz_state["settings"]["pause"]
                remaining = quiz_state["active_until"] - time.time()
                if remaining > 0:
                    if not await automod_sleep(remaining + pause):
                        break

                status, text = await send_next_question(chat_id)

                if status == "error":
                    await bot.send_message(chat_id, text, parse_mode="HTML")
                    if not await automod_sleep(pause):
                        break
                elif status in ("sent_last", "finished"):
                    quiz_state["settings"]["automod"] = False
                    save_state()
                    break
            except TelegramForbiddenError:
                log.error("AutoMod: у бота нет доступа к чату, выключаю")
                quiz_state["settings"]["automod"] = False
                save_state()
                break
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("AutoMod: ошибка в цикле, повтор через 5 сек")
                await asyncio.sleep(5)
    finally:
        log.info("AutoMod остановлен")


def ensure_automod_task() -> None:
    global automod_task
    if automod_task is None or automod_task.done():
        automod_task = asyncio.create_task(automod_loop())


async def set_automod(enabled: bool, chat_id: int) -> str:
    settings = quiz_state["settings"]

    if not enabled:
        settings["automod"] = False
        save_state()
        return "⏹ AutoMod выключен. Текущий опрос закроется сам, дальше — вручную через /next."

    if not quiz_state["questions"]:
        return "⚠️ Сначала загрузи пак: /loadpack имя_файла.json или пришли файл в ЛС"
    if quiz_state["current_index"] >= len(quiz_state["questions"]):
        return "⚠️ Вопросы закончились. Сделай /start_quiz, чтобы начать заново."

    settings["automod"] = True
    quiz_state["automod_chat_id"] = chat_id
    save_state()
    ensure_automod_task()
    return f"🤖 AutoMod включён: вопросы идут сами, пауза между ними {settings['pause']} с."


class QuietWindowMiddleware(BaseMiddleware):
    def __init__(self):
        self.warned = False

    async def __call__(self, handler, event: Message, data):
        in_window = (
            time.time() < quiz_state["quiet_until"]
            and event.chat.id == quiz_state["active_chat_id"]
        )
        from_admin = event.from_user is not None and event.from_user.id in ADMIN_IDS

        if in_window and (DELETE_ADMIN_MESSAGES or not from_admin):
            try:
                await event.delete()
            except (TelegramBadRequest, TelegramForbiddenError) as e:
                log.warning("Не удалось удалить сообщение: %s", e)
                if not self.warned:
                    self.warned = True
                    for admin_id in ADMIN_IDS:
                        try:
                            await bot.send_message(
                                admin_id,
                                "⚠️ Не могу удалять сообщения в игровом чате. "
                                "Сделай бота админом с правом «Удаление сообщений».",
                            )
                        except (TelegramBadRequest, TelegramForbiddenError):
                            pass
            return None

        return await handler(event, data)


dp.message.outer_middleware(QuietWindowMiddleware())


@dp.message(Command("start"))
async def cmd_start(message: Message):
    await message.answer("✅ Бот работает")


@dp.message(Command("help"))
async def cmd_help(message: Message):
    text = (
        "📖 <b>Список команд:</b>\n\n"
        "/start — проверить, что бот работает\n"
        "/help — показать это сообщение\n"
        "/packs — показать доступные паки (только админ)\n"
        "/loadpack <code>имя_файла.json</code> — загрузить пак (только админ)\n"
        "📎 Пришли .json файлом боту в ЛС — он проверит и сразу загрузит пак\n"
        "/start_quiz — начать викторину, сбросить баллы (только админ)\n"
        "/next — отправить следующий вопрос (только админ)\n"
        "/automod — включить/выключить AutoMod (только админ)\n"
        "/settings — меню настроек (только админ)\n"
        "/stats — таблица лидеров в личку (только админ)\n"
        "/add <code>ник [ник2 ...] число комментарий</code> — выдать бонусные баллы (только админ)\n\n"
        f"🎯 <b>Баллы:</b> первый правильный +{FIRST_POINTS}, остальные +{OTHER_POINTS}, "
        f"единственный правильный +{SOLO_POINTS}"
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("packs"))
async def cmd_packs(message: Message):
    if not is_admin(message):
        return
    repo_files = json_files(PACKS_DIR)
    uploaded = json_files(UPLOAD_DIR)

    if not repo_files and not uploaded:
        await message.answer("📭 Паков нет. Пришли .json файлом мне в ЛС или добавь в репозиторий.")
        return

    text = "📚 <b>Доступные паки:</b>\n"
    if repo_files:
        text += "\n<b>Из GitHub:</b>\n"
        text += "".join(
            f"▫️ <code>{html.escape(f)}</code>"
            + (" <i>(перекрыт присланным)</i>" if f in uploaded else "") + "\n"
            for f in repo_files
        )
    if uploaded:
        text += "\n<b>Присланные в ЛС:</b>\n"
        text += "".join(f"📎 <code>{html.escape(f)}</code>\n" for f in uploaded)
    if quiz_state["pack_name"]:
        text += f"\nСейчас загружен: <code>{html.escape(quiz_state['pack_name'])}</code>\n"
    text += "\nЗагрузить: <code>/loadpack имя_файла.json</code>"
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("loadpack"))
async def cmd_loadpack(message: Message, command: CommandObject):
    if not is_admin(message):
        return
    if not command.args:
        await message.answer(
            "⚠️ Укажи имя файла! Пример: <code>/loadpack quiz.json</code>\n"
            "Или просто пришли .json файлом в ЛС.",
            parse_mode="HTML",
        )
        return
    blocked = pack_blocked_reason()
    if blocked:
        await message.answer(blocked)
        return

    filename = os.path.basename(command.args.strip())
    path = find_pack(filename)
    if not path:
        await message.answer(
            f"❌ Пак <code>{html.escape(filename)}</code> не найден. Список: /packs",
            parse_mode="HTML",
        )
        return

    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        await message.answer(f"❌ Ошибка синтаксиса JSON: {html.escape(str(e))}")
        return
    except (OSError, UnicodeDecodeError) as e:
        await message.answer(f"❌ Не удалось прочитать файл: {html.escape(str(e))}")
        return

    errors = validate_pack(data)
    if errors:
        await message.answer(format_errors(errors), parse_mode="HTML")
        return

    apply_pack(data, filename)
    await message.answer(
        f"✅ Пак <code>{html.escape(filename)}</code> загружен! Вопросов: {len(data)}\n"
        "Теперь можешь писать /start_quiz.",
        parse_mode="HTML",
    )


@dp.message(F.document, F.chat.type == "private")
async def on_pack_document(message: Message):
    if not is_admin(message):
        return

    doc = message.document
    if not (doc.file_name or "").lower().endswith(".json"):
        await message.answer("⚠️ Пришли пак в формате <code>.json</code>.", parse_mode="HTML")
        return
    if doc.file_size and doc.file_size > MAX_PACK_BYTES:
        await message.answer(f"⚠️ Файл слишком большой (лимит {MAX_PACK_BYTES // 1024 // 1024} МБ).")
        return

    try:
        buf = await bot.download(doc)
        raw = buf.read()
    except TelegramBadRequest as e:
        await message.answer(f"❌ Не удалось скачать файл: {html.escape(str(e))}")
        return

    try:
        data = json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError:
        await message.answer("❌ Файл не в кодировке UTF-8. Пересохрани его как UTF-8.")
        return
    except json.JSONDecodeError as e:
        await message.answer(f"❌ Ошибка синтаксиса JSON: {html.escape(str(e))}")
        return

    errors = validate_pack(data)
    if errors:
        await message.answer(format_errors(errors), parse_mode="HTML")
        return

    filename = safe_filename(doc.file_name)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    path = os.path.join(UPLOAD_DIR, filename)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        log.error("Не удалось сохранить пак: %s", e)
        await message.answer("⚠️ Не удалось сохранить файл на диск, но пак всё равно загружаю.")

    gh_error = await github_save_pack(filename, data)
    if gh_error:
        log.error("Не удалось сохранить пак в GitHub: %s", gh_error)
        gh_note = ("\n⚠️ В GitHub не сохранён — пропадёт после редеплоя.\n"
                   f"<i>{html.escape(gh_error)}</i>")
    else:
        gh_note = "\n☁️ Сохранён в GitHub — после редеплоя не пропадёт."

    blocked = pack_blocked_reason()
    if blocked:
        await message.answer(
            f"💾 Пак <code>{html.escape(filename)}</code> сохранён ({len(data)} вопросов), "
            f"но сейчас загрузить его нельзя.\n{html.escape(blocked)}\n"
            f"Потом: <code>/loadpack {html.escape(filename)}</code>{gh_note}",
            parse_mode="HTML",
        )
        return

    apply_pack(data, filename)
    await message.answer(
        f"✅ Пак <code>{html.escape(filename)}</code> принят и загружен! Вопросов: {len(data)}\n"
        f"Теперь можешь писать /start_quiz.{gh_note}",
        parse_mode="HTML",
    )


@dp.message(Command("start_quiz"))
async def cmd_start_quiz(message: Message):
    if not is_admin(message):
        return
    if not quiz_state["questions"]:
        await message.answer(
            "⚠️ Ошибка: вопросы не загружены!\n"
            "Загрузи пак: <code>/loadpack имя_файла.json</code> или пришли файл в ЛС.",
            parse_mode="HTML",
        )
        return
    if automod_on():
        await message.answer("⚠️ Сначала выключи AutoMod: /automod")
        return

    async with next_lock:
        await close_active_poll()
        order = list(range(len(quiz_state["questions"])))
        if quiz_state["settings"]["shuffle"]:
            random.shuffle(order)
        quiz_state["order"] = order
        quiz_state["current_index"] = 0
        quiz_state["scores"] = {}
        quiz_state["first_blood_taken"] = False
        quiz_state["automod_chat_id"] = None
        save_state()

    shuffle_note = " Порядок вопросов перемешан." if quiz_state["settings"]["shuffle"] else ""
    await message.answer(
        f"🎮 Викторина инициализирована! Баллы сброшены.{shuffle_note}\n"
        "Введи /next для ручного режима или /automod для автоматического."
    )


@dp.message(Command("next"))
async def cmd_next(message: Message):
    if not is_admin(message):
        return
    if automod_on():
        await message.answer("🤖 AutoMod включён, вопросы идут сами. Выключи его: /automod")
        return
    if not quiz_state["questions"]:
        await message.answer("⚠️ Сначала загрузи пак: /loadpack или пришли файл в ЛС")
        return

    status, text = await send_next_question(message.chat.id)
    if text:
        await message.answer(
            text + ("\nВведи /next, чтобы продолжить." if status == "error" else ""),
            parse_mode="HTML",
        )


@dp.message(Command("stats"))
async def cmd_stats(message: Message):
    if not is_admin(message):
        return
    text = build_leaderboard()
    try:
        await bot.send_message(message.from_user.id, text, parse_mode="HTML")
    except TelegramForbiddenError:
        await message.answer("⚠️ Не могу написать тебе в личку! Сначала отправь боту /start в личных сообщениях.")
    except TelegramBadRequest as e:
        log.error("Ошибка отправки таблицы: %s", e)
        await message.answer(f"⚠️ Не удалось отправить таблицу: {html.escape(str(e))}", parse_mode="HTML")
        return
    if message.chat.type != "private":
        await message.answer("📩 Таблица лидеров отправлена ведущему в личные сообщения.")


@dp.message(Command("automod"))
async def cmd_automod(message: Message, command: CommandObject):
    if not is_admin(message):
        return
    arg = (command.args or "").strip().lower()
    if arg in ("on", "вкл", "1"):
        enabled = True
    elif arg in ("off", "выкл", "0"):
        enabled = False
    else:
        enabled = not automod_on()
    await message.answer(await set_automod(enabled, message.chat.id))


def settings_text() -> str:
    s = quiz_state["settings"]
    return (
        "⚙️ <b>Настройки викторины</b>\n\n"
        f"🤖 AutoMod: <b>{'включён' if s['automod'] else 'выключен'}</b>\n"
        f"⏱ Пауза между вопросами: <b>{s['pause']} с</b>\n"
        f"🔀 Перемешивание вопросов: <b>{'включено' if s['shuffle'] else 'выключено'}</b>\n\n"
        "Перемешивание применяется при следующем /start_quiz."
    )


def settings_keyboard() -> InlineKeyboardMarkup:
    s = quiz_state["settings"]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"🤖 AutoMod: {'ВКЛ ✅' if s['automod'] else 'ВЫКЛ ❌'}",
            callback_data="set:automod")],
        [InlineKeyboardButton(
            text=f"🔀 Перемешивание: {'ВКЛ ✅' if s['shuffle'] else 'ВЫКЛ ❌'}",
            callback_data="set:shuffle")],
        [
            InlineKeyboardButton(text="−5", callback_data="set:pause:-5"),
            InlineKeyboardButton(text="−1", callback_data="set:pause:-1"),
            InlineKeyboardButton(text=f"⏱ {s['pause']} с", callback_data="set:noop"),
            InlineKeyboardButton(text="+1", callback_data="set:pause:1"),
            InlineKeyboardButton(text="+5", callback_data="set:pause:5"),
        ],
    ])


@dp.message(Command("settings"))
async def cmd_settings(message: Message):
    if not is_admin(message):
        return
    await message.answer(settings_text(), reply_markup=settings_keyboard(), parse_mode="HTML")


@dp.callback_query(F.data.startswith("set:"))
async def on_settings_button(cb: CallbackQuery):
    if cb.from_user.id not in ADMIN_IDS:
        await cb.answer("Только для ведущего.", show_alert=True)
        return

    parts = cb.data.split(":")
    action = parts[1]
    settings = quiz_state["settings"]
    note = None

    if action == "automod":
        chat_id = cb.message.chat.id if cb.message else cb.from_user.id
        note = await set_automod(not automod_on(), chat_id)
    elif action == "shuffle":
        settings["shuffle"] = not settings["shuffle"]
        save_state()
    elif action == "pause":
        try:
            delta = int(parts[2])
        except (IndexError, ValueError):
            delta = 0
        settings["pause"] = max(PAUSE_MIN, min(PAUSE_MAX, settings["pause"] + delta))
        save_state()

    await cb.answer(note[:190] if note else None)

    if cb.message:
        try:
            await cb.message.edit_text(
                settings_text(), reply_markup=settings_keyboard(), parse_mode="HTML"
            )
        except TelegramBadRequest:
            pass


NUMBER_RE = re.compile(r"[\{\(\[]?\+?(\d{1,5})[\}\)\]]?")
NAME_RE = re.compile(r"@?\w{2,64}")


def parse_add_args(text):
    """'ник ник2 {2} комментарий' -> (имена, баллы, комментарий) или None."""
    tokens = (text or "").split()
    names = []
    for i, tok in enumerate(tokens):
        m = NUMBER_RE.fullmatch(tok)
        if m:
            return names, int(m.group(1)), " ".join(tokens[i + 1:]).strip()
        names.append(tok)
    return None


def resolve_player(token: str):
    """Находит игрока по @нику (или по имени, если оно уникально). Возвращает (ключ, новый_ли)."""
    scores = quiz_state["scores"]
    name = token.lstrip("@")
    low = name.lower()
    for key, p in scores.items():
        if (p.get("username") or "").lower() == low:
            return key, False
    by_name = [k for k, p in scores.items() if (p.get("name") or "").lower() == low]
    if len(by_name) == 1:
        return by_name[0], False
    key = "@" + low
    scores[key] = {"name": name, "username": name, "score": 0, "bonus": []}
    return key, True


def adopt_manual_entry(uid: str, user) -> None:
    """Если игроку выдавали баллы по нику до его первого ответа — переносим их на настоящий ID."""
    if not user.username:
        return
    manual = quiz_state["scores"].pop("@" + user.username.lower(), None)
    if not manual:
        return
    existing = quiz_state["scores"].get(uid)
    if existing:
        existing["score"] += manual["score"]
        existing.setdefault("bonus", []).extend(manual.get("bonus", []))
    else:
        quiz_state["scores"][uid] = manual


ADD_USAGE = (
    "⚠️ Формат: <code>/add ник [ник2 ...] число комментарий</code>\n"
    "Пример: <code>/add vasya petya 2 угадали песню</code>"
)


async def do_add(message: Message, args):
    if not is_admin(message):
        return
    parsed = parse_add_args(args)
    if not parsed:
        await message.answer(ADD_USAGE, parse_mode="HTML")
        return
    names, points, comment = parsed

    if not names:
        await message.answer("⚠️ Не указан ни один игрок.\n" + ADD_USAGE, parse_mode="HTML")
        return
    bad = [n for n in names if not NAME_RE.fullmatch(n)]
    if bad:
        await message.answer(
            f"⚠️ Некорректный ник: {html.escape(bad[0])}\n" + ADD_USAGE, parse_mode="HTML"
        )
        return
    if not 1 <= points <= MAX_BONUS:
        await message.answer(f"⚠️ Число баллов должно быть от 1 до {MAX_BONUS}.")
        return

    seen, unique = set(), []
    for n in names:
        if n.lstrip("@").lower() not in seen:
            seen.add(n.lstrip("@").lower())
            unique.append(n)

    labels, new_labels = [], []
    for n in unique:
        key, is_new = resolve_player(n)
        p = quiz_state["scores"][key]
        p["score"] += points
        p.setdefault("bonus", []).append({"points": points, "note": comment})
        label = player_label(key, p)
        labels.append(label)
        if is_new:
            new_labels.append(label)
    save_state()

    word = plural(points, "балл", "балла", "баллов")
    who = ("Игроку " if len(labels) == 1 else "Игрокам ") + ", ".join(labels)
    by = "" if len(labels) == 1 else "по "
    text = f"{who} выдано {by}{points} {word}."
    if comment:
        text += f" Заметки: {html.escape(comment)}"
    if new_labels:
        text += ("\n🆕 Нового игрока в таблице создал: " + ", ".join(new_labels)
                 + " — проверь, нет ли опечатки в нике.")
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("add"))
async def cmd_add(message: Message, command: CommandObject):
    await do_add(message, command.args)


@dp.message(F.text.regexp(re.compile(r"^\s*add(?:\s|$)", re.IGNORECASE)))
async def on_plain_add(message: Message):
    await do_add(message, message.text.strip()[3:])


SALUTE_RE = re.compile(r"^\s*служу\s+мармеладу[\s!.,🫡]*$", re.IGNORECASE)


@dp.message(F.text.regexp(SALUTE_RE), F.from_user.id == OWNER_ID)
async def on_salute(message: Message):
    await message.answer("Служу Мармеладу, Виктор Майорович!🫡")


@dp.poll_answer()
async def handle_poll_answer(poll_answer: PollAnswer):
    if poll_answer.poll_id != quiz_state["active_poll_id"]:
        return
    if quiz_state.get("active_finalized"):
        return
    if not poll_answer.option_ids:
        return
    if poll_answer.option_ids[0] != quiz_state["active_correct"]:
        quiz_state["active_wrong_count"] = quiz_state.get("active_wrong_count", 0) + 1
        save_state()
        return

    user = poll_answer.user
    uid = str(user.id)
    adopt_manual_entry(uid, user)
    correct_users = quiz_state.setdefault("active_correct_users", [])
    if uid in correct_users:
        return
    correct_users.append(uid)

    player = quiz_state["scores"].setdefault(
        uid, {"name": user.first_name, "username": None, "score": 0}
    )
    player["name"] = user.first_name
    player["username"] = user.username

    if not quiz_state["first_blood_taken"]:
        player["score"] += FIRST_POINTS
        quiz_state["first_blood_taken"] = True
    else:
        player["score"] += OTHER_POINTS
    save_state()


async def main():
    os.makedirs(PACKS_DIR, exist_ok=True)
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    load_state()

    if automod_on() and quiz_state["automod_chat_id"]:
        ensure_automod_task()

    web_runner = await start_web_server()
    print("Бот запущен!")

    try:
        await dp.start_polling(bot)
    finally:
        if automod_task and not automod_task.done():
            automod_task.cancel()
            try:
                await automod_task
            except asyncio.CancelledError:
                pass
        await web_runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())