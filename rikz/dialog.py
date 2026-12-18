"""Диалог с пользователем: знакомство -> логин/пароль -> проверка входа -> предметы -> мониторинг."""
import asyncio
import html
import logging
import re
import time

from rikz import config
from rikz.crypto import encrypt
from rikz.db import DB
from rikz.scheduler import Scheduler, describe
from rikz.tg import Tg, kb

log = logging.getLogger(__name__)
e = html.escape

WELCOME = (
    "👋 Привет! Я слежу за свободными местами на РТ в личном кабинете reg.rikc.by и могу "
    "записать вас автоматически, как только место освободится.\n\n"
    "<b>Как это работает</b>\n"
    "1. Вы вводите логин (e-mail) и пароль от кабинета — я проверяю вход.\n"
    "2. Выбираете предмет, область и пункт тестирования.\n"
    "3. Я периодически проверяю сеансы и пишу вам сюда.\n\n"
    "<b>О безопасности</b>\n"
    "• Пароль хранится в зашифрованном виде и нужен только для входа в кабинет от вашего имени. "
    "Сообщение с паролем я сразу удаляю из чата.\n"
    "• Удалить всё можно в любой момент: /delete.\n"
    "• Это неофициальный бот. Автоматизация может не нравиться правилам сайта, а сайт может измениться "
    "и бот перестанет работать — вы используете его на свой риск и сами отвечаете за запись.\n"
    "• Советую пароль, который вы нигде больше не используете."
)

DATE_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")


def main_menu(u: dict, has_tasks: bool):
    toggle = ("⏸ Пауза", "m:pause") if u["active"] else ("▶️ Возобновить", "m:resume")
    return kb([("➕ Добавить предмет", "m:add"), ("📋 Мои предметы", "m:tasks")],
              [("📊 Статус", "m:status"), ("⚙️ Настройки", "m:settings")],
              [toggle, ("🔑 Сменить логин/пароль", "m:relogin")],
              [("🗑 Удалить мои данные", "m:delete")])


class Dialog:
    def __init__(self, db: DB, tg: Tg, sched: Scheduler):
        self.db, self.tg, self.sched = db, tg, sched

    # --- вход ------------------------------------------------------------
    async def on_update(self, upd: dict):
        try:
            if "message" in upd:
                await self.on_message(upd["message"])
            elif "callback_query" in upd:
                await self.on_callback(upd["callback_query"])
        except Exception:
            log.exception("update handling failed")

    async def on_message(self, m: dict):
        if m["chat"]["type"] != "private":
            return
        chat = m["chat"]["id"]
        text = (m.get("text") or "").strip()
        if not text:
            return
        u = self.db.get_user(chat)
        if text.startswith("/"):
            return await self.on_command(chat, m, text.split()[0].split("@")[0].lower(), u)
        if not u:
            return await self.start(chat)

        st = u["state"]
        if st == "ask_login":
            if "@" not in text and not re.fullmatch(r"[\w.+\-]{3,}", text):
                return await self.tg.send(chat, "Это не похоже на логин. Введите e-mail, который вы используете для входа.")
            self.db.set_tmp(chat, {"login": text})
            self.db.set_user(chat, state="ask_password")
            await self.tg.send(chat, "Теперь пароль. Я удалю это сообщение сразу после получения.")
        elif st == "ask_password":
            await self.tg.delete(chat, m["message_id"])
            await self.finish_login(chat, self.db.tmp(chat).get("login", ""), text)
        elif st == "t_subject_text":
            await self.wizard_set(chat, subject=text[:80], next_state="t_lang")
        elif st == "t_point_load":
            await self.tg.send(chat, "Ещё загружаю список пунктов, подождите немного ⏳")
        elif st == "t_point":
            # пока показан список — текст работает как поиск по нему
            pts = self.db.tmp(chat).get("points") or []
            if not pts:
                return await self.wizard_set(chat, point=text[:120], next_state="t_date")
            t = self.db.tmp(chat)
            t["flt"] = text[:60]
            self.db.set_tmp(chat, t)
            await self.show_points(chat)
        elif st == "t_point_text":
            await self.wizard_set(chat, point=text[:120], next_state="t_date")
        elif st == "t_date_text":
            if not DATE_RE.match(text):
                return await self.tg.send(chat, "Формат даты: ДД.ММ.ГГГГ, например 15.06.2027.")
            await self.wizard_set(chat, date=text, next_state="t_auto")
        else:
            await self.menu(chat)

    async def on_command(self, chat: int, m: dict, cmd: str, u: dict | None):
        if cmd == "/start":
            if not u or u["state"] == "consent" or not u["login_ok"] and not u["login"]:
                return await self.start(chat)
            return await self.menu(chat)
        if not u:
            return await self.start(chat)
        if cmd == "/cancel":
            self.db.set_user(chat, state="idle")
            return await self.menu(chat, "Отменил.")
        if cmd in ("/menu", "/help"):
            return await self.menu(chat)
        if cmd == "/add":
            return await self.wizard_start(chat)
        if cmd == "/tasks":
            return await self.show_tasks(chat)
        if cmd == "/status":
            return await self.show_status(chat)
        if cmd == "/settings":
            return await self.show_settings(chat)
        if cmd == "/pause":
            return await self.set_active(chat, False)
        if cmd == "/resume":
            return await self.set_active(chat, True)
        if cmd == "/relogin":
            return await self.ask_login(chat)
        if cmd == "/delete":
            return await self.tg.send(chat, "Удалить ваш логин, пароль, все предметы и настройки? Это необратимо.",
                                      kb([("Да, удалить всё", "m:delete_yes"), ("Отмена", "m:menu")]))
        if cmd == "/stats" and chat == config.ADMIN_CHAT_ID:
            return await self.tg.send(chat, "<pre>" + e(str(self.db.stats())) + "</pre>")
        await self.menu(chat)

    # --- знакомство и вход ----------------------------------------------------
    async def start(self, chat: int):
        if not self.db.get_user(chat) and self.db.count_users() >= config.MAX_USERS:
            return await self.tg.send(chat, "Сейчас все места заняты, бот принимает ограниченное число пользователей. "
                                            "Попробуйте позже.")
        self.db.create_user(chat)
        self.db.set_user(chat, state="consent")
        await self.tg.send(chat, WELCOME, kb([("Понятно, продолжить", "c:yes")]))

    async def ask_login(self, chat: int):
        self.db.set_user(chat, state="ask_login")
        await self.tg.send(chat, "Введите логин (e-mail) от личного кабинета reg.rikc.by.")

    async def finish_login(self, chat: int, login: str, password: str):
        self.db.set_user(chat, state="checking")
        await self.tg.send(chat, "Пробую войти в кабинет, это займёт до минуты…")
        err = await self.sched.check_login(chat, login, password)
        if err:
            self.db.set_user(chat, state="ask_login")
            return await self.tg.send(chat, f"❌ Не получилось войти: {e(err)}\n\nВведите логин (e-mail) ещё раз. "
                                            "Не пробуйте много раз подряд, чтобы аккаунт не заблокировали.")
        self.db.set_user(chat, login=login, pw_enc=encrypt(password), login_ok=1, state="idle", tmp="{}")
        if self.db.tasks(chat):
            self.db.set_user(chat, active=1, next_check=0)
            return await self.menu(chat, "✅ Вход выполнен, данные обновлены. Мониторинг продолжается.")
        await self.tg.send(chat, "✅ Вход выполнен! Теперь выберем, на что записываться.")
        await self.wizard_start(chat)

    # --- мастер добавления предмета ---------------------------------------------
    async def wizard_start(self, chat: int):
        u = self.db.get_user(chat)
        if not u["login_ok"]:
            return await self.ask_login(chat)
        self.db.set_tmp(chat, {})
        self.db.set_user(chat, state="t_subject")
        rows = [[(s, f"w:sub:{i}")] for i, s in enumerate(config.SUBJECTS)]
        pairs = [rows[i][0:1] + (rows[i + 1][0:1] if i + 1 < len(rows) else []) for i in range(0, len(rows), 2)]
        pairs.append([("✏️ Другой (ввести вручную)", "w:subx")])
        await self.tg.send(chat, "На какой предмет записываемся?", kb(*pairs))

    async def wizard_set(self, chat: int, next_state: str, **kw):
        t = self.db.tmp(chat)
        t.update(kw)
        self.db.set_tmp(chat, t)
        self.db.set_user(chat, state=next_state)
        if next_state == "t_lang":
            rows = [[(l.capitalize(), f"w:lang:{i}") for i, l in enumerate(config.LANGS)]]
            await self.tg.send(chat, "Язык теста?", kb(*rows))
        elif next_state == "t_region":
            r = config.REGIONS
            rows = [[(x, f"w:reg:{i}") for i, x in list(enumerate(r))[j:j + 2]] for j in range(0, len(r), 2)]
            await self.tg.send(chat, "Область (или Минск)?", kb(*[[(x, d) for x, d in row] for row in rows]))
        elif next_state == "t_point":
            await self.load_points(chat)
        elif next_state == "t_date":
            await self.tg.send(chat, "Нужна конкретная дата?", kb([("Любая дата", "w:date:any"), ("Ввести дату", "w:date:set")]))
        elif next_state == "t_date_text":
            await self.tg.send(chat, "Введите дату в формате ДД.ММ.ГГГГ.")
        elif next_state == "t_auto":
            await self.tg.send(chat, "Что делать, когда место появится?",
                               kb([("🤖 Записать автоматически", "w:auto:1")], [("🔔 Только уведомить", "w:auto:0")]))

    async def load_points(self, chat: int, force: bool = False):
        """Берёт список пунктов с сайта (или из кэша) и показывает кнопками."""
        t = self.db.tmp(chat)
        self.db.set_user(chat, state="t_point_load")
        await self.tg.send(chat, "🔎 Загружаю список пунктов тестирования из кабинета, это может занять до минуты…")
        points, err = await self.sched.fetch_points(chat, t["subject"], t["lang"], t["region"], force=force)
        if not self.db.get_user(chat):  # пока грузили, человек мог удалить данные
            return
        t = self.db.tmp(chat)
        if not points:
            t["points"] = []
            self.db.set_tmp(chat, t)
            self.db.set_user(chat, state="t_point_text")
            return await self.tg.send(chat, f"Не получилось загрузить список ({e(err or 'неизвестная ошибка')}).\n"
                                            "Введите пункт вручную — название или его часть, как на сайте.",
                                      kb([("🔄 Попробовать снова", "w:ptr")]))
        t["points"], t["flt"] = points, ""
        self.db.set_tmp(chat, t)
        self.db.set_user(chat, state="t_point")
        await self.show_points(chat)

    async def show_points(self, chat: int, page: int = 0):
        t = self.db.tmp(chat)
        pts, flt = t.get("points") or [], (t.get("flt") or "").strip().lower()
        view = [i for i, p in enumerate(pts) if not flt or flt in p.lower()]
        if not view:
            return await self.tg.send(chat, f"По запросу «{e(flt)}» ничего не нашёл.",
                                      kb([("Показать все", "w:ptall")], [("✏️ Ввести вручную", "w:ptx")]))
        size = config.POINTS_PAGE
        pages = (len(view) + size - 1) // size
        page = max(0, min(page, pages - 1))
        rows = [[(pts[i][:60], f"w:pt:{i}")] for i in view[page * size:(page + 1) * size]]
        nav = []
        if page > 0:
            nav.append(("◀️", f"w:ptp:{page - 1}"))
        if pages > 1:
            nav.append((f"{page + 1}/{pages}", f"w:ptp:{page}"))
        if page < pages - 1:
            nav.append(("▶️", f"w:ptp:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([("✏️ Вручную", "w:ptx"), ("🔄 Обновить", "w:ptr")])
        if flt:
            rows.append([("Показать все", "w:ptall")])
        head = f"Выберите пункт тестирования ({len(view)} из {len(pts)}):"
        await self.tg.send(chat, head + "\n<i>Можно написать часть названия — отфильтрую список.</i>", kb(*rows))

    async def wizard_finish(self, chat: int, auto: bool):
        t = self.db.tmp(chat)
        t["auto_book"] = int(auto)
        if not all(t.get(k) for k in ("subject", "lang", "region", "point")):
            self.db.set_user(chat, state="idle")
            return await self.menu(chat, "Что-то пошло не так, давайте заново: /add")
        tid = self.db.add_task(chat, t)
        self.db.set_tmp(chat, {})
        self.db.set_user(chat, state="idle", active=1, next_check=0)
        task = self.db.get_task(chat, tid)
        d = f"\nДата: {e(task['date'])}" if task["date"] else ""
        await self.tg.send(chat, f"✅ Готово!\n<b>{e(task['subject'])}</b> ({e(task['lang'])})\n"
                                 f"{e(task['region'])}, {e(task['point'])}{d}\n"
                                 f"Режим: {'автозапись' if auto else 'только уведомления'}.\n\n"
                                 "Проверяю предмет в кабинете…")
        asyncio.create_task(self.sched.probe_task(chat, task))
        await self.menu(chat)

    # --- callbacks ----------------------------------------------------------
    async def on_callback(self, cq: dict):
        await self.tg.answer(cq["id"])
        msg = cq.get("message")
        if not msg:
            return
        chat, data = msg["chat"]["id"], cq.get("data", "")
        u = self.db.get_user(chat)
        if data == "c:yes":
            if not u:
                return await self.start(chat)
            return await self.ask_login(chat)
        if not u:
            return await self.start(chat)
        kind, _, arg = data.partition(":")

        if kind == "w":
            if u["state"] not in ("t_subject", "t_lang", "t_region", "t_date", "t_auto", "t_point", "t_subject_text", "t_date_text", "t_point_text"):
                return
            what, _, val = arg.partition(":")
            if what == "sub" and val.isdigit() and int(val) < len(config.SUBJECTS):
                await self.wizard_set(chat, subject=config.SUBJECTS[int(val)], next_state="t_lang")
            elif what == "subx":
                self.db.set_user(chat, state="t_subject_text")
                await self.tg.send(chat, "Введите название предмета точно так, как оно написано в кабинете.")
            elif what == "lang" and val.isdigit() and int(val) < len(config.LANGS):
                await self.wizard_set(chat, lang=config.LANGS[int(val)], next_state="t_region")
            elif what == "reg" and val.isdigit() and int(val) < len(config.REGIONS):
                await self.wizard_set(chat, region=config.REGIONS[int(val)], next_state="t_point")
            elif what == "pt" and val.isdigit() and u["state"] == "t_point":
                pts = self.db.tmp(chat).get("points") or []
                if int(val) < len(pts):
                    await self.wizard_set(chat, point=pts[int(val)], next_state="t_date")
            elif what == "ptp" and val.isdigit() and u["state"] == "t_point":
                await self.show_points(chat, int(val))
            elif what == "ptall" and u["state"] == "t_point":
                t = self.db.tmp(chat)
                t["flt"] = ""
                self.db.set_tmp(chat, t)
                await self.show_points(chat)
            elif what == "ptx":
                self.db.set_user(chat, state="t_point_text")
                await self.tg.send(chat, "Введите название пункта или его часть, как на сайте. "
                                         "Например: <i>Витебский государственный технологический</i>.")
            elif what == "ptr":
                await self.load_points(chat, force=True)
            elif what == "date":
                if val == "any":
                    await self.wizard_set(chat, date="", next_state="t_auto")
                else:
                    await self.wizard_set(chat, next_state="t_date_text")
            elif what == "auto" and u["state"] == "t_auto":
                await self.wizard_finish(chat, val == "1")
        elif kind == "m":
            if arg == "add":
                await self.wizard_start(chat)
            elif arg == "tasks":
                await self.show_tasks(chat)
            elif arg == "status":
                await self.show_status(chat)
            elif arg == "settings":
                await self.show_settings(chat)
            elif arg == "pause":
                await self.set_active(chat, False)
            elif arg == "resume":
                await self.set_active(chat, True)
            elif arg == "relogin":
                await self.ask_login(chat)
            elif arg == "menu":
                await self.menu(chat)
            elif arg == "delete":
                await self.tg.send(chat, "Удалить ваш логин, пароль, все предметы и настройки? Это необратимо.",
                                   kb([("Да, удалить всё", "m:delete_yes"), ("Отмена", "m:menu")]))
            elif arg == "delete_yes":
                self.db.delete_user(chat)
                self.sched.sessions.pop(chat, None)
                await self.tg.send(chat, "Готово, все ваши данные удалены. Если захотите вернуться — /start.")
        elif kind == "td" and arg.isdigit():
            self.db.delete_task(chat, int(arg))
            await self.show_tasks(chat, "Удалил.")
        elif kind == "s":
            await self.on_setting(chat, u, arg)

    # --- настройки ------------------------------------------------------------
    async def on_setting(self, chat: int, u: dict, arg: str):
        what, _, val = arg.partition(":")
        if what == "int" and val.isdigit() and int(val) in config.INTERVALS_MIN:
            self.db.set_user(chat, interval_min=int(val))
        elif what == "stat" and val.isdigit() and int(val) in dict(config.STATUS_OPTIONS):
            self.db.set_user(chat, status_min=int(val), last_status=time.time())
        elif what == "scr":
            self.db.set_user(chat, screens=0 if u["screens"] else 1)
        await self.show_settings(chat)

    async def show_settings(self, chat: int):
        u = self.db.get_user(chat)
        iv = [(("● " if u["interval_min"] == m else "") + f"{m} мин", f"s:int:{m}") for m in config.INTERVALS_MIN]
        st = [(("● " if u["status_min"] == v else "") + n, f"s:stat:{v}") for v, n in config.STATUS_OPTIONS]
        scr = f"Скриншоты: {'вкл ✅' if u['screens'] else 'выкл ❌'}"
        await self.tg.send(chat, "⚙️ <b>Настройки</b>\n"
                                 "• Как часто проверять места\n• Периодические отчёты «что вижу»\n"
                                 "• Скриншоты (раз в час, когда мест нет)\n\n"
                                 "Уведомления о найденном месте и записи приходят всегда.",
                           kb(iv, st, [(scr, "s:scr")], [("← Меню", "m:menu")]))

    async def set_active(self, chat: int, on: bool):
        u = self.db.get_user(chat)
        if on and not u["login_ok"]:
            return await self.ask_login(chat)
        self.db.set_user(chat, active=int(on), next_check=0 if on else u["next_check"])
        await self.menu(chat, "▶️ Мониторинг включён." if on else "⏸ Мониторинг на паузе.")

    # --- экраны -------------------------------------------------------------
    async def menu(self, chat: int, prefix: str = ""):
        u = self.db.get_user(chat)
        n = len(self.db.tasks(chat))
        state = "работает ✅" if u["active"] and u["login_ok"] else "на паузе ⏸"
        await self.tg.send(chat, f"{prefix}\n<b>Мониторинг {state}</b>. Активных предметов: {n}. "
                                 f"Проверка каждые {u['interval_min']} мин.".strip(), main_menu(u, n > 0))

    async def show_tasks(self, chat: int, prefix: str = ""):
        tasks = self.db.all_tasks(chat)
        if not tasks:
            return await self.tg.send(chat, f"{prefix}\nПока ничего нет. Добавьте предмет: /add".strip(),
                                      kb([("➕ Добавить предмет", "m:add")]))
        lines = [f"{'🟢' if t['active'] else '⚪️'} {describe(t)} ({e(t['lang'])}, "
                 f"{'автозапись' if t['auto_book'] else 'уведомления'})" for t in tasks]
        rows = [[(f"🗑 {t['subject']}", f"td:{t['id']}")] for t in tasks]
        await self.tg.send(chat, f"{prefix}\n<b>Мои предметы</b> (🟢 — идёт мониторинг, ⚪️ — завершён)\n"
                                 + "\n".join(lines), kb(*rows, [("← Меню", "m:menu")]))

    async def show_status(self, chat: int):
        tasks = self.db.all_tasks(chat)
        if not tasks:
            return await self.tg.send(chat, "Предметов нет. /add")
        lines = [f"{'🟢' if t['active'] else '⚪️'} {describe(t)}\n   проверок: {t['checks']}; {e(t['last_line'] or 'ещё не проверял')}"
                 for t in tasks]
        await self.tg.send(chat, "📊 <b>Статус</b>\n" + "\n".join(lines), kb([("← Меню", "m:menu")]))
