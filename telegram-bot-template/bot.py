#!/usr/bin/env python3
"""
Telegram business bot template (stdlib only, zero dependencies).

Features
--------
- Language selection: zh / en / pt / ru / es, re-select with /language
- Menu commands: /start /help /contact /order /status (+ admin commands)
- Order state machine with transition validation
- Admin notification on new orders (ADMIN_CHAT_ID env var)
- Membership expiry check: remind before expiry, expire/remove after
- Long polling getUpdates with offset + processed-id deduplication
- JSON file data layer (atomic writes). Swap Store for sqlite if you outgrow it.
- Payment is an interface only (PaymentProvider); no real charging here.

No real token in code: configuration comes from environment variables.
See README.md and .env.example.
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Optional

# --------------------------------------------------------------------------
# i18n
# --------------------------------------------------------------------------

LANGUAGES = ("zh", "en", "pt", "ru", "es")
LANGUAGE_NAMES = {
    "zh": "中文",
    "en": "English",
    "pt": "Português",
    "ru": "Русский",
    "es": "Español",
}
DEFAULT_LANGUAGE = "en"

STRINGS: dict[str, dict[str, str]] = {
    "zh": {
        "choose_language": "请选择语言 / Please choose a language:",
        "language_set": "语言已设为中文。",
        "welcome": "欢迎！发送 /help 查看可用命令。",
        "help": "命令：\n/start 开始\n/help 帮助\n/contact 联系客服\n/language 切换语言\n/order <商品> 创建订单\n/status <订单号> 查询订单",
        "contact": "客服会尽快回复你，请直接留言说明需求。",
        "order_created": "订单已创建：{order_id}（{item}），状态：{status}，等待确认。",
        "order_status": "订单 {order_id}：{item}，状态：{status}",
        "order_not_found": "找不到该订单。",
        "order_usage": "用法：/order <商品名称>",
        "status_usage": "用法：/status <订单号>",
        "unknown": "没看懂，发送 /help 查看命令。",
        "not_admin": "该命令仅管理员可用。",
        "order_updated": "订单 {order_id} 状态已更新为：{status}",
        "invalid_transition": "不允许的状态转换：{old} -> {new}",
        "membership_expiring": "你的会员将于 {expires_at} 到期，请及时续费。",
        "membership_expired": "你的会员已于 {expires_at} 到期，已移除会员权限。",
    },
    "en": {
        "choose_language": "Please choose a language:",
        "language_set": "Language set to English.",
        "welcome": "Welcome! Send /help to see available commands.",
        "help": "Commands:\n/start Start\n/help Help\n/contact Contact support\n/language Change language\n/order <item> Create an order\n/status <order_id> Check an order",
        "contact": "Support will reply soon. Leave a message describing what you need.",
        "order_created": "Order created: {order_id} ({item}), status: {status}, awaiting confirmation.",
        "order_status": "Order {order_id}: {item}, status: {status}",
        "order_not_found": "Order not found.",
        "order_usage": "Usage: /order <item name>",
        "status_usage": "Usage: /status <order_id>",
        "unknown": "I didn't understand that. Send /help for commands.",
        "not_admin": "This command is for admins only.",
        "order_updated": "Order {order_id} status updated to: {status}",
        "invalid_transition": "Invalid status transition: {old} -> {new}",
        "membership_expiring": "Your membership expires at {expires_at}. Please renew in time.",
        "membership_expired": "Your membership expired at {expires_at} and access was removed.",
    },
    "pt": {
        "choose_language": "Escolha um idioma:",
        "language_set": "Idioma definido para Português.",
        "welcome": "Bem-vindo! Envie /help para ver os comandos.",
        "help": "Comandos:\n/start Iniciar\n/help Ajuda\n/contact Falar com o suporte\n/language Mudar idioma\n/order <item> Criar pedido\n/status <order_id> Consultar pedido",
        "contact": "O suporte responderá em breve. Deixe uma mensagem com o que você precisa.",
        "order_created": "Pedido criado: {order_id} ({item}), status: {status}, aguardando confirmação.",
        "order_status": "Pedido {order_id}: {item}, status: {status}",
        "order_not_found": "Pedido não encontrado.",
        "order_usage": "Uso: /order <nome do item>",
        "status_usage": "Uso: /status <order_id>",
        "unknown": "Não entendi. Envie /help para ver os comandos.",
        "not_admin": "Este comando é apenas para administradores.",
        "order_updated": "Status do pedido {order_id} atualizado para: {status}",
        "invalid_transition": "Transição de status inválida: {old} -> {new}",
        "membership_expiring": "Sua assinatura vence em {expires_at}. Renove a tempo.",
        "membership_expired": "Sua assinatura venceu em {expires_at} e o acesso foi removido.",
    },
    "ru": {
        "choose_language": "Выберите язык:",
        "language_set": "Язык установлен: Русский.",
        "welcome": "Добро пожаловать! Отправьте /help, чтобы увидеть команды.",
        "help": "Команды:\n/start Старт\n/help Помощь\n/contact Связаться с поддержкой\n/language Сменить язык\n/order <товар> Создать заказ\n/status <order_id> Проверить заказ",
        "contact": "Поддержка скоро ответит. Опишите, что вам нужно.",
        "order_created": "Заказ создан: {order_id} ({item}), статус: {status}, ожидает подтверждения.",
        "order_status": "Заказ {order_id}: {item}, статус: {status}",
        "order_not_found": "Заказ не найден.",
        "order_usage": "Использование: /order <название товара>",
        "status_usage": "Использование: /status <order_id>",
        "unknown": "Не понял. Отправьте /help, чтобы увидеть команды.",
        "not_admin": "Эта команда только для администраторов.",
        "order_updated": "Статус заказа {order_id} обновлён: {status}",
        "invalid_transition": "Недопустимый переход статуса: {old} -> {new}",
        "membership_expiring": "Ваша подписка истекает {expires_at}. Продлите вовремя.",
        "membership_expired": "Ваша подписка истекла {expires_at}, доступ удалён.",
    },
    "es": {
        "choose_language": "Elige un idioma:",
        "language_set": "Idioma establecido: Español.",
        "welcome": "¡Bienvenido! Envía /help para ver los comandos.",
        "help": "Comandos:\n/start Inicio\n/help Ayuda\n/contact Contactar soporte\n/language Cambiar idioma\n/order <artículo> Crear un pedido\n/status <order_id> Consultar un pedido",
        "contact": "El soporte responderá pronto. Deja un mensaje con lo que necesitas.",
        "order_created": "Pedido creado: {order_id} ({item}), estado: {status}, esperando confirmación.",
        "order_status": "Pedido {order_id}: {item}, estado: {status}",
        "order_not_found": "Pedido no encontrado.",
        "order_usage": "Uso: /order <nombre del artículo>",
        "status_usage": "Uso: /status <order_id>",
        "unknown": "No lo entendí. Envía /help para ver los comandos.",
        "not_admin": "Este comando es solo para administradores.",
        "order_updated": "Estado del pedido {order_id} actualizado a: {status}",
        "invalid_transition": "Transición de estado no válida: {old} -> {new}",
        "membership_expiring": "Tu membresía vence el {expires_at}. Renueva a tiempo.",
        "membership_expired": "Tu membresía venció el {expires_at} y se retiró el acceso.",
    },
}


def t(lang: str, key: str, **kwargs: Any) -> str:
    """Translate `key` for `lang`, falling back to English, then the key itself."""
    table = STRINGS.get(lang) or STRINGS[DEFAULT_LANGUAGE]
    text = table.get(key) or STRINGS[DEFAULT_LANGUAGE].get(key) or key
    return text.format(**kwargs) if kwargs else text


def language_keyboard() -> dict:
    """Inline keyboard with one button per language; callback_data = 'lang:<code>'."""
    return {
        "inline_keyboard": [
            [{"text": LANGUAGE_NAMES[code], "callback_data": f"lang:{code}"}]
            for code in LANGUAGES
        ]
    }


# --------------------------------------------------------------------------
# Order state machine
# --------------------------------------------------------------------------

class OrderStatus(str, Enum):
    CREATED = "created"                        # 创建
    PENDING_CONFIRMATION = "pending_confirmation"  # 待确认
    CONFIRMED = "confirmed"                    # 已确认
    DELIVERED = "delivered"                    # 已交付 (terminal)
    CANCELLED = "cancelled"                    # 已取消 (terminal)


# Allowed transitions. Terminal states map to the empty set.
TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.CREATED: frozenset(
        {OrderStatus.PENDING_CONFIRMATION, OrderStatus.CANCELLED}
    ),
    OrderStatus.PENDING_CONFIRMATION: frozenset(
        {OrderStatus.CONFIRMED, OrderStatus.CANCELLED}
    ),
    OrderStatus.CONFIRMED: frozenset(
        {OrderStatus.DELIVERED, OrderStatus.CANCELLED}
    ),
    OrderStatus.DELIVERED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
}


class InvalidTransition(ValueError):
    """Raised when an order status transition is not allowed."""


def can_transition(old: OrderStatus, new: OrderStatus) -> bool:
    return new in TRANSITIONS.get(old, frozenset())


def _now_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat()


@dataclass
class Order:
    order_id: str
    chat_id: int
    item: str
    status: OrderStatus = OrderStatus.CREATED
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    history: list[dict] = field(default_factory=list)

    def transition(self, new: OrderStatus, now: Optional[datetime] = None) -> None:
        if not can_transition(self.status, new):
            raise InvalidTransition(f"{self.status.value} -> {new.value}")
        old = self.status
        self.status = new
        self.updated_at = _now_iso(now)
        self.history.append(
            {"from": old.value, "to": new.value, "at": self.updated_at}
        )

    def to_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "chat_id": self.chat_id,
            "item": self.item,
            "status": self.status.value,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "history": list(self.history),
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Order":
        return cls(
            order_id=data["order_id"],
            chat_id=int(data["chat_id"]),
            item=data["item"],
            status=OrderStatus(data["status"]),
            created_at=data.get("created_at") or _now_iso(),
            updated_at=data.get("updated_at") or _now_iso(),
            history=list(data.get("history") or []),
        )


# --------------------------------------------------------------------------
# Data layer: JSON file (atomic replace). Interface is small on purpose so a
# sqlite implementation can drop in later without touching Bot.
# --------------------------------------------------------------------------

MAX_PROCESSED_IDS = 2000  # cap the dedup record; offset is the primary guard


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {
            "offset": 0,
            "processed_update_ids": [],
            "users": {},    # str(chat_id) -> {lang, membership_expires_at, reminded_for, expired}
            "orders": {},   # order_id -> order dict
        }
        self._load()

    def _load(self) -> None:
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (json.JSONDecodeError, OSError):
                # Corrupt file: start fresh rather than crash-looping the bot.
                # The bad file is left on disk for inspection until next save.
                pass

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            tmp.write_text(
                json.dumps(self.data, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)  # atomic on POSIX

    # -- dedup / offset -----------------------------------------------------
    @property
    def offset(self) -> int:
        return int(self.data.get("offset") or 0)

    def is_processed(self, update_id: int) -> bool:
        return update_id in set(self.data.get("processed_update_ids") or [])

    def mark_processed(self, update_id: int) -> None:
        ids = list(self.data.get("processed_update_ids") or [])
        if update_id not in ids:
            ids.append(update_id)
        self.data["processed_update_ids"] = ids[-MAX_PROCESSED_IDS:]
        # getUpdates offset = next update_id to fetch; advancing it confirms
        # all updates below it to Telegram.
        self.data["offset"] = max(self.offset, update_id + 1)

    # -- users --------------------------------------------------------------
    def get_user(self, chat_id: int) -> dict:
        return dict(self.data["users"].get(str(chat_id)) or {})

    def set_user(self, chat_id: int, **fields: Any) -> dict:
        user = self.data["users"].setdefault(str(chat_id), {})
        user.update(fields)
        return dict(user)

    def all_users(self) -> dict[str, dict]:
        return {k: dict(v) for k, v in self.data["users"].items()}

    # -- orders -------------------------------------------------------------
    def put_order(self, order: Order) -> None:
        self.data["orders"][order.order_id] = order.to_dict()

    def get_order(self, order_id: str) -> Optional[Order]:
        raw = self.data["orders"].get(order_id)
        return Order.from_dict(raw) if raw else None


# --------------------------------------------------------------------------
# Telegram client (urllib; transport injectable for tests)
# --------------------------------------------------------------------------

# transport(method, payload) -> parsed JSON dict of the Bot API response
Transport = Callable[[str, dict], dict]


class TelegramClient:
    def __init__(self, token: str, transport: Optional[Transport] = None,
                 timeout: int = 35):
        if not token:
            raise ValueError("BOT_TOKEN is required (set it via environment)")
        self._token = token
        self._timeout = timeout
        self._transport = transport or self._http_transport

    def _http_transport(self, method: str, payload: dict) -> dict:
        url = f"https://api.telegram.org/bot{self._token}/{method}"
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Telegram API {method} failed: {exc}") from exc

    def call(self, method: str, **payload: Any) -> Any:
        result = self._transport(method, payload)
        if not result.get("ok"):
            raise RuntimeError(
                f"Telegram API {method} error: {result.get('description')}"
            )
        return result.get("result")

    def get_updates(self, offset: int, timeout: int = 30) -> list[dict]:
        return self.call(
            "getUpdates",
            offset=offset,
            timeout=timeout,
            allowed_updates=["message", "callback_query"],
        ) or []

    def send_message(self, chat_id: int, text: str,
                     reply_markup: Optional[dict] = None) -> Any:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        return self.call("sendMessage", **payload)

    def answer_callback_query(self, callback_id: str, text: str = "") -> Any:
        return self.call("answerCallbackQuery",
                         callback_query_id=callback_id, text=text)

    def remove_member(self, group_chat_id: int, user_id: int) -> Any:
        """Kick then unban so the user can rejoin later after renewing.

        Requires the bot to be a group admin with ban permission.
        """
        self.call("banChatMember", chat_id=group_chat_id, user_id=user_id)
        return self.call("unbanChatMember", chat_id=group_chat_id,
                         user_id=user_id, only_if_banned=True)


# --------------------------------------------------------------------------
# Payment: interface only. Implement create_invoice() with your provider
# (Stripe / USDT watcher / Telegram Payments) and call it from order flow.
# This template never charges anyone.
# --------------------------------------------------------------------------

class PaymentProvider:
    def create_invoice(self, order: Order) -> Optional[str]:
        """Return a payment link/instructions for `order`, or None."""
        raise NotImplementedError("Plug in a real payment provider here")

    def verify_payment(self, order: Order, proof: Any) -> bool:
        """Return True when payment for `order` is confirmed."""
        raise NotImplementedError("Plug in a real payment provider here")


class StubPaymentProvider(PaymentProvider):
    """Default: no payment. Orders wait for manual admin confirmation."""

    def create_invoice(self, order: Order) -> Optional[str]:
        return None

    def verify_payment(self, order: Order, proof: Any) -> bool:
        return False


# --------------------------------------------------------------------------
# Bot logic
# --------------------------------------------------------------------------

@dataclass
class Config:
    token: str = ""
    admin_chat_id: Optional[int] = None
    group_chat_id: Optional[int] = None  # membership group to remove from
    data_file: str = "data.json"
    poll_timeout: int = 30
    remind_days: int = 3  # remind this many days before membership expiry

    @classmethod
    def from_env(cls) -> "Config":
        def _int(name: str) -> Optional[int]:
            raw = os.environ.get(name, "").strip()
            return int(raw) if raw else None

        return cls(
            token=os.environ.get("BOT_TOKEN", "").strip(),
            admin_chat_id=_int("ADMIN_CHAT_ID"),
            group_chat_id=_int("GROUP_CHAT_ID"),
            data_file=os.environ.get("DATA_FILE", "data.json"),
            poll_timeout=int(os.environ.get("POLL_TIMEOUT", "30")),
            remind_days=int(os.environ.get("MEMBERSHIP_REMIND_DAYS", "3")),
        )


class Bot:
    def __init__(self, client: TelegramClient, store: Store, config: Config,
                 payment: Optional[PaymentProvider] = None):
        self.client = client
        self.store = store
        self.config = config
        self.payment = payment or StubPaymentProvider()

    # -- helpers ------------------------------------------------------------
    def lang_of(self, chat_id: int) -> str:
        lang = self.store.get_user(chat_id).get("lang")
        return lang if lang in LANGUAGES else DEFAULT_LANGUAGE

    def _send(self, chat_id: int, key: str, lang: Optional[str] = None,
              **kwargs: Any) -> None:
        self.client.send_message(chat_id, t(lang or self.lang_of(chat_id),
                                            key, **kwargs))

    def _notify_admin(self, text: str) -> None:
        if self.config.admin_chat_id is not None:
            self.client.send_message(self.config.admin_chat_id, text)

    # -- update entry point (dedup) -----------------------------------------
    def handle_update(self, update: dict) -> bool:
        """Process one update. Returns False if it was a duplicate."""
        update_id = update.get("update_id")
        if update_id is not None:
            if self.store.is_processed(int(update_id)):
                return False
            # Mark before dispatch: a crash mid-handler must not cause the
            # same message to be answered twice after restart (at-most-once
            # reply beats duplicate replies for a service bot).
            self.store.mark_processed(int(update_id))
            self.store.save()

        if "message" in update:
            self._handle_message(update["message"])
        elif "callback_query" in update:
            self._handle_callback(update["callback_query"])
        return True

    def _handle_callback(self, callback: dict) -> None:
        chat_id = callback["message"]["chat"]["id"]
        data = callback.get("data") or ""
        if data.startswith("lang:"):
            code = data.split(":", 1)[1]
            if code in LANGUAGES:
                self.store.set_user(chat_id, lang=code)
                self.store.save()
                self.client.answer_callback_query(callback["id"])
                self._send(chat_id, "language_set", lang=code)
                self._send(chat_id, "welcome", lang=code)
                return
        self.client.answer_callback_query(callback["id"])

    def _handle_message(self, message: dict) -> None:
        chat_id = int(message["chat"]["id"])
        text = (message.get("text") or "").strip()
        if not text:
            return
        # Strip "@botname" suffix Telegram adds in groups: /start@MyBot
        parts = text.split(maxsplit=1)
        command = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if command == "/start":
            if self.store.get_user(chat_id).get("lang") in LANGUAGES:
                self._send(chat_id, "welcome")
                self._send(chat_id, "help")
            else:
                self.client.send_message(
                    chat_id, t(DEFAULT_LANGUAGE, "choose_language"),
                    reply_markup=language_keyboard(),
                )
        elif command == "/language":
            self.client.send_message(
                chat_id, t(self.lang_of(chat_id), "choose_language"),
                reply_markup=language_keyboard(),
            )
        elif command == "/help":
            self._send(chat_id, "help")
        elif command == "/contact":
            self._send(chat_id, "contact")
            self._notify_admin(f"[contact] chat {chat_id}: {arg or '(no detail)'}")
        elif command == "/order":
            self._cmd_order(chat_id, arg)
        elif command == "/status":
            self._cmd_status(chat_id, arg)
        elif command in ("/confirm", "/deliver", "/cancel"):
            target = {
                "/confirm": OrderStatus.CONFIRMED,
                "/deliver": OrderStatus.DELIVERED,
                "/cancel": OrderStatus.CANCELLED,
            }[command]
            self._cmd_admin_transition(chat_id, arg, target)
        elif command.startswith("/"):
            self._send(chat_id, "unknown")
        else:
            # Free text: treat as a support message, forward to admin.
            self._send(chat_id, "contact")
            self._notify_admin(f"[message] chat {chat_id}: {text}")

    # -- orders ---------------------------------------------------------------
    def create_order(self, chat_id: int, item: str) -> Order:
        order = Order(order_id=uuid.uuid4().hex[:8], chat_id=chat_id, item=item)
        order.transition(OrderStatus.PENDING_CONFIRMATION)  # 创建 -> 待确认
        self.store.put_order(order)
        self.store.save()
        return order

    def _cmd_order(self, chat_id: int, item: str) -> None:
        if not item:
            self._send(chat_id, "order_usage")
            return
        order = self.create_order(chat_id, item)
        invoice = self.payment.create_invoice(order)  # None with the stub
        self._send(chat_id, "order_created", order_id=order.order_id,
                   item=order.item, status=order.status.value)
        if invoice:
            self.client.send_message(chat_id, invoice)
        self._notify_admin(
            f"[new order] {order.order_id} chat {chat_id} item: {item} "
            f"status: {order.status.value}\n"
            f"Confirm: /confirm {order.order_id}  "
            f"Cancel: /cancel {order.order_id}"
        )

    def _cmd_status(self, chat_id: int, order_id: str) -> None:
        if not order_id:
            self._send(chat_id, "status_usage")
            return
        order = self.store.get_order(order_id)
        # Users only see their own orders; admin sees all.
        if order is None or (
            order.chat_id != chat_id and chat_id != self.config.admin_chat_id
        ):
            self._send(chat_id, "order_not_found")
            return
        self._send(chat_id, "order_status", order_id=order.order_id,
                   item=order.item, status=order.status.value)

    def _cmd_admin_transition(self, chat_id: int, order_id: str,
                              target: OrderStatus) -> None:
        if chat_id != self.config.admin_chat_id:
            self._send(chat_id, "not_admin")
            return
        order = self.store.get_order(order_id)
        if order is None:
            self._send(chat_id, "order_not_found")
            return
        try:
            order.transition(target)
        except InvalidTransition:
            self._send(chat_id, "invalid_transition",
                       old=order.status.value, new=target.value)
            return
        self.store.put_order(order)
        self.store.save()
        self._send(chat_id, "order_updated", order_id=order.order_id,
                   status=order.status.value)
        # Tell the customer too, in their language.
        self._send(order.chat_id, "order_updated", order_id=order.order_id,
                   status=order.status.value)

    # -- membership -----------------------------------------------------------
    def set_membership(self, chat_id: int, expires_at: datetime) -> None:
        """Grant/extend membership. Call this from your payment-success hook."""
        self.store.set_user(
            chat_id,
            membership_expires_at=expires_at.astimezone(timezone.utc).isoformat(),
            reminded_for=None,
            expired=False,
        )
        self.store.save()

    def check_memberships(self, now: Optional[datetime] = None) -> list[dict]:
        """Remind members expiring soon; expire (and remove) lapsed ones.

        Returns the actions taken: [{"chat_id":…, "action":"remind"|"expire",
        "expires_at":…}]. Safe to call repeatedly: a reminder is sent once
        per expiry date, expiry is applied once.
        """
        now = now or datetime.now(timezone.utc)
        remind_before = now + timedelta(days=self.config.remind_days)
        actions: list[dict] = []

        for chat_id_str, user in self.store.all_users().items():
            raw = user.get("membership_expires_at")
            if not raw or user.get("expired"):
                continue
            expires_at = datetime.fromisoformat(raw)
            chat_id = int(chat_id_str)

            if expires_at <= now:
                self.store.set_user(chat_id, expired=True)
                if self.config.group_chat_id is not None:
                    # Removal skeleton: needs bot admin + ban permission.
                    self.client.remove_member(self.config.group_chat_id, chat_id)
                self._send(chat_id, "membership_expired", expires_at=raw)
                self._notify_admin(
                    f"[membership expired] chat {chat_id} at {raw}"
                )
                actions.append({"chat_id": chat_id, "action": "expire",
                                "expires_at": raw})
            elif expires_at <= remind_before and user.get("reminded_for") != raw:
                self.store.set_user(chat_id, reminded_for=raw)
                self._send(chat_id, "membership_expiring", expires_at=raw)
                actions.append({"chat_id": chat_id, "action": "remind",
                                "expires_at": raw})

        if actions:
            self.store.save()
        return actions

    # -- long polling -----------------------------------------------------------
    def run(self, membership_check_interval: int = 3600) -> None:
        """Long-polling loop. Ctrl+C to stop."""
        last_check = 0.0
        print(f"Bot running, offset={self.store.offset}. Ctrl+C to stop.")
        try:
            while True:
                try:
                    updates = self.client.get_updates(
                        offset=self.store.offset,
                        timeout=self.config.poll_timeout,
                    )
                except RuntimeError as exc:
                    print(f"getUpdates error: {exc}; retry in 5s",
                          file=sys.stderr)
                    time.sleep(5)
                    continue
                for update in updates:
                    try:
                        self.handle_update(update)
                    except Exception as exc:  # one bad update must not kill the loop
                        print(f"handle_update error: {exc!r}", file=sys.stderr)
                if time.time() - last_check >= membership_check_interval:
                    last_check = time.time()
                    self.check_memberships()
        except KeyboardInterrupt:
            print("Stopped.")


def main() -> int:
    config = Config.from_env()
    if not config.token:
        print("BOT_TOKEN env var is not set. See .env.example.", file=sys.stderr)
        return 2
    client = TelegramClient(config.token, timeout=config.poll_timeout + 5)
    bot = Bot(client, Store(config.data_file), config)
    bot.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
