"""Публикация в TikTok и Instagram Reels через браузер на ПК — тот же профиль Chrome, что и для YouTube.

Вход в каждую соцсеть делается один раз руками (login_window), дальше бот загружает сам и без окон.
Сайты часто меняют вёрстку: при ошибке сохраняем скриншот, чтобы быстро поправить селекторы.
Клипы 18+ сюда не грузим — у TikTok и Instagram нет возрастной отметки, за такое легко получить бан.
"""
import logging
import re
import time
from pathlib import Path

from . import config as cfg
from .ytupload import _click_first, _context

log = logging.getLogger(__name__)

SITES = {
    "tt": {"name": "TikTok", "login": "https://www.tiktok.com/login", "home": "https://www.tiktok.com/",
           "upload": "https://www.tiktok.com/tiktokstudio/upload", "cookie": "sessionid", "domain": "tiktok.com"},
    "ig": {"name": "Instagram", "login": "https://www.instagram.com/accounts/login/",
           "home": "https://www.instagram.com/", "cookie": "sessionid", "domain": "instagram.com"},
}


def _has_session(ctx, key: str) -> bool:
    s = SITES[key]
    return any(c["name"] == s["cookie"] and s["domain"] in c["domain"] and c.get("value")
               for c in ctx.cookies())


def login_window(key: str, timeout: int = 900, chan: str = "game") -> tuple[bool, str]:
    """Открывает окно на ПК со страницей входа; ждём, пока появится сессия (до 15 минут).
    chan: "game" — аккаунты для игр, "kino" — отдельные аккаунты для фильмов (свой профиль браузера)."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = _context(p, headless=False, chan=chan)
        try:   # ctx.close() обязателен: только он отпускает блокировку профиля
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(SITES[key]["login"], wait_until="domcontentloaded", timeout=120000)
            t0 = time.time()
            while time.time() - t0 < timeout:
                try:
                    if _has_session(ctx, key):
                        time.sleep(4)
                        return True, SITES[key]["name"]
                except Exception:   # окно закрыли руками
                    return False, "окно входа закрыто"
                if not ctx.pages:
                    return False, "окно входа закрыто"
                time.sleep(2)
            return False, "не дождался входа (15 минут)"
        finally:
            try:
                ctx.close()
            except Exception:
                pass


def status(key: str, chan: str = "game") -> bool:
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        try:
            return _has_session(ctx, key)
        finally:
            ctx.close()


def _fail(page, res: dict, e: Exception, key: str):
    res["error"] = str(e)[:300]
    d = cfg.DATA_DIR / "yt-shots"
    d.mkdir(parents=True, exist_ok=True)
    shot = d / f"{key}_fail_{int(time.time())}.png"
    try:
        page.screenshot(path=str(shot))
        res["shot"] = shot
    except Exception:
        pass
    log.warning("%s upload failed: %s", key, e)


def _tiktok(page, path: Path, caption: str):
    page.goto(SITES["tt"]["upload"], wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(4000)
    if "login" in page.url:
        raise RuntimeError("не выполнен вход в TikTok — нажми «Войти» в меню публикации")
    page.locator("input[type=file]").first.set_input_files(str(path))
    box = page.locator("div[contenteditable='true']").first
    box.wait_for(state="visible", timeout=180000)
    box.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Delete")
    page.keyboard.insert_text(caption[:2000])
    page.keyboard.press("Escape")   # закрыть подсказки хэштегов
    # ждём, пока видео догрузится и кнопка публикации станет активной
    btn = page.locator("button[data-e2e='post_video_button'], button:has-text('Опубликовать'), "
                       "button:has-text('Post')").first
    t0 = time.time()
    while True:
        try:
            if btn.is_enabled(timeout=3000) and btn.get_attribute("aria-disabled") != "true":
                break
        except Exception:
            pass
        if time.time() - t0 > 900:   # раньше жали всё равно и рапортовали успех — теперь честная ошибка
            raise RuntimeError("TikTok не дал опубликовать: видео не догрузилось за 15 минут")
        page.wait_for_timeout(3000)
    btn.click()
    page.wait_for_timeout(3000)
    _click_first(page, ["button:has-text('Опубликовать сейчас')", "button:has-text('Post now')"], 3000)
    # успех — только когда TikTok сам это подтвердил (сообщение или переход к списку роликов)
    ok_rx = "text=/опубликован|Видео загружено|Your video (has been|was) (posted|uploaded)|Video (posted|uploaded)|Manage your posts|Управл/i"
    t0 = time.time()
    while time.time() - t0 < 120:
        try:
            if page.locator(ok_rx).first.is_visible(timeout=3000) or "/content" in page.url or "/manage" in page.url:
                return
        except Exception:
            pass
        page.wait_for_timeout(3000)
    raise RuntimeError("TikTok не подтвердил публикацию за 2 минуты — проверь профиль вручную, прежде чем повторять")


IG_POPUP_BTNS = ["button:has-text('Не сейчас')", "button:has-text('Not Now')", "button:has-text('Not now')",
                 "div[role='button']:has-text('Не сейчас')", "div[role='button']:has-text('Not now')"]


def _dismiss_ig(page, rounds: int = 3):
    """Закрыть всплывающие окна Instagram (уведомления, сохранение входа) — по одному за раз."""
    for _ in range(rounds):
        if not _click_first(page, IG_POPUP_BTNS, 2500):
            break
        page.wait_for_timeout(1200)


def _instagram(page, path: Path, caption: str):
    page.goto(SITES["ig"]["home"], wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(5000)
    if "login" in page.url:
        raise RuntimeError("не выполнен вход в Instagram — нажми «Войти» в меню публикации")
    _dismiss_ig(page)   # «Включить уведомления», «Сохранить данные для входа» закрывают кнопку «Создать»
    if not _click_first(page, ["svg[aria-label='Новая публикация']", "svg[aria-label='New post']",
                               "svg[aria-label='Создать']", "svg[aria-label='Create']"], 8000):
        raise RuntimeError("не нашёл кнопку «Создать»")
    page.wait_for_timeout(1500)
    _click_first(page, ["text=/^Публикация$/", "text=/^Post$/"], 2500)   # подменю «Публикация / Прямой эфир»
    page.locator("input[type=file]").first.set_input_files(str(path))
    page.wait_for_timeout(3000)
    _click_first(page, ["button:has-text('OK')", "button:has-text('ОК')"], 4000)   # «видео теперь Reels»
    # кадрирование: оригинальный формат, чтобы не обрезало 9:16
    if _click_first(page, ["svg[aria-label='Выбрать размер и обрезать']", "svg[aria-label='Select crop']"], 4000):
        _click_first(page, ["text=/^Оригинал$/", "text=/^Original$/"], 3000)
    for _ in range(2):
        if not _click_first(page, ["div[role='button']:has-text('Далее')", "div[role='button']:has-text('Next')"],
                            20000):
            raise RuntimeError("не нажимается «Далее»")
        page.wait_for_timeout(2500)
    box = page.locator("div[aria-label*='подпись'], div[aria-label*='caption'], "
                       "div[contenteditable='true'][role='textbox']").first
    box.wait_for(state="visible", timeout=20000)
    box.click()
    # «@ник» в подписи открывает список подсказок, который перекрывает окно; ник Telegram в Instagram не нужен
    cap = re.sub(r"(?im)^\s*TG:.*$", "", caption).replace("@", "").strip()
    page.keyboard.insert_text(cap[:2100])   # без Escape: в Instagram он закрывает окно публикации
    page.wait_for_timeout(800)
    # «Поделиться» — текстовая кнопка в шапке окна «Новое видео Reels»
    if not _click_first(page, ["div[role='dialog'] div[role='button']:text-is('Поделиться')",
                               "div[role='dialog'] div[role='button']:text-is('Share')",
                               "div[role='button']:has-text('Поделиться')", "div[role='button']:has-text('Share')",
                               "button:has-text('Поделиться')", "button:has-text('Share')",
                               "text=/^Поделиться$/", "text=/^Share$/"], 10000):
        raise RuntimeError("не нажимается «Поделиться»")
    t0 = time.time()   # загрузка Reels идёт прямо в окне — ждём подтверждения
    while time.time() - t0 < 900:
        try:
            if page.locator("text=/опубликован|has been shared|Your reel has been shared/i").first.is_visible(
                    timeout=3000):
                break
        except Exception:
            pass
        page.wait_for_timeout(4000)
    else:
        raise RuntimeError("Instagram не подтвердил публикацию за 15 минут")


def upload(key: str, path: Path, caption: str, chan: str = "game") -> dict:
    """{'ok', 'url', 'error', 'shot'}"""
    from playwright.sync_api import sync_playwright
    res = {"ok": False, "url": "", "error": "", "shot": None}
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        page = ctx.new_page()
        try:
            (_tiktok if key == "tt" else _instagram)(page, path, caption)
            res["ok"] = True
        except Exception as e:
            _fail(page, res, e, key)
        finally:
            ctx.close()
    return res


# ── Чистка Instagram: ролики без просмотров ───────────────────────────────────────────────────
# Instagram не даёт рекомендаций аккаунтам, которые за 30 дней выложили 10+ чужих роликов без своей
# переработки (фильмы, нарезки), и пишет в «Статусе аккаунта», что контент не оригинальный.
# Ролики с 0 просмотров ничего не дают, а «тянут» аккаунт вниз — их можно убрать одной командой.

IG_APP_ID = "936619743392459"   # публичный id веб-версии Instagram, без него внутренний API отвечает 400


def pick_zero(items: list, now: float | None = None, min_age_h: float = 12) -> list[dict]:
    """Из ответа feed/user — Reels старше min_age_h часов, у которых 0 просмотров.
    Если Instagram не прислал число просмотров — ролик не трогаем: «нет данных» ≠ «ноль»."""
    now = now or time.time()
    out = []
    for it in items or []:
        if it.get("media_type") != 2:   # 2 — видео; фото и карусели не трогаем
            continue
        views = next((it[k] for k in ("play_count", "ig_play_count", "view_count") if it.get(k) is not None), None)
        ts = float(it.get("taken_at") or 0)
        if views is None or views != 0 or not ts or now - ts < min_age_h * 3600:
            continue
        cap = ((it.get("caption") or {}).get("text") or "").strip().splitlines()
        out.append({"id": str(it.get("pk") or it.get("id", "")).split("_")[0], "code": it.get("code", ""),
                    "ts": ts, "title": (cap[0] if cap else "")[:70]})
    return out


def _ig_api(page, path: str) -> dict:
    """GET к внутреннему API Instagram из открытой вкладки (куки и вход — из профиля браузера)."""
    r = page.evaluate("""async ([path, app]) => {
        const r = await fetch(path, {credentials: 'include', headers: {'X-IG-App-ID': app,
                                     'X-Requested-With': 'XMLHttpRequest'}});
        return {status: r.status, text: await r.text()};
    }""", [path, IG_APP_ID])
    if r["status"] != 200:
        raise RuntimeError(f"Instagram ответил {r['status']} на {path.split('?')[0]}")
    import json
    return json.loads(r["text"])


def zero_reels(chan: str = "game", pages: int = 6) -> dict:
    """{'ok', 'user', 'total', 'zero': [...], 'error'} — Reels без просмотров на аккаунте канала."""
    from playwright.sync_api import sync_playwright
    res = {"ok": False, "user": "", "total": 0, "zero": [], "error": ""}
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        page = ctx.new_page()
        try:
            page.goto(SITES["ig"]["home"], wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(4000)
            uid = next((c["value"] for c in ctx.cookies() if c["name"] == "ds_user_id"
                        and "instagram.com" in c["domain"]), "")
            if "login" in page.url or not uid:
                raise RuntimeError("не выполнен вход в Instagram — нажми «🔑» в меню публикации")
            items, max_id = [], ""
            for _ in range(pages):   # по 33 поста за запрос, до ~200 последних
                d = _ig_api(page, f"/api/v1/feed/user/{uid}/?count=33" + (f"&max_id={max_id}" if max_id else ""))
                items += d.get("items") or []
                res["user"] = res["user"] or ((d.get("user") or {}).get("username") or "")
                max_id = d.get("next_max_id") or ""
                if not d.get("more_available") or not max_id:
                    break
                page.wait_for_timeout(1500)
            res["total"] = sum(1 for i in items if i.get("media_type") == 2)
            res["zero"] = pick_zero(items)
            res["ok"] = True
        except Exception as e:
            _fail(page, res, e, "ig_list")
        finally:
            ctx.close()
    return res


def _ig_delete_one(page, code: str):
    page.goto(f"https://www.instagram.com/reel/{code}/", wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(3500)
    _dismiss_ig(page, 2)
    if not _click_first(page, ["svg[aria-label='Ещё']", "svg[aria-label='Другие параметры']",
                               "svg[aria-label='More options']", "svg[aria-label='More']"], 10000):
        raise RuntimeError("не нашёл меню «…» у ролика")
    page.wait_for_timeout(1000)
    if not _click_first(page, ["div[role='dialog'] button:text-is('Удалить')",
                               "div[role='dialog'] button:text-is('Delete')",
                               "div[role='dialog'] [role='button']:text-is('Удалить')",
                               "div[role='dialog'] [role='button']:text-is('Delete')"], 6000):
        raise RuntimeError("в меню нет «Удалить» (ролик не этого аккаунта?)")
    page.wait_for_timeout(1200)
    # второе окно «Удалить публикацию?» — снова «Удалить»
    if not _click_first(page, ["div[role='dialog'] button:text-is('Удалить')",
                               "div[role='dialog'] button:text-is('Delete')"], 6000):
        raise RuntimeError("не подтвердилось удаление")
    page.wait_for_timeout(3000)


def delete_reels(chan: str, codes: list[str]) -> dict:
    """{'done': [...], 'failed': {code: ошибка}, 'shot'} — удаляет по одному, с паузами, как человек."""
    import random
    from playwright.sync_api import sync_playwright
    res = {"done": [], "failed": {}, "shot": None}
    with sync_playwright() as p:
        ctx = _context(p, headless=True, chan=chan)
        page = ctx.new_page()
        try:
            for code in codes:
                try:
                    _ig_delete_one(page, code)
                    res["done"].append(code)
                except Exception as e:
                    res["failed"][code] = str(e)[:150]
                    if res["shot"] is None:
                        tmp = {}
                        _fail(page, tmp, e, "ig_delete")
                        res["shot"] = tmp.get("shot")
                    if len(res["failed"]) >= 3 and not res["done"]:   # вёрстка поменялась — не мучаем аккаунт
                        break
                page.wait_for_timeout(random.randint(6000, 12000))
        finally:
            ctx.close()
    return res
