"""/livetest — живая проверка публикации на настоящем YouTube (канал FRAGMENT, доступ «по ссылке»).

Тестовый ролик 15 с → загрузка с названием, описанием и обложкой → чтение ролика обратно →
теги кампании через Studio (как /campfix) → чтение обратно → удаление → проверка, что ролика нет.
Ничего не пишет в publog.jsonl (значит, не попадает в /earnings, /campfix и отчёты кампаний).
Каждый шаг: (название, ok, подробности). Шаги, которым нужен ролик, без него пропускаются.
"""
import logging
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from . import config as cfg, earn, social, ytupload

log = logging.getLogger(__name__)
CHAN = "game"
MARK = "livetest"   # слово в описании: так тестовый ролик видно в Studio, если удаление не прошло


def make_clip(d: Path) -> tuple[Path, Path]:
    """Вертикальный ролик 15 с со звуком и обложка 1280×720."""
    clip, thumb = d / "livetest.mp4", d / "livetest.jpg"
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "testsrc2=s=1080x1920:r=30:d=15",
                    "-f", "lavfi", "-i", "sine=f=440:d=15",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-shortest", str(clip)], check=True, timeout=180)
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "color=c=0x223355:s=1280x720:d=1,drawbox=x=440:y=160:w=400:h=400:"
                    "color=yellow@0.9:t=fill", "-frames:v", "1", str(thumb)], check=True, timeout=60)
    return clip, thumb


def _read(vid: str, want, tries: int = 10, pause: int = 15) -> dict:
    """Читаем ролик с YouTube, пока не совпадёт want(info) (Studio обновляет данные не сразу)."""
    last, err = None, None
    for _ in range(tries):
        try:
            last = earn._info(vid)
            if want(last):
                return last
        except Exception as e:
            err = e
        time.sleep(pause)
    if last is None:
        raise RuntimeError(f"ролик не открылся: {str(err)[:150]}")
    return last


def run(tags: str, progress=lambda s: None) -> tuple[list, list[Path], Path]:
    """Возвращает (шаги, скриншоты ошибок, папка — удалить после отправки)."""
    steps: list[tuple[str, bool, str]] = []
    shots: list[Path] = []
    d = cfg.DATA_DIR / "jobs" / f"livetest_{uuid.uuid4().hex[:6]}"
    d.mkdir(parents=True, exist_ok=True)
    shot_dir = d / "shots"
    shot_dir.mkdir()
    stamp = time.strftime("%d.%m %H:%M")
    title = f"Тест бота {stamp}"
    desc = f"Проверка публикации ({MARK} {uuid.uuid4().hex[:6]}). Ролик удалится сам через пару минут."
    tags = " ".join(t for t in (tags or "").split() if t.startswith("#")) or "#oneshotmlbb #ваншотмлбб"

    def add(name, ok, detail=""):
        steps.append((name, bool(ok), detail))

    progress("🧪 Делаю тестовый ролик 15 с…")
    try:
        clip, thumb = make_clip(d)
        add("Тестовый ролик 15 с", True)
    except Exception as e:
        add("Тестовый ролик 15 с", False, str(e)[:200])
        return steps, shots, d

    try:
        _flow(clip, thumb, title, desc, tags, shot_dir, add, progress)
    except Exception as e:   # браузер занят, Chrome не запустился — отчёт всё равно будет, папка удалится
        log.exception("livetest")
        add("Сбой проверки", False, str(e)[:200])
    shots += sorted(shot_dir.glob("*.png"))
    return steps, shots, d


def _flow(clip, thumb, title, desc, tags, shot_dir, add, progress):
    progress("📤 Загружаю на FRAGMENT «по ссылке»…")
    res = ytupload.upload(clip, title, desc, False, "UNLISTED", shot_dir, CHAN, thumb, count=False)
    add("Загрузка в Studio (по ссылке)", res.get("ok"), res.get("url") or res.get("error", ""))
    if not res.get("ok"):
        if res.get("published") and res.get("draft_id"):   # «Опубликовать» нажат — ролик вышел «по ссылке»: убираем
            vid = res["draft_id"]
            r = ytupload.delete_videos([vid], CHAN, None, "livetest")
            gone = ytupload.public_gone(vid, 8, 15) and ytupload.public_gone(vid, 2, 10)
            add("Ролик, вышедший при сбое, удалён", gone,
                "" if gone else f"остался «по ссылке»: https://youtube.com/shorts/{vid} — удали в Studio "
                                f"({r['failed'].get(vid, 'Studio не подтвердила')})")
        elif res.get("draft_id"):
            add("Черновик после сбоя удалён", res.get("draft_deleted"),
                "" if res.get("draft_deleted") else f"остался: https://youtube.com/shorts/{res['draft_id']} — удали в Studio")
        return
    m = re.search(r"(?:shorts/|youtu\.be/|v=)([\w-]{11})", res.get("url") or "")
    vid = m.group(1) if m else res.get("draft_id", "")
    add("Описание вписано в Studio", not res.get("no_desc"))
    add("Обложка принята Studio (по превью в окне загрузки)", res.get("thumb"),
        "" if res.get("thumb") else "превью обложки не появилось")
    if not vid:
        add("id ролика", False, "Studio не показала ссылку — ролик мог остаться на канале «по ссылке», проверь в Studio")
        return

    try:
        progress("🔎 Читаю ролик обратно с YouTube…")
        i = _read(vid, lambda x: x["title"].strip() == title)
        add("Чтение обратно: название", i["title"].strip() == title, i["title"][:80])
        add("Чтение обратно: описание", MARK in i["desc"], i["desc"][:80])
        add("Длина ролика", 13 <= i["dur"] <= 17, f"{i['dur']:.0f} с")
    except Exception as e:
        add("Чтение обратно", False, str(e)[:200])

    progress("🏷 Ставлю теги кампании через Studio (как /campfix)…")
    try:
        r = ytupload.set_campaign_tags([vid], tags, [], CHAN)
        ok = vid in r["done"] or vid in r["skipped"]
        add("Теги кампании (Studio)", ok, tags if ok else r["failed"].get(vid, "не изменилось"))
        if ok:
            i = _read(vid, lambda x: all(earn._has(t, x["title"]) for t in tags.split()))
            add("Чтение обратно: теги в названии", all(earn._has(t, i["title"]) for t in tags.split()), i["title"][:90])
    except Exception as e:
        add("Теги кампании (Studio)", False, str(e)[:200])

    progress("🗑 Удаляю тестовый ролик…")
    try:
        r = ytupload.delete_videos([vid], CHAN, None, "livetest")
        add("Удаление в Studio", vid in r["done"], r["failed"].get(vid, ""))
    except Exception as e:
        add("Удаление в Studio", False, str(e)[:200])
    progress("🔎 Проверяю снаружи, что ролика больше нет…")
    # два ответа подряд «видео недоступно»; 503, «приватное», «войдите», сеть удалением не считаются
    gone = ytupload.public_gone(vid, 8, 15) and ytupload.public_gone(vid, 2, 10)
    add("Ролик удалён (YouTube отвечает «недоступно»)", gone,
        "" if gone else f"ролик ещё открывается: https://youtube.com/shorts/{vid} — удали в Studio вручную")


def run_social(keys: list[str], progress=lambda s: None) -> tuple[list, list[Path], Path]:
    """Тот же ролик в Instagram/TikTok через app/social.py. Удалять пост бот не умеет — только загрузка."""
    steps, shots = [], []
    d = cfg.DATA_DIR / "jobs" / f"livetest_{uuid.uuid4().hex[:6]}"
    d.mkdir(parents=True, exist_ok=True)
    try:
        clip, _ = make_clip(d)
    except Exception as e:
        return [("Тестовый ролик 15 с", False, str(e)[:200])], shots, d
    for k in keys:
        name = {"ig": "Instagram", "tt": "TikTok"}.get(k, k)
        progress(f"📤 Загружаю тест в {name}…")
        try:
            r = social.upload(k, clip, f"Тест бота {time.strftime('%d.%m %H:%M')}", CHAN)
            steps.append((f"{name}: публикация", r.get("ok"), r.get("url") or r.get("error", "")))
            if r.get("shot"):
                p = Path(r["shot"])
                shutil.move(str(p), d / p.name)   # снимок — в папку теста, удалится вместе с ней
                shots.append(d / p.name)
        except Exception as e:
            steps.append((f"{name}: публикация", False, str(e)[:200]))
    return steps, shots, d


def report(steps) -> str:
    import html
    ok = sum(1 for _, good, _ in steps if good)
    lines = [f"🧪 <b>Живая проверка публикации</b>: {ok} из {len(steps)} ✅"]
    for name, good, detail in steps:
        lines.append(f"{'✅' if good else '❌'} {html.escape(name)}" + (f" — {html.escape(str(detail)[:150])}" if detail else ""))
    return "\n".join(lines)
