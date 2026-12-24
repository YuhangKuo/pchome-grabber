#!/bin/bash
cd "$(dirname "$0")" || exit 1

if ! command -v python3 >/dev/null 2>&1; then
  echo "找不到 python3，請先到 python.org 安裝 Python 3.10 以上版本。"
  read -r -p "按 Enter 結束"
  exit 1
fi

if [ ! -f ".venv/.installed" ]; then
  echo "第一次啟動，正在建立環境，請稍候……"
  if [ ! -x ".venv/bin/python" ]; then
    python3 -m venv .venv || { echo "建立環境失敗"; read -r -p "按 Enter 結束"; exit 1; }
  fi
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt || { echo "安裝套件失敗，請檢查網路後重試"; read -r -p "按 Enter 結束"; exit 1; }
  .venv/bin/python -m playwright install chromium || { echo "安裝瀏覽器失敗，請檢查網路後重試"; read -r -p "按 Enter 結束"; exit 1; }
  touch .venv/.installed
fi

exec .venv/bin/python menu.py
