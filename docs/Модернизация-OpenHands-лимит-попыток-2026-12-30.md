# Модернизация OpenHands — ограничение попыток LLM и внедрение исправления

**Дата:** 30 декабря 2026. **Статус:** минимальное исправление внедрено в установку; `max_batches_per_run: 0`; DeepSeek не вызывался; историческая очередь не затронута.

## 1. Изменение

`memory-pilot/scripts/hook_write.py`, цикл `main()`: счётчик успешных пакетов `done` заменён на счётчик попыток `attempts`, который увеличивается **до** вызова `process_conversation()`.

```diff
-                done = 0
+                attempts = 0
                 for conv_hex in targets:
-                    if done >= max_batches:
+                    if attempts >= max_batches:
                         break
+                    attempts += 1
                     try:
                         process_conversation(conv_hex, cfg, cache)
                     except Exception as exc:
                         s1.log(HOOK, f"{conv_hex}: unexpected: {type(exc).__name__}: {exc}")
                         continue
-                    if outcome.get("status") in ("written", "already_written"):
-                        done += 1
```

Свойства:

- `max_batches_per_run: 1` — максимум одна попытка обработки за запуск хука, включая `failed`, `extraction_incomplete`, `busy` и неожиданное исключение;
- `max_batches_per_run: 0` — ни одной попытки и ни одного вызова LLM;
- существующая логика статусов, сохранения очереди и повторов в `process_conversation()` не изменялась;
- новых сервисов, файлов состояния, зависимостей и настроек не добавлено; обновлено только описание существующего ключа в `memory-pilot/README.md`.

## 2. Изолированный регрессионный тест

Добавлен `memory-pilot/scripts/attempt_limit_selftest.py`. Тест не вызывает LLM, работает в отдельном временном каталоге и подменяет `process_conversation` в памяти процесса; очередь из JSONL остаётся байтно неизменной.

Результат: **7/7 PASS**

- `max_batches=1`, статус `written` → 1 попытка;
- `max_batches=1`, статус `already_written` → 1 попытка;
- `max_batches=1`, статус `failed` → 1 попытка;
- `max_batches=1`, статус `extraction_incomplete` → 1 попытка;
- `max_batches=1`, статус `busy` → 1 попытка;
- `max_batches=2`, статусы `failed` + `extraction_incomplete` → ровно 2 попытки;
- `max_batches=0` → 0 попыток;
- во всех случаях JSONL-файлы очереди не изменены.

Команда:

```bash
/projects/memory-pilot/venv/bin/python memory-pilot/scripts/attempt_limit_selftest.py
```

## 3. Внедрение и откат

| Параметр | Значение |
|---|---|
| Прежний установленный `scripts/hook_write.py` | SHA-256 `792e1022e1620c581ab032093abaa4cb23201c7ad9acdaf8ea5eadd99302ec7d` |
| Новый установленный `scripts/hook_write.py` | SHA-256 `42ca05dcdf5c7a0f1096baa61a357a34b07211ec2469910732a6b1fd0026196e` |
| Прежний файл для отката | `/projects/memory-pilot/scripts/hook_write.py.pre-attempt-limit-20261230` (SHA-256 `792e1022…`, проверена) |
| Контрольная сумма файла отката | `/projects/memory-pilot/scripts/hook_write.py.pre-attempt-limit-20261230.sha256` |
| Исходный код в Git | `33faad5:memory-pilot/scripts/hook_write.py` |
| Права и установка | атомарная замена через временный файл; `py_compile` — OK |

Новая полная резервная копия не создавалась: сохранён только прежний изменяемый файл и его SHA-256. Откат:

```bash
cp -p /projects/memory-pilot/scripts/hook_write.py.pre-attempt-limit-20261230 \
      /projects/memory-pilot/scripts/hook_write.py
sha256sum /projects/memory-pilot/scripts/hook_write.py   # должен быть 792e1022…
```

После отката `max_batches_per_run` остаётся `0`, очередь и хранилище не затрагиваются.

## 4. Состояние после внедрения

- `stage1/config.json`: `enabled: true`, `max_batches_per_run: 0`; автоматические вызовы LLM не включались.
- Замороженная историческая очередь `/projects/memory-pilot/stage1/queue-frozen-2026-12-30/`: **9 файлов / 322 события**, SHA-256 всех файлов совпадает с `MANIFEST.json`.
- Активная очередь: `0648be53aed445569956836d488008ef.jsonl` — **2 новых события** (`event_index` 2749 и 2853), `state.last_index=2854`; новых событий больше 322-х исторических нет среди замороженных, пересечения отсутствуют.
- Store: `points=1049`, `history=2097` — без изменений.
- `writes.jsonl`: без новых записей, DeepSeek и платные вызовы не запускались.
- Активных хуков и удерживаемых блокировок после проверки нет.
- Временные тестовые каталоги и сгенерированные `.pyc` удалены; рабочее дерево содержит только исходное изменение, тест и документацию.

## 5. Следующий шаг

Автоматическая обработка остаётся выключенной до отдельного разрешения владельца. После разрешения:

1. Включить `max_batches_per_run: 1` под `flock` — один запуск хука сможет сделать не более одной попытки обработки **новых** событий активной очереди; при ошибке попытка не превратится в несколько вызовов.
2. Наблюдать `stage1/writes.jsonl`, `stage1_write.log` и `memory_health.py`.
3. Замороженные 322 события обрабатывать только отдельно и по новому разрешению.
