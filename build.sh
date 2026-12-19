#!/usr/bin/env bash
# 一键构建脚本：自动准备环境并编译 ESP32-C3 mdot RPC 固件
set -euo pipefail
cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"
exec "$PYTHON" build.py "$@"
