# Tasks

## 1. Ссылки и лимит гостя

- [x] 1.1 `app/guest.py`: список разрешённых видеосайтов и `bad_urls(urls)` (схема http/https, без порта и логина, имя сайта из списка или его поддомен); тест `tests/test_guest_links.py` на YouTube, поддомен, IP, `router.local`, порт, логин, похожее имя `youtube.com.evil.io`
- [x] 1.2 `_guest_gate`: если в сообщении гостя есть неподходящие ссылки — ответ со списком сайтов, сообщение дальше не идёт; проверка `pytest tests/test_guest_links.py`
- [x] 1.3 `ytdl` и `best_quality` с флагом `guest` (без файла куков, без общего кэша исходников, для гостя не звать `live.yt_resolve`); вызовы из задач и `on_link` передают флаг; тест `tests/test_guest_bot.py`, что для гостя в опции yt-dlp не попадает `cookiefile`
- [x] 1.4 `on_many_links`: для гостя ставить не больше `MAX_JOBS - guest_jobs(uid)` ссылок и сообщать о пропущенных; функция подсчёта `guest.take_for_guest(urls, busy)` с тестом на пачку из 10 (`tests/test_guest_links.py`, `tests/test_guest_bot.py`)

## 2. Установка и обновление только проверенным кодом

- [x] 2.1 `app/selfupdate.py`: `is_green(runs)` (все завершены, ни одна не упала, хотя бы одна success), `green_sha` на ней; тесты в `tests/test_selfupdate.py`, включая «все skipped»
- [x] 2.2 `windows/setup.py`: такой же `is_green`/`green_sha`, архив `codeload.../zip/<sha>`; нет проверенного коммита или нет связи — понятная ошибка; тест `tests/test_setup_green.py`
- [x] 2.3 `windows/install.bat`: скачивать `setup.py` из проверенного коммита, при ошибке — сообщение и выход; проверка — та же строка `python -c` на Linux печатает sha проверенного коммита и скачивает его `setup.py`

## 3. Проверка

- [x] 3.1 `python -m pyflakes app windows` и `python -m pytest -q tests` проходят

## Workflow follow-up
- PR → независимое ревью → CI «checks» → слияние по команде владельца.
- Владельцу: включить вход в два шага на GitHub и защиту ветки `main`.
