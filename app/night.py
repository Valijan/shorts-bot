"""Ночной режим: несколько стримеров Twitch по очереди.

Для каждого стримера берём запись последнего (или идущего) эфира, читаем её чат целиком,
находим всплески тем же детектором, что и в живом режиме, докачиваем только нужные куски
и отдаём в монтаж. Пока клипы одного стримера не смонтированы — к следующему не переходим.
"""
import logging
import shutil
import threading
import time
from pathlib import Path

from . import config as cfg
from . import pieces, ytvod
from .backfill import TAIL, _gql, _ts, find_moments, grab, hms, muted_spans, vod_chat, with_sound

log = logging.getLogger(__name__)

Q_LAST = ("query($l:String!){user(login:$l){displayName stream{createdAt archiveVideo{id}}"
          " videos(first:3,type:ARCHIVE,sort:TIME){edges{node{id createdAt lengthSeconds title}}}}}")


def latest_vod(login: str) -> dict | None:
    """Запись идущего эфира или последнего прошедшего: {id, dur, live, ago, title}."""
    user = _gql(Q_LAST, {"l": login}).get("user")
    if not user:
        raise RuntimeError("такого канала нет")
    vids = [e.get("node") or {} for e in (user.get("videos") or {}).get("edges") or []]
    st = user.get("stream")
    now = time.time()
    if st:
        started = _ts(st.get("createdAt"))
        vid = (st.get("archiveVideo") or {}).get("id")
        if not vid:
            vid = next((v.get("id") for v in vids if abs(_ts(v.get("createdAt")) - started) < 900), None)
        if vid:
            return {"id": str(vid), "dur": max(0.0, now - started - TAIL), "live": True, "ago": 0.0,
                    "title": next((v.get("title") for v in vids if str(v.get("id")) == str(vid)), "")}
    if not vids:
        return None
    v = vids[0]
    dur = float(v.get("lengthSeconds") or 0)
    return {"id": str(v["id"]), "dur": dur, "live": False, "title": v.get("title") or "",
            "ago": max(0.0, now - _ts(v.get("createdAt")) - dur)}


def _ago(sec: float) -> str:
    h = int(sec // 3600)
    return "только что" if h < 1 else (f"{h} ч назад" if h < 48 else f"{h // 24} дн назад")


class NightRun(threading.Thread):
    def __init__(self, logins: list[str], per: int, root: Path, on_clip, on_event, busy, on_vod=None, vods=None,
                 taken=None, on_state=None):
        super().__init__(daemon=True, name="night")
        self.on_vod, self.vods = on_vod, dict(vods or {})   # запись, найденную заранее, — её и режем
        self.taken = {k: list(v) for k, v in (taken or {}).items()}   # логин → начала моментов, уже отданных в монтаж
        self.on_state = on_state or (lambda st: None)   # что осталось разобрать: после перезапуска продолжим отсюда
        self.logins, self.per, self.root = logins, per, root
        self.on_clip, self.on_event, self.busy = on_clip, on_event, busy
        self.stop_ev = threading.Event()
        self.pause_ev = threading.Event()   # set — пауза: новые моменты не качаем, текущий клип домонтируется
        self.state, self.idx = "запускаюсь", 0
        self.results: list[str] = []
        self.clips = sum(len(v) for v in self.taken.values())
        self.det = dict(ratio=cfg.LIVE_RATIO, z=cfg.LIVE_Z, min_score=cfg.LIVE_MIN_CHAT, pre=cfg.LIVE_PRE,
                        post=cfg.LIVE_POST, lmin=cfg.LIVE_MIN, lmax=cfg.LIVE_MAX, cooldown=cfg.LIVE_COOLDOWN)

    def stop(self):
        self.stop_ev.set()
        self.pause_ev.clear()

    def _save(self):
        if self.stop_ev.is_set() or self.idx >= len(self.logins):
            return
        try:
            self.on_state({"logins": self.logins[self.idx:], "per": self.per, "vods": dict(self.vods),
                           "taken": {k: list(v) for k, v in self.taken.items()}, "paused": self.pause_ev.is_set()})
        except Exception as e:   # не сохранилось — разбор идёт дальше
            log.warning("night: ход разбора не сохранён: %s", e)

    def toggle_pause(self) -> bool:
        """True — теперь на паузе."""
        on = not self.pause_ev.is_set()
        (self.pause_ev.set if on else self.pause_ev.clear)()
        self._save()
        return on

    def change_per(self, d: int) -> int:
        """➖/➕: сколько клипов брать у стримера (меняется на ходу, уже сделанные не трогаем)."""
        self.per = max(1, min(50, self.per + d))
        self._save()
        return self.per

    def _hold(self):
        while self.pause_ev.is_set() and not self.stop_ev.wait(2):
            pass

    def status(self) -> str:
        done = "\n".join(f"✔️ {r}" for r in self.results)
        left = self.logins[self.idx + 1:] if self.idx < len(self.logins) else []
        q = f"\n⏳ дальше: {', '.join(left)}" if left else ""
        cur = (f"\n▶️ {self.idx + 1}/{len(self.logins)} <b>{self.logins[self.idx]}</b>: {self.state}"
               if self.idx < len(self.logins) and not self.stop_ev.is_set() else "")
        pause = "\n⏸ <b>на паузе</b>" if self.pause_ev.is_set() else ""
        return (f"🌙 <b>Ночной разбор</b> · клипов всего: {self.clips} · по {self.per} на стримера{pause}"
                + (f"\n{done}" if done else "") + cur + q)

    def run(self):
        try:
            for i, login in enumerate(self.logins):
                self.idx = i
                if self.stop_ev.is_set():
                    return
                self._save()
                try:
                    n, note = self._one(login)
                    self.results.append(f"{login}: {n} клип(ов){note}")
                except Exception as e:
                    log.exception("night %s", login)
                    self.results.append(f"{login}: ошибка — {str(e)[:120]}")
                    self.on_event(f"⚠️ 🌙 <b>{login}</b>: не получилось ({str(e)[:150]}). Иду к следующему.")
            self.idx = len(self.logins)
            if not self.stop_ev.is_set():
                self.on_event("🌙 <b>Ночной разбор закончен.</b>\n" + "\n".join(f"• {r}" for r in self.results))
        finally:
            shutil.rmtree(self.root, ignore_errors=True)
            self.on_state(None)

    def _wait_queue(self, upto: int):
        while self.busy() > upto and not self.stop_ev.wait(5):
            pass

    def _one(self, login: str) -> tuple[int, str]:
        self.state = "ищу запись эфира"
        yt = login.startswith("yt:")
        vod = self.vods.get(login) or (ytvod.latest_vod(login) if yt else latest_vod(login))
        if vod and yt and vod["live"]:
            self.on_event(f"🌙 <b>{login}</b>: эфир ещё идёт или запись обрабатывается YouTube. Пропускаю.")
            return 0, " — эфир идёт"
        if not vod or vod["dur"] < 300:
            self.on_event(f"🌙 <b>{login}</b>: записи эфира нет (стример не сохраняет трансляции). Пропускаю.")
            return 0, " — записи нет"
        self.vods[login] = vod   # после перезапуска продолжим эту же запись, даже если вышел новый эфир
        self._save()

        def mark():   # разобранную запись сами второй раз не режем; ошибка или перезапуск до первого клипа — повторим
            if not vod["live"] and self.on_vod:
                self.on_vod(login, vod["id"])
        when = "идёт сейчас" if vod["live"] else f"закончился {_ago(vod['ago'])}"
        self.state = f"читаю чат записи ({hms(vod['dur'])})"
        self.on_event(f"🌙 {self.idx + 1}/{len(self.logins)} <b>{login}</b>: эфир {hms(vod['dur'])}, {when}. "
                      "Читаю чат и ищу моменты…")
        dur_txt = hms(vod["dur"])

        def prog(f):
            self.state = f"читаю чат записи ({dur_txt}): {int(f * 100)}%"
        msgs = (ytvod.vod_chat(vod["id"]) if yt
                else vod_chat(vod["id"], vod["dur"], self.stop_ev, progress=prog))
        if self.stop_ev.is_set():
            mark()
            return 0, " — остановлено"
        if not msgs:
            mark()
            self.on_event(f"🌙 <b>{login}</b>: чат записи пуст. Пропускаю.")
            return 0, " — чат пуст"
        found = find_moments(msgs, vod["dur"], **self.det)
        if not found:
            mark()
            self.on_event(f"🌙 <b>{login}</b>: всплесков в чате не нашёл. Иду дальше.")
            return 0, " — всплесков нет"
        muted = 0
        if not yt:   # Twitch вырезает звук под чужой музыкой — такие моменты вышли бы немыми
            self.state = "проверяю, где в записи есть звук"
            ok = with_sound(found, muted_spans(vod["id"]))
            muted, found = len(found) - len(ok), ok
        if muted:
            self.on_event(f"🔇 <b>{login}</b>: пропускаю моментов: {muted} — Twitch вырезал в них звук из-за музыки.")
        if not found:
            mark()
            return 0, " — во всех моментах вырезан звук"
        # порядок — от самого яркого: «➖/➕» на табло меняют, сколько из них возьмём, прямо во время разбора
        from .chatmood import rank
        taken = self.taken.setdefault(login, [])
        ranked = sorted(found, key=rank, reverse=True)[:50]
        ranked = [m for m in ranked if not any(abs(m["start"] - t) < 1 for t in taken)]
        have = len(taken)   # взято до перезапуска
        self.state = f"нашёл ярких моментов: {have + len(ranked)}, беру {min(self.per, have + len(ranked))}"
        d = self.root / login.replace(":", "_").replace("/", "_")   # «yt:@ник» — двоеточие нельзя в Windows
        d.mkdir(parents=True, exist_ok=True)
        sent = have
        k = fails = 0
        # немой или нескачанный момент места не занимает: берём следующий, но не больше 10 лишних попыток
        while sent < self.per and k < min(self.per + 10, len(ranked)):
            m = ranked[k]
            k += 1
            self._wait_queue(2)            # не заваливаем очередь — монтаж идёт по одному
            self._hold()
            if self.stop_ev.is_set():
                mark()
                return sent, " — остановлено"
            self.state = f"качаю момент {sent + 1}/{min(self.per, have + len(ranked))} (на {hms(m['start'])} эфира)"
            out = d / f"night_{int(m['start'])}.mp4"
            a, b, span = pieces.around(m["start"], m["end"], vod["dur"])
            if (ytvod.grab if yt else grab)(vod["id"], a, b, out, span):
                sent += 1
                self.clips += 1
                self.on_clip(out, {**m, "at": m["start"], "span": span}, login)
                taken.append(m["start"])
                fails = 0
                if len(taken) == have + 1:
                    mark()
                self._save()
            else:
                fails += 1
                if fails >= 5:   # похоже, дело не в моментах, а в сети — не перебираем всю запись
                    break
        self.state = "домонтирую последние клипы"
        self._wait_queue(0)                # к следующему стримеру — только когда очередь пуста
        return sent, ""
