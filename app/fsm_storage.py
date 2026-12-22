import json
from collections.abc import Mapping
from typing import Any

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey

from app.database import Database


def _storage_key_str(key: StorageKey) -> str:
    return (
        f"{key.bot_id}:{key.chat_id}:{key.user_id}:"
        f"{key.thread_id or ''}:{key.business_connection_id or ''}:{key.destiny}"
    )


class PostgresFSMStorage(BaseStorage):
    """Персистентное FSM-хранилище в PostgreSQL (переживает перезапуски и деплои)."""

    def __init__(self, db: Database):
        self.db = db

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        pool = self.db._require_pool()
        sk = _storage_key_str(key)
        state_val = state.state if isinstance(state, State) else state
        if state_val is None:
            await pool.execute(
                """
                UPDATE bot_fsm_states
                SET state = NULL, updated_at = NOW()
                WHERE storage_key = $1
                """,
                sk,
            )
            await pool.execute(
                """
                DELETE FROM bot_fsm_states
                WHERE storage_key = $1 AND state IS NULL AND data = '{}'::jsonb
                """,
                sk,
            )
            return

        await pool.execute(
            """
            INSERT INTO bot_fsm_states (storage_key, state, data, updated_at)
            VALUES ($1, $2, '{}'::jsonb, NOW())
            ON CONFLICT (storage_key) DO UPDATE
            SET state = EXCLUDED.state, updated_at = NOW()
            """,
            sk,
            str(state_val),
        )

    async def get_state(self, key: StorageKey) -> str | None:
        pool = self.db._require_pool()
        sk = _storage_key_str(key)
        val = await pool.fetchval(
            "SELECT state FROM bot_fsm_states WHERE storage_key = $1",
            sk,
        )
        return str(val) if val is not None else None

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        pool = self.db._require_pool()
        sk = _storage_key_str(key)
        clean = dict(data) if data else {}
        if not clean:
            await pool.execute(
                """
                UPDATE bot_fsm_states
                SET data = '{}'::jsonb, updated_at = NOW()
                WHERE storage_key = $1
                """,
                sk,
            )
            await pool.execute(
                """
                DELETE FROM bot_fsm_states
                WHERE storage_key = $1 AND state IS NULL AND data = '{}'::jsonb
                """,
                sk,
            )
            return

        raw_json = json.dumps(clean, ensure_ascii=False, default=str)
        await pool.execute(
            """
            INSERT INTO bot_fsm_states (storage_key, state, data, updated_at)
            VALUES ($1, NULL, $2::jsonb, NOW())
            ON CONFLICT (storage_key) DO UPDATE
            SET data = EXCLUDED.data, updated_at = NOW()
            """,
            sk,
            raw_json,
        )

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        pool = self.db._require_pool()
        sk = _storage_key_str(key)
        raw = await pool.fetchval(
            "SELECT data FROM bot_fsm_states WHERE storage_key = $1",
            sk,
        )
        if not raw:
            return {}
        if isinstance(raw, dict):
            return dict(raw)
        try:
            parsed = json.loads(raw)
            return dict(parsed) if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    async def close(self) -> None:
        # Пул БД закрывается централизованно в main.py
        return None
