"""Persistent SQLite store for Collector v2 (App-first rooms, bills, portions, SBP, settlements)."""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from pathlib import Path
import re
import secrets
import sqlite3
from time import time

from .splits import apply_adjustment, compute_items_shares, pairwise_debts, simplify_debts, split_equal, split_weighted
from .types import Item, Receipt

MAX_TOTAL = 9_999_999_999  # up to 99,999,999.99 RUB in kopecks
MAX_ITEMS = 250
_CTRL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def _clean_text(value: str, *, field: str, min_len: int = 1, max_len: int = 80) -> str:
    if not isinstance(value, str):
        raise ValueError(f"Проверьте поле «{field}».")
    cleaned = " ".join(value.split())
    if len(cleaned) < min_len or len(cleaned) > max_len or _CTRL.search(cleaned):
        raise ValueError(f"Поле «{field}» должно быть длиной от {min_len} до {max_len} символов.")
    return cleaned


def _valid_amount(value: int, *, allow_zero: bool = False, allow_negative: bool = False) -> int:
    if type(value) is not int:
        raise ValueError("Сумма должна быть целым числом копеек.")
    low = -MAX_TOTAL if allow_negative else (0 if allow_zero else 1)
    if not low <= value <= MAX_TOTAL:
        raise ValueError("Сумма выходит за допустимые пределы.")
    return value


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path))
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def close(self) -> None:
        self.db.close()

    def _init_schema(self) -> None:
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                username TEXT,
                sbp_phone TEXT NOT NULL DEFAULT '',
                sbp_bank TEXT NOT NULL DEFAULT '',
                sbp_note TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rooms (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                invite_code TEXT NOT NULL UNIQUE,
                simplify_debts INTEGER NOT NULL DEFAULT 1,
                linked_chat_id INTEGER UNIQUE,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS room_members (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                user_id INTEGER REFERENCES users(id),
                display_name TEXT NOT NULL,
                is_guest INTEGER NOT NULL DEFAULT 0,
                joined_at INTEGER NOT NULL,
                UNIQUE(room_id, user_id)
            );
            CREATE INDEX IF NOT EXISTS idx_room_members_room ON room_members(room_id);
            CREATE INDEX IF NOT EXISTS idx_room_members_user ON room_members(user_id);

            CREATE TABLE IF NOT EXISTS bills (
                id TEXT PRIMARY KEY,
                room_id TEXT REFERENCES rooms(id) ON DELETE CASCADE,
                kind TEXT NOT NULL CHECK(kind IN ('expense', 'receipt')),
                status TEXT NOT NULL CHECK(status IN ('draft', 'committed', 'deleted')),
                title TEXT NOT NULL,
                payer_member_id INTEGER REFERENCES room_members(id),
                split_mode TEXT NOT NULL CHECK(split_mode IN ('equal', 'exact', 'shares', 'items')),
                subtotal INTEGER NOT NULL DEFAULT 0,
                adjustment_amount INTEGER NOT NULL DEFAULT 0,
                adjustment_label TEXT NOT NULL DEFAULT '',
                total INTEGER NOT NULL DEFAULT 0,
                receipt_hash TEXT,
                source_kind TEXT NOT NULL DEFAULT 'manual',
                photo_path TEXT,
                revision INTEGER NOT NULL DEFAULT 1,
                struct_version INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER NOT NULL REFERENCES users(id),
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                committed_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_bills_room_status ON bills(room_id, status, updated_at DESC);
            CREATE INDEX IF NOT EXISTS idx_bills_creator_orphan ON bills(created_by, room_id, status);

            CREATE TABLE IF NOT EXISTS bill_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bill_id TEXT NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                name TEXT NOT NULL,
                note TEXT,
                amount INTEGER NOT NULL CHECK(amount >= 0),
                quantity INTEGER,
                unit_price INTEGER,
                issue TEXT,
                dropped INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_bill_items_bill ON bill_items(bill_id, position);

            CREATE TABLE IF NOT EXISTS item_claims (
                item_id INTEGER NOT NULL REFERENCES bill_items(id) ON DELETE CASCADE,
                member_id INTEGER NOT NULL REFERENCES room_members(id) ON DELETE CASCADE,
                weight INTEGER NOT NULL DEFAULT 1 CHECK(weight > 0),
                PRIMARY KEY(item_id, member_id)
            );

            CREATE TABLE IF NOT EXISTS bill_splits (
                bill_id TEXT NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
                member_id INTEGER NOT NULL REFERENCES room_members(id) ON DELETE CASCADE,
                share_weight INTEGER NOT NULL DEFAULT 1 CHECK(share_weight > 0),
                exact_amount INTEGER,
                computed_amount INTEGER NOT NULL DEFAULT 0 CHECK(computed_amount >= 0),
                PRIMARY KEY(bill_id, member_id)
            );

            CREATE TABLE IF NOT EXISTS settlements (
                id TEXT PRIMARY KEY,
                room_id TEXT NOT NULL REFERENCES rooms(id) ON DELETE CASCADE,
                from_member_id INTEGER NOT NULL REFERENCES room_members(id),
                to_member_id INTEGER NOT NULL REFERENCES room_members(id),
                amount INTEGER NOT NULL CHECK(amount > 0),
                status TEXT NOT NULL CHECK(status IN ('pending', 'confirmed', 'rejected', 'deleted')),
                note TEXT NOT NULL DEFAULT '',
                initiated_by INTEGER NOT NULL REFERENCES users(id),
                created_at INTEGER NOT NULL,
                confirmed_at INTEGER
            );
            CREATE INDEX IF NOT EXISTS idx_settlements_room ON settlements(room_id, status, created_at DESC);

            CREATE TABLE IF NOT EXISTS fns_quota (
                day TEXT PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0
            );
        """)

    # ── Users & SBP ──────────────────────────────────────────────────────

    def upsert_user(self, user_id: int, name: str, username: str | None = None) -> dict:
        clean_name = " ".join((name or "").split())[:40] or f"User {user_id}"
        clean_username = (username or "").lstrip("@").strip()[:64] or None
        now = int(time())
        with self.db:
            self.db.execute(
                """
                INSERT INTO users(id, name, username, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    username = excluded.username,
                    updated_at = excluded.updated_at
                """,
                (user_id, clean_name, clean_username, now, now),
            )
            # Keep display_name fresh on non-guest memberships if it matched old name or just keep user profile.
        return self.get_user(user_id)

    def get_user(self, user_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "name": row["name"],
            "username": row["username"],
            "sbp": {
                "phone": row["sbp_phone"],
                "bank": row["sbp_bank"],
                "note": row["sbp_note"],
            },
        }

    def update_sbp(self, user_id: int, phone: str, bank: str, note: str = "") -> dict:
        clean_phone = _clean_text(phone, field="Телефон СБП", min_len=0, max_len=32) if phone.strip() else ""
        clean_bank = _clean_text(bank, field="Банк", min_len=0, max_len=40) if bank.strip() else ""
        clean_note = _clean_text(note, field="Комментарий", min_len=0, max_len=80) if note.strip() else ""
        now = int(time())
        with self.db:
            self.db.execute(
                "UPDATE users SET sbp_phone=?, sbp_bank=?, sbp_note=?, updated_at=? WHERE id=?",
                (clean_phone, clean_bank, clean_note, now, user_id),
            )
        return self.get_user(user_id)

    # ── Rooms, Members & Guests ──────────────────────────────────────────

    def create_room(self, creator_user_id: int, title: str) -> dict:
        clean_title = _clean_text(title, field="Название комнаты", min_len=1, max_len=60)
        user = self.get_user(creator_user_id)
        if not user:
            raise ValueError("Пользователь не найден.")
        room_id = "r_" + secrets.token_hex(6)
        invite_code = secrets.token_urlsafe(8).replace("-", "").replace("_", "")[:10]
        now = int(time())
        with self.db:
            self.db.execute(
                "INSERT INTO rooms(id, title, invite_code, simplify_debts, created_by, created_at) "
                "VALUES(?, ?, ?, 1, ?, ?)",
                (room_id, clean_title, invite_code, creator_user_id, now),
            )
            self.db.execute(
                "INSERT INTO room_members(room_id, user_id, display_name, is_guest, joined_at) "
                "VALUES(?, ?, ?, 0, ?)",
                (room_id, creator_user_id, user["name"], now),
            )
        return self.get_room(room_id)

    def get_room(self, room_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM rooms WHERE id=?", (room_id,)).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "title": row["title"],
            "inviteCode": row["invite_code"],
            "simplifyDebts": bool(row["simplify_debts"]),
            "linkedChatId": row["linked_chat_id"],
            "createdBy": row["created_by"],
            "createdAt": row["created_at"],
        }

    def get_room_by_invite(self, invite_code: str) -> dict | None:
        row = self.db.execute("SELECT id FROM rooms WHERE invite_code=?", (invite_code.strip(),)).fetchone()
        return self.get_room(row["id"]) if row else None

    def get_room_by_chat(self, chat_id: int) -> dict | None:
        row = self.db.execute("SELECT id FROM rooms WHERE linked_chat_id=?", (chat_id,)).fetchone()
        return self.get_room(row["id"]) if row else None

    def update_room(
        self,
        room_id: str,
        *,
        title: str | None = None,
        simplify_debts: bool | None = None,
        linked_chat_id: int | None | object = ...,
    ) -> dict:
        room = self.get_room(room_id)
        if not room:
            raise ValueError("Комната не найдена.")
        updates, params = [], []
        if title is not None:
            updates.append("title=?")
            params.append(_clean_text(title, field="Название комнаты", min_len=1, max_len=60))
        if simplify_debts is not None:
            updates.append("simplify_debts=?")
            params.append(1 if simplify_debts else 0)
        if linked_chat_id is not ...:
            updates.append("linked_chat_id=?")
            params.append(linked_chat_id)
        if updates:
            params.append(room_id)
            with self.db:
                if linked_chat_id is not ... and linked_chat_id is not None:
                    self.db.execute("UPDATE rooms SET linked_chat_id=NULL WHERE linked_chat_id=?", (linked_chat_id,))
                self.db.execute(f"UPDATE rooms SET {', '.join(updates)} WHERE id=?", params)
        return self.get_room(room_id)

    def room_members(self, room_id: str) -> list[dict]:
        rows = self.db.execute(
            """
            SELECT m.id, m.user_id, m.display_name, m.is_guest, m.joined_at,
                   u.username, u.sbp_phone, u.sbp_bank, u.sbp_note
            FROM room_members m
            LEFT JOIN users u ON u.id = m.user_id
            WHERE m.room_id=?
            ORDER BY m.is_guest ASC, m.id ASC
            """,
            (room_id,),
        ).fetchall()
        return [
            {
                "id": r["id"],
                "userId": r["user_id"],
                "name": r["display_name"],
                "isGuest": bool(r["is_guest"]),
                "username": r["username"],
                "sbp": {
                    "phone": r["sbp_phone"] or "",
                    "bank": r["sbp_bank"] or "",
                    "note": r["sbp_note"] or "",
                },
            }
            for r in rows
        ]

    def get_member_id(self, room_id: str, user_id: int) -> int | None:
        row = self.db.execute(
            "SELECT id FROM room_members WHERE room_id=? AND user_id=?",
            (room_id, user_id),
        ).fetchone()
        return int(row["id"]) if row else None

    def ensure_member(self, room_id: str, user_id: int) -> int:
        mid = self.get_member_id(room_id, user_id)
        if mid is None:
            raise PermissionError("Вы не состоите в этой комнате.")
        return mid

    def join_room(
        self,
        room_id: str,
        user_id: int,
        name: str,
        username: str | None = None,
        *,
        claim_guest_id: int | None = None,
    ) -> dict:
        room = self.get_room(room_id)
        if not room:
            raise ValueError("Комната не найдена.")
        user = self.upsert_user(user_id, name, username)
        existing = self.get_member_id(room_id, user_id)
        if existing is not None:
            return {"room": room, "memberId": existing, "alreadyMember": True}
        now = int(time())
        with self.db:
            if claim_guest_id is not None:
                cur = self.db.execute(
                    "UPDATE room_members SET user_id=?, is_guest=0, display_name=? "
                    "WHERE id=? AND room_id=? AND is_guest=1 AND user_id IS NULL",
                    (user_id, user["name"], claim_guest_id, room_id),
                )
                if cur.rowcount == 1:
                    return {"room": room, "memberId": claim_guest_id, "alreadyMember": False}
            cur = self.db.execute(
                "INSERT INTO room_members(room_id, user_id, display_name, is_guest, joined_at) "
                "VALUES(?, ?, ?, 0, ?)",
                (room_id, user_id, user["name"], now),
            )
            return {"room": room, "memberId": cur.lastrowid, "alreadyMember": False}

    def add_guest(self, room_id: str, display_name: str) -> dict:
        clean = _clean_text(display_name, field="Имя гостя", min_len=1, max_len=40)
        now = int(time())
        with self.db:
            cur = self.db.execute(
                "INSERT INTO room_members(room_id, user_id, display_name, is_guest, joined_at) "
                "VALUES(?, NULL, ?, 1, ?)",
                (room_id, clean, now),
            )
            mid = cur.lastrowid
        return {"id": mid, "userId": None, "name": clean, "isGuest": True, "username": None,
                "sbp": {"phone": "", "bank": "", "note": ""}}

    def rename_member(self, room_id: str, member_id: int, display_name: str) -> None:
        clean = _clean_text(display_name, field="Имя участника", min_len=1, max_len=40)
        with self.db:
            cur = self.db.execute(
                "UPDATE room_members SET display_name=? WHERE id=? AND room_id=?",
                (clean, member_id, room_id),
            )
            if not cur.rowcount:
                raise ValueError("Участник не найден.")

    def list_user_rooms(self, user_id: int) -> list[dict]:
        rows = self.db.execute(
            """
            SELECT r.id, r.title, r.invite_code, r.simplify_debts, r.linked_chat_id, r.created_at,
                   m.id AS my_member_id,
                   (SELECT count(*) FROM room_members rm WHERE rm.room_id = r.id) AS member_count,
                   (SELECT count(*) FROM bills b WHERE b.room_id = r.id AND b.status = 'draft') AS draft_count
            FROM rooms r
            JOIN room_members m ON m.room_id = r.id AND m.user_id = ?
            ORDER BY r.created_at DESC
            """,
            (user_id,),
        ).fetchall()
        result = []
        for r in rows:
            bal = self.room_balances(r["id"])
            my_net = bal["net"].get(r["my_member_id"], 0)
            result.append({
                "id": r["id"],
                "title": r["title"],
                "inviteCode": r["invite_code"],
                "simplifyDebts": bool(r["simplify_debts"]),
                "linkedChatId": r["linked_chat_id"],
                "memberCount": r["member_count"],
                "draftCount": r["draft_count"],
                "myMemberId": r["my_member_id"],
                "myNet": my_net,
            })
        return result

    # ── Bills (Expenses & Receipts) ──────────────────────────────────────

    def _valid_room_member(self, room_id: str, member_id: int) -> int:
        row = self.db.execute(
            "SELECT id FROM room_members WHERE id=? AND room_id=?",
            (member_id, room_id),
        ).fetchone()
        if not row:
            raise ValueError("Участник не найден в комнате.")
        return int(row["id"])

    def _compute_non_item_splits(
        self,
        room_id: str,
        split_mode: str,
        total: int,
        splits_input: list[dict],
    ) -> list[tuple[int, int, int | None, int]]:
        """Validate and compute (member_id, share_weight, exact_amount, computed_amount)."""
        if not isinstance(splits_input, list) or not splits_input:
            raise ValueError("Выберите хотя бы одного участника.")
        member_ids = {m["id"] for m in self.room_members(room_id)}
        seen: set[int] = set()
        normalized = []
        for row in splits_input:
            mid = row.get("memberId")
            if type(mid) is not int or mid not in member_ids or mid in seen:
                raise ValueError("Некорректный список участников.")
            seen.add(mid)
            weight = row.get("weight", 1)
            exact = row.get("exactAmount")
            normalized.append((mid, weight, exact))

        if split_mode == "equal":
            computed = split_equal(total, [m for m, _, _ in normalized])
            return [(m, 1, None, computed[m]) for m, _, _ in normalized]

        if split_mode == "shares":
            weights = {}
            for m, w, _ in normalized:
                if type(w) is not int or not 1 <= w <= 1000:
                    raise ValueError("Доля участника должна быть целым числом от 1 до 1000.")
                weights[m] = w
            computed = split_weighted(total, weights)
            return [(m, weights[m], None, computed[m]) for m, _, _ in normalized]

        if split_mode == "exact":
            exact_map = {}
            for m, _, ex in normalized:
                exact_map[m] = _valid_amount(ex, allow_zero=True)
            if sum(exact_map.values()) != total:
                raise ValueError("Сумма долей участников должна совпадать с итогом расхода.")
            return [(m, 1, exact_map[m], exact_map[m]) for m, _, _ in normalized]

        raise ValueError("Неподдерживаемый режим деления.")

    def create_expense(
        self,
        room_id: str,
        created_by: int,
        *,
        title: str,
        total: int,
        payer_member_id: int,
        split_mode: str = "equal",
        splits: list[dict] | None = None,
        commit: bool = True,
    ) -> dict:
        """Create a 1-step expense (committed immediately by default)."""
        clean_title = _clean_text(title, field="Название", min_len=1, max_len=80)
        amount = _valid_amount(total)
        payer = self._valid_room_member(room_id, payer_member_id)
        if split_mode not in ("equal", "shares", "exact"):
            raise ValueError("Неподдерживаемый режим деления для расхода.")
        if splits is None:
            splits = [{"memberId": m["id"], "weight": 1} for m in self.room_members(room_id)]
        rows = self._compute_non_item_splits(room_id, split_mode, amount, splits)

        bill_id = "b_" + secrets.token_hex(6)
        now = int(time())
        status = "committed" if commit else "draft"
        with self.db:
            self.db.execute(
                """
                INSERT INTO bills(
                    id, room_id, kind, status, title, payer_member_id, split_mode,
                    subtotal, adjustment_amount, adjustment_label, total,
                    source_kind, created_by, created_at, updated_at, committed_at
                ) VALUES(?, ?, 'expense', ?, ?, ?, ?, ?, 0, '', ?, 'manual', ?, ?, ?, ?)
                """,
                (bill_id, room_id, status, clean_title, payer, split_mode,
                 amount, amount, created_by, now, now, now if commit else None),
            )
            self.db.executemany(
                "INSERT INTO bill_splits(bill_id, member_id, share_weight, exact_amount, computed_amount) "
                "VALUES(?, ?, ?, ?, ?)",
                [(bill_id, m, w, ex, comp) for m, w, ex, comp in rows],
            )
        return self.get_bill(bill_id)

    def create_receipt_draft(
        self,
        room_id: str | None,
        created_by: int,
        receipt: Receipt,
        *,
        payer_member_id: int | None = None,
        photo_path: str | None = None,
        title: str | None = None,
    ) -> dict:
        """Persist a scanned or manually created receipt (even if room_id is not yet chosen)."""
        if room_id is not None:
            if payer_member_id is None:
                payer_member_id = self.get_member_id(room_id, created_by)
            if payer_member_id is not None:
                self._valid_room_member(room_id, payer_member_id)

        bill_title = _clean_text(title or receipt.title or "Чек", field="Название чека", min_len=1, max_len=80)
        subtotal = sum(max(0, it.amount) for it in receipt.items)
        adjustment = receipt.discount if receipt.discount else 0
        adj_label = "Скидка" if adjustment < 0 else ("Чаевые" if adjustment > 0 else "")
        total = receipt.effective_total or (subtotal + adjustment if subtotal + adjustment > 0 else 0)
        if total > 0 and subtotal > 0 and adjustment == 0 and subtotal != total:
            # Keep raw total; user can either edit items or apply adjustment in 1 tap.
            pass

        bill_id = "b_" + secrets.token_hex(6)
        now = int(time())
        split_mode = "items" if receipt.items else "equal"
        with self.db:
            self.db.execute(
                """
                INSERT INTO bills(
                    id, room_id, kind, status, title, payer_member_id, split_mode,
                    subtotal, adjustment_amount, adjustment_label, total,
                    receipt_hash, source_kind, photo_path, created_by, created_at, updated_at
                ) VALUES(?, ?, 'receipt', 'draft', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (bill_id, room_id, bill_title, payer_member_id, split_mode,
                 subtotal, adjustment, adj_label, total,
                 receipt.receipt_id, receipt.source, photo_path, created_by, now, now),
            )
            pos = 0
            for item in receipt.items[:MAX_ITEMS]:
                pos += 1
                self.db.execute(
                    "INSERT INTO bill_items(bill_id, position, name, note, amount, quantity, unit_price, issue, dropped) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 0)",
                    (bill_id, pos, item.name[:100] or "Без названия", item.note, max(0, item.amount),
                     item.quantity, item.unit_price, item.issue),
                )
            for item in receipt.dropped[:50]:
                pos += 1
                self.db.execute(
                    "INSERT INTO bill_items(bill_id, position, name, note, amount, quantity, unit_price, issue, dropped) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (bill_id, pos, item.name[:100] or "Без названия", item.note, max(0, item.amount),
                     item.quantity, item.unit_price, item.issue),
                )
            if room_id is not None:
                members = self.room_members(room_id)
                if members:
                    comp = split_equal(total, [m["id"] for m in members]) if total > 0 else {m["id"]: 0 for m in members}
                    self.db.executemany(
                        "INSERT INTO bill_splits(bill_id, member_id, share_weight, exact_amount, computed_amount) "
                        "VALUES(?, ?, 1, NULL, ?)",
                        [(bill_id, m["id"], comp[m["id"]]) for m in members],
                    )
        return self.get_bill(bill_id)

    def assign_bill_room(self, bill_id: str, room_id: str, user_id: int) -> dict:
        """Move an unassigned DM draft (room_id=NULL) into a chosen room."""
        row = self.db.execute("SELECT * FROM bills WHERE id=?", (bill_id,)).fetchone()
        if not row or row["status"] == "deleted":
            raise ValueError("Чек не найден.")
        if row["room_id"] is not None:
            if row["room_id"] == room_id:
                return self.get_bill(bill_id)
            raise ValueError("Чек уже привязан к комнате.")
        if row["created_by"] != user_id:
            raise PermissionError("Перенести чек может только его автор.")
        payer_mid = self.ensure_member(room_id, user_id)
        now = int(time())
        members = self.room_members(room_id)
        total = row["total"]
        comp = split_equal(total, [m["id"] for m in members]) if total > 0 and members else {}
        with self.db:
            self.db.execute(
                "UPDATE bills SET room_id=?, payer_member_id=?, revision=revision+1, updated_at=? WHERE id=?",
                (room_id, payer_mid, now, bill_id),
            )
            self.db.execute("DELETE FROM bill_splits WHERE bill_id=?", (bill_id,))
            self.db.executemany(
                "INSERT INTO bill_splits(bill_id, member_id, share_weight, exact_amount, computed_amount) "
                "VALUES(?, ?, 1, NULL, ?)",
                [(bill_id, m["id"], comp.get(m["id"], 0)) for m in members],
            )
        return self.get_bill(bill_id)

    def find_duplicate_receipt(self, room_id: str, receipt_hash: str) -> dict | None:
        if not receipt_hash:
            return None
        row = self.db.execute(
            "SELECT id FROM bills WHERE room_id=? AND receipt_hash=? AND status != 'deleted' "
            "ORDER BY created_at DESC LIMIT 1",
            (room_id, receipt_hash),
        ).fetchone()
        return self.get_bill(row["id"]) if row else None

    def list_orphan_drafts(self, user_id: int) -> list[dict]:
        rows = self.db.execute(
            "SELECT id FROM bills WHERE created_by=? AND room_id IS NULL AND status='draft' "
            "ORDER BY created_at DESC LIMIT 10",
            (user_id,),
        ).fetchall()
        return [self.get_bill(r["id"]) for r in rows]

    def get_bill(self, bill_id: str) -> dict | None:
        row = self.db.execute("SELECT * FROM bills WHERE id=?", (bill_id,)).fetchone()
        if not row:
            return None

        item_rows = self.db.execute(
            "SELECT * FROM bill_items WHERE bill_id=? ORDER BY position ASC, id ASC",
            (bill_id,),
        ).fetchall()
        claim_rows = self.db.execute(
            """
            SELECT c.item_id, c.member_id, c.weight
            FROM item_claims c
            JOIN bill_items i ON i.id = c.item_id
            WHERE i.bill_id = ?
            """,
            (bill_id,),
        ).fetchall()
        claims_by_item: dict[int, dict[int, int]] = defaultdict(dict)
        for cr in claim_rows:
            claims_by_item[cr["item_id"]][cr["member_id"]] = cr["weight"]

        items_list = []
        dropped_list = []
        raw_items_for_math = []
        for ir in item_rows:
            it_claims = claims_by_item.get(ir["id"], {})
            entry = {
                "id": ir["id"],
                "name": ir["name"],
                "note": ir["note"],
                "amount": ir["amount"],
                "quantity": ir["quantity"],
                "unitPrice": ir["unit_price"],
                "issue": ir["issue"],
                "dropped": bool(ir["dropped"]),
                "claims": [{"memberId": m, "weight": w} for m, w in sorted(it_claims.items())],
            }
            if ir["dropped"]:
                dropped_list.append(entry)
            else:
                items_list.append(entry)
                raw_items_for_math.append({"id": ir["id"], "amount": ir["amount"], "dropped": False})

        split_rows = self.db.execute(
            "SELECT * FROM bill_splits WHERE bill_id=? ORDER BY member_id ASC",
            (bill_id,),
        ).fetchall()
        splits_list = [
            {
                "memberId": sr["member_id"],
                "weight": sr["share_weight"],
                "exactAmount": sr["exact_amount"],
                "computedAmount": sr["computed_amount"],
            }
            for sr in split_rows
        ]

        active_subtotal = sum(i["amount"] for i in items_list)
        unclaimed_count = 0
        unclaimed_amount = 0
        if row["split_mode"] == "items":
            shares, unclaimed_count, unclaimed_amount = compute_items_shares(
                raw_items_for_math, claims_by_item, row["adjustment_amount"]
            )
            effective_total = active_subtotal + row["adjustment_amount"] if items_list else row["total"]
        else:
            shares = {sr["member_id"]: sr["computed_amount"] for sr in split_rows}
            effective_total = row["total"]

        return {
            "id": row["id"],
            "roomId": row["room_id"],
            "kind": row["kind"],
            "status": row["status"],
            "title": row["title"],
            "payerMemberId": row["payer_member_id"],
            "splitMode": row["split_mode"],
            "subtotal": active_subtotal if row["kind"] == "receipt" else row["subtotal"],
            "adjustmentAmount": row["adjustment_amount"],
            "adjustmentLabel": row["adjustment_label"],
            "total": effective_total,
            "printedTotal": row["total"],
            "source": row["source_kind"],
            "hasPhoto": bool(row["photo_path"]),
            "photoPath": row["photo_path"],
            "revision": row["revision"],
            "structVersion": row["struct_version"],
            "createdBy": row["created_by"],
            "createdAt": row["created_at"],
            "updatedAt": row["updated_at"],
            "committedAt": row["committed_at"],
            "items": items_list,
            "dropped": dropped_list,
            "splits": splits_list,
            "shares": {str(k): v for k, v in shares.items()},
            "unclaimedCount": unclaimed_count,
            "unclaimedAmount": unclaimed_amount,
        }

    def set_item_claim(self, bill_id: str, item_id: int, member_id: int, weight: int) -> dict:
        """Conflict-free per-(item, member) claim/portion update. Never causes 409 on neighbor taps."""
        row = self.db.execute("SELECT room_id, status, split_mode FROM bills WHERE id=?", (bill_id,)).fetchone()
        if not row or row["status"] == "deleted":
            raise ValueError("Чек не найден.")
        if row["room_id"] is None:
            raise ValueError("Сначала выберите комнату для чека.")
        if row["split_mode"] != "items":
            raise ValueError("Этот чек сейчас делится не по позициям.")
        self._valid_room_member(row["room_id"], member_id)
        item = self.db.execute(
            "SELECT id, amount, dropped FROM bill_items WHERE id=? AND bill_id=?",
            (item_id, bill_id),
        ).fetchone()
        if not item or item["dropped"]:
            raise ValueError("Позиция не найдена.")
        if item["amount"] <= 0:
            raise ValueError("Бесплатную позицию делить не нужно.")
        if type(weight) is not int or not 0 <= weight <= 99:
            raise ValueError("Количество порций должно быть от 0 до 99.")

        now = int(time())
        with self.db:
            if weight == 0:
                self.db.execute("DELETE FROM item_claims WHERE item_id=? AND member_id=?", (item_id, member_id))
            else:
                self.db.execute(
                    "INSERT INTO item_claims(item_id, member_id, weight) VALUES(?, ?, ?) "
                    "ON CONFLICT(item_id, member_id) DO UPDATE SET weight=excluded.weight",
                    (item_id, member_id, weight),
                )
            self.db.execute(
                "UPDATE bills SET revision=revision+1, updated_at=? WHERE id=?",
                (now, bill_id),
            )
            if row["status"] == "committed":
                self._sync_committed_item_splits_tx(bill_id)
        return self.get_bill(bill_id)

    def _sync_committed_item_splits_tx(self, bill_id: str) -> None:
        bill = self.get_bill(bill_id)
        if not bill or bill["splitMode"] != "items":
            return
        if bill["unclaimedCount"] > 0:
            raise ValueError("Все платные позиции должны быть распределены.")
        total = bill["subtotal"] + bill["adjustmentAmount"]
        if total <= 0:
            raise ValueError("Итог должен быть больше нуля.")
        shares = {int(k): v for k, v in bill["shares"].items()}
        if sum(shares.values()) != total:
            raise ValueError("Сумма долей не совпадает с итогом.")
        self.db.execute("UPDATE bills SET subtotal=?, total=? WHERE id=?", (bill["subtotal"], total, bill_id))
        self.db.execute("DELETE FROM bill_splits WHERE bill_id=?", (bill_id,))
        self.db.executemany(
            "INSERT INTO bill_splits(bill_id, member_id, share_weight, exact_amount, computed_amount) "
            "VALUES(?, ?, 1, NULL, ?)",
            [(bill_id, m, amt) for m, amt in shares.items() if amt > 0],
        )

    def update_bill(
        self,
        bill_id: str,
        *,
        title: str | None = None,
        payer_member_id: int | None = None,
        split_mode: str | None = None,
        total: int | None = None,
        adjustment_amount: int | None = None,
        adjustment_label: str | None = None,
        items: list[dict] | None = None,
        splits: list[dict] | None = None,
        restore_item_id: int | None = None,
    ) -> dict:
        """Edit draft OR committed bill while PRESERVING existing claims on untouched items."""
        row = self.db.execute("SELECT * FROM bills WHERE id=?", (bill_id,)).fetchone()
        if not row or row["status"] == "deleted":
            raise ValueError("Операция не найдена.")
        room_id = row["room_id"]
        now = int(time())

        new_title = _clean_text(title, field="Название", min_len=1, max_len=80) if title is not None else row["title"]
        new_payer = self._valid_room_member(room_id, payer_member_id) if (payer_member_id is not None and room_id) else row["payer_member_id"]
        new_mode = split_mode if split_mode is not None else row["split_mode"]
        if new_mode not in ("equal", "exact", "shares", "items"):
            raise ValueError("Некорректный режим деления.")
        if row["kind"] == "expense" and new_mode == "items":
            raise ValueError("У обычного расхода нет позиций.")

        new_adj = (_valid_amount(adjustment_amount, allow_zero=True, allow_negative=True)
                   if adjustment_amount is not None else row["adjustment_amount"])
        new_adj_label = (
            _clean_text(adjustment_label, field="Подпись корректировки", min_len=0, max_len=40)
            if adjustment_label is not None and adjustment_label.strip()
            else ("" if adjustment_label is not None else row["adjustment_label"])
        )
        if not new_adj_label and new_adj != 0:
            new_adj_label = "Чаевые" if new_adj > 0 else "Скидка"

        struct_bumped = False
        with self.db:
            if restore_item_id is not None:
                cur = self.db.execute(
                    "UPDATE bill_items SET dropped=0 WHERE id=? AND bill_id=? AND dropped=1",
                    (restore_item_id, bill_id),
                )
                if cur.rowcount:
                    struct_bumped = True

            if items is not None:
                if row["kind"] != "receipt":
                    raise ValueError("Позиции доступны только для чеков.")
                if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
                    raise ValueError(f"В чеке должно быть от 1 до {MAX_ITEMS} позиций.")
                existing_ids = {
                    r["id"]
                    for r in self.db.execute(
                        "SELECT id FROM bill_items WHERE bill_id=? AND dropped=0", (bill_id,)
                    ).fetchall()
                }
                kept_ids: set[int] = set()
                for pos, it in enumerate(items, 1):
                    name = _clean_text(it.get("name", ""), field="Название позиции", min_len=1, max_len=100)
                    amt = _valid_amount(it.get("amount"), allow_zero=True)
                    note_raw = it.get("note")
                    note = _clean_text(note_raw, field="Заметка", min_len=0, max_len=80) if isinstance(note_raw, str) and note_raw.strip() else None
                    it_id = it.get("id")
                    if type(it_id) is int and it_id in existing_ids and it_id not in kept_ids:
                        kept_ids.add(it_id)
                        self.db.execute(
                            "UPDATE bill_items SET position=?, name=?, note=?, amount=?, issue=NULL "
                            "WHERE id=? AND bill_id=?",
                            (pos, name, note, amt, it_id, bill_id),
                        )
                    else:
                        self.db.execute(
                            "INSERT INTO bill_items(bill_id, position, name, note, amount, dropped) "
                            "VALUES(?, ?, ?, ?, ?, 0)",
                            (bill_id, pos, name, note, amt),
                        )
                removed = existing_ids - kept_ids
                if removed:
                    self.db.executemany(
                        "DELETE FROM bill_items WHERE id=? AND bill_id=?",
                        [(rid, bill_id) for rid in removed],
                    )
                struct_bumped = True

            # Recalculate subtotal & total
            if row["kind"] == "receipt":
                active_sub = self.db.execute(
                    "SELECT coalesce(sum(amount), 0) FROM bill_items WHERE bill_id=? AND dropped=0",
                    (bill_id,),
                ).fetchone()[0]
                if new_mode == "items":
                    new_total = active_sub + new_adj
                    if active_sub > 0 and new_total <= 0:
                        raise ValueError("Скидка не может превышать сумму позиций.")
                else:
                    new_total = _valid_amount(total) if total is not None else (active_sub + new_adj if active_sub + new_adj > 0 else row["total"])
                new_subtotal = active_sub
            else:
                new_total = _valid_amount(total) if total is not None else row["total"]
                new_subtotal = new_total
                new_adj = 0
                new_adj_label = ""

            self.db.execute(
                """
                UPDATE bills
                SET title=?, payer_member_id=?, split_mode=?, subtotal=?,
                    adjustment_amount=?, adjustment_label=?, total=?,
                    revision=revision+1, struct_version=struct_version+?, updated_at=?
                WHERE id=?
                """,
                (new_title, new_payer, new_mode, new_subtotal, new_adj, new_adj_label, new_total,
                 1 if struct_bumped else 0, now, bill_id),
            )

            if room_id is not None:
                if new_mode != "items":
                    target_splits = splits
                    if target_splits is None:
                        existing_splits = self.db.execute(
                            "SELECT member_id, share_weight, exact_amount FROM bill_splits WHERE bill_id=?",
                            (bill_id,),
                        ).fetchall()
                        if existing_splits:
                            target_splits = [
                                {"memberId": s["member_id"], "weight": s["share_weight"], "exactAmount": s["exact_amount"]}
                                for s in existing_splits
                            ]
                        else:
                            target_splits = [{"memberId": m["id"], "weight": 1} for m in self.room_members(room_id)]
                    if new_total > 0:
                        rows = self._compute_non_item_splits(room_id, new_mode, new_total, target_splits)
                        self.db.execute("DELETE FROM bill_splits WHERE bill_id=?", (bill_id,))
                        self.db.executemany(
                            "INSERT INTO bill_splits(bill_id, member_id, share_weight, exact_amount, computed_amount) "
                            "VALUES(?, ?, ?, ?, ?)",
                            [(bill_id, m, w, ex, comp) for m, w, ex, comp in rows],
                        )
                elif row["status"] == "committed":
                    self._sync_committed_item_splits_tx(bill_id)

        return self.get_bill(bill_id)

    def commit_bill(self, bill_id: str) -> dict:
        bill = self.get_bill(bill_id)
        if not bill or bill["status"] == "deleted":
            raise ValueError("Чек не найден.")
        if bill["roomId"] is None:
            raise ValueError("Сначала выберите комнату для чека.")
        if bill["payerMemberId"] is None:
            raise ValueError("Укажите плательщика.")
        if bill["status"] == "committed":
            return bill

        now = int(time())
        with self.db:
            if bill["splitMode"] == "items":
                if not bill["items"]:
                    raise ValueError("В чеке нет позиций.")
                self._sync_committed_item_splits_tx(bill_id)
            else:
                if bill["total"] <= 0:
                    raise ValueError("Укажите сумму больше нуля.")
                if not bill["splits"]:
                    raise ValueError("Выберите участников.")
                if sum(s["computedAmount"] for s in bill["splits"]) != bill["total"]:
                    raise ValueError("Сумма долей не совпадает с итогом.")
            self.db.execute(
                "UPDATE bills SET status='committed', committed_at=?, revision=revision+1, updated_at=? WHERE id=?",
                (now, now, bill_id),
            )
        return self.get_bill(bill_id)

    def reopen_bill(self, bill_id: str) -> dict:
        row = self.db.execute("SELECT status FROM bills WHERE id=?", (bill_id,)).fetchone()
        if not row or row["status"] == "deleted":
            raise ValueError("Операция не найдена.")
        now = int(time())
        with self.db:
            self.db.execute(
                "UPDATE bills SET status='draft', revision=revision+1, updated_at=? WHERE id=?",
                (now, bill_id),
            )
        return self.get_bill(bill_id)

    def set_bill_photo(self, bill_id: str, photo_path: str | None) -> dict:
        row = self.db.execute("SELECT status FROM bills WHERE id=?", (bill_id,)).fetchone()
        if not row or row["status"] == "deleted":
            raise ValueError("Операция не найдена.")
        now = int(time())
        with self.db:
            self.db.execute(
                "UPDATE bills SET photo_path=?, revision=revision+1, updated_at=? WHERE id=?",
                (photo_path, now, bill_id),
            )
        return self.get_bill(bill_id)

    def delete_bill(self, bill_id: str) -> None:
        now = int(time())
        with self.db:
            cur = self.db.execute(
                "UPDATE bills SET status='deleted', revision=revision+1, updated_at=? WHERE id=? AND status!='deleted'",
                (now, bill_id),
            )
            if not cur.rowcount:
                raise ValueError("Операция уже удалена.")

    def list_room_bills(self, room_id: str, *, status: str | None = None, limit: int = 100) -> list[dict]:
        if status:
            rows = self.db.execute(
                "SELECT id FROM bills WHERE room_id=? AND status=? ORDER BY updated_at DESC LIMIT ?",
                (room_id, status, limit),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT id FROM bills WHERE room_id=? AND status != 'deleted' ORDER BY updated_at DESC LIMIT ?",
                (room_id, limit),
            ).fetchall()
        return [self.get_bill(r["id"]) for r in rows]

    # ── Balances & Settlements ───────────────────────────────────────────

    def room_balances(self, room_id: str) -> dict:
        room = self.get_room(room_id)
        if not room:
            raise ValueError("Комната не найдена.")
        members = self.room_members(room_id)
        net: dict[int, int] = {m["id"]: 0 for m in members}
        edges: list[tuple[int, int, int]] = []

        # Committed bills: each non-payer owes their computed_amount to payer.
        bill_rows = self.db.execute(
            """
            SELECT b.payer_member_id AS payer, s.member_id AS member, s.computed_amount AS amount
            FROM bills b
            JOIN bill_splits s ON s.bill_id = b.id
            WHERE b.room_id = ? AND b.status = 'committed' AND s.computed_amount > 0
            """,
            (room_id,),
        ).fetchall()
        for r in bill_rows:
            payer, member, amt = r["payer"], r["member"], r["amount"]
            if payer and member != payer:
                net[payer] = net.get(payer, 0) + amt
                net[member] = net.get(member, 0) - amt
                edges.append((member, payer, amt))

        # Confirmed settlements: from_member paid to_member, reducing from's debt / to's credit.
        settle_rows = self.db.execute(
            """
            SELECT from_member_id, to_member_id, amount
            FROM settlements
            WHERE room_id = ? AND status = 'confirmed'
            """,
            (room_id,),
        ).fetchall()
        for r in settle_rows:
            frm, to, amt = r["from_member_id"], r["to_member_id"], r["amount"]
            net[frm] = net.get(frm, 0) + amt
            net[to] = net.get(to, 0) - amt
            edges.append((to, frm, amt))

        transfers = simplify_debts(net) if room["simplifyDebts"] else pairwise_debts(edges)
        pending = self.list_settlements(room_id, status="pending")
        return {
            "net": net,
            "debts": [{"from": d, "to": c, "amount": amt} for d, c, amt in transfers],
            "simplified": room["simplifyDebts"],
            "pendingSettlements": pending,
        }

    def create_settlement(
        self,
        room_id: str,
        from_member_id: int,
        to_member_id: int,
        amount: int,
        initiated_by: int,
        *,
        confirm_now: bool = False,
        note: str = "",
    ) -> dict:
        self._valid_room_member(room_id, from_member_id)
        self._valid_room_member(room_id, to_member_id)
        if from_member_id == to_member_id:
            raise ValueError("Отправитель и получатель должны различаться.")
        amt = _valid_amount(amount)
        clean_note = _clean_text(note, field="Комментарий", min_len=0, max_len=80) if note.strip() else ""
        sid = "s_" + secrets.token_hex(6)
        now = int(time())
        status = "confirmed" if confirm_now else "pending"
        with self.db:
            self.db.execute(
                """
                INSERT INTO settlements(
                    id, room_id, from_member_id, to_member_id, amount, status, note,
                    initiated_by, created_at, confirmed_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sid, room_id, from_member_id, to_member_id, amt, status, clean_note,
                 initiated_by, now, now if confirm_now else None),
            )
        return self.get_settlement(sid)

    def get_settlement(self, settlement_id: str) -> dict | None:
        r = self.db.execute("SELECT * FROM settlements WHERE id=?", (settlement_id,)).fetchone()
        if not r:
            return None
        return {
            "id": r["id"],
            "roomId": r["room_id"],
            "from": r["from_member_id"],
            "to": r["to_member_id"],
            "amount": r["amount"],
            "status": r["status"],
            "note": r["note"],
            "initiatedBy": r["initiated_by"],
            "createdAt": r["created_at"],
            "confirmedAt": r["confirmed_at"],
        }

    def list_settlements(self, room_id: str, *, status: str | None = None, limit: int = 100) -> list[dict]:
        if status:
            rows = self.db.execute(
                "SELECT id FROM settlements WHERE room_id=? AND status=? ORDER BY created_at DESC LIMIT ?",
                (room_id, status, limit),
            ).fetchall()
        else:
            rows = self.db.execute(
                "SELECT id FROM settlements WHERE room_id=? AND status IN ('pending', 'confirmed') "
                "ORDER BY created_at DESC LIMIT ?",
                (room_id, limit),
            ).fetchall()
        return [self.get_settlement(r["id"]) for r in rows]

    def update_settlement_status(self, settlement_id: str, status: str) -> dict:
        if status not in ("confirmed", "rejected", "deleted"):
            raise ValueError("Некорректный статус возврата.")
        now = int(time())
        with self.db:
            cur = self.db.execute(
                "UPDATE settlements SET status=?, confirmed_at=CASE WHEN ?='confirmed' THEN ? ELSE confirmed_at END "
                "WHERE id=? AND status != 'deleted'",
                (status, status, now, settlement_id),
            )
            if not cur.rowcount:
                raise ValueError("Запись о возврате не найдена.")
        return self.get_settlement(settlement_id)

    # ── FNS Daily Quota (thread-safe for asyncio.to_thread scans) ────────

    def fns_can_use(self, day: str, limit: int) -> bool:
        with closing(sqlite3.connect(str(self.path), timeout=5.0)) as conn:
            row = conn.execute("SELECT count FROM fns_quota WHERE day=?", (day,)).fetchone()
        used = int(row[0]) if row else 0
        return used < limit

    def fns_record_use(self, day: str) -> int:
        with closing(sqlite3.connect(str(self.path), timeout=5.0)) as conn:
            with conn:
                conn.execute(
                    "INSERT INTO fns_quota(day, count) VALUES(?, 1) "
                    "ON CONFLICT(day) DO UPDATE SET count = count + 1",
                    (day,),
                )
            row = conn.execute("SELECT count FROM fns_quota WHERE day=?", (day,)).fetchone()
        return int(row[0])
