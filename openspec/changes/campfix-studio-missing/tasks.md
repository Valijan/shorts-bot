# Tasks

## 1. Studio и список

- [x] 1.1 `_wait_editor`: страница ошибки Studio → одна перезагрузка → `StudioMissing`
- [x] 1.2 `_set_campaign_tags_studio`: `missing` отдельно от `failed`, уточнение через `public_gone`, запись в `campfix-skip.json`
- [x] 1.3 `campfix_skip_ids` (deleted.jsonl + campfix-skip.json); `_game_shorts` их пропускает

## 2. Бот

- [x] 2.1 Отчёты `campfix_auto` и `_campfix_apply`: графа «нет на канале»
- [x] 2.2 Тесты в `tests/test_campfix_studio.py`; `pyflakes app/` и весь `pytest` без ошибок
- [ ] 2.3 Проверить на ПК: /campfix по Oneshot — три ролика уходят в «нет на канале», остальные исправляются

## Workflow follow-up

- PR → CI «checks» → слияние по команде владельца.
