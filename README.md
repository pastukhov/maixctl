# maixctl

CLI for MaixPy v1 / K210 boards over UART.

Features:
- MaixPy IDE binary protocol (`ide=True`) support for ping/upload/run/tail
- raw REPL fallbacks for older firmware (upload/download/debug)
- file operations over raw REPL (`fs-ls`, `fs-cat`, `fs-rm`, `fs-stat`, `fs-mkdir`)

## Quick Start

Install from GitHub:

```bash
pip install 'git+https://github.com/pastukhov/maixctl.git'
# or
pip install 'git+ssh://git@github.com/pastukhov/maixctl.git'
```

Local development install:

```bash
pip install -e .
maixctl ping --port /dev/ttyUSB0 --enter-ide
```

Detailed usage and compatibility notes (including old M5StickV firmware quirks):
- `tools/maixpy_ide_proto/README.md`
