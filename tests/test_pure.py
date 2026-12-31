import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.enums import ButtonStyle
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import Message, PhotoSize

from app.emojis import CUSTOM_EMOJI_MAP, category_icon_for_button, ce, item_icon_key
from app.fsm_storage import PostgresFSMStorage, _storage_key_str
from app.handlers.admin import (
    build_edit_field_prompt,
    normalize_banner_photo_id,
    parse_icon_input,
    select_compact_photo_size,
    send_with_retry,
)
from app.handlers.user import (
    _is_ny_deeplink,
    _parse_ref_id,
    format_item_card_text,
    html_visible_utf16_len,
    render_screen,
)
from app.keyboards import (
    build_admin_item_manage_kb,
    build_admin_item_opts_kb,
    build_admin_item_prices_kb,
    build_admin_item_text_kb,
    build_admin_pay_settings_kb,
    build_admin_ref_settings_kb,
    build_admin_settings_kb,
    build_bonus_system_kb,
    build_catalog_kb,
    build_checkout_kb,
    build_exchange_kb,
    build_exchange_skills_kb,
    build_invoice_kb,
    build_item_card_kb,
    build_main_menu_kb,
    build_my_items_kb,
    build_profile_kb,
    build_wizard_preview_kb,
    split_exchange_items,
)
from app.product_types import (
    allows_quantity,
    demo_payload,
    is_digital,
    is_stock_based,
    mode_of,
    split_stock_text,
    type_noun,
)
from app.services.delivery import (
    build_delivery_keyboard,
    build_waiting_text,
    deliver_item_content,
    format_attachment_label,
    get_item_attachments,
    serialize_attachments,
    split_html_text,
)
from app.services.exchange_rate import (
    compute_favorable_rub_rate,
    format_markup_pct,
    parse_markup_pct,
)
from app.config import Config
from app.services.payment_gateways import (
    PlategaClient,
    calculate_order_pricing,
    format_usd_with_rub,
    get_rub_per_usd,
    rub_for_usd_cents,
    verify_platega_webhook_headers,
)
from app.services.platega_service import (
    extract_order_id_from_payload,
    format_platega_balances,
    handle_platega_webhook,
)
from app.services.share_card import (
    SHARE_CARD_CAPTION,
    build_share_card_webapp_url,
    handle_share_card_webapp,
    sign_share_card_uid,
    verify_share_card_uid,
)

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


class AdminItemEditorTests(unittest.TestCase):
    def test_compact_admin_item_tabs(self) -> None:
        item = {
            "id": 18,
            "title": "Google Plus - 12 месяцев (link)",
            "is_paid": True,
            "is_active": True,
            "stock_mode": "links",
            "stock_count": 3,
            "price_usd_cents": 300,
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": 0,
            "sort_order": 1,
        }
        main_kb = build_admin_item_manage_kb(item, "test_bot")
        self.assertLessEqual(len(main_kb.inline_keyboard), 6)
        cbs = [b.callback_data for r in main_kb.inline_keyboard for b in r if b.callback_data]
        self.assertIn("adm:item_tab:18:text", cbs)
        self.assertIn("adm:item_tab:18:prices", cbs)
        self.assertIn("adm:item_tab:18:opts", cbs)
        self.assertIn("adm:item_preview:18", cbs)

        text_cbs = [b.callback_data for r in build_admin_item_text_kb(item).inline_keyboard for b in r if b.callback_data]
        self.assertIn("adm:item_edit:18:description", text_cbs)
        self.assertIn("adm:item_edit:18:title", text_cbs)

        prices_cbs = [b.callback_data for r in build_admin_item_prices_kb(item).inline_keyboard for b in r if b.callback_data]
        self.assertIn("adm:item_edit:18:price_usd_cents", prices_cbs)
        self.assertIn("adm:item_edit:18:bulk_discounts_json", prices_cbs)

        opts_cbs = [b.callback_data for r in build_admin_item_opts_kb(item, "test_bot").inline_keyboard for b in r if b.callback_data]
        self.assertIn("adm:item_type:18", opts_cbs)
        self.assertIn("adm:item_dup:18", opts_cbs)

    def test_edit_field_prompt_shows_current_values(self) -> None:
        item = {
            "id": 18,
            "title": "Google Plus",
            "description": "<b>Текущее описание</b>",
            "price_usd_cents": 1500,
            "bulk_discounts_json": '[{"min_qty": 5, "price_cents": 800}]',
        }
        desc_prompt, desc_copy, can_send_copy, tab = build_edit_field_prompt(item, "description")
        self.assertIn("<b>Текущее описание</b>", desc_prompt)
        self.assertIsNone(desc_copy)
        self.assertTrue(can_send_copy)
        self.assertEqual(tab, "text")

        title_prompt, title_copy, can_send, tab_t = build_edit_field_prompt(item, "title")
        self.assertIn("Google Plus", title_prompt)
        self.assertEqual(title_copy, "Google Plus")
        self.assertFalse(can_send)
        self.assertEqual(tab_t, "text")

        usd_prompt, usd_copy, _, tab_p = build_edit_field_prompt(item, "price_usd_cents")
        self.assertIn("$15", usd_prompt)
        self.assertEqual(usd_copy, "15")
        self.assertEqual(tab_p, "prices")

        bulk_prompt, bulk_copy, _, _ = build_edit_field_prompt(item, "bulk_discounts_json")
        self.assertIn("5:8", bulk_prompt)
        self.assertEqual(bulk_copy, "5:8")

    def test_balance_rub_parentheses(self) -> None:
        self.assertEqual(format_usd_with_rub(0, BASE_SETTINGS), "$0.00 (0 ₽)")
        self.assertEqual(format_usd_with_rub(1200, BASE_SETTINGS), "$12 (1 140 ₽)")
        self.assertEqual(
            format_usd_with_rub(1200, BASE_SETTINGS, rub_override=1200),
            "$12 (1 200 ₽)",
        )
        item = {
            "id": 7,
            "title": "Test",
            "is_paid": True,
            "stock_mode": "keys",
            "stock_count": 5,
            "price_usd_cents": 1200,
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": 0,
            "bulk_discounts_json": "[]",
        }
        kb = build_checkout_kb(
            item=item,
            quantity=1,
            settings={**BASE_SETTINGS, "enable_balance": "1"},
            user_balance_cents=0,
            user_bonus_stars=0,
        )
        texts = [b.text for r in kb.inline_keyboard for b in r]
        self.assertTrue(any("$0.00 (0 ₽)" in t for t in texts))


class WizardIconAndAttachmentsTests(unittest.TestCase):
    def test_parse_icon_input(self) -> None:
        self.assertEqual(parse_icon_input("-"), (True, ""))
        self.assertEqual(parse_icon_input("🤖"), (True, "🤖"))
        self.assertEqual(
            parse_icon_input("5796314805564346672"),
            (True, "5796314805564346672"),
        )
        self.assertEqual(
            parse_icon_input("💎", custom_emoji_ids=["5427168083074628963"]),
            (True, "5427168083074628963"),
        )
        self.assertEqual(parse_icon_input(""), (False, ""))
        self.assertEqual(parse_icon_input("слишком длинный текст для иконки"), (False, ""))

    def test_wizard_preview_kb_icon_button(self) -> None:
        kb_no_icon = build_wizard_preview_kb(has_icon=False)
        texts_no = [b.text for r in kb_no_icon.inline_keyboard for b in r]
        cbs_no = [b.callback_data for r in kb_no_icon.inline_keyboard for b in r]
        self.assertIn("✨ Задать иконку", texts_no)
        self.assertIn("adm:nc_icon", cbs_no)
        self.assertIn("adm:nc_save:1", cbs_no)
        self.assertIn("adm:nc_save:0", cbs_no)

        kb_with_icon = build_wizard_preview_kb(has_icon=True)
        texts_yes = [b.text for r in kb_with_icon.inline_keyboard for b in r]
        self.assertIn("✨ Изменить иконку", texts_yes)

    def test_get_item_attachments_and_legacy_fallback(self) -> None:
        legacy = {"file_id": "doc_123", "file_type": "document", "attachments_json": "[]"}
        atts = get_item_attachments(legacy)
        self.assertEqual(len(atts), 1)
        self.assertEqual(atts[0]["file_id"], "doc_123")
        self.assertEqual(atts[0]["file_type"], "document")

        multi_raw = serialize_attachments(
            [
                {"file_id": "f1", "file_type": "document", "name": "guide.pdf", "caption": ""},
                {"file_id": "f2", "file_type": "video", "name": "lesson.mp4", "caption": "Урок 1"},
            ]
        )
        multi = get_item_attachments({"attachments_json": multi_raw, "file_id": "ignored"})
        self.assertEqual(len(multi), 2)
        self.assertEqual(multi[0]["name"], "guide.pdf")
        self.assertEqual(multi[1]["caption"], "Урок 1")
        self.assertIn("guide.pdf", format_attachment_label(multi[0], index=1))

        # Невалидный JSON не роняет парсер
        self.assertEqual(get_item_attachments({"attachments_json": "{broken"}), [])

    def test_admin_guide_kb_shows_attachment_count(self) -> None:
        atts_json = json.dumps(
            [
                {"file_id": "f1", "file_type": "document", "name": "a.pdf", "caption": ""},
                {"file_id": "f2", "file_type": "photo", "name": "Фото", "caption": ""},
            ]
        )
        guide = {
            "id": 5,
            "title": "AI Guide",
            "is_paid": False,
            "is_active": True,
            "stock_mode": "unlimited",
            "attachments_json": atts_json,
        }
        kb = build_admin_item_manage_kb(guide, "test_bot")
        texts = [b.text for r in kb.inline_keyboard for b in r]
        self.assertTrue(any("Файлы выдачи (2)" in t for t in texts))

    def test_split_html_text(self) -> None:
        short = "Привет"
        self.assertEqual(split_html_text(short, limit=100), ["Привет"])
        long_text = ("Строка текста\n" * 400).strip()
        chunks = split_html_text(long_text, limit=1000)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 1000)

    def test_fsm_storage_key_str(self) -> None:
        sk = StorageKey(bot_id=1, chat_id=2, user_id=3)
        self.assertEqual(_storage_key_str(sk), "1:2:3:::default")
        self.assertIsNotNone(PostgresFSMStorage)


class DeliveryAndBroadcastBugfixTests(unittest.IsolatedAsyncioTestCase):
    def _mock_bot(self) -> MagicMock:
        bot = MagicMock()
        bot.send_message = AsyncMock()
        bot.send_photo = AsyncMock()
        bot.send_document = AsyncMock()
        bot.send_video = AsyncMock()
        bot.send_audio = AsyncMock()
        bot.send_voice = AsyncMock()
        bot.send_animation = AsyncMock()
        bot.send_video_note = AsyncMock()
        return bot

    async def test_deliver_text_only_and_long_split(self) -> None:
        bot = self._mock_bot()
        long_guide = {
            "id": 1,
            "title": "Большой гайд",
            "is_paid": False,
            "stock_mode": "unlimited",
            "content_text": "Абзац гайда.\n\n" * 400,
            "attachments_json": "[]",
        }
        await deliver_item_content(bot, 100, long_guide, use_ce=False)
        self.assertGreaterEqual(bot.send_message.await_count, 2)
        # Клавиатура прикреплена только к последнему сообщению
        first_kb = bot.send_message.await_args_list[0].kwargs.get("reply_markup")
        last_kb = bot.send_message.await_args_list[-1].kwargs.get("reply_markup")
        self.assertIsNone(first_kb)
        self.assertIsNotNone(last_kb)

    async def test_deliver_single_file_with_short_text(self) -> None:
        bot = self._mock_bot()
        item = {
            "id": 2,
            "title": "PDF-гайд",
            "is_paid": False,
            "stock_mode": "unlimited",
            "content_text": "Краткое описание гайда",
            "attachments_json": serialize_attachments(
                [{"file_id": "PDF1", "file_type": "document", "name": "g.pdf", "caption": ""}]
            ),
        }
        await deliver_item_content(bot, 100, item, use_ce=False)
        self.assertEqual(bot.send_document.await_count, 1)
        self.assertEqual(bot.send_message.await_count, 0)

    async def test_deliver_multi_files_with_text(self) -> None:
        bot = self._mock_bot()
        item = {
            "id": 3,
            "title": "Комплексный гайд",
            "is_paid": False,
            "stock_mode": "unlimited",
            "content_text": "Текстовая часть гайда",
            "attachments_json": serialize_attachments(
                [
                    {"file_id": "DOC1", "file_type": "document", "name": "1.pdf", "caption": "Чек-лист"},
                    {"file_id": "VID1", "file_type": "video", "name": "2.mp4", "caption": "Видеоурок"},
                    {"file_id": "VN1", "file_type": "video_note", "name": "Кружочек", "caption": ""},
                ]
            ),
        }
        await deliver_item_content(bot, 100, item, use_ce=False)
        self.assertEqual(bot.send_message.await_count, 1)
        self.assertEqual(bot.send_document.await_count, 1)
        self.assertEqual(bot.send_video.await_count, 1)
        self.assertEqual(bot.send_video_note.await_count, 1)
        # Кнопки на последнем вложении (video_note)
        self.assertIsNone(bot.send_document.await_args.kwargs.get("reply_markup"))
        self.assertIsNotNone(bot.send_video_note.await_args.kwargs.get("reply_markup"))

    async def test_deliver_photo_fallback_uses_send_photo_not_document(self) -> None:
        bot = self._mock_bot()
        bad_req = TelegramBadRequest(method=MagicMock(), message="can't parse entities")
        bot.send_photo = AsyncMock(side_effect=[bad_req, None])
        item = {
            "id": 4,
            "title": "Фото-гайд",
            "is_paid": False,
            "stock_mode": "unlimited",
            "content_text": "Текст <broken",
            "attachments_json": serialize_attachments(
                [{"file_id": "PH1", "file_type": "photo", "name": "Фото", "caption": ""}]
            ),
        }
        await deliver_item_content(bot, 100, item, use_ce=False)
        self.assertEqual(bot.send_photo.await_count, 2)
        self.assertEqual(bot.send_document.await_count, 0)

    async def test_send_with_retry_retries_on_flood_limit(self) -> None:
        calls = 0
        sleeps: list[float] = []

        async def fake_sleep(sec: float) -> None:
            sleeps.append(sec)

        async def flaky_send() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TelegramRetryAfter(method=MagicMock(), message="flood", retry_after=2)

        res = await send_with_retry(flaky_send, max_retries=3, sleep_fn=fake_sleep)
        self.assertEqual(res, "sent")
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, [3.0])

        async def blocked_send() -> None:
            raise TelegramForbiddenError(method=MagicMock(), message="blocked")

        self.assertEqual(
            await send_with_retry(blocked_send, max_retries=3, sleep_fn=fake_sleep),
            "blocked",
        )

    async def test_render_screen_does_not_slice_html_custom_emoji_caption(self) -> None:
        star_ic = ce("star", True)
        long_raw_html = (
            f"{ce('sparkle', True)} <b>Приглашай друзей — получай бонусы</b>\n\n"
            + "\n".join(f"▪ Строка {i} → <b>10</b> {star_ic}" for i in range(12))
            + f"\n{ce('link', True)} https://t.me/neuro_admin_store_bot?start=ref_6994033812\n"
            + f"{star_ic} <b>Твой баланс: 553</b>"
        )
        self.assertGreater(len(long_raw_html), 1050)
        self.assertLess(html_visible_utf16_len(long_raw_html), 500)

        msg = MagicMock(spec=Message)
        msg.answer_photo = AsyncMock(return_value=msg)
        msg.answer = AsyncMock(return_value=msg)
        kb = build_bonus_system_kb("https://t.me/bot?start=ref_1", use_ce=True)

        await render_screen(msg, long_raw_html, kb, photo_id="PHOTO_ID_1")
        msg.answer_photo.assert_awaited_once()
        kwargs = msg.answer_photo.call_args.kwargs
        self.assertEqual(kwargs["photo"], "PHOTO_ID_1")
        self.assertEqual(kwargs["caption"], long_raw_html)
        self.assertTrue(kwargs["caption"].endswith("</b>"))

    async def test_normalize_banner_photo_id_keeps_compact_and_optimizes_hd(self) -> None:
        compact_photos = [
            PhotoSize(file_id="s1", file_unique_id="u1", width=320, height=180, file_size=12000),
            PhotoSize(file_id="s2", file_unique_id="u2", width=1024, height=576, file_size=55000),
        ]
        msg_compact = MagicMock(spec=Message)
        msg_compact.photo = compact_photos
        msg_compact.bot = MagicMock()
        msg_compact.bot.download = AsyncMock()
        msg_compact.answer_photo = AsyncMock()

        res_compact = await normalize_banner_photo_id(msg_compact)
        self.assertEqual(res_compact, "s2")
        msg_compact.bot.download.assert_not_awaited()
        msg_compact.answer_photo.assert_not_awaited()

        hd_photos = [
            PhotoSize(file_id="h1", file_unique_id="uh1", width=320, height=180, file_size=11000),
            PhotoSize(file_id="h2", file_unique_id="uh2", width=800, height=450, file_size=39000),
            PhotoSize(file_id="h3", file_unique_id="uh3", width=1280, height=720, file_size=75000),
            PhotoSize(file_id="h4", file_unique_id="uh4", width=2560, height=1440, file_size=285000),
        ]
        self.assertEqual(select_compact_photo_size(hd_photos, max_side=1024).file_id, "h2")

        async def fake_download(file_id: str, destination) -> None:
            self.assertEqual(file_id, "h2")
            destination.write(b"\xff\xd8\xff\xe0FAKEJPEG")

        sent_msg = MagicMock()
        sent_msg.photo = [
            PhotoSize(file_id="opt_final", file_unique_id="uopt", width=800, height=450, file_size=38000)
        ]
        msg_hd = MagicMock(spec=Message)
        msg_hd.photo = hd_photos
        msg_hd.bot = MagicMock()
        msg_hd.bot.download = AsyncMock(side_effect=fake_download)
        msg_hd.bot.delete_message = AsyncMock()
        msg_hd.answer_photo = AsyncMock(return_value=sent_msg)

        res_hd = await normalize_banner_photo_id(msg_hd)
        self.assertEqual(res_hd, "opt_final")
        msg_hd.bot.download.assert_awaited_once()
        msg_hd.answer_photo.assert_awaited_once()
        msg_hd.bot.delete_message.assert_not_awaited()


class FavorableRubRateTests(unittest.TestCase):
    def test_compute_favorable_rub_rate_rounds_up(self) -> None:
        self.assertEqual(compute_favorable_rub_rate(84.20, 5.0), 89)
        self.assertEqual(compute_favorable_rub_rate(100.0, 5.0), 105)
        self.assertEqual(compute_favorable_rub_rate(80.01, 0.0), 81)
        self.assertEqual(compute_favorable_rub_rate(90.0, 7.5), 97)

    def test_get_rub_per_usd_auto_vs_manual(self) -> None:
        auto_settings = {
            **BASE_SETTINGS,
            "auto_rub_rate": "1",
            "rub_live_base": "84.20",
            "rub_rate_markup_pct": "5",
            "rub_per_usd": "95",
        }
        self.assertEqual(get_rub_per_usd(auto_settings), 89)
        self.assertEqual(rub_for_usd_cents(1000, auto_settings), 890)

        manual_settings = {**auto_settings, "auto_rub_rate": "0", "rub_per_usd": "99"}
        self.assertEqual(get_rub_per_usd(manual_settings), 99)

        fallback_settings = {
            **BASE_SETTINGS,
            "auto_rub_rate": "1",
            "rub_live_base": "",
            "rub_per_usd": "95",
        }
        self.assertEqual(get_rub_per_usd(fallback_settings), 95)

    def test_calculate_order_pricing_uses_auto_favorable_rate(self) -> None:
        auto_settings = {
            **BASE_SETTINGS,
            "auto_rub_rate": "1",
            "rub_live_base": "82.00",
            "rub_rate_markup_pct": "6",
        }
        # 82 * 1.06 = 86.92 -> ceil = 87 ₽/$
        item = {
            "id": 1,
            "title": "Test",
            "is_paid": True,
            "price_usd_cents": 1000,
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": 0,
            "bulk_discounts_json": "[]",
        }
        pricing = calculate_order_pricing(item, 1, auto_settings)
        self.assertEqual(pricing["unit_rub"], 870)

    def test_pay_settings_kb_shows_auto_rate_controls(self) -> None:
        s = {
            **BASE_SETTINGS,
            "auto_rub_rate": "1",
            "rub_live_base": "84.20",
            "rub_rate_markup_pct": "5",
        }
        kb = build_admin_pay_settings_kb(s)
        texts = [b.text for r in kb.inline_keyboard for b in r]
        cbs = [b.callback_data for r in kb.inline_keyboard for b in r]
        self.assertIn("adm:pay_toggle:auto_rub_rate", cbs)
        self.assertIn("adm:set_edit:rub_rate_markup_pct", cbs)
        self.assertIn("adm:rub_rate_refresh", cbs)
        self.assertTrue(any("89 ₽ / $1" in t for t in texts))
        self.assertTrue(any("+5%" in t for t in texts))
        self.assertEqual(parse_markup_pct({"rub_rate_markup_pct": "3,5"}), 3.5)
        self.assertEqual(format_markup_pct(3.5), "3.5%")
        self.assertEqual(format_markup_pct(5.0), "5%")


class VisualStyleAndEmojiTests(unittest.TestCase):
    def test_custom_emoji_map_ids_and_verified_entries(self) -> None:
        self.assertEqual(CUSTOM_EMOJI_MAP["star"][0], "5438496463044752972")
        self.assertEqual(CUSTOM_EMOJI_MAP["back"][0], "5807834672356400618")
        self.assertEqual(CUSTOM_EMOJI_MAP["exchange"][0], "5377336227533969892")
        self.assertEqual(CUSTOM_EMOJI_MAP["receipt"][0], "5197269100878907942")
        self.assertEqual(CUSTOM_EMOJI_MAP["gift"][0], "5199749070830197566")
        for key, (cid, fb) in CUSTOM_EMOJI_MAP.items():
            self.assertTrue(cid.isdigit(), f"{key} custom_emoji_id must be digits: {cid!r}")
            self.assertGreaterEqual(len(cid), 15, f"{key} custom_emoji_id too short: {cid!r}")
            self.assertTrue(bool(fb), f"{key} fallback must be non-empty")

    def test_item_icon_key_brand_detection(self) -> None:
        self.assertEqual(item_icon_key({"is_paid": False, "title": "Google Guide"})[0], "grad_cap")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Google AI Pro"})[0], "google")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "ChatGPT Plus"})[0], "chatgpt")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Claude Max"})[0], "sparkle")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Perplexity Pro"})[0], "search")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Spotify Premium"})[0], "spotify")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Duolingo Super"})[0], "duolingo")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "CapCut Pro"})[0], "clapper")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Fortnite Crew"})[0], "gamepad")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Прокси EU"})[0], "globe")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Viral Reels Motion Pro"})[0], "skill_file")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Blender 3D Shorts Pro"})[0], "skill_file")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Vox Documentary Pro"})[0], "skill_file")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Soft Montage Pro"})[0], "skill_file")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Parallax Story Studio"})[0], "skill_file")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Cartoon 3D Pro"})[0], "skill_file")
        self.assertEqual(item_icon_key({"is_paid": True, "title": "Voxel Toon Shorts Pro"})[0], "skill_file")

    def test_skill_context_label_in_my_items_and_exchange(self) -> None:
        skill_item = {
            "id": 29,
            "title": "Cartoon 3D Pro",
            "category_title": "Скиллы",
            "stock_mode": "digital",
            "is_paid": True,
            "price_bonus_stars": 2,
            "icon_emoji_id": "5281032409238776435",
        }
        gpt_item = {
            "id": 31,
            "title": "ChatGPT Plus ApplePay — 1 месяц",
            "category_title": "ChatGPT",
            "stock_mode": "accounts",
            "is_paid": True,
            "price_bonus_stars": 100,
        }
        gemini_item = {
            "id": 18,
            "title": "Google AI Plus - 12 месяцев (link)",
            "category_title": "Google AI",
            "stock_mode": "links",
            "is_paid": True,
            "price_bonus_stars": 30,
        }
        my_kb = build_my_items_kb([skill_item], [], use_ce=True)
        btn = my_kb.inline_keyboard[0][0]
        self.assertEqual(btn.text, "[Скилл] Cartoon 3D Pro")
        self.assertEqual(btn.icon_custom_emoji_id, "5281032409238776435")

        subs, skills = split_exchange_items([skill_item, gemini_item, gpt_item])
        self.assertEqual([it["id"] for it in subs], [18, 31])
        self.assertEqual([it["id"] for it in skills], [29])

        ex_kb = build_exchange_kb([skill_item, gemini_item, gpt_item], user_bonus=5, use_ce=True)
        # Row 0: invite friends, Row 1: Gemini 30, Row 2: ChatGPT 100, Row 3: Skills folder, Row 4: back
        self.assertEqual(len(ex_kb.inline_keyboard), 5)
        self.assertIn("Google AI Plus", ex_kb.inline_keyboard[1][0].text)
        self.assertEqual(ex_kb.inline_keyboard[1][0].callback_data, "item:view:18:ex")
        self.assertIn("ChatGPT Plus", ex_kb.inline_keyboard[2][0].text)
        self.assertEqual(ex_kb.inline_keyboard[2][0].callback_data, "item:view:31:ex")
        self.assertIn("ИИ-Скиллы (1 шт.) • от 2 бонусов", ex_kb.inline_keyboard[3][0].text)
        self.assertEqual(ex_kb.inline_keyboard[3][0].callback_data, "nav:exchange:skills")

        sk_kb = build_exchange_skills_kb([skill_item], use_ce=True)
        sk_btn = sk_kb.inline_keyboard[0][0]
        self.assertIn("Cartoon 3D Pro • 2 бонуса", sk_btn.text)
        self.assertEqual(sk_btn.callback_data, "item:view:29:ex_sk")
        self.assertEqual(sk_btn.icon_custom_emoji_id, "5281032409238776435")

    def test_user_keyboards_clean_return_arrow_and_primary_style(self) -> None:
        sample_item = {
            "id": 7,
            "title": "Google AI Pro",
            "is_paid": True,
            "stock_mode": "keys",
            "stock_count": 3,
            "price_usd_cents": 300,
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": 10,
            "bulk_discounts_json": "[]",
        }
        keyboards = [
            build_main_menu_kb(True, False, "https://t.me/test", use_ce=True),
            build_profile_kb(use_ce=True, enable_balance=True),
            build_bonus_system_kb("https://t.me/bot?start=ref_1", use_ce=True),
            build_exchange_kb([sample_item], user_bonus=20, use_ce=True),
            build_catalog_kb("shop", [{"id": 1, "title": "Google AI", "section": "shop", "icon": "5794295402136081349"}], [sample_item], {**BASE_SETTINGS, "use_custom_emoji": "1"}, in_category=True, show_search=True),
            build_my_items_kb([sample_item], [], use_ce=True),
            build_item_card_kb(sample_item, False, {**BASE_SETTINGS, "use_custom_emoji": "1"}, "nav:shop"),
            build_checkout_kb(sample_item, 1, {**BASE_SETTINGS, "use_custom_emoji": "1", "enable_balance": "1"}, 0, 10),
            build_invoice_kb(1, "3.000", "ADDR", pay_url="https://t.me/pay", is_auto_check=True, use_ce=True),
            build_delivery_keyboard(sample_item, copy_payload="KEY-1", is_code_delivery=True, use_ce=True),
        ]
        back_icon_hits = 0
        for kb in keyboards:
            for row in kb.inline_keyboard:
                for btn in row:
                    self.assertNotIn("\u21a9", btn.text, f"Raw return arrow in use_ce=True button text: {btn.text!r}")
                    if btn.icon_custom_emoji_id == "5807834672356400618":
                        back_icon_hits += 1
                        self.assertEqual(btn.style, ButtonStyle.PRIMARY, f"Back button must be PRIMARY: {btn.text!r}")
        self.assertGreaterEqual(back_icon_hits, 9, "Expected adaptive SF Symbols back arrow on all return buttons")

        prof_kb = build_profile_kb(use_ce=True, enable_balance=True)
        topup_btn = prof_kb.inline_keyboard[0][0]
        self.assertEqual(topup_btn.text, "Пополнить баланс")
        self.assertEqual(topup_btn.style, ButtonStyle.PRIMARY)

    def test_admin_new_banner_buttons(self) -> None:
        set_cbs = [b.callback_data for r in build_admin_settings_kb(BASE_SETTINGS).inline_keyboard for b in r if b.callback_data]
        self.assertIn("adm:set_photo:profile_photo_id", set_cbs)
        ref_cbs = [b.callback_data for r in build_admin_ref_settings_kb(BASE_SETTINGS).inline_keyboard for b in r if b.callback_data]
        self.assertIn("adm:set_photo:exchange_photo_id", ref_cbs)
        self.assertIn("adm:set_photo:bonus_banner_photo_id", ref_cbs)
        self.assertIn("adm:set_photo:share_card_photo_id", ref_cbs)

    def test_bonus_share_and_new_year_buttons(self) -> None:
        kb_fb = build_bonus_system_kb("https://t.me/bot?start=ny_ref_1", use_ce=True, inline_enabled=False)
        self.assertEqual(kb_fb.inline_keyboard[0][0].style, ButtonStyle.SUCCESS)
        share_url = kb_fb.inline_keyboard[1][0].url or ""
        import urllib.parse
        decoded = urllib.parse.unquote(share_url).lower()
        self.assertIn("бонусы", decoded)
        self.assertNotIn("звёзд", decoded)
        self.assertNotIn("звезд", decoded)

        kb_inl = build_bonus_system_kb("https://t.me/bot?start=ny_ref_1", use_ce=True, inline_enabled=True)
        chosen = kb_inl.inline_keyboard[1][0].switch_inline_query_chosen_chat
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen.query, "ny")

        w_url = build_share_card_webapp_url("https://tg-channel-bot-eu-u5rh.onrender.com", "TOKEN123", 42)
        kb_wa = build_bonus_system_kb("https://t.me/bot?start=ny_ref_42", use_ce=True, inline_enabled=True, share_webapp_url=w_url)
        self.assertIsNotNone(kb_wa.inline_keyboard[1][0].web_app)
        self.assertEqual(kb_wa.inline_keyboard[1][0].web_app.url, w_url)
        sig = sign_share_card_uid("TOKEN123", 42)
        self.assertTrue(verify_share_card_uid("TOKEN123", 42, sig))
        self.assertFalse(verify_share_card_uid("TOKEN123", 43, sig))
        self.assertFalse(verify_share_card_uid("TOKEN123", 42, "bad"))

        self.assertNotIn("⬇️", SHARE_CARD_CAPTION)
        self.assertNotIn("▪", SHARE_CARD_CAPTION)
        self.assertNotIn("<blockquote>", SHARE_CARD_CAPTION)

        main_kb = build_main_menu_kb(True, False, "https://t.me/test", use_ce=True)
        ny_btns = [b for r in main_kb.inline_keyboard for b in r if b.callback_data == "nav:exchange"]
        self.assertEqual(len(ny_btns), 1)
        self.assertEqual(ny_btns[0].text, "Новогодняя раздача")
        self.assertEqual(ny_btns[0].style, ButtonStyle.DANGER)
        self.assertEqual(ny_btns[0].icon_custom_emoji_id, CUSTOM_EMOJI_MAP["gift"][0])

        self.assertEqual(_parse_ref_id("ref_12345"), 12345)
        self.assertEqual(_parse_ref_id("ny_ref_98765"), 98765)
        self.assertIsNone(_parse_ref_id("ny"))
        self.assertTrue(_is_ny_deeplink("ny"))
        self.assertTrue(_is_ny_deeplink("exchange"))
        self.assertTrue(_is_ny_deeplink("ny_ref_98765"))
        self.assertFalse(_is_ny_deeplink("ref_12345"))


class PlategaIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def test_universal_payload_includes_telegram_email(self) -> None:
        client = PlategaClient(
            merchant_id=" 8b116fc9-3af3-4575-aa68-8318e37a9660 ",
            api_secret=" secret_key_123 ",
        )
        body = client.build_universal_payload(
            amount_rub=350,
            description="Заказ #AB12: ChatGPT Plus",
            payload="order:42:AB12",
            user_id=5512345678,
            return_url="https://t.me/neuro_admin_store_bot",
            failed_url="https://t.me/neuro_admin_store_bot",
        )
        self.assertEqual(body["paymentDetails"], {"amount": 350, "currency": "RUB"})
        self.assertEqual(body["metadata"], {"user_email": "5512345678@telegram.org"})
        self.assertEqual(body["payload"], "order:42:AB12")
        self.assertEqual(body["return"], "https://t.me/neuro_admin_store_bot")
        self.assertEqual(body["failedUrl"], "https://t.me/neuro_admin_store_bot")

    def test_webhook_header_verification(self) -> None:
        self.assertTrue(
            verify_platega_webhook_headers(
                {"x-merchantid": "mid-1", "X-Secret": "sec-1"},
                "mid-1",
                "sec-1",
            )
        )
        self.assertFalse(
            verify_platega_webhook_headers(
                {"x-merchantid": "mid-1", "x-secret": "wrong"},
                "mid-1",
                "sec-1",
            )
        )
        self.assertFalse(
            verify_platega_webhook_headers(
                {"x-merchantid": "mid-1", "x-secret": "sec-1"},
                "",
                "sec-1",
            )
        )

    def test_payload_parser_and_balance_formatter(self) -> None:
        self.assertEqual(extract_order_id_from_payload("order:77:XY12"), 77)
        self.assertEqual(extract_order_id_from_payload("topup:88:ZZ99"), 88)
        self.assertIsNone(extract_order_id_from_payload("unknown"))
        bal_text = format_platega_balances(
            [
                {"currency": "RUB", "available": 150.5},
                {"currency": "USDT", "available": 12.25, "frozenBalance": 5.0},
            ]
        )
        self.assertIn("150.50 RUB", bal_text)
        self.assertIn("12.25 USDT", bal_text)
        self.assertIn("в холде: 5.00", bal_text)

    def test_checkout_and_admin_kb_show_platega_and_no_manual_sbp(self) -> None:
        item = {
            "id": 7,
            "title": "Google AI Pro",
            "is_paid": True,
            "stock_mode": "keys",
            "stock_count": 3,
            "price_usd_cents": 300,
            "price_rub": 0,
            "price_stars": 0,
            "price_bonus_stars": 0,
            "bulk_discounts_json": "[]",
        }
        settings = {
            **BASE_SETTINGS,
            "enable_platega": "1",
            "platega_merchant_id": "mid-1",
            "platega_api_secret": "sec-1",
            "enable_manual_pay": "1",
            "payment_requisites": "+79990000000",
        }
        kb = build_checkout_kb(item, 1, {**settings, "use_custom_emoji": "1"}, 0, 0)
        cbs = [b.callback_data for r in kb.inline_keyboard for b in r if b.callback_data]
        self.assertIn("pay:platega:7:1", cbs)
        self.assertNotIn("pay:direct:manual:7:1", cbs)
        pl_btn = kb.inline_keyboard[0][0]
        self.assertIn("Platega", pl_btn.text)
        self.assertEqual(pl_btn.icon_custom_emoji_id, "5303530109360174452")
        self.assertEqual(CUSTOM_EMOJI_MAP["platega"][0], "5303530109360174452")

        adm_kb = build_admin_pay_settings_kb(settings)
        adm_cbs = [b.callback_data for r in adm_kb.inline_keyboard for b in r if b.callback_data]
        self.assertIn("adm:platega_test", adm_cbs)
        self.assertIn("adm:pay_toggle:enable_platega", adm_cbs)
        self.assertIn("adm:set_edit:platega_merchant_id", adm_cbs)
        self.assertIn("adm:set_edit:platega_api_secret", adm_cbs)
        self.assertNotIn("adm:pay_toggle:enable_manual_pay", adm_cbs)
        self.assertNotIn("adm:set_edit:payment_requisites", adm_cbs)

    def _make_req(self, body: bytes, headers: dict[str, str] | None = None) -> MagicMock:
        req = MagicMock()
        req.read = AsyncMock(return_value=body)
        req.headers = headers or {}
        return req

    async def test_webhook_probe_returns_200(self) -> None:
        bot = MagicMock()
        db = MagicMock()
        cfg = Config(bot_token="t", admin_ids=[1], database_url="postgres://x")
        for probe in (b"", b"{}"):
            resp = await handle_platega_webhook(self._make_req(probe), bot, db, cfg)
            self.assertEqual(resp.status, 200)

    async def test_webhook_rejects_bad_headers(self) -> None:
        bot = MagicMock()
        db = MagicMock()
        db.get_all_settings = AsyncMock(
            return_value={"platega_merchant_id": "mid-1", "platega_api_secret": "sec-1"}
        )
        cfg = Config(bot_token="t", admin_ids=[1], database_url="postgres://x")
        body = json.dumps({"id": "tx-1", "status": "CONFIRMED"}).encode()
        resp = await handle_platega_webhook(
            self._make_req(body, {"X-MerchantId": "mid-1", "X-Secret": "bad"}),
            bot,
            db,
            cfg,
        )
        self.assertEqual(resp.status, 401)

    async def test_webhook_confirmed_verifies_and_is_idempotent(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock()
        bot.delete_message = AsyncMock()
        db = MagicMock()
        db.get_all_settings = AsyncMock(
            return_value={
                **BASE_SETTINGS,
                "platega_merchant_id": "mid-1",
                "platega_api_secret": "sec-1",
            }
        )
        pending_order = {
            "id": 42,
            "order_code": "AB12",
            "order_type": "item",
            "user_id": 555,
            "item_id": 7,
            "item_title": "Test Item",
            "quantity": 1,
            "payment_method": "platega",
            "amount": 285,
            "currency": "RUB",
            "status": "pending",
            "invoice_chat_id": 555,
            "invoice_message_id": 99,
        }
        db.get_order_by_external_invoice_id = AsyncMock(return_value=pending_order)
        completed_order = {**pending_order, "status": "paid", "delivery_status": "delivered"}
        # 1st call completes, 2nd call returns None (duplicate)
        db.complete_order_with_tx = AsyncMock(
            side_effect=[(completed_order, ["KEY-1"]), (None, [])]
        )
        db.get_item = AsyncMock(
            return_value={
                "id": 7,
                "title": "Test Item",
                "is_paid": True,
                "stock_mode": "keys",
                "content_text": "",
                "attachments_json": "[]",
            }
        )
        db.get_user = AsyncMock(return_value={"username": "buyer", "full_name": "Buyer"})
        db.process_purchase_bonuses = AsyncMock(return_value=None)
        cfg = Config(bot_token="t", admin_ids=[999], database_url="postgres://x")

        body = json.dumps(
            {
                "id": "tx-uuid-1",
                "status": "CONFIRMED",
                "amount": 285,
                "currency": "RUB",
                "paymentMethod": 2,
                "payload": "order:42:AB12",
            }
        ).encode()
        headers = {"X-MerchantId": "mid-1", "X-Secret": "sec-1"}

        with patch.object(
            PlategaClient,
            "get_transaction",
            new=AsyncMock(
                return_value={
                    "id": "tx-uuid-1",
                    "status": "CONFIRMED",
                    "paymentDetails": {"amount": 285, "currency": "RUB"},
                    "paymentMethod": "SBPQR",
                }
            ),
        ):
            r1 = await handle_platega_webhook(self._make_req(body, headers), bot, db, cfg)
            self.assertEqual(r1.status, 200)
            self.assertEqual(db.complete_order_with_tx.await_count, 1)
            bot.delete_message.assert_awaited_once_with(chat_id=555, message_id=99)

            # Duplicate webhook call — complete_order_with_tx returns None, no double send!
            sent_before = bot.send_message.await_count
            r2 = await handle_platega_webhook(self._make_req(body, headers), bot, db, cfg)
            self.assertEqual(r2.status, 200)
            self.assertEqual(bot.send_message.await_count, sent_before)

    async def test_webhook_canceled_and_disputed(self) -> None:
        bot = MagicMock()
        bot.send_message = AsyncMock()
        db = MagicMock()
        db.get_all_settings = AsyncMock(
            return_value={"platega_merchant_id": "mid-1", "platega_api_secret": "sec-1"}
        )
        db.get_order_by_external_invoice_id = AsyncMock(
            return_value={
                "id": 50,
                "order_code": "CD34",
                "user_id": 777,
                "username": "u777",
                "status": "pending",
            }
        )
        db.mark_order_status_if_pending = AsyncMock(return_value=True)
        cfg = Config(bot_token="t", admin_ids=[999], database_url="postgres://x")
        headers = {"X-MerchantId": "mid-1", "X-Secret": "sec-1"}

        r_cancel = await handle_platega_webhook(
            self._make_req(json.dumps({"id": "tx-2", "status": "CANCELED"}).encode(), headers),
            bot,
            db,
            cfg,
        )
        self.assertEqual(r_cancel.status, 200)
        db.mark_order_status_if_pending.assert_awaited_once_with(50, "cancelled")

        r_disp = await handle_platega_webhook(
            self._make_req(
                json.dumps({"id": "tx-2", "status": "DISPUTED", "amount": 500, "currency": "RUB"}).encode(),
                headers,
            ),
            bot,
            db,
            cfg,
        )
        self.assertEqual(r_disp.status, 200)
        bot.send_message.assert_awaited_once()
        self.assertIn("DISPUTED", bot.send_message.await_args.args[1])


if __name__ == "__main__":
    unittest.main()
