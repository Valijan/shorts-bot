# Proposal

## Why

После правки `campfix-studio-open` автоисправление Oneshot 19 дек снова дало 0 из 3, но теперь со скрином: Studio на `/video/CpOBOmQXKVA/edit` показывает свою страницу «Произошла ошибка». Канал при этом открылся верный. Все три ролика — из журнала публикаций, по которым YouTube не отдал данные («проверю прямо в Studio»). Журнал хранит и ролики, которые бот сам удалил (`deleted.jsonl`), а список /campfix их не исключал — бот каждый день открывает в Studio несуществующие ролики и пишет «не вышло».

## What Changes

- Список роликов /campfix и автоисправления не берёт ролики из `deleted.jsonl` и из нового списка `campfix-skip.json`.
- Если Studio показывает «Произошла ошибка» и после перезагрузки тоже, ролик считается недоступным на этом канале: он не идёт в «не вышло», а уходит в отдельную графу «нет на канале» и в `campfix-skip.json`, больше его не трогаем. Причину уточняем у YouTube снаружи (удалён или просто не на этом канале).
- Отчёты (авто и /campfix) показывают такие ролики отдельно: «N нет на канале (удалены) — больше не трогаю».

## Capabilities

### New Capabilities

### Modified Capabilities
- `campaign-tag-fix`: ролики, которых нет на канале, не считаются сбоем и не повторяются.

## Impact

- `app/ytupload.py` — `StudioMissing`, `_studio_error`, `campfix_skip_ids`, `_skip_add`, ветка в `_wait_editor` и `_set_campaign_tags_studio` (`missing`).
- `app/bot.py` — `_game_shorts` пропускает удалённые/недоступные, отчёты `campfix_auto` и `_campfix_apply`.
- Новый файл данных `data/campfix-skip.json`. Тесты: `tests/test_campfix_studio.py`.
