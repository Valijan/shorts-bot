"""Самопроверка бота на этом ПК (/selftest и после обновления).

Прогоняет настоящий конвейер на коротком искусственном видео (без интернета и без публикации):
анализ → выбор → монтаж фильма и игры → громкость, размер, обложка; плюс логика, которую уже
ломали: оформление при смене типа (фильм «под MLBB»), кампании на чужих видео, текст публикации от ИИ.
Каждый шаг: (название, ok, подробности). Ошибка одного шага не останавливает остальные.
"""
import logging
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

from . import ai, config as cfg, media, pipeline

log = logging.getLogger(__name__)


def _lufs(path: Path) -> float | None:
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
                       capture_output=True, text=True, errors="replace")
    m = re.findall(r"I:\s+(-?[\d.]+) LUFS", r.stderr)
    return float(m[-1]) if m else None


def _make_source(d: Path) -> Path:
    """40 с: 4 «сцены» разного цвета с движением (склейки) и звук с паузами, как у речи."""
    src = d / "source.mp4"
    parts = []
    for i, c in enumerate(("0x335577", "0x775533", "0x337755", "0x553377")):
        parts.append(f"color=c={c}:s=1920x1080:r=30:d=10,drawbox=x='mod(t*300+{i * 200},1700)':y=400:w=220:h=220:"
                     f"color=white@0.8:t=fill[v{i}]")
    vf = ";".join(parts) + ";" + "".join(f"[v{i}]" for i in range(4)) + "concat=n=4:v=1:a=0[v]"
    af = "sine=f=220:d=40,volume='if(lt(mod(t,3),2),0.6,0.02)':eval=frame[a]"
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-filter_complex", f"{vf};{af}",
                    "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                    "-c:a", "aac", "-shortest", str(src)], check=True, timeout=180)
    return src


def run(settings: dict, progress=lambda s: None, ai_text: bool = True) -> tuple[list, list[Path], Path]:
    """Возвращает (шаги, готовые файлы для отправки, папка — удалить после отправки)."""
    steps: list[tuple[str, bool, str]] = []
    files: list[Path] = []
    d = cfg.DATA_DIR / "jobs" / f"selftest_{uuid.uuid4().hex[:6]}"
    d.mkdir(parents=True, exist_ok=True)

    def step(name, fn):
        t0 = time.time()
        try:
            detail = fn() or ""
            steps.append((name, True, f"{detail} ({time.time() - t0:.0f} с)".strip()))
        except Exception as e:
            log.exception("selftest: %s", name)
            steps.append((name, False, str(e)[:200]))

    # 1. окружение
    def env():
        free = shutil.disk_usage(cfg.DATA_DIR).free / 2 ** 30
        out = [f"диск: {free:.0f} ГБ свободно"]
        if free < 10:
            raise RuntimeError(f"мало места на диске: {free:.1f} ГБ")
        try:   # свободная память (Windows)
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("l", ctypes.c_ulong), ("load", ctypes.c_ulong)] + \
                           [(n, ctypes.c_ulonglong) for n in ("tot", "avail", "tp", "ap", "tv", "av", "ext")]
            ms = MS()
            ms.l = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                out.append(f"память: {ms.avail / 2 ** 30:.1f} из {ms.tot / 2 ** 30:.0f} ГБ свободно")
        except Exception:
            pass
        return ", ".join(out)
    progress("🧪 Проверяю ПК…")
    step("Компьютер", env)

    def key():
        if not cfg.LLM_ON:
            raise RuntimeError("ИИ не подключён — /aikey")
        return ai.check_key()
    step("Ключ ИИ", key)

    # 2. логика, которая уже ломалась
    def type_switch():
        st = {**settings, **pipeline.TYPE_STYLE["mlbb"], "camp_id": "x", "camp_label": "TWITCH: someone"}
        e = pipeline._with_detected(st, {"content": "movie"})
        bad = {k: e.get(k) for k, v in (("mode", "game"), ("sub_words", "auto"), ("title", "hook"), ("director", "on"))
               if e.get(k) == v}
        if e.get("content") != "movie" or bad or e.get("camp_id"):
            raise RuntimeError(f"фильм остаётся с игровым оформлением/кампанией: {bad or e.get('camp_id')}")
        return "фильм при пресете MLBB оформляется как фильм"
    step("Фильм ≠ MLBB", type_switch)

    def camp_foreign():
        st = {"content": "mlbb", "camp_id": "c", "camp_label": "TWITCH: oneshotmlbb", "camp_req": {}}
        if pipeline._with_detected(st, {"content": "mlbb", "src_owner": "OtherGuy"}).get("camp_id"):
            raise RuntimeError("кампания цепляется к чужому стриму")
        if not pipeline._with_detected(st, {"content": "mlbb", "src_owner": "Oneshot_MLBB"}).get("camp_id"):
            raise RuntimeError("кампания не ставится на стрим своего стримера")
        return "ник стримера только на его стримах"
    step("Кампании", camp_foreign)

    def title_type():
        cases = {("GTA 5 RP серия 12", ""): "game", ("Minecraft выживание, сезон 3", ""): "", ("Трейлер GTA 6", ""): "game",
                 ("Bang Bang (2014) лучшие сцены", ""): "", ("Смотрим фильм на стриме", ""): "",
                 ("Менталист 2 сезон 5 серия — сериал", ""): "movie", ("Сибирь (2018) фильм", ""): "movie",
                 ("ДОРОГА К МИФУ", "Oneshot_MLBB"): "mlbb", ("Mobile Legends: Bang Bang ранг", ""): "mlbb",
                 ("Сибирь (2018) фильм", "mlbb_clips.mp4"): "movie", ("ПАБГ мобайл 1 vs 4", ""): "pubg"}
        bad = [f"{t!r}→{ai.title_guess(t, h) or 'кадры'}" for (t, h), want in cases.items()
               if ai.title_guess(t, h) != want]
        if bad:
            raise RuntimeError("тип по названию: " + "; ".join(bad))
        return "игры с «серия/сезон/трейлер» не уходят в фильмы"
    step("Игра или фильм", title_type)

    # 3. настоящий монтаж
    src = None

    def make():
        nonlocal src
        src = _make_source(d)
        return "40 с, 1080p"
    progress("🧪 Готовлю тестовое видео…")
    step("Тестовое видео", make)

    for kind, ranges, size in (("movie", [(4.0, 24.0)], (1080, 1080)), ("mlbb", [(12.0, 27.0)], (1080, 1920))):
        if not src:
            break
        name = "Монтаж фильма" if kind == "movie" else "Монтаж игры"
        holder = {}

        def cut(kind=kind, ranges=ranges, size=size, holder=holder):
            st = {**settings, **pipeline.TYPE_STYLE[kind], "content": kind, "content_lock": 1,
                  "ranges": ranges, "clips": 1, "review": "off", "kino_review": "off", "teaser": "off"}
            wd = d / kind
            wd.mkdir(exist_ok=True)
            s2 = wd / "source.mp4"
            shutil.copy(src, s2)
            A = pipeline.analyze(s2, st, lambda m: progress(f"🧪 {name}: {m}"))
            clips = pipeline.choose(A, st, 1)
            if not clips:
                raise RuntimeError("не выбрался ни один фрагмент")
            res = pipeline.render(s2, wd, st, A, clips[:1], lambda m: progress(f"🧪 {name}: {m}"))
            if not res:
                raise RuntimeError("монтаж ничего не выдал")
            r = res[0]
            out = Path(r["path"])
            info = media.probe(out)
            problems = []
            if (info["w"], info["h"]) != size:
                problems.append(f"кадр {info['w']}×{info['h']} вместо {size[0]}×{size[1]}")
            want = ranges[0][1] - ranges[0][0]
            if not want * 0.5 <= info["duration"] <= want + 15:
                problems.append(f"длина {info['duration']:.0f} с при куске {want:.0f} с")
            lu = _lufs(out)
            if lu is None or not -17.5 <= lu <= -11:
                problems.append(f"громкость {lu} LUFS (норма около −14)")
            if problems:
                raise RuntimeError("; ".join(problems))
            files.append(out)
            holder["r"], holder["A"] = r, A
            cov = r.get("cover")
            if settings.get("cover", "on") == "on" and kind == "movie":
                if not cov or not Path(cov).exists():
                    raise RuntimeError("обложка не создалась")
                wh = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                     "stream=width,height", "-of", "csv=p=0", str(cov)],
                                    capture_output=True, text=True).stdout.strip()
                if wh != "1080,1920":
                    raise RuntimeError(f"обложка «{wh}» — битая или не того размера")
                files.append(Path(cov))
            return f"{info['w']}×{info['h']}, {info['duration']:.0f} с, {lu:.1f} LUFS" + \
                (", обложка ✅" if cov else "")
        step(name, cut)

        if kind == "movie" and ai_text and cfg.LLM_ON and holder.get("r"):
            def pub(holder=holder):
                segs = [{"s": 4.0, "e": 9.0, "t": "Ты думал, я не узнаю, что это был ты?"},
                        {"s": 10.0, "e": 15.0, "t": "Я узнал. И теперь всё закончится."}]
                p = ai.publish_text({**holder["r"], "content": "movie"}, segs, "movie", "ru", "")
                t = (p.get("title") or "").strip()
                if not t or re.match(r"(?i)^часть\s*\d", t):
                    raise RuntimeError(f"ИИ не дал названия: «{t}»")
                if not p.get("desc"):
                    raise RuntimeError("ИИ не дал описания")
                return f"«{t[:60]}»"
            step("Текст публикации (ИИ)", pub)
    return steps, files, d


def report(steps) -> str:
    ok = sum(1 for _, good, _ in steps if good)
    lines = [f"🧪 <b>Самопроверка: {ok}/{len(steps)}</b>" + (" — всё работает" if ok == len(steps) else "")]
    for name, good, detail in steps:
        lines.append(f"{'✅' if good else '❌'} {name}: {detail}")
    return "\n".join(lines)
