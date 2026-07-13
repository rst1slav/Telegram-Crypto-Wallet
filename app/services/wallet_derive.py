"""
Деривация TON-адресов из seed-фразы.

Перебираем все распространённые версии кошельков (W5R1 — дефолт Tonkeeper /
MyTonWallet, V4R2 — старый Tonkeeper и @wallet, V3R2 — старые клиенты), плюс
BIP39 (Trust, MyTonWallet legacy). Все варианты проверяем у tonapi.io —
берём первый адрес, у которого есть on-chain состояние (active или ненулевой
баланс/жетоны). Если ни один не активен — отдаём дефолтного кандидата W5R1.
"""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)


# tonutils >=2 требует ClientProtocol с .network. Реальный клиент при деривации
# не используется — адрес считается локально из pub_key. Поэтому держим один
# тонкий синглтон-клиент и переиспользуем.
def _mainnet_client():
    from tonutils.clients import ToncenterClient
    from ton_core.contrib.types import NetworkGlobalID
    return ToncenterClient(network=NetworkGlobalID.MAINNET)


def _addr_uq(address) -> str:
    """UQ-формат (non-bounceable, url-safe) — как сохраняет Tonkeeper по умолчанию."""
    return address.to_str(is_user_friendly=True, is_bounceable=False, is_url_safe=True)


def _addr_eq(address) -> str:
    """EQ-формат (bounceable, url-safe)."""
    return address.to_str(is_user_friendly=True, is_bounceable=True, is_url_safe=True)


def _try_tonutils(words: list[str]) -> list[str]:
    """V5R1 / V4R2 / V3R2 через tonutils v2.x."""
    addrs: list[str] = []
    if len(words) != 24:
        return addrs
    try:
        from tonutils.contracts.wallet.versions.v5 import WalletV5R1, WalletV5Beta
        from tonutils.contracts.wallet.versions.v4 import WalletV4R2, WalletV4R1
        from tonutils.contracts.wallet.versions.v3 import WalletV3R2, WalletV3R1
        from tonutils.contracts.wallet.versions.v2 import WalletV2R2, WalletV2R1
        from tonutils.contracts.wallet.versions.v1 import WalletV1R3, WalletV1R2, WalletV1R1
    except ImportError as exc:
        log.warning("tonutils not available: %s", exc)
        return addrs

    client = _mainnet_client()
    for cls in (
        WalletV5R1, WalletV5Beta,
        WalletV4R2, WalletV4R1,
        WalletV3R2, WalletV3R1,
        WalletV2R2, WalletV2R1,
        WalletV1R3, WalletV1R2, WalletV1R1,
    ):
        try:
            wallet, _, _, _ = cls.from_mnemonic(client, words, validate=False)
            # И UQ, и EQ — на tonapi оба ссылаются на один аккаунт, но мы хотим
            # сохранить именно UQ (как у Tonkeeper) если этот адрес активен.
            addrs.append(_addr_uq(wallet.address))
            addrs.append(_addr_eq(wallet.address))
        except Exception as exc:
            log.info("tonutils %s failed: %s", cls.__name__, exc)
    return addrs


def _try_tonsdk(words: list[str]) -> list[str]:
    """Старые версии через tonsdk — дублирующий путь на случай если tonutils лёг."""
    addrs: list[str] = []
    if len(words) != 24:
        return addrs
    try:
        from tonsdk.contract.wallet import Wallets, WalletVersionEnum
    except Exception as exc:
        log.info("tonsdk import failed: %s", exc)
        return addrs

    for ver in (WalletVersionEnum.v4r2, WalletVersionEnum.v3r2,
                WalletVersionEnum.v4r1, WalletVersionEnum.v3r1):
        try:
            _, _, _, w = Wallets.from_mnemonics(words, ver, 0)
            addrs.append(w.address.to_string(True, True, True))   # EQ url-safe
            addrs.append(w.address.to_string(True, True, False))  # EQ
        except Exception as exc:
            log.info("tonsdk %s failed: %s", ver, exc)
    return addrs


def _try_bip39(words: list[str]) -> list[str]:
    """
    BIP39 деривация. Делаем три прохода для максимального покрытия:

    A) Bip44.TON.DeriveDefaultPath → встроенный V3-адрес bip_utils
       (Trust Wallet legacy и подобные).

    B) SLIP-0010 ed25519 по path m/44'/607'/0' → достаём 32-байтный
       private key и собираем W5R1 / V4R2 / V3R2 / V5Beta. Именно так
       работает MyTonWallet при импорте 12/24-словного BIP39-сида —
       стандартный bip_utils default path (m/44'/607'/0'/0/0) даёт
       ДРУГОЙ ключ, поэтому без этого варианта мы их не ловим.

    C) То же что B, но с альтернативными path'ами на случай если
       клиент использует Ledger-style derivation.
    """
    addrs: list[str] = []
    if len(words) not in {12, 15, 18, 21, 24}:
        return addrs
    try:
        from bip_utils import (
            Bip39MnemonicValidator, Bip39SeedGenerator,
            Bip44, Bip44Coins, Bip32Slip10Ed25519,
        )
    except Exception as exc:
        log.info("bip_utils import failed: %s", exc)
        return addrs

    phrase = " ".join(words)
    if not Bip39MnemonicValidator().IsValid(phrase):
        return addrs

    try:
        seed_bytes = Bip39SeedGenerator(phrase).Generate()
    except Exception as exc:
        log.info("bip39 seed gen failed: %s", exc)
        return addrs

    # A) SLIP-0010 ed25519 → достаём приватный ключ и собираем все
    # стандартные TON-версии через tonutils. Это ПЕРВЫМ, потому что
    # m/44'/607'/0' + W5R1 UQ — дефолт MyTonWallet для BIP39, и
    # именно его мы хотим как fallback при отсутствии активности.
    try:
        from tonutils.contracts.wallet.versions.v5 import WalletV5R1, WalletV5Beta
        from tonutils.contracts.wallet.versions.v4 import WalletV4R2, WalletV4R1
        from tonutils.contracts.wallet.versions.v3 import WalletV3R2, WalletV3R1
        from ton_core.contrib.types import PrivateKey
    except Exception as exc:
        log.info("tonutils for bip39 derivation unavailable: %s", exc)
        WalletV5R1 = None

    if WalletV5R1 is not None:
        client = _mainnet_client()
        paths = [
            "m/44'/607'/0'",          # MyTonWallet, Tonkeeper-BIP39 (DEFAULT)
            "m/44'/607'/0'/0'",       # MTW старая вариация
            "m/44'/607'/0'/0'/0'",    # Ledger-style
            "m/44'/396'/0'/0'/0'",    # старый TON path до 607
        ]
        wallet_classes = (WalletV5R1, WalletV5Beta, WalletV4R2, WalletV4R1,
                          WalletV3R2, WalletV3R1)
        for path in paths:
            try:
                node = Bip32Slip10Ed25519.FromSeed(seed_bytes).DerivePath(path)
                priv32 = node.PrivateKey().Raw().ToBytes()
                if len(priv32) != 32:
                    continue
                pk = PrivateKey(priv32)
            except Exception as exc:
                log.info("slip10 path %s failed: %s", path, exc)
                continue
            for cls in wallet_classes:
                try:
                    w = cls.from_private_key(client, pk)
                    addrs.append(_addr_uq(w.address))
                    addrs.append(_addr_eq(w.address))
                except Exception as exc:
                    log.info("bip39 %s @ %s failed: %s", cls.__name__, path, exc)

    # B) Trust Wallet legacy — bip_utils' встроенный V3-адрес. В конец, чтобы
    # не перетягивать MTW-default из позиции [0].
    try:
        acc = Bip44.FromSeed(seed_bytes, Bip44Coins.TON).DeriveDefaultPath()
        addrs.append(acc.PublicKey().ToAddress())
    except Exception as exc:
        log.info("bip39 Bip44 default failed: %s", exc)

    return addrs


def derive_all_candidates(seed: str) -> list[str]:
    """
    Уникальные адреса-кандидаты. Порядок ВАЖЕН — при пустом кошельке
    (когда ни один кандидат не активен на чейне) мы берём первого как
    fallback. Так что первым должен идти MTW-дефолт: BIP39+SLIP-0010
    m/44'/607'/0' → W5R1 UQ. Это то, что показывает MyTonWallet при
    импорте 12/24-словного BIP39-сида.
    """
    words = [w.strip().lower() for w in (seed or "").split() if w.strip()]
    if not words:
        return []

    # BIP39 идёт первым, чтобы MTW-default W5R1 UQ был candidates[0].
    # Если seed не BIP39 — _try_bip39 вернёт пустой список и порядок
    # сместится к tonutils (TON-native mnemonic) автоматически.
    seen: set[str] = set()
    out: list[str] = []
    for addr in (
        _try_bip39(words) + _try_tonutils(words) + _try_tonsdk(words)
    ):
        if addr and addr not in seen:
            seen.add(addr)
            out.append(addr)
    log.info("derived %d unique candidates from seed", len(out))
    return out


async def _score_address(addr: str) -> tuple[float, int]:
    """
    Возвращает (usd_value, tx_count) для адреса — через liteserver (без TonAPI).
      * usd_value — баланс TON (грубо ×$3) + сумма стейблов USDT/USDC (1:1)
      * tx_count — не считаем по liteserver (0); tie-break почти не нужен,
        кошелёк с деньгами выигрывает по usd_value.
    Если адрес пустой — нули.
    """
    from app.services.ton_service import (
        _lite_get_balance_nano, _lite_get_stable_balances,
    )
    usd_value = 0.0
    # 1. TON-баланс через liteserver (нанотоны как «вес»).
    try:
        bal_nano = await _lite_get_balance_nano(addr)
        if bal_nano:
            usd_value += (bal_nano / 1e9) * 3.0
            log.info("score[%s] ton_balance=%.6f", addr[:12], bal_nano / 1e9)
    except Exception as exc:
        log.info("score[%s] ton balance failed: %s", addr[:12], exc)
    # 2. Стейблы (USDT/USDC) через liteserver whitelist — 1:1 USD.
    try:
        stables = await _lite_get_stable_balances(addr)
        for _sym, amt in (stables or []):
            try:
                usd_value += float(amt)
            except Exception:
                pass
    except Exception as exc:
        log.info("score[%s] stables failed: %s", addr[:12], exc)
    return usd_value, 0


async def find_active_address(candidates: list[str]) -> str | None:
    """
    Прогоняет ВСЕ кандидаты и выбирает тот, у которого реально больше всего:
    сперва по USD-стоимости (TON+жетоны), при равенстве — по числу транзакций.
    Из одной seed-фразы у юзера часто несколько кошельков (W5R1, V4R2, V3R2);
    наша задача — угадать «основной» = с деньгами.
    """
    if not candidates:
        return None
    best_addr: str | None = None
    best_score: tuple[float, int] = (0.0, 0)
    for addr in candidates:
        score = await _score_address(addr)
        log.info("addr[%s] score=%s", addr[:12], score)
        if score > best_score:
            best_score = score
            best_addr = addr
    if best_addr is not None and best_score > (0.0, 0):
        log.info("picked active address %s with score %s", best_addr, best_score)
        return best_addr
    return None


BIP39_PATHS = [
    "m/44'/607'/0'",
    "m/44'/607'/0'/0'",
    "m/44'/607'/0'/0'/0'",
    "m/44'/396'/0'/0'/0'",
]


def _addrs_match(addr_a: str, addr_b: str) -> bool:
    try:
        from pytoniq_core.boc.address import Address
        return Address(addr_a).hash_part == Address(addr_b).hash_part
    except Exception:
        return addr_a.lower() == addr_b.lower()


def derive_signer_for_address(seed: str, target_address: str):
    """
    Подбирает (priv32, wallet_class) такие, что собранный из них адрес
    совпадает с target_address. Перебираем те же схемы что в
    derive_all_candidates: BIP39+SLIP-0010 несколько path × все версии,
    tonsdk-mnemonic × все версии. Возвращает None если ничего не подошло
    (значит seed уже не от этого адреса — менять нельзя).
    """
    words = [w.strip().lower() for w in (seed or "").split() if w.strip()]
    if not words:
        return None
    try:
        from tonutils.contracts.wallet.versions.v5 import WalletV5R1, WalletV5Beta
        from tonutils.contracts.wallet.versions.v4 import WalletV4R2, WalletV4R1
        from tonutils.contracts.wallet.versions.v3 import WalletV3R2, WalletV3R1
        from ton_core.contrib.types import PrivateKey
    except Exception as exc:
        log.warning("tonutils unavailable for signer derivation: %s", exc)
        return None

    classes = (WalletV5R1, WalletV5Beta, WalletV4R2, WalletV4R1,
               WalletV3R2, WalletV3R1)
    dummy = _mainnet_client()

    # 1. BIP39+SLIP-0010
    try:
        from bip_utils import (
            Bip39MnemonicValidator, Bip39SeedGenerator, Bip32Slip10Ed25519,
        )
        phrase = " ".join(words)
        if Bip39MnemonicValidator().IsValid(phrase):
            seed_bytes = Bip39SeedGenerator(phrase).Generate()
            for path in BIP39_PATHS:
                try:
                    node = Bip32Slip10Ed25519.FromSeed(seed_bytes).DerivePath(path)
                    priv32 = node.PrivateKey().Raw().ToBytes()
                    if len(priv32) != 32:
                        continue
                except Exception:
                    continue
                pk = PrivateKey(priv32)
                for cls in classes:
                    try:
                        w = cls.from_private_key(dummy, pk)
                        if _addrs_match(
                            w.address.to_str(is_user_friendly=True,
                                             is_bounceable=False,
                                             is_url_safe=True),
                            target_address,
                        ):
                            return priv32, cls
                    except Exception:
                        continue
    except Exception as exc:
        log.info("bip39 signer search failed: %s", exc)

    # 2. tonsdk native 24-word mnemonic
    if len(words) == 24:
        try:
            from tonsdk.crypto import mnemonic_to_wallet_key
            pub, priv64 = mnemonic_to_wallet_key(words)
            priv32 = bytes(priv64)[:32]
            pk = PrivateKey(priv32)
            for cls in classes:
                try:
                    w = cls.from_private_key(dummy, pk)
                    if _addrs_match(
                        w.address.to_str(is_user_friendly=True,
                                         is_bounceable=False,
                                         is_url_safe=True),
                        target_address,
                    ):
                        return priv32, cls
                except Exception:
                    continue
        except Exception as exc:
            log.info("tonsdk signer fallback failed: %s", exc)

    return None


async def derive_address_from_seed(seed: str) -> tuple[str | None, list[str]]:
    """
    (active_address, all_candidates).
      * active_address — реально существующий на блокчейне (или None)
      * all_candidates — все варианты, которые проверяли
    """
    candidates = derive_all_candidates(seed)
    if not candidates:
        return None, []
    active = await find_active_address(candidates)
    return active, candidates
