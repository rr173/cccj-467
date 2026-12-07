#!/usr/bin/env bash
# 一键运行承运运费分摊/账单/收款/原路退款端到端本地例子（自动使用临时数据库与临时端口）。
set -euo pipefail
cd "$(dirname "$0")"
exec python3 examples/finance_walkthrough.py "$@"
