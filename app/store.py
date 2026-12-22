"""Надёжная запись JSON-состояния (настройки, очереди, журналы).

Обычный write_text при выключении ПК посреди записи оставляет обрезанный файл, а бот потом молча
читает пустые настройки и затирает ими всё. Здесь пишем во временный файл и подменяем им старый
одним действием, а прошлую версию держим рядом (.bak) — если основной файл всё же битый, берём её.
"""
import json
import os
import shutil
import threading
import time
from pathlib import Path

_LOCK = threading.RLock()   # запись из разных потоков (загрузки двух каналов, замеры) — по очереди


def _bak(path: Path) -> Path:
    return path.with_name(path.name + ".bak")


def read_json(path, default=None):
    path = Path(path)
    for p in (path, _bak(path)):
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return default


_SEEN: dict = {}   # файл → (время, размер, данные): экраны меню читают одни и те же клипы десятки раз


def read_cached(path) -> dict:
    """Словарь из файла; не изменился — без повторного чтения. Файла нет или он битый — пусто."""
    path = str(path)
    try:
        st = os.stat(path)
        old = _SEEN.get(path)
        if old and old[:2] == (st.st_mtime_ns, st.st_size):
            return dict(old[2])
        with open(path, encoding="utf-8") as f:
            data = dict(json.load(f))
    except (OSError, ValueError, TypeError):
        _SEEN.pop(path, None)
        return {}
    if abs(time.time() - st.st_mtime) > 2:   # только что записанный могут тут же переписать — такой не запоминаем
        if len(_SEEN) > 1000:
            _SEEN.clear()
        _SEEN[path] = (st.st_mtime_ns, st.st_size, data)
    return dict(data)


def write_json(path, data, **dumps_kw):
    path = Path(path)
    text = json.dumps(data, **dumps_kw)
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        if path.exists():
            try:   # прошлая целая версия — запасная, если основной файл когда-нибудь окажется битым
                json.loads(path.read_text(encoding="utf-8"))
                shutil.copyfile(path, _bak(path))
            except (OSError, ValueError):
                pass
        for attempt in range(5):   # на Windows файл может быть на миг занят антивирусом/чтением
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.2)


def update_json(path, fn, default=None, **dumps_kw):
    """Прочитать — изменить — записать под общей блокировкой (без потери чужих записей)."""
    with _LOCK:
        data = read_json(path, default)
        data = fn(data)
        write_json(path, data, **dumps_kw)
        return data
