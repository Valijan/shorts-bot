## 1. Подпись по автору

- [x] 1.1 Тест `tests/test_streamer_label.py`: эфир oneshotmlbb × MLBB, PUBG, другая игра × кампания Oneshot, Smetanduck, нет — после одного, двух и трёх вызовов всегда Oneshot
- [x] 1.2 Исправить `_with_detected` в `app/pipeline.py`
- [x] 1.3 Тесты: неизвестный автор в другой игре и фильм — без кампании; `expected_label` совпадает с тегами

## 2. Ник на экране

- [x] 2.1 Искать ник на экране для всех `GAMES` и проверить тестом с подменённым ИИ

## 3. Проверка

- [ ] 3.1 pyflakes app/, весь pytest, независимое ревью, CI
- [ ] 3.2 После `/update`: клип со стрима Oneshot по другой игре подписан «TWITCH: ONESHOTMLBB»
