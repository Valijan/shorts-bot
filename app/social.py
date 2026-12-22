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


class Unconfirmed(RuntimeError):
    """Кнопка публикации нажата, но сайт её не подтвердил: клип мог выйти, повторять его самим нельзя."""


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
    try:
        _tiktok_confirm(page)
    except Unconfirmed:
        raise
    except Exception as e:   # кнопка уже нажата: что бы ни случилось дальше, клип мог выйти
        raise Unconfirmed("TikTok не подтвердил публикацию") from e


def _tiktok_confirm(page):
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
    raise Unconfirmed("TikTok не подтвердил публикацию за 2 минуты — проверь профиль вручную, прежде чем повторять")


IG_POPUP_BTNS = ["button:has-text('Не сейчас')", "button:has-text('Not Now')", "button:has-text('Not now')",
                 "div[role='button']:has-text('Не сейчас')", "div[role='button']:has-text('Not now')"]


def _dismiss_ig(page, rounds: int = 3):
    """Закрыть всплывающие окна Instagram (уведомления, сохранение входа) — по одному за раз."""
    for _ in range(rounds):
        if not _click_first(page, IG_POPUP_BTNS, 2500):
            break
        page.wait_for_timeout(1200)


IG_CREATE_JS = """() => {
  const re = /^(Новая публикация|Создать|New post|Create)$/i;
  for (const t of document.querySelectorAll('svg title, [aria-label]')) {
    const s = (t.tagName.toLowerCase() === 'title' ? t.textContent : t.getAttribute('aria-label')) || '';
    if (!re.test(s.trim())) continue;
    const el = t.closest('a, [role=button], button') || t.closest('svg') || t;
    el.dispatchEvent(new MouseEvent('click', {bubbles: true}));
    return true;
  }
  return false;
}"""


def _ig_open_create(page) -> bool:
    """Кнопка «Создать». В новом Instagram боковая панель свёрнута в значки без подписей, а подпись значка
    бывает не в aria-label у svg, а в <title> внутри него или у ссылки вокруг."""
    if _click_first(page, ["svg[aria-label='Новая публикация'], svg[aria-label='New post'], "
                           "svg[aria-label='Создать'], svg[aria-label='Create'], "
                           "[aria-label='Новая публикация'], [aria-label='Создать'], "
                           "[aria-label='New post'], [aria-label='Create']"], 8000):
        return True
    try:   # подписи панели появляются при наведении на неё
        page.mouse.move(36, 420)
        page.wait_for_timeout(1500)
    except Exception:
        pass
    if _click_first(page, ["text=/^(Создать|Новая публикация|Create|New post)$/"], 3000):
        return True
    try:
        return bool(page.evaluate(IG_CREATE_JS))
    except Exception:
        return False


IG_POST_WORDS = ["Публикация", "Post"]


def _mark_ig_post(page, panel_only: bool = False) -> list:
    """В новом Instagram «Создать» не открывает окно сразу, а раскрывает в боковой панели подменю
    «Публикация / Прямой эфир / Реклама». Помечает видимый пункт «Публикация». [] — нашёл; иначе —
    видимые подписи панели, чтобы в ошибке было видно, что там на самом деле.
    Видимость важна: в странице есть скрытые элементы с тем же текстом, и `.first` попадал на них."""
    return page.evaluate("""([words, panelOnly]) => {
        document.querySelectorAll('[data-sb-post]').forEach(e => e.removeAttribute('data-sb-post'));
        const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
            return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
        const own = e => (e.innerText || e.textContent || '').trim();
        let hits = [...document.querySelectorAll('span, div, a, [role="link"], [role="button"], [role="menuitem"]')]
            .filter(e => words.includes(own(e)) && vis(e) && !e.closest('div[role="dialog"]'));
        if (panelOnly) hits = hits.filter(e => e.getBoundingClientRect().left < 260);
        // самый глубокий элемент с этим текстом, кликаем по ссылке/кнопке вокруг него
        const hit = hits.find(e => !hits.some(o => o !== e && e.contains(o)));
        if (hit) {
            (hit.closest('a, [role="link"], [role="button"], [role="menuitem"], button') || hit)
                .setAttribute('data-sb-post', '1');
            return [];
        }
        const names = [...document.querySelectorAll('a, [role="link"], [role="button"]')]
            .filter(e => vis(e) && e.getBoundingClientRect().left < 260)
            .map(own).filter(t => t && t.length < 30).slice(0, 14);
        return names.length ? names : ['подписей нет'];
    }""", [IG_POST_WORDS, panel_only]) or []


# поле выбора файла окна «Создание публикации»; не любое input[type=file] страницы
IG_FILE_SEL = "div[role='dialog'] input[type=file], input[type=file][accept*='video']"


# кнопка в окне «Создание публикации»: поле файла может появляться только после неё
IG_PICK_RE = re.compile(r"^\s*(Выбрать (на|с) компьютер\w*|Выбрать файл\w*|Select from computer|Select files?)\s*$", re.I)


def _ig_pick_button(page):
    return page.locator("button, [role='button']").filter(has_text=IG_PICK_RE).first


def _ig_file_input(page, timeout: int = 12000) -> bool:
    """Окно выбора видео открылось: есть поле файла или кнопка «Выбрать на компьютере»."""
    t0 = time.time()
    while True:
        try:
            page.locator(IG_FILE_SEL).first.wait_for(state="attached", timeout=700)
            return True
        except Exception:
            pass
        try:
            if _ig_pick_button(page).is_visible():
                return True
        except Exception:
            pass
        if time.time() - t0 > timeout / 1000:
            return False
        page.wait_for_timeout(300)


def _ig_set_file(page, path: Path):
    """Отдаёт видео окну: в поле файла, а если его нет — через кнопку «Выбрать на компьютере»."""
    try:
        page.locator(IG_FILE_SEL).first.set_input_files(str(path), timeout=5000)
        return
    except Exception as e:
        log.info("ig: поля файла нет (%s) — жму кнопку выбора", str(e).splitlines()[0][:80])
    with page.expect_file_chooser(timeout=15000) as fc:
        _ig_pick_button(page).click(timeout=5000)
    fc.value.set_files(str(path))


def _ig_note_window(page):
    """Окно не узнали: снимок и надписи до того, как закроем его, — иначе по ошибке не видно, что там было."""
    try:
        page.screenshot(path=str(cfg.DATA_DIR / "yt-shots" / "ig_picker.png"))
        log.warning("ig: в окне: %s", " | ".join(page.locator("div[role='dialog']").all_inner_texts())[:400] or "пусто")
    except Exception as e:
        log.warning("ig: снимок окна: %s", e)


def _ig_open_picker(page):
    """«Создать» → (если раскрылось подменю) «Публикация» → в странице появляется поле выбора файла."""
    seen: list = []
    for attempt in range(2):
        if _ig_open_create(page):
            page.wait_for_timeout(1500)
            if _ig_file_input(page, 2500):   # старый вид: окно «Создание публикации» открылось сразу
                return
            seen = _mark_ig_post(page)
        else:   # с декабря 2026 кнопки «Создать» нет: «Публикация» сразу в панели, под строкой «Создать новое»
            seen = _mark_ig_post(page, panel_only=True)
            if seen:
                raise RuntimeError("не нашёл кнопку «Создать» — Instagram сменил вёрстку. В панели: "
                                   + ", ".join(seen)[:200])
        if not seen:
            try:
                page.locator("[data-sb-post]").first.click(timeout=5000)
            except Exception:
                pass
            if _ig_file_input(page):
                return
            _ig_note_window(page)
        page.keyboard.press("Escape")   # закрыть подменю и попробовать ещё раз
        page.wait_for_timeout(1000)
    if seen:
        raise RuntimeError("после «Создать» не нашёл пункт «Публикация». В панели: " + ", ".join(seen)[:200])
    raise RuntimeError("пункт «Публикация» нажался, но окно выбора видео не открылось")


def _ig_step(name: str, e: Exception) -> RuntimeError:
    """Причина для владельца: шаг и коротко, без журнала Playwright."""
    t = str(e).strip()
    if "Timeout" in t and "exceeded" in t:
        t = "Instagram не ответил вовремя"
    else:
        t = t.splitlines()[0][:200] if t else type(e).__name__
    return RuntimeError(f"Instagram, шаг «{name}»: {t}")


def _instagram(page, path: Path, caption: str):
    st = {"step": "открыть Instagram"}
    try:
        _instagram_steps(page, path, caption, st)
    except Exception as e:
        if st.get("shared"):   # «Поделиться» уже нажато: что бы ни случилось дальше, клип мог выйти
            raise Unconfirmed("Instagram не подтвердил публикацию") from e
        if isinstance(e, RuntimeError) and "Timeout" not in str(e):
            raise   # наши причины уже понятные
        raise _ig_step(st["step"], e) from e


def _instagram_steps(page, path: Path, caption: str, st: dict):
    page.goto(SITES["ig"]["home"], wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(5000)
    if "login" in page.url:
        raise RuntimeError("не выполнен вход в Instagram — нажми «Войти» в меню публикации")
    _dismiss_ig(page)   # «Включить уведомления», «Сохранить данные для входа» закрывают кнопку «Создать»
    st["step"] = "Создать → Публикация"
    _ig_open_picker(page)
    st["step"] = "выбрать видео"
    _ig_set_file(page, path)
    page.wait_for_timeout(3000)
    _click_first(page, ["button:has-text('OK')", "button:has-text('ОК')"], 4000)   # «видео теперь Reels»
    # кадрирование: оригинальный формат, чтобы не обрезало 9:16
    if _click_first(page, ["svg[aria-label='Выбрать размер и обрезать']", "svg[aria-label='Select crop']"], 4000):
        _click_first(page, ["text=/^Оригинал$/", "text=/^Original$/"], 3000)
    st["step"] = "Далее"
    for _ in range(2):
        if not _click_first(page, ["div[role='button']:has-text('Далее')", "div[role='button']:has-text('Next')"],
                            20000):
            raise RuntimeError("не нажимается «Далее»")
        page.wait_for_timeout(2500)
    st["step"] = "подпись"
    box = page.locator("div[aria-label*='подпись'], div[aria-label*='caption'], "
                       "div[contenteditable='true'][role='textbox']").first
    box.wait_for(state="visible", timeout=20000)
    box.click()
    # «@ник» в подписи открывает список подсказок, который перекрывает окно; ник Telegram в Instagram не нужен
    cap = re.sub(r"(?im)^\s*TG:.*$", "", caption).replace("@", "").strip()
    page.keyboard.insert_text(cap[:2100])   # без Escape: в Instagram он закрывает окно публикации
    page.wait_for_timeout(800)
    st["step"] = "Поделиться"
    # «Поделиться» — текстовая кнопка в шапке окна «Новое видео Reels»
    if not _click_first(page, ["div[role='dialog'] div[role='button']:text-is('Поделиться')",
                               "div[role='dialog'] div[role='button']:text-is('Share')",
                               "div[role='button']:has-text('Поделиться')", "div[role='button']:has-text('Share')",
                               "button:has-text('Поделиться')", "button:has-text('Share')",
                               "text=/^Поделиться$/", "text=/^Share$/"], 10000):
        raise RuntimeError("не нажимается «Поделиться»")
    st["shared"] = True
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
    """{'ok', 'url', 'error', 'shot', 'unsure'}; unsure — кнопка нажата, но публикация не подтверждена"""
    from playwright.sync_api import sync_playwright
    res = {"ok": False, "url": "", "error": "", "shot": None, "unsure": False}
    page = None
    try:
        with sync_playwright() as p:
            ctx = _context(p, headless=True, chan=chan)
            try:
                page = ctx.new_page()
                (_tiktok if key == "tt" else _instagram)(page, path, caption)
                res["ok"] = True
            except Exception as e:
                res["unsure"] = isinstance(e, Unconfirmed)
                _fail(page, res, e, key)
            finally:
                ctx.close()
    except Exception as e:   # браузер не открылся или не закрылся: клип не должен выпасть из очереди
        if not res["ok"] and not res["error"]:
            _fail(page, res, e, key)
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


def _ig_api(page, path: str, form: dict | None = None) -> dict:
    """GET (или POST с form) к внутреннему API Instagram из открытой вкладки — куки и вход из профиля."""
    r = page.evaluate("""async ([path, app, form]) => {
        const csrf = (document.cookie.match(/csrftoken=([^;]+)/) || [])[1] || '';
        const opt = {credentials: 'include', headers: {'X-IG-App-ID': app, 'X-CSRFToken': csrf,
                     'X-Requested-With': 'XMLHttpRequest'}};
        if (form) { opt.method = 'POST'; opt.body = new URLSearchParams(form);
                    opt.headers['Content-Type'] = 'application/x-www-form-urlencoded'; }
        const r = await fetch(path, opt);
        return {status: r.status, text: await r.text()};
    }""", [path, IG_APP_ID, form])
    if r["status"] != 200:
        raise RuntimeError(f"Instagram ответил {r['status']} на {path.split('?')[0]}")
    import json
    return json.loads(r["text"])


def parse_count(txt: str) -> int | None:
    """«0» → 0, «1 234» → 1234, «12,5 тыс.» → 12500, «1.2M» → 1200000; не число → None."""
    t = (txt or "").strip().lower().replace(" ", " ").replace(" ", " ")
    m = re.match(r"^(\d[\d ]*(?:[.,]\d+)?)\s*(тыс|млн|k|m)?", t)
    if not m:
        return None
    num, unit = m.group(1).replace(" ", ""), m.group(2) or ""
    if not unit:
        return int(num.replace(",", "").replace(".", ""))
    return int(float(num.replace(",", ".")) * {"тыс": 1e3, "k": 1e3, "млн": 1e6, "m": 1e6}[unit])


def _ig_username(page, uid: str) -> str:
    """Ник своего аккаунта: ссылка «Профиль» в боковом меню, иначе API users/<id>/info."""
    # меню бывает свёрнуто до значков (узкое окно) — тогда у ссылки нет текста, ищем по аватарке
    name = page.evaluate("""() => {
        const nick = h => ((h || '').split('/')[1] || '');
        for (const a of document.querySelectorAll('a[href^="/"]')) {
            const t = (a.innerText || '').trim();
            if (t === 'Профиль' || t === 'Profile') return nick(a.getAttribute('href'));
        }
        for (const img of document.querySelectorAll('img[alt]')) {
            const alt = img.getAttribute('alt').toLowerCase();
            const a = img.closest('a[href^="/"]');
            if (a && (alt.includes('фото профиля') || alt.includes('profile picture'))) {
                const n = nick(a.getAttribute('href'));
                if (n && alt.includes(n.toLowerCase())) return n;
            }
        }
        return '';
    }""")
    if name:
        return name
    try:
        return (_ig_api(page, f"/api/v1/users/{uid}/info/").get("user") or {}).get("username") or ""
    except Exception as e:
        log.info("ig username api: %s", e)
        return ""


def _ig_items(page, uid: str, user: str, pages: int) -> list:
    """Посты аккаунта через API. Instagram меняет адреса, поэтому пробуем два."""
    errs = []
    if user:
        try:
            items, max_id = [], ""
            for _ in range(pages):
                d = _ig_api(page, f"/api/v1/feed/user/{user}/username/?count=12"
                                  + (f"&max_id={max_id}" if max_id else ""))
                items += d.get("items") or []
                max_id = d.get("next_max_id") or ""
                if not d.get("more_available") or not max_id:
                    break
                page.wait_for_timeout(1500)
            return items
        except Exception as e:
            errs.append(str(e))
    try:
        items, cur = [], ""
        for _ in range(pages):
            form = {"target_user_id": uid, "page_size": "12", "include_feed_video": "true"}
            if cur:
                form["max_id"] = cur
            d = _ig_api(page, "/api/v1/clips/user/", form)
            items += [x.get("media") or {} for x in d.get("items") or []]
            pi = d.get("paging_info") or {}
            cur = pi.get("max_id") or ""
            if not pi.get("more_available") or not cur:
                break
            page.wait_for_timeout(1500)
        return items
    except Exception as e:
        errs.append(str(e))
    raise RuntimeError("; ".join(errs))


def grid_zero(tiles: list) -> list[dict]:
    """Плитки вкладки Reels [(код, текст)] сверху вниз → ролики с 0 просмотров.
    Даты на плитках нет, поэтому две самые свежие не трогаем: могли выйти только что."""
    seen = {}
    for code, txt in tiles:
        if code not in seen:
            seen[code] = parse_count((txt or "").split("\n")[0])
    return [{"id": "", "code": c, "ts": 0, "title": ""} for c in list(seen)[2:] if seen[c] == 0]


# сначала просмотры именно в Instagram: play_count у Reels — сумма с Facebook (кросспостинг),
# поэтому в приложении у ролика «0», а в play_count уже есть просмотры
VIEW_KEYS = ("ig_play_count", "view_count", "play_count", "video_play_count", "video_view_count")
_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


def shortcode_ts(code: str) -> float:
    """Время публикации из кода ролика (в коде зашит id, а в id — миллисекунды). 0 — код не разобрать."""
    n = 0
    for ch in (code or "")[:11]:
        if ch not in _B64:
            return 0
        n = n * 64 + _B64.index(ch)
    ts = ((n >> 23) + 1314220021721) / 1000
    return ts if code and 1.4e9 < ts < 3e9 else 0


def merge_views(items: list, tiles: list) -> list:
    """Цифра на плитке — то же, что видишь в приложении, она главнее данных страницы.
    Ролики, которые есть только на плитках, тоже берём; дату восстанавливаем из кода."""
    by = {i["code"]: dict(i) for i in items if i.get("code")}
    for code, txt in tiles:
        n = parse_count((txt or "").split("\n")[0])
        if n is None:
            continue
        it = by.setdefault(code, {"code": code, "pk": "", "media_type": 2, "caption": {"text": ""}})
        it["play_count"] = n
        it["src"] = "tile"
        if not it.get("taken_at"):
            it["taken_at"] = shortcode_ts(code)
    return list(by.values())


def items_from_json(obj, out: dict | None = None) -> dict:
    """Из любого JSON, который грузит страница профиля (API, GraphQL), достаёт ролики:
    {code: item в формате feed/user — code, pk, media_type=2, taken_at, play_count, caption}."""
    out = {} if out is None else out
    if isinstance(obj, dict):
        code = obj.get("code") or obj.get("shortcode")
        views = next((obj[k] for k in VIEW_KEYS if isinstance(obj.get(k), int)), None)
        if isinstance(code, str) and views is not None:
            cap = obj.get("caption")
            if not isinstance(cap, dict):   # в GraphQL подпись лежит в edge_media_to_caption
                edges = ((obj.get("edge_media_to_caption") or {}).get("edges") or [{}])
                cap = {"text": ((edges[0] or {}).get("node") or {}).get("text", "")}
            old = out.get(code) or {}
            out[code] = {"code": code, "pk": obj.get("pk") or obj.get("id") or old.get("pk", ""),
                         "media_type": 2, "play_count": max(views, old.get("play_count", 0)),
                         "taken_at": obj.get("taken_at") or obj.get("taken_at_timestamp") or old.get("taken_at", 0),
                         "caption": cap if cap.get("text") else old.get("caption", cap)}
        for v in obj.values():
            if isinstance(v, (dict, list)):
                items_from_json(v, out)
    elif isinstance(obj, list):
        for v in obj:
            if isinstance(v, (dict, list)):
                items_from_json(v, out)
    return out


def _ig_grid(page, user: str, scrolls: int = 10) -> dict:
    """Вкладка «Reels» профиля. Просмотры берём из данных, которые грузит сама страница
    (их же Instagram рисует на плитках); если не вышло — из цифр на плитках.
    {'items': [...] в формате feed/user, 'tiles': [(код, текст)], 'shot': None}"""
    import json
    seen: dict = {}

    def on_resp(r):
        try:
            if "json" in (r.headers.get("content-type") or "") or "/graphql" in r.url or "/api/v1/" in r.url:
                txt = r.text()
                if '"code"' in txt or '"shortcode"' in txt:
                    items_from_json(json.loads(txt.removeprefix("for (;;);")), seen)
        except Exception:
            pass

    page.on("response", on_resp)
    page.goto(f"https://www.instagram.com/{user}/reels/", wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(6000)
    _dismiss_ig(page, 2)
    if "/accounts/login" in page.url:
        raise RuntimeError("не выполнен вход в Instagram — нажми «🔑» в меню публикации")
    tiles = []
    for _ in range(scrolls):
        for href, txt in page.evaluate("""() => [...document.querySelectorAll('a[href*="/reel/"]')]
                .map(a => [a.getAttribute('href') || '', a.innerText || ''])"""):
            m = re.search(r"/reel/([\w-]+)", href)
            if m:
                tiles.append((m.group(1), txt))
        page.mouse.wheel(0, 3000)
        page.wait_for_timeout(2500)
    page.remove_listener("response", on_resp)
    try:   # встроенные в саму страницу данные (первые ролики приходят прямо в HTML)
        for blob in page.evaluate("""() => [...document.querySelectorAll('script[type="application/json"]')]
                .map(s => s.textContent).filter(t => t.includes('play_count') || t.includes('view_count'))"""):
            items_from_json(json.loads(blob), seen)
    except Exception as e:
        log.info("ig inline json: %s", e)
    return {"items": list(seen.values()), "tiles": tiles}


def zero_reels(chan: str = "game", pages: int = 6, user: str = "") -> dict:
    """{'ok', 'user', 'total', 'zero': [...], 'error', 'how', 'suspicious'} — Reels без просмотров."""
    from playwright.sync_api import sync_playwright
    res = {"ok": False, "user": "", "total": 0, "zero": [], "error": "", "how": "", "suspicious": False}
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
            _dismiss_ig(page, 2)
            res["user"] = user.lstrip("@") or _ig_username(page, uid)
            items = []
            if res["user"]:
                g = _ig_grid(page, res["user"])
                items = merge_views(g["items"], g["tiles"])
                n_tile = sum(1 for i in items if i.get("src") == "tile")
                res["how"] = f"плитки {n_tile}, данные страницы {len(items) - n_tile}"
            if not items:
                res["how"] = "api"
                try:
                    items = _ig_items(page, uid, res["user"], pages)
                except Exception as e:
                    if not res["user"]:
                        raise RuntimeError(f"{e}. Не нашёл ник аккаунта — пришли /igclean и ник, "
                                           "например /igclean narezchik.xray")
                    raise RuntimeError(f"на странице профиля @{res['user']} нет роликов, "
                                       f"а API Instagram не отвечает ({e})")
            res["total"] = sum(1 for i in items if i.get("media_type") == 2)
            res["zero"] = pick_zero(items)
            # все ролики «с нулём» — почти наверняка не прочитались цифры, а не правда ноль
            res["suspicious"] = res["total"] >= 4 and len(res["zero"]) >= res["total"] - 2
            res["ok"] = True
        except Exception as e:
            _fail(page, res, e, "ig_list")
        finally:
            ctx.close()
    return res


_MORE_LABELS = ["Другие параметры", "More options", "Ещё", "More", "Дополнительно"]


def _mark_more(page) -> bool:
    """Помечает кнопку «…» у самого ролика. В боковом меню Instagram тоже есть «Ещё» (настройки) —
    её отсекаем: она в nav или у левого края страницы."""
    return page.evaluate("""(labels) => {
        document.querySelectorAll('[data-sb-more]').forEach(e => e.removeAttribute('data-sb-more'));
        const c = [];
        for (const svg of document.querySelectorAll('svg[aria-label]')) {
            const i = labels.indexOf(svg.getAttribute('aria-label'));
            if (i < 0 || svg.closest('nav')) continue;
            const r = svg.getBoundingClientRect();
            if (!r.width || r.left < 260) continue;          // левое меню
            c.push([i, r.top, svg]);
        }
        c.sort((a, b) => a[0] - b[0] || a[1] - b[1]);       // «Другие параметры» важнее «Ещё», выше — важнее
        if (!c.length) return false;
        const el = c[0][2].closest('[role="button"], button') || c[0][2];
        el.setAttribute('data-sb-more', '1');
        return true;
    }""", _MORE_LABELS)


def _mark_button(page, words) -> list:
    """Помечает видимую кнопку с текстом из words (в окне, если оно открыто). [] — нашёл;
    иначе — тексты кнопок окна, чтобы в ошибке было видно, что там на самом деле."""
    return page.evaluate("""(words) => {
        document.querySelectorAll('[data-sb-btn]').forEach(e => e.removeAttribute('data-sb-btn'));
        const dlg = [...document.querySelectorAll('div[role="dialog"]')].pop() || document;
        const btns = [...dlg.querySelectorAll('button, [role="button"]')].filter(b => b.getClientRects().length);
        const hit = btns.find(b => words.includes((b.innerText || '').trim()));
        if (hit) { hit.setAttribute('data-sb-btn', '1'); return []; }
        return btns.map(b => (b.innerText || '').trim()).filter(Boolean).slice(0, 8);
    }""", words) or []


def _ig_delete_one(page, code: str):
    url = f"https://www.instagram.com/reel/{code}/"
    page.goto(url, wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(3500)
    _dismiss_ig(page, 2)
    for _ in range(10):
        if _mark_more(page):
            break
        page.wait_for_timeout(1000)
    else:
        raise RuntimeError("не нашёл кнопку «…» у ролика")
    page.locator("[data-sb-more]").first.click()
    words = ["Удалить", "Delete"]
    # у своих роликов «Удалить» бывает спрятано в «Управление публикацией» (Instagram, декабрь 2026)
    manage = ["Управление публикацией", "Управлять публикацией", "Manage post", "Manage"]
    seen, opened = [], False
    for step in ("меню", "подтверждение"):
        for _ in range(8):
            page.wait_for_timeout(800)
            seen = _mark_button(page, words)
            if not seen and page.locator("[data-sb-btn]").count():
                break
            if step == "меню" and not opened and any(w in seen for w in manage):
                _mark_button(page, manage)
                page.locator("[data-sb-btn]").first.click()
                opened = True
        else:
            raise RuntimeError(f"нет «Удалить» ({step}); в окне: {', '.join(seen) or 'пусто'}")
        page.locator("[data-sb-btn]").first.click()
        page.wait_for_timeout(1500)
    page.wait_for_timeout(2500)
    # проверка: страница ролика должна стать «недоступна»
    page.goto(url, wait_until="domcontentloaded", timeout=90000)
    page.wait_for_timeout(3000)
    gone = page.locator("text=/недоступна|isn't available|не найдена|not available|удалена/i").first
    try:
        if gone.is_visible(timeout=4000):
            return
    except Exception:
        pass
    if _mark_more(page):
        raise RuntimeError("нажал «Удалить», но ролик всё ещё на месте")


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
