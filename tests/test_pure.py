import unittest

from app.emojis import category_icon_for_button
from app.handlers.user import format_item_card_text
from app.keyboards import build_catalog_kb, build_item_card_kb, build_my_items_kb
from app.product_types import (
    allows_quantity,
    demo_payload,
    is_digital,
    is_stock_based,
    mode_of,
    split_stock_text,
    type_noun,
)
from app.services.delivery import build_delivery_keyboard, build_waiting_text

BASE_SETTINGS = {
    "use_custom_emoji": "0",
    "rub_per_usd": "95",
    "stars_per_usd": "77",
    "max_tx_rub": "10000",
}


class ProductTypesTests(unittest.TestCase):
    def test_mode_of_fallbacks(self) -> None:
        self.assertEqual(mode_of({"is_paid": True, "stock_mode": "unknown"}), "keys")
        self.assertEqual(mode_of({"is_paid": False, "stock_mode": "unknown"}), "unlimited")
        self.assertEqual(mode_of({"is_paid": True, "stock_mode": ""}), "keys")
        self.assertEqual(mode_of({"is_paid": True, "stock_mode": "links"}), "links")
        self.assertEqual(mode_of({"is_paid": True, "stock_mode": "digital"}), "digital")
        self.assertEqual(mode_of({"is_paid": True, "stock_mode": "accounts"}), "accounts")

    def test_is_stock_based_and_digital(self) -> None:
        self.assertTrue(is_stock_based({"is_paid": True, "stock_mode": "keys"}))
        self.assertTrue(is_stock_based({"is_paid": True, "stock_mode": "accounts"}))
        self.assertTrue(is_stock_based({"is_paid": True, "stock_mode": "links"}))
        self.assertFalse(is_stock_based({"is_paid": True, "stock_mode": "digital"}))
        self.assertFalse(is_stock_based({"is_paid": False, "stock_mode": "unlimited"}))
        self.assertTrue(is_digital({"is_paid": True, "stock_mode": "digital"}))
        self.assertFalse(allows_quantity({"is_paid": True, "stock_mode": "digital"}))
        self.assertTrue(allows_quantity({"is_paid": True, "stock_mode": "links"}))

    def test_split_stock_text(self) -> None:
        self.assertEqual(
            split_stock_text("\n  CODE-1 \n\n  CODE-2  \n"),
            ["CODE-1", "CODE-2"],
        )
        multiline = "line1\nline2\n---\n\nblock2_a\nblock2_b\n---\n   \n---\nblock3"
        self.assertEqual(
            split_stock_text(multiline),
            ["line1\nline2", "block2_a\nblock2_b", "block3"],
        )
        self.assertEqual(split_stock_text("   \n\n  "), [])

    def test_type_noun_and_demo_payload(self) -> None:
        self.assertEqual(type_noun("keys", 1), "код")
        self.assertEqual(type_noun("keys", 2), "кода")
        self.assertEqual(type_noun("keys", 5), "кодов")
        self.assertEqual(type_noun("links", 1), "ссылка")
        self.assertEqual(type_noun("links", 3), "ссылки")
        self.assertEqual(type_noun("links", 10), "ссылок")
        self.assertEqual(type_noun("accounts", 1), "аккаунт")
        self.assertEqual(type_noun("digital", 2), "шт.")
        self.assertIsNotNone(demo_payload("keys"))
        self.assertIsNotNone(demo_payload("accounts"))
        self.assertIsNotNone(demo_payload("links"))
        self.assertIsNone(demo_payload("digital"))
        self.assertIsNone(demo_payload("unlimited"))


class EmojiAndKeyboardTests(unittest.TestCase):
    def test_category_icon_for_button(self) -> None:
        cat_num = {"title": "ChatGPT", "section": "shop", "icon": "5796314805564346672"}
        self.assertEqual(
            category_icon_for_button(cat_num, use_ce=True),
            ("5796314805564346672", "📁"),
        )
        self.assertEqual(
            category_icon_for_button(cat_num, use_ce=False),
            (None, "📁"),
        )
        cat_std = {"title": "ChatGPT", "section": "shop", "icon": "🤖"}
        self.assertEqual(category_icon_for_button(cat_std, use_ce=True), (None, "🤖"))

        cat_empty_shop = {"title": "Other", "section": "shop", "icon": ""}
        cid, fb = category_icon_for_button(cat_empty_shop, use_ce=True)
        self.assertIsNotNone(cid)
        self.assertEqual(fb, "🛍")
        self.assertEqual(
            category_icon_for_button(cat_empty_shop, use_ce=False),
            (None, "🛍"),
        )

        cat_empty_guides = {"title": "Guides", "section": "guides", "icon": ""}
        self.assertEqual(
            category_icon_for_button(cat_empty_guides, use_ce=False),
            (None, "📁"),
        )

    def test_build_item_card_kb_keys_zero_stock(self) -> None:
        item = {
            "id": 7,
            "title": "ChatGPT Plus CDK",
            "is_paid": True,
            "stock_mode": "keys",
            "stock_count": 0,
            "price_usd_cents": 300,
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": 0,
            "bulk_discounts_json": "[]",
        }
        kb = build_item_card_kb(item, False, BASE_SETTINGS, "nav:shop")
        callbacks = [
            btn.callback_data
            for row in kb.inline_keyboard
            for btn in row
            if btn.callback_data
        ]
        self.assertIn("checkout:7:1", callbacks)
        self.assertIn("checkout:7:2", callbacks)
        self.assertIn("checkout_custom:7", callbacks)

    def test_build_item_card_kb_digital(self) -> None:
        item = {
            "id": 9,
            "title": "Prompt Pack",
            "is_paid": True,
            "stock_mode": "digital",
            "stock_count": 0,
            "price_usd_cents": 300,
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": 0,
            "bulk_discounts_json": "[]",
        }
        kb_buy = build_item_card_kb(item, False, BASE_SETTINGS, "nav:shop")
        cb_buy = [
            btn.callback_data
            for row in kb_buy.inline_keyboard
            for btn in row
            if btn.callback_data
        ]
        self.assertIn("checkout:9:1", cb_buy)
        self.assertNotIn("checkout:9:2", cb_buy)
        self.assertNotIn("checkout_custom:9", cb_buy)

        kb_owned = build_item_card_kb(item, True, BASE_SETTINGS, "nav:shop")
        cb_owned = [
            btn.callback_data
            for row in kb_owned.inline_keyboard
            for btn in row
            if btn.callback_data
        ]
        self.assertIn("item:open:9", cb_owned)
        self.assertNotIn("checkout:9:1", cb_owned)

    def test_catalog_kb_no_category_counter_and_search(self) -> None:
        cats = [{"id": 1, "title": "ChatGPT", "section": "shop", "icon": "🤖", "active_count": 5}]
        kb = build_catalog_kb("shop", cats, [], BASE_SETTINGS, in_category=False, show_search=True)
        texts = [btn.text for row in kb.inline_keyboard for btn in row]
        self.assertIn("🤖 ChatGPT", texts)
        self.assertNotIn("🤖 ChatGPT (5)", texts)
        self.assertIn("🔎 Поиск", texts)

    def test_my_items_kb_neutral_waiting_and_digital(self) -> None:
        kb = build_my_items_kb(
            items=[{"id": 10, "title": "PDF Pack", "is_paid": True, "stock_mode": "digital"}],
            orders=[],
            use_ce=False,
            waiting_orders=[{"id": 1, "order_code": "AB12", "item_title": "GPT", "stock_mode": "keys"}],
        )
        texts = [btn.text for row in kb.inline_keyboard for btn in row]
        joined = " | ".join(texts).lower()
        self.assertIn("в обработке", joined)
        self.assertNotIn("ожидает код", joined)
        self.assertIn("pdf pack", joined)


class CardAndDeliveryTextTests(unittest.TestCase):
    def test_format_item_card_text_zero_vs_positive_stock(self) -> None:
        base_item = {
            "id": 1,
            "title": "ChatGPT Plus",
            "description": "Подписка на 1 месяц",
            "is_paid": True,
            "stock_mode": "keys",
            "price_usd_cents": 300,
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": 0,
            "bulk_discounts_json": "[]",
            "instruction_text": "",
            "activation_url": "",
            "guide_url": "",
            "icon_emoji_id": "",
        }
        txt_zero = format_item_card_text(
            {**base_item, "stock_count": 0}, BASE_SETTINGS, has_access=False
        ).lower()
        self.assertNotIn("наличи", txt_zero)
        self.assertNotIn("пополн", txt_zero)
        self.assertNotIn("нет", txt_zero)
        self.assertNotIn("neurostore.work.gd", txt_zero)

        txt_five = format_item_card_text(
            {**base_item, "stock_count": 5}, BASE_SETTINGS, has_access=False
        )
        self.assertIn("5 шт.", txt_five)

    def test_waiting_text_is_neutral(self) -> None:
        item = {"id": 2, "title": "Claude Pro", "stock_mode": "accounts", "is_paid": True}
        txt = build_waiting_text(
            item, order_code="XY99", quantity=1, payment_kind="stars", use_ce=False
        ).lower()
        self.assertNotIn("пополн", txt)
        self.assertNotIn("склад", txt)
        self.assertIn("обрабатывается", txt)

    def test_delivery_keyboard_per_item_links(self) -> None:
        link_item = {
            "id": 3,
            "title": "Invite",
            "is_paid": True,
            "stock_mode": "links",
            "activation_url": "",
            "guide_url": "",
        }
        kb = build_delivery_keyboard(
            link_item,
            copy_payload="https://example.com/inv/123",
            is_code_delivery=True,
            use_ce=False,
            delivered_keys=["https://example.com/inv/123"],
        )
        urls = [btn.url for row in kb.inline_keyboard for btn in row if btn.url]
        self.assertIn("https://example.com/inv/123", urls)
        self.assertNotIn("https://neurostore.work.gd/", urls)
        self.assertNotIn("https://2fa.fun/", urls)


if __name__ == "__main__":
    unittest.main()
