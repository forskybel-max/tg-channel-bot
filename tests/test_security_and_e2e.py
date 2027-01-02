"""
Permanent security, concurrency-contract, validation, and Aiogram 3 Dispatcher E2E test suite.
Runs 100% isolated with no network calls and no production DB access.
"""
from __future__ import annotations

import datetime
import html
import io
import json
import re
import unittest
import urllib.parse
from html.parser import HTMLParser
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram import Dispatcher
from aiogram.enums import ChatMemberStatus
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    Document,
    InlineKeyboardMarkup,
    Message,
    PreCheckoutQuery,
    Sticker,
    SuccessfulPayment,
    Update,
    User,
)

from app.config import Config
from app.database import Database
from app.emojis import category_icon_html, item_icon_html
from app.handlers.admin import _parse_usd_to_cents, parse_icon_input, setup_admin_router
from app.handlers.payments import setup_payments_router
from app.handlers.user import setup_user_router
from app.keyboards import (
    build_catalog_kb,
    build_invoice_kb,
    build_main_menu_kb,
    build_my_items_kb,
    build_sub_gate_kb,
)
from app.services import subscription as sub_mod
from app.services.binance_watcher import check_and_finalize_binance_orders
from app.services.delivery import (
    deliver_fulfilled_waiting_orders,
    deliver_item_content,
    split_html_text,
)
from app.services.payment_gateways import BinanceClient, parse_bulk_discounts
from app.services.platega_service import _platega_amount_matches, handle_platega_webhook
from app.validators import (
    INT32_MAX,
    decode_delivered_payload,
    decode_stock_bytes,
    encode_delivered_payload,
    escape_ilike,
    is_valid_tg_url,
    normalize_channel_url,
    parse_bulk_discounts_input,
    parse_finite_float,
    parse_nonneg_int,
    parse_pos_int,
    parse_signed_int32,
    parse_usd_to_cents_safe,
    safe_truncate_btn_title,
)

TG_ALLOWED_TAGS = {
    "b", "strong", "i", "em", "u", "ins", "s", "strike", "del",
    "span", "tg-spoiler", "a", "tg-emoji", "code", "pre", "blockquote",
}


class _StrictHTMLValidator(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t not in TG_ALLOWED_TAGS:
            self.errors.append(f"Unsupported <{tag}>")
        self.stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if not self.stack or self.stack[-1] != t:
            self.errors.append(f"Mismatched </{tag}>")
            return
        self.stack.pop()

    def validate(self, text: str) -> None:
        self.stack.clear()
        self.errors.clear()
        self.feed(text)
        self.close()
        if self.stack:
            self.errors.append(f"Unclosed {self.stack}")
        stripped = re.sub(r"</?[a-zA-Z][a-zA-Z0-9-]*(?:\s+[^<>]*)?>", "", text)
        if "<" in stripped:
            self.errors.append("Unescaped '<'")
        if self.errors:
            raise TelegramBadRequest(
                method=SendMessage(chat_id=1, text="x"),
                message=f"Bad Request: can't parse entities: {'; '.join(self.errors)}",
            )


def _validate_tg_url_strict(url: str) -> None:
    if not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise TelegramBadRequest(
            method=SendMessage(chat_id=1, text="x"),
            message=f"Bad Request: BUTTON_URL_INVALID ({url!r})",
        )
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https", "tg") or not parsed.netloc:
        raise TelegramBadRequest(
            method=SendMessage(chat_id=1, text="x"),
            message=f"Bad Request: BUTTON_URL_INVALID ({url!r})",
        )


def _validate_markup_strict(markup: InlineKeyboardMarkup | None) -> None:
    if not markup or not isinstance(markup, InlineKeyboardMarkup):
        return
    total = 0
    for row in markup.inline_keyboard:
        for btn in row:
            total += 1
            if not (btn.text or "").strip():
                raise TelegramBadRequest(
                    method=SendMessage(chat_id=1, text="x"),
                    message="Bad Request: BUTTON_TEXT_EMPTY",
                )
            if btn.url is not None:
                _validate_tg_url_strict(btn.url)
            if btn.callback_data is not None and len(btn.callback_data.encode("utf-8")) > 64:
                raise TelegramBadRequest(
                    method=SendMessage(chat_id=1, text="x"),
                    message="Bad Request: BUTTON_DATA_INVALID",
                )
            if btn.copy_text is not None:
                ct = btn.copy_text.text or ""
                if not (1 <= len(ct) <= 256):
                    raise TelegramBadRequest(
                        method=SendMessage(chat_id=1, text="x"),
                        message="Bad Request: COPY_TEXT_INVALID",
                    )
    if total > 100:
        raise TelegramBadRequest(
            method=SendMessage(chat_id=1, text="x"),
            message=f"Bad Request: REPLY_MARKUP_TOO_LONG ({total})",
        )


class _StrictMockBot:
    def __init__(self) -> None:
        self.id = 777000
        self.username = "test_shop_bot"
        self.calls: list[dict[str, Any]] = []
        self.blocked_users: set[int] = set()
        self.retry_after_users: dict[int, int] = {}
        self.subscribed_users: set[int] = set()
        self.answered_callbacks: dict[str, list[dict[str, Any]]] = {}
        self.files: dict[str, bytes] = {}
        self._msg_seq = 1000

    def _next_msg(self, chat_id: int, text: str = "") -> Message:
        self._msg_seq += 1
        m = MagicMock(spec=Message)
        m.message_id = self._msg_seq
        m.chat = Chat(id=chat_id, type="private")
        m.text = text
        m.photo = None
        m.answer = AsyncMock(side_effect=lambda *a, **kw: self.send_message(chat_id, *a, **kw))
        m.edit_text = AsyncMock(side_effect=lambda *a, **kw: self.edit_message_text(chat_id=chat_id, message_id=m.message_id, *a, **kw))
        m.delete = AsyncMock(return_value=True)
        return m

    def _check_faults(self, chat_id: int) -> None:
        if chat_id in self.blocked_users:
            raise TelegramForbiddenError(
                method=SendMessage(chat_id=chat_id, text="x"),
                message="Forbidden: bot was blocked by the user",
            )
        if self.retry_after_users.get(chat_id, 0) > 0:
            self.retry_after_users[chat_id] -= 1
            raise TelegramRetryAfter(
                method=SendMessage(chat_id=chat_id, text="x"),
                message="Too Many Requests",
                retry_after=0.01,
            )

    async def get_me(self) -> Any:
        me = MagicMock()
        me.id = self.id
        me.username = self.username
        me.supports_inline_queries = True
        return me

    async def get_chat_member(self, chat_id: int | str, user_id: int) -> Any:
        m = MagicMock()
        m.status = ChatMemberStatus.MEMBER if user_id in self.subscribed_users else ChatMemberStatus.LEFT
        m.is_member = user_id in self.subscribed_users
        return m

    async def send_message(self, chat_id: int, text: str, parse_mode: Any = None, reply_markup: InlineKeyboardMarkup | None = None, **kw: Any) -> Message:
        self._check_faults(chat_id)
        if isinstance(parse_mode, str) and parse_mode.upper() == "HTML":
            _StrictHTMLValidator().validate(text)
        _validate_markup_strict(reply_markup)
        self.calls.append({"method": "send_message", "chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return self._next_msg(chat_id, text)

    async def edit_message_text(self, text: str, chat_id: int | None = None, message_id: int | None = None, parse_mode: Any = None, reply_markup: InlineKeyboardMarkup | None = None, **kw: Any) -> Message:
        if isinstance(parse_mode, str) and parse_mode.upper() == "HTML":
            _StrictHTMLValidator().validate(text)
        _validate_markup_strict(reply_markup)
        self.calls.append({"method": "edit_message_text", "chat_id": chat_id, "text": text, "reply_markup": reply_markup})
        return self._next_msg(chat_id or 0, text)

    async def copy_message(self, chat_id: int, from_chat_id: int, message_id: int, reply_markup: InlineKeyboardMarkup | None = None, **kw: Any) -> Any:
        self._check_faults(chat_id)
        _validate_markup_strict(reply_markup)
        self.calls.append({"method": "copy_message", "chat_id": chat_id})
        return MagicMock(message_id=self._msg_seq + 1)

    async def get_file(self, file_id: str) -> Any:
        f = MagicMock()
        f.file_path = f"docs/{file_id}"
        return f

    async def download_file(self, file_path: str, destination: io.BytesIO | None = None) -> io.BytesIO:
        fid = file_path.split("/")[-1]
        data = self.files.get(fid, b"")
        buf = destination if destination is not None else io.BytesIO()
        buf.write(data)
        buf.seek(0)
        return buf

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        mname = type(method).__name__
        if mname == "SendMessage":
            return await self.send_message(method.chat_id, method.text, method.parse_mode, method.reply_markup)
        if mname == "EditMessageText":
            return await self.edit_message_text(method.text, method.chat_id, method.message_id, method.parse_mode, method.reply_markup)
        if mname == "DeleteMessage":
            return True
        if mname == "CopyMessage":
            return await self.copy_message(method.chat_id, method.from_chat_id, method.message_id, method.reply_markup)
        if mname == "AnswerCallbackQuery":
            prev = self.answered_callbacks.setdefault(method.callback_query_id, [])
            prev.append({"text": method.text, "show_alert": method.show_alert})
            self.calls.append({"method": "answer_callback_query", "text": method.text, "show_alert": method.show_alert})
            if len(prev) > 1:
                raise TelegramBadRequest(method=method, message="DOUBLE call.answer()")
            return True
        if mname == "AnswerPreCheckoutQuery":
            self.calls.append({"method": "answer_pre_checkout_query", "ok": method.ok, "error_message": method.error_message})
            return True
        self.calls.append({"method": mname})
        return True


class _InMemoryDB:
    def __init__(self) -> None:
        self.settings: dict[str, str] = {
            "require_sub": "0",
            "channel_id": "@test_channel",
            "channel_url": "https://t.me/test_channel",
            "use_custom_emoji": "0",
            "show_paid_section": "1",
            "show_profile_in_home": "1",
            "rub_per_usd": "95",
            "stars_per_usd": "77",
            "max_tx_rub": "10000",
            "enable_stars": "1",
            "enable_balance": "1",
            "enable_cryptobot": "0",
            "enable_platega": "0",
            "enable_trc20": "0",
            "enable_bep20": "0",
            "enable_binance_uid": "0",
            "ref_join_bonus": "1",
            "ref_first_buy_bonus": "10",
            "ref_repeat_buy_bonus": "2",
            "self_first_buy_bonus": "5",
            "self_repeat_buy_bonus": "2",
        }
        self.users: dict[int, dict[str, Any]] = {}
        self.categories: dict[int, dict[str, Any]] = {}
        self.items: dict[int, dict[str, Any]] = {}
        self.item_stock: list[dict[str, Any]] = []
        self.user_items: set[tuple[int, int]] = set()
        self.orders: dict[int, dict[str, Any]] = {}
        self.used_txs: dict[str, int] = {}
        self._seq = 0

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    async def get_all_settings(self) -> dict[str, str]:
        return dict(self.settings)

    async def get_setting(self, key: str, default: str = "") -> str:
        return self.settings.get(key, default)

    async def set_setting(self, key: str, value: str) -> None:
        self.settings[key] = value

    async def upsert_user(self, user_id: int, username: str = "", full_name: str = "", source_param: str = "", referrer_id: int | None = None) -> bool:
        if referrer_id == user_id or (referrer_id is not None and referrer_id not in self.users):
            referrer_id = None
        if user_id not in self.users:
            self.users[user_id] = {
                "user_id": user_id, "username": username, "full_name": full_name,
                "referred_by": referrer_id, "ref_rewarded": False,
                "balance_cents": 0, "bonus_stars": 0, "referrals_count": 0,
                "paid_orders_count": 0, "is_blocked": False,
            }
            return True
        self.users[user_id]["username"] = username
        self.users[user_id]["full_name"] = full_name
        return False

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        return self.users.get(user_id)

    async def set_user_blocked(self, user_id: int, is_blocked: bool) -> None:
        if user_id in self.users:
            self.users[user_id]["is_blocked"] = is_blocked

    async def get_all_active_user_ids(self) -> list[int]:
        return [uid for uid, u in self.users.items() if not u.get("is_blocked")]

    async def process_referral_join(self, user_id: int) -> dict[str, Any] | None:
        return None

    async def process_purchase_bonuses(self, buyer_id: int, order_id: int | None = None) -> dict[str, Any]:
        return {}

    async def create_category(self, title: str, section: str = "shop", is_active: bool = True) -> int:
        cid = self._next()
        self.categories[cid] = {"id": cid, "title": title, "section": section, "icon": "", "banner_photo_id": "", "is_active": is_active}
        return cid

    async def get_category(self, cat_id: int) -> dict[str, Any] | None:
        return self.categories.get(cat_id)

    async def create_item(self, **kw: Any) -> int:
        iid = self._next()
        self.items[iid] = {
            "id": iid, "category_id": kw.get("category_id"),
            "title": kw.get("title", "Item"), "description": kw.get("description", ""),
            "cover_photo_id": "", "icon_emoji_id": "", "content_text": kw.get("content_text", ""),
            "instruction_text": kw.get("instruction_text", ""), "file_id": "", "file_type": "",
            "attachments_json": "[]", "copy_snippet": "", "stock_mode": kw.get("stock_mode", "keys"),
            "is_paid": kw.get("is_paid", True), "price_usd_cents": kw.get("price_usd_cents", 0),
            "price_rub": kw.get("price_rub", 0), "price_stars": kw.get("price_stars", 0),
            "price_bonus_stars": kw.get("price_bonus_stars", 0), "bulk_discounts_json": "[]",
            "activation_url": kw.get("activation_url", ""), "guide_url": kw.get("guide_url", ""),
            "claims_count": 0, "is_active": kw.get("is_active", True), "sort_order": 0,
        }
        return iid

    async def get_item(self, item_id: int) -> dict[str, Any] | None:
        if item_id > INT32_MAX:
            raise OverflowError("int32 overflow")
        it = self.items.get(item_id)
        if not it:
            return None
        d = dict(it)
        d["stock_count"] = sum(1 for s in self.item_stock if s["item_id"] == item_id and not s["is_sold"])
        return d

    async def update_item_field(self, item_id: int, field: str, value: Any) -> None:
        if item_id in self.items:
            self.items[item_id][field] = value

    async def add_stock_items(self, item_id: int, lines: list[str]) -> tuple[int, int]:
        existing = {s["payload"] for s in self.item_stock if s["item_id"] == item_id}
        added = 0
        for ln in lines:
            if ln not in existing:
                self.item_stock.append({"id": self._next(), "item_id": item_id, "payload": ln, "is_sold": False, "sold_to_user_id": None, "order_id": None})
                existing.add(ln)
                added += 1
        avail = sum(1 for s in self.item_stock if s["item_id"] == item_id and not s["is_sold"])
        return added, avail

    async def has_access(self, user_id: int, item_id: int) -> bool:
        return (user_id, item_id) in self.user_items

    async def get_used_payment_tx_ids(self, tx_ids: list[str]) -> set[str]:
        return {t for t in tx_ids if t in self.used_txs}

    async def create_order(self, user_id: int, item_id: int | None, payment_method: str, amount: int, currency: str, quantity: int = 1, order_type: str = "item", **kw: Any) -> tuple[int, str]:
        oid = self._next()
        code = f"O{oid:03d}"
        self.orders[oid] = {
            "id": oid, "order_code": code, "order_type": order_type, "user_id": user_id,
            "item_id": item_id, "quantity": quantity, "payment_method": payment_method,
            "amount": amount, "currency": currency, "status": "pending", "delivery_status": "delivered",
            "delivered_payload": "", "external_invoice_id": kw.get("external_invoice_id", ""),
            "created_at": datetime.datetime.now(datetime.timezone.utc),
        }
        return oid, code

    async def get_order(self, order_id: int) -> dict[str, Any] | None:
        return self.orders.get(order_id)

    async def get_order_by_external_invoice_id(self, ext_id: str) -> dict[str, Any] | None:
        for o in self.orders.values():
            if o.get("external_invoice_id") == ext_id:
                return o
        return None

    async def complete_order_atomically(self, order_id: int) -> tuple[dict[str, Any] | None, list[str]]:
        o = self.orders.get(order_id)
        if not o or o["status"] != "pending":
            return None, []
        o["status"] = "paid"
        if o["order_type"] == "topup":
            self.users[o["user_id"]]["balance_cents"] += o["amount"]
            return dict(o), []
        it = self.items.get(o["item_id"])
        keys: list[str] = []
        if it and it["stock_mode"] in ("keys", "accounts", "links"):
            qty = max(1, int(o["quantity"] or 1))
            avail = [s for s in self.item_stock if s["item_id"] == it["id"] and not s["is_sold"]][:qty]
            for s in avail:
                s["is_sold"] = True
                s["sold_to_user_id"] = o["user_id"]
                s["order_id"] = order_id
                keys.append(s["payload"])
            o["delivery_status"] = "delivered" if len(keys) == qty else "waiting_codes"
            o["delivered_payload"] = encode_delivered_payload(keys) if o["delivery_status"] == "delivered" else ""
        else:
            self.user_items.add((o["user_id"], o["item_id"]))
        return dict(o), keys

    async def complete_order_with_tx(self, order_id: int, tx_id: str, provider: str) -> tuple[dict[str, Any] | None, list[str]]:
        o = self.orders.get(order_id)
        if not o or o["status"] != "pending" or tx_id in self.used_txs:
            return None, []
        self.used_txs[tx_id] = order_id
        return await self.complete_order_atomically(order_id)

    async def create_and_complete_stars_order(self, *, user_id: int, item_id: int | None, order_type: str, amount: int, currency: str, quantity: int, charge_id: str) -> tuple[dict[str, Any] | None, list[str], bool]:
        tx_id = f"stars:{charge_id}"
        if tx_id in self.used_txs:
            return None, [], True
        oid, _ = await self.create_order(user_id, item_id, "stars", amount, currency, quantity=quantity, order_type=order_type, external_invoice_id=tx_id)
        self.used_txs[tx_id] = oid
        comp, keys = await self.complete_order_atomically(oid)
        return comp, keys, False

    async def pay_with_balance(self, user_id: int, item_id: int, quantity: int, total_usd_cents: int) -> tuple[bool, str, dict[str, Any] | None]:
        if total_usd_cents <= 0:
            return False, "invalid_price", None
        u = self.users.get(user_id)
        it = self.items.get(item_id)
        if not u or not it or not it["is_active"] or not it["is_paid"]:
            return False, "unavailable", None
        if u["balance_cents"] < total_usd_cents:
            return False, f"insufficient:{u['balance_cents']}:{total_usd_cents}", None
        u["balance_cents"] -= total_usd_cents
        oid, code = await self.create_order(user_id, item_id, "balance", total_usd_cents, "USD_CENTS", quantity=quantity)
        comp, keys = await self.complete_order_atomically(oid)
        return True, "ok", {"order_id": oid, "order_code": code, "keys": keys, "delivery_status": comp["delivery_status"], "missing_count": 0}

    async def get_waiting_code_orders(self, item_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(o) for o in self.orders.values() if o["status"] == "paid" and o["delivery_status"] == "waiting_codes" and (item_id is None or o["item_id"] == item_id)][:limit]

    async def fulfill_waiting_orders_for_item(self, item_id: int) -> dict[str, Any]:
        return {"fulfilled": [], "still_waiting": [], "stock_left": sum(1 for s in self.item_stock if s["item_id"] == item_id and not s["is_sold"])}

    async def get_categories(self, section: str = "shop", only_with_active_items: bool = False, include_hidden: bool = False) -> list[dict[str, Any]]:
        return [dict(c) for c in self.categories.values() if c["section"] == section and (include_hidden or c["is_active"])]

    async def get_catalog_items(self, is_paid: bool = True, category_id: int | None = None, uncategorized_only: bool = False) -> list[dict[str, Any]]:
        return []

    async def get_stats(self) -> dict[str, Any]:
        return {"total_users": len(self.users), "active_users": len(self.users), "blocked_users": 0, "total_items": len(self.items), "paid_items": 0, "free_items": 0, "total_orders": len(self.orders), "paid_orders": 0, "pending_orders": 0, "total_referrals": 0, "total_bonus_circulation": 0, "top_items": []}


_upd_id = 0


def _mk_msg(uid: int, text: str | None = None, *, sticker: bool = False, document: Document | None = None, successful_payment: SuccessfulPayment | None = None) -> Update:
    global _upd_id
    _upd_id += 1
    kw: dict[str, Any] = {
        "message_id": _upd_id + 100,
        "date": datetime.datetime.now(datetime.timezone.utc),
        "chat": Chat(id=uid, type="private"),
        "from_user": User(id=uid, is_bot=False, first_name="U", username=f"u{uid}"),
    }
    if text is not None:
        kw["text"] = text
    if sticker:
        kw["sticker"] = Sticker(file_id="s1", file_unique_id="su1", type="regular", width=512, height=512, is_animated=False, is_video=False)
    if document is not None:
        kw["document"] = document
    if successful_payment is not None:
        kw["successful_payment"] = successful_payment
    return Update(update_id=_upd_id, message=Message(**kw))


def _mk_cb(uid: int, data: str) -> Update:
    global _upd_id
    _upd_id += 1
    msg = Message(
        message_id=_upd_id + 100,
        date=datetime.datetime.now(datetime.timezone.utc),
        chat=Chat(id=uid, type="private"),
        from_user=User(id=777000, is_bot=True, first_name="Bot", username="test_shop_bot"),
        text="Screen",
    )
    return Update(
        update_id=_upd_id,
        callback_query=CallbackQuery(
            id=f"q_{_upd_id}",
            from_user=User(id=uid, is_bot=False, first_name="U", username=f"u{uid}"),
            chat_instance=f"ci_{uid}",
            message=msg,
            data=data,
        ),
    )


def _mk_pcq(uid: int, payload: str, currency: str = "XTR", total_amount: int = 100) -> Update:
    global _upd_id
    _upd_id += 1
    return Update(
        update_id=_upd_id,
        pre_checkout_query=PreCheckoutQuery(
            id=f"p_{_upd_id}",
            from_user=User(id=uid, is_bot=False, first_name="U", username=f"u{uid}"),
            currency=currency,
            total_amount=total_amount,
            invoice_payload=payload,
        ),
    )


class ValidatorsUnitTests(unittest.TestCase):
    def test_numeric_parsers_reject_dirty_inputs(self) -> None:
        self.assertIsNone(parse_pos_int("0"))
        self.assertIsNone(parse_pos_int("-5"))
        self.assertIsNone(parse_pos_int("²"))
        self.assertIsNone(parse_pos_int("99999999999999999999"))
        self.assertEqual(parse_pos_int("42"), 42)
        self.assertEqual(parse_nonneg_int("0"), 0)
        self.assertIsNone(parse_nonneg_int("²"))
        self.assertIsNone(parse_signed_int32("--50"))
        self.assertEqual(parse_signed_int32("-50"), -50)
        self.assertIsNone(parse_finite_float("inf"))
        self.assertIsNone(parse_finite_float("nan"))
        self.assertIsNone(parse_finite_float("1e309"))
        self.assertIsNone(parse_usd_to_cents_safe("inf"))
        self.assertIsNone(_parse_usd_to_cents("inf"))
        self.assertEqual(parse_usd_to_cents_safe("2,50"), 250)

    def test_url_and_channel_normalization(self) -> None:
        self.assertTrue(is_valid_tg_url("https://t.me/test"))
        self.assertFalse(is_valid_tg_url("https://site.com /go"))
        self.assertFalse(is_valid_tg_url("javascript:alert(1)"))
        self.assertFalse(is_valid_tg_url("https://"))
        self.assertEqual(normalize_channel_url("@neuro_admin"), "https://t.me/neuro_admin")
        self.assertEqual(normalize_channel_url("t.me/neuro_admin"), "https://t.me/neuro_admin")
        self.assertIsNone(normalize_channel_url("not a url"))

    def test_bulk_discounts_russian_commas(self) -> None:
        parsed, err = parse_bulk_discounts_input("5:2,70, 10:2,30")
        self.assertEqual(err, "")
        self.assertEqual(parsed, [{"min_qty": 5, "price_cents": 270}, {"min_qty": 10, "price_cents": 230}])
        bad, err_bad = parse_bulk_discounts_input("1:5")
        self.assertIsNone(bad)
        self.assertTrue(err_bad)

    def test_decode_stock_bytes_bom_cp1251_binary(self) -> None:
        t_bom, e1 = decode_stock_bytes("\ufeffhttps://a.com/1\r\nhttps://a.com/2".encode("utf-8"))
        self.assertEqual(e1, "")
        assert t_bom is not None
        self.assertFalse(t_bom.startswith("\ufeff"))

        t_cp, e2 = decode_stock_bytes("логин:пароль".encode("cp1251"))
        self.assertEqual(e2, "")
        self.assertEqual(t_cp, "логин:пароль")

        t_bin, e3 = decode_stock_bytes(b"PK\x03\x04\x00\x00zipdata")
        self.assertIsNone(t_bin)
        self.assertTrue(e3)

    def test_ilike_escape_and_payload_roundtrip(self) -> None:
        self.assertEqual(escape_ilike(r"100%_test\x"), r"100\%\_test\\x")
        items = ["line1\nline2", "second\nblock"]
        enc = encode_delivered_payload(items)
        self.assertEqual(decode_delivered_payload(enc, quantity=2), items)
        self.assertEqual(decode_delivered_payload("acc:pass\nbackup:123", quantity=1), ["acc:pass\nbackup:123"])

    def test_icon_escaping_and_validation(self) -> None:
        ok_lt, _ = parse_icon_input("<3")
        self.assertFalse(ok_lt)
        ok_short_num, _ = parse_icon_input("12345")
        self.assertFalse(ok_short_num)
        self.assertEqual(item_icon_html({"icon_emoji_id": "<3", "is_paid": True}, use_ce=True), "&lt;3")
        self.assertEqual(category_icon_html({"icon": "<b>", "section": "shop"}, use_ce=True), "&lt;b&gt;")

    def test_split_html_text_preserves_balanced_tags(self) -> None:
        long_html = "<b>" + ("строка текста " * 400) + "</b>"
        chunks = split_html_text(long_html, limit=4096)
        self.assertGreaterEqual(len(chunks), 2)
        for ch in chunks:
            _StrictHTMLValidator().validate(ch)

    def test_keyboards_limits_and_order_filtering(self) -> None:
        many = [{"id": i, "title": f"Item {i}", "stock_mode": "unlimited", "is_paid": False} for i in range(1, 110)]
        kb = build_my_items_kb(many, [], use_ce=False)
        _validate_markup_strict(kb)

        topups = [{"id": i, "order_type": "topup", "delivered_payload": "", "order_code": f"T{i}"} for i in range(1, 12)]
        real = {"id": 99, "order_type": "item", "item_title": "Key", "delivered_payload": "K1", "order_code": "R1"}
        kb2 = build_my_items_kb([], topups + [real], use_ce=False)
        cbs = [b.callback_data for r in kb2.inline_keyboard for b in r]
        self.assertIn("order:view:99", cbs)

        # Invalid channel URL is skipped safely instead of raising BUTTON_URL_INVALID
        _validate_markup_strict(build_main_menu_kb(True, False, "@bad_url", use_ce=False))
        _validate_markup_strict(build_sub_gate_kb("bad url", use_ce=False))
        _validate_markup_strict(build_invoice_kb(1, "   ", "   ", pay_url="bad url", use_ce=False))

    def test_safe_truncate_btn_title_preserves_price_suffix(self) -> None:
        res = safe_truncate_btn_title("Очень длинное название подписки ChatGPT Plus Pro Ultimate Max", " • 500 ₽ (3 шт.)", max_len=60)
        self.assertLessEqual(len(res), 60)
        self.assertTrue(res.endswith(" • 500 ₽ (3 шт.)"))


class DatabaseContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_pay_with_balance_rejects_nonpositive_without_clamping(self) -> None:
        db = Database("postgresql://mock")
        ok, status, info = await db.pay_with_balance(1, 1, 1, 0)
        self.assertFalse(ok)
        self.assertEqual(status, "invalid_price")
        self.assertIsNone(info)

    async def test_upsert_user_sql_does_not_overwrite_referred_by(self) -> None:
        db = Database("postgresql://mock")
        pool = MagicMock()
        pool.fetchval = AsyncMock(return_value=1)
        pool.fetchrow = AsyncMock(return_value={"is_new": False})
        db.pool = pool
        await db.upsert_user(100, "u", "User", referrer_id=200)
        sql = pool.fetchrow.call_args[0][0]
        self.assertNotIn("COALESCE(users.referred_by", sql)

    async def test_add_stock_items_dedup_checks_sold_rows_too(self) -> None:
        db = Database("postgresql://mock")
        conn = MagicMock()
        conn.transaction.return_value.__aenter__ = AsyncMock(return_value=None)
        conn.transaction.return_value.__aexit__ = AsyncMock(return_value=None)
        conn.execute = AsyncMock()
        conn.executemany = AsyncMock()
        conn.fetch = AsyncMock(return_value=[{"payload": "SOLD-KEY"}])
        conn.fetchval = AsyncMock(return_value=0)
        pool = MagicMock()
        pool.acquire.return_value.__aenter__ = AsyncMock(return_value=conn)
        pool.acquire.return_value.__aexit__ = AsyncMock(return_value=None)
        db.pool = pool
        added, _ = await db.add_stock_items(1, ["SOLD-KEY"])
        self.assertEqual(added, 0)
        dedup_sql = conn.fetch.call_args[0][0]
        self.assertNotIn("is_sold = FALSE", dedup_sql)


class SecurityAndE2EDispatcherTests(unittest.IsolatedAsyncioTestCase):
    def _build_app(self):
        db = _InMemoryDB()
        bot = _StrictMockBot()
        cfg = Config(bot_token="123:TOK", admin_ids=[1], database_url="postgresql://mock")
        dp = Dispatcher(storage=MemoryStorage())
        errors: list[Exception] = []

        @dp.errors()
        async def _err(event: Any) -> bool:
            errors.append(event.exception)
            return True

        dp.include_router(setup_admin_router(cfg, db))  # type: ignore[arg-type]
        dp.include_router(setup_payments_router(cfg, db))  # type: ignore[arg-type]
        dp.include_router(setup_user_router(cfg, db))  # type: ignore[arg-type]
        return db, bot, cfg, dp, errors

    async def test_pay_balance_exploit_and_digital_overcharge_blocked(self) -> None:
        db, bot, cfg, dp, errs = self._build_app()
        await db.upsert_user(500)
        db.users[500]["balance_cents"] = 10000
        bonus_id = await db.create_item(title="Bonus VIP", stock_mode="keys", is_paid=False, price_bonus_stars=50)
        await db.add_stock_items(bonus_id, ["VIP-1"])
        free_id = await db.create_item(title="Free Guide", stock_mode="unlimited", is_paid=False)
        dig_id = await db.create_item(title="Digital Pack", stock_mode="digital", is_paid=True, price_usd_cents=1000)

        await dp.feed_update(bot, _mk_cb(500, f"pay:balance:{bonus_id}:1"))
        await dp.feed_update(bot, _mk_cb(500, f"pay:balance:{free_id}:1"))
        self.assertEqual(db.users[500]["balance_cents"], 10000)

        # Digital qty=5 must be clamped to qty=1 ($10, not $50)
        await dp.feed_update(bot, _mk_cb(500, f"pay:balance:{dig_id}:5"))
        self.assertEqual(db.users[500]["balance_cents"], 9000)
        # Re-buying already-owned digital item is rejected
        await dp.feed_update(bot, _mk_cb(500, f"pay:balance:{dig_id}:1"))
        self.assertEqual(db.users[500]["balance_cents"], 9000)
        self.assertEqual(errs, [])

    async def test_stars_precheckout_validation_and_idempotency(self) -> None:
        db, bot, cfg, dp, errs = self._build_app()
        await db.upsert_user(600)
        iid = await db.create_item(title="Sub", stock_mode="keys", is_paid=True, price_usd_cents=1000, price_stars=770)
        await db.add_stock_items(iid, ["K1", "K2"])

        # Bad currency, bad amount, bad payload -> all rejected
        for upd in (
            _mk_pcq(600, f"stars_item:{iid}:1:600", currency="USD", total_amount=770),
            _mk_pcq(600, f"stars_item:{iid}:1:600", currency="XTR", total_amount=1),
            _mk_pcq(600, f"stars_item:{iid}:1:999", currency="XTR", total_amount=770),
            _mk_pcq(600, "garbage", currency="XTR", total_amount=1),
        ):
            bot.calls.clear()
            await dp.feed_update(bot, upd)
            ans = [c for c in bot.calls if c["method"] == "answer_pre_checkout_query"]
            self.assertEqual(len(ans), 1)
            self.assertFalse(ans[0]["ok"])

        # Valid pre_checkout -> ok=True
        bot.calls.clear()
        await dp.feed_update(bot, _mk_pcq(600, f"stars_item:{iid}:1:600", currency="XTR", total_amount=770))
        self.assertTrue([c for c in bot.calls if c["method"] == "answer_pre_checkout_query"][0]["ok"])

        # Duplicate successful_payment -> delivers only 1 key
        sp = SuccessfulPayment(currency="XTR", total_amount=770, invoice_payload=f"stars_item:{iid}:1:600", telegram_payment_charge_id="chg_1", provider_payment_charge_id="p1")
        await dp.feed_update(bot, _mk_msg(600, successful_payment=sp))
        await dp.feed_update(bot, _mk_msg(600, successful_payment=sp))
        sold = [s for s in db.item_stock if s["sold_to_user_id"] == 600]
        self.assertEqual(len(sold), 1)
        self.assertEqual(errs, [])

    async def test_admin_fsm_traps_and_dirty_uploads(self) -> None:
        db, bot, cfg, dp, errs = self._build_app()
        iid = await db.create_item(title="Original", description="Keep me", stock_mode="links", is_paid=True, price_usd_cents=500)

        # /start mid-reply_user does NOT send /start to customer 400
        await dp.feed_update(bot, _mk_cb(1, "adm:reply:400"))
        bot.calls.clear()
        await dp.feed_update(bot, _mk_msg(1, "/start"))
        self.assertEqual([c for c in bot.calls if c.get("chat_id") == 400], [])

        # Sticker mid-edit description does NOT wipe description
        await dp.feed_update(bot, _mk_cb(1, f"adm:item_edit:{iid}:description"))
        await dp.feed_update(bot, _mk_msg(1, sticker=True))
        self.assertEqual(db.items[iid]["description"], "Keep me")

        # Title '-' rejected
        await dp.feed_update(bot, _mk_cb(1, f"adm:item_edit:{iid}:title"))
        await dp.feed_update(bot, _mk_msg(1, "-"))
        self.assertEqual(db.items[iid]["title"], "Original")

        # channel_url '@mychan' normalized and /start does NOT crash
        await dp.feed_update(bot, _mk_cb(1, "adm:set_edit:channel_url"))
        await dp.feed_update(bot, _mk_msg(1, "@mychan"))
        self.assertEqual(db.settings["channel_url"], "https://t.me/mychan")
        await dp.feed_update(bot, _mk_msg(200, "/start"))
        self.assertEqual(errs, [])

        # BOM .txt upload cleaned, binary rejected
        bot.files["f_bom"] = "\ufeffhttps://ok.example.com/1".encode("utf-8")
        await dp.feed_update(bot, _mk_cb(1, f"adm:stock_add:{iid}"))
        await dp.feed_update(bot, _mk_msg(1, document=Document(file_id="f_bom", file_unique_id="u1", file_name="a.txt")))
        self.assertEqual(db.item_stock[0]["payload"], "https://ok.example.com/1")

        bot.files["f_zip"] = b"PK\x03\x04\x00\x00bad"
        await dp.feed_update(bot, _mk_cb(1, f"adm:stock_add:{iid}"))
        await dp.feed_update(bot, _mk_msg(1, document=Document(file_id="f_zip", file_unique_id="u2", file_name="a.zip")))
        self.assertEqual(len(db.item_stock), 1)
        self.assertEqual(errs, [])

    async def test_platega_fail_closed_and_binance_network_filter(self) -> None:
        self.assertFalse(_platega_amount_matches(5000, 0.01, "USDT"))
        self.assertFalse(_platega_amount_matches(5000, "not_num", "RUB"))
        self.assertFalse(_platega_amount_matches(5000, None, "RUB"))
        self.assertTrue(_platega_amount_matches(5000, 5000, "RUB"))
        self.assertTrue(_platega_amount_matches(950, 10.0, "USDT", expected_usd_cents=1000))

        # Late webhook on expired order -> 200 OK + admin alert (no HTTP 500!)
        db = _InMemoryDB()
        bot = _StrictMockBot()
        cfg = Config(bot_token="t", admin_ids=[1], database_url="u", platega_merchant_id="M", platega_api_secret="S")
        await db.upsert_user(700)
        iid = await db.create_item(title="P", stock_mode="keys", is_paid=True, price_rub=500)
        oid, _ = await db.create_order(700, iid, "platega", 500, "RUB", external_invoice_id="tx_late")
        db.orders[oid]["status"] = "expired"
        req = MagicMock()
        req.headers = {"X-MerchantId": "M", "X-Secret": "S"}
        req.read = AsyncMock(return_value=json.dumps({"id": "tx_late", "status": "CONFIRMED", "amount": 500, "currency": "RUB"}).encode())
        with patch("app.services.platega_service.PlategaClient.get_transaction", new=AsyncMock(return_value={"status": "CONFIRMED", "paymentDetails": {"amount": 500, "currency": "RUB"}})):
            resp = await handle_platega_webhook(req, bot, db, cfg)  # type: ignore[arg-type]
        self.assertEqual(resp.status, 200)
        self.assertTrue(any(c.get("chat_id") == 1 for c in bot.calls))

        # BinanceClient.get_deposit_usdt('BSC') filters out TRX deposit
        bc = BinanceClient("k", "s")
        with patch.object(bc, "_signed_get", new=AsyncMock(return_value=[{"status": 1, "coin": "USDT", "network": "TRX", "amount": "5.042", "txId": "t1", "insertTime": 1700000000000}])):
            self.assertEqual(await bc.get_deposit_usdt("BSC", 1699999000000), [])

    async def test_waiting_delivery_retries_flood_and_marks_blocked(self) -> None:
        db = _InMemoryDB()
        bot = _StrictMockBot()
        await db.upsert_user(801)
        await db.upsert_user(802)
        bot.blocked_users.add(801)
        bot.retry_after_users[802] = 1
        item = {"id": 1, "title": "Keys", "stock_mode": "keys", "is_paid": True}
        entries = [
            {"order": {"id": 1, "order_code": "A1", "user_id": 801, "quantity": 1, "order_type": "item", "payment_method": "stars"}, "keys": ["K1"]},
            {"order": {"id": 2, "order_code": "A2", "user_id": 802, "quantity": 1, "order_type": "item", "payment_method": "stars"}, "keys": ["K2"]},
        ]
        sent, errs = await deliver_fulfilled_waiting_orders(bot, item, entries, db=db, use_ce=False)  # type: ignore[arg-type]
        self.assertEqual(sent, 1)
        self.assertEqual(len(errs), 1)
        self.assertTrue(db.users[801]["is_blocked"])


if __name__ == "__main__":
    unittest.main()
