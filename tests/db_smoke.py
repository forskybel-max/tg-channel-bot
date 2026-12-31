import asyncio
import os
import sys

from app.database import Database

DB_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://postgres:test@localhost:55432/postgres",
)


async def run_smoke() -> None:
    db = Database(DB_URL)
    await db.connect()
    try:
        # 1. Идемпотентность init_schema
        await db.init_schema()
        await db.init_schema()

        # 2. Шаблон категорий магазина
        created_first = await db.seed_ai_categories()
        assert created_first == 9, f"Expected 9 seeded categories, got {created_first}"
        created_second = await db.seed_ai_categories()
        assert created_second == 0, f"Expected 0 on second seed, got {created_second}"

        cats = await db.get_categories(section="shop", include_hidden=True)
        assert len(cats) == 9
        first_id, second_id = cats[0]["id"], cats[1]["id"]

        # 3. Перемещение категорий
        moved = await db.move_category(second_id, -1)
        assert moved is True
        cats_after = await db.get_categories(section="shop", include_hidden=True)
        assert cats_after[0]["id"] == second_id and cats_after[1]["id"] == first_id

        # 4. Пользователь
        await db.upsert_user(user_id=999001, username="tester", full_name="Test User")

        # 5. Создание товаров всех 4 платных типов
        keys_id = await db.create_item(
            title="ChatGPT Plus CDK",
            stock_mode="keys",
            is_paid=True,
            price_usd_cents=500,
        )
        added_k, _ = await db.add_stock_items(keys_id, ["KEY-001", "KEY-002"])
        assert added_k == 2

        links_id = await db.create_item(
            title="Claude Pro Invite",
            stock_mode="links",
            is_paid=True,
            price_usd_cents=700,
        )
        added_l, _ = await db.add_stock_items(links_id, ["https://claude.ai/inv/abc"])
        assert added_l == 1

        digital_id = await db.create_item(
            title="Gemini Prompt Pack PDF",
            content_text="https://example.com/prompts.pdf",
            stock_mode="digital",
            is_paid=True,
            price_usd_cents=200,
        )

        acc_id = await db.create_item(
            title="Perplexity Pro Account",
            stock_mode="accounts",
            is_paid=True,
            price_usd_cents=600,
        )

        # 6. Оплата и атомарная выдача
        # keys qty=2 -> delivered с 2 ключами
        o_k, _ = await db.create_order(999001, keys_id, "stars", 100, "XTR", quantity=2)
        ord_k, del_k = await db.complete_order_atomically(o_k)
        assert ord_k and ord_k["delivery_status"] == "delivered", ord_k
        assert del_k == ["KEY-001", "KEY-002"], del_k

        # links qty=1 -> delivered с 1 ссылкой
        o_l, _ = await db.create_order(999001, links_id, "stars", 100, "XTR", quantity=1)
        ord_l, del_l = await db.complete_order_atomically(o_l)
        assert ord_l and ord_l["delivery_status"] == "delivered", ord_l
        assert del_l == ["https://claude.ai/inv/abc"], del_l

        # digital qty=1 -> delivered, склад не тронут
        o_d, _ = await db.create_order(999001, digital_id, "stars", 50, "XTR", quantity=1)
        ord_d, del_d = await db.complete_order_atomically(o_d)
        assert ord_d and ord_d["delivery_status"] == "delivered", ord_d
        assert del_d == [], del_d
        assert await db.has_access(999001, digital_id) is True

        # accounts qty=1 (0 на складе) -> waiting_codes
        o_a, _ = await db.create_order(999001, acc_id, "stars", 100, "XTR", quantity=1)
        ord_a, del_a = await db.complete_order_atomically(o_a)
        assert ord_a and ord_a["delivery_status"] == "waiting_codes", ord_a
        assert ord_a["missing_count"] == 1
        assert del_a == []

        # 7. Повторный init_schema не ломает links / digital
        await db.init_schema()
        links_reloaded = await db.get_item(links_id)
        digital_reloaded = await db.get_item(digital_id)
        assert links_reloaded and links_reloaded["stock_mode"] == "links", links_reloaded
        assert digital_reloaded and digital_reloaded["stock_mode"] == "digital", digital_reloaded

        # 8. Авторазбор товаров по ключевым словам
        assigned = await db.auto_assign_items_by_keywords()
        assert assigned == 4, f"Expected 4 auto-assigned items, got {assigned}"

        # 9. Дублирование товара
        dup_id = await db.duplicate_item(digital_id)
        assert dup_id is not None
        dup = await db.get_item(dup_id)
        assert dup and dup["is_active"] is False and dup["stock_mode"] == "digital"
        assert "(копия)" in dup["title"]

        # 10. Админская пагинация и поиск
        page_rows, total = await db.get_items_admin_page(offset=0, limit=2)
        assert total == 5 and len(page_rows) == 2

        by_id_rows, by_id_total = await db.get_items_admin_page(query=str(links_id))
        assert by_id_total == 1 and by_id_rows[0]["id"] == links_id

        # 11. Пользовательский поиск по каталогу (только активные!)
        found = await db.search_catalog_items("Gemini")
        assert len(found) == 1 and found[0]["id"] == digital_id

        # 12. Начисление бонусов только после фактической выдачи и откат при отмене
        await db.upsert_user(user_id=999002, username="buyer2", full_name="Buyer Two")
        # Пока заказ o_a2 в waiting_codes — бонусы НЕ начисляются
        o_a2, _ = await db.create_order(999002, acc_id, "stars", 100, "XTR", quantity=1)
        ord_a2, _ = await db.complete_order_atomically(o_a2)
        assert ord_a2 and ord_a2["delivery_status"] == "waiting_codes"
        res_wait = await db.process_purchase_bonuses(999002, order_id=o_a2)
        assert res_wait == {}, f"Expected no bonus on waiting_codes, got {res_wait}"

        # Пополняем склад (2 аккаунта для o_a и o_a2) -> заказы переходят в delivered
        await db.add_stock_items(acc_id, ["acc1:pass1", "acc2:pass2"])
        ful = await db.fulfill_waiting_orders_for_item(acc_id)
        assert len(ful["fulfilled"]) == 2

        # Теперь бонус за 1-ю покупку начисляется (+20) и идемпотентен при повторе
        res_deliv = await db.process_purchase_bonuses(999002, order_id=o_a2)
        assert res_deliv.get("buyer_bonus") == 20
        res_dup = await db.process_purchase_bonuses(999002, order_id=o_a2)
        assert res_dup == {}

        # Вторая покупка (+5 -> итого 25, paid_orders_count=2)
        o_d2, _ = await db.create_order(999002, digital_id, "stars", 50, "XTR", quantity=1)
        await db.complete_order_atomically(o_d2)
        res_second = await db.process_purchase_bonuses(999002, order_id=o_d2)
        assert res_second.get("buyer_bonus") == 5
        u2 = await db.get_user(999002)
        assert u2 and u2["bonus_stars"] == 25 and u2["paid_orders_count"] == 2

        # Отмена ПЕРВОГО заказа оставляет покупателю 20 бонусов за оставшуюся 1 покупку (снимает 5)
        ref1 = await db.refund_waiting_order(o_a2, admin_id=1, allow_delivered=True)
        assert ref1 and ref1["revoked_bonuses"]["buyer_clawback"] == 5
        u2_after1 = await db.get_user(999002)
        assert u2_after1 and u2_after1["bonus_stars"] == 20 and u2_after1["paid_orders_count"] == 1

        # Отмена оставшегося заказа снимает последние 20 бонусов -> 0 бонусов, 0 покупок
        ref2 = await db.refund_waiting_order(o_d2, admin_id=1, allow_delivered=True)
        assert ref2 and ref2["revoked_bonuses"]["buyer_clawback"] == 20
        u2_after2 = await db.get_user(999002)
        assert u2_after2 and u2_after2["bonus_stars"] == 0 and u2_after2["paid_orders_count"] == 0

        print("DB SMOKE TESTS PASSED!")
    finally:
        await db.close()


if __name__ == "__main__":
    try:
        asyncio.run(run_smoke())
    except Exception as exc:
        print(f"DB SMOKE FAILED: {exc}", file=sys.stderr)
        raise
