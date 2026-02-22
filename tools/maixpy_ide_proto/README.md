# MaixPy IDE Protocol CLI (without IDE)

Небольшой CLI/скрипт для работы с платами MaixPy v1 (K210) через тот же UART-протокол, который использует `MaixPy IDE` (`ide=True` режим).

Что умеет:
- `upload`: загрузка файла на устройство (`USBDBG_FILE_SAVE`) + авто-fallback на raw REPL
- `download`: выгрузка файла с устройства (IDE helper) + fallback на raw REPL
- `fs-ls`, `fs-cat`, `fs-rm`, `fs-mkdir`, `fs-stat`: файловые операции через raw REPL (`uos.*`)
- `run`, `run-file`, `stop`: запуск/остановка кода
- `tail`: чтение вывода (`print`) из буфера IDE
- `debug`: быстрый цикл upload + run + stream output (с raw REPL fallback)

## Установка

Установка как пакет `maixctl` напрямую с GitHub:

```bash
pip install 'git+https://github.com/pastukhov/maixctl.git'
# или
pip install 'git+ssh://git@github.com/pastukhov/maixctl.git'
```

После установки доступна команда:

```bash
maixctl --help
```

Локальный/legacy-вариант (wrapper-скрипт в `tools/` тоже работает):

```bash
pip install pyserial
```

## Быстрый старт

Проверка протокола (если плата уже в `ide=True` режиме):

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py ping --port /dev/ttyUSB0
```

Попробовать перевести плату в IDE-режим автоматически и проверить версию:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py version \
  --port /dev/ttyUSB0 \
  --enter-ide
```

Загрузка `main.py`:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py upload \
  --port /dev/ttyUSB0 --enter-ide \
  ./main.py /flash/main.py
```

Загрузка бинарного файла (raw REPL binary fallback):

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py upload \
  --port /dev/ttyUSB0 --enter-ide --raw-binary \
  ./model.bin /flash/model.bin
```

Запуск и просмотр вывода:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py run-file \
  --port /dev/ttyUSB0 /flash/main.py --follow
```

Быстрый режим "отладки" (upload + run + tail):

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py debug \
  --port /dev/ttyUSB0 --enter-ide \
  ./main.py
```

Выгрузка файла с устройства:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py download \
  --port /dev/ttyUSB0 /flash/main.py ./dumped_main.py
```

Выгрузка бинарного файла:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py download \
  --port /dev/ttyUSB0 --enter-ide --raw-binary \
  /flash/file.bin ./file.bin
```

Список файлов на устройстве:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-ls \
  --port /dev/ttyUSB0 /flash
```

Прочитать текстовый файл:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-cat \
  --port /dev/ttyUSB0 /flash/boot.py
```

Прочитать бинарный файл и сохранить локально:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-cat \
  --port /dev/ttyUSB0 --raw-binary \
  /flash/file.bin --out ./file.bin
```

Удалить файл (или пустую директорию):

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-rm \
  --port /dev/ttyUSB0 /flash/tmp.py
```

Создать директорию и посмотреть stat:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-mkdir \
  --port /dev/ttyUSB0 /flash/newdir
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-stat \
  --port /dev/ttyUSB0 /flash/boot.py
```

## Совместимость (проверено на M5StickV / MaixPy 2020-07-21)

На старых прошивках MaixPy v1 IDE-протокол работает частично. Для конкретной проверенной платы:

- `ping` (`QUERY_STATUS`) — работает
- `run --code 'print(...)'` через IDE `SCRIPT_EXEC` — работает
- `version` (`FW_VERSION`) — отвечает `0.0.0` (некорректно)
- `upload` через IDE `FILE_SAVE` — может возвращать `status: 0 (ok)`, но файл не создаётся
- `download` через IDE helper (`SCRIPT_EXEC`) — не работает (в буфере только `>>>`)
- `debug` через IDE `execfile(remote)` — часто без вывода

Поэтому CLI по умолчанию использует fallback:

- `upload`:
  - сначала IDE `FILE_SAVE`
  - затем `verify` через raw REPL (`uos.stat`)
  - при несовпадении размера/отсутствии файла -> raw REPL upload
- `download`:
  - сначала IDE helper
  - при провале -> raw REPL fallback
- `debug`:
  - если IDE-вывод пустой -> запуск локального скрипта через raw REPL
- `fs-ls` / `fs-cat` / `fs-rm` / `fs-mkdir` / `fs-stat`:
  - всегда идут через raw REPL (на этой прошивке это надёжнее IDE helper-веток)
  - `fs-mkdir /flash/...` на проверенной старой прошивке может падать с `NotImplementedError: SPIFFS not support` (ограничение FS/прошивки)

## Рекомендуемые команды для старой прошивки

Текстовый upload (авто-fallback + verify):

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py upload \
  --port /dev/ttyUSB0 --enter-ide \
  ./app.py /flash/app.py
```

Бинарный upload:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py upload \
  --port /dev/ttyUSB0 --enter-ide --raw-binary \
  ./blob.bin /flash/blob.bin
```

Текстовый download:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py download \
  --port /dev/ttyUSB0 --enter-ide \
  /flash/boot.py ./boot.py
```

Бинарный download:

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py download \
  --port /dev/ttyUSB0 --enter-ide --raw-binary \
  /flash/blob.bin ./blob.bin
```

FS list/cat/rm/mkdir/stat (raw REPL):

```bash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-ls \
  --port /dev/ttyUSB0 /flash
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-cat \
  --port /dev/ttyUSB0 /flash/boot.py
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-rm \
  --port /dev/ttyUSB0 /flash/tmp.py
python3 tools/maixpy_ide_proto/maixpy_ide_proto.py fs-stat \
  --port /dev/ttyUSB0 /flash/boot.py
```

## Как это работает

- Протокол идёт по UART в `ide=True` режиме (`machine.UART.repl_uart().init(..., ide=True)`).
- Команды формата: `0x30 | cmd | <u32 length little-endian> | payload`.
- Для `USBDBG_FILE_SAVE (0x07)` payload:
  - `32` байта `SHA-256`
  - `NUL`-terminated путь файла
  - выравнивание пути до 4 байт
  - содержимое файла
- Хеш считается по `(path_with_nul_and_padding + file_data)`.

## Ограничения

- `download` не имеет отдельной команды в IDE-протоколе, поэтому IDE-ветка использует helper-скрипт через `SCRIPT_EXEC`.
- На старых прошивках helper-ветка может не работать, тогда используется raw REPL fallback.
- Raw REPL на некоторых старых MaixPy ведёт себя нестабильно на первом запросе после входа в raw mode; в коде есть обходы (warm-up/короткие команды).
- Это "простая отладка": запуск, стоп, чтение `print`/traceback. Полноценного пошагового debugger тут нет.
