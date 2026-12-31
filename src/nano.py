"""Оплата в Nano (XNO) напрямую на адрес владельца бота.

Бот не хранит ключей и ничего не отправляет: он только читает сеть через
RPC ноды и ищет подтверждённый перевод точной суммы на заданный адрес.
Суммы хранятся строками в raw (1 XNO = 10^30 raw), без float.
"""

import asyncio
import hashlib
import math
import re
from typing import Awaitable, Callable, Iterable, Optional

import aiohttp

ALPHABET = "13456789abcdefghijkmnopqrstuwxyz"
ADDRESS_RE = re.compile(r"^(nano|xrb)_([13][13456789abcdefghijkmnopqrstuwxyz]{51})([13456789abcdefghijkmnopqrstuwxyz]{8})$")
MICRO_EXPONENT = 24  # raw в одном micro-XNO (0.000001 XNO)
MAX_HISTORY_PAGES = 10

Rpc = Callable[[dict], Awaitable[Optional[dict]]]


def _decode(chars: str) -> int:
    value = 0
    for char in chars:
        value = value * 32 + ALPHABET.index(char)
    return value


def is_valid_address(address: str) -> bool:
    """Проверяет формат адреса и контрольную сумму (BLAKE2b-40 открытого ключа)."""
    match = ADDRESS_RE.match((address or "").strip().lower())
    if not match:
        return False
    key = _decode(match.group(2)).to_bytes(32, "big")
    checksum = _decode(match.group(3)).to_bytes(5, "big")
    return hashlib.blake2b(key, digest_size=5).digest()[::-1] == checksum


def normalize_address(address: str) -> str:
    """Адрес с префиксом nano_, или пустая строка, если он неверный."""
    address = (address or "").strip().lower()
    if not is_valid_address(address):
        return ""
    return "nano_" + address.split("_", 1)[1]


def quote_micro(price: float, rate: float, tag: int) -> int:
    """Сумма к оплате в micro-XNO.

    Цена переводится в XNO по курсу и округляется вверх до 0.000001 XNO.
    К ней добавляется метка от 1 до 999 micro-XNO (меньше 0.001 XNO), чтобы
    у двух открытых счетов никогда не было одинаковой суммы.
    """
    if price <= 0 or rate <= 0 or not 1 <= tag <= 999:
        return 0
    micro = math.ceil(round(price / rate * 1_000_000, 4))
    return max(1, micro) + tag


def micro_to_raw(micro: int) -> str:
    return f"{int(micro)}{'0' * MICRO_EXPONENT}" if micro > 0 else "0"


def micro_to_xno(micro: int) -> str:
    return f"{micro // 1_000_000}.{micro % 1_000_000:06d}"


def payment_uri(address: str, raw: str) -> str:
    return f"nano:{address}?amount={raw}"


def _clean_raw(raw) -> str:
    raw = str(raw if raw is not None else "")
    if not raw.isdigit():
        return ""
    return raw.lstrip("0") or "0"


async def fetch_rate(session: aiohttp.ClientSession, currency: str) -> float:
    """Цена одного XNO в валюте (например rub) по CoinGecko, 0 если неизвестна."""
    currency = currency.lower()
    if currency == "xno":
        return 1.0
    url = "https://api.coingecko.com/api/v3/simple/price"
    try:
        async with session.get(url, params={"ids": "nano", "vs_currencies": currency}, timeout=aiohttp.ClientTimeout(total=15)) as response:
            if response.status != 200:
                return 0.0
            data = await response.json(content_type=None)
            return float(data.get("nano", {}).get(currency, 0) or 0)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return 0.0


def node_rpc(session: aiohttp.ClientSession, url: str) -> Rpc:
    """RPC-функция для find_payment поверх aiohttp."""

    async def call(request: dict) -> Optional[dict]:
        try:
            async with session.post(url, json=request, timeout=aiohttp.ClientTimeout(total=20)) as response:
                if response.status != 200:
                    return None
                data = await response.json(content_type=None)
                return data if isinstance(data, dict) else None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None

    return call


async def find_payment(rpc: Rpc, address: str, raw: str, not_before: int, not_after: int,
                       exclude: Iterable[str] = ()):
    """Ищет подтверждённый перевод ровно raw на address.

    Находит и ещё не принятые переводы (receivable), и уже принятые кошельком
    (account_history). Блок отправки должен быть подтверждён и попасть в сеть
    между not_before и not_after.

    Возвращает хэш блока отправки, None если ничего не найдено,
    и False если нода не ответила.
    """
    address = normalize_address(address)
    raw = _clean_raw(raw)
    if not address or raw in ("", "0"):
        return None

    candidates = []

    receivable = await rpc({"action": "receivable", "account": address, "count": "100",
                            "threshold": raw, "source": "true"})
    if not isinstance(receivable, dict) or "error" in receivable:
        return False
    blocks = receivable.get("blocks")
    if isinstance(blocks, dict):
        for block_hash, info in blocks.items():
            amount = info.get("amount") if isinstance(info, dict) else info
            if _clean_raw(amount) == raw:
                candidates.append(block_hash.upper())

    head = None
    for _ in range(MAX_HISTORY_PAGES):
        request = {"action": "account_history", "account": address, "count": "100", "raw": "true"}
        if head:
            request["head"] = head
        history = await rpc(request)
        if not isinstance(history, dict):
            return False
        entries = history.get("history")
        # У неоткрытого аккаунта истории нет.
        if "error" in history or not isinstance(entries, list) or not entries:
            break
        older = False
        for entry in entries:
            subtype = entry.get("subtype") or entry.get("type")
            stamp = int(entry.get("local_timestamp") or 0)
            if 0 < stamp < not_before:
                older = True
            if subtype in ("receive", "open") and entry.get("link") and _clean_raw(entry.get("amount")) == raw:
                candidates.append(entry["link"].upper())
        if older or not history.get("previous"):
            break
        head = history["previous"]

    excluded = {h.upper() for h in exclude}
    candidates = [h for h in dict.fromkeys(candidates) if h not in excluded]
    if not candidates:
        return None

    info = await rpc({"action": "blocks_info", "hashes": candidates, "json_block": "true"})
    if not isinstance(info, dict) or "error" in info or not isinstance(info.get("blocks"), dict):
        return False

    for block_hash, block in info["blocks"].items():
        block_hash = block_hash.upper()
        if block_hash not in candidates:
            continue
        contents = block.get("contents") or {}
        stamp = int(block.get("local_timestamp") or 0)
        if (block.get("subtype") == "send"
                and block.get("confirmed") in (True, "true")
                and _clean_raw(block.get("amount")) == raw
                and normalize_address(contents.get("link_as_account", "")) == address
                and not_before <= stamp <= not_after):
            return block_hash
    return None
