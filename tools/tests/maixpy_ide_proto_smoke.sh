#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/../.."

python3 tools/maixpy_ide_proto/maixpy_ide_proto.py selftest
