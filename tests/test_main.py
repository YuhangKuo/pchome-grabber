import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import (  # noqa: E402
    Config,
    GrabberError,
    PChomeGrabber,
    TAIPEI,
    extract_order_number,
    extract_total_twd,
    live_confirmation_phrase,
    parse_datetime,
    reload_interval_for,
    should_click_now,
    validate_config,
    validate_payment_choice,
)


def make_config(**overrides):
    values = {
        "product_name": "Pokémon Store 精靈球造型鑰匙收納架",
        "product_id": "DGCQ39-A900KS4LJ",
        "url": "https://24h.pchome.com.tw/prod/DGCQ39-A900KS4LJ",
        "sale_time": parse_datetime("2026-12-25T16:00:00+08:00"),
        "monitor_until": parse_datetime("2026-12-25T16:30:00+08:00"),
    }
    values.update(overrides)
    return Config(**values)


class TestParsing(unittest.TestCase):
    def test_extract_total(self):
        self.assertEqual(extract_total_twd("商品小計 $950 運費 $0 應付金額 NT$950"), 950)
        self.assertEqual(extract_total_twd("總金額：1,025元"), 1025)
        self.assertIsNone(extract_total_twd("精靈球造型鑰匙收納架 $950"))

    def test_extract_order_number(self):
        self.assertEqual(extract_order_number("訂購成功 訂單編號：ABC123456"), "ABC123456")
        self.assertIsNone(extract_order_number("訂購成功"))

    def test_should_click_window(self):
        config = make_config()
        self.assertFalse(should_click_now(config.sale_time - timedelta(minutes=2), config))
        self.assertTrue(should_click_now(config.sale_time - timedelta(seconds=30), config))
        self.assertTrue(should_click_now(config.sale_time + timedelta(minutes=5), config))
        self.assertFalse(should_click_now(config.monitor_until + timedelta(seconds=1), config))
        self.assertTrue(
            should_click_now(datetime(2026, 12, 24, tzinfo=TAIPEI), config, force_now=True)
        )

    def test_validate_config_rejects_wrong_product_url(self):
        with self.assertRaises(GrabberError):
            validate_config(make_config(url="https://24h.pchome.com.tw/prod/OTHER"))

    def test_validate_payment_choice_non_credit_only(self):
        validate_payment_choice("悠遊付", allow_credit_card=False)
        validate_payment_choice("ATM", allow_credit_card=False)
        with self.assertRaises(GrabberError):
            validate_payment_choice("已儲存信用卡一次付清", allow_credit_card=False)
        with self.assertRaises(GrabberError):
            validate_payment_choice(None, allow_credit_card=False)
        validate_payment_choice(None, allow_credit_card=True)

    def test_credit_card_test_requires_credit_phrase(self):
        self.assertEqual(live_confirmation_phrase(make_config()), "LIVE")
        self.assertEqual(
            live_confirmation_phrase(make_config(credit_card_test=True)), "CREDIT"
        )

    def test_reload_interval_fast_window(self):
        config = make_config()
        # 開賣後頭 30 秒加密重新整理（按鈕靠重新整理才打開），之後恢復 10 秒
        self.assertEqual(reload_interval_for(0, config), 3)
        self.assertEqual(reload_interval_for(11, config), 3)
        self.assertEqual(reload_interval_for(30, config), 3)
        self.assertEqual(reload_interval_for(31, config), 10)
        self.assertEqual(reload_interval_for(600, config), 10)

    def test_validate_config_rejects_aggressive_polling(self):
        with self.assertRaises(GrabberError):
            validate_config(make_config(poll_interval_ms=100))


class FakeLocator:
    def __init__(self, page):
        self.page = page

    def inner_text(self, timeout=None):
        return self.page.next_text()

    def count(self):
        return 0


class FakePage:
    """付款頁先骨架屏、之後才載入完成的假頁面。"""

    def __init__(self, texts):
        self.texts = list(texts)
        self.waits = 0

    def locator(self, selector):
        return FakeLocator(self)

    def get_by_role(self, role, name=None, exact=False):
        return FakeLocator(self)

    def get_by_text(self, text, exact=False):
        return FakeLocator(self)

    def next_text(self):
        if len(self.texts) > 1:
            return self.texts.pop(0)
        return self.texts[0]

    def wait_for_timeout(self, ms):
        self.waits += 1


class TestCheckoutWait(unittest.TestCase):
    def test_waits_for_skeleton_payment_page(self):
        import logging

        loaded = "填寫付款資料 付款方式 行動支付 悠遊付 選擇 結帳金額 $950 確認付款"
        page = FakePage(["載入中", "載入中", "載入中", "載入中", loaded])
        grabber = PChomeGrabber(make_config(), logging.getLogger("test"))
        payment, total = grabber.wait_checkout_ready(page)
        self.assertEqual(payment, "悠遊付")
        self.assertEqual(total, 950)
        self.assertGreaterEqual(page.waits, 1)


if __name__ == "__main__":
    unittest.main()
