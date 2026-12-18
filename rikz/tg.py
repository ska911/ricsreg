import asyncio
import json
import logging
import urllib.error
import urllib.request
import uuid

log = logging.getLogger(__name__)


class TgError(Exception):
    pass


def kb(*rows):
    """kb([("Текст", "data"), ...], [...]) -> reply_markup."""
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row] for row in rows]}


class Tg:
    def __init__(self, token: str):
        self.base = f"https://api.telegram.org/bot{token}/"

    def _post(self, method: str, data: bytes, headers: dict, timeout: int):
        req = urllib.request.Request(self.base + method, data=data, method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())["result"]
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise TgError(f"{method}: HTTP {e.code} {body}") from None
        except Exception as e:
            raise TgError(f"{method}: {type(e).__name__}") from None  # без URL — в нём токен

    async def call(self, method: str, _http_timeout: int = 20, **params):
        data = json.dumps(params).encode()
        return await asyncio.to_thread(self._post, method, data, {"Content-Type": "application/json"}, _http_timeout)

    async def send(self, chat_id: int, text: str, markup=None):
        try:
            p = {"chat_id": chat_id, "text": text[:4000], "parse_mode": "HTML", "disable_web_page_preview": True}
            if markup:
                p["reply_markup"] = markup
            return await self.call("sendMessage", **p)
        except TgError as e:
            log.warning("send to %s failed: %s", chat_id, e)

    async def photo(self, chat_id: int, png: bytes, caption: str = ""):
        b = uuid.uuid4().hex
        parts = []
        for k, v in (("chat_id", str(chat_id)), ("caption", caption[:1000])):
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        parts.append((f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="s.png"\r\n'
                      "Content-Type: image/png\r\n\r\n").encode() + png + b"\r\n")
        parts.append(f"--{b}--\r\n".encode())
        try:
            await asyncio.to_thread(self._post, "sendPhoto", b"".join(parts),
                                    {"Content-Type": f"multipart/form-data; boundary={b}"}, 40)
        except TgError as e:
            log.warning("photo to %s failed: %s", chat_id, e)

    async def delete(self, chat_id: int, message_id: int):
        try:
            await self.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except TgError:
            pass

    async def answer(self, cq_id: str):
        try:
            await self.call("answerCallbackQuery", callback_query_id=cq_id)
        except TgError:
            pass

    async def updates(self, offset: int):
        return await self.call("getUpdates", _http_timeout=60, timeout=45, offset=offset, allowed_updates=["message", "callback_query"])
