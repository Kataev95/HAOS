"""Small async wrapper around the JSON Telegram Bot API; no dependencies."""

import asyncio
import json
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener


class APIError(Exception):
    def __init__(self, code, retry_after=0):
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"Telegram Bot API: {code}")


class Skipped(Exception):
    """Recipient left or this post expired before being sent."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Telegram:
    def __init__(self, token):
        self._base = f"https://api.telegram.org/bot{token}/"
        self._next_global = 0.0
        self._next_chat = {}
        self._cleanup_at = 0.0
        self._wire_slots = asyncio.Semaphore(12)

    def _request(self, method, params, timeout):
        req = Request(
            self._base + method, data=json.dumps(params, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with build_opener(NoRedirect()).open(req, timeout=timeout) as response:
                data = json.load(response)
        except HTTPError as exc:
            with exc:
                try:
                    data = json.load(exc)
                except (ValueError, OSError):
                    raise APIError(exc.code) from None
        except (URLError, OSError, ValueError):
            raise APIError(0) from None
        if not data.get("ok"):
            raise APIError(data.get("error_code", 0), data.get("parameters", {}).get("retry_after", 0))
        return data["result"]

    async def _pace(self, chat, weight, guard):
        while True:
            if guard and not guard():
                raise Skipped()
            now = time.monotonic()
            if now >= self._cleanup_at:
                self._next_chat = {key: when for key, when in self._next_chat.items() if when > now}
                self._cleanup_at = now + 60
            ready = max(self._next_global, self._next_chat.get(chat, 0))
            if now >= ready:
                self._next_global = now + weight / 22
                self._next_chat[chat] = now + 1.05 * weight
                return
            await asyncio.sleep(min(ready - now, 0.5))

    async def call(self, method, *, guard=None, **params):
        sends_message = method.startswith("send") or method == "copyMessage"
        if method == "getUpdates":
            return await asyncio.to_thread(self._request, method, params, 40)
        for attempt in range(2):
            try:
                async with self._wire_slots:
                    if sends_message:
                        await self._pace(params["chat_id"], len(params.get("media", [])) or 1, guard)
                    elif guard and not guard():
                        raise Skipped()
                    return await asyncio.to_thread(self._request, method, params, 15)
            except APIError as exc:
                if not sends_message or attempt or exc.code != 429 or not exc.retry_after:
                    raise
                self._next_global = max(self._next_global, time.monotonic() + exc.retry_after)
                if not guard and exc.retry_after > 15:
                    raise
