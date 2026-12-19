# Tasks

## 1. Studio

- [x] 1.1 `_studio_channel`: открыть Studio канала по прямой ссылке, сверить id; нет входа или не тот канал — одна причина на все ролики
- [x] 1.2 `_wait_editor`: вход, подтверждение личности, уход со страницы ролика, Esc от всплывашек, запасные селекторы; тот же цикл после перезагрузки
- [x] 1.3 `_short_err` и `_studio_debug` (скрин + HTML в `data/debug`, последние 20); `set_campaign_tags` отдаёт `shot`

## 2. Бот

- [x] 2.1 `campfix_auto` и `_campfix_apply` присылают скрин первого сбоя
- [x] 2.2 `tests/test_campfix_studio.py`; `pyflakes app/` и весь `pytest` без ошибок
- [ ] 2.3 Проверить на ПК: /campfix → «Исправить все» по Oneshot; если снова не вышло — по скрину понять причину

## Workflow follow-up

- PR → ревью → CI «checks» → слияние по команде владельца.
