from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # `extra="ignore"` — посторонние переменные в .env не валят запуск.
    # Модули, которым нужны свои env (CHEQUE_TREASURY_SEED, CARD_UPLOAD_URL,
    # и т.п.), читают их напрямую через os.getenv — у каждого свой scope,
    # тащить всё в общий Settings не имеет смысла.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore",
    )

    bot_token: str
    database_url: str = "sqlite+aiosqlite:///./money_bot.db"
    base_currency: str = "UAH"
    nbu_api_url: str = "https://bank.gov.ua"
    ton_api_url: str = "https://tonapi.io/v2"
    # API-ключ TonAPI (бесплатный на tonconsole.com). Без ключа быстро
    # упираемся в 429 из-за общего public-rate-limit. С ключом — ×100
    # лимита и стабильные синхи кошельков.
    ton_api_key: str = ""
    # Несколько ключей через запятую — round-robin с auto-cooldown на 429.
    ton_api_keys: str = ""
    # Тарифный план TonAPI: free / lite / standard / plus / heavy.
    ton_api_tier: str = "free"
    fx_api_url: str = "https://api.exchangerate.host"
    encryption_key: str = ""
    # Telegram channel/group where the bot uploads charts to obtain a file_id for
    # inline-mode photo results. Bot must be admin (or member with post rights) here.
    # Channel internal id 3903907255 → API form is -1003903907255.
    inline_storage_chat_id: int = -1003903907255

    # Public base URL for the card-hosting web service (app.web). When set
    # (https://your-domain or https://abcd.ngrok.app), rate cards are sent as
    # photo URLs that Telegram fetches. When empty, the bot falls back to
    # rendering cards locally and shipping them as files (Telegram still caches
    # them via file_id under the hood, so the UX is identical).
    public_base_url: str = ""

    # Кошелёк-спонсор газа: когда у юзера не хватает TON на сетевой газ
    # отправки (и gasless-relay неприменим), бот докидывает микро-TON с этого
    # кошелька на адрес юзера, ждёт зачисления и проводит отправку. Оба поля
    # пустые → функция выключена (поведение как раньше). Сид НЕ коммитить.
    gas_sponsor_seed: str = ""
    gas_sponsor_address: str = ""
    # Пул спонсоров (опц.): несколько кошельков через запятую, парами по индексу
    # (seeds[i] ↔ addresses[i]). Докидки раскидываются round-robin → параллелятся
    # (у каждого свой seqno), снимается сериализация газа под всплеском. Если
    # пусто — используется одиночный gas_sponsor_seed/address выше.
    gas_sponsor_seeds: str = ""
    gas_sponsor_addresses: str = ""
    # Сколько докидывать на газ (TON) и максимум попыток дождаться зачисления.
    gas_sponsor_topup_ton: str = "0.05"

    # P2P-эскроу: кошелёк, куда замораживается крипта продавца на время сделки
    # и откуда уходит покупателю после подтверждения оплаты. Пусто = эскроу
    # выключен (сделки только координируются, без блокировки средств). Не коммитить сид.
    p2p_escrow_seed: str = ""
    p2p_escrow_address: str = ""

    # P2P смарт-контракт-эскроу (новая схема). Средства сделки лежат в логике
    # пер-сделочного контракта, а не кучей на нашем hot-кошельке. Контроллер
    # (арбитр) — наш кошелёк, единственный, кто шлёт release/refund/resolve.
    #   • p2p_contract_controller_seed/address — кошелёк-контроллер (не коммитить);
    #   • p2p_escrow_code_path — путь к скомпилированному BOC кода контракта;
    #   • p2p_use_contract — фичефлаг: новые сделки идут через контракт (иначе —
    #     старый кастодиальный эскроу p2p_escrow_*);
    #   • p2p_contract_testnet — использовать testnet-liteservers (E2E-прогон).
    p2p_contract_controller_seed: str = ""
    p2p_contract_controller_address: str = ""
    p2p_escrow_code_path: str = "app/services/p2p_escrow.code.boc"
    p2p_use_contract: bool = False
    p2p_contract_testnet: bool = False
    # Бело-список тест-аккаунтов (Telegram ID через запятую). Если задан —
    # контракт-путь включается ТОЛЬКО для этих юзеров (остальные на старой
    # схеме), даже при p2p_use_contract=true. Пусто → флаг действует на всех.
    # Для безопасного mainnet-прогона: сначала список из своего ID, потом снять.
    p2p_contract_test_uids: str = ""

    # P2P Маркет: показывать ли раздел юзерам. false → кнопка/команда скрыты,
    # входы отвечают «недоступно» (текущие сделки в БД не трогаются).
    p2p_enabled: bool = False

    # Мультичейн (EVM). Пусто/false → EVM выключен, бот TON-only как раньше.
    #   • evm_enabled — показывать ли EVM при создании кошелька;
    #   • evm_rpc_urls — RPC по сети: "ethereum=https://…,base=https://…";
    #   • evm_fee_address — куда идёт % комиссии при отправке в EVM.
    evm_enabled: bool = False
    evm_rpc_urls: str = ""
    evm_fee_address: str = ""

    # Sentry для трекинга ошибок (опц.). Пусто → выключено. Задать SENTRY_DSN.
    sentry_dsn: str = ""

    # Webhook-режим (опц.). По умолчанию выключен → бот работает на long-polling
    # (как раньше). Чтобы включить: USE_WEBHOOK=true + WEBHOOK_BASE_URL=https://домен.
    # Telegram шлёт апдейты на WEBHOOK_BASE_URL + WEBHOOK_PATH; локально aiohttp
    # слушает WEBHOOK_HOST:WEBHOOK_PORT (за ним nginx с TLS). WEBHOOK_SECRET —
    # секретный токен в заголовке X-Telegram-Bot-Api-Secret-Token (защита эндпоинта).
    use_webhook: bool = False
    webhook_base_url: str = ""
    webhook_path: str = "/tg/hook"
    webhook_host: str = "127.0.0.1"
    webhook_port: int = 8081
    webhook_secret: str = ""


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
