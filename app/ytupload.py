"""Публикация на YouTube через браузер (YouTube Studio), как будто загружает сам владелец.

Отдельный профиль Chrome в DATA_DIR/yt-profile: один раз входим в Google руками (login_window),
дальше бот загружает сам и без окон. Если в Studio не нашлась настройка 18+ для взрослого клипа —
загружаем приватно, чтобы ничего не нарушить. При любой ошибке сохраняем скриншот для владельца.
"""
import logging
import re
import shutil
import time
from pathlib import Path

from . import config as cfg

log = logging.getLogger(__name__)

PROFILE = cfg.DATA_DIR / "yt-profile"
STUDIO = "https://studio.youtube.com"
UPLOAD = "https://www.youtube.com/upload"


def _ensure_chromium():
    """Свой Chromium для Playwright (≈150 МБ). Ставим один раз, если его нет."""
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                       capture_output=True, text=True, timeout=900)
    log.info("playwright install chromium: %s %s", r.returncode, (r.stdout + r.stderr)[-300:])


def _context(p, headless: bool):
    PROFILE.mkdir(parents=True, exist_ok=True)
    opts = dict(headless=headless, viewport=None if not headless else {"width": 1400, "height": 900},
                locale="ru-RU", args=["--disable-blink-features=AutomationControlled", "--start-maximized"],
                ignore_default_args=["--enable-automation"])
    errors = []
    order = ["chrome", "msedge", "chromium", "chromium-install"]
    last = PROFILE.parent / "yt-browser.txt"   # каким браузером в прошлый раз получилось — его первым
    if last.exists() and last.read_text().strip() in order:
        order.insert(0, order.pop(order.index(last.read_text().strip())))
    for channel in order:
        try:
            if channel == "chromium-install":   # своего Chromium нет — скачиваем и пробуем ещё раз
                _ensure_chromium()
                channel = "chromium"
            prof = PROFILE if channel != "chromium" else PROFILE.parent / "yt-profile-chromium"
            prof.mkdir(parents=True, exist_ok=True)
            kw = dict(opts, channel=channel) if channel != "chromium" else opts
            if headless:   # без окна браузер называет себя HeadlessChrome — Studio такому не открывает канал
                ua = _real_ua(p, prof, kw, channel)
                if ua:
                    kw = dict(kw, user_agent=ua)
            ctx = p.chromium.launch_persistent_context(str(prof), **kw)
            log.info("youtube: браузер %s", channel)
            last.write_text(channel)
            return ctx
        except Exception as e:
            errors.append(f"{channel}: {str(e)[:400]}")
            log.warning("browser %s: %s", channel, str(e)[:600])
    raise RuntimeError("не запустился браузер для YouTube: " + " | ".join(x[:150] for x in errors))


def _real_ua(p, prof, kw, channel) -> str:
    """User-Agent как у обычного Chrome той же версии (без слова Headless). Узнаём один раз и запоминаем."""
    f = PROFILE.parent / f"yt-ua-{channel}.txt"
    if f.exists() and f.read_text().strip():
        return f.read_text().strip()
    try:
        ctx = p.chromium.launch_persistent_context(str(prof), **kw)
        try:
            pg = ctx.pages[0] if ctx.pages else ctx.new_page()
            ua = pg.evaluate("navigator.userAgent")
        finally:
            ctx.close()
        ua = ua.replace("HeadlessChrome", "Chrome")
        f.write_text(ua)
        return ua
    except Exception as e:
        log.warning("не узнал user-agent: %s", e)
        return ""


LAST_URL = {"url": ""}   # где остановилась Studio при проверке — для подсказки


def _logged_in(page) -> bool:
    return "accounts.google.com" not in page.url and "ServiceLogin" not in page.url


def _has_cookies(ctx) -> bool:
    """Вход в Google+YouTube виден по кукам — даже если Studio открылась не на странице канала
    (несколько каналов, канал-бренд, окно выбора канала)."""
    names = {(c["name"], "youtube" in c["domain"]) for c in ctx.cookies() if c.get("value")}
    return ("LOGIN_INFO", True) in names and ("SID", True) in names


def _channel_name(ctx) -> str:
    """Открывает Studio и возвращает название канала; пусто — канал в Studio не выбран."""
    page = ctx.new_page()
    try:
        page.goto(STUDIO, wait_until="domcontentloaded", timeout=60000)
        try:   # Studio переходит на страницу канала не сразу — на слабом ПК до полуминуты
            page.wait_for_url("**/channel/**", timeout=40000)
        except Exception:
            LAST_URL["url"] = page.url
            try:
                d = cfg.DATA_DIR / "yt-shots"
                d.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(d / "status_last.png"))
            except Exception:
                pass
            return ""
        for sel in ("#entity-name", "ytcp-navigation-drawer #entity-name", ".entity-name"):
            try:
                name = page.locator(sel).first.inner_text(timeout=8000).strip()
                if name:
                    return name
            except Exception:
                continue
        return "канал подключён"
    except Exception:
        return ""
    finally:
        page.close()


NO_CHANNEL = ("вход есть, но YouTube Studio не открыла канал. Зайди на ПК в окно бота (/youtube → «Войти»), "
              "нажми на аватар → «Сменить аккаунт» и выбери канал FRAGMENT, затем закрой окно")


def login_window(timeout: int = 900) -> tuple[bool, str]:
    """Открывает окно на ПК: владелец входит в Google, бот ждёт до timeout секунд."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = _context(p, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(STUDIO, wait_until="domcontentloaded")
        if cfg.YT_EMAIL and not _logged_in(page):
            # почта уже подставлена — печатать почти ничего не нужно: «Далее» и подтверждение на телефоне
            from urllib.parse import quote
            page.goto("https://accounts.google.com/ServiceLogin?service=youtube&passive=true&hl=ru"
                      f"&Email={quote(cfg.YT_EMAIL)}&login_hint={quote(cfg.YT_EMAIL)}"
                      f"&continue={quote(STUDIO)}", wait_until="domcontentloaded")
        t0 = time.time()
        logged = 0.0
        while time.time() - t0 < timeout:
            urls = [pg.url for pg in ctx.pages]   # вход мог пройти в другой вкладке
            if any("studio.youtube.com" in u and "/channel/" in u for u in urls):
                time.sleep(3)
                name = _channel_name(ctx)
                ctx.close()
                return True, name or "канал подключён"
            if _has_cookies(ctx):
                logged = logged or time.time()
                # вход уже есть: даём минуту выбрать канал в окне, потом проверяем Studio сами
                if time.time() - logged > 60:
                    name = _channel_name(ctx)
                    ctx.close()
                    return True, name or NO_CHANNEL
            time.sleep(2)
        ctx.close()
        return False, "не дождался входа (15 минут)"


def status() -> tuple[bool, str]:
    from playwright.sync_api import sync_playwright
    if not PROFILE.exists() and not (PROFILE.parent / "yt-profile-chromium").exists():
        return False, "вход не выполнен"
    with sync_playwright() as p:
        ctx = _context(p, headless=True)
        try:
            if not _has_cookies(ctx):
                return False, "вход не выполнен"
            name = _channel_name(ctx)
            return True, name or f"{NO_CHANNEL} (Studio остановилась на {LAST_URL['url'][:80]})"
        finally:
            ctx.close()


def _click_first(page, selectors, timeout=4000) -> bool:
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout)
            loc.click()
            return True
        except Exception:
            continue
    return False


def _type_box(page, sel: str, text: str):
    box = page.locator(sel).first
    box.wait_for(state="visible", timeout=180000)
    box.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Delete")
    page.keyboard.insert_text(text)


def upload(path: Path, title: str, desc: str, adult: bool, visibility: str = "PUBLIC",
           shot_dir: Path | None = None) -> dict:
    """{'ok', 'url', 'error', 'shot', 'private_fallback'}"""
    from playwright.sync_api import sync_playwright
    shot_dir = shot_dir or (cfg.DATA_DIR / "yt-shots")
    shot_dir.mkdir(parents=True, exist_ok=True)
    res = {"ok": False, "url": "", "error": "", "shot": None, "private_fallback": False}
    with sync_playwright() as p:
        ctx = _context(p, headless=True)
        page = ctx.new_page()
        try:
            page.goto(UPLOAD, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(3000)
            if not _logged_in(page) or not _has_cookies(ctx):
                raise RuntimeError("не выполнен вход в YouTube — нажми «Войти» в меню публикации")
            page.locator("input[type=file]").first.set_input_files(str(path))
            _type_box(page, "#title-textarea #textbox", title[:100])
            try:
                _type_box(page, "#description-textarea #textbox", desc[:4900])
            except Exception as e:
                log.warning("описание не заполнилось: %s", e)
            _click_first(page, ["tp-yt-paper-radio-button[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']",
                                "[name='VIDEO_MADE_FOR_KIDS_NOT_MFK']"])
            if adult:
                found = _click_first(page, ["tp-yt-paper-radio-button[name='VIDEO_AGE_RESTRICTION_SELF']",
                                            "[name='VIDEO_AGE_RESTRICTION_SELF']"], 2500)
                if not found:   # секция «Возрастные ограничения» свёрнута — разворачиваем
                    _click_first(page, ["text=/Возрастные ограничения/i", "text=/Age restriction/i",
                                        "#age-restriction-toggle", "ytcp-button#toggle-button"], 3000)
                    found = _click_first(page, ["tp-yt-paper-radio-button[name='VIDEO_AGE_RESTRICTION_SELF']",
                                                "[name='VIDEO_AGE_RESTRICTION_SELF']"], 4000)
                if not found:
                    visibility, res["private_fallback"] = "PRIVATE", True
            try:
                res["url"] = page.locator("a.ytcp-video-info, span.video-url-fadeable a").first.get_attribute(
                    "href", timeout=20000) or ""
            except Exception:
                pass
            for _ in range(3):
                if not _click_first(page, ["#next-button"], 15000):
                    raise RuntimeError("не нажимается «Далее» в окне загрузки")
                page.wait_for_timeout(1500)
            if not _click_first(page, [f"tp-yt-paper-radio-button[name='{visibility}']", f"[name='{visibility}']"],
                                10000):
                raise RuntimeError("не нашёл выбор видимости")
            # ждём, пока файл догрузится (иначе при закрытии браузера загрузка оборвётся)
            t0 = time.time()
            while time.time() - t0 < 1200:
                txt = ""
                try:
                    txt = page.locator("ytcp-video-upload-progress").first.inner_text(timeout=3000)
                except Exception:
                    pass
                if not re.search(r"\d+\s?%", txt):
                    break
                page.wait_for_timeout(3000)
            if not _click_first(page, ["#done-button"], 20000):
                raise RuntimeError("не нажимается «Сохранить/Опубликовать»")
            page.wait_for_timeout(5000)
            if not res["url"]:
                try:
                    res["url"] = page.locator("a[href*='youtu']").first.get_attribute("href", timeout=10000) or ""
                except Exception:
                    pass
            res["ok"] = True
        except Exception as e:
            res["error"] = str(e)[:300]
            shot = shot_dir / f"fail_{int(time.time())}.png"
            try:
                page.screenshot(path=str(shot), full_page=False)
                res["shot"] = shot
            except Exception:
                pass
            log.warning("youtube upload failed: %s", e)
        finally:
            ctx.close()
    return res


def available() -> bool:
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


def cleanup_old(outbox: Path, days: int = 3):
    if not outbox.exists():
        return
    cutoff = time.time() - days * 86400
    for f in outbox.iterdir():
        if f.stat().st_mtime < cutoff:
            f.unlink(missing_ok=True) if f.is_file() else shutil.rmtree(f, ignore_errors=True)
