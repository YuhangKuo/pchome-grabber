import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from main import (  # noqa: E402
    Config,
    GrabberError,
    TAIPEI,
    extract_order_number,
    extract_total_twd,
    live_confirmation_phrase,
    parse_datetime,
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

    def test_validate_config_rejects_aggressive_polling(self):
        with self.assertRaises(GrabberError):
            validate_config(make_config(poll_interval_ms=100))


if __name__ == "__main__":
    unittest.main()
