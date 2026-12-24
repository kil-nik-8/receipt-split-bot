"""One ledger per Telegram chat. Shares are integer minor units of the group's currency."""

import re
import sqlite3
from decimal import Decimal
from pathlib import Path
from time import time

from .currency import Quote, require_currency


def split(amount: int, people: set[int] | frozenset[int]) -> dict[int, int]:
    """Assign the remainder deterministically without losing any minor units."""
    if type(amount) is not int or amount <= 0 or not people:
        raise ValueError("Нужны положительная сумма и участники.")
    base, remainder = divmod(amount, len(people))
    return {user: base + (i < remainder) for i, user in enumerate(sorted(people))}


class Ledger:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS members (
                chat INTEGER, user INTEGER, name TEXT NOT NULL, PRIMARY KEY(chat, user)
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, chat INTEGER, token TEXT NOT NULL, payer INTEGER,
                created TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY(chat, payer) REFERENCES members(chat, user), UNIQUE(chat, token)
            );
            CREATE TABLE IF NOT EXISTS shares (
                event INTEGER REFERENCES events(id), user INTEGER,
                amount INTEGER NOT NULL CHECK(amount >= 0), PRIMARY KEY(event, user)
            );
            CREATE TABLE IF NOT EXISTS event_titles (
                event INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
                title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 80)
            );
            CREATE TABLE IF NOT EXISTS event_announcements (
                event INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                bot INTEGER NOT NULL, message INTEGER NOT NULL,
                PRIMARY KEY(event, bot, message)
            );
            CREATE TABLE IF NOT EXISTS group_currencies (
                chat INTEGER PRIMARY KEY, currency TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS event_fx (
                event INTEGER PRIMARY KEY REFERENCES events(id) ON DELETE CASCADE,
                original_total INTEGER NOT NULL CHECK(original_total > 0),
                currency TEXT NOT NULL, group_currency TEXT NOT NULL, rate TEXT NOT NULL,
                occurred_at INTEGER NOT NULL, rate_at INTEGER NOT NULL, source TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS reminders (chat INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS ocr_stats (
                chat INTEGER, rating INTEGER CHECK(rating BETWEEN 0 AND 2),
                count INTEGER NOT NULL, PRIMARY KEY(chat, rating)
            );
            CREATE TABLE IF NOT EXISTS command_replies (
                bot INTEGER, chat INTEGER, topic INTEGER, command TEXT, message INTEGER,
                created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY(bot, chat, topic, command, message)
            );
            CREATE TABLE IF NOT EXISTS temporary_bills (
                bot INTEGER, chat INTEGER, message INTEGER, topic INTEGER, author INTEGER,
                command TEXT, draft INTEGER, created INTEGER, expires INTEGER,
                PRIMARY KEY(bot, chat, message)
            );
            CREATE TABLE IF NOT EXISTS expense_prompts (
                bot INTEGER, chat INTEGER, topic INTEGER, author INTEGER, message INTEGER,
                PRIMARY KEY(bot, chat, topic, author),
                FOREIGN KEY(bot,chat,message) REFERENCES temporary_bills(bot,chat,message) ON DELETE CASCADE
            );
        """)

    def track_bill(self, bot, chat, message, topic, author, command, *, lifetime, draft=False,
                   expense_prompt=False, replaces=None):
        """Only temporary bot messages go here. Another person's prompt is independent."""
        now = int(time())
        with self.db:
            self.db.execute(
                "INSERT INTO temporary_bills VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(bot,chat,message) DO UPDATE SET draft=excluded.draft, expires=excluded.expires",
                (bot, chat, message, topic, author, command, draft, now, now + lifetime)
            )
            # Retire the prompt even if Telegram can't delete the old message.
            if expense_prompt:
                self.db.execute("INSERT OR REPLACE INTO expense_prompts VALUES(?,?,?,?,?)",
                                (bot, chat, topic, author, message))
            elif command == "expense" and draft and replaces is None:
                self.db.execute("DELETE FROM expense_prompts WHERE bot=? AND chat=? AND topic=? AND author=?",
                                (bot, chat, topic, author))
            # A late OCR result or cancellation must not clear a newer prompt.
            rows = self.db.execute(
                "SELECT message FROM temporary_bills WHERE bot=? AND chat=? AND topic=? AND author=? "
                "AND command=? AND draft=0 AND message<? AND created>? ORDER BY message",
                (bot, chat, topic, author, command, message, now - 48 * 3600)
            )
            # Replacing an uneditable draft must not affect a newer prompt in the same topic.
            return [mid for mid, in rows if replaces is None or mid == replaces]

    def accepts_expense_reply(self, bot, chat, topic, author, message):
        return self.db.execute(
            "SELECT 1 FROM expense_prompts p JOIN temporary_bills t USING(bot,chat,message) "
            "WHERE p.bot=? AND p.chat=? AND p.topic=? AND p.author=? AND p.message=? AND t.expires>?",
            (bot, chat, topic, author, message, int(time()))
        ).fetchone() is not None

    def discard_expense_prompts(self, bot, chat):
        with self.db:
            self.db.execute("DELETE FROM expense_prompts WHERE bot=? AND chat=?", (bot, chat))

    def due_bills(self, bot):
        now = int(time())
        with self.db:
            self.db.execute("DELETE FROM temporary_bills WHERE created<=?", (now - 48 * 3600,))
            return self.db.execute(
                "SELECT chat,message FROM temporary_bills WHERE bot=? AND expires<=?", (bot, now)
            ).fetchall()

    def forget_bills(self, bot, chat, messages):
        with self.db:
            self.db.executemany("DELETE FROM temporary_bills WHERE bot=? AND chat=? AND message=?",
                                ((bot, chat, mid) for mid in messages))

    def remember_replies(self, scope, messages: list[int]) -> list[int]:
        """Store only bot message IDs and return earlier replies still eligible for deletion."""
        with self.db:
            self.db.execute("DELETE FROM command_replies WHERE created <= datetime('now', '-48 hours')")
            previous = self.db.execute(
                "SELECT message FROM command_replies WHERE bot=? AND chat=? AND topic=? AND command=? "
                "ORDER BY message",
                scope
            ).fetchall()
            self.db.executemany(
                "INSERT OR IGNORE INTO command_replies(bot,chat,topic,command,message) VALUES(?,?,?,?,?)",
                ((*scope, message) for message in messages)
            )
        return [message for message, in previous if message not in messages]

    def forget_replies(self, scope, messages: list[int]):
        with self.db:
            self.db.executemany(
                "DELETE FROM command_replies WHERE bot=? AND chat=? AND topic=? AND command=? AND message=?",
                ((*scope, message) for message in messages)
            )

    def rate(self, chat: int, rating: int):
        """Store only counts. The active draft allows one vote per scan."""
        with self.db:
            self.db.execute(
                "INSERT INTO ocr_stats VALUES(?,?,1) ON CONFLICT(chat,rating) "
                "DO UPDATE SET count=count+1", (chat, rating)
            )

    def stats(self, chat: int) -> dict[int, int]:
        return dict(self.db.execute("SELECT rating,count FROM ocr_stats WHERE chat=?", (chat,)))

    def join(self, chat: int, user: int, name: str):
        with self.db:
            self.db.execute(
                "INSERT INTO members VALUES(?,?,?) ON CONFLICT(chat,user) "
                "DO UPDATE SET name=excluded.name WHERE members.name <> excluded.name",
                (chat, user, name)
            )

    def members(self, chat: int) -> dict[int, str]:
        return dict(self.db.execute("SELECT user,name FROM members WHERE chat=? ORDER BY user", (chat,)))

    def currency(self, chat: int) -> str:
        row = self.db.execute("SELECT currency FROM group_currencies WHERE chat=?", (chat,)).fetchone()
        return require_currency(row[0]) if row else "RUB"

    def set_currency(self, chat: int, code: str):
        require_currency(code)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.currency(chat) == code:
                return
            if self.debts(chat):
                raise ValueError("Сначала закройте все долги группы.")
            self.db.execute("INSERT INTO group_currencies VALUES(?,?) ON CONFLICT(chat) "
                            "DO UPDATE SET currency=excluded.currency", (chat, code))

    def has_event(self, chat: int, token: str) -> bool:
        """A delivered command or Mini App nonce stays consumed even after deletion."""
        return self.db.execute(
            "SELECT 1 FROM events WHERE chat=? AND token=?", (chat, token)
        ).fetchone() is not None

    def _check_debts(self, chat: int):
        # A full repayment must also fit in a single, exactly representable operation.
        if any(debt >= 2**53 for _, _, debt in self.debts(chat)):
            raise ValueError("Сумма долга превышает допустимый предел.")

    def record(self, chat: int, token: str, payer: int, shares: dict[int, int], *,
               bill=None, title: str | None = None, quote: Quote | None = None,
               original_total: int | None = None) -> bool:
        """Atomically record an expense once, using a stable receipt token."""
        if title is not None and (not isinstance(title, str) or not title.strip() or len(title) > 80):
            raise ValueError("Укажите название расхода до 80 символов.")
        if (not shares or any(type(v) is not int or v < 0 for v in shares.values())
                or not set(shares) <= self.members(chat).keys()):
            raise ValueError("Некорректные доли или участники.")
        total = sum(shares.values())
        if not 0 < total < 2**53:  # The Mini App receives integer JSON numbers.
            raise ValueError("Проверьте итог в валюте группы.")
        with self.db:
            event = self.db.execute(
                "INSERT INTO events(chat,token,payer) VALUES(?,?,?) "
                "ON CONFLICT(chat,token) DO NOTHING", (chat, token, payer)
            )
            if not event.rowcount:
                return False
            # The INSERT already holds the writer lock. Check the currency under that lock.
            code = self.currency(chat)
            if quote is None:
                now = int(time())
                quote = Quote(code, code, Decimal(1), now, now, "")
                if original_total is None:
                    original_total = total
            if quote.group_currency != code:
                raise ValueError("Валюта группы изменилась. Обновите расчёт.")
            if (type(original_total) is not int or not 0 < original_total < 2**53
                    or quote.convert(original_total) != total):
                raise ValueError("Сумма долей не совпадает с итогом после пересчёта.")
            self.db.execute("INSERT INTO event_fx VALUES(?,?,?,?,?,?,?,?)", (
                event.lastrowid, original_total, quote.currency, code, str(quote.rate),
                quote.occurred_at, quote.rate_at, quote.source
            ))
            self.db.executemany("INSERT INTO shares VALUES(?,?,?)", (
                (event.lastrowid, user, amount) for user, amount in shares.items()
            ))
            self._check_debts(chat)
            if title is not None:
                self.db.execute("INSERT INTO event_titles VALUES(?,?)", (event.lastrowid, title))
            if bill:
                # Committing a debt and protecting its original message must be atomic.
                bot, message = bill
                self.db.execute("DELETE FROM temporary_bills WHERE bot=? AND chat=? AND message=?",
                                (bot, chat, message))
        return True

    def remember_announcements(self, chat: int, event_id: int, bot_id: int, message_ids: list[int]) -> bool:
        """Only link posted summaries if the purchase still exists after the Telegram call."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if not self.db.execute(
                    "SELECT 1 FROM events WHERE chat=? AND id=? AND payer IS NOT NULL AND token NOT LIKE 'paid:%'",
                    (chat, event_id)).fetchone():
                return False
            self.db.executemany(
                "INSERT OR IGNORE INTO event_announcements(event,bot,message) VALUES (?,?,?)",
                ((event_id, bot_id, mid) for mid in message_ids if type(mid) is int and mid > 0),
            )
        return True

    def announcement_ids(self, chat: int, event_id: int, bot_id: int) -> list[int]:
        if type(event_id) is not int or not 0 < event_id < 2**63:
            return []
        rows = self.db.execute("""
            SELECT message FROM event_announcements JOIN events ON id=event
            WHERE chat=? AND event=? AND bot=? ORDER BY message
        """, (chat, event_id, bot_id))
        return [mid for mid, in rows]

    def delete_expense(self, chat: int, event_id: int, user: int, version: int) -> bool:
        """Withdraw a payer's purchase. Actual transfers remain in the ledger."""
        if any(type(n) is not int or not -(2**63) <= n < 2**63 for n in (chat, event_id, user, version)):
            return False
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if version != self.version(chat):
                return False
            # Reopening a balance in a previous group currency would make it invisible.
            row = self.db.execute("""
                SELECT token FROM events LEFT JOIN event_fx ON event_fx.event=id
                WHERE chat=? AND id=? AND payer=? AND token NOT LIKE 'paid:%'
                  AND coalesce(group_currency, 'RUB')=?
            """, (chat, event_id, user, self.currency(chat))).fetchone()
            if not row:
                return False

            # Reserve a fresh version even when removing the very last event. Keep
            # only a marker with no shares, title or FX data. A fresh photo scan
            # may reuse its fingerprint, unlike a replayed command or form nonce.
            token = row[0]
            if re.fullmatch(r"[a-f0-9]{64}", token):
                token = f"deleted:{event_id}"
            next_id = self.db.execute("SELECT max(id)+1 FROM events").fetchone()[0]
            self.db.execute("DELETE FROM shares WHERE event=?", (event_id,))
            self.db.execute("DELETE FROM events WHERE id=?", (event_id,))
            self.db.execute("INSERT INTO events(id,chat,token) VALUES(?,?,?)", (next_id, chat, token))
            self._check_debts(chat)
        return True

    def recent_events(self, chat: int) -> list[dict]:
        """Return up to 100 events. Pre-currency records always represent rubles."""
        rows = self.db.execute("""
            WITH recent AS (
                SELECT id, payer, CAST(strftime('%s', created) AS INTEGER) AS ts,
                       token LIKE 'paid:%' AS payment,
                       token LIKE 'expense:%' OR token LIKE 'mini:expense:%' AS expense
                FROM events WHERE chat=? AND payer IS NOT NULL ORDER BY id DESC LIMIT 100
            )
            SELECT id, ts, payer, payment, expense, title, user, amount, original_total,
                   currency, group_currency, rate, occurred_at, rate_at, source
            FROM recent JOIN shares ON shares.event=id
            LEFT JOIN event_titles ON event_titles.event=id
            LEFT JOIN event_fx ON event_fx.event=id
            ORDER BY id DESC, user
        """, (chat,))
        events = {}
        for event_id, ts, payer, paid, expense, title, user, amount, original, *fx in rows:
            if event_id not in events:
                label = "Возврат долга" if paid else title or ("Расход" if expense else "Чек")
                currency, group, rate, occurred, quoted, source = fx
                quote = (Quote(currency, group, Decimal(rate), occurred, quoted, source) if original is not None
                         else Quote("RUB", "RUB", Decimal(1), ts, ts, ""))
                events[event_id] = dict(id=event_id, date=ts, payer=payer, title=label,
                                        amount=0, shares={}, payment=bool(paid),
                                        originalTotal=original or 0, **quote.as_dict())
            events[event_id]["shares"][user] = amount
            events[event_id]["amount"] += amount
            if original is None:
                events[event_id]["originalTotal"] += amount
        return list(events.values())

    def debts(self, chat: int) -> list[tuple[int, int, int]]:
        """Net opposite transfers per pair. Return (debtor, creditor, amount)."""
        rows = self.db.execute("""
            SELECT min(user,payer) AS lo, max(user,payer) AS hi,
                   sum(CASE WHEN user<payer THEN amount ELSE -amount END) AS net
            FROM shares JOIN events ON shares.event=id LEFT JOIN event_fx ON event_fx.event=id
            WHERE chat=? AND user!=payer AND coalesce(group_currency, 'RUB')=?
            GROUP BY lo,hi HAVING net!=0 ORDER BY lo,hi
        """, (chat, self.currency(chat)))
        return [(lo, hi, n) if n > 0 else (hi, lo, -n) for lo, hi, n in rows]

    def version(self, chat: int) -> int:
        return self.db.execute("SELECT coalesce(max(id),0) FROM events WHERE chat=?", (chat,)).fetchone()[0]

    def settle(self, chat: int, debtor: int, creditor: int, version: int) -> bool:
        """A recipient can acknowledge a full payment against a fresh balance."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if version == self.version(chat):
                for sender, receiver, amount in self.debts(chat):
                    if (sender, receiver) == (debtor, creditor):
                        return self.record(chat, f"paid:{version}", debtor, {creditor: amount})
        return False

    def reminders(self, chat: int, enabled: bool):
        with self.db:
            sql = ("INSERT OR IGNORE INTO reminders VALUES(?)" if enabled
                   else "DELETE FROM reminders WHERE chat=?")
            self.db.execute(sql, (chat,))

    def scheduled(self) -> list[int]:
        return [chat for chat, in self.db.execute("SELECT chat FROM reminders")]
