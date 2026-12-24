# -*- coding: utf-8 -*-
"""中文選單（UTF-8）。START.bat 只負責啟動這支，避免 cmd 解析中文 bat 出錯。"""
import os
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable

COMMANDS = {
    "1": [PY, "main.py", "--config", "rehearsal-coffee.json", "--dry-run", "--now"],
    "2": [PY, "main.py", "--config", "rehearsal-coffee.json", "--dry-run", "--start-in", "60"],
    "3": [PY, "main.py", "--check"],
    "4": [PY, "main.py", "--config", "rehearsal-coffee.json", "--live", "--now"],
    "5": [PY, "main.py", "--config", "rehearsal-coffee-credit.json", "--dry-run", "--now"],
    "6": [PY, "main.py", "--config", "rehearsal-coffee-credit.json", "--live", "--now"],
    "7": [PY, "main.py", "--login"],
    "9": [PY, "main.py", "--live"],
}

MENU = """
========================================
  PChome 搶購程式選單
  商品：精靈球造型鑰匙收納架
  開賣：2026-12-25 16:00
========================================
  1  咖啡流程測試（不下單）
  2  定時演練（待命 1 分鐘，不下單）
  3  目標商品檢查（只看頁面）
  4  送出測試（悠遊付 QR，不掃不扣款）
  5  信用卡流程測試（不送出）
  6  信用卡送出測試（警告：直接扣款）
  7  登入檢查
  8  安裝必要套件（第一次使用）
  9  正式搶購（2026-12-25 16:00）
  0  結束
========================================
"""


def install() -> None:
    subprocess.run([PY, "-m", "pip", "install", "-r", "requirements.txt"], cwd=BASE)
    subprocess.run([PY, "-m", "playwright", "install", "chromium"], cwd=BASE)


def main() -> None:
    while True:
        print(MENU)
        choice = input("請輸入數字後按 Enter：").strip()
        if choice == "0":
            return
        if choice == "8":
            install()
        elif choice in COMMANDS:
            subprocess.run(COMMANDS[choice], cwd=BASE)
        else:
            print("輸入錯誤，請輸入 0 到 9。")
            continue
        input("\n執行結束，按 Enter 回到選單。")


if __name__ == "__main__":
    main()
