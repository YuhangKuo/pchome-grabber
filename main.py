#!/usr/bin/env python3
"""PChome 24h 半自動搶購程式（本機 Playwright 版）。

設計原則：
- 只操作使用者自己已登入的瀏覽器，不保存帳號、密碼、卡號或驗證碼。
- 預設 dry-run：走到結帳確認頁就停，不送出訂單。
- 只有明確加上 --live，且商品、數量、總金額都核對通過，才送出訂單。
- 遇到驗證碼、銀行 OTP、登入失效或排隊頁面時暫停，請使用者手動處理；
  不繞過驗證、不多開帳號、不使用代理或反偵測手法。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

try:
    from playwright.sync_api import (
        BrowserContext,
        Locator,
        Page,
        Playwright,
        TimeoutError as PlaywrightTimeoutError,
        sync_playwright,
    )
except ImportError:  # 讓單元測試在未安裝 Playwright 時仍可 import 純函式
    BrowserContext = Locator = Page = Playwright = Any  # type: ignore
    PlaywrightTimeoutError = TimeoutError  # type: ignore
    sync_playwright = None  # type: ignore


TAIPEI = timezone(timedelta(hours=8), name="Asia/Taipei")
BASE_DIR = Path(__file__).resolve().parent

DEFAULT_TEXTS: dict[str, list[str]] = {
    # 2026-12-23 實查目標商品頁：開賣前按鈕為「尚未開賣」且停用。
    # 2026-12-24 以現貨商品實測：購買區按鈕為「追蹤／加入購物車／立即購買」，
    # 加入後出現「商品已加入購物車！」提示，點頁首購物車會先導向登入頁。
    # 登入後購物車/結帳頁文字仍未實測，保留候選並可在 config 覆寫。
    "buy_now": ["立即購買", "直接購買", "馬上購買", "立刻購買"],
    "add_to_cart": ["加入購物車", "放入購物車", "加到購物車"],
    "checkout": ["立即結帳", "前往結帳", "我要結帳", "確認結帳", "結帳去", "結帳"],
    "submit": ["確認訂購", "送出訂單", "確認送出", "完成訂購", "確認付款", "確定訂購"],
    "sold_out": ["尚未開賣", "即將開賣", "缺貨", "已售完", "售完", "補貨中", "暫無庫存"],
    "manual_action": [
        "驗證碼",
        "我不是機器人",
        "人機驗證",
        "銀行驗證",
        "3D驗證",
        "3D 驗證",
        "動態密碼",
        "一次性密碼",
        "OTP",
        "悠遊付",
    ],
}

PAYMENT_TEXTS: dict[str, list[str]] = {
    # PChome 說明悠遊付限定行動裝置，桌機結帳頁不一定出現；
    # 找不到時依 payment_priority 退到下一順位。
    "悠遊付": ["悠遊付", "悠遊付錢包", "悠遊付-帳戶支付", "悠遊付帳戶支付"],
    "ATM": ["ATM", "ATM轉帳", "虛擬帳號"],
    "貨到付款": ["貨到付款"],
    "已儲存信用卡一次付清": ["信用卡一次付清", "信用卡", "一次付清"],
}


class GrabberError(RuntimeError):
    pass


@dataclass
class Config:
    product_name: str
    product_id: str
    url: str
    sale_time: datetime
    monitor_until: datetime
    quantity: int = 1
    max_total_twd: Optional[int] = None
    payment_priority: list[str] = field(
        default_factory=lambda: ["悠遊付", "ATM", "貨到付款", "已儲存信用卡一次付清"]
    )
    dry_run: bool = True
    allow_credit_card: bool = True
    credit_card_test: bool = False
    headless: bool = False
    poll_interval_ms: int = 700
    early_click_seconds: int = 60
    first_reload_after_seconds: int = 0
    reload_interval_seconds: int = 10
    # 開賣後頭一段時間加密重新整理：2026-12-25 實測按鈕不會自己切換，
    # 靠重新整理才打開，10 秒間隔讓程式晚了 11 秒才點到。
    fast_reload_window_seconds: int = 30
    fast_reload_interval_seconds: int = 3
    # 付款頁在開賣塞車時可能先顯示骨架屏、幾秒後才有金額與付款方式；
    # 2026-12-25 實測程式沒等就報錯關閉，訂單因此沒送出。
    checkout_wait_seconds: int = 30
    max_checkout_attempts: int = 3
    profile_dir: str = ".browser-profile"
    cart_url: str = "https://ecssl.pchome.com.tw/fsrwd/cart"
    texts: dict[str, list[str]] = field(default_factory=dict)

    def text_candidates(self, key: str) -> list[str]:
        custom = self.texts.get(key)
        if custom:
            return list(custom)
        return list(DEFAULT_TEXTS.get(key, []))


def parse_datetime(value: str) -> datetime:
    text = value.strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TAIPEI)
    return parsed.astimezone(TAIPEI)


def load_config(path: Path) -> Config:
    raw = json.loads(path.read_text(encoding="utf-8"))
    required = ["product_name", "product_id", "url", "sale_time", "monitor_until"]
    missing = [key for key in required if not raw.get(key)]
    if missing:
        raise GrabberError(f"config 缺少必要欄位：{', '.join(missing)}")

    config = Config(
        product_name=str(raw["product_name"]),
        product_id=str(raw["product_id"]),
        url=str(raw["url"]),
        sale_time=parse_datetime(str(raw["sale_time"])),
        monitor_until=parse_datetime(str(raw["monitor_until"])),
        quantity=int(raw.get("quantity", 1)),
        max_total_twd=(int(raw["max_total_twd"]) if raw.get("max_total_twd") is not None else None),
        payment_priority=list(raw.get("payment_priority", []))
        or ["悠遊付", "ATM", "貨到付款", "已儲存信用卡一次付清"],
        dry_run=bool(raw.get("dry_run", True)),
        allow_credit_card=bool(raw.get("allow_credit_card", True)),
        credit_card_test=bool(raw.get("credit_card_test", False)),
        headless=bool(raw.get("headless", False)),
        poll_interval_ms=int(raw.get("poll_interval_ms", 700)),
        early_click_seconds=int(raw.get("early_click_seconds", 60)),
        first_reload_after_seconds=int(raw.get("first_reload_after_seconds", 0)),
        reload_interval_seconds=int(raw.get("reload_interval_seconds", 10)),
        fast_reload_window_seconds=int(raw.get("fast_reload_window_seconds", 30)),
        fast_reload_interval_seconds=int(raw.get("fast_reload_interval_seconds", 3)),
        checkout_wait_seconds=int(raw.get("checkout_wait_seconds", 30)),
        max_checkout_attempts=int(raw.get("max_checkout_attempts", 3)),
        profile_dir=str(raw.get("profile_dir", ".browser-profile")),
        cart_url=str(raw.get("cart_url", "https://ecssl.pchome.com.tw/fsrwd/cart")),
        texts=dict(raw.get("texts", {})),
    )
    validate_config(config)
    return config


def validate_config(config: Config) -> None:
    parsed = urlparse(config.url)
    if parsed.scheme != "https" or parsed.hostname != "24h.pchome.com.tw":
        raise GrabberError("url 必須是 https://24h.pchome.com.tw 的商品頁")
    if config.product_id not in config.url:
        raise GrabberError("url 裡找不到 product_id，避免買錯商品已停止")
    if config.quantity < 1 or config.quantity > 5:
        raise GrabberError("quantity 必須介於 1 到 5")
    if config.max_total_twd is not None and config.max_total_twd <= 0:
        raise GrabberError("max_total_twd 必須大於 0")
    if config.monitor_until <= config.sale_time:
        raise GrabberError("monitor_until 必須晚於 sale_time")
    if config.poll_interval_ms < 300:
        raise GrabberError("poll_interval_ms 不可小於 300，避免過度頻繁檢查")
    if config.reload_interval_seconds < 5:
        raise GrabberError("reload_interval_seconds 不可小於 5，避免一直重新整理")
    if config.fast_reload_interval_seconds < 2:
        raise GrabberError("fast_reload_interval_seconds 不可小於 2，避免一直重新整理")
    if not 5 <= config.checkout_wait_seconds <= 120:
        raise GrabberError("checkout_wait_seconds 必須介於 5 到 120")


def parse_amount(value: str) -> Optional[int]:
    cleaned = value.replace(",", "").replace("，", "").strip()
    match = re.search(r"\d+", cleaned)
    if not match:
        return None
    return int(match.group(0))


def extract_total_twd(page_text: str) -> Optional[int]:
    """從結帳頁文字抓應付總額；抓不到就回 None，讓程式停下來人工確認。"""
    labels = [
        "結帳金額",
        "應付金額",
        "訂單總金額",
        "總金額",
        "合計金額",
        "應付總額",
        "訂單金額",
        "合計",
        "總計",
    ]
    normalized = re.sub(r"\s+", " ", page_text)
    for label in labels:
        # 標籤後 40 字內的第一個金額；允許 NT$、$ 或「元」
        pattern = re.escape(label) + r"[^0-9]{0,40}(?:NT\$|\$)?\s*([0-9][0-9,]*)\s*(?:元)?"
        match = re.search(pattern, normalized)
        if match:
            amount = parse_amount(match.group(1))
            if amount is not None and amount > 0:
                return amount
    return None


def extract_order_number(page_text: str) -> Optional[str]:
    patterns = [
        r"訂單編號\s*[:：]?\s*([A-Z0-9][A-Z0-9\-]{5,})",
        r"訂單號碼\s*[:：]?\s*([A-Z0-9][A-Z0-9\-]{5,})",
        r"Order\s*(?:No\.?|Number)\s*[:：]?\s*([A-Z0-9][A-Z0-9\-]{5,})",
    ]
    for pattern in patterns:
        match = re.search(pattern, page_text, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return None


def is_payment_pending(page_text: str) -> bool:
    """悠遊付送出後會顯示 QR Code 供手機掃碼，掃碼前尚未完成付款。"""
    return any(
        word in page_text
        for word in ["QR Code", "QRCode", "掃描", "掃碼", "請使用悠遊付", "開啟悠遊付"]
    )

def validate_payment_choice(payment: Optional[str], allow_credit_card: bool) -> None:
    """非信用卡測試的防呆：付款方式不明或為信用卡時，在送出前停止。"""
    if allow_credit_card:
        return
    if payment is None:
        raise GrabberError("無法確認付款方式，且此測試限定非信用卡，已在送出前停止")
    if "信用卡" in payment:
        raise GrabberError(f"付款方式為{payment}，此測試限定非信用卡，已在送出前停止")

def live_confirmation_phrase(config: Config) -> str:
    return "CREDIT" if config.credit_card_test else "LIVE"

def should_click_now(now: datetime, config: Config, force_now: bool = False) -> bool:
    if force_now:
        return True
    earliest = config.sale_time - timedelta(seconds=config.early_click_seconds)
    return earliest <= now <= config.monitor_until


def reload_interval_for(elapsed_after_sale: float, config: Config) -> int:
    """開賣後頭 fast_reload_window_seconds 秒加密重新整理，之後恢復一般間隔。"""
    if 0 <= elapsed_after_sale <= config.fast_reload_window_seconds:
        return config.fast_reload_interval_seconds
    return config.reload_interval_seconds


def setup_logging() -> logging.Logger:
    log_dir = BASE_DIR / "logs"
    log_dir.mkdir(exist_ok=True)
    stamp = datetime.now(TAIPEI).strftime("%Y%m%d-%H%M%S")
    log_path = log_dir / f"run-{stamp}.log"

    logger = logging.getLogger("pchome_grabber")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter(
        "%(asctime)s.%(msecs)03d %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    logger.info("log 檔案：%s", log_path)
    return logger


def disable_console_quick_edit() -> None:
    """Windows 主控台選取文字會暫停程式輸出與執行（QuickEdit），搶購時必須關閉。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        mode = ctypes.c_ulong()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ENABLE_EXTENDED_FLAGS = 0x0080
            ENABLE_QUICK_EDIT_MODE = 0x0040
            kernel32.SetConsoleMode(
                handle, (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE
            )
    except Exception:
        pass

def beep() -> None:
    print("\a", end="", flush=True)
    try:
        import winsound  # type: ignore

        winsound.Beep(880, 350)
    except Exception:
        pass


class PChomeGrabber:
    def __init__(self, config: Config, logger: logging.Logger, force_now: bool = False):
        self.config = config
        self.logger = logger
        self.force_now = force_now
        self.late_seconds = 0.0
        self.screenshot_dir = BASE_DIR / "screenshots"
        self.screenshot_dir.mkdir(exist_ok=True)

    # ---------- 基本工具 ----------
    def screenshot(self, page: Page, stage: str) -> Path:
        stamp = datetime.now(TAIPEI).strftime("%Y%m%d-%H%M%S-%f")[:-3]
        safe_stage = re.sub(r"[^A-Za-z0-9_-]+", "-", stage)
        path = self.screenshot_dir / f"{stamp}-{safe_stage}.png"
        try:
            page.screenshot(path=str(path), full_page=True)
            self.logger.info("已截圖：%s（目前網址：%s）", path, page.url)
        except Exception as exc:  # 截圖失敗不能蓋掉主要錯誤
            self.logger.warning("截圖失敗：%s", exc)
        return path

    def page_text(self, page: Page) -> str:
        try:
            return page.locator("body").inner_text(timeout=3000)
        except Exception:
            return ""

    def pause_for_manual(self, page: Page, reason: str) -> None:
        beep()
        self.screenshot(page, "manual-action")
        self.logger.warning("需要你手動處理：%s", reason)
        print("\n請在瀏覽器完成上述步驟，處理完回到這個視窗按 Enter 繼續。")
        input()

    def is_actionable(self, locator: Locator) -> bool:
        try:
            if locator.count() == 0:
                return False
            first = locator.first
            if not first.is_visible():
                return False
            if not first.is_enabled():
                return False
            aria_disabled = first.get_attribute("aria-disabled")
            if aria_disabled and aria_disabled.lower() == "true":
                return False
            class_name = (first.get_attribute("class") or "").lower()
            if "disabled" in class_name or "is-disabled" in class_name:
                return False
            return True
        except Exception:
            return False

    def find_text_control(self, page: Page, texts: Iterable[str]) -> Optional[Locator]:
        """依文字找可點的按鈕/連結；優先精確符合，避免點到說明文字。"""
        for text in texts:
            # PChome 購物車按鈕實際文字為「結帳 (2)」，括號內是件數，
            # 因此精確文字之外也接受「文字 (數字)」形式。
            pattern = re.compile(rf"^{re.escape(text)}(\s*\(\d+\))?$")
            candidates = [
                page.get_by_role("button", name=text, exact=True),
                page.get_by_role("link", name=text, exact=True),
                page.get_by_text(text, exact=True),
                page.get_by_role("button", name=pattern),
                page.get_by_role("link", name=pattern),
                page.get_by_text(pattern),
            ]
            for candidate in candidates:
                try:
                    count = min(candidate.count(), 10)
                except Exception:
                    continue
                for index in range(count):
                    item = candidate.nth(index)
                    if self.is_actionable(item):
                        return item
        return None

    def find_any_text(self, page: Page, texts: Iterable[str]) -> Optional[str]:
        body = self.page_text(page)
        for text in texts:
            if text and text in body:
                return text
        return None

    def click_control(self, page: Page, control: Locator, label: str) -> None:
        self.logger.info("點擊：%s", label)
        control.scroll_into_view_if_needed(timeout=3000)
        control.click(timeout=5000)
        page.wait_for_timeout(800)

    # ---------- 登入 / 檢查模式 ----------
    def resolve_profile_dir(self) -> Path:
        # 登入狀態存固定位置（Windows: %LOCALAPPDATA%），更新程式、換資料夾
        # 或 OneDrive 同步都不會弄丟，不必每次重新登入。
        expanded = os.path.expandvars(os.path.expanduser(self.config.profile_dir))
        if "%" in expanded:  # 非 Windows 環境變數不存在時退回程式資料夾
            expanded = ".browser-profile"
        profile_dir = Path(expanded)
        if not profile_dir.is_absolute():
            profile_dir = BASE_DIR / profile_dir
        profile_dir = profile_dir.resolve()
        legacy = (BASE_DIR / ".browser-profile").resolve()
        profile_empty = not profile_dir.exists() or not any(profile_dir.iterdir())
        if profile_dir != legacy and legacy.exists() and profile_empty:
            try:
                shutil.copytree(legacy, profile_dir, dirs_exist_ok=True)
                self.logger.info("已把舊登入狀態搬到固定位置：%s", profile_dir)
            except Exception as exc:
                self.logger.warning("搬移舊登入狀態失敗，將使用新 profile：%s", exc)
        profile_dir.mkdir(parents=True, exist_ok=True)
        return profile_dir

    def open_browser(self, playwright: Playwright) -> BrowserContext:
        profile_dir = self.resolve_profile_dir()
        self.logger.info("瀏覽器登入狀態保存在：%s", profile_dir)
        return playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=self.config.headless,
            locale="zh-TW",
            timezone_id="Asia/Taipei",
            viewport={"width": 1366, "height": 900},
        )

    def goto_product(self, page: Page) -> None:
        self.logger.info("開啟商品頁：%s", self.config.url)
        page.goto(self.config.url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1200)
        self.verify_product_page(page)

    def verify_product_page(self, page: Page) -> None:
        title = page.title()
        body = self.page_text(page)
        self.logger.info("商品頁標題：%s", title)
        if self.config.product_id not in body and self.config.product_id not in page.url:
            self.screenshot(page, "product-mismatch")
            raise GrabberError(
                f"頁面找不到商品編號 {self.config.product_id}，為避免買錯已停止"
            )
        # 商品名稱只作警告：PChome 可能改標題，但編號才是主核對依據。
        core_name = self.config.product_name.replace("Pokémon Store", "").strip()
        if core_name and core_name not in body and core_name not in title:
            self.logger.warning("頁面未出現預期商品名稱，請人工確認：%s", self.config.product_name)

    def login_mode(self, page: Page) -> None:
        # 直接開購物車頁驗證登入狀態：未登入會被導向登入頁，
        # 已登入則停在購物車頁，不必每次重新登入。
        page.goto(self.config.cart_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1500)
        if self.is_login_page(page):
            print("\n目前未登入，請在開啟的瀏覽器裡自己登入 PChome。")
            print("程式不會讀取或保存你的帳號、密碼、卡號。")
            print("登入完成後（會自動回到購物車頁），回到這個視窗按 Enter。")
        else:
            print("\n已是登入狀態，不用重新登入。")
            print("可以順便在購物車頁清空商品，確認配送地址與付款方式。")
            print("完成後回到這個視窗按 Enter。")
        input()
        self.screenshot(page, "after-login")
        self.logger.info("登入狀態保存在固定 profile 位置，下次執行會沿用。")

    def check_mode(self, page: Page) -> None:
        self.goto_product(page)
        body = self.page_text(page)
        self.logger.info("目前網址：%s", page.url)
        for key in ["buy_now", "add_to_cart", "sold_out"]:
            found = self.find_any_text(page, self.config.text_candidates(key))
            self.logger.info("%s 文字檢查：%s", key, found or "未出現")
        buy = self.find_text_control(page, self.config.text_candidates("buy_now"))
        cart = self.find_text_control(page, self.config.text_candidates("add_to_cart"))
        self.logger.info("可點的直接購買按鈕：%s", "有" if buy else "沒有")
        self.logger.info("可點的加入購物車按鈕：%s", "有" if cart else "沒有")
        if "註冊" in body and "登入" in body:
            self.logger.warning("頁首仍看得到登入入口，可能尚未登入；請先跑 --login。")
        self.screenshot(page, "check")
        print("\n檢查完成，沒有點擊購買，也沒有加入購物車。")

    # ---------- 購買流程 ----------
    def wait_until_near_sale(self, page: Page) -> None:
        if self.force_now:
            self.logger.info("--now 模式：不等待開賣時間，立即開始檢查。")
            return
        wait_started = time.time()
        poll_from = self.config.early_click_seconds
        while True:
            now = datetime.now(TAIPEI)
            seconds_left = (self.config.sale_time - now).total_seconds()
            if seconds_left <= poll_from:
                break
            if seconds_left > 300:
                self.logger.info(
                    "距離開賣還有 %.0f 分鐘，待命中（開賣：%s）",
                    seconds_left / 60,
                    self.config.sale_time.strftime("%Y-%m-%d %H:%M:%S"),
                )
                time.sleep(min(60, seconds_left - poll_from))
            else:
                self.logger.info(
                    "現在 %s｜開賣 %s｜還剩 %.0f 秒",
                    now.strftime("%H:%M:%S"),
                    self.config.sale_time.strftime("%H:%M:%S"),
                    seconds_left,
                )
                interval = 1 if seconds_left <= 15 else 5
                time.sleep(min(interval, max(0.2, seconds_left - poll_from)))
        late = (datetime.now(TAIPEI) - self.config.sale_time).total_seconds()
        self.late_seconds = late
        if late > 10:
            self.logger.warning(
                "警告：已超過開賣時間 %.0f 秒才觸發，可能曾休眠或視窗被暫停。", late
            )
            beep()
        # 若待命很久，進開賣前一分鐘先重新整理一次，避免頁面或登入狀態過期。
        if time.time() - wait_started > 120:
            self.logger.info("開賣前重新整理商品頁，確認登入與按鈕狀態。")
            try:
                page.reload(wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(900)
                self.verify_product_page(page)
            except Exception as exc:
                self.logger.warning("開賣前重新整理失敗，繼續用目前頁面檢查：%s", exc)

    def set_quantity_if_needed(self, page: Page) -> None:
        if self.config.quantity == 1:
            return
        selectors = [
            "input[type='number']",
            "input[name*='qty' i]",
            "input[id*='qty' i]",
            "select[name*='qty' i]",
        ]
        for selector in selectors:
            locator = page.locator(selector)
            try:
                for index in range(min(locator.count(), 5)):
                    item = locator.nth(index)
                    if item.is_visible() and item.is_enabled():
                        tag = item.evaluate("el => el.tagName.toLowerCase()")
                        if tag == "select":
                            item.select_option(str(self.config.quantity))
                        else:
                            item.fill(str(self.config.quantity))
                        self.logger.info("已設定數量：%s", self.config.quantity)
                        page.wait_for_timeout(500)
                        return
            except Exception:
                continue
        raise GrabberError("找不到可設定的數量欄位，為避免數量錯誤已停止")

    def click_buy_button(self, page: Page) -> str:
        """回傳 buy_now 或 add_to_cart；找不到可點按鈕回傳空字串。"""
        buy_now = self.find_text_control(page, self.config.text_candidates("buy_now"))
        if buy_now is not None:
            self.set_quantity_if_needed(page)
            self.click_control(page, buy_now, "直接購買")
            return "buy_now"

        add_to_cart = self.find_text_control(page, self.config.text_candidates("add_to_cart"))
        if add_to_cart is not None:
            self.set_quantity_if_needed(page)
            self.click_control(page, add_to_cart, "加入購物車")
            return "add_to_cart"
        return ""

    def is_login_page(self, page: Page) -> bool:
        if "ecvip.pchome.com.tw/login" in page.url:
            return True
        body = self.page_text(page)
        return "歡迎登入" in body and "請輸入手機號碼" in body

    def handle_login_if_needed(self, page: Page) -> bool:
        if not self.is_login_page(page):
            return False
        self.pause_for_manual(page, "頁面要求登入，請完成登入（登入後通常會自動回到購物車）")
        page.wait_for_timeout(2000)
        return True

    def guard_cart_item_count(self, page: Page) -> None:
        """購物車若混有其他商品，暫停讓使用者移除，避免一起買下去。

        2026-12-24 演練實測：購物車已有另一件商品，結帳按鈕顯示「結帳 (2)」，
        結帳金額因此超過演練上限。正式搶購前雖要求清空購物車，仍加此防呆。
        """
        body = self.page_text(page)
        match = re.search(r"結帳\s*\((\d+)\)", body)
        if not match:
            return
        count = int(match.group(1))
        if count > self.config.quantity:
            self.screenshot(page, "cart-extra-items")
            self.pause_for_manual(
                page,
                f"購物車有 {count} 件商品，超過預計購買數量 {self.config.quantity}，"
                "請在瀏覽器移除或取消勾選其他商品，只留下目標商品",
            )
            page.wait_for_timeout(1000)

    def go_to_checkout(self, page: Page) -> None:
        # 實測加入購物車後只出現提示框、頁面不跳轉；點頁首購物車會先進登入頁，
        # 登入後導向 cart_url。因此找不到結帳按鈕時，直接前往購物車網址。
        went_to_cart = False
        for attempt in range(16):
            if self.handle_login_if_needed(page):
                continue
            checkout = self.find_text_control(page, self.config.text_candidates("checkout"))
            if checkout is not None:
                self.verify_cart_product(page)
                self.guard_cart_item_count(page)
                checkout = self.find_text_control(page, self.config.text_candidates("checkout"))
                if checkout is None:
                    continue
                self.click_control(page, checkout, "前往結帳")
                page.wait_for_timeout(1500)
                if self.handle_login_if_needed(page):
                    continue
                return
            body = self.page_text(page)
            if any(word in body for word in ["訂單確認", "確認訂單", "付款方式", "收件人"]):
                self.logger.info("看起來已在結帳頁，不再尋找結帳按鈕。")
                return
            if not went_to_cart and attempt >= 2:
                went_to_cart = True
                self.logger.info("前往購物車頁：%s", self.config.cart_url)
                try:
                    page.goto(self.config.cart_url, wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(1500)
                except Exception as exc:
                    self.logger.warning("前往購物車頁失敗：%s", exc)
                continue
            page.wait_for_timeout(700)
        self.screenshot(page, "checkout-button-not-found")
        raise GrabberError("加入購物車後找不到結帳按鈕，請看截圖確認 PChome 畫面文字")

    def verify_cart_product(self, page: Page) -> None:
        # 商品核對在購物車頁做：付款頁（填寫付款資料）不顯示商品名稱，
        # 2026-12-24 演練在此誤判 mismatch。
        body = self.page_text(page)
        core_name = self.config.product_name.replace("Pokémon Store", "").strip()
        if self.config.product_id in body or (core_name and core_name in body):
            return
        self.screenshot(page, "cart-product-mismatch")
        raise GrabberError("購物車頁找不到預期商品，為避免買錯已停止")

    def select_payment(self, page: Page, warn: bool = True) -> Optional[str]:
        body = self.page_text(page)
        # 悠遊付已預設時，付款頁會顯示「行動支付」已選取且框內為悠遊付；
        # 點它會打開「選擇行動支付」彈窗（悠遊付在清單下方需捲動），
        # 因此已顯示悠遊付就不重選。
        if self.config.payment_priority[:1] == ["悠遊付"] and "行動支付" in body and "悠遊付" in body:
            if "選擇行動支付" in body:
                page.keyboard.press("Escape")
                page.wait_for_timeout(500)
            self.logger.info("付款方式已預設為悠遊付，不重新點選。")
            return "悠遊付"
        for priority in self.config.payment_priority:
            texts = PAYMENT_TEXTS.get(priority, [priority])
            control = self.find_text_control(page, texts)
            if control is not None:
                try:
                    self.click_control(page, control, f"付款方式：{priority}")
                    return priority
                except Exception as exc:
                    self.logger.warning("點選付款方式 %s 失敗：%s", priority, exc)
        if warn:
            self.logger.warning("找不到可點的指定付款方式，可能已預選，或結帳頁文字不同。")
        return None

    def wait_checkout_ready(self, page: Page) -> tuple[Optional[str], Optional[int]]:
        """等付款頁真正載入：總金額出現，且付款方式已選或頁面已顯示付款區塊。

        開賣塞車時付款頁會先是骨架屏（2026-12-25 實測），固定等 1.5 秒
        就檢查會抓不到金額而誤判失敗，因此每秒重試到 checkout_wait_seconds。
        """
        deadline = time.time() + self.config.checkout_wait_seconds
        payment: Optional[str] = None
        total: Optional[int] = None
        waited = False
        while True:
            if payment is None:
                payment = self.select_payment(page, warn=False)
            body = self.page_text(page)
            total = extract_total_twd(body)
            loaded = any(
                word in body for word in ["付款方式", "確認付款", "填寫付款資料"]
            )
            if total is not None and (payment is not None or loaded):
                if waited:
                    self.logger.info("付款頁已載入，繼續結帳。")
                return payment, total
            if time.time() >= deadline:
                return payment, total
            if not waited:
                waited = True
                self.logger.info(
                    "付款頁尚未載入完成，等待中（最多 %s 秒）……",
                    self.config.checkout_wait_seconds,
                )
            page.wait_for_timeout(1000)

    def verify_checkout(self, page: Page) -> int:
        # 商品已在商品頁與購物車頁核對；付款頁不顯示商品名稱，只核對總額。
        body = self.page_text(page)
        total = extract_total_twd(body)
        if total is None:
            self.screenshot(page, "checkout-total-unknown")
            raise GrabberError("結帳頁抓不到應付總金額，已停止，請人工核對截圖")
        if self.config.max_total_twd is None:
            self.logger.info("結帳頁應付總金額：NT$%s（未設定上限）", f"{total:,}")
            return total
        self.logger.info("結帳頁應付總金額：NT$%s（上限 NT$%s）", f"{total:,}", f"{self.config.max_total_twd:,}")
        if total > self.config.max_total_twd:
            self.screenshot(page, "checkout-over-budget")
            raise GrabberError(f"總金額 NT${total:,} 超過上限 NT${self.config.max_total_twd:,}，已停止")
        return total

    def handle_manual_challenge_if_needed(self, page: Page) -> None:
        body = self.page_text(page)
        found = [text for text in self.config.text_candidates("manual_action") if text in body]
        # 一般頁面說明也可能提到驗證碼；只有同時出現輸入/驗證語境才暫停。
        strong = any(
            word in body
            for word in [
                "請輸入驗證碼",
                "完成驗證",
                "銀行驗證",
                "動態密碼",
                "一次性密碼",
                "請開啟悠遊付",
                "悠遊付付款確認",
                "使用悠遊付APP",
                "使用悠遊付 App",
            ]
        )
        if found and strong:
            self.pause_for_manual(page, f"偵測到需要人工驗證：{', '.join(found)}")

    def submit_order(self, page: Page) -> Optional[str]:
        self.handle_manual_challenge_if_needed(page)
        submit = self.find_text_control(page, self.config.text_candidates("submit"))
        if submit is None:
            self.screenshot(page, "submit-button-not-found")
            raise GrabberError("找不到送出訂單按鈕，已停止；請看截圖確認按鈕文字")
        self.click_control(page, submit, "送出訂單")

        # 送出後絕不自動重按，避免重複下單。只等待結果並截圖。
        # 悠遊付會顯示 QR Code 供手機掃碼，掃碼前不能關閉瀏覽器，
        # 因此付款待確認期間持續等待，最長 5 分鐘。
        deadline = time.time() + 300
        qr_notified = False
        while time.time() < deadline:
            page.wait_for_timeout(1000)
            body = self.page_text(page)
            if is_payment_pending(body):
                if not qr_notified:
                    qr_notified = True
                    beep()
                    self.screenshot(page, "payment-qr")
                    self.logger.info("已顯示付款 QR Code，請用手機悠遊付掃碼；程式會保持瀏覽器開啟等待付款完成。")
                continue
            order_number = extract_order_number(body)
            if order_number:
                self.screenshot(page, "order-success")
                self.logger.info("訂單成立，訂單編號：%s", order_number)
                return order_number
            if any(word in body for word in ["訂購成功", "下單成功", "訂單成立", "感謝您的訂購"]):
                self.screenshot(page, "order-success-no-number")
                self.logger.info("畫面顯示訂購成功，但未擷取到訂單編號，請看截圖。")
                return None
            self.handle_manual_challenge_if_needed(page)
        self.screenshot(page, "order-result-unknown")
        raise GrabberError(
            "已點擊送出，但 5 分鐘內無法確認結果。不要重跑程式，請先到 PChome 訂單查詢確認是否已成立"
        )

    def checkout_once(self, page: Page, clicked: str) -> Optional[str]:
        if clicked == "add_to_cart":
            self.go_to_checkout(page)
        else:
            page.wait_for_timeout(1500)
            self.handle_login_if_needed(page)
            # 立即購買可能先進購物車確認頁，仍需要再點結帳。
            body = self.page_text(page)
            if not any(word in body for word in ["付款方式", "收件人", "訂單確認"]):
                self.go_to_checkout(page)

        self.handle_login_if_needed(page)
        self.handle_manual_challenge_if_needed(page)
        payment, total = self.wait_checkout_ready(page)
        if total is None:
            # 等滿仍抓不到金額：不要關瀏覽器，停在原頁讓使用者手動完成，
            # 商品可能已在購物車，關掉就等於放棄（2026-12-25 實測教訓）。
            self.screenshot(page, "checkout-total-unknown")
            self.pause_for_manual(
                page,
                f"付款頁等了 {self.config.checkout_wait_seconds} 秒仍抓不到應付總金額，"
                "請直接在瀏覽器手動完成結帳；若已手動送出，處理完按 Enter，程式不會重複下單",
            )
            # 使用者可能已手動送出訂單，頁面已離開付款頁；此時不再自動送出。
            body = self.page_text(page)
            order_number = extract_order_number(body)
            if order_number:
                self.logger.info("偵測到訂單編號，視為已手動完成，不再自動送出。")
                return order_number
            if "確認付款" not in body:
                self.logger.info("頁面已離開付款頁，視為已手動處理，不再自動送出。")
                return None
            payment, total = self.wait_checkout_ready(page)
            if total is None:
                raise GrabberError("結帳頁抓不到應付總金額，已停止，請人工核對畫面")
        if payment:
            self.logger.info("已選擇付款方式：%s", payment)
        else:
            self.logger.warning("找不到可點的指定付款方式，可能已預選，或結帳頁文字不同。")
        try:
            validate_payment_choice(payment, self.config.allow_credit_card)
        except GrabberError:
            self.screenshot(page, "payment-not-allowed")
            raise
        total = self.verify_checkout(page)

        if self.config.dry_run:
            self.screenshot(page, "dry-run-checkout")
            beep()
            print(f"\nDRY-RUN 完成：已到結帳頁，總金額 NT${total:,}，沒有送出訂單。")
            if self.late_seconds > 10:
                print(f"測試結果：未通過（觸發晚了 {self.late_seconds:.0f} 秒，可能曾休眠或視窗被暫停）")
            else:
                print("測試結果：通過（準時觸發並走完結帳流程）")
            print("請人工確認商品、數量、地址與付款方式都正確。")
            return None

        self.logger.warning("LIVE 模式：即將送出訂單，總金額 NT$%s", f"{total:,}")
        return self.submit_order(page)


    def preflight_check(self, page: Page) -> None:
        """正式模式開跑前檢查：登入有效、購物車為空。異常時暫停讓用戶處理。"""
        if self.config.dry_run:
            return
        self.logger.info("開跑前檢查：登入狀態與購物車……")
        cart_page = page.context.new_page()
        try:
            for attempt in range(2):
                cart_page.goto(self.config.cart_url, wait_until="domcontentloaded", timeout=30000)
                cart_page.wait_for_timeout(1500)
                if self.is_login_page(cart_page):
                    beep()
                    print("\n開跑前檢查未通過：尚未登入。請在瀏覽器登入後按 Enter 重新檢查。")
                    input()
                    continue
                body = self.page_text(cart_page)
                match = re.search(r"結帳\s*\((\d+)\)", body)
                count = int(match.group(1)) if match else 0
                if count > 0:
                    beep()
                    print(f"\n開跑前檢查未通過：購物車已有 {count} 件商品。請清空後按 Enter 重新檢查。")
                    input()
                    continue
                self.logger.info("開跑前檢查通過：已登入、購物車為空。")
                return
            raise GrabberError("開跑前檢查未通過，已停止；請處理後重新啟動")
        finally:
            cart_page.close()

    def run_purchase(self, page: Page) -> Optional[str]:
        self.preflight_check(page)
        self.goto_product(page)
        self.wait_until_near_sale(page)

        attempts = 0
        last_reload = 0.0
        reload_count = 0
        while datetime.now(TAIPEI) <= self.config.monitor_until or self.force_now:
            now = datetime.now(TAIPEI)
            if not should_click_now(now, self.config, self.force_now):
                wait_ms = max(100, int((self.config.sale_time - timedelta(seconds=self.config.early_click_seconds) - now).total_seconds() * 1000))
                page.wait_for_timeout(min(wait_ms, 1000))
                continue

            clicked = self.click_buy_button(page)
            if clicked:
                attempts += 1
                self.logger.info("第 %s 次嘗試結帳（方式：%s）", attempts, clicked)
                try:
                    return self.checkout_once(page, clicked)
                except GrabberError:
                    raise
                except Exception as exc:
                    self.screenshot(page, "checkout-error")
                    if attempts >= self.config.max_checkout_attempts:
                        raise GrabberError(f"結帳流程失敗且已達嘗試上限：{exc}") from exc
                    self.logger.warning("結帳流程出錯，回到商品頁重試：%s", exc)
                    self.goto_product(page)
                    continue

            sold_out = self.find_any_text(page, self.config.text_candidates("sold_out"))
            elapsed_after_sale = (now - self.config.sale_time).total_seconds()
            should_reload = False
            if self.force_now:
                should_reload = time.time() - last_reload >= self.config.reload_interval_seconds
            elif elapsed_after_sale >= self.config.first_reload_after_seconds and reload_count == 0:
                should_reload = True
            elif elapsed_after_sale > 0 and time.time() - last_reload >= reload_interval_for(
                elapsed_after_sale, self.config
            ):
                should_reload = True

            if should_reload:
                reload_count += 1
                last_reload = time.time()
                self.logger.info(
                    "尚不可購買（畫面文字：%s），重新整理第 %s 次",
                    sold_out or "未偵測到缺貨文字",
                    reload_count,
                )
                try:
                    page.reload(wait_until="domcontentloaded", timeout=30000)
                    page.wait_for_timeout(900)
                    self.verify_product_page(page)
                except Exception as exc:
                    self.logger.warning("重新整理失敗，稍後再試：%s", exc)
                    page.wait_for_timeout(2000)
            else:
                page.wait_for_timeout(self.config.poll_interval_ms)

            if self.force_now and attempts == 0 and reload_count >= 6:
                raise GrabberError("--now 檢查期間仍不可購買，已停止；正式開賣請不要加 --now")

        self.screenshot(page, "monitor-timeout")
        raise GrabberError(
            f"監控到 {self.config.monitor_until.strftime('%H:%M:%S')} 仍未成功購買"
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="PChome 24h 半自動搶購程式")
    parser.add_argument("--config", default=str(BASE_DIR / "config.json"), help="設定檔路徑")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--login", action="store_true", help="開啟瀏覽器讓你手動登入並保存狀態")
    mode.add_argument("--check", action="store_true", help="只檢查商品頁按鈕，不購買")
    mode.add_argument("--dry-run", action="store_true", help="走到結帳頁就停，不送出訂單")
    mode.add_argument("--live", action="store_true", help="正式模式：核對通過後送出訂單")
    parser.add_argument("--now", action="store_true", help="不等待開賣時間，立即檢查（演練/補貨時用）")
    parser.add_argument(
        "--start-in",
        type=int,
        default=None,
        metavar="秒",
        help="定時演練：把開賣時間改為現在加 N 秒（僅限 dry-run，測試待命與準時點擊）",
    )
    parser.add_argument("--headless", action="store_true", help="無畫面模式（只建議 --check/測試，正式搶購不要用）")
    return parser


def confirm_live(config: Config) -> None:
    print("\n你即將使用 LIVE 正式模式。")
    print(f"商品：{config.product_name}（{config.product_id}）")
    print(f"數量：{config.quantity}，含運費總額上限：{f'NT${config.max_total_twd:,}' if config.max_total_twd is not None else '無上限'}")
    print(f"開賣：{config.sale_time.strftime('%Y-%m-%d %H:%M:%S')}，監控到：{config.monitor_until.strftime('%H:%M:%S')}")
    if config.credit_card_test:
        print("\n⚠️ 警告：這是信用卡付款測試，不是演練！")
        print("⚠️ 送出後會直接以已儲存信用卡扣款，沒有 QR Code 掃碼攔截。")
        print("⚠️ 可能跳銀行 OTP/3D 驗證；訂單成立後取消或退款不保證成功。")
        print("⚠️ 請確認商品、數量、金額與卡片都正確，再繼續。")
        answer = input("確認無誤請輸入 CREDIT 後按 Enter（直接按 Enter 取消）：").strip()
        if answer != "CREDIT":
            raise GrabberError("未輸入 CREDIT，已取消正式模式")
    else:
        input("確認無誤按 Enter 開始（取消請按 Ctrl + C）：")


def main(argv: Optional[list[str]] = None) -> int:
    disable_console_quick_edit()
    args = build_parser().parse_args(argv)
    logger = setup_logging()
    try:
        config = load_config(Path(args.config))
        if args.dry_run:
            config.dry_run = True
        if args.headless:
            config.headless = True
        if args.live:
            config.dry_run = False
            confirm_live(config)
        if args.start_in is not None:
            if not config.dry_run:
                raise GrabberError("--start-in 僅限 dry-run 定時演練，正式模式不可改開賣時間")
            if args.start_in < 10:
                raise GrabberError("--start-in 至少 10 秒")
            config.sale_time = datetime.now(TAIPEI) + timedelta(seconds=args.start_in)
            config.monitor_until = config.sale_time + timedelta(minutes=10)
            logger.info("定時演練：模擬開賣時間 %s", config.sale_time.strftime("%H:%M:%S"))

        if sync_playwright is None:
            raise GrabberError(
                "尚未安裝 Playwright。請先執行：pip install -r requirements.txt，"
                "然後執行：python -m playwright install chromium"
            )

        grabber = PChomeGrabber(config, logger, force_now=args.now)
        logger.info(
            "模式：%s，商品：%s，數量：%s，上限：%s",
            "login" if args.login else "check" if args.check else "dry-run" if config.dry_run else "LIVE",
            config.product_name,
            config.quantity,
            f"NT${config.max_total_twd:,}" if config.max_total_twd is not None else "無上限",
        )
        with sync_playwright() as playwright:
            context = grabber.open_browser(playwright)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                if args.login:
                    grabber.login_mode(page)
                elif args.check:
                    grabber.check_mode(page)
                else:
                    try:
                        order_number = grabber.run_purchase(page)
                    except GrabberError as exc:
                        # 失敗時不要立刻關瀏覽器：商品可能已在購物車，
                        # 停在原頁讓使用者接手手動結帳（2026-12-25 實測教訓）。
                        beep()
                        print(f"\n程式停止：{exc}")
                        print("瀏覽器保持開啟，請先在瀏覽器確認購物車／訂單狀態，必要時手動完成結帳。")
                        input("處理完按 Enter 關閉瀏覽器。")
                        raise
                    if order_number:
                        print(f"\n完成，訂單編號：{order_number}")
                    elif not config.dry_run:
                        print("\n流程結束，請依截圖與 PChome 訂單查詢確認結果。")
                    if not config.dry_run:
                        print("若付款方式是 ATM，請立刻完成付款，不要拖到期限。")
                    input("\n按 Enter 關閉瀏覽器。")
            finally:
                context.close()
        return 0
    except KeyboardInterrupt:
        logger.warning("使用者中斷程式。")
        return 130
    except Exception as exc:
        logger.error("失敗：%s", exc)
        print(f"\n失敗：{exc}")
        print("請查看 logs 資料夾的 log 與 screenshots 資料夾的截圖。")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
