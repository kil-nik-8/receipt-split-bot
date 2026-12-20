"""Collector v2 HTTP API: fast local SQLite auth, 24h signed sessions, conflict-free claims."""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
from time import time
from typing import Awaitable, Callable
from urllib.parse import parse_qsl

from aiohttp import web

from .ocr import Scanner
from .store import Store
from .types import Item, Receipt, money

LOG = logging.getLogger(__name__)
MAX_PHOTO = 10 * 1024 * 1024
MAX_JSON = 128 * 1024
SESSION_TTL = 24 * 3600
INIT_DATA_TTL = 3600

_MIME_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def detect_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def verify_init_data(raw: str, bot_token: str, launch: str = "", *, now: int | None = None) -> tuple[dict, str]:
    """Validate Telegram WebApp initData signature and return (user_dict, launch_param)."""
    if not raw or len(raw) > 8000 or not raw.isascii():
        raise ApiError(401, "Откройте приложение через Telegram.")
    try:
        pairs = parse_qsl(raw, strict_parsing=True, errors="strict", keep_blank_values=True, max_num_fields=40)
        fields = dict(pairs)
        if len(pairs) != len(fields):
            raise ValueError
        signature = fields.pop("hash")
        check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        secret = hmac.digest(b"WebAppData", bot_token.encode("utf-8"), "sha256")
        expected = hmac.digest(secret, check.encode("utf-8"), "sha256").hex()
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        ts = int(time()) if now is None else now
        age = ts - int(fields["auth_date"])
        if not -60 <= age <= INIT_DATA_TTL:
            raise ApiError(401, "Сессия Telegram устарела. Откройте приложение заново.")
        user = json.loads(fields["user"])
        uid = user.get("id")
        if type(uid) is not int or uid <= 0 or user.get("is_bot"):
            raise ValueError
        first = str(user.get("first_name") or "").strip()
        last = str(user.get("last_name") or "").strip()
        full_name = " ".join(f"{first} {last}".split())[:40] or f"User {uid}"
        username = str(user.get("username") or "").strip() or None
        signed_launch = fields.get("start_param", "")
        view = signed_launch or launch
        if view and not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", view):
            view = ""
        return {"id": uid, "name": full_name, "username": username}, view
    except ApiError:
        raise
    except Exception:
        raise ApiError(401, "Не удалось проверить подпись Telegram.") from None


def issue_session_token(user_id: int, secret_key: bytes, *, ttl: int = SESSION_TTL, now: int | None = None) -> str:
    exp = (int(time()) if now is None else now) + ttl
    payload = base64.urlsafe_b64encode(json.dumps({"u": user_id, "e": exp}, separators=(",", ":")).encode()).decode()
    sig = hmac.digest(secret_key, payload.encode("ascii"), "sha256")
    sig_b64 = base64.urlsafe_b64encode(sig).decode()
    return f"{payload}.{sig_b64}"


def verify_session_token(token: str, secret_key: bytes, *, now: int | None = None) -> int:
    if not token or "." not in token or len(token) > 512:
        raise ApiError(401, "Требуется авторизация.")
    payload_b64, _, sig_b64 = token.partition(".")
    expected = base64.urlsafe_b64encode(hmac.digest(secret_key, payload_b64.encode("ascii"), "sha256")).decode()
    if not hmac.compare_digest(sig_b64, expected):
        raise ApiError(401, "Недействительная сессия.")
    try:
        data = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
        uid = data["u"]
        exp = data["e"]
    except Exception:
        raise ApiError(401, "Недействительная сессия.") from None
    ts = int(time()) if now is None else now
    if type(uid) is not int or uid <= 0 or type(exp) is not int or exp < ts:
        raise ApiError(401, "Сессия истекла. Обновите приложение.")
    return uid


class CollectorAPI:
    def __init__(
        self,
        store: Store,
        scanner: Scanner,
        bot_token: str,
        *,
        bot_username: str = "",
        public_url: str | None = None,
        photo_dir: Path | str = "data/photos",
        notify_chat: Callable[[int, str, str], Awaitable[None]] | None = None,
        send_dm: Callable[[int, str, str], Awaitable[None]] | None = None,
        static_dir: Path | str | None = None,
        dev_local_auth: bool = False,
    ):
        self.store = store
        self.scanner = scanner
        self.bot_token = bot_token
        self.bot_username = bot_username
        self.public_url = public_url.rstrip("/") if public_url else None
        self.photo_dir = Path(photo_dir)
        self.photo_dir.mkdir(parents=True, exist_ok=True)
        self.notify_chat = notify_chat
        self.send_dm = send_dm
        self.static_dir = Path(static_dir) if static_dir else None
        self.dev_local_auth = bool(dev_local_auth)
        self._session_key = hmac.digest(b"collector-v2-session", bot_token.encode("utf-8"), "sha256")
        self._scan_lock = asyncio.Lock()
        self._remind_cooldowns: dict[tuple[str, int, int], float] = {}
        self._room_streams: dict[str, set[asyncio.Queue]] = {}

    def _broadcast_room(self, room_id: str | None, event_type: str = "update", *, bill_id: str | None = None) -> None:
        if not room_id:
            return
        queues = self._room_streams.get(room_id)
        if not queues:
            return
        payload = json.dumps({"type": event_type, "billId": bill_id}, separators=(",", ":"))
        for q in list(queues):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    async def _close_streams(self, app: web.Application) -> None:
        for queues in list(self._room_streams.values()):
            for q in list(queues):
                try:
                    q.put_nowait(None)
                except asyncio.QueueFull:
                    pass
        self._room_streams.clear()

    def build_web_app(self) -> web.Application:
        app = web.Application(client_max_size=MAX_PHOTO + 1024, middlewares=[self._error_middleware])
        app.on_shutdown.append(self._close_streams)
        r = app.router
        r.add_post("/api/auth", self.auth)
        if self.dev_local_auth:
            r.add_post("/api/dev-auth", self.dev_auth)
        r.add_get("/api/me", self.me)
        r.add_post("/api/profile/sbp", self.update_sbp)

        r.add_post("/api/rooms", self.create_room)
        r.add_post("/api/rooms/join", self.join_room)
        r.add_get("/api/rooms/{room_id}", self.get_room)
        r.add_get("/api/rooms/{room_id}/stream", self.room_stream)
        r.add_patch("/api/rooms/{room_id}", self.patch_room)
        r.add_post("/api/rooms/{room_id}/guests", self.add_guest)
        r.add_patch("/api/rooms/{room_id}/members/{member_id}", self.rename_member)

        r.add_post("/api/rooms/{room_id}/expenses", self.create_expense)
        r.add_post("/api/rooms/{room_id}/receipts/manual", self.create_manual_receipt)
        r.add_post("/api/scan", self.scan_receipt)

        r.add_get("/api/bills/{bill_id}", self.get_bill)
        r.add_post("/api/bills/{bill_id}/assign-room", self.assign_bill_room)
        r.add_post("/api/bills/{bill_id}/claim", self.claim_item)
        r.add_patch("/api/bills/{bill_id}", self.patch_bill)
        r.add_post("/api/bills/{bill_id}/commit", self.commit_bill)
        r.add_post("/api/bills/{bill_id}/reopen", self.reopen_bill)
        r.add_delete("/api/bills/{bill_id}", self.delete_bill)
        r.add_post("/api/bills/{bill_id}/share-chat", self.share_bill_to_chat)
        r.add_post("/api/bills/{bill_id}/notify-members", self.notify_bill_members)
        r.add_get("/api/bills/{bill_id}/photo", self.get_bill_photo)
        r.add_post("/api/bills/{bill_id}/photo", self.upload_bill_photo)
        r.add_delete("/api/bills/{bill_id}/photo", self.delete_bill_photo)

        r.add_post("/api/rooms/{room_id}/settlements", self.create_settlement)
        r.add_post("/api/settlements/{settlement_id}/respond", self.respond_settlement)
        r.add_post("/api/rooms/{room_id}/remind", self.remind_debtors)

        if self.static_dir and self.static_dir.is_dir():
            r.add_get("/", self._serve_static)
            r.add_get("/{asset:(?:index\\.html|app\\.js|style\\.css)}", self._serve_static)

        return app

    async def _serve_static(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info.get("asset") or "index.html"
        path = self.static_dir / name
        if not path.is_file():
            raise web.HTTPNotFound()
        mime = {
            ".html": "text/html",
            ".js": "application/javascript",
            ".css": "text/css",
        }.get(path.suffix, "application/octet-stream")
        raw = path.read_bytes()
        headers = {"Cache-Control": "no-cache"}
        if "gzip" in request.headers.get("Accept-Encoding", ""):
            raw = gzip.compress(raw, compresslevel=6)
            headers["Content-Encoding"] = "gzip"
            headers["Vary"] = "Accept-Encoding"
        return web.Response(body=raw, content_type=mime, charset="utf-8", headers=headers)

    @web.middleware
    async def _error_middleware(self, request: web.Request, handler):
        if request.path.startswith("/api/"):
            origin = request.headers.get("Origin")
            if self.public_url and origin and origin != self.public_url:
                return web.json_response({"error": "Запрещённый источник запроса."}, status=403)
        try:
            return await handler(request)
        except ApiError as exc:
            return web.json_response({"error": str(exc)}, status=exc.status)
        except PermissionError as exc:
            return web.json_response({"error": str(exc)}, status=403)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except web.HTTPRequestEntityTooLarge:
            return web.json_response({"error": "Файл слишком большой (максимум 10 МБ)."}, status=413)
        except web.HTTPException:
            raise
        except Exception:
            LOG.exception("Unhandled API error on %s %s", request.method, request.path)
            return web.json_response({"error": "Ошибка сервера. Попробуйте ещё раз."}, status=500)

    async def _json(self, request: web.Request) -> dict:
        raw = await request.read()
        if len(raw) > MAX_JSON:
            raise ApiError(413, "Слишком большой JSON-запрос.")
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "Некорректный JSON.") from None
        if not isinstance(data, dict):
            raise ApiError(400, "Ожидается JSON-объект.")
        return data

    def _auth_user_id(self, request: web.Request) -> int:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            uid = verify_session_token(auth[7:].strip(), self._session_key)
            if self.store.get_user(uid):
                return uid
        # Allow fallback via signed initData header on direct requests (e.g. image fetch).
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        if init_data:
            user, _ = verify_init_data(init_data, self.bot_token)
            self.store.upsert_user(user["id"], user["name"], user["username"])
            return user["id"]
        raise ApiError(401, "Требуется авторизация.")

    def _room_payload(self, room_id: str, user_id: int) -> dict:
        my_member_id = self.store.ensure_member(room_id, user_id)
        room = self.store.get_room(room_id)
        members = self.store.room_members(room_id)
        bills = self.store.list_room_bills(room_id, limit=120)
        settlements = self.store.list_settlements(room_id, limit=100)
        balances = self.store.room_balances(room_id)
        return {
            "room": room,
            "myMemberId": my_member_id,
            "members": members,
            "bills": bills,
            "settlements": settlements,
            "balances": {
                "net": {str(k): v for k, v in balances["net"].items()},
                "debts": balances["debts"],
                "simplified": balances["simplified"],
                "pendingSettlements": balances["pendingSettlements"],
            },
        }

    def _can_access_bill(self, bill: dict, user_id: int) -> int | None:
        if bill["roomId"] is None:
            if bill["createdBy"] != user_id:
                raise PermissionError("Нет доступа к этому чеку.")
            return None
        return self.store.ensure_member(bill["roomId"], user_id)

    def save_photo_bytes(self, data: bytes, mime: str) -> str:
        ext = _MIME_EXT.get(mime)
        if not ext:
            raise ApiError(400, "Нужно фото JPEG, PNG или WebP.")
        name = f"{secrets.token_hex(12)}{ext}"
        path = self.photo_dir / name
        path.write_bytes(data)
        return name

    async def _maybe_notify_chat(self, room_id: str | None, bill: dict) -> None:
        if not room_id or not self.notify_chat:
            return
        room = self.store.get_room(room_id)
        if not room or not room.get("linkedChatId"):
            return
        members = {m["id"]: m["name"] for m in self.store.room_members(room_id)}
        payer = members.get(bill["payerMemberId"], "Участник")
        rub, kop = divmod(bill["total"], 100)
        price = f"{rub:,}".replace(",", " ") + (f",{kop:02d} ₽" if kop else " ₽")
        icon = "🧾" if bill["kind"] == "receipt" else "💸"
        detail = f"{len(bill['items'])} поз." if bill["kind"] == "receipt" else "расход"
        status_note = " · ждёт отметок" if bill["status"] == "draft" else " · записано"
        text = f"{icon} {bill['title']} · {price}\nПлатил: {payer} ({detail}{status_note})"
        try:
            await self.notify_chat(room["linkedChatId"], text, f"bill_{bill['id']}")
        except Exception as exc:
            LOG.warning("Failed to notify linked chat %s (%s)", room["linkedChatId"], type(exc).__name__)

    # ── Handlers ─────────────────────────────────────────────────────────

    def _auth_payload(self, user_info: dict, view: str, *, dev_mode: bool = False) -> dict:
        user = self.store.upsert_user(user_info["id"], user_info["name"], user_info.get("username"))
        token = issue_session_token(user["id"], self._session_key)
        rooms = self.store.list_user_rooms(user["id"])
        orphans = self.store.list_orphan_drafts(user["id"])

        invite_preview = None
        focus_bill = None
        focus_room_id = None

        if view.startswith("join_"):
            code = view[5:]
            room = self.store.get_room_by_invite(code)
            if room:
                already = self.store.get_member_id(room["id"], user["id"]) is not None
                if already:
                    focus_room_id = room["id"]
                else:
                    guests = [m for m in self.store.room_members(room["id"]) if m["isGuest"]]
                    invite_preview = {
                        "inviteCode": code,
                        "roomId": room["id"],
                        "title": room["title"],
                        "guests": [{"id": g["id"], "name": g["name"]} for g in guests],
                    }
        elif view.startswith("bill_"):
            bid = view[5:]
            bill = self.store.get_bill(bid)
            if bill and bill["status"] != "deleted":
                try:
                    self._can_access_bill(bill, user["id"])
                    focus_bill = bill
                    focus_room_id = bill["roomId"]
                except PermissionError:
                    pass
        elif view.startswith("room_"):
            rid = view[5:]
            if self.store.get_member_id(rid, user["id"]) is not None:
                focus_room_id = rid

        return {
            "token": token,
            "user": user,
            "botUsername": self.bot_username,
            "rooms": rooms,
            "orphanDrafts": orphans,
            "invite": invite_preview,
            "focusBill": focus_bill,
            "focusRoomId": focus_room_id,
            "devMode": dev_mode,
        }

    async def auth(self, request: web.Request) -> web.Response:
        init_data = request.headers.get("X-Telegram-Init-Data", "")
        launch = request.headers.get("X-Launch", "")
        user_info, view = verify_init_data(init_data, self.bot_token, launch)
        return web.json_response(self._auth_payload(user_info, view))

    async def dev_auth(self, request: web.Request) -> web.Response:
        if not self.dev_local_auth or request.remote not in ("127.0.0.1", "::1"):
            raise ApiError(404, "Not found")
        body = await self._json(request)
        uid = body.get("userId", 1001)
        if type(uid) is not int or uid <= 0:
            raise ApiError(400, "Invalid userId")
        name = str(body.get("name") or f"Тест {uid}")[:40]
        launch = str(body.get("launch") or request.headers.get("X-Launch", ""))[:80]
        return web.json_response(self._auth_payload({"id": uid, "name": name, "username": f"dev_{uid}"}, launch, dev_mode=True))

    async def me(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        return web.json_response({
            "user": self.store.get_user(uid),
            "botUsername": self.bot_username,
            "rooms": self.store.list_user_rooms(uid),
            "orphanDrafts": self.store.list_orphan_drafts(uid),
        })

    async def update_sbp(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        body = await self._json(request)
        user = self.store.update_sbp(
            uid,
            str(body.get("phone") or ""),
            str(body.get("bank") or ""),
            str(body.get("note") or ""),
        )
        return web.json_response({"user": user})

    async def create_room(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        body = await self._json(request)
        room = self.store.create_room(uid, str(body.get("title") or ""))
        return web.json_response({
            "rooms": self.store.list_user_rooms(uid),
            **self._room_payload(room["id"], uid),
        })

    async def join_room(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        body = await self._json(request)
        code = str(body.get("inviteCode") or "").strip()
        room = self.store.get_room_by_invite(code)
        if not room:
            raise ApiError(404, "Комната по этой ссылке не найдена.")
        user = self.store.get_user(uid)
        claim_guest_id = body.get("claimGuestId")
        if claim_guest_id is not None and type(claim_guest_id) is not int:
            raise ApiError(400, "Некорректный ID гостя.")
        self.store.join_room(room["id"], uid, user["name"], user["username"], claim_guest_id=claim_guest_id)
        self._broadcast_room(room["id"], "room")
        return web.json_response({
            "rooms": self.store.list_user_rooms(uid),
            **self._room_payload(room["id"], uid),
        })

    async def get_room(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        return web.json_response(self._room_payload(room_id, uid))

    async def room_stream(self, request: web.Request) -> web.StreamResponse:
        token = request.query.get("token", "").strip()
        if token:
            uid = verify_session_token(token, self._session_key)
            if not self.store.get_user(uid):
                raise ApiError(401, "Требуется авторизация.")
        else:
            uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        self.store.ensure_member(room_id, uid)

        response = web.StreamResponse(
            status=200,
            headers={
                "Content-Type": "text/event-stream; charset=utf-8",
                "Cache-Control": "no-cache, no-store",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
        await response.prepare(request)
        queue: asyncio.Queue = asyncio.Queue(maxsize=16)
        self._room_streams.setdefault(room_id, set()).add(queue)
        try:
            await response.write(b": connected\n\n")
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=20.0)
                except asyncio.TimeoutError:
                    await response.write(b": ping\n\n")
                    continue
                if msg is None:
                    break
                await response.write(f"data: {msg}\n\n".encode("utf-8"))
        except (ConnectionResetError, asyncio.CancelledError, web.HTTPException):
            pass
        finally:
            subs = self._room_streams.get(room_id)
            if subs:
                subs.discard(queue)
                if not subs:
                    self._room_streams.pop(room_id, None)
        return response

    async def patch_room(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        self.store.ensure_member(room_id, uid)
        body = await self._json(request)
        kwargs = {}
        if "title" in body:
            kwargs["title"] = str(body["title"])
        if "simplifyDebts" in body:
            kwargs["simplify_debts"] = bool(body["simplifyDebts"])
        if body.get("unlinkChat"):
            kwargs["linked_chat_id"] = None
        self.store.update_room(room_id, **kwargs)
        self._broadcast_room(room_id, "room")
        return web.json_response(self._room_payload(room_id, uid))

    async def add_guest(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        self.store.ensure_member(room_id, uid)
        body = await self._json(request)
        guest = self.store.add_guest(room_id, str(body.get("name") or ""))
        self._broadcast_room(room_id, "room")
        return web.json_response({"guest": guest, **self._room_payload(room_id, uid)})

    async def rename_member(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        self.store.ensure_member(room_id, uid)
        try:
            member_id = int(request.match_info["member_id"])
        except ValueError:
            raise ApiError(400, "Некорректный ID участника.") from None
        body = await self._json(request)
        self.store.rename_member(room_id, member_id, str(body.get("name") or ""))
        return web.json_response(self._room_payload(room_id, uid))

    async def create_expense(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        my_mid = self.store.ensure_member(room_id, uid)
        body = await self._json(request)
        payer = body.get("payerMemberId")
        if payer is None:
            payer = my_mid
        bill = self.store.create_expense(
            room_id,
            uid,
            title=str(body.get("title") or ""),
            total=body.get("total"),
            payer_member_id=payer,
            split_mode=str(body.get("splitMode") or "equal"),
            splits=body.get("splits"),
            commit=bool(body.get("commit", True)),
        )
        if body.get("notifyChat"):
            await self._maybe_notify_chat(room_id, bill)
        self._broadcast_room(room_id, "bill", bill_id=bill["id"])
        return web.json_response({"bill": bill, **self._room_payload(room_id, uid)})

    async def create_manual_receipt(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        my_mid = self.store.ensure_member(room_id, uid)
        body = await self._json(request)
        raw_items = body.get("items")
        if not isinstance(raw_items, list) or not raw_items:
            raise ApiError(400, "Добавьте хотя бы одну позицию.")
        items = []
        for row in raw_items:
            if not isinstance(row, dict):
                raise ApiError(400, "Некорректная позиция.")
            name = str(row.get("name") or "").strip()
            amt = row.get("amount")
            if not name or type(amt) is not int or amt < 0:
                raise ApiError(400, "Проверьте название и сумму каждой позиции.")
            items.append(Item(name=name[:100], amount=amt))
        subtotal = sum(i.amount for i in items)
        adj = body.get("adjustmentAmount", 0)
        if type(adj) is not int:
            raise ApiError(400, "Некорректная корректировка.")
        receipt = Receipt(
            items=items,
            total=subtotal + adj,
            title=str(body.get("title") or "Чек"),
            source="manual",
            discount=adj,
        )
        payer = body.get("payerMemberId") or my_mid
        bill = self.store.create_receipt_draft(room_id, uid, receipt, payer_member_id=payer)
        self._broadcast_room(room_id, "bill", bill_id=bill["id"])
        return web.json_response({"bill": bill, **self._room_payload(room_id, uid)})

    async def scan_receipt(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.headers.get("X-Room-Id") or None
        my_mid = None
        if room_id:
            my_mid = self.store.ensure_member(room_id, uid)

        raw = await asyncio.wait_for(request.read(), timeout=30)
        if not raw or len(raw) > MAX_PHOTO:
            raise ApiError(413, "Фото должно быть не пустым и до 10 МБ.")
        mime = detect_image_mime(raw)
        if not mime:
            raise ApiError(400, "Поддерживаются только JPEG, PNG и WebP.")

        photo_name = self.save_photo_bytes(raw, mime)
        async with self._scan_lock:
            try:
                receipt = await asyncio.to_thread(self.scanner.scan_smart, raw)
            except ValueError as exc:
                raise ApiError(422, str(exc)) from None
            except Exception:
                LOG.exception("Receipt scan failed")
                raise ApiError(422, "Не удалось прочитать фото. Попробуйте более чёткий снимок.") from None

        if not receipt.receipt_id:
            # Stable hash fallback for identical image deduplication.
            img_hash = hashlib.sha256(raw).hexdigest()
            receipt = Receipt(
                items=receipt.items,
                total=receipt.total,
                qr_total=receipt.qr_total,
                receipt_id=img_hash,
                skipped=receipt.skipped,
                title=receipt.title,
                date=receipt.date,
                source=receipt.source,
                dropped=receipt.dropped,
                discount=receipt.discount,
            )

        if room_id:
            dup = self.store.find_duplicate_receipt(room_id, receipt.receipt_id)
            if dup is not None:
                return web.json_response({
                    "bill": dup,
                    "duplicate": True,
                    **self._room_payload(room_id, uid),
                })

        bill = self.store.create_receipt_draft(
            room_id, uid, receipt, payer_member_id=my_mid, photo_path=photo_name,
        )
        payload = {"bill": bill, "duplicate": False}
        if room_id:
            self._broadcast_room(room_id, "bill", bill_id=bill["id"])
            payload.update(self._room_payload(room_id, uid))
        return web.json_response(payload)

    async def get_bill(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill = self.store.get_bill(request.match_info["bill_id"])
        if not bill or bill["status"] == "deleted":
            raise ApiError(404, "Чек не найден.")
        self._can_access_bill(bill, uid)
        return web.json_response({"bill": bill})

    async def assign_bill_room(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        body = await self._json(request)
        room_id = str(body.get("roomId") or "")
        bill = self.store.assign_bill_room(request.match_info["bill_id"], room_id, uid)
        self._broadcast_room(room_id, "bill", bill_id=bill["id"])
        return web.json_response({"bill": bill, **self._room_payload(room_id, uid)})

    async def claim_item(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill_id = request.match_info["bill_id"]
        existing = self.store.get_bill(bill_id)
        if not existing or existing["status"] == "deleted":
            raise ApiError(404, "Чек не найден.")
        my_mid = self._can_access_bill(existing, uid)
        body = await self._json(request)
        item_id = body.get("itemId")
        member_id = body.get("memberId", my_mid)
        weight = body.get("weight")
        if type(item_id) is not int or type(member_id) is not int or type(weight) is not int:
            raise ApiError(400, "Проверьте параметры выбора позиции.")
        bill = self.store.set_item_claim(bill_id, item_id, member_id, weight)
        self._broadcast_room(bill["roomId"], "claim", bill_id=bill_id)
        resp = {"bill": bill}
        if bill["roomId"] and bill["status"] == "committed":
            bal = self.store.room_balances(bill["roomId"])
            resp["balances"] = {
                "net": {str(k): v for k, v in bal["net"].items()},
                "debts": bal["debts"],
                "simplified": bal["simplified"],
                "pendingSettlements": bal["pendingSettlements"],
            }
        return web.json_response(resp)

    async def patch_bill(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill_id = request.match_info["bill_id"]
        existing = self.store.get_bill(bill_id)
        if not existing or existing["status"] == "deleted":
            raise ApiError(404, "Операция не найдена.")
        self._can_access_bill(existing, uid)
        body = await self._json(request)
        bill = self.store.update_bill(
            bill_id,
            title=body["title"] if "title" in body else None,
            payer_member_id=body["payerMemberId"] if "payerMemberId" in body else None,
            split_mode=body["splitMode"] if "splitMode" in body else None,
            total=body["total"] if "total" in body else None,
            adjustment_amount=body["adjustmentAmount"] if "adjustmentAmount" in body else None,
            adjustment_label=body["adjustmentLabel"] if "adjustmentLabel" in body else None,
            items=body["items"] if "items" in body else None,
            splits=body["splits"] if "splits" in body else None,
            restore_item_id=body["restoreItemId"] if "restoreItemId" in body else None,
        )
        resp = {"bill": bill}
        if bill["roomId"]:
            self._broadcast_room(bill["roomId"], "bill", bill_id=bill_id)
            resp.update(self._room_payload(bill["roomId"], uid))
        return web.json_response(resp)

    async def commit_bill(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill_id = request.match_info["bill_id"]
        existing = self.store.get_bill(bill_id)
        if not existing or existing["status"] == "deleted":
            raise ApiError(404, "Чек не найден.")
        self._can_access_bill(existing, uid)
        body = await self._json(request)
        bill = self.store.commit_bill(bill_id)
        if body.get("notifyChat"):
            await self._maybe_notify_chat(bill["roomId"], bill)
        self._broadcast_room(bill["roomId"], "bill", bill_id=bill_id)
        return web.json_response({"bill": bill, **self._room_payload(bill["roomId"], uid)})

    async def reopen_bill(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill_id = request.match_info["bill_id"]
        existing = self.store.get_bill(bill_id)
        if not existing or existing["status"] == "deleted":
            raise ApiError(404, "Чек не найден.")
        self._can_access_bill(existing, uid)
        bill = self.store.reopen_bill(bill_id)
        self._broadcast_room(bill["roomId"], "bill", bill_id=bill_id)
        return web.json_response({"bill": bill, **self._room_payload(bill["roomId"], uid)})

    async def delete_bill(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill_id = request.match_info["bill_id"]
        existing = self.store.get_bill(bill_id)
        if not existing or existing["status"] == "deleted":
            raise ApiError(404, "Операция уже удалена.")
        self._can_access_bill(existing, uid)
        self.store.delete_bill(bill_id)
        if existing["roomId"]:
            self._broadcast_room(existing["roomId"], "bill", bill_id=bill_id)
            return web.json_response(self._room_payload(existing["roomId"], uid))
        return web.json_response({"deleted": True, "orphanDrafts": self.store.list_orphan_drafts(uid)})

    async def share_bill_to_chat(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill = self.store.get_bill(request.match_info["bill_id"])
        if not bill or bill["status"] == "deleted":
            raise ApiError(404, "Чек не найден.")
        self._can_access_bill(bill, uid)
        if not bill["roomId"]:
            raise ApiError(400, "Сначала выберите комнату.")
        room = self.store.get_room(bill["roomId"])
        if not room or not room.get("linkedChatId"):
            raise ApiError(400, "К этой комнате не привязан групповой чат.")
        await self._maybe_notify_chat(bill["roomId"], bill)
        return web.json_response({"sent": True})

    async def notify_bill_members(self, request: web.Request) -> web.Response:
        """Notify selected (or unclaimed) room members in DM to open this receipt and claim their items."""
        uid = self._auth_user_id(request)
        bill_id = request.match_info["bill_id"]
        bill = self.store.get_bill(bill_id)
        if not bill or bill["status"] == "deleted":
            raise ApiError(404, "Чек не найден.")
        my_mid = self._can_access_bill(bill, uid)
        if not bill["roomId"]:
            raise ApiError(400, "Сначала выберите комнату.")
        body = await self._json(request)
        room = self.store.get_room(bill["roomId"])
        members = self.store.room_members(bill["roomId"])
        members_by_id = {m["id"]: m for m in members}
        sender = members_by_id[my_mid]["name"] if my_mid in members_by_id else "Участник"

        custom_msg = str(body.get("message") or "").strip()
        if len(custom_msg) > 300:
            raise ApiError(400, "Сообщение не должно быть длиннее 300 символов.")

        raw_ids = body.get("memberIds")
        if raw_ids is not None:
            if not isinstance(raw_ids, list) or not raw_ids or any(type(x) is not int for x in raw_ids):
                raise ApiError(400, "Выберите хотя бы одного участника.")
            recipients = [
                members_by_id[mid]
                for mid in dict.fromkeys(raw_ids)
                if mid in members_by_id and mid != my_mid and not members_by_id[mid]["isGuest"] and members_by_id[mid]["userId"]
            ]
        else:
            claimed_mids = {c["memberId"] for it in bill["items"] for c in it["claims"]}
            targets = [m for m in members if m["id"] != my_mid and not m["isGuest"] and m["userId"]]
            unclaimed_targets = [m for m in targets if m["id"] not in claimed_mids]
            recipients = unclaimed_targets or targets

        if not recipients:
            return web.json_response({"sent": [], "failed": [], "previews": [], "empty": True})

        lines = [f"Комната «{room['title']}»", f"\n{sender} загрузил чек «{bill['title']}» на {money(bill['total'])}."]
        if custom_msg:
            lines.append(f"\n{sender}: {custom_msg}")
        else:
            lines.append("Отметь свои позиции.")
        text = "\n".join(lines)

        now = time()
        sent, failed, previews = [], [], []
        for m in recipients:
            cd_key = (f"bill:{bill_id}", uid, m["userId"])
            if now - self._remind_cooldowns.get(cd_key, 0.0) < 60:
                failed.append({"memberId": m["id"], "name": m["name"], "reason": "уже звали минуту назад"})
                continue
            if self.dev_local_auth and m["userId"] <= 10000:
                LOG.info("[DEV BILL NOTIFY] to=%s (%s): %s", m["name"], m["userId"], text.replace("\n", " | "))
                self._remind_cooldowns[cd_key] = now
                sent.append({"memberId": m["id"], "name": m["name"]})
                previews.append({"name": m["name"], "text": text})
                continue
            if not self.send_dm:
                failed.append({"memberId": m["id"], "name": m["name"], "reason": "отправка недоступна"})
                continue
            try:
                await self.send_dm(m["userId"], text, f"bill_{bill_id}")
            except Exception as exc:
                LOG.info("Could not notify member %s for bill %s (%s)", m["userId"], bill_id, type(exc).__name__)
                failed.append({"memberId": m["id"], "name": m["name"], "reason": "не запускал бота в личке"})
            else:
                self._remind_cooldowns[cd_key] = now
                sent.append({"memberId": m["id"], "name": m["name"]})
                previews.append({"name": m["name"], "text": text})

        return web.json_response({"sent": sent, "failed": failed, "previews": previews})

    async def get_bill_photo(self, request: web.Request) -> web.StreamResponse:
        uid = self._auth_user_id(request)
        bill = self.store.get_bill(request.match_info["bill_id"])
        if not bill or bill["status"] == "deleted" or not bill.get("photoPath"):
            raise ApiError(404, "Фото чека недоступно.")
        self._can_access_bill(bill, uid)
        photo_file = (self.photo_dir / Path(bill["photoPath"]).name).resolve()
        if not str(photo_file).startswith(str(self.photo_dir.resolve())) or not photo_file.is_file():
            raise ApiError(404, "Файл фото не найден.")
        data = photo_file.read_bytes()
        mime = detect_image_mime(data) or "image/jpeg"
        return web.Response(body=data, content_type=mime, headers={"Cache-Control": "private, max-age=300"})

    async def upload_bill_photo(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill_id = request.match_info["bill_id"]
        existing = self.store.get_bill(bill_id)
        if not existing or existing["status"] == "deleted":
            raise ApiError(404, "Операция не найдена.")
        self._can_access_bill(existing, uid)
        raw = await asyncio.wait_for(request.read(), timeout=30)
        if not raw or len(raw) > MAX_PHOTO:
            raise ApiError(413, "Фото должно быть не пустым и до 10 МБ.")
        mime = detect_image_mime(raw)
        if not mime:
            raise ApiError(400, "Поддерживаются только JPEG, PNG и WebP.")
        old_path = existing.get("photoPath")
        photo_name = self.save_photo_bytes(raw, mime)
        bill = self.store.set_bill_photo(bill_id, photo_name)
        if old_path:
            try:
                (self.photo_dir / Path(old_path).name).unlink(missing_ok=True)
            except OSError:
                pass
        payload = {"bill": bill}
        if bill["roomId"]:
            payload.update(self._room_payload(bill["roomId"], uid))
        return web.json_response(payload)

    async def delete_bill_photo(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        bill_id = request.match_info["bill_id"]
        existing = self.store.get_bill(bill_id)
        if not existing or existing["status"] == "deleted":
            raise ApiError(404, "Операция не найдена.")
        self._can_access_bill(existing, uid)
        old_path = existing.get("photoPath")
        bill = self.store.set_bill_photo(bill_id, None)
        if old_path:
            try:
                (self.photo_dir / Path(old_path).name).unlink(missing_ok=True)
            except OSError:
                pass
        payload = {"bill": bill}
        if bill["roomId"]:
            payload.update(self._room_payload(bill["roomId"], uid))
        return web.json_response(payload)

    async def create_settlement(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        my_mid = self.store.ensure_member(room_id, uid)
        body = await self._json(request)
        from_mid = body.get("fromMemberId")
        to_mid = body.get("toMemberId")
        amount = body.get("amount")
        if type(from_mid) is not int or type(to_mid) is not int or type(amount) is not int:
            raise ApiError(400, "Укажите отправителя, получателя и сумму.")
        # Creditor (or anyone for a guest creditor) can confirm immediately; debtor creates pending request.
        members_by_id = {m["id"]: m for m in self.store.room_members(room_id)}
        to_member = members_by_id.get(to_mid)
        if not to_member or from_mid not in members_by_id:
            raise ApiError(400, "Участники не найдены.")
        can_confirm_immediately = (my_mid == to_mid) or bool(to_member["isGuest"])
        confirm_now = bool(body.get("confirmNow", can_confirm_immediately)) and can_confirm_immediately
        settlement = self.store.create_settlement(
            room_id, from_mid, to_mid, amount, uid,
            confirm_now=confirm_now, note=str(body.get("note") or ""),
        )
        self._broadcast_room(room_id, "settlement")
        return web.json_response({"settlement": settlement, **self._room_payload(room_id, uid)})

    async def respond_settlement(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        sid = request.match_info["settlement_id"]
        s = self.store.get_settlement(sid)
        if not s or s["status"] == "deleted":
            raise ApiError(404, "Запись о возврате не найдена.")
        my_mid = self.store.ensure_member(s["roomId"], uid)
        body = await self._json(request)
        action = body.get("action")
        if action == "confirm":
            members_by_id = {m["id"]: m for m in self.store.room_members(s["roomId"])}
            to_m = members_by_id.get(s["to"])
            if my_mid != s["to"] and not (to_m and to_m["isGuest"]):
                raise PermissionError("Подтвердить получение может только получатель.")
            self.store.update_settlement_status(sid, "confirmed")
        elif action == "reject":
            if my_mid != s["to"]:
                raise PermissionError("Отклонить запрос может только получатель.")
            self.store.update_settlement_status(sid, "rejected")
        elif action == "delete":
            if s["initiatedBy"] != uid and my_mid != s["to"]:
                raise PermissionError("Удалить запись может её автор или получатель.")
            self.store.update_settlement_status(sid, "deleted")
        else:
            raise ApiError(400, "Неизвестное действие.")
        self._broadcast_room(s["roomId"], "settlement")
        return web.json_response(self._room_payload(s["roomId"], uid))

    async def remind_debtors(self, request: web.Request) -> web.Response:
        uid = self._auth_user_id(request)
        room_id = request.match_info["room_id"]
        my_mid = self.store.ensure_member(room_id, uid)
        room = self.store.get_room(room_id)
        body = await self._json(request)

        raw_ids = body.get("memberIds")
        if not isinstance(raw_ids, list) or not raw_ids or any(type(x) is not int for x in raw_ids):
            raise ApiError(400, "Выберите хотя бы одного должника.")
        target_ids = list(dict.fromkeys(raw_ids))

        custom_msg = str(body.get("message") or "").strip()
        if len(custom_msg) > 400:
            raise ApiError(400, "Сообщение не должно быть длиннее 400 символов.")

        balances = self.store.room_balances(room_id)
        owed_to_me = {d["from"]: d["amount"] for d in balances["debts"] if d["to"] == my_mid}
        members_by_id = {m["id"]: m for m in self.store.room_members(room_id)}
        me_member = members_by_id.get(my_mid)
        sender_name = me_member["name"] if me_member else "Участник"
        sbp = me_member["sbp"] if me_member else {"phone": "", "bank": "", "note": ""}

        now = time()
        sent = []
        failed = []
        previews = []

        for mid in target_ids:
            amt = owed_to_me.get(mid)
            m = members_by_id.get(mid)
            if not m or not amt:
                failed.append({"memberId": mid, "name": m["name"] if m else str(mid), "reason": "нет долга"})
                continue
            if m["isGuest"] or not m["userId"]:
                failed.append({"memberId": mid, "name": m["name"], "reason": "гость без Telegram"})
                continue

            cd_key = (room_id, uid, m["userId"])
            last_sent = self._remind_cooldowns.get(cd_key, 0.0)
            if now - last_sent < 60:
                failed.append({"memberId": mid, "name": m["name"], "reason": "уже отправляли минуту назад"})
                continue

            lines = [f"Комната «{room['title']}»"]
            if custom_msg:
                lines.append(f"\n{sender_name}: {custom_msg}")
            else:
                lines.append(f"\n{sender_name} напоминает о переводе.")
            lines.append(f"\nК возврату: {money(amt)}")
            if sbp.get("phone"):
                sbp_line = f"СБП: {sbp['phone']}" + (f", {sbp['bank']}" if sbp.get("bank") else "")
                if sbp.get("note"):
                    sbp_line += f" ({sbp['note']})"
                lines.append(sbp_line)
            text = "\n".join(lines)

            # In local DEV mode for synthetic dev user IDs (<= 10000), simulate delivery cleanly.
            if self.dev_local_auth and m["userId"] <= 10000:
                LOG.info("[DEV REMIND] to=%s (%s): %s", m["name"], m["userId"], text.replace("\n", " | "))
                self._remind_cooldowns[cd_key] = now
                sent.append({"memberId": mid, "name": m["name"], "amount": amt})
                previews.append({"name": m["name"], "text": text})
                continue

            if not self.send_dm:
                failed.append({"memberId": mid, "name": m["name"], "reason": "отправка недоступна"})
                continue
            try:
                await self.send_dm(m["userId"], text, f"room_{room_id}")
            except Exception as exc:
                LOG.info("Could not send reminder DM to %s (%s)", m["userId"], type(exc).__name__)
                failed.append({"memberId": mid, "name": m["name"], "reason": "не запускал бота в личке"})
            else:
                self._remind_cooldowns[cd_key] = now
                sent.append({"memberId": mid, "name": m["name"], "amount": amt})
                previews.append({"name": m["name"], "text": text})

        return web.json_response({"sent": sent, "failed": failed, "previews": previews})
