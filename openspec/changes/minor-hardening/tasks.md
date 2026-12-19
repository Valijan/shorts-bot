# Tasks

## 1. Доступ и установка

- [x] 1.1 `AccessMiddleware`: без владельца не закреплять первого написавшего, отвечать ID и подсказкой; тест `test_unconfigured_bot_answers_nobody`
- [x] 1.2 `windows/setup.py`: убрать вписанный ID, спрашивать ID или @ник (несколько через запятую); проверка — `pyflakes windows`, строки с ID в файле нет

## 2. Сеть и файлы

- [x] 2.1 `outro._fetch_sface`: SHA-256, временный файл; тест `test_sface_checked_by_sha256`
- [x] 2.2 `live.cookie_config` и `--config` в `_cmd`; тесты `test_streamlink_cookies_in_private_file`, `test_live_cmd_has_no_cookie_on_command_line`
- [x] 2.3 `selfupdate.prune_stale` в обновлении архивом; тест `test_prune_stale_only_code`
- [x] 2.4 `.mcp.json`: `ruflo@3.88.0`; проверка — `@latest` в файле нет

## 3. Тексты ИИ

- [x] 3.1 `ai.strip_links` в `clean_title`, описаниях и названии фильма; строка про чужие данные в промптах публикации; тест `test_links_removed_from_ai_texts`

## 4. Проверка

- [x] 4.1 `python -m pyflakes app windows` и `python -m pytest -q tests` проходят

## Workflow follow-up
- PR → независимое ревью → CI «checks» → слияние по команде владельца.
