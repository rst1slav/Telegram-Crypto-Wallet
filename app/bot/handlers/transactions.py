import asyncio
import logging
from datetime import datetime, timedelta
from decimal import Decimal
import time as _time
import uuid

import httpx
from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.exceptions import TelegramBadRequest
from aiogram import Bot
from aiogram.types import (
    CallbackQuery,
    ChosenInlineResult,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Message,
)
from sqlalchemy import and_, select

from app.bot.handlers.history import render_history, _user_history_filters
from app.bot.handlers.profile import (
    _ensure_first_wallet,
    render_crypto_main,
    render_profile,
)
from app.bot.keyboards import back_home_keyboard, profile_view_keyboard, yona_main_menu_keyboard
from app.db.models import AccountType
from app.bot.panel import push_text_panel
from app.db.session import SessionLocal
from app.i18n import display_ticker
from app.services.fx_service import FxService
from app.services.http_client import get_http_client
from app.services.history_service import HistoryFilters
from app.services.ledger_service import LedgerService
from app.services.report_service import ReportService
from app.services.ton_service import TonService

router = Router(name="transactions")
ledger = LedgerService()
fx_service = FxService()
ton_service = TonService()
report_service = ReportService()


_start_in_flight: set[int] = set()

# Rate-limit: больше 10 /start за 60 секунд → 60-секундный кулдаун на ответы.
# Защита от спама кнопкой /start (юзер зажимает — мы каждый раз ensure-first-
# wallet + render — и упираемся в TonAPI / liteserver rate-limit).
_start_timestamps: dict[int, list[float]] = {}
_start_cooldown_until: dict[int, float] = {}
_START_LIMIT = 10
_START_WINDOW = 60.0
_START_COOLDOWN = 60.0

# Aliases — каждый сводится к каноническому ISO коду.
_CCY_ALIASES: dict[str, str] = {
    # ============ FIAT ============
    # USD
    "USD": "USD", "$": "USD", "ЮСД": "USD", "ЮСДИ": "USD", "ДОЛЛАР": "USD",
    "ДОЛЛАРЫ": "USD", "ДОЛЛАРОВ": "USD", "ДОЛЛАРА": "USD", "ДОЛ": "USD",
    "БАКС": "USD", "БАКСОВ": "USD", "БАКСЫ": "USD",
    # EUR
    "EUR": "EUR", "€": "EUR", "ЕВРО": "EUR", "ЕВР": "EUR", "ЕУРО": "EUR",
    # GBP
    "GBP": "GBP", "£": "GBP", "ФУНТ": "GBP", "ФУНТЫ": "GBP", "ФУНТОВ": "GBP",
    "ФУНТА": "GBP", "СТЕРЛИНГ": "GBP", "ГБП": "GBP",
    # JPY
    "JPY": "JPY", "¥": "JPY", "ЙЕНА": "JPY", "ЙЕН": "JPY", "ЕНА": "JPY",
    "ИЕНА": "JPY", "ИЕН": "JPY",
    # CNY
    "CNY": "CNY", "ЮАНЬ": "CNY", "ЮАНИ": "CNY", "ЮАНЕЙ": "CNY", "ЮАНЯ": "CNY",
    "RMB": "CNY", "ЖЕНЬМИНЬБИ": "CNY",
    # UAH
    "UAH": "UAH", "₴": "UAH", "ГРН": "UAH", "ГРИВНА": "UAH", "ГРИВНЫ": "UAH",
    "ГРИВЕН": "UAH", "ГРИВНУ": "UAH", "ГРИВНІ": "UAH", "ГРИВЕНЬ": "UAH",
    # RUB
    "RUB": "RUB", "₽": "RUB", "РУБ": "RUB", "РУБЛЬ": "RUB", "РУБЛИ": "RUB",
    "РУБЛЕЙ": "RUB", "РУБЛЯ": "RUB", "РОССРУБ": "RUB", "ДЕРЕВ": "RUB",
    # BYN
    "BYN": "BYN", "BYR": "BYN", "БУН": "BYN", "БЕЛРУБ": "BYN", "БЕЛОРУСРУБ": "BYN",
    "БЕЛРУБЛЬ": "BYN", "БЕЛРУБЛИ": "BYN", "ЗАЯЦ": "BYN",
    # PLN
    "PLN": "PLN", "ЗЛОТЫЙ": "PLN", "ЗЛОТ": "PLN", "ЗЛОТЫХ": "PLN",
    "ЗЛОТЫЕ": "PLN", "ПЛН": "PLN",
    # KZT
    "KZT": "KZT", "₸": "KZT", "ТЕНГЕ": "KZT", "ТЕНЬГЕ": "KZT", "КЗТ": "KZT",
    # KGS
    "KGS": "KGS", "СОМ": "KGS", "СОМЫ": "KGS", "СОМОВ": "KGS",
    # UZS
    "UZS": "UZS", "СУМ": "UZS", "СУМЫ": "UZS", "СУММ": "UZS",
    "СУМОВ": "UZS", "УЗБСУМ": "UZS",
    # TJS
    "TJS": "TJS", "СОМОНИ": "TJS",
    # GEL
    "GEL": "GEL", "₾": "GEL", "ЛАРИ": "GEL", "ГРУЗЛАРИ": "GEL",
    # AMD
    "AMD": "AMD", "ДРАМ": "AMD", "ДРАМЫ": "AMD", "АРМДРАМ": "AMD",
    # AZN
    "AZN": "AZN", "МАНАТ": "AZN", "МАНАТЫ": "AZN", "АЗНМАНАТ": "AZN",
    # MDL
    "MDL": "MDL", "ЛЕЙ": "MDL", "МОЛДЛЕЙ": "MDL",
    # TRY
    "TRY": "TRY", "₺": "TRY", "ЛИРА": "TRY", "ЛИРЫ": "TRY", "ТУРЛИРА": "TRY",
    "ТРЛ": "TRY",
    # INR
    "INR": "INR", "₹": "INR", "РУПИЯ": "INR", "РУПИИ": "INR", "ИНДРУПИЯ": "INR",
    # KRW
    "KRW": "KRW", "₩": "KRW", "ВОНА": "KRW", "ВОН": "KRW", "КОРВОН": "KRW",
    # BRL
    "BRL": "BRL", "РЕАЛ": "BRL", "РЕАЛЫ": "BRL", "БРЗРЕАЛ": "BRL",
    # MXN
    "MXN": "MXN", "ПЕСО": "MXN", "МЕКСПЕСО": "MXN",
    # CAD
    "CAD": "CAD", "КАНДОЛ": "CAD", "КАНАДДОЛ": "CAD",
    # AUD
    "AUD": "AUD", "АВСДОЛ": "AUD",
    # CHF
    "CHF": "CHF", "ФРАНК": "CHF", "ФРАНКИ": "CHF",
    # HKD
    "HKD": "HKD", "ГКДОЛ": "HKD",
    # SGD
    "SGD": "SGD", "СГД": "SGD",
    # AED
    "AED": "AED", "ДИРХАМ": "AED", "ДИРХАМЫ": "AED",
    # LKR
    "LKR": "LKR", "ЛАНКРУПИЯ": "LKR", "ЦЕЙЛОНРУПИЯ": "LKR",
    # SAR
    "SAR": "SAR", "РИАЛ": "SAR",
    # ILS
    "ILS": "ILS", "₪": "ILS", "ШЕКЕЛЬ": "ILS", "ШЕКЕЛИ": "ILS",
    # NOK / SEK / DKK
    "NOK": "NOK", "НОРКРОНА": "NOK",
    "SEK": "SEK", "ШВЕДКРОНА": "SEK",
    "DKK": "DKK", "ДАТКРОНА": "DKK",
    # CZK / HUF / RON / BGN
    "CZK": "CZK", "ЧЕШКРОНА": "CZK", "КРОНА": "CZK",
    "HUF": "HUF", "ФОРИНТ": "HUF",
    "RON": "RON", "РУМЛЕЙ": "RON",
    "BGN": "BGN", "ЛЕВ": "BGN", "БОЛГЛЕВ": "BGN",
    # ZAR / NZD
    "ZAR": "ZAR", "РЭНД": "ZAR", "РАНД": "ZAR",
    "NZD": "NZD", "НЗД": "NZD",
    # THB / MYR / IDR / PHP / VND
    "THB": "THB", "БАТ": "THB", "ТАЙБАТ": "THB",
    "MYR": "MYR", "РИНГГИТ": "MYR",
    "IDR": "IDR", "РУПИЯИ": "IDR",
    "PHP": "PHP", "ФИЛПЕСО": "PHP",
    "VND": "VND", "ДОНГ": "VND",
    # EGP / NGN / PKR / BDT / ARS / CLP / COP / PEN
    "EGP": "EGP", "ЕГИПФУНТ": "EGP",
    "NGN": "NGN", "НАИРА": "NGN",
    "PKR": "PKR", "ПАКРУПИЯ": "PKR",
    "BDT": "BDT", "ТАКА": "BDT",
    "ARS": "ARS", "АРГПЕСО": "ARS",
    "CLP": "CLP", "ЧИЛПЕСО": "CLP",
    "COP": "COP", "КОЛПЕСО": "COP",
    "PEN": "PEN", "СОЛЬ": "PEN",

    # ============ CRYPTO ============
    # Stables
    "USDT": "USDT", "ТЕЗЕР": "USDT", "ТЕТЕР": "USDT", "ЮСДТ": "USDT",
    "USDC": "USDC", "ЮСДЦ": "USDC",
    "DAI": "DAI",
    "BUSD": "BUSD",
    "TUSD": "TUSD",
    "FDUSD": "FDUSD",
    # L1 / majors
    "BTC": "BTC", "₿": "BTC", "БИТКОИН": "BTC", "БИТКОЙН": "BTC",
    "БИТКОИНЫ": "BTC", "БИТОК": "BTC", "БТЦ": "BTC", "BITCOIN": "BTC", "XBT": "BTC",
    "ETH": "ETH", "Ξ": "ETH", "ЭФИР": "ETH", "ЭФИРИУМ": "ETH",
    "ETHEREUM": "ETH", "ЕТХ": "ETH",
    "SOL": "SOL", "СОЛАНА": "SOL", "СОЛЬ2": "SOL", "SOLANA": "SOL",
    "BNB": "BNB", "БНБ": "BNB", "БИНКОИН": "BNB",
    "XRP": "XRP", "РИППЛ": "XRP", "РЫБА": "XRP",
    "ADA": "ADA", "КАРДАНО": "ADA", "АДА": "ADA",
    "DOGE": "DOGE", "ДОГИ": "DOGE", "ДОГ": "DOGE", "ДОГКОИН": "DOGE",
    "TRX": "TRX", "ТРОН": "TRX",
    "AVAX": "AVAX", "АВАКС": "AVAX", "АВАЛАНЧ": "AVAX",
    "MATIC": "MATIC", "МАТИК": "MATIC", "ПОЛИГОН": "MATIC", "POL": "MATIC",
    "DOT": "DOT", "ПОЛКАДОТ": "DOT", "ДОТ": "DOT",
    "LTC": "LTC", "ЛАЙТКОИН": "LTC", "ЛАЙТ": "LTC",
    "LINK": "LINK", "ЧЕЙНЛИНК": "LINK", "ЛИНК": "LINK",
    "ATOM": "ATOM", "КОСМОС": "ATOM", "АТОМ": "ATOM",
    "NEAR": "NEAR", "НИАР": "NEAR",
    "ICP": "ICP",
    "FIL": "FIL", "ФАЙЛКОИН": "FIL", "ФАЙЛ": "FIL",
    "VET": "VET", "ВЕЧЕЙН": "VET",
    "ALGO": "ALGO", "АЛГО": "ALGO", "АЛГОРАНД": "ALGO",
    "EOS": "EOS",
    "XLM": "XLM", "СТЕЛЛАР": "XLM", "СТЕЛЛАРЛЮМЕНС": "XLM",
    "XMR": "XMR", "МОНЕРО": "XMR",
    "BCH": "BCH", "БИТКЭШ": "BCH",
    "ETC": "ETC", "ЭФИРКЛАССИК": "ETC",
    "HBAR": "HBAR", "ХБАР": "HBAR", "ХЕДЕРА": "HBAR",
    "ARB": "ARB", "АРБИТРУМ": "ARB",
    "OP": "OP", "ОПТИМИЗМ": "OP",
    "APT": "APT", "АПТОС": "APT",
    "SUI": "SUI", "СУЙ": "SUI",
    "TIA": "TIA", "ЦЕЛЕСТИЯ": "TIA",
    "SEI": "SEI",
    "INJ": "INJ", "ИНДЖЕКТИВ": "INJ",
    "STRK": "STRK", "СТАРКНЕТ": "STRK",
    "RNDR": "RNDR", "РЕНДЕР": "RNDR", "RENDER": "RNDR",
    "FET": "FET",
    "GRT": "GRT", "ГРАФ": "GRT",
    "AAVE": "AAVE", "АВЕ": "AAVE",
    "MKR": "MKR", "МЕЙКЕР": "MKR",
    "UNI": "UNI", "ЮНИСВАП": "UNI", "ЮНИ": "UNI",
    "CRV": "CRV", "КЁРВ": "CRV", "КЁРВЕ": "CRV",
    "COMP": "COMP",
    "SNX": "SNX",
    "LDO": "LDO", "ЛИДО": "LDO",
    "SAND": "SAND", "САНДБОКС": "SAND",
    "MANA": "MANA", "ДЕЦЕНТРАЛЭНД": "MANA",
    "AXS": "AXS", "АКСИИ": "AXS",
    "GALA": "GALA", "ГАЛА": "GALA",
    "IMX": "IMX",
    "FLOW": "FLOW",
    # Memes
    "SHIB": "SHIB", "ШИБА": "SHIB", "ШИБИНУ": "SHIB",
    "PEPE": "PEPE", "ПЕПЕ": "PEPE", "ЛЯГУШКА": "PEPE",
    "WIF": "WIF", "ВИФ": "WIF",
    "BONK": "BONK", "БОНК": "BONK",
    "FLOKI": "FLOKI", "ФЛОКИ": "FLOKI",
    "MEW": "MEW",
    "POPCAT": "POPCAT",
    "TURBO": "TURBO",
    # TON-экосистема (GRAM — ребренд-алиас той же монеты, резолвится в TON)
    "TON": "TON", "ТОН": "TON", "ТОНКОИН": "TON", "ТОНКОИНЫ": "TON",
    "TONCOIN": "TON", "GRAM": "TON", "ГРАМ": "TON", "ГРАММ": "TON",
    "NOT": "NOT", "НОТ": "NOT", "НОТКОИН": "NOT", "NOTCOIN": "NOT",
    "DOGS": "DOGS", "ДОГС": "DOGS",
    "HMSTR": "HMSTR", "ХАМСТЕР": "HMSTR", "ХОМЯК": "HMSTR",
    "MAJOR": "MAJOR", "МАЖОР": "MAJOR",
    "CATI": "CATI", "КАТИ": "CATI", "КАТИЗЕН": "CATI",
    "REDO": "REDO",
    "DURIK": "DURIK", "ДУРИК": "DURIK",
    "STON": "STON",
    "BOLT": "BOLT",
    "JETTON": "JETTON",
    "UTYA": "UTYA", "УТЯ": "UTYA",
    "FPI": "FPI",
    "JUP": "JUP", "ЮПИТЕР": "JUP",
    "TRUMP": "TRUMP", "ТРАМП": "TRUMP",
    "PNUT": "PNUT", "ПИНАТ": "PNUT",
}

# Multi-word phrases — нормализуются до канонического кода ДО токенизации.
_MULTI_WORD_ALIASES: list[tuple[str, str]] = [
    ("белорусский рубль", "BYN"),
    ("белорусских рублей", "BYN"),
    ("бел рубль", "BYN"),
    ("бел рубли", "BYN"),
    ("бел рублей", "BYN"),
    ("бел руб", "BYN"),
    ("польский злотый", "PLN"),
    ("польских злотых", "PLN"),
    ("польский злот", "PLN"),
    ("узбекский сум", "UZS"),
    ("узбекских сумов", "UZS"),
    ("узбекских сум", "UZS"),
    ("узб сум", "UZS"),
]


def _normalize_ccy(token: str) -> str | None:
    return _CCY_ALIASES.get(token.upper().strip())


def _preprocess_query(raw: str) -> str:
    s = raw.lower().strip()
    for phrase, code in _MULTI_WORD_ALIASES:
        s = s.replace(phrase, code.lower())
    return s

# Caches for currency rates and TON 7d % change.
_er_rates_cache: tuple[dict, float] | None = None
_ER_TTL = 60
_ton_pct_cache: tuple[Decimal | None, float] | None = None
_TON_PCT_TTL = 300

# Inline refresh-button rate limit (per user).
# Короткий — чтобы юзер не залипал, но защищает от спама.
_FX_REFRESH_COOLDOWN = 3.0
_last_fx_refresh: dict[int, float] = {}

# Sliding-window лимиты: не более N действий в окно WINDOW_SEC секунд на юзера.
_RL_WINDOW_SEC = 60
_RL_MAX_REFRESHES_PER_MIN = 10
_RL_MAX_INLINE_PER_MIN = 10
_rl_refresh_log: dict[int, list[float]] = {}
_rl_inline_log: dict[int, list[float]] = {}


def _rate_limit_check(uid: int, log: dict[int, list[float]], limit: int) -> bool:
    """Sliding-window лимит. Возвращает True если можно делать действие."""
    now = _time.time()
    bucket = log.get(uid, [])
    cutoff = now - _RL_WINDOW_SEC
    bucket = [t for t in bucket if t > cutoff]
    if len(bucket) >= limit:
        log[uid] = bucket
        return False
    bucket.append(now)
    log[uid] = bucket
    return True


# ----------- Метрики (просто пишем в JSONL, обработка позже) -----------
import json as _json
import os as _metrics_os
from pathlib import Path as _MetricsPath
from datetime import datetime as _MetricsDT

_METRICS_DIR = _MetricsPath(_metrics_os.getenv("METRICS_DIR", "/var/log/moneybot"))
try:
    _METRICS_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    _METRICS_DIR = _MetricsPath("./metrics")
    try:
        _METRICS_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def _log_metric(filename: str, payload: dict) -> None:
    """Аппендит JSON-строку в файл метрик. Тихо игнорирует ошибки."""
    try:
        payload = {"ts": _MetricsDT.utcnow().isoformat(), **payload}
        path = _METRICS_DIR / filename
        with open(path, "a", encoding="utf-8") as f:
            f.write(_json.dumps(payload, ensure_ascii=False, default=str) + "\n")
    except Exception:
        pass


async def _er_rates() -> dict | None:
    global _er_rates_cache
    now = _time.time()
    if _er_rates_cache and now - _er_rates_cache[1] < _ER_TTL:
        return _er_rates_cache[0]
    try:
        r = await get_http_client().get("https://open.er-api.com/v6/latest/USD", timeout=8)
        r.raise_for_status()
        payload = r.json()
    except Exception:
        return None
    rates = payload.get("rates", {}) if isinstance(payload, dict) else {}
    _er_rates_cache = (rates, now)
    return rates


async def _usd_rate_for(symbol: str) -> Decimal | None:
    s = symbol.upper().strip()
    if s in {"USD", "USDT"}:
        return Decimal("1")
    if s == "TON":
        rate = await ton_service.ton_price_usd()
        if rate:
            await _save_rate_snapshot_if_due(s, rate)
        return rate

    # Fiat first — never let a CoinGecko ticker collision (e.g. some scam coin
    # named "RUB") override a real currency.
    rates = await _er_rates()
    if rates:
        val = rates.get(s)
        if val:
            try:
                rate = Decimal("1") / Decimal(str(val))
                await _save_rate_snapshot_if_due(s, rate)
                return rate
            except Exception:
                pass

    # Skip CoinGecko entirely for known fiat tickers (er-api transient miss
    # shouldn't fall through to crypto data).
    if s in _FIAT_TICKERS_SET:
        return None

    # Crypto fallback — covers BTC/ETH/SOL plus jetton memecoins (DOGS/NOT/MAJOR/etc.).
    crypto_rate = await _cg_crypto_rate(s)
    if crypto_rate is not None:
        await _save_rate_snapshot_if_due(s, crypto_rate)
        return crypto_rate
    return None


# CoinGecko ticker → USD price (cached). 5-minute TTL; None when nothing matches.
_cg_rate_cache: dict[str, tuple[Decimal | None, float]] = {}
_CG_TTL = 300
# Manual ticker → coin-id map for tickers ambiguous on CoinGecko search.
_CG_TICKER_OVERRIDES: dict[str, str] = {
    # Majors
    "TON":   "the-open-network",
    "BTC":   "bitcoin",
    "ETH":   "ethereum",
    "SOL":   "solana",
    "BNB":   "binancecoin",
    "XRP":   "ripple",
    "ADA":   "cardano",
    "DOGE":  "dogecoin",
    "TRX":   "tron",
    "LINK":  "chainlink",
    "AVAX":  "avalanche-2",
    "MATIC": "matic-network",
    "DOT":   "polkadot",
    "LTC":   "litecoin",
    "BCH":   "bitcoin-cash",
    "XMR":   "monero",
    "ETC":   "ethereum-classic",
    "ATOM":  "cosmos",
    "NEAR":  "near",
    "ICP":   "internet-computer",
    "FIL":   "filecoin",
    "VET":   "vechain",
    "ALGO":  "algorand",
    "EOS":   "eos",
    "XLM":   "stellar",
    "HBAR":  "hedera-hashgraph",
    "ARB":   "arbitrum",
    "OP":    "optimism",
    "APT":   "aptos",
    "SUI":   "sui",
    "TIA":   "celestia",
    "SEI":   "sei-network",
    "INJ":   "injective-protocol",
    "STRK":  "starknet",
    "RNDR":  "render-token",
    "FET":   "fetch-ai",
    "GRT":   "the-graph",
    # DeFi
    "AAVE":  "aave",
    "MKR":   "maker",
    "UNI":   "uniswap",
    "CRV":   "curve-dao-token",
    "COMP":  "compound-governance-token",
    "SNX":   "havven",
    "LDO":   "lido-dao",
    # Gaming
    "SAND":  "the-sandbox",
    "MANA":  "decentraland",
    "AXS":   "axie-infinity",
    "GALA":  "gala",
    "IMX":   "immutable-x",
    "FLOW":  "flow",
    # Stables
    "USDC":  "usd-coin",
    "DAI":   "dai",
    "BUSD":  "binance-usd",
    "TUSD":  "true-usd",
    "FDUSD": "first-digital-usd",
    # Memes
    "SHIB":  "shiba-inu",
    "PEPE":  "pepe",
    "WIF":   "dogwifcoin",
    "BONK":  "bonk",
    "FLOKI": "floki",
    "MEW":   "cat-in-a-dogs-world",
    "POPCAT":"popcat",
    "TURBO": "turbo",
    "TRUMP": "official-trump",
    "PNUT":  "peanut-the-squirrel",
    # TON ecosystem
    "DOGS":  "dogs-2",
    "NOT":   "notcoin",
    "MAJOR": "major",
    "HMSTR": "hamster-kombat",
    "CATI":  "catizen",
    "JUP":   "jupiter-exchange-solana",
}


async def _binance_crypto_rate(ticker: str) -> Decimal | None:
    """
    Fallback для CoinGecko: Binance public ticker API. Без ключа,
    лимит ~1200 RPS на IP — практически не лимит для нас.
    Пробуем сначала <TICKER>USDT, потом <TICKER>USDC.
    """
    s = ticker.upper().strip()
    for quote in ("USDT", "USDC"):
        try:
            r = await get_http_client().get(
                "https://api.binance.com/api/v3/ticker/price",
                params={"symbol": f"{s}{quote}"},
                timeout=6,
            )
            if r.status_code != 200:
                continue
            price = (r.json() or {}).get("price")
            if price is None:
                continue
            return Decimal(str(price))
        except Exception:
            continue
    return None


async def _cg_crypto_rate(ticker: str) -> Decimal | None:
    """CoinGecko USD price for `ticker`. Cached for 5 min. Fallback на Binance."""
    s = ticker.upper().strip()
    now = _time.time()
    cached = _cg_rate_cache.get(s)
    if cached and (now - cached[1]) < _CG_TTL:
        return cached[0]
    rate: Decimal | None = None
    try:
        client = get_http_client()
        coin_id = _CG_TICKER_OVERRIDES.get(s)
        if not coin_id:
            r = await client.get(
                "https://api.coingecko.com/api/v3/search",
                params={"query": s},
                timeout=8,
            )
            # 429 от CG → пробуем Binance, не падаем.
            if r.status_code == 429:
                raise httpx.HTTPError("CG 429")
            r.raise_for_status()
            payload = r.json() or {}
            best: dict | None = None
            for c in payload.get("coins", []) or []:
                if (c.get("symbol") or "").upper() != s:
                    continue
                if best is None:
                    best = c
                    continue
                a = c.get("market_cap_rank") or 10**9
                b = best.get("market_cap_rank") or 10**9
                if a < b:
                    best = c
            coin_id = best.get("id") if best else None
        if coin_id:
            r2 = await client.get(
                "https://api.coingecko.com/api/v3/simple/price",
                params={"ids": coin_id, "vs_currencies": "usd"},
                timeout=8,
            )
            if r2.status_code == 429:
                raise httpx.HTTPError("CG 429")
            r2.raise_for_status()
            price = ((r2.json() or {}).get(coin_id) or {}).get("usd")
            if price is not None:
                rate = Decimal(str(price))
    except Exception:
        rate = None

    if rate is None:
        # CG не помог (429 / unknown ticker / network) — пробуем Binance.
        try:
            rate = await _binance_crypto_rate(s)
        except Exception:
            rate = None

    _cg_rate_cache[s] = (rate, now)
    return rate


async def _save_rate_snapshot_if_due(ccy: str, usd_rate: Decimal) -> None:
    """Daily snapshot of USD rate per currency for period-over-period % deltas."""
    if ccy in {"USD", "USDT"}:
        return  # constant 1; no need to record
    from app.db.models import DailyRateSnapshot  # local import avoids cycles

    today_start = datetime.utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    async with SessionLocal() as db:
        existing = (
            await db.execute(
                select(DailyRateSnapshot.id).where(
                    and_(
                        DailyRateSnapshot.ccy_code == ccy,
                        DailyRateSnapshot.snapshot_at >= today_start,
                    )
                ).limit(1)
            )
        ).scalar_one_or_none()
        if existing:
            return
        db.add(DailyRateSnapshot(
            ccy_code=ccy,
            usd_rate=usd_rate,
            snapshot_at=datetime.utcnow(),
        ))
        try:
            await db.commit()
        except Exception:
            pass


async def _historic_usd_rate(ccy: str, days_ago: int = 7) -> Decimal | None:
    """Returns the USD rate for `ccy` from approximately `days_ago` days ago."""
    if ccy in {"USD", "USDT"}:
        return Decimal("1")
    from app.db.models import DailyRateSnapshot

    target = datetime.utcnow() - timedelta(days=days_ago)
    tolerance = max(2, days_ago // 5)
    earliest = target - timedelta(days=tolerance)
    latest = target + timedelta(days=tolerance)
    async with SessionLocal() as db:
        row = (
            await db.execute(
                select(DailyRateSnapshot.usd_rate).where(
                    and_(
                        DailyRateSnapshot.ccy_code == ccy,
                        DailyRateSnapshot.snapshot_at >= earliest,
                        DailyRateSnapshot.snapshot_at <= latest,
                    )
                ).order_by(DailyRateSnapshot.snapshot_at.asc()).limit(1)
            )
        ).scalar_one_or_none()
        return Decimal(row) if row is not None else None


async def _ton_7d_pct() -> Decimal | None:
    """Returns TON 7-day price change percentage in USD (e.g. Decimal('28.5'))."""
    global _ton_pct_cache
    now = _time.time()
    if _ton_pct_cache and now - _ton_pct_cache[1] < _TON_PCT_TTL:
        return _ton_pct_cache[0]
    try:
        r = await get_http_client().get(
            "https://api.coingecko.com/api/v3/coins/the-open-network",
            params={
                "localization": "false",
                "tickers": "false",
                "market_data": "true",
                "community_data": "false",
                "developer_data": "false",
                "sparkline": "false",
            },
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()
    except Exception:
        _ton_pct_cache = (None, now)
        return None
    pct_raw = (data.get("market_data") or {}).get("price_change_percentage_7d")
    if pct_raw is None:
        _ton_pct_cache = (None, now)
        return None
    try:
        pct = Decimal(str(pct_raw))
    except Exception:
        pct = None
    _ton_pct_cache = (pct, now)
    return pct


def _fmt_amount(value: Decimal) -> str:
    """
    Up to 5 decimal places; trailing zeros trimmed; thousand-spaces in integer part.
    Examples:
      2.47        → "2.47"
      1.00000     → "1"
      2384.5      → "2 384.5"
      0.000123456 → "0.00012"
      101.23456   → "101.23456"
    """
    sign = "-" if value < 0 else ""
    abs_v = abs(value)
    rounded = f"{abs_v:.5f}"
    int_part, frac_part = rounded.split(".") if "." in rounded else (rounded, "")
    frac_part = frac_part.rstrip("0")
    if len(int_part) > 3:
        try:
            int_part = f"{int(int_part):,}".replace(",", " ")
        except ValueError:
            pass
    if frac_part:
        return f"{sign}{int_part}.{frac_part}"
    return f"{sign}{int_part}"


# Backwards-compatible aliases — both main and "Также" lines use the same format now.
_fmt_main = _fmt_amount


def _fmt_price_like_card(value: Decimal) -> str:
    """
    Форматирование "как на rate-карточке": >=1 → 2 знака с обрезкой нулей,
    мелкие — больше precision. Используется для строки конверсии, чтобы число
    в тексте точно совпадало с числом на картинке.
    """
    sign = "-" if value < 0 else ""
    abs_v = abs(value)
    if abs_v >= 1:
        s = f"{abs_v:,.2f}".replace(",", " ")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return f"{sign}{s}"
    if abs_v >= Decimal("0.0001"):
        # 4 значащих цифры, как на картинке
        return f"{sign}{float(abs_v):.4g}"
    return f"{sign}{float(abs_v):.2e}"


def _fmt_rate(value: Decimal) -> str:
    """Курс/цена в тексте: реальная точность до 6 знаков (как у криптобота,
    1.657743), БЕЗ добивки пустыми нулями (1.6 → «1.6», не «1.600»). Целую
    часть группируем пробелами, хвостовые нули обрезаем."""
    v = Decimal(value or 0)
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1:
        int_part, _, dec = f"{a:.6f}".partition(".")
        dec = dec.rstrip("0")
        int_fmt = f"{int(int_part):,}".replace(",", " ")
        return f"{sign}{int_fmt}" + (f".{dec}" if dec else "")
    if a >= Decimal("0.0001"):
        return f"{sign}{float(a):.6g}"
    return f"{sign}{float(a):.2e}"


def _is_numeric_token(t: str) -> bool:
    """Токен похож на число: только цифры и сепараторы."""
    if not t:
        return False
    return all(c.isdigit() or c in ".,'  " for c in t)


def _normalize_amount_str(s: str) -> str:
    """
    Приводит строку к виду, который понимает Decimal.

    Поддерживаемые форматы:
      "999999999"      → "999999999"
      "999 999 999"    → уже склеено в _parse_inline_query
      "1,234,567.89"   → "1234567.89"  (US)
      "1.234.567,89"   → "1234567.89"  (EU)
      "1234567,89"     → "1234567.89"
      "1,5"            → "1.5"         (decimal с запятой)
      "1,234"          → "1234"        (3 цифры после запятой → тыс. разделитель)
      "1.234"          → "1234"        (так же)
    """
    s = s.replace(" ", "").replace(" ", "").replace(" ", "").replace("'", "")
    if not s:
        return s
    last_dot = s.rfind(".")
    last_comma = s.rfind(",")
    last_sep = max(last_dot, last_comma)
    if last_sep == -1:
        return s
    seps_count = s.count(".") + s.count(",")
    frac = s[last_sep + 1:]
    # Если разделитель один и за ним ровно 3 цифры — это тысячный разделитель.
    if seps_count == 1 and len(frac) == 3:
        return s.replace(".", "").replace(",", "")
    int_part = s[:last_sep].replace(".", "").replace(",", "")
    return f"{int_part}.{frac}" if frac else int_part


def _coalesce_numeric_prefix(parts: list[str]) -> list[str]:
    """
    Если первые N токенов выглядят числовыми — склеиваем в один.
    "999 999 999 USD UAH" → "999999999 USD UAH"
    """
    n = 0
    for p in parts:
        if _is_numeric_token(p):
            n += 1
        else:
            break
    if n <= 1:
        return parts
    joined = "".join(parts[:n])
    return [joined] + parts[n:]


def _parse_inline_query(raw: str) -> tuple[Decimal, str, str | None] | None:
    """
    Parses query into (amount, base, target_or_None).
    Patterns supported (currency tokens may be cyrillic aliases):
      <ccy>                    → 1 of ccy, no explicit target
      <ccy> <ccy>              → 1, base, target
      <num> <ccy>              → num, base, no explicit target
      <num> <ccy> <ccy>        → num, base, target

    Numeric formats accepted:
      "999999999", "999 999 999", "1,234.56", "1.234,56", "1234,56", "1,5"
    """
    s = _preprocess_query(raw)
    parts = [p for p in s.upper().split() if p]
    if not parts:
        return None

    # Склеиваем число с пробелами/разделителями, если оно идёт первым.
    parts = _coalesce_numeric_prefix(parts)
    if len(parts) > 3:
        return None

    amount = Decimal("1")
    first_normalized = _normalize_amount_str(parts[0])
    try:
        amount = Decimal(first_normalized)
        if amount <= 0:
            return None
        # Кап на сумму: если юзер ввёл > 19 девяток, клампим к максимуму
        # вместо полного отказа в инлайне. Так юзер хоть что-то увидит.
        _MAX_AMOUNT = Decimal("9" * 19)  # = 9 999 999 999 999 999 999
        if amount > _MAX_AMOUNT:
            amount = _MAX_AMOUNT
        ccy_parts = parts[1:]
    except Exception:
        ccy_parts = parts

    if not ccy_parts or len(ccy_parts) > 2:
        return None
    base = _normalize_ccy(ccy_parts[0])
    target = _normalize_ccy(ccy_parts[1]) if len(ccy_parts) >= 2 else None
    if not base:
        return None
    if len(ccy_parts) >= 2 and not target:
        return None
    return amount, base, target


async def _build_conversion_text(
    amount: Decimal,
    base: str,
    target: str | None,
    *,
    default_target: str = "USD",
    lang: str = "ru",
    period_days: int = 7,
    prefetched_history: list[tuple[datetime, float]] | None = None,
) -> str | None:
    """
    Renders the inline-conversion message body. When `target` is None, falls back
    to `default_target` (typically the user's primary currency from settings).
    """
    from app.i18n import t as _t

    base_usd = await _usd_rate_for(base)
    if base_usd is None or base_usd <= 0:
        return None

    if not target:
        target = default_target or "USD"

    target_usd = await _usd_rate_for(target)
    if target_usd is None or target_usd <= 0:
        # Fallback if the user's preferred currency isn't supported by our rate API.
        target = "USD"
        target_usd = await _usd_rate_for(target)
        if target_usd is None or target_usd <= 0:
            return None

    rate = base_usd / target_usd
    target_amount = amount * rate

    # Конвертация конкретной суммы (не 1) → показываем просто результат без %
    # и без эмодзи. Это согласуется с дизайном conv-карточки.
    is_conversion = amount != Decimal("1")

    pct: Decimal | None = None

    # Берём ту же 7-дневную историю, что использует карточка, для:
    # - согласованности курса (rate) с тем что нарисовано
    # - расчёта % (только для amount=1)
    if prefetched_history is not None:
        history = prefetched_history
    else:
        try:
            history = await _fx_history(base, target, days=period_days)
        except Exception:
            history = []
    if history and len(history) >= 2:
        first_rate = history[0][1]
        # Курс для показа — ЖИВОЙ (base_usd/target_usd, посчитан выше), а НЕ
        # последняя точка истории: она может отставать (даёт 1.6 вместо 1.657…).
        # Историю используем только для % за период.
        if not is_conversion and first_rate > 0:
            pct = Decimal(str((float(rate) - first_rate) / first_rate * 100.0))

    # Фоллбэки для % если истории не было (только для amount=1)
    if not is_conversion and pct is None:
        base_past = await _historic_usd_rate(base, days_ago=7)
        target_past = await _historic_usd_rate(target, days_ago=7)
        if (
            base_past is not None and target_past is not None
            and base_past > 0 and target_past > 0
        ):
            past_rate = base_past / target_past
            if past_rate > 0:
                pct = (rate - past_rate) / past_rate * Decimal("100")
        if pct is None and "TON" in {base, target}:
            ton_pct = await _ton_7d_pct()
            if ton_pct is not None:
                if base == "TON" and target != "TON":
                    pct = ton_pct
                elif target == "TON" and base != "TON":
                    pct = -ton_pct

    # Иконки: крипта → монета, фиат → флаг (ccy_tg сам выбирает). Раньше обе
    # стороны шли через coin_tg → фиат получал серую крипто-монету.
    from app.bot.emoji import ccy_tg as _ccy_tg, tg as _tg
    base_ico = _ccy_tg(base, "🪙")
    target_ico = _ccy_tg(target, "🪙")
    line1 = (
        f"{base_ico} <b>{_fmt_main(amount)} {display_ticker(base)}</b> = "
        f"{target_ico} <b>{_fmt_rate(target_amount)} {display_ticker(target)}</b>"
    )

    if is_conversion:
        # Конверсия: одна строка "X BASE = Y TARGET".
        return line1

    # Курс пары: вторая строка — стрелка + % за N дней.
    if pct is not None:
        sign = "+" if pct >= 0 else "−"
        num = f"{abs(pct):.2f}"
        if "." in num:
            num = num.rstrip("0").rstrip(".")
        period_label = _t(f"inline.in_{period_days}_days", lang)
        if period_label == f"inline.in_{period_days}_days":
            period_label = (
                f"in {period_days}d" if lang == "en" else f"за {period_days}д"
            )
        arrow = _tg("⬆️" if pct >= 0 else "⬇️")
        return f"{line1}\n{arrow} <b>{sign}{num}%</b> {period_label}"
    return line1


# Допустимые таймфреймы для rate-карточки
_TIMEFRAMES = (1, 7, 30)
_DEFAULT_TIMEFRAME = 7


def _tf_label(days: int, lang: str) -> str:
    """Короткий лейбл для кнопки: '1д' / '7д' / '30д' (lang-aware)."""
    if lang == "en":
        return f"{days}d"
    return f"{days}д"


def _fx_refresh_keyboard(
    amount: Decimal,
    base: str,
    target: str | None,
    *,
    lang: str = "ru",
    period: int = _DEFAULT_TIMEFRAME,
    show_timeframes: bool = True,
) -> InlineKeyboardMarkup:
    """
    Клавиатура под инлайн-сообщением:
      [1д] [• 7д •] [30д]      <- только для rate-карточки (amount=1)
      [Обновить курс]

    Активный таймфрейм помечается точками по краям лейбла.
    """
    from app.i18n import t as _t

    amt_str = format(amount.normalize(), "f")
    if amt_str.endswith("."):
        amt_str = amt_str[:-1]
    target_str = target or "-"

    rows: list[list[InlineKeyboardButton]] = []

    # Таймфреймы — только для курса (amount=1), не для конвертации
    if show_timeframes and amount == Decimal("1"):
        tf_row = []
        for days in _TIMEFRAMES:
            label = _tf_label(days, lang)
            if days == period:
                label = f"• {label} •"
            tf_row.append(InlineKeyboardButton(
                text=label,
                callback_data=f"fxtf:{amt_str}:{base}:{target_str}:{days}",
            ))
        rows.append(tf_row)

    # Кнопка обновления — несёт текущий период в callback_data
    rows.append([
        InlineKeyboardButton(
            text=_t("inline.refresh", lang),
            callback_data=f"fxupd:{amt_str}:{base}:{target_str}:{period}",
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Cache: (base, target, lang, period_days, tz) → (preview_url, ts).
# Период + таймзона включены в ключ — для 1-дневки tz влияет на лейблы.
# Для 7/30 период не зависит от tz и tz="" в ключе.
_fx_chart_url_cache: dict[tuple[str, str, str, int, str], tuple[str, float]] = {}
# Cache for conversion cards: (amount_str, base, target, lang) → (url, ts).
# Карточка-конвертация зависит и от суммы, поэтому ключ включает её.
_conv_card_url_cache: dict[tuple[str, str, str, str], tuple[str, float]] = {}
_FX_CHART_TTL = 1800  # 30 min

# Куда заливать сгенерированные PNG. Если пусто — фоллбэк на старый flow с storage chat.
import os as _os
_CARD_UPLOAD_URL = _os.getenv(
    "CARD_UPLOAD_URL",
    (_os.getenv("PUBLIC_BASE_URL", "").rstrip("/") + "/upload") if _os.getenv("PUBLIC_BASE_URL") else "",
).rstrip("/")
_CARD_UPLOAD_TOKEN = _os.getenv("CARD_UPLOAD_TOKEN", "")


_PROFILE_VIEW_MODES = {"balance", "pnl", "structure"}
_PROFILE_VIEW_PERIOD_DAYS = {"1d": 1, "7d": 7, "30d": 30}
# Кэш URL карточки по (uid, mode, period, total_int, delta_int).
_PROFILE_VIEW_URL_CACHE: dict[tuple, str] = {}
# Per-user live balance cache (2 min TTL). Защищает от тонапи-флапа: если все
# кошельки не ответили — используем последнее известное значение. Структура:
#   uid → (timestamp, ton_price, ton_total_amt, stables_usd, other_jettons_usd)
_PROFILE_BAL_CACHE: dict[int, tuple] = {}
# Кэш исторических TON-цен (Binance/CoinGecko) — общий для всех юзеров.
# period_days → (fetched_at, [(ts, usd_price)]).
_PROFILE_TON_PRICE_HISTORY_CACHE: dict[int, tuple] = {}
_PROFILE_TON_PRICE_HISTORY_TTL = 15 * 60  # 15 мин — цена раз в полчаса, хватит


def prune_caches() -> None:
    """Чистка in-memory кэшей транзакций (зовётся планировщиком)."""
    import time as _t
    now = _t.time()
    for uid in list(_PROFILE_BAL_CACHE.keys()):
        ent = _PROFILE_BAL_CACHE.get(uid)
        if not ent or now - (ent[0] or 0) > 3600:
            _PROFILE_BAL_CACHE.pop(uid, None)
    for uid in list(_last_fx_refresh.keys()):
        if now - _last_fx_refresh.get(uid, 0) > 86400:
            _last_fx_refresh.pop(uid, None)
    for uid in list(_start_timestamps.keys()):
        ts = [t for t in _start_timestamps.get(uid, []) if now - t < 3600]
        if ts:
            _start_timestamps[uid] = ts
        else:
            _start_timestamps.pop(uid, None)


async def _ton_price_at_samples(
    *, period_days: int, samples: int, current_price: float,
) -> list[float]:
    """Возвращает список из `samples` TON-USD цен на тех же таймстампах, что и
    `_build_ton_balance_history`. Если истории нет — забивает текущей ценой
    (поведение до этого фикса)."""
    from datetime import datetime as _dt, timedelta as _td
    import time as _t
    now = _dt.utcnow()
    period_start = now - _td(days=period_days)

    cached = _PROFILE_TON_PRICE_HISTORY_CACHE.get(period_days)
    pts: list[tuple] = []
    if cached and (_t.time() - cached[0]) < _PROFILE_TON_PRICE_HISTORY_TTL:
        pts = cached[1]
    else:
        try:
            pts = await _fetch_ton_history(days=period_days)
        except Exception:
            pts = []
        if pts:
            _PROFILE_TON_PRICE_HISTORY_CACHE[period_days] = (_t.time(), pts)

    if not pts:
        return [current_price] * samples

    pts_sorted = sorted(pts, key=lambda p: p[0])

    def _price_at(t: _dt) -> float:
        # Последняя известная цена <= t; если t раньше первой точки — берём первую.
        val = pts_sorted[0][1]
        for ts, p in pts_sorted:
            if ts <= t:
                val = p
            else:
                break
        return val

    span = (now - period_start).total_seconds() or 1.0
    out: list[float] = []
    for i in range(samples):
        t = period_start + _td(seconds=span * i / max(1, samples - 1))
        out.append(_price_at(t))
    # Последняя точка — текущая цена, чтобы серия согласовывалась с live-балансом.
    if current_price > 0:
        out[-1] = current_price
    return out


async def _build_ton_balance_history(
    *, accounts: list, period_days: int, samples: int = 32,
) -> list[float]:
    """
    Реконструирует историю TON-баланса (сумма по всем кошелькам пользователя)
    за последние `period_days` дней. Делает `samples` равномерно распределённых
    точек. Возвращает список float (TON-эквивалент).

    Алгоритм:
      • для каждого кошелька берём текущий live-баланс
      • тянем транзакции за период через tonapi
      • идём назад во времени и применяем дельты:
            balance_BEFORE = balance_AFTER - in + out + fees
      • получаем (timestamp, balance) точки
      • суммируем по всем кошелькам
      • семплируем равномерно
    """
    from datetime import datetime as _dt, timedelta as _td
    from app.config import get_settings as _gs
    from app.services.ton_service import TonService as _TS
    _ton = _TS()
    base_url = _gs().ton_api_url

    now = _dt.utcnow()
    period_start = now - _td(days=period_days)

    # Для каждого кошелька получаем (timestamps, balances)
    per_wallet_snapshots: list[list[tuple[_dt, float]]] = []
    client = get_http_client()
    for acc in accounts or []:
        try:
            cur = await _ton.get_live_balance_ton(acc) or 0
            bal = float(cur)
        except Exception:
            bal = 0.0
        snapshots: list[tuple[_dt, float]] = [(now, bal)]
        try:
            url = f"{base_url}/blockchain/accounts/{acc.external_ref}/transactions"
            r = await client.get(url, params={"limit": 200}, timeout=15)
            txs = r.json().get("transactions", []) if r.status_code == 200 else []
        except Exception:
            txs = []
        # txs — обычно отсортированы по времени убывания.
        for tx in txs:
            try:
                ts = _dt.utcfromtimestamp(int(tx["utime"]))
            except Exception:
                continue
            if ts < period_start:
                break
            in_v = int((tx.get("in_msg") or {}).get("value", 0) or 0)
            out_v = sum(
                int(m.get("value", 0) or 0) for m in (tx.get("out_msgs") or [])
            )
            fee_v = int(tx.get("total_fees", 0) or 0)
            delta_ton = (in_v - out_v - fee_v) / 1e9
            bal -= delta_ton  # балaнс ДО этой tx
            snapshots.append((ts, bal))
        snapshots.sort(key=lambda p: p[0])
        per_wallet_snapshots.append(snapshots)

    # Семплируем по period равномерно
    if not per_wallet_snapshots:
        return [0.0] * samples
    span = (now - period_start).total_seconds() or 1.0

    def _bal_at(snapshots: list[tuple[_dt, float]], t: _dt) -> float:
        val = snapshots[0][1] if snapshots else 0.0
        for ts, b in snapshots:
            if ts <= t:
                val = b
            else:
                break
        return val

    out: list[float] = []
    for i in range(samples):
        t = period_start + _td(seconds=span * i / max(1, samples - 1))
        total = sum(_bal_at(snap, t) for snap in per_wallet_snapshots)
        out.append(total)
    return out


async def _profile_view_text_and_url(
    *, uid: int, uname: str | None, mode: str, period: str,
    bot=None,
) -> tuple[str, str | None]:
    """Возвращает (HTML-текст, image_url) для данного режима/периода.

    Используется и render_profile_view, и inline-handler.
    """
    if mode not in _PROFILE_VIEW_MODES:
        mode = "balance"
    if period not in _PROFILE_VIEW_PERIOD_DAYS:
        period = "7d"
    from app.db.session import SessionLocal
    from app.db.models import ProfileSnapshot
    from app.i18n import t
    from app.services.fx_service import FxService as _Fx
    from app.services.ledger_service import LedgerService as _Led
    from datetime import datetime as _dt, timedelta as _td
    from decimal import Decimal as _Dec
    from sqlalchemy import select as _sel

    _ledger = _Led()
    _fx = _Fx()
    from app.db.models import AccountType as _AT
    from app.services.ton_service import TonService as _TS
    _ton = _TS()
    _STABLE_SYMS = {"USDT", "USDC", "DAI", "BUSD", "TUSD", "USD₮", "FDUSD"}

    async with SessionLocal() as db:
        user = await _ledger.ensure_user(db, uid, uname)
        lang = getattr(user, "language", "ru") or "ru"
        base_ccy = (
            user.base_currency.value if user.base_currency else "UAH"
        )
        accounts = await _ledger.get_active_accounts_by_type(
            db, user.id, _AT.TON_WALLET,
        )
        cutoff = _dt.utcnow() - _td(days=_PROFILE_VIEW_PERIOD_DAYS[period])
        snap_past = (await db.execute(
            _sel(ProfileSnapshot)
            .where(ProfileSnapshot.user_id == user.id)
            .where(ProfileSnapshot.snapshot_at <= cutoff)
            .order_by(ProfileSnapshot.snapshot_at.desc()).limit(1)
        )).scalars().first()
        uah_per_usd = await _fx.latest_uah_per_usd(db) or _Dec("40")

    # ============================================================
    # Кэш балансов: tonapi флапает (timeout / rate-limit), поэтому
    # кэшируем последний УСПЕШНЫЙ результат на 2 минуты per-user.
    # При неудачном fetch — возвращаем последний кэш (если есть),
    # чтобы цифры не уходили в 0 на ровном месте.
    # ============================================================
    import asyncio as _aio
    import time as _t
    global _PROFILE_BAL_CACHE
    _BAL_TTL = 120  # секунды
    cached = _PROFILE_BAL_CACHE.get(uid)
    cache_ts = cached[0] if cached else 0
    fresh = cached and (_t.time() - cache_ts < _BAL_TTL)

    if fresh:
        _, ton_price, ton_total_amt, stables_usd, other_jettons_usd = cached
    else:
        # TON-цена.
        ton_price = _Dec("0")
        try:
            p = await _ton.ton_price_usd()
            if p:
                ton_price = _Dec(str(p))
        except Exception:
            pass

        # Параллельный fetch по всем кошелькам с ретраями.
        # jets может быть None — это СБОЙ запроса жетонов (429 на холодном
        # кеше), его надо отличать от [] (реально нет жетонов).
        # При сбое TonAPI-жетонов тянем стейблы с liteserver (без 429),
        # чтобы USDT учитывался в структуре. Возвращаем (bal, jets, lite).
        async def _fetch_one(acc):
            for attempt in range(2):
                try:
                    bal, jets = await _aio.gather(
                        _ton.get_live_balance_ton(acc),
                        _ton.get_jettons_detailed(acc, none_on_fail=True),
                    )
                    lite = None
                    if jets is None:
                        try:
                            lite = await _ton.get_stable_balances_lite(acc)
                        except Exception:
                            lite = None
                    return bal, jets, lite
                except Exception as exc:
                    if attempt == 0:
                        await _aio.sleep(0.4)
                        continue
                    _log.warning("wallet fetch failed for %s: %s", acc.external_ref[:8], exc)
                    return None, None, None
            return None, None, None

        results = await _aio.gather(*[_fetch_one(a) for a in accounts])

        ton_total_amt = _Dec("0")
        stables_usd = _Dec("0")
        other_jettons_usd = _Dec("0")
        n_ok = 0
        jettons_unavailable = False  # жетоны не отдались И liteserver тоже не помог
        for bal_ton, jets, lite in results:
            if bal_ton is None and jets is None and not lite:
                # Совсем не получили данных по этому кошельку — пропускаем (НЕ
                # принуждаем к нулю): если есть свежий кэш — он будет лучше.
                continue
            n_ok += 1
            if bal_ton:
                ton_total_amt += _Dec(str(bal_ton))
            if jets is None:
                # TonAPI-жетоны не отдались. Стейблы берём с liteserver (USDT/USDC,
                # 1:1 USD). «Прочее» в этом случае не посчитаем — пометим как
                # unavailable, чтобы при наличии кэша взять прошлое значение.
                if lite:
                    for _sym, _amt in lite.items():
                        stables_usd += _Dec(str(_amt))
                else:
                    jettons_unavailable = True
                continue
            for jet in jets:
                sym = (jet.get("symbol") or "").upper().replace("₮", "T")
                usd = jet.get("usd_value")
                if usd is None:
                    continue
                if sym in _STABLE_SYMS:
                    stables_usd += _Dec(str(usd))
                else:
                    other_jettons_usd += _Dec(str(usd))

        # Если ни один кошелёк не ответил — используем старый кэш, чтобы
        # не показывать пустоту (в т.ч. если accounts вообще пуст — кэш None).
        if n_ok == 0 and cached:
            _, ton_price, ton_total_amt, stables_usd, other_jettons_usd = cached
            _log.info("balance fetch: all wallets failed, using stale cache for uid=%s", uid)
        elif jettons_unavailable and cached and stables_usd == 0:
            # TON свежий, но ни жетоны TonAPI, ни liteserver не отдались —
            # берём стейблы/прочее из кэша, чтобы USDT не пропадал на 429.
            _, _, _, stables_usd, other_jettons_usd = cached
            _log.info("balance fetch: jettons unavailable, keeping cached stables for uid=%s", uid)
        elif n_ok > 0:
            # Сохраняем кэш (полные данные).
            _PROFILE_BAL_CACHE[uid] = (
                _t.time(), ton_price, ton_total_amt, stables_usd, other_jettons_usd,
            )

    ton_usd = ton_total_amt * ton_price
    total_usd = ton_usd + stables_usd + other_jettons_usd
    mono_usd = stables_usd  # стейблы — это и есть "стейблкоины" в структуре
    other_usd = other_jettons_usd

    def _pct(part: _Dec) -> int:
        if total_usd <= 0:
            return 0
        return int(round(part / total_usd * 100))

    if base_ccy == "UAH":
        balance_amount = total_usd * uah_per_usd
    elif base_ccy == "USD":
        balance_amount = total_usd
    else:
        balance_amount = total_usd

    # Дельта считаем из реконструированной серии (та же что в графике),
    # чтобы delta и chart показывали одну и ту же реальность. Старый
    # ProfileSnapshot хранил баланс с жетонами которых сейчас может уже не
    # быть — отсюда фантомные -99% при якобы растущем графике. Серия
    # строится ниже; здесь только её предвычисляем.
    period_days = _PROFILE_VIEW_PERIOD_DAYS[period]
    _series_for_delta: list[float] = []
    _ton_price_series: list[float] = []
    try:
        steps_for_delta = 32
        _cur_price_f = float(ton_price) if ton_price > 0 else 0.0
        ton_history_for_delta, _ton_price_series = await _aio.gather(
            _build_ton_balance_history(
                accounts=accounts, period_days=period_days, samples=steps_for_delta,
            ),
            _ton_price_at_samples(
                period_days=period_days, samples=steps_for_delta,
                current_price=_cur_price_f,
            ),
        )
        _jettons_baseline = float(stables_usd + other_jettons_usd)
        _series_for_delta = [
            t_at * _ton_price_series[i] + _jettons_baseline
            for i, t_at in enumerate(ton_history_for_delta)
        ]
    except Exception:
        _series_for_delta = []
        _ton_price_series = []

    delta_pct: _Dec | None = None
    if len(_series_for_delta) >= 2 and _series_for_delta[0] > 0:
        delta_pct = _Dec(str(
            (_series_for_delta[-1] - _series_for_delta[0])
            / _series_for_delta[0] * 100
        ))
    elif snap_past and _Dec(snap_past.total_usd or 0) > 0:
        # Fallback на снапшоты, если реконструкция не сложилась
        # (нет accounts / TonAPI 429). Здесь та же старая формула.
        delta_pct = (
            (total_usd - _Dec(snap_past.total_usd)) / _Dec(snap_past.total_usd) * _Dec(100)
        )
    if delta_pct is None:
        delta_html = "—"
    else:
        sign = "+" if delta_pct >= 0 else ""
        color = "🟢" if delta_pct >= 0 else "🔴"
        delta_html = f"{color} <b>{sign}{delta_pct:.2f}%</b>"

    period_label = t(f"profile.period.{period}", lang)
    display_name = (uname or user.username or str(uid)).lstrip("@")
    key_map = {
        "balance": "profile.card.title_balance",
        "pnl": "profile.card.title_pnl",
        "structure": "profile.card.title_structure",
    }
    body = t(key_map[mode], lang).format(
        tg_id=uid, name=display_name,
        balance=f"{balance_amount:,.2f}".replace(",", " "),
        ccy=base_ccy,
        delta_html=delta_html, period_label=period_label,
        stables=_pct(mono_usd), ton=_pct(ton_usd),
        other=_pct(other_usd),
    )

    # Динамическая карточка в стиле rate-card: bg + watermark + белая
    # карточка. Внутри — заголовок, баланс, дельта, структура, и
    # график (PNL) / донат (Структура). Кэш по (uid, mode, period, total).
    from app.services.card_service import (
        ProfileCardData, render_off_loop, render_profile_card,
    )

    # --- История для графика (balance & pnl) ---
    sparkline: list[float] = []
    date_labels: list[str] = []
    try:
        if mode in {"balance", "pnl"}:
            from datetime import datetime as _dt, timedelta as _td
            period_days = _PROFILE_VIEW_PERIOD_DAYS[period]

            # Переиспользуем серию из delta-расчёта (та же шкала времени),
            # чтобы delta и chart показывали одну и ту же реальность.
            balance_usd_series = list(_series_for_delta)

            # Переводим в базовую валюту (UAH) если надо
            if base_ccy == "UAH":
                rate = float(uah_per_usd) if uah_per_usd else 40.0
                series_in_base = [v * rate for v in balance_usd_series]
            else:
                series_in_base = balance_usd_series

            if mode == "pnl":
                # Incremental P&L: дельта между соседними точками. Спокойные
                # дни → 0, события (приход/уход) → спайк. Cumulative-вариант
                # «оставлял хвост» после первого изменения до конца периода.
                sparkline = [
                    series_in_base[i] - series_in_base[i - 1] if i > 0 else 0.0
                    for i in range(len(series_in_base))
                ]
            else:
                sparkline = series_in_base

            # Даты для оси X
            try:
                now = _dt.utcnow()
                if period_days <= 1:
                    pts = [now - _td(hours=24 - 6 * i) for i in range(5)]
                    date_labels = [p.strftime("%H:%M") for p in pts]
                else:
                    months_en = ["JAN","FEB","MAR","APR","MAY","JUN","JUL","AUG","SEP","OCT","NOV","DEC"]
                    n_labels = 4
                    pts = [
                        now - _td(days=period_days * (1 - i / (n_labels - 1)))
                        for i in range(n_labels)
                    ]
                    date_labels = [f"{months_en[p.month - 1]} {p.day}" for p in pts]
            except Exception:
                date_labels = []
            # Даты по концам периода (примерно).
            try:
                from datetime import datetime as _dt, timedelta as _td
                days_map = {"1d": 1, "7d": 7, "30d": 30}
                d = days_map.get(period, 7)
                now = _dt.utcnow()
                if d == 1:
                    # 4 метки по часам
                    date_labels = [(now - _td(hours=6 - 2 * i)).strftime("%H:%M") for i in range(4)]
                else:
                    # 4 метки в формате MAY 4
                    months_en = ["JAN","FEB","MAR","APR","MAY","JUN","JUL","AUG","SEP","OCT","NOV","DEC"]
                    pts = [now - _td(days=d - (d * i / 3)) for i in range(4)]
                    date_labels = [f"{months_en[p.month - 1]} {p.day}" for p in pts]
            except Exception:
                date_labels = []
    except Exception:
        sparkline = []
        date_labels = []

    # --- Аватар пользователя ---
    avatar_path: str | None = None
    try:
        from pathlib import Path as _P
        import time as _time
        _avatars_dir = _P("/tmp/yona_avatars")
        _avatars_dir.mkdir(parents=True, exist_ok=True)
        _candidate = _avatars_dir / f"{uid}.jpg"

        # Кэш на 1 час.
        if _candidate.exists() and (_time.time() - _candidate.stat().st_mtime) < 3600:
            avatar_path = str(_candidate)
            _log.info("avatar: using cached %s", avatar_path)
        elif bot is None:
            _log.info("avatar: skip — no bot instance available")
        else:
            photos = await bot.get_user_profile_photos(uid, limit=1)
            _log.info("avatar: total_count=%s for uid=%s", photos.total_count, uid)
            if photos.total_count and photos.photos and photos.photos[0]:
                # Берём самую большую вариацию (последний размер).
                photo_size = photos.photos[0][-1]
                file_id = photo_size.file_id
                file_obj = await bot.get_file(file_id)
                _log.info("avatar: file_path=%s for uid=%s", file_obj.file_path, uid)
                # Скачиваем — пробуем сразу 2 формы API.
                try:
                    await bot.download(file_obj, destination=str(_candidate))
                except (AttributeError, TypeError):
                    await bot.download_file(file_obj.file_path, destination=str(_candidate))
                if _candidate.exists() and _candidate.stat().st_size > 0:
                    avatar_path = str(_candidate)
                    _log.info("avatar: saved %d bytes → %s", _candidate.stat().st_size, avatar_path)
                else:
                    _log.warning("avatar: download produced empty file for uid=%s", uid)
            else:
                _log.info("avatar: no profile photos for uid=%s", uid)
    except Exception as _e:
        _log.warning("avatar fetch FAILED for uid=%s: %s", uid, _e, exc_info=True)
        avatar_path = None

    pcard = ProfileCardData(
        mode=mode, name=display_name,
        balance_str=f"{balance_amount:,.2f}".replace(",", " "),
        ccy=base_ccy,
        delta_pct=float(delta_pct) if delta_pct is not None else None,
        period_label=period_label,
        stables_pct=_pct(mono_usd), ton_pct=_pct(ton_usd),
        other_pct=_pct(other_usd),
        sparkline=sparkline,
        avatar_path=avatar_path,
        date_labels=date_labels,
    )
    cache_key = (
        uid, mode, period,
        int(total_usd * 100),
        int((delta_pct or 0) * 100),
    )
    image_url = _PROFILE_VIEW_URL_CACHE.get(cache_key)
    if not image_url:
        try:
            png = await render_off_loop(render_profile_card, pcard)
            image_url = await _upload_card_to_web(
                png, title=f"Profile/{mode}", description="",
            )
            if image_url:
                _PROFILE_VIEW_URL_CACHE[cache_key] = image_url
        except Exception as _e:
            _log.warning("profile card render failed: %s", _e)
    return body, image_url


async def _render_profile_view(
    *, bot, chat_id: int, uid: int, uname: str | None,
    mode: str = "balance", period: str = "7d",
) -> None:
    """Экран Профиль / P&L / Структура с превью-картинкой и переключателями."""
    if mode not in _PROFILE_VIEW_MODES:
        mode = "balance"
    if period not in _PROFILE_VIEW_PERIOD_DAYS:
        period = "7d"
    from app.bot.panel import push_text_panel

    body, image_url = await _profile_view_text_and_url(
        uid=uid, uname=uname, mode=mode, period=period, bot=bot,
    )
    lang, _ = await _user_lang_and_currency(uid)
    kb = profile_view_keyboard(mode=mode, period=period, lang=lang)
    if image_url:
        from aiogram.types import LinkPreviewOptions
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=body, reply_markup=kb, parse_mode="HTML",
            link_preview_options=LinkPreviewOptions(
                url=image_url, prefer_large_media=True, show_above_text=True,
            ),
        )
    else:
        await push_text_panel(
            bot=bot, chat_id=chat_id, user_id=uid,
            text=body, reply_markup=kb, parse_mode="HTML",
            disable_web_preview=True,
        )


async def _upload_card_to_web(
    png_bytes: bytes,
    title: str,
    description: str = "",
) -> str | None:
    """
    Загружает PNG на наш веб-сервис и возвращает **image_url** — прямую ссылку
    на PNG. Telegram при таком URL (Content-Type: image/png) показывает превью
    как нативную картинку и открывает её в своём вьювере при тапе, а не редиректит
    в браузер. (Как у CryptoBot.)
    """
    if not _CARD_UPLOAD_URL:
        return None
    try:
        files = {"image": ("card.png", png_bytes, "image/png")}
        data = {"title": title, "description": description}
        if _CARD_UPLOAD_TOKEN:
            data["x_upload_token"] = _CARD_UPLOAD_TOKEN
        r = await get_http_client().post(_CARD_UPLOAD_URL, files=files, data=data, timeout=15)
        r.raise_for_status()
        payload = r.json()
        image_url = payload.get("image_url")
        if isinstance(image_url, str) and image_url.startswith("http"):
            return image_url
    except Exception as exc:
        _log.warning("Card upload to web failed: %s", exc)
    return None


async def _fetch_ton_binance(days: int = 7) -> list[tuple[datetime, float]]:
    """
    Binance klines for TONUSDT at 30-minute intervals.
    Free, no auth required, supports custom interval+range.
    days=7 → 336 points (7 * 48 half-hours).
    """
    limit = max(1, min(1000, days * 48))
    try:
        r = await get_http_client().get(
            "https://api.binance.com/api/v3/klines",
            params={"symbol": "TONUSDT", "interval": "30m", "limit": str(limit)},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: list[tuple[datetime, float]] = []
    for kline in data:
        if not isinstance(kline, list) or len(kline) < 5:
            continue
        try:
            ts = datetime.utcfromtimestamp(int(kline[0]) / 1000)
            close = float(kline[4])
            if close > 0:
                out.append((ts, close))
        except (TypeError, ValueError):
            continue
    return out


async def _fetch_ton_coingecko(days: int = 7) -> list[tuple[datetime, float]]:
    """
    CoinGecko fallback for TON. Free-tier granularity is auto:
      days=1     → 5-min, days=2-90 → hourly, days=91+ → daily.
    """
    try:
        r = await get_http_client().get(
            "https://api.coingecko.com/api/v3/coins/the-open-network/market_chart",
            params={"vs_currency": "usd", "days": str(days)},
            timeout=10,
        )
        r.raise_for_status()
        data = r.json()
    except Exception:
        return []
    pts = data.get("prices") or []
    return [(datetime.utcfromtimestamp(int(t) / 1000), float(p)) for t, p in pts]


async def _fetch_ton_history(days: int = 7) -> list[tuple[datetime, float]]:
    """
    Tries Binance (30-min, supports 7d natively); falls back to CoinGecko if it
    fails (e.g. blocked region).
    """
    pts = await _fetch_ton_binance(days=days)
    if pts:
        return pts
    return await _fetch_ton_coingecko(days=days)


_cg_history_cache: dict[tuple[str, int], tuple[list, float]] = {}
_CG_HISTORY_TTL = 60 * 60          # 1h — market_chart is heavy and rate-limited
_cg_id_cache: dict[str, str | None] = {}   # ticker → coin_id (or None if not found)
_log = logging.getLogger(__name__)


async def _fetch_cg_history(ticker: str, days: int) -> list[tuple[datetime, float]]:
    """USD-price history for any CoinGecko-listed coin (including memcoins).

    Aggressively cached (1h) so the same pair doesn't burn through CG's free
    rate-limit on every render. Logs failures explicitly.
    """
    s = ticker.upper().strip()
    cache_key = (s, days)
    now = _time.time()
    cached = _cg_history_cache.get(cache_key)
    if cached and (now - cached[1]) < _CG_HISTORY_TTL:
        return cached[0]

    coin_id = _CG_TICKER_OVERRIDES.get(s) or _cg_id_cache.get(s)
    if not coin_id and s not in _cg_id_cache:
        try:
            r = await get_http_client().get(
                "https://api.coingecko.com/api/v3/search",
                params={"query": s},
                timeout=10,
            )
            r.raise_for_status()
            payload = r.json() or {}
            best: dict | None = None
            for c in payload.get("coins", []) or []:
                if (c.get("symbol") or "").upper() != s:
                    continue
                if best is None or (c.get("market_cap_rank") or 10**9) < (best.get("market_cap_rank") or 10**9):
                    best = c
            coin_id = best.get("id") if best else None
            _cg_id_cache[s] = coin_id
        except Exception as exc:
            _log.warning("CoinGecko search failed for %s: %s", s, exc)
            _cg_id_cache[s] = None
            _cg_history_cache[cache_key] = ([], now)
            return []
    if not coin_id:
        _cg_history_cache[cache_key] = ([], now)
        return []

    try:
        r = await get_http_client().get(
            f"https://api.coingecko.com/api/v3/coins/{coin_id}/market_chart",
            params={"vs_currency": "usd", "days": str(days)},
            timeout=15,
        )
        if r.status_code == 429:
            _log.warning("CoinGecko rate-limited fetching market_chart for %s", s)
            _cg_history_cache[cache_key] = ([], now)
            return []
        r.raise_for_status()
        payload = r.json() or {}
    except Exception as exc:
        _log.warning("CoinGecko market_chart failed for %s: %s", s, exc)
        _cg_history_cache[cache_key] = ([], now)
        return []
    points = payload.get("prices") or []
    series = [
        (datetime.utcfromtimestamp(int(t) / 1000), float(p))
        for t, p in points if p
    ]
    _cg_history_cache[cache_key] = (series, now)
    return series


# fawazahmed0/exchange-api on jsDelivr — wide currency coverage including RUB/UAH/BYN.
_FIAT_HISTORY_CACHE: dict[tuple[str, str], tuple[float, float]] = {}  # (ticker, date_iso) → (usd_per_ticker, fetched_at)
_FIAT_HISTORY_TTL = 6 * 3600  # 6h — daily data refreshes once a day server-side


async def _fetch_fiat_history(ticker: str, days: int) -> list[tuple[datetime, float]]:
    """Daily USD-per-ticker for the last `days` days via fawazahmed0 CDN.
    All daily fetches share a single httpx client; failed days are silently
    dropped, missing currencies are logged once.
    """
    s = ticker.lower().strip()
    if s in {"usd", "usdt"}:
        return []
    today = datetime.utcnow().date()
    dates = [today - timedelta(days=days - 1 - i) for i in range(days)]
    now = _time.time()

    client = get_http_client()

    async def _one(date) -> tuple[datetime, float] | None:
        key = (s, date.isoformat())
        cached = _FIAT_HISTORY_CACHE.get(key)
        if cached and (now - cached[1]) < _FIAT_HISTORY_TTL:
            return (datetime.combine(date, datetime.min.time().replace(hour=12)), cached[0])
        url = (
            f"https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@{date.isoformat()}"
            "/v1/currencies/usd.json"
        )
        try:
            r = await client.get(url, timeout=8)
            r.raise_for_status()
            payload = r.json() or {}
        except Exception:
            return None
        usd_rates = payload.get("usd") or {}
        per = usd_rates.get(s)
        if not per:
            return None
        try:
            usd_per_ticker = 1.0 / float(per)
        except Exception:
            return None
        _FIAT_HISTORY_CACHE[key] = (usd_per_ticker, now)
        return (datetime.combine(date, datetime.min.time().replace(hour=12)), usd_per_ticker)

    results = await asyncio.gather(*[_one(d) for d in dates])
    out = [r for r in results if r is not None]
    if not out:
        _log.info("Fiat history empty for %s (%d days)", s.upper(), days)
    return out


_FIAT_TICKERS_SET: set[str] = {
    "USD", "EUR", "GBP", "JPY", "CNY", "RUB", "UAH", "BYN", "PLN", "UZS",
    "CAD", "AUD", "CHF", "KZT", "TRY", "INR", "KRW", "BRL", "MXN", "HKD",
    "SGD", "NOK", "SEK", "DKK", "CZK", "HUF", "RON", "BGN", "ZAR", "NZD",
    "ILS", "AED", "SAR", "ARS", "CLP", "COP", "PEN", "EGP", "NGN", "VND",
    "THB", "MYR", "IDR", "PHP", "PKR", "BDT",
    # Расширение под клавиатуру выбора основной валюты:
    "AMD", "GEL", "AZN", "KGS", "TJS", "LKR", "MDL",
}


async def _fetch_usd_history(ticker: str, days: int) -> list[tuple[datetime, float]]:
    """USD per `ticker` over the last `days`. Picks the right source per ticker class.

    Order matters: fiat tickers must NOT be searched on CoinGecko — otherwise a
    scam coin sharing the ticker (e.g. several listings use the symbol "RUB") can
    hijack the lookup and return microscopic prices. Fiat goes straight to the
    fawazahmed0 currency CDN.
    """
    s = ticker.upper().strip()
    if s in {"USD", "USDT"}:
        now = datetime.utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
        return [(now - timedelta(days=days - 1 - i), 1.0) for i in range(days)]

    if s == "TON":
        return await _fetch_ton_history(days)

    # Fiat path first — never let CoinGecko intercept a real currency ticker.
    if s in _FIAT_TICKERS_SET:
        fiat = await _fetch_fiat_history(s, days)
        if fiat:
            return fiat
        # Even fiat may transiently fail (CDN hiccup); fall through to flat-line.
    else:
        # Crypto via CoinGecko (covers BTC, ETH, SOL, DOGS, NOT, MAJOR, …).
        cg = await _fetch_cg_history(s, days)
        if cg:
            return cg

    # Last resort: pad current rate as a flat line so the chart is never empty.
    current = await _usd_rate_for(s)
    if current is not None:
        now = datetime.utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
        return [(now - timedelta(days=days - 1 - i), float(current)) for i in range(days)]
    return []


def _combine_usd_histories(
    base_h: list[tuple[datetime, float]],
    target_h: list[tuple[datetime, float]],
) -> list[tuple[datetime, float]]:
    """Combine base/target USD histories into base→target rate at each timestamp."""
    if not base_h or not target_h:
        return []
    # Use whichever series has more points as the primary time grid.
    primary, secondary, primary_is_base = (
        (base_h, target_h, True) if len(base_h) >= len(target_h)
        else (target_h, base_h, False)
    )
    sec_sorted = sorted(secondary, key=lambda x: x[0])
    out: list[tuple[datetime, float]] = []
    for dt, v in sorted(primary, key=lambda x: x[0]):
        # Nearest-timestamp lookup in the secondary series.
        best = min(sec_sorted, key=lambda x: abs((x[0] - dt).total_seconds()))
        b = v if primary_is_base else best[1]
        t = best[1] if primary_is_base else v
        if t > 0:
            out.append((dt, b / t))
    return out


async def _fx_history(base: str, target: str, days: int = 7) -> list[tuple[datetime, float]]:
    """
    Returns [(datetime, base→target rate)] over the last `days`.
    Pulls real history for every ticker class (TON, other crypto via CoinGecko,
    fiat via fawazahmed0 CDN), so even fiat-fiat pairs get a real 7-day chart.
    """
    base_u = base.upper().strip()
    target_u = target.upper().strip()
    if base_u == target_u:
        return []
    if base_u in {"USD", "USDT"} and target_u in {"USD", "USDT"}:
        return []  # constant 1:1, chart adds no value

    base_h, target_h = await asyncio.gather(
        _fetch_usd_history(base_u, days),
        _fetch_usd_history(target_u, days),
    )
    return _combine_usd_histories(base_h, target_h)


_fx_chart_in_progress: dict[tuple[str, str, str], float] = {}
_FX_INPROGRESS_TIMEOUT = 60  # auto-clear stale locks
_fx_render_lock = asyncio.Lock()  # serialize matplotlib (not thread-safe)


def _cached_fx_preview_url(
    base: str,
    target: str,
    lang: str,
    period_days: int = _DEFAULT_TIMEFRAME,
    tz_name: str = "Europe/Kyiv",
) -> str | None:
    """Возвращает закэшированный preview_url для пары+периода (+tz для 1д)."""
    tz_part = tz_name if period_days <= 1 else ""
    key = (base, target, lang, period_days, tz_part)
    cached = _fx_chart_url_cache.get(key)
    if cached and _time.time() - cached[1] < _FX_CHART_TTL:
        return cached[0]
    return None


# Старое имя — для совместимости с возможными внешними импортами. Можно удалить.


_MONTHS_BY_LANG: dict[str, list[str]] = {
    "en": ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"],
    "ru": ["ЯНВ", "ФЕВ", "МАР", "АПР", "МАЯ", "ИЮН", "ИЮЛ", "АВГ", "СЕН", "ОКТ", "НОЯ", "ДЕК"],
    "uk": ["СІЧ", "ЛЮТ", "БЕР", "КВІ", "ТРА", "ЧЕР", "ЛИП", "СЕР", "ВЕР", "ЖОВ", "ЛИС", "ГРУ"],
}


def _fmt_date_short(dt: datetime, lang: str) -> str:
    months = _MONTHS_BY_LANG.get(lang, _MONTHS_BY_LANG["en"])
    return f"{months[dt.month - 1]} {dt.day}"


def _fmt_time_short(dt: datetime, tz_name: str | None) -> str:
    """Формат '14:30' в указанной таймзоне. dt считается UTC."""
    try:
        from zoneinfo import ZoneInfo
        if tz_name:
            return dt.replace(tzinfo=ZoneInfo("UTC")).astimezone(
                ZoneInfo(tz_name)
            ).strftime("%H:%M")
    except Exception:
        pass
    return dt.strftime("%H:%M")


def _evenly_spaced_labels(
    points: list[tuple[datetime, float]],
    lang: str,
    count: int = 4,
    *,
    as_time: bool = False,
    tz_name: str | None = None,
) -> list[str]:
    """
    Если as_time=True, формат '14:30' в TZ юзера (для 1-дневного графика).
    Иначе — короткая дата в формате 'MAY 27' / 'МАЯ 27' и т.п.
    """
    if not points:
        return []

    def _fmt(dt: datetime) -> str:
        if as_time:
            return _fmt_time_short(dt, tz_name)
        return _fmt_date_short(dt, lang)

    if len(points) <= count:
        return [_fmt(dt) for dt, _ in points]
    step = (len(points) - 1) / (count - 1)
    idxs = [int(round(i * step)) for i in range(count)]
    return [_fmt(points[i][0]) for i in idxs]


async def _build_and_cache_fx_chart(
    bot,
    base: str,
    target: str,
    lang: str,
    period_days: int = _DEFAULT_TIMEFRAME,
    tz_name: str = "Europe/Kyiv",
    prefetched_prices: list[tuple[datetime, float]] | None = None,
) -> str | None:
    """
    Генерит rate-карточку для пары base/target с указанным периодом графика
    (1/7/30 дней), грузит на наш веб-сервис, возвращает image_url.

    Для 1-дневного графика лейблы показывают часы в таймзоне юзера.
    Для остальных — короткие даты.
    """
    # Таймзону включаем в ключ кэша только когда она реально влияет на картинку
    # (т.е. для 1-дневки). Для 7/30 ключ остаётся компактным.
    tz_part = tz_name if period_days <= 1 else ""
    key = (base, target, lang, period_days, tz_part)
    now = _time.time()

    in_prog_at = _fx_chart_in_progress.get(key)
    if in_prog_at and (now - in_prog_at) < _FX_INPROGRESS_TIMEOUT:
        return None
    _fx_chart_in_progress[key] = now
    _render_start = _time.time()

    try:
        if prefetched_prices is not None:
            prices = prefetched_prices
        else:
            prices = await _fx_history(base, target, days=period_days)
        if not prices:
            # Final guaranteed fallback: build a flat 7-day series from the
            # current rate so we always have *something* to render.
            base_usd = await _usd_rate_for(base)
            target_usd = await _usd_rate_for(target)
            if base_usd and target_usd and target_usd > 0:
                current_rate = float(base_usd / target_usd)
                now_dt = datetime.utcnow().replace(hour=12, minute=0, second=0, microsecond=0)
                prices = [
                    (now_dt - timedelta(days=6 - i), current_rate)
                    for i in range(7)
                ]
                _log.info("FX chart flat-line fallback for %s/%s (no history data)", base, target)
            else:
                _log.warning("FX chart skipped for %s/%s: no rate sources", base, target)
                return None

        from app.services.card_service import (
            RateCard, render_off_loop, render_rate_card_to_disk,
        )

        ys = [p[1] for p in prices]
        # Последняя точка = ЖИВОЙ текущий курс (история может отставать) — чтобы
        # цена на карточке совпадала с реальной и с текстом.
        try:
            _b = await _usd_rate_for(base)
            _q = await _usd_rate_for(target)
            if _b and _q and _q > 0:
                ys[-1] = float(_b / _q)
        except Exception:
            pass
        current = ys[-1]
        first = ys[0]
        change_pct = ((current - first) / first * 100.0) if first > 0 else 0.0
        # Для 1-дневного графика — время в таймзоне юзера (HH:MM).
        # Для остальных — короткие даты (англ. месяцы).
        labels = _evenly_spaced_labels(
            prices, "en",
            as_time=(period_days <= 1),
            tz_name=tz_name,
        )

        card = RateCard(
            base=base,
            quote=target,
            price=float(current),
            change_pct=float(change_pct),
            history=[float(y) for y in ys],
            date_labels=labels,
        )

        async with _fx_render_lock:
            try:
                path = await render_off_loop(render_rate_card_to_disk, card)
            except Exception as exc:
                _log.exception("FX chart render failed for %s/%s: %s", base, target, exc)
                return None

        # Заливаем PNG на наш веб-сервис.
        try:
            png_bytes = path.read_bytes()
        except Exception as exc:
            _log.warning("FX chart read failed for %s/%s: %s", base, target, exc)
            return None

        title = f"{base.upper()}/{target.upper()} — {current:.4g}"
        sign = "+" if change_pct >= 0 else "−"
        description = f"{sign}{abs(change_pct):.2f}% за 7 дней"

        page_url = await _upload_card_to_web(png_bytes, title=title, description=description)
        if not page_url:
            _log.warning("FX chart web upload failed for %s/%s", base, target)
            return None

        _fx_chart_url_cache[key] = (page_url, _time.time())
        _log.info(
            "FX chart cached for %s/%s [%dd] (%d history points) → %s",
            base, target, period_days, len(prices), page_url,
        )
        _log_metric("card_renders.jsonl", {
            "type": "rate",
            "base": base.upper(), "target": target.upper(), "lang": lang,
            "period_days": period_days,
            "render_ms": int((_time.time() - _render_start) * 1000),
            "size_bytes": len(png_bytes),
            "history_points": len(prices),
        })
        return page_url
    except Exception as exc:
        _log.exception("FX chart build failed for %s/%s: %s", base, target, exc)
        return None
    finally:
        _fx_chart_in_progress.pop(key, None)


def _conv_amount_key(amount: Decimal) -> str:
    """Стабильное строковое представление суммы для ключа кэша."""
    s = format(amount.normalize(), "f")
    if s.endswith("."):
        s = s[:-1]
    return s


def _cached_conv_preview_url(
    amount: Decimal, base: str, target: str, lang: str,
) -> str | None:
    key = (_conv_amount_key(amount), base.upper(), target.upper(), lang)
    cached = _conv_card_url_cache.get(key)
    if cached and _time.time() - cached[1] < _FX_CHART_TTL:
        return cached[0]
    return None


async def _build_and_cache_conv_card(
    bot, amount: Decimal, base: str, target: str, lang: str,
) -> str | None:
    """
    Рендерит conversion-карточку (для запросов с конкретной суммой, не равной 1)
    и грузит на наш веб-сервис. Возвращает image_url.

    Использует ту же 7-дневную историю что и rate-карточка → курс совпадает с
    тем, что бот пишет в тексте сообщения.
    """
    key = (_conv_amount_key(amount), base.upper(), target.upper(), lang)
    _conv_start = _time.time()
    try:
        # Берём ту же историю что и rate-карточка → курс будет совпадать с текстом.
        prices = await _fx_history(base, target, days=7)
        if prices and len(prices) >= 1:
            current_rate = Decimal(str(prices[-1][1]))
        else:
            # Фоллбэк — живой курс
            base_usd = await _usd_rate_for(base)
            target_usd = await _usd_rate_for(target)
            if not base_usd or not target_usd or target_usd <= 0:
                return None
            current_rate = base_usd / target_usd

        if current_rate <= 0:
            return None

        from app.services.card_service import (
            ConversionCard, render_conversion_card_to_disk,
        )

        quote_amount = amount * current_rate
        # Форматируем тем же helper'ом, что и в тексте — числа гарантированно
        # совпадут с тем, что бот пишет в сообщении.
        base_amount_str = _fmt_price_like_card(amount)
        quote_amount_str = _fmt_price_like_card(quote_amount)

        card = ConversionCard(
            base=base.upper(),
            quote=target.upper(),
            base_amount_str=base_amount_str,
            quote_amount_str=quote_amount_str,
        )

        async with _fx_render_lock:
            try:
                path = render_conversion_card_to_disk(card)
            except Exception as exc:
                _log.exception("Conv card render failed: %s", exc)
                return None

        try:
            png_bytes = path.read_bytes()
        except Exception as exc:
            _log.warning("Conv card read failed: %s", exc)
            return None

        title = f"{display_ticker(base.upper())} → {display_ticker(target.upper())}"
        description = f"{base_amount_str} {display_ticker(base.upper())} = {quote_amount_str} {display_ticker(target.upper())}"

        image_url = await _upload_card_to_web(
            png_bytes, title=title, description=description,
        )
        if not image_url:
            _log.warning("Conv card web upload failed for %s/%s", base, target)
            return None

        _conv_card_url_cache[key] = (image_url, _time.time())
        _log_metric("card_renders.jsonl", {
            "type": "conversion",
            "amount": str(amount),
            "base": base.upper(), "target": target.upper(), "lang": lang,
            "render_ms": int((_time.time() - _conv_start) * 1000),
            "size_bytes": len(png_bytes),
        })
        return image_url
    except Exception as exc:
        _log.exception("Conv card build failed: %s", exc)
        return None


async def _user_lang_and_currency(telegram_id: int) -> tuple[str, str]:
    """Returns (language, base_currency_code) for the inline-query user."""
    from app.i18n import get_user_lang
    from app.db.models import User
    from sqlalchemy import select

    async with SessionLocal() as db:
        lang = await get_user_lang(db, telegram_id)
        row = (await db.execute(
            select(User.base_currency).where(User.telegram_id == telegram_id).limit(1)
        )).scalar_one_or_none()
        ccy = row.value if row else "USD"
    return lang, ccy


async def _user_timezone(telegram_id: int) -> str:
    """Возвращает строку таймзоны из настроек юзера. Дефолт Europe/Kyiv."""
    from app.db.models import User
    from sqlalchemy import select

    async with SessionLocal() as db:
        tz = (await db.execute(
            select(User.timezone).where(User.telegram_id == telegram_id).limit(1)
        )).scalar_one_or_none()
    return tz or "Europe/Kyiv"


async def render_main_menu(
    *,
    bot,
    chat_id: int,
    panel_user_id: int,
    telegram_id: int,
    username: str | None,
    force_new: bool = False,
) -> None:
    """Segment welcome — приветственный текст + меню.

    • В топике: 4 кнопки [Кошелёк/Профиль/Рефералы/Настройки].
    • Вне топика (root): тот же текст, **без кнопок** — юзер пользуется
      ботом через топики, кнопки там бессмысленны.
    """
    from app.i18n import t as _t
    from app.bot.panel import get_current_thread_id
    thread_id = get_current_thread_id()
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, telegram_id, username)
        lang = getattr(user, "language", "ru") or "ru"
        wallets = await ledger.get_active_accounts_by_type(db, user.id, AccountType.TON_WALLET)
    in_topic = bool(thread_id)
    kb = yona_main_menu_keyboard(
        wallets_count=len(wallets), lang=lang, in_topic=in_topic,
    )
    await push_text_panel(
        bot=bot,
        chat_id=chat_id,
        user_id=panel_user_id,
        text=_t("menu.yona.text", lang),
        reply_markup=kb,
        parse_mode="HTML",
        disable_web_preview=True,
        force_new=force_new,
    )


async def _render_referral_panel(
    *, bot, chat_id: int, uid: int, uname: str | None,
) -> None:
    """Экран реферальной программы. Возвращается из menu:refs."""
    from app.services import referral_service
    from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
    from app.services import notification_service as _notif
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, uid, uname)
        code = await referral_service.ensure_referral_code(db, user)
        stats = await referral_service.get_stats(db, user)
        # Единый источник правды с разделом «Настройки → Уведомления → Рефералы».
        ref_notif_on = (await _notif.get_state(db, user.id, "ref_rewards")) != "off"

    bot_username = (await bot.me()).username
    link = f"t.me/{bot_username}?start=ref{code}"
    link_exchange = f"t.me/{bot_username}?start=ref{code}exchange"
    link_p2p = f"t.me/{bot_username}?start=ref{code}p2p"

    notify_label = (
        "Пуш о реф наградах: Да" if ref_notif_on
        else "Пуш о реф наградах: Нет"
    )
    can_withdraw = stats["pending_usd"] >= referral_service.MIN_WITHDRAW_USD

    text = (
        "<b>🧑‍🌾 Реферальная система</b>\n\n"
        "Приглашайте активных пользователей в бот и зарабатывайте криптовалюту.\n\n"
        "<i>Приглашёнными пользователями считаются все новые пользователи, "
        "пришедшие к нам по Вашей ссылке, активировавшие Ваши чеки или "
        "оплатившие Ваши счета.</i>\n\n"
        "Вы получаете следующие вознаграждения за приглашённых пользователей:\n"
        "• 30% от комиссии их Отправки средств.\n"
        "• 20% от комиссии их сделок в P2P Маркете.\n"
        "• 20% от комиссии платежей по их Подпискам.\n"
        "• 15% от комиссии платежей по Счетам.\n"
        "• 15% от комиссии их Обменов.\n\n"
        "Скопируйте одну из ссылок ниже, чтобы пригласить рефералов:\n"
        f"• {link}\n"
        f"• {link_exchange} для перехода в Обмен\n"
        f"• {link_p2p} для перехода в P2P Маркет\n\n"
        "<b>Статистика реферальной программы:</b>\n"
        f"Вы пригласили: {stats['invited']}\n"
        f"Активные пользователи: {stats['active']}\n\n"
        f"Ваш заработок: ${stats['pending_usd']:.2f}\n"
        f"Вывод реферальных наград на <b>основной</b> кошелёк доступен "
        f"от ${referral_service.MIN_WITHDRAW_USD:.0f}"
    )
    if stats["paid_usd"] > 0:
        text += f"\n<i>Всего выплачено: ${stats['paid_usd']:.2f}</i>"

    # Кнопку вывода показываем ТОЛЬКО когда накоплено ≥ минимума. Порог считается
    # по хранимому referral_pending_usd (обновляется лишь при начислении награды),
    # так что на входе никакой доп. нагрузки/пересчёта нет.
    rows = []
    if can_withdraw:
        rows.append([InlineKeyboardButton(
            text="Вывести награду", callback_data="menu:refs_withdraw",
        )])
    rows.append([InlineKeyboardButton(
        text=notify_label, callback_data="menu:refs_toggle",
    )])
    rows.append([InlineKeyboardButton(text="← Назад", callback_data="menu:home")])
    await push_text_panel(
        bot=bot, chat_id=chat_id, user_id=uid,
        text=text,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
        disable_web_preview=True,
    )


async def _open_referral_destination(
    *, bot, uid: int, uname: str | None, dest: str,
) -> None:
    """Открыть раздел из реферальной ссылки в топике основного кошелька.

    `dest` — "exchange" (раздел Обмен) или "p2p" (P2P Маркет, пока в разработке).

    Раздел рендерится в топик основного кошелька юзера; если топика нет
    (Threaded Mode выключен или кошелёк без темы) — в корневой чат. Само
    приветствие /start при этом отправляется в General (см. start()).
    """
    from app.bot.panel import set_current_thread_id
    from app.services import sub_service

    topic_id = 0
    try:
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            wallet = await sub_service.primary_wallet(db, user.id)
            topic_id = int(getattr(wallet, "topic_id", None) or 0) if wallet else 0
    except Exception:
        _log.exception("referral destination: primary wallet lookup failed")

    # Все push_text_panel внутри рендеров пойдут в этот топик.
    set_current_thread_id(topic_id or None)

    if dest == "exchange":
        from app.bot.handlers.swap import render_swap_main
        await render_swap_main(bot=bot, chat_id=uid, uid=uid, uname=uname)
        return

    # p2p — открываем P2P Маркет в топике основного кошелька.
    from app.bot.handlers.p2p import render_p2p_main
    await render_p2p_main(bot=bot, chat_id=uid, uid=uid, uname=uname)


# Диплинки на разделы: /start section_<name> (t.me/SegmnBot?start=section_wallet).
# Алиасы → каноничная секция.
_SECTION_ALIASES: dict[str, str] = {
    "wallet": "wallet", "crypto": "wallet",
    "profile": "profile",
    "p2p": "p2p", "market": "p2p",
    "cheques": "cheques", "checks": "cheques", "cheque": "cheques",
    "invoices": "invoices", "invoice": "invoices", "bills": "invoices",
    "subs": "subs", "subscriptions": "subs", "sub": "subs",
}


async def _open_section(*, bot, uid: int, uname: str | None, section: str) -> None:
    """Открыть раздел бота по диплинку в топике основного кошелька юзера."""
    from app.bot.panel import set_current_thread_id
    from app.services import sub_service

    topic_id = 0
    try:
        async with SessionLocal() as db:
            user = await ledger.ensure_user(db, uid, uname)
            wallet = await sub_service.primary_wallet(db, user.id)
            topic_id = int(getattr(wallet, "topic_id", None) or 0) if wallet else 0
    except Exception:
        _log.exception("open_section: primary wallet lookup failed")
    set_current_thread_id(topic_id or None)

    if section == "wallet":
        await render_crypto_main(
            bot=bot, chat_id=uid, panel_user_id=uid, telegram_id=uid, username=uname)
    elif section == "profile":
        await render_profile(
            bot=bot, chat_id=uid, panel_user_id=uid, telegram_id=uid,
            username=uname, period="week")
    elif section == "p2p":
        from app.bot.handlers.p2p import render_p2p_main
        await render_p2p_main(bot=bot, chat_id=uid, uid=uid, uname=uname)
    elif section == "cheques":
        from app.bot.handlers.cheques import render_cheques_main
        await render_cheques_main(bot=bot, chat_id=uid, uid=uid, uname=uname)
    elif section == "invoices":
        from app.bot.handlers.invoices import render_invoices_main
        await render_invoices_main(bot=bot, chat_id=uid, uid=uid, uname=uname)
    elif section == "subs":
        from app.bot.handlers.subscriptions import render_subs_main
        await render_subs_main(bot=bot, chat_id=uid, uid=uid, uname=uname)


@router.message(CommandStart())
@router.message(Command("start"))
async def start(message: Message) -> None:
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    chat_id = message.chat.id

    # Anti-spam rate limit: 10 /start за 60с → 60с молчания.
    import time as _time
    now = _time.time()
    cd_until = _start_cooldown_until.get(uid, 0.0)
    if now < cd_until:
        return  # silently ignore during cooldown
    ts = _start_timestamps.setdefault(uid, [])
    # Прунинг старых меток за окно.
    cutoff = now - _START_WINDOW
    ts[:] = [t for t in ts if t > cutoff]
    ts.append(now)
    if len(ts) > _START_LIMIT:
        _start_cooldown_until[uid] = now + _START_COOLDOWN
        ts.clear()
        return  # silently ignore — никаких ответов, юзер сам сообразит

    if uid in _start_in_flight:
        return
    _start_in_flight.add(uid)
    try:
        text = (message.text or "").strip()
        # Оплата счёта по deeplink (/start invoice_…): НЕ авто-создаём пустой
        # кошелёк. Платить с 0-баланса нечем, а юзер видит «непонятно откуда»
        # взявшийся кошелёк. Если кошелька нет — флоу оплаты предложит создать.
        _is_invoice_pay = text.startswith("/start invoice_")
        # Был ли юзер в боте ДО этого /start — определяем ДО ensure_user (иначе
        # он уже создан и «новизна» потеряна). Реферала засчитываем только
        # действительно новым юзерам (не тем, кто был зареган раньше).
        _user_is_new = False
        try:
            from app.db.models import User as _UserChk
            async with SessionLocal() as _db_chk:
                _prev_u = (await _db_chk.execute(
                    select(_UserChk).where(_UserChk.telegram_id == uid)
                )).scalar_one_or_none()
            _user_is_new = _prev_u is None
        except Exception:
            _user_is_new = False
        # First-time visitors get a wallet auto-created so the menu is never empty.
        # Передаём language_code из TG — для новых юзеров язык подтянется
        # из их клиента (ru/en/uk), для старых ничего не меняется.
        try:
            async with SessionLocal() as db:
                user = await ledger.ensure_user(
                    db, uid, message.from_user.username,
                    language_code=getattr(message.from_user, "language_code", None),
                )
                if not _is_invoice_pay:
                    await _ensure_first_wallet(
                        db, user.id, bot=message.bot, telegram_id=uid,
                        lang=getattr(user, "language", None),
                    )
        except Exception:
            pass

        # Deeplink активации чека: /start cheque_<slug>
        if text.startswith("/start "):
            payload = text[len("/start "):].strip()
            if payload.startswith("cheque_"):
                slug = payload[len("cheque_"):]
                # Attribution: opening a cheque link makes you the creator's
                # referral (if you don't already have one). Done on tap, BEFORE
                # activation, so it counts even if the cheque is depleted/gated —
                # and so a require_referral cheque lets the fresh referral claim.
                try:
                    from app.services import cheque_service as _chq
                    from app.services import referral_service as _refsvc
                    from app.db.models import User as _User
                    async with SessionLocal() as _db_cr:
                        _act = await ledger.ensure_user(_db_cr, uid, message.from_user.username)
                        # Только новый юзер: активация чека уже зареганным раньше
                        # НЕ должна засчитывать реферала создателю.
                        if _user_is_new and not _act.referred_by_user_id:
                            _ch = await _chq.get_cheque_by_slug(_db_cr, slug)
                            if _ch is not None and _ch.creator_user_id != _act.id:
                                _creator = (await _db_cr.execute(
                                    select(_User).where(_User.id == _ch.creator_user_id)
                                )).scalar_one_or_none()
                                if _creator is not None:
                                    _code = await _refsvc.ensure_referral_code(_db_cr, _creator)
                                    await _refsvc.accept_referral(_db_cr, _act, _code)
                except Exception:
                    _log.exception("cheque referral attribution failed")
                from app.bot.handlers.cheques import handle_deeplink_activation
                try:
                    await handle_deeplink_activation(
                        bot=message.bot, message=message, slug=slug,
                    )
                except Exception:
                    _log.exception("cheque deeplink activation failed")
                return
            if payload.startswith("invoice_"):
                slug = payload[len("invoice_"):]
                from app.bot.handlers.invoices import handle_pay_deeplink
                try:
                    await handle_pay_deeplink(
                        bot=message.bot, message=message, slug=slug,
                    )
                except Exception:
                    _log.exception("invoice pay deeplink failed")
                return
            # P2P профиль другого юзера: /start p2pu_<p2p_id> (публичный
            # переносимый id профиля, НЕ внутренний user_id).
            if payload.startswith("p2pu_") and payload[5:].isdigit():
                from app.bot.handlers.p2p import render_user_profile
                from app.bot.handlers.cheques import _primary_topic_id
                from app.bot.panel import set_current_thread_id
                from app.services import p2p_service as _p2psvc
                # Разрешаем p2p_id → user_id владельца профиля.
                async with SessionLocal() as _db_p:
                    _up = await ledger.ensure_user(_db_p, uid, message.from_user.username)
                    _prof = await _p2psvc.get_profile_by_id(_db_p, int(payload[5:]))
                _target_user_id = _prof.user_id if _prof else None
                # Профиль шлём отдельным новым сообщением: в топик, откуда
                # пришёл /start; если это General/извне — в топик основного
                # кошелька (чтобы не падало в общий чат).
                _thread = message.message_thread_id
                if not _thread:
                    try:
                        _thread = await _primary_topic_id(_up.id)
                    except Exception:
                        _thread = None
                set_current_thread_id(_thread)
                if _target_user_id is not None:
                    try:
                        await render_user_profile(
                            bot=message.bot, chat_id=chat_id, uid=uid,
                            uname=message.from_user.username, target_id=_target_user_id,
                            force_new=True,
                        )
                    except Exception:
                        _log.exception("p2p user deeplink failed")
                return
            # Подписка: /start sub<channel_id> → выбор тарифа.
            if payload.startswith("sub") and payload[3:].isdigit():
                from app.bot.handlers.subscriptions import handle_sub_deeplink
                try:
                    await handle_sub_deeplink(
                        bot=message.bot, message=message, channel_id=int(payload[3:]),
                    )
                except Exception:
                    _log.exception("subscription deeplink failed")
                return
            # Диплинк на раздел бота: /start section_<name> (или голое имя-алиас).
            _sec_key = payload[len("section_"):] if payload.startswith("section_") else payload
            _sec = _SECTION_ALIASES.get(_sec_key.lower())
            if _sec is not None:
                try:
                    await _open_section(bot=message.bot, uid=uid, uname=message.from_user.username, section=_sec)
                except Exception:
                    _log.exception("section deeplink failed: %s", _sec)
                return
            # Referral deeplink: /start ref<code>[exchange|p2p].
            # Привязываем только НОВЫХ юзеров (у кого referred_by ещё пуст), а
            # затем, если в ссылке указан раздел, открываем его в топике
            # основного кошелька (для новых юзеров топик уже создан выше в
            # _ensure_first_wallet).
            from app.services import referral_service
            parsed_ref = referral_service.parse_referral_payload(payload)
            if parsed_ref is not None:
                code, dest = parsed_ref
                try:
                    async with SessionLocal() as _db_ref:
                        _u = await ledger.ensure_user(
                            _db_ref, uid, message.from_user.username,
                            language_code=getattr(message.from_user, "language_code", None),
                        )
                        # Реф-ссылку засчитываем только НОВОМУ юзеру (не тому,
                        # кто уже был зареган в боте раньше).
                        if _user_is_new:
                            await referral_service.accept_referral(_db_ref, _u, code)
                except Exception:
                    _log.exception("referral deeplink failed")
                if dest:
                    # Переход по ссылке в конкретный раздел (Обмен/P2P): НЕ шлём
                    # стартовое приветствие вне топиков — открываем только сам
                    # раздел в топике основного кошелька, чтобы не засорять General.
                    await _open_referral_destination(
                        bot=message.bot, uid=uid,
                        uname=message.from_user.username, dest=dest,
                    )
                    return
                # Без раздела — падаем в обычный welcome-flow.
        # И в топике, и в корне на /start показываем Segment welcome.
        # render_main_menu сам решает: в топике → 4 кнопки [Кошелёк/Профиль/
        # Рефералы/Настройки], в корне → без кнопок.
        await render_main_menu(
            bot=message.bot,
            chat_id=chat_id,
            panel_user_id=uid,
            telegram_id=uid,
            username=message.from_user.username,
            force_new=True,
        )
    finally:
        _start_in_flight.discard(uid)


async def _topic_only_guard(message: Message) -> bool:
    """
    Возвращает True если команда должна обрабатываться (мы внутри топика).
    В корневом чате — silent skip (юзер пользуется ботом через топики).
    """
    from app.bot.panel import get_current_thread_id
    return bool(get_current_thread_id())


@router.message(Command("wallet"))
async def cmd_wallet(message: Message) -> None:
    if not message.from_user or not message.bot or not await _topic_only_guard(message):
        return
    from app.bot.handlers.profile import render_crypto_main
    await render_crypto_main(
        bot=message.bot, chat_id=message.chat.id,
        panel_user_id=message.from_user.id,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        with_back_to_menu=True,
        force_new=True,
    )


@router.message(Command("checks"))
async def cmd_checks(message: Message) -> None:
    if not message.from_user or not message.bot or not await _topic_only_guard(message):
        return
    from app.bot.handlers.cheques import render_cheques_main
    await render_cheques_main(
        bot=message.bot, chat_id=message.chat.id,
        uid=message.from_user.id,
        uname=message.from_user.username,
        force_new=True,
    )


@router.message(Command("settings"))
async def cmd_settings(message: Message) -> None:
    if not message.from_user or not message.bot or not await _topic_only_guard(message):
        return
    from app.bot.handlers.settings import render_settings_menu
    await render_settings_menu(
        bot=message.bot, chat_id=message.chat.id,
        telegram_id=message.from_user.id,
        username=message.from_user.username,
        force_new=True,
    )


@router.message(Command("wsettings"))
async def cmd_wsettings(message: Message) -> None:
    if not message.from_user or not message.bot or not await _topic_only_guard(message):
        return
    from app.bot.handlers.profile import render_wallet_settings_screen
    await render_wallet_settings_screen(
        bot=message.bot, chat_id=message.chat.id,
        uid=message.from_user.id,
        uname=message.from_user.username,
        force_new=True,
    )


@router.message(Command("invoices"))
async def cmd_invoices(message: Message) -> None:
    if not message.from_user or not message.bot or not await _topic_only_guard(message):
        return
    from app.bot.handlers.invoices import render_invoices_main
    await render_invoices_main(
        bot=message.bot, chat_id=message.chat.id,
        uid=message.from_user.id, uname=message.from_user.username,
    )


@router.message(Command("subs"))
async def cmd_subs(message: Message) -> None:
    if not message.from_user or not message.bot or not await _topic_only_guard(message):
        return
    from app.bot.handlers.subscriptions import render_subs_main
    await render_subs_main(
        bot=message.bot, chat_id=message.chat.id,
        uid=message.from_user.id, uname=message.from_user.username,
    )


PRIVACY_POLICY_URL = "https://t.me/SegmentPrivacy/3"


@router.message(Command("privacy"))
async def cmd_privacy(message: Message) -> None:
    """Шлёт ссылку на пост с политикой конфиденциальности. Работает везде
    (в топике и в корне) — это просто информационная ссылка."""
    if not message.from_user or not message.bot:
        return
    from app.i18n import get_user_lang as _gl, t as _t
    try:
        async with SessionLocal() as _db:
            _lang = await _gl(_db, message.from_user.id)
    except Exception:
        _lang = "ru"
    await message.answer(
        _t("privacy.cmd", _lang).format(url=PRIVACY_POLICY_URL),
        parse_mode="HTML",
    )


@router.message(Command("p2p"))
async def cmd_p2p(message: Message) -> None:
    """/p2p — открыть раздел P2P Маркета (в текущем топике/чате)."""
    if not message.from_user or not message.bot:
        return
    from app.bot.handlers.p2p import render_p2p_main
    try:
        await render_p2p_main(
            bot=message.bot, chat_id=message.chat.id,
            uid=message.from_user.id, uname=message.from_user.username,
        )
    except Exception:
        _log.exception("/p2p command failed")


@router.message(Command("test"))
async def test_command(message: Message) -> None:
    """Legacy /start behaviour — full analytics dashboard."""
    if not message.from_user or not message.bot:
        return
    uid = message.from_user.id
    chat_id = message.chat.id

    if uid in _start_in_flight:
        return
    _start_in_flight.add(uid)
    try:
        from app.i18n import t as _t, get_user_lang as _get_lang
        try:
            async with SessionLocal() as _db:
                _lang = await _get_lang(_db, uid)
        except Exception:
            _lang = "ru"
        try:
            await push_text_panel(
                bot=message.bot,
                chat_id=chat_id,
                user_id=uid,
                text=_t("loading", _lang),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[]),
                parse_mode=None,
            )
        except Exception:
            pass

        await render_profile(
            bot=message.bot,
            chat_id=chat_id,
            panel_user_id=uid,
            telegram_id=uid,
            username=message.from_user.username,
            period="week",
        )
    finally:
        _start_in_flight.discard(uid)


@router.callback_query(F.data.startswith("menu:"))
async def menu_action(callback: CallbackQuery) -> None:
    if not callback.data or not callback.from_user or not callback.message or not callback.bot:
        return
    action = callback.data.split(":", 1)[1]
    await callback.answer()
    bot = callback.bot
    chat_id = callback.message.chat.id
    uid = callback.from_user.id
    uname = callback.from_user.username

    if action == "home":
        await render_main_menu(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
    elif action == "profile":
        await _render_profile_view(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
            mode="balance", period="7d",
        )
    elif action == "wallet":
        # Открыть меню крипто-кошелька из welcome (топик). Внутри будет
        # кнопка «← Назад» которая возвращает обратно в welcome.
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
            with_back_to_menu=True,
        )
    elif action == "wallets":
        await render_crypto_main(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
    elif action == "checks":
        from app.bot.handlers.cheques import render_cheques_main
        await render_cheques_main(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
        )
        return
    elif action == "root":
        await render_main_menu(
            bot=bot, chat_id=chat_id, panel_user_id=uid,
            telegram_id=uid, username=uname,
        )
        return
    elif action == "refs":
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass
        await _render_referral_panel(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
        )
        return
    elif action == "refs_withdraw":
        from app.services import referral_service
        from app.services.keyed_lock import keyed_lock
        # Serialize per-user: without this, a double-tap runs two withdraws
        # concurrently, both read the same non-zero pending (it's only zeroed
        # AFTER the on-chain send) and pay it out twice.
        async with keyed_lock(f"refwd:{uid}"):
            async with SessionLocal() as _db:
                user = await ledger.ensure_user(_db, uid, uname)
                ok, msg = await referral_service.withdraw(_db, user, bot=bot)
        try:
            await callback.answer(msg, show_alert=True)
        except TelegramBadRequest:
            pass
        # Перерисовываем панель чтобы балансы обновились.
        await _render_referral_panel(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
        )
        return
    elif action == "refs_toggle":
        from app.services import notification_service as _notif
        async with SessionLocal() as _db:
            user = await ledger.ensure_user(_db, uid, uname)
            cur = await _notif.get_state(_db, user.id, "ref_rewards")
            new_state = "off" if cur != "off" else "on"
            await _notif.set_state(_db, user.id, "ref_rewards", new_state)
            # Держим legacy-флаг referral_notify в синхроне (на случай чтения).
            user.referral_notify = (new_state != "off")
            await _db.commit()
        new_val = (new_state != "off")
        try:
            await callback.answer(
                "🔔 Пуш о наградах включён" if new_val else "🔕 Пуш о наградах выключен",
            )
        except TelegramBadRequest:
            pass
        await _render_referral_panel(
            bot=bot, chat_id=chat_id, uid=uid, uname=uname,
        )
        return
    elif action == "invoices":
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass
        from app.bot.handlers.invoices import render_invoices_main
        await render_invoices_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    elif action == "subs":
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass
        from app.bot.handlers.subscriptions import render_subs_main
        await render_subs_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    elif action == "p2p":
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass
        from app.bot.handlers.p2p import render_p2p_main
        await render_p2p_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    elif action == "tasks":
        # Раздел открывается только когда есть хотя бы одно активное задание.
        from app.services import task_service
        if not task_service.active_tasks():
            try:
                await callback.answer("Пока нет активных заданий.", show_alert=True)
            except TelegramBadRequest:
                pass
            return
        try:
            await callback.answer()
        except TelegramBadRequest:
            pass
        from app.bot.handlers.tasks import render_tasks_main
        await render_tasks_main(bot=bot, chat_id=chat_id, uid=uid, uname=uname)
        return
    elif action == "history":
        filters = HistoryFilters()
        _user_history_filters[uid] = filters
        await render_history(
            bot=bot,
            chat_id=chat_id,
            panel_user_id=uid,
            telegram_id=uid,
            username=uname,
            filters=filters,
            back_to="menu:home",
            lock_source=False,
        )
    elif action == "settings":
        from app.bot.handlers.settings import render_settings_menu
        await render_settings_menu(
            bot=bot, chat_id=chat_id, telegram_id=uid, username=uname,
        )


@router.message(Command("add"))
@router.message(F.text.regexp(r"^[+-]"))
async def add_transaction(message: Message) -> None:
    if not message.from_user or not message.text or not message.bot:
        return
    from app.i18n import t as _t
    async with SessionLocal() as db:
        user = await ledger.ensure_user(db, message.from_user.id, message.from_user.username)
        lang = getattr(user, "language", "ru") or "ru"
        source_text = message.text.replace("/add", "", 1).strip()
        try:
            tx = await ledger.add_manual_transaction(db, user.id, source_text)
        except ValueError as exc:
            await push_text_panel(
                bot=message.bot,
                chat_id=message.chat.id,
                user_id=message.from_user.id,
                text=_t("tx.invalid_input", lang, err=str(exc)),
                reply_markup=back_home_keyboard(lang),
                parse_mode=None,
            )
            return
        await push_text_panel(
            bot=message.bot,
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            text=_t(
                "tx.saved", lang,
                tx_type=tx.tx_type.value,
                amount=tx.amount,
                currency=tx.currency.value,
                category=tx.category,
                desc=tx.description,
            ),
            reply_markup=back_home_keyboard(lang),
            parse_mode=None,
        )


# Follow-up для inline-конвертера: если chart не успел сгенериться к
# 1.2с timeout (inline answer ушёл без link_preview), bg_task продолжает
# работать. Когда юзер выбирает результат, chosen_inline_result хендлер
# дожидается task'а и подменяет сообщение, добавляя картинку как
# link_preview. Запись из словаря удаляется через ~5 мин чтобы не течь.
_conv_followup: dict[str, dict] = {}
_CONV_FOLLOWUP_TTL = 300.0


def _register_conv_followup(
    result_id: str, *, text: str, keyboard, bg_task=None, chart_url: str | None = None,
) -> None:
    _conv_followup[result_id] = {
        "bg_task": bg_task, "text": text, "keyboard": keyboard,
        "chart_url": chart_url, "ts": _time.time(),
    }
    # Прунинг старых записей при каждой регистрации.
    cutoff = _time.time() - _CONV_FOLLOWUP_TTL
    stale = [k for k, v in _conv_followup.items() if v.get("ts", 0) < cutoff]
    for k in stale:
        _conv_followup.pop(k, None)


@router.callback_query(F.data.startswith("pshare:"))
async def pshare_refresh(callback: CallbackQuery, bot: Bot) -> None:
    """Кнопка «Обновить» под инлайн-шарой профиля. uid зашит в callback_data,
    поэтому работает и после перезагрузок бота (без in-memory состояния).
    Пере-собирает профиль владельца и редактирует инлайн-сообщение."""
    from app.i18n import t
    # callback_data: pshare:{uid}[:{mode}:{period}] — mode/period опциональны.
    _p = (callback.data or "").split(":")
    try:
        owner_uid = int(_p[1])
    except (ValueError, IndexError):
        try:
            await callback.answer()
        except Exception:
            pass
        return
    mode = _p[2] if len(_p) > 2 and _p[2] in ("balance", "pnl", "structure") else "balance"
    period = _p[3] if len(_p) > 3 and _p[3] in ("1d", "7d", "30d") else "7d"
    try:
        body, image_url = await _profile_view_text_and_url(
            uid=owner_uid, uname=None, mode=mode, period=period, bot=bot,
        )
    except Exception:
        try:
            await callback.answer()
        except Exception:
            pass
        return
    lp = (LinkPreviewOptions(url=image_url, prefer_large_media=True, show_above_text=True)
          if image_url else LinkPreviewOptions(is_disabled=True))
    _clk_lang = getattr(callback.from_user, "language_code", None) or "ru"
    _clk_lang = _clk_lang if _clk_lang in ("ru", "en", "uk") else "ru"
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=t.lang(_clk_lang).INLINE_REFRESH_PROFILE,
                             callback_data=f"pshare:{owner_uid}:{mode}:{period}"),
    ]])
    try:
        if callback.inline_message_id:
            await bot.edit_message_text(
                text=body, inline_message_id=callback.inline_message_id,
                parse_mode="HTML", link_preview_options=lp, reply_markup=kb)
        elif callback.message:
            await bot.edit_message_text(
                text=body, chat_id=callback.message.chat.id, message_id=callback.message.message_id,
                parse_mode="HTML", link_preview_options=lp, reply_markup=kb)
    except TelegramBadRequest:
        pass
    try:
        await callback.answer(t.lang(_clk_lang).INLINE_REFRESHED)
    except Exception:
        pass


@router.chosen_inline_result(
    F.result_id.startswith("conv_") | F.result_id.startswith("pshare_"))
async def conv_chosen_inline(chosen: ChosenInlineResult, bot: Bot) -> None:
    """
    Юзер выбрал результат конвертера. Если для этого result_id был
    зарегистрирован follow-up (chart не успел к inline-ответу), дожидаемся
    bg_task'а до 8с и подменяем сообщение, добавляя link_preview с
    готовой картинкой.
    """
    info = _conv_followup.pop(chosen.result_id, None)
    if not info or not chosen.inline_message_id:
        return
    bg = info.get("bg_task")
    text = info.get("text") or ""
    keyboard = info.get("keyboard")
    chart_url = info.get("chart_url")
    # Если график ещё не готов — дожидаемся bg_task (до 8с).
    if bg is not None:
        try:
            chart_url = (await asyncio.wait_for(bg, timeout=8.0)) or chart_url
        except (asyncio.TimeoutError, Exception):
            pass
    # Один edit при выборе результата: прикрепляем график (если есть) И
    # применяем кастом-эмодзи (первичный inline-результат их вырезает —
    # premiumize-middleware обернёт их в этом edit). Делаем всегда.
    lp = (LinkPreviewOptions(url=chart_url, prefer_large_media=True, show_above_text=True)
          if chart_url else LinkPreviewOptions(is_disabled=True))
    try:
        await bot.edit_message_text(
            inline_message_id=chosen.inline_message_id,
            text=text, parse_mode="HTML",
            link_preview_options=lp, reply_markup=keyboard,
        )
    except Exception as exc:
        import logging as _lg
        _lg.getLogger(__name__).warning("conv followup edit failed: %r", exc)


@router.inline_query()
async def inline_query_handler(inline_query: InlineQuery) -> None:
    """
    Telegram даёт ~3с на answerInlineQuery. Если опаздываем — у юзера
    висит пустой dropdown. Поэтому ВЕСЬ handler обёрнут в try/finally:
    при любом исходе шлём что есть (или пустой результат) до того как
    Telegram закроет окно. Плюс time-budget watchdog: чарт-генерация
    режется до 1.2с, всё остальное должно укладываться.
    """
    if not inline_query.from_user:
        return
    from app.i18n import t as _t
    import logging as _lg
    _ilog = _lg.getLogger(__name__)

    raw = (inline_query.query or "").strip()
    uid = inline_query.from_user.id
    uname = inline_query.from_user.username

    # Per-user rate limit: не более 10 инлайн-запросов в минуту.
    # (Прямой answer, а не _safe_answer — он определён ниже по коду.)
    if not _rate_limit_check(uid, _rl_inline_log, _RL_MAX_INLINE_PER_MIN):
        try:
            await inline_query.answer([], cache_time=1, is_personal=True)
        except Exception:
            pass
        return

    # Time-budget watchdog. Telegram window ~3с, мы режем себе 2.5с
    # на полезную работу — остаток на network round-trip до Telegram.
    _t0 = _time.time()
    _BUDGET = 2.5

    def _over_budget() -> bool:
        return (_time.time() - _t0) > _BUDGET

    _answered = False

    def _premiumize_result(r):
        """Кастом-эмодзи в инлайн-сообщениях: оборачиваем известные эмодзи в
        тексте/подписи результата (только HTML). Никогда не роняет answer."""
        try:
            from app.bot.emoji import premiumize
            imc = getattr(r, "input_message_content", None)
            if imc is not None and getattr(imc, "parse_mode", None) == "HTML" and getattr(imc, "message_text", None):
                new_text = premiumize(imc.message_text)
                if new_text != imc.message_text:
                    r = r.model_copy(update={
                        "input_message_content": imc.model_copy(update={"message_text": new_text})})
            elif getattr(r, "caption", None) and getattr(r, "parse_mode", None) == "HTML":
                new_cap = premiumize(r.caption)
                if new_cap != r.caption:
                    r = r.model_copy(update={"caption": new_cap})
        except Exception:
            pass
        return r

    async def _safe_answer(results: list, *, cache_time: int = 1) -> None:
        nonlocal _answered
        if _answered:
            return
        try:
            results = [_premiumize_result(r) for r in results]
            await inline_query.answer(
                results, cache_time=cache_time, is_personal=True,
            )
            _answered = True
        except Exception as exc:
            _ilog.warning("inline.answer failed: %r", exc)

    try:
        lang, default_ccy = await _user_lang_and_currency(uid)

        # Empty query: профиль-карточка с картинкой (через link_preview).
        if not raw:
            body, image_url = await _profile_view_text_and_url(
                uid=uid, uname=uname, mode="balance", period="7d",
                bot=inline_query.bot,
            )
            if image_url:
                content = InputTextMessageContent(
                    message_text=body, parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(
                        url=image_url, prefer_large_media=True, show_above_text=True,
                    ),
                )
            else:
                content = InputTextMessageContent(
                    message_text=body, parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            # Иконка профиля для thumbnail вместо большой карточки баланса.
            from app.bot.cards import get_inline_icon_url
            thumb = await get_inline_icon_url("profile")
            # Кнопка «Обновить» — чтобы (а) сообщение стало редактируемым и
            # кастом-эмодзи применились, (б) юзер мог обновить данные профиля.
            # uid зашит в callback_data → работает и после перезагрузок бота.
            _refresh_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=_t.lang(lang).INLINE_REFRESH_PROFILE, callback_data=f"pshare:{uid}"),
            ]])
            result_kwargs = dict(
                id=f"pshare_{uid}_{uuid.uuid4().hex}"[:60],
                title=_t("inline.share_profile", lang),
                description=_t("inline.share_profile_desc", lang),
                input_message_content=content,
                reply_markup=_refresh_kb,
            )
            if thumb:
                result_kwargs["thumb_url"] = thumb
            result = InlineQueryResultArticle(**result_kwargs)
            # Follow-up: при выборе один раз пере-редактируем сообщение, чтобы
            # применились кастом-эмодзи (в первичном inline-результате их режет TG).
            _register_conv_followup(
                result_kwargs["id"], text=body, keyboard=_refresh_kb, chart_url=image_url,
            )
            empty_results = [result]
            # Плюс предложение выставить открытый счёт (без валют/сумм).
            try:
                from app.bot.handlers.invoices import build_invoice_inline_open_result
                open_inv = await build_invoice_inline_open_result(bot=inline_query.bot)
                if open_inv is not None:
                    empty_results.append(open_inv)
            except Exception:
                pass
            await _safe_answer(empty_results, cache_time=1)
            return

        # Share existing cheque: `share <slug>` (запускается кнопкой
        # «Поделиться чеком» на странице чека).
        if raw.startswith("share "):
            slug = raw[len("share "):].strip()
            if slug:
                from app.bot.handlers.cheques import build_share_existing_cheque_result
                share_result = await build_share_existing_cheque_result(
                    slug, bot=inline_query.bot,
                )
                if share_result is not None:
                    await _safe_answer([share_result], cache_time=1,)
                    return

        if raw.startswith("invshare ") or raw.startswith("invresult "):
            is_result = raw.startswith("invresult ")
            slug = raw.split(" ", 1)[1].strip()
            if slug:
                from app.bot.handlers.invoices import build_invoice_inline_result
                inv_result = await build_invoice_inline_result(
                    slug, bot=inline_query.bot, result_mode=is_result,
                )
                if inv_result is not None:
                    await _safe_answer([inv_result], cache_time=1,)
                    return

        # Profile share: `balance 7d`, `pnl 1d`, `structure 30d`.
        _PROFILE_MODES = {"balance", "pnl", "structure"}
        _PROFILE_PERIODS = {"1d", "7d", "30d"}
        parts = raw.lower().split()
        if (
            len(parts) == 2
            and parts[0] in _PROFILE_MODES
            and parts[1] in _PROFILE_PERIODS
        ):
            mode, period = parts[0], parts[1]
            body, image_url = await _profile_view_text_and_url(
                uid=uid, uname=uname, mode=mode, period=period,
                bot=inline_query.bot,
            )
            title_key = {
                "balance": "profile.mode.balance",
                "pnl": "profile.mode.pnl",
                "structure": "profile.mode.structure",
            }[mode]
            title = f"{_t(title_key, lang)} · {period[:-1]}д"
            if image_url:
                content = InputTextMessageContent(
                    message_text=body, parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(
                        url=image_url, prefer_large_media=True, show_above_text=True,
                    ),
                )
            else:
                content = InputTextMessageContent(
                    message_text=body, parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            # Кнопка «Обновить профиль» — делает сообщение редактируемым (иначе
            # Telegram режет кастом-эмодзи из первичного inline-результата) и даёт
            # обновить данные. mode/period зашиты → работает после перезагрузок.
            _share_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text=_t.lang(lang).INLINE_REFRESH_PROFILE,
                    callback_data=f"pshare:{uid}:{mode}:{period}"),
            ]])
            _share_id = f"pshare_{uid}_{uuid.uuid4().hex}"[:60]
            result = InlineQueryResultArticle(
                id=_share_id,
                title=title,
                description=_t("profile.share", lang),
                input_message_content=content,
                reply_markup=_share_kb,
                thumb_url=image_url or None,
            )
            # Follow-up: при выборе один раз пере-редактируем → применяются кастомы.
            _register_conv_followup(
                _share_id, text=body, keyboard=_share_kb, chart_url=image_url,
            )
            await _safe_answer([result], cache_time=1)
            return

        # Опциональный хвостовой токен срока графика: <N>d (1..365 дней),
        # напр. "gram usd 30d". Срезаем его ДО парсинга валют.
        period = _DEFAULT_TIMEFRAME
        raw_conv = raw
        _toks = raw.strip().split()
        if len(_toks) >= 2:
            _last = _toks[-1].lower()
            if _last.endswith("d") and _last[:-1].isdigit():
                _d = int(_last[:-1])
                if 1 <= _d <= 365:
                    period = _d
                    raw_conv = " ".join(_toks[:-1])

        parsed = _parse_inline_query(raw_conv)
        if not parsed:
            # Конвертер не разобрал — но запрос может быть валидным чеком
            # (например '10 USDT @rst1k'), отдадим только cheque-результат.
            try:
                from app.bot.handlers.cheques import build_cheque_inline_result
                cheque_only = await build_cheque_inline_result(raw, uid=uid)
            except Exception:
                cheque_only = None
            invoice_only = None
            try:
                from app.bot.handlers.invoices import build_invoice_inline_create_result
                invoice_only = await build_invoice_inline_create_result(raw, bot=inline_query.bot)
            except Exception:
                invoice_only = None
            res = [r for r in (cheque_only, invoice_only) if r is not None]
            await _safe_answer(res, cache_time=1)
            return
        amount, base, target = parsed

        _log_metric("inline_queries.jsonl", {
            "uid": uid,
            "raw": raw[:200],
            "amount": str(amount), "base": base, "target": target,
            "is_conversion": amount != Decimal("1"),
        })

        effective_target_pre = target or default_ccy

        # Берём историю один раз — текст и карточка должны строиться из одинаковых
        # данных, чтобы числа гарантированно совпадали.
        try:
            shared_prices = await _fx_history(base, effective_target_pre, days=period)
        except Exception:
            shared_prices = []

        text = await _build_conversion_text(
            amount, base, target,
            default_target=default_ccy, lang=lang, period_days=period,
            prefetched_history=shared_prices or None,
        )
        if not text:
            return

        # Превью инлайн-результата сразу показывает курс/результат (первая
        # строка готового сообщения без HTML) — видно ещё до отправки.
        import re as _re_prev
        preview_desc = (
            _re_prev.sub(r"<[^>]+>", "", text).strip().splitlines() or [""]
        )[0][:80] or _t("inline.conversion_desc", lang)

        keyboard = _fx_refresh_keyboard(amount, base, target, lang=lang, period=period)
        effective_target = target or default_ccy
        title = f"{_fmt_main(amount)} {display_ticker(base)} → {display_ticker(effective_target)}"

        # Выбираем тип карточки: для amount=1 — rate-карточка с графиком,
        # для остальных — conversion-карточка с конкретными суммами.
        is_conversion = amount != Decimal("1")

        chart_url: str | None
        bg_task: asyncio.Task | None = None
        if is_conversion:
            chart_url = _cached_conv_preview_url(amount, base, effective_target, lang)
            if chart_url is None and not _over_budget():
                bg_task = asyncio.create_task(_build_and_cache_conv_card(
                    inline_query.bot, amount, base, effective_target, lang,
                ))
                try:
                    # Telegram inline window — 3с, режем timeout до 1.2с чтобы
                    # успеть ответить даже если chart-gen не успел. Если уже
                    # потратили budget на rate-fetch — chart вообще скипаем.
                    chart_url = await asyncio.wait_for(
                        asyncio.shield(bg_task), timeout=1.2,
                    )
                except asyncio.TimeoutError:
                    chart_url = None
        else:
            tz_name = await _user_timezone(uid)
            chart_url = _cached_fx_preview_url(
                base, effective_target, lang, period, tz_name,
            )
            if chart_url is None and not _over_budget():
                bg_task = asyncio.create_task(_build_and_cache_fx_chart(
                    inline_query.bot, base, effective_target, lang, period, tz_name,
                    prefetched_prices=shared_prices or None,
                ))
                try:
                    # Telegram inline window — 3с, режем timeout до 1.2с чтобы
                    # успеть ответить даже если chart-gen не успел.
                    chart_url = await asyncio.wait_for(
                        asyncio.shield(bg_task), timeout=1.2,
                    )
                except asyncio.TimeoutError:
                    chart_url = None

        # Превью-thumbnail в plate — иконка конвертера (single для всех
        # курсов), большая картинка-карточка показывается уже в самом
        # сообщении через link_preview.
        from app.bot.cards import get_inline_icon_url
        convert_thumb = await get_inline_icon_url("convert")

        # Result ID с префиксом `conv_` — чтобы chosen_inline_result handler
        # знал что это конвертер (а не cheque/share) и при необходимости
        # дождался фоновую chart-генерацию и подменил превью.
        conv_id = f"conv_{uuid.uuid4().hex}"

        if chart_url:
            # URL не в тексте — Telegram возьмёт его из link_preview_options.url.
            result = InlineQueryResultArticle(
                id=conv_id,
                title=title,
                description=preview_desc,
                input_message_content=InputTextMessageContent(
                    message_text=text,
                    parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(
                        url=chart_url,
                        prefer_large_media=True,
                        show_above_text=True,
                    ),
                ),
                reply_markup=keyboard,
                thumb_url=convert_thumb,
            )
        else:
            # Чарт не успел к 1.2с timeout'у — отдаём без превью, но
            # bg_task продолжает крутиться (asyncio.shield). Регистрируем
            # follow-up: когда юзер выберет результат, дождёмся task'а
            # и подменим сообщение, добавив link_preview с готовой картинкой.
            result = InlineQueryResultArticle(
                id=conv_id,
                title=title,
                description=preview_desc,
                input_message_content=InputTextMessageContent(
                    message_text=text,
                    parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                ),
                reply_markup=keyboard,
                thumb_url=convert_thumb,
            )
        # Всегда регистрируем follow-up: при выборе результата один раз
        # пере-редактируем сообщение — это (а) прикрепляет график, если он не
        # успел к inline-ответу, и (б) применяет кастом-эмодзи, которые Telegram
        # ВЫРЕЗАЕТ из первичного inline-результата (работают только после edit).
        _register_conv_followup(
            conv_id, text=text, keyboard=keyboard,
            bg_task=(bg_task if (bg_task is not None and not bg_task.done()) else None),
            chart_url=chart_url,
        )

        # Дополнительно — если запрос разбирается как чек, ставим его первой
        # опцией. Тогда юзер в plate видит и «Отправить N CCY» (чек), и
        # «N base→target» (конвертер). Cheque-варианта для фиатных таргетов
        # без поддержки тоже не будет (build_cheque_inline_result вернёт None).
        cheque_result = None
        try:
            from app.bot.handlers.cheques import build_cheque_inline_result
            cheque_result = await build_cheque_inline_result(raw, uid=uid)
        except Exception:
            cheque_result = None

        invoice_result = None
        try:
            from app.bot.handlers.invoices import build_invoice_inline_create_result
            invoice_result = await build_invoice_inline_create_result(raw, bot=inline_query.bot)
        except Exception:
            invoice_result = None

        results = []
        if cheque_result is not None:
            results.append(cheque_result)
        if invoice_result is not None:
            results.append(invoice_result)
        results.append(result)
        await _safe_answer(results, cache_time=1)


    except Exception as _inline_exc:
        _ilog.warning("inline handler crash: %r", _inline_exc)
    finally:
        if not _answered:
            try:
                await inline_query.answer([], cache_time=1, is_personal=True)
            except Exception:
                pass
async def _edit_inline_message(
    bot,
    callback: CallbackQuery,
    text: str,
    keyboard: InlineKeyboardMarkup,
    link_preview: LinkPreviewOptions,
) -> bool:
    """Безопасный edit, не падает на 'message is not modified' и пр. ошибках."""
    try:
        if callback.inline_message_id:
            await bot.edit_message_text(
                text=text,
                inline_message_id=callback.inline_message_id,
                parse_mode="HTML",
                reply_markup=keyboard,
                link_preview_options=link_preview,
            )
        elif callback.message:
            await bot.edit_message_text(
                text=text,
                chat_id=callback.message.chat.id,
                message_id=callback.message.message_id,
                parse_mode="HTML",
                reply_markup=keyboard,
                link_preview_options=link_preview,
            )
        return True
    except TelegramBadRequest:
        return False
    except Exception:
        return False


async def _background_chart_refresh(
    bot,
    callback: CallbackQuery,
    amount: Decimal,
    base: str,
    target: str,
    lang: str,
    text: str,
    keyboard: InlineKeyboardMarkup,
    old_url: str | None,
    period: int = _DEFAULT_TIMEFRAME,
    tz_name: str = "Europe/Kyiv",
    prefetched_prices: list[tuple[datetime, float]] | None = None,
) -> None:
    """
    Запускается в фоне после edit_inline_message. Пересобирает нужный тип
    карточки (rate или conversion) и, если URL изменился, делает второй edit,
    чтобы Telegram подтянул новое превью.
    Если передан prefetched_prices — карточка строится из тех же данных, что
    и текст, без повторного обращения к API.
    """
    try:
        if amount != Decimal("1"):
            new_url = await _build_and_cache_conv_card(bot, amount, base, target, lang)
        else:
            new_url = await _build_and_cache_fx_chart(
                bot, base, target, lang, period, tz_name,
                prefetched_prices=prefetched_prices,
            )
        if not new_url or new_url == old_url:
            return
        lpo = LinkPreviewOptions(
            url=new_url, prefer_large_media=True, show_above_text=True,
        )
        await _edit_inline_message(bot, callback, text, keyboard, lpo)
    except Exception as exc:
        _log.warning("Background chart refresh failed: %s", exc)


@router.callback_query(F.data.regexp(r"^fx(upd|tf):"))
async def fx_refresh_callback(callback: CallbackQuery) -> None:
    """
    Обновляет инлайн-сообщение с курсом.

    UX-стратегия:
    1. Сразу ack кнопку, чтоб спиннер не висел.
    2. Сразу edit текста с СТАРОЙ картинкой превью — превью не пропадает,
       цифры обновляются мгновенно.
    3. В фоне дорисовываем новую карточку и, если URL изменился, делаем второй
       edit. Пользователь видит обновление картинки через 1-3 секунды.
    """

    async def _ack(text: str | None = None) -> None:
        try:
            await callback.answer(text=text, show_alert=False)
        except Exception:
            pass

    # --- 1. Валидация callback (формат: prefix:amt:base:target[:period]) ---
    if not callback.data or not callback.from_user:
        await _ack()
        return
    parts = callback.data.split(":")
    if len(parts) < 4:
        await _ack()
        return
    amt_str, base, target_str = parts[1], parts[2], parts[3]
    target = target_str if target_str != "-" else None
    # Опциональный 5-й сегмент — период в днях.
    period = _DEFAULT_TIMEFRAME
    if len(parts) >= 5:
        try:
            period_candidate = int(parts[4])
            if 1 <= period_candidate <= 365:
                period = period_candidate
        except ValueError:
            pass

    uid = callback.from_user.id
    lang, default_ccy = await _user_lang_and_currency(uid)
    effective_target = target or default_ccy

    # --- 2. Кулдаун (молча, без тоста) ---
    now = _time.time()
    last = _last_fx_refresh.get(uid, 0.0)
    if now - last < _FX_REFRESH_COOLDOWN:
        await _ack()
        return

    # Sliding-window лимит: не более 10 обновлений в минуту.
    if not _rate_limit_check(uid, _rl_refresh_log, _RL_MAX_REFRESHES_PER_MIN):
        await _ack()
        return

    try:
        amount = Decimal(amt_str)
    except Exception:
        await _ack()
        return

    _last_fx_refresh[uid] = now

    # --- 3. Сразу ack (юзер видит реакцию) ---
    await _ack()

    # --- 4. Инвалидируем кэши, ВЛИЯЮЩИЕ НА ЦИФРЫ В ТЕКСТЕ ---
    # URL-кэш не трогаем — старая картинка остаётся, и пока новый рендер
    # бежит в фоне, превью не пропадает.
    global _er_rates_cache, _ton_pct_cache
    _er_rates_cache = None
    _ton_pct_cache = None
    for sym in (base, target):
        if not sym:
            continue
        upper = sym.upper()
        _cg_rate_cache.pop(upper, None)
        for key in list(_cg_history_cache.keys()):
            if key[0] == upper:
                _cg_history_cache.pop(key, None)
        for key in list(_FIAT_HISTORY_CACHE.keys()):
            if key[0].upper() == upper:
                _FIAT_HISTORY_CACHE.pop(key, None)

    # --- 5. Единый снимок истории для текста и карточки ---
    try:
        shared_prices = await _fx_history(base, effective_target, days=period)
    except Exception:
        shared_prices = []

    text = await _build_conversion_text(
        amount, base, target,
        default_target=default_ccy, lang=lang, period_days=period,
        prefetched_history=shared_prices or None,
    )
    if not text:
        return

    keyboard = _fx_refresh_keyboard(
        amount, base, target, lang=lang, period=period,
    )
    bot = callback.bot

    # --- 6. Старый URL для превью (картинка остаётся пока рендерится новая) ---
    is_conversion = amount != Decimal("1")
    if is_conversion:
        old_url = _cached_conv_preview_url(amount, base, effective_target, lang)
        tz_name = "Europe/Kyiv"  # для конверсии tz не нужен
    else:
        tz_name = await _user_timezone(uid)
        old_url = _cached_fx_preview_url(
            base, effective_target, lang, period, tz_name,
        )

    if old_url:
        link_preview = LinkPreviewOptions(
            url=old_url, prefer_large_media=True, show_above_text=True,
        )
    else:
        link_preview = LinkPreviewOptions(is_disabled=True)

    # --- 7. Сбрасываем нужный URL-кэш (заставит рендер пере-загрузить картинку) ---
    # При нажатии fxtf: (переключение таймфрейма) тоже сбрасываем — пересоберём
    # с новым периодом. При fxupd: сбрасываем только текущий период.
    if is_conversion:
        amt_key = _conv_amount_key(amount)
        for key in list(_conv_card_url_cache.keys()):
            if (key[0] == amt_key and key[1] == base.upper()
                    and (target is None or key[2] == target.upper())):
                _conv_card_url_cache.pop(key, None)
    else:
        for key in list(_fx_chart_url_cache.keys()):
            if (key[0] == base.upper()
                    and (target is None or key[1] == target.upper())
                    and key[3] == period):
                _fx_chart_url_cache.pop(key, None)

    # --- 8. Edit сообщения ---
    if old_url:
        # Тёплый кэш: двухшаговый UX — мгновенный edit с новыми цифрами и
        # СТАРОЙ картинкой, затем фоновый рендер подменит превью если URL сменился.
        await _edit_inline_message(bot, callback, text, keyboard, link_preview)
        asyncio.create_task(_background_chart_refresh(
            bot, callback, amount, base, effective_target, lang,
            text, keyboard, old_url, period, tz_name,
            prefetched_prices=shared_prices or None,
        ))
    else:
        # Холодный кэш (например, после рестарта бота): URL прошлой картинки нам
        # неизвестен, и двухшаговый путь сначала убрал бы превью — картинка бы
        # «мигнула»/пропала. Поэтому рендерим карточку сразу и делаем один edit
        # с готовым превью: сообщение обновляется на месте, картинка не теряется.
        if is_conversion:
            new_url = await _build_and_cache_conv_card(
                bot, amount, base, effective_target, lang,
            )
        else:
            new_url = await _build_and_cache_fx_chart(
                bot, base, effective_target, lang, period, tz_name,
                prefetched_prices=shared_prices or None,
            )
        if new_url:
            lpo = LinkPreviewOptions(
                url=new_url, prefer_large_media=True, show_above_text=True,
            )
        else:
            lpo = LinkPreviewOptions(is_disabled=True)
        await _edit_inline_message(bot, callback, text, keyboard, lpo)
