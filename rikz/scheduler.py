"""Фоновый мониторинг: раз в несколько секунд берёт пользователей, чья очередь подошла,
и проверяет их предметы в общем браузере (отдельный контекст на каждого)."""
import asyncio
import html
import logging
import random
import time

from playwright.async_api import async_playwright

from rikz import config, site
from rikz.crypto import decrypt
from rikz.db import DB
from rikz.tg import Tg, kb

log = logging.getLogger(__name__)
UNKNOWN_NOTIFY_SEC = 6 * 3600
FOUND_COOLDOWN_SEC = 600
CLICKED_COOLDOWN_SEC = 3600


def _e(s) -> str:
    return html.escape(str(s))


def describe(t: dict) -> str:
    return f"{_e(t['subject'])} · {_e(t['point'])}"


class Scheduler:
    def __init__(self, db: DB, tg: Tg):
        self.db, self.tg = db, tg
        self.sem = asyncio.Semaphore(config.MAX_BROWSERS)
        self._pw = None
        self._browser = None
        self._lock = asyncio.Lock()
        self.running: set[int] = set()
        self.sessions: dict[int, dict] = {}  # chat_id -> storage_state (только в памяти)

    # --- браузер ---------------------------------------------------------
    async def _get_browser(self):
        async with self._lock:
            if self._pw is None:
                self._pw = await async_playwright().start()
            if self._browser is None or not self._browser.is_connected():
                self._browser = await self._pw.chromium.launch(
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            return self._browser

    async def _new_page(self, chat_id: int | None):
        browser = await self._get_browser()
        ctx = await browser.new_context(storage_state=self.sessions.get(chat_id) if chat_id else None,
                                        locale="ru-RU", viewport={"width": 1280, "height": 1400})
        page = await ctx.new_page()
        page.set_default_timeout(45000)
        return ctx, page

    # --- разовые проверки для диалога -----------------------------------
    async def check_login(self, chat_id: int, login: str, password: str) -> str | None:
        """None = вошли, иначе текст ошибки."""
        async with self.sem:
            ctx = None
            try:
                ctx, page = await self._new_page(None)
                await site.check_login(page, site.Cfg(login, password, ""))
                self.sessions[chat_id] = await ctx.storage_state()
                return None
            except site.LoginError as exc:
                return str(exc)
            except Exception as exc:
                log.exception("login check failed")
                return f"сайт не ответил или изменился ({type(exc).__name__}). Попробуйте позже"
            finally:
                if ctx:
                    await ctx.close()

    async def probe_task(self, chat_id: int, task: dict):
        """Проверка новой задачи; результат отправляется пользователю."""
        user = self.db.get_user(chat_id)
        pw = decrypt(user["pw_enc"]) if user and user["pw_enc"] else None
        if not pw:
            return
        cfg = self._cfg(user, task, pw)
        async with self.sem:
            ctx = None
            try:
                ctx, page = await self._new_page(chat_id)
                status, info, png = await site.probe(page, cfg)
            except Exception as exc:
                log.exception("probe failed")
                await self.tg.send(chat_id, f"Не смог проверить предмет: {_e(type(exc).__name__)}. "
                                            "Мониторинг всё равно начнётся, я сообщу, если что-то не так.")
                return
            finally:
                if ctx:
                    await ctx.close()
        if status == "ok":
            await self.tg.send(chat_id, f"✅ Предмет «{_e(task['subject'])}» найден в кабинете, {_e(info)}.\n"
                                        "Начинаю следить за местами.")
        else:
            await self.tg.send(chat_id, f"⚠️ {_e(info).capitalize()}.\nНазвание предмета должно совпадать с тем, "
                                        "что написано в кабинете. Удалите задачу в «Мои предметы» и добавьте заново.")
            if png:
                await self.tg.photo(chat_id, png, "Что я вижу в кабинете")

    async def fetch_points(self, chat_id: int, subject: str, lang: str, region: str,
                           force: bool = False) -> tuple[list[str], str | None]:
        """Список пунктов тестирования для кнопок. Кэш на POINTS_TTL_SEC (общий для всех пользователей)."""
        key = "|".join(x.lower() for x in (subject, lang, region))
        if not force:
            cached = self.db.get_points(key, config.POINTS_TTL_SEC)
            if cached:
                return cached, None
        user = self.db.get_user(chat_id)
        pw = decrypt(user["pw_enc"]) if user and user["pw_enc"] else None
        if not pw:
            return [], "нет сохранённого пароля"
        cfg = site.Cfg(login=user["login"], password=pw, subject=subject, lang=lang, region=region)
        async with self.sem:
            ctx = None
            try:
                ctx, page = await self._new_page(chat_id)
                points, err = await site.list_points(page, cfg)
                self.sessions[chat_id] = await ctx.storage_state()
            except site.LoginError as exc:
                return [], f"не удалось войти: {exc}"
            except Exception as exc:
                log.exception("fetch_points failed")
                return [], f"сайт не ответил ({type(exc).__name__})"
            finally:
                if ctx:
                    await ctx.close()
        if points:
            self.db.set_points(key, points)
            return points, None
        stale = self.db.get_points(key, 10 ** 9)  # хотя бы старый список лучше, чем ничего
        return (stale, None) if stale else ([], err)

    @staticmethod
    def _cfg(user: dict, t: dict, password: str) -> site.Cfg:
        return site.Cfg(login=user["login"], password=password, subject=t["subject"], lang=t["lang"],
                        region=t["region"], point=t["point"], date=t["date"], auto_book=bool(t["auto_book"]))

    # --- главный цикл ----------------------------------------------------
    async def run(self):
        log.info("scheduler started")
        while True:
            try:
                now = time.time()
                for u in self.db.due_users(now):
                    if u["chat_id"] in self.running:
                        continue
                    self.running.add(u["chat_id"])
                    asyncio.create_task(self._guarded(u))
            except Exception:
                log.exception("scheduler tick failed")
            await asyncio.sleep(5)

    async def _guarded(self, u: dict):
        cid = u["chat_id"]
        try:
            async with self.sem:
                await self._run_user(u)
        except Exception:
            log.exception("user %s cycle failed", cid)
        finally:
            self.running.discard(cid)
            fresh = self.db.get_user(cid)
            if fresh:
                gap = max(fresh["interval_min"] * 60, config.MIN_INTERVAL_SEC)
                self.db.set_user(cid, next_check=time.time() + gap * random.uniform(0.8, 1.2))

    async def _run_user(self, u: dict):
        cid = u["chat_id"]
        password = decrypt(u["pw_enc"] or "")
        tasks = self.db.tasks(cid, only_due=time.time())
        if not tasks:
            return
        if not password:
            self.db.set_user(cid, active=0, login_ok=0)
            await self.tg.send(cid, "⛔ Не могу расшифровать сохранённый пароль. Введите данные заново: /relogin")
            return
        ctx = None
        try:
            ctx, page = await self._new_page(cid)
            for t in tasks:
                cfg = self._cfg(u, t, password)
                want_shot = bool(u["screens"]) and (t["checks"] == 0 or time.time() - t["last_shot"] >= config.SCREENSHOT_GAP_SEC)
                try:
                    res = await site.cycle(page, cfg, shot=want_shot)
                except site.LoginError:
                    raise
                except Exception:
                    log.exception("task %s failed", t["id"])
                    self.db.set_task(t["id"], last_line="ошибка проверки (временная)")
                    continue
                await self._handle(u, t, res, want_shot)
            self.sessions[cid] = await ctx.storage_state()
        except site.LoginError as exc:
            self.sessions.pop(cid, None)
            self.db.set_user(cid, active=0, login_ok=0)
            await self.tg.send(cid, f"⛔ Не удалось войти в кабинет ({_e(exc)}).\nМониторинг остановлен, чтобы "
                                    "аккаунт не заблокировали. Обновите данные: /relogin")
        finally:
            if ctx:
                await ctx.close()
        await self._maybe_status(cid)

    async def _handle(self, u: dict, t: dict, res: site.Result, want_shot: bool):
        cid, tid, now = u["chat_id"], t["id"], time.time()
        line = f"{res.status} — {res.info}"
        checks = t["checks"] + 1
        streak = t["unknown_streak"] + 1 if res.status == "unknown" else 0
        self.db.set_task(tid, checks=checks, unknown_streak=streak, last_line=line)
        name = describe(t)
        log.info("user=%s task=%s %s", cid, tid, line)

        if t["checks"] == 0:
            await self.tg.send(cid, f"Первая проверка ({name}): {_e(res.info)}")
        if res.png and u["screens"] and res.status in ("none", "unknown") and want_shot:
            self.db.set_task(tid, last_shot=now)
            await self.tg.photo(cid, res.png, f"{res.caption or 'Что вижу на странице'}"[:900])

        if res.status == "booked":
            self.db.set_task(tid, active=0)
            await self.tg.send(cid, f"✅ <b>Записал!</b> {name}\nНажал «Пройти», счётчик сеансов стал 0. "
                                    "Проверьте запись в кабинете.")
            if res.png:
                await self.tg.photo(cid, res.png, "Экран после «Пройти»")
        elif res.status == "clicked":
            self.db.set_task(tid, active=0)  # не жмём повторно, чтобы не записаться дважды
            await self.tg.send(cid, f"⚠️ {name}: нажал «Пройти», но запись не подтверждена. "
                                    "Зайдите в кабинет и проверьте. Задачу остановил, чтобы не записать дважды.")
            if res.png:
                await self.tg.photo(cid, res.png, "Экран после «Пройти»")
        elif res.status == "found":
            self.db.set_task(tid, next_check=now + FOUND_COOLDOWN_SEC)
            await self.tg.send(cid, f"🔔 <b>Появилось место!</b> {name}\nАвтозапись выключена — зайдите в кабинет "
                                    "и нажмите «Пройти».")
            if res.png:
                await self.tg.photo(cid, res.png, "Страница пункта")
        elif res.status == "already":
            self.db.set_task(tid, active=0)
            await self.tg.send(cid, f"ℹ️ {name}: запись уже оформлена (доступных сеансов 0). Задачу остановил.")
        elif res.status == "unknown" and streak >= 3 and now - t["last_unknown"] > UNKNOWN_NOTIFY_SEC:
            self.db.set_task(tid, last_unknown=now)
            await self.tg.send(cid, f"⚠️ {name}: не разобрался со страницей — {_e(res.info)}")
            if res.png:
                await self.tg.photo(cid, res.png, "Что вижу")

    async def _maybe_status(self, cid: int):
        u = self.db.get_user(cid)
        if not u or not u["status_min"] or time.time() - u["last_status"] < u["status_min"] * 60:
            return
        self.db.set_user(cid, last_status=time.time())
        lines = [f"• {describe(t)}: проверок {t['checks']}, {_e(t['last_line'] or '—')}" for t in self.db.tasks(cid)]
        if lines:
            await self.tg.send(cid, "🔎 Отчёт о мониторинге:\n" + "\n".join(lines))
