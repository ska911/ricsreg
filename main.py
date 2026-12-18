import asyncio
import logging
import os
import sys
import urllib.request

from rikz import config
from rikz.db import DB
from rikz.dialog import Dialog
from rikz.scheduler import Scheduler
from rikz.tg import Tg, TgError

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("rikz-bot")


SELF_URL = os.getenv("SELF_URL") or os.getenv("RENDER_EXTERNAL_URL") or "https://ricsreg.onrender.com"
KEEPALIVE_SEC = int(os.getenv("KEEPALIVE_SEC", "600"))  # 10 минут


async def health(reader, writer):
    """Минимальный HTTP-ответ, чтобы Render видел открытый порт."""
    try:
        await reader.read(1024)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
    finally:
        writer.close()


def _ping():
    with urllib.request.urlopen(SELF_URL, timeout=20) as r:
        return r.status


async def keepalive():
    """Раз в KEEPALIVE_SEC стучится на свой URL, чтобы Render не усыплял сервис."""
    await asyncio.sleep(30)  # дать серверу подняться
    while True:
        try:
            status = await asyncio.to_thread(_ping)
            log.info("keepalive: success (%s) %s", status, SELF_URL)
        except Exception as exc:
            log.warning("keepalive: fail %s: %s", SELF_URL, exc)
        await asyncio.sleep(KEEPALIVE_SEC)


async def poll(tg: Tg, dlg: Dialog):
    offset = 0
    while True:
        try:
            for upd in await tg.updates(offset):
                offset = upd["update_id"] + 1
                asyncio.create_task(dlg.on_update(upd))
        except TgError as exc:
            log.warning("getUpdates: %s", exc)
            await asyncio.sleep(5)
        except Exception:
            log.exception("poll loop error")
            await asyncio.sleep(5)


async def main():
    if not config.BOT_TOKEN:
        sys.exit("TELEGRAM_BOT_TOKEN не задан")
    from rikz.crypto import encrypt
    encrypt("self-test")  # падаем сразу, если ENCRYPTION_KEY не задан или неверный
    db, tg = DB(config.DB_PATH), Tg(config.BOT_TOKEN)
    sched = Scheduler(db, tg)
    await asyncio.start_server(health, "0.0.0.0", int(os.getenv("PORT", "10000")))
    await tg.call("deleteWebhook")
    log.info("bot started, users: %s", db.count_users())
    await asyncio.gather(poll(tg, Dialog(db, tg, sched)), sched.run(), keepalive())


if __name__ == "__main__":
    asyncio.run(main())
