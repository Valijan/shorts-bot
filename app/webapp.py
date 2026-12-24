"""Сервер мини-приложения. Слушает только 127.0.0.1, наружу его выводит туннель (tunnel.py).
Любые данные, видео и действия — только по подписи Telegram пользователя из ALLOWED_USERS."""
import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiogram.types import MenuButtonDefault, MenuButtonWebApp, WebAppInfo
from aiohttp import web

from . import cards, tunnel, ui
from . import config as cfg

log = logging.getLogger(__name__)
PAGE = Path(__file__).parent / "web" / "index.html"
INIT_TTL = 86400         # подпись Telegram старше суток не принимаем
LINK_TTL = 900           # ссылка на видео живёт от 15 до 30 минут
KEY = secrets.token_bytes(32)   # подпись ссылок на видео; новая при каждом запуске
CID = re.compile(r"[A-Za-z0-9_-]{1,40}")
KINDS = {"mp4": "video/mp4", "jpg": "image/jpeg"}
HEAD = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
        "X-Robots-Tag": "noindex"}


def user_of(init: str, token: str, now: float | None = None) -> int:
    """Кто открыл приложение: id пользователя, если подпись Telegram верна и свежа; иначе 0."""
    try:
        d = dict(parse_qsl(init, strict_parsing=True, max_num_fields=30))
        given = d.pop("hash")
        key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        want = hmac.new(key, "\n".join(f"{k}={d[k]}" for k in sorted(d)).encode(), hashlib.sha256).hexdigest()
        if not token or not hmac.compare_digest(want.encode(), given.encode()):
            return 0
        age = (time.time() if now is None else now) - int(d["auth_date"])
        return int(json.loads(d["user"])["id"]) if -300 < age < INIT_TTL else 0
    except (KeyError, ValueError, TypeError):
        return 0


def _sig(name: str, exp: int) -> str:
    return hmac.new(KEY, f"{name}|{exp}".encode(), hashlib.sha256).hexdigest()[:40]


def link(name: str) -> str:
    exp = (int(time.time()) // LINK_TTL + 2) * LINK_TTL   # 15–30 минут; ссылка не меняется — телефон не качает заново
    return f"/f/{name}?e={exp}&s={_sig(name, exp)}"


def _links(x: dict, video: bool = False) -> dict:
    out = {**x, "cover": link(f"{x['id']}.jpg") if x.get("cover") else ""}
    return {**out, "video": link(f"{x['id']}.mp4")} if video else out


@web.middleware
async def guard(req: web.Request, handler):
    try:
        res = await handler(req)
    except web.HTTPException as e:
        res = web.Response(status=e.status)   # без подробностей: снаружи не видно, что здесь работает
    except (ConnectionError, asyncio.CancelledError):
        raise
    except Exception:
        log.exception("мини-приложение")
        res = web.Response(status=500)
    if not res.prepared:
        for k, v in HEAD.items():
            res.headers.setdefault(k, v)
    return res


def make_app(bot, token: str) -> web.Application:
    def who(req) -> int:
        uid = user_of(req.headers.get("X-Init", ""), token)
        if uid not in cfg.ALLOWED_USERS:
            raise web.HTTPForbidden()
        return uid

    async def page(_):
        nonce = secrets.token_urlsafe(16)
        text = PAGE.read_text(encoding="utf-8").replace("{{nonce}}", nonce)
        return web.Response(text=text, content_type="text/html", headers={"Content-Security-Policy": (
            f"default-src 'none'; script-src 'nonce-{nonce}' https://telegram.org; style-src 'unsafe-inline'; "
            "img-src 'self'; media-src 'self'; connect-src 'self'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors https://web.telegram.org https://*.telegram.org")})

    async def ping(_):
        return web.Response(status=204)

    async def cards_get(req):
        uid = who(req)

        def read():
            todo = cards.pending()
            return {"asks": ui.B.asks_open(uid), "left": len(todo), "clips": [_links(cards.info(c, m), True) for c, m in todo[:60]]}
        return web.json_response(await asyncio.to_thread(read))   # читает файлы всей очереди

    async def plan_get(req):
        who(req)
        p = await asyncio.to_thread(cards.plan)
        return web.json_response({**p, "items": [_links(x) for x in p["items"]]})

    async def act(req):
        uid = who(req)
        try:
            d = await req.json()
            cid, do = str(d["id"]), str(d["do"])
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None
        if not CID.fullmatch(cid):
            raise web.HTTPBadRequest()
        try:
            if do in ("yes", "no"):
                cards.decide(bot, cid, do, uid, str(d.get("key") or ""))
            elif do in ("fix", "longer"):
                said = await getattr(cards, do)(bot, cid, uid)
                now = dict(cards.pending()).get(cid)
                return web.json_response({"say": said, "clip": _links(cards.info(cid, now), True) if now else None})
            elif do == "undo":
                cards.undo(cid)
            elif do in ("up", "down"):
                cards.move(cid, -1 if do == "up" else 1)
            elif do == "off":
                cards.take_off(cid)
            else:
                raise web.HTTPBadRequest()
        except cards.Refuse as e:
            return web.json_response({"error": str(e)}, status=409)
        return web.json_response({"ok": True, "hold": cards.HOLD_S})

    async def answer(req):   # «Чей это стрим?» и «Резать без ИИ»
        uid = who(req)
        try:
            d = await req.json()
            key, arg = str(d["id"]), str(d["arg"])
        except (ValueError, KeyError, TypeError):
            raise web.HTTPBadRequest() from None
        if not any(a["id"] == key and arg in [o[0] for o in a["opts"]] for a in ui.B.asks_open(uid)) \
                or not await ui.B.ask_answer(bot, key, arg):
            return web.json_response({"error": "Это видео уже в работе"}, status=409)
        return web.json_response({"ok": True})

    async def file(req):
        name = req.match_info["name"]
        cid, _, ext = name.rpartition(".")
        try:
            exp = int(req.query["e"])
        except (KeyError, ValueError):
            raise web.HTTPForbidden() from None
        if exp < time.time() or not hmac.compare_digest(_sig(name, exp).encode(), req.query.get("s", "").encode()):
            raise web.HTTPForbidden()
        if ext not in KINDS or not CID.fullmatch(cid) or not (f := ui.B.OUTBOX / name).is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(f, headers={**HEAD, "Cache-Control": f"private, max-age={LINK_TTL}",
                                            "Content-Type": KINDS[ext]})

    app = web.Application(middlewares=[guard], client_max_size=4096)
    app.add_routes([web.get("/", page), web.get("/ping", ping), web.get("/api/cards", cards_get),
                    web.get("/api/plan", plan_get), web.post("/api/act", act),
                    web.post("/api/answer", answer), web.get("/f/{name}", file)])
    return app


async def _menu(bot):
    """Кнопка у поля ввода всегда ведёт на текущий адрес; приложения нет — обычное меню команд."""
    seen, retry = {}, {}
    while True:
        url = tunnel.STATE["url"]
        for u in [u for u in cfg.ALLOWED_USERS if seen.get(u) != url and time.time() > retry.get(u, 0)]:
            btn = MenuButtonWebApp(text="Клипы", web_app=WebAppInfo(url=url + "/")) if url else MenuButtonDefault()
            try:
                await bot.set_chat_menu_button(chat_id=u, menu_button=btn)
                seen[u] = url
            except Exception as e:   # например, гость ещё не писал боту: остальным это не мешает
                retry[u] = time.time() + 600
                log.warning("кнопка меню: %s", e)
        await asyncio.sleep(5)


async def start(bot, token: str):
    runner = web.AppRunner(make_app(bot, token), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    await asyncio.gather(_menu(bot), tunnel.run(port, cards.on))
