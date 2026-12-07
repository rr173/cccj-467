#!/usr/bin/env bash
# 一键运行巡演演出用服预约端到端本地例子（自动使用临时数据库与临时端口）。
set -euo pipefail
cd "$(dirname "$0")"
exec python3 examples/tour_walkthrough.py "$@"
