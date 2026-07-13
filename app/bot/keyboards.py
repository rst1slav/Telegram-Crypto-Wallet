import random
from typing import TYPE_CHECKING

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from app.bot.emoji import coin_cid, flag_cid, with_icon
from app.i18n import display_ticker, t

if TYPE_CHECKING:
    from app.services.history_service import HistoryFilters


def yona_main_menu_keyboard(
    *, wallets_count: int = 0, lang: str = "ru",
    show_buttons: bool = True,
    in_topic: bool = False,
) -> InlineKeyboardMarkup | None:
    """
    Segment welcome-меню на /start.

    • В корневом чате (in_topic=False) — кнопок НЕТ (возвращаем None).
      Юзер пользуется ботом через топики.
    • Внутри топика (in_topic=True) — 2 ряда по 2 кнопки:
        [👛 Кошелёк] [👤 Профиль]
        [👥 Рефералы] [⚙️ Настройки]
      Кнопка «Кошелёк» открывает текущее меню крипто-кошелька (через
      menu:wallet callback). Внутри того меню есть «← Назад» который
      возвращает в это welcome-меню.
    """
    if not in_topic:
        return None
    from app.config import get_settings
    rows = [
        [
            InlineKeyboardButton(
                text=t("menu.wallet", lang), callback_data="menu:wallet",
            ),
            InlineKeyboardButton(
                text=t("menu.profile", lang), callback_data="menu:profile",
            ),
        ],
    ]
    # P2P скрыт, пока не включён флагом (p2p_enabled).
    if getattr(get_settings(), "p2p_enabled", False):
        rows.append([InlineKeyboardButton(text="🅿️ P2P", callback_data="menu:p2p")])
    rows.append([InlineKeyboardButton(text="💸 Задания", callback_data="menu:tasks")])
    rows.append([
        InlineKeyboardButton(text=t("menu.yona.refs", lang), callback_data="menu:refs"),
        InlineKeyboardButton(text=t("menu.settings", lang), callback_data="menu:settings"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def profile_view_keyboard(
    mode: str, period: str, lang: str = "ru",
) -> InlineKeyboardMarkup:
    """
    Профильный экран: переключатели режима (профиль / P&L / структура)
    и периода (1д / 7д / 30д) + кнопка «Поделиться» (switch_inline_query).

    mode   ∈ {"balance", "pnl", "structure"}
    period ∈ {"1d", "7d", "30d"}
    """
    def _period_label(slug: str) -> str:
        d = t("kb_period_day_suffix", lang)
        if slug == period:
            return f"· {slug[:-1]}{d} ·"
        return f"{slug[:-1]}{d}"

    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=t("profile.mode.balance", lang),
                callback_data=f"profile:mode:balance:{period}",
                style="success" if mode == "balance" else None,
            ),
            InlineKeyboardButton(
                text=t("profile.mode.pnl", lang),
                callback_data=f"profile:mode:pnl:{period}",
                style="success" if mode == "pnl" else None,
            ),
            InlineKeyboardButton(
                text=t("profile.mode.structure", lang),
                callback_data=f"profile:mode:structure:{period}",
                style="success" if mode == "structure" else None,
            ),
        ],
        [
            InlineKeyboardButton(text=_period_label("1d"),  callback_data=f"profile:period:{mode}:1d"),
            InlineKeyboardButton(text=_period_label("7d"),  callback_data=f"profile:period:{mode}:7d"),
            InlineKeyboardButton(text=_period_label("30d"), callback_data=f"profile:period:{mode}:30d"),
        ],
        [
            InlineKeyboardButton(
                text=t("profile.share", lang),
                switch_inline_query=f"{mode} {period}",
            ),
        ],
        [
            InlineKeyboardButton(text=t("back", lang), callback_data="menu:home"),
        ],
    ])


def profile_period_keyboard(
    *,
    selected_period: str = "week",
    lang: str = "ru",
    selected_view: str = "analytics",
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("period.week", lang),
                    callback_data="profile:week",
                    style="success" if selected_period == "week" else None,
                ),
                InlineKeyboardButton(
                    text=t("period.month", lang),
                    callback_data="profile:month",
                    style="success" if selected_period == "month" else None,
                ),
                InlineKeyboardButton(
                    text=t("period.year", lang),
                    callback_data="profile:year",
                    style="success" if selected_period == "year" else None,
                ),
            ],
            [
                InlineKeyboardButton(callback_data="menu:history", **with_icon(t("menu.history", lang), "5346302507545044075")),
            ],
            [
                InlineKeyboardButton(text=t("menu.refresh", lang), callback_data="profile:refresh"),
            ],
            [
                InlineKeyboardButton(text=t("menu.settings", lang), callback_data="menu:settings"),
            ],
            [
                InlineKeyboardButton(text=t("back", lang), callback_data="menu:home"),
            ],
        ]
    )


def profile_crypto_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t("profile.tab.analytics", lang),
                    callback_data="profile:view:analytics",
                    style=None,
                ),
                InlineKeyboardButton(
                    text=t("profile.tab.crypto", lang),
                    callback_data="profile:view:crypto",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("profile.crypto.import_seed", lang),
                    callback_data="profile:crypto_import_seed",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("profile.crypto.create_wallet", lang),
                    callback_data="profile:crypto_create_wallet",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("profile.crypto.refresh", lang),
                    callback_data="profile:crypto_refresh",
                ),
            ],
        ]
    )


# ---------------------------------------------------------------------------
# Settings keyboards
# ---------------------------------------------------------------------------

def settings_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=t("settings.notifications", lang), callback_data="set:notif"),
            ],
            [
                InlineKeyboardButton(text=t("settings.language", lang), callback_data="set:lang"),
                InlineKeyboardButton(callback_data="set:tz", **with_icon(t("settings.timezone", lang), "5348260527300714962")),
            ],
            [
                InlineKeyboardButton(text=t("settings.currency", lang), callback_data="set:ccy"),
                InlineKeyboardButton(text=t("settings.limits_fees", lang), callback_data="set:limits"),
            ],
            [
                InlineKeyboardButton(url="https://t.me/SegmentPrivacy/3", **with_icon(t("settings.privacy", lang), "5346185662959756387")),
                InlineKeyboardButton(url="https://t.me/SegmentTerms/4", **with_icon(t("settings.terms", lang), "5346185662959756387")),
            ],
            [InlineKeyboardButton(text=t("settings.support", lang), url="https://t.me/rst1k")],
            [InlineKeyboardButton(text=t("back", lang), callback_data="menu:home")],
        ]
    )


def settings_limits_categories_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text=t("settings.limits.wallet", lang), callback_data="set:limits_wallet"),
                InlineKeyboardButton(text=t("kb_swaps", lang), callback_data="set:limits_swap"),
            ],
            [
                InlineKeyboardButton(text=t("settings.limits.p2p", lang), callback_data="set:limits_p2p"),
                InlineKeyboardButton(text=t("settings.limits.misc", lang), callback_data="set:limits_misc"),
            ],
            [InlineKeyboardButton(text=t("back", lang), callback_data="menu:settings")],
        ]
    )


def settings_limits_wallet_keyboard(lang: str = "ru", *, mode: str = "same") -> InlineKeyboardMarkup:
    """mode ∈ {'same', 'ton'} → подсветка зелёным выбранной кнопки."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text=t("settings.limits.fee_mode.same", lang),
                callback_data="set:fee_mode:same",
                style="success" if mode == "same" else None,
            )],
            [InlineKeyboardButton(
                text=t("settings.limits.fee_mode.ton", lang),
                callback_data="set:fee_mode:ton",
                style="success" if mode == "ton" else None,
            )],
            [InlineKeyboardButton(text=t("back", lang), callback_data="set:limits")],
        ]
    )


_COMMON_TIMEZONES: list[tuple[str, str]] = [
    ("tz.kyiv", "Europe/Kyiv"),
    ("tz.moscow", "Europe/Moscow"),
    ("tz.minsk", "Europe/Minsk"),
    ("tz.warsaw", "Europe/Warsaw"),
    ("tz.tashkent", "Asia/Tashkent"),
    ("tz.london", "Europe/London"),
    ("tz.berlin", "Europe/Berlin"),
    ("tz.newyork", "America/New_York"),
    (None, "UTC"),  # raw text — no translation needed
]


def settings_timezone_keyboard(
    current: str | None = None, lang: str = "ru"
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    pairs = [_COMMON_TIMEZONES[i:i + 2] for i in range(0, len(_COMMON_TIMEZONES), 2)]
    for pair in pairs:
        row: list[InlineKeyboardButton] = []
        for key, tz in pair:
            label = t(key, lang) if key else "UTC"
            row.append(InlineKeyboardButton(
                text=label,
                callback_data=f"set:tz_pick:{tz}",
                style="success" if current == tz else None,
            ))
        rows.append(row)
    rows.append([InlineKeyboardButton(callback_data="set:tz_custom", **with_icon(t("settings.tz_custom_btn", lang), "5346118498261177666"))])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="set:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


_LANGUAGES: list[tuple[str, str]] = [
    ("🇬🇧 English", "en"),
    ("🇷🇺 Русский", "ru"),
    ("🇺🇦 Українська", "uk"),
]


def settings_language_keyboard(
    current: str | None = None, lang: str = "ru"
) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(
            text=label,
            callback_data=f"set:lang_pick:{code}",
            style="success" if current == code else None,
        )
        for label, code in _LANGUAGES
    ]
    # Максимум 2 кнопки в ряд.
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="set:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Список (флаг, код) — используется и в клавиатуре выбора основной валюты,
# и при подписывании кнопок в других местах если будет нужно.
_SETTINGS_CURRENCIES: list[tuple[str, str]] = [
    ("🇷🇺", "RUB"), ("🇺🇸", "USD"), ("🇪🇺", "EUR"), ("🇧🇾", "BYN"),
    ("🇺🇦", "UAH"), ("🇰🇿", "KZT"), ("🇺🇿", "UZS"), ("🇬🇪", "GEL"),
    ("🇹🇷", "TRY"), ("🇦🇲", "AMD"), ("🇹🇭", "THB"), ("🇮🇳", "INR"),
    ("🇧🇷", "BRL"), ("🇮🇩", "IDR"), ("🇦🇿", "AZN"), ("🇦🇪", "AED"),
    ("🇵🇱", "PLN"), ("🇮🇱", "ILS"), ("🇰🇬", "KGS"), ("🇹🇯", "TJS"),
    ("🇱🇰", "LKR"), ("🇲🇩", "MDL"),
]


def settings_currency_keyboard(
    current: str | None = None, lang: str = "ru"
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    chunk = 4
    for i in range(0, len(_SETTINGS_CURRENCIES), chunk):
        row: list[InlineKeyboardButton] = []
        for flag, ccy in _SETTINGS_CURRENCIES[i:i + chunk]:
            row.append(InlineKeyboardButton(
                callback_data=f"set:ccy_pick:{ccy}",
                style="success" if current == ccy else None,
                **with_icon(f"{flag} {ccy}", flag_cid(ccy)),
            ))
        rows.append(row)
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="set:open")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def history_keyboard(
    filters: "HistoryFilters",
    page: int = 1,
    *,
    back_to: str = "menu:home",
    lock_source: bool = False,
    has_prev: bool = True,
    has_next: bool = True,
    total_pages: int | None = None,
    lang: str = "ru",
) -> InlineKeyboardMarkup:
    from app.db.models import AccountType, TransactionType

    if total_pages is None or total_pages < 1:
        # Derive a sensible fallback from has_prev/has_next when caller can't count.
        total_pages = max(page, page + (1 if has_next else 0))

    pagination_row: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            text=label,
            callback_data=f"history:page_{p}" if p != page else "history:noop",
        )
        for label, p in _coin_pagination_buttons(page, total_pages)
    ]
    
    all_type = t("history.filter.all", lang)
    expenses = t("history.filter.expense", lang)
    income = t("history.filter.income", lang)
    all_source = t("history.filter.all", lang)
    crypto = t("history.filter.crypto", lang)
    all_amt = t("history.filter.all", lang)
    big = t("history.filter.big", lang)
    small = t("history.filter.small", lang)

    rows: list[list[InlineKeyboardButton]] = [
        pagination_row,
        [
            InlineKeyboardButton(
                text=all_type,
                callback_data="history:type_all",
                style="success" if filters.tx_type is None else None,
            ),
            InlineKeyboardButton(
                text=expenses,
                callback_data="history:type_expense",
                style="success" if filters.tx_type == TransactionType.EXPENSE else None,
            ),
            InlineKeyboardButton(
                text=income,
                callback_data="history:type_income",
                style="success" if filters.tx_type == TransactionType.INCOME else None,
            ),
        ],
    ]

    # Source row hidden when the view is locked to a specific account.
    if not lock_source:
        rows.append([
            InlineKeyboardButton(
                text=all_source,
                callback_data="history:source_all",
                style="success" if filters.account_type is None else None,
            ),
            InlineKeyboardButton(
                text=crypto,
                callback_data="history:source_crypto",
                style="success" if filters.account_type == AccountType.TON_WALLET else None,
            ),
        ])

    rows.append([
        InlineKeyboardButton(
            text=all_amt,
            callback_data="history:amt_all",
            style="success" if getattr(filters, "size", None) is None else None,
        ),
        InlineKeyboardButton(
            text=big,
            callback_data="history:amt_big",
            style="success" if getattr(filters, "size", None) == "big" else None,
        ),
        InlineKeyboardButton(
            text=small,
            callback_data="history:amt_small",
            style="success" if getattr(filters, "size", None) == "small" else None,
        ),
    ])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data=back_to)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def integrations_pending_keyboard(back_to: str = "menu:home", lang: str = "ru") -> InlineKeyboardMarkup:
    """
    Legacy-имя «integrations» сохранено для совместимости с settings.py.
    По факту это просто generic back-кнопка после удаления банковских
    интеграций.
    """
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("back", lang), callback_data=back_to)],
        ]
    )


def back_home_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t("back", lang), callback_data="menu:home")]]
    )


def _coin_pagination_buttons(
    current_page: int, total_pages: int, max_btns: int = 5
) -> list[tuple[str, int]]:
    """Returns [(label, page_num), ...] sized to fit `max_btns` slots."""
    # Маркер выбранной страницы: «• 1 •» (с пробелами вокруг номера).
    def _sel(p: int) -> str:
        return f"• {p} •"

    if total_pages <= 1:
        return [(_sel(1), 1)]
    if total_pages <= max_btns:
        return [
            (_sel(p) if p == current_page else str(p), p)
            for p in range(1, total_pages + 1)
        ]
    # total_pages > max_btns: window + last-page jump.
    if current_page <= max_btns - 2:
        # Show first (max_btns - 1) pages, with "›" on the boundary, then last "›››".
        out: list[tuple[str, int]] = []
        for p in range(1, max_btns - 1):
            out.append((_sel(p) if p == current_page else str(p), p))
        boundary = max_btns - 1
        out.append((_sel(boundary) if boundary == current_page else f"{boundary} ›", boundary))
        out.append((f"{total_pages} ›››", total_pages))
        return out
    if current_page >= total_pages - (max_btns - 3):
        # Near the end: ‹‹‹ 1, then last (max_btns - 1) pages.
        out = [(f"‹‹‹ 1", 1)]
        start = total_pages - (max_btns - 2)
        for p in range(start, total_pages + 1):
            out.append((_sel(p) if p == current_page else str(p), p))
        return out
    # Middle: ‹‹‹ 1, prev, • current •, next ›, last ›››
    return [
        (f"‹‹‹ 1", 1),
        (str(current_page - 1), current_page - 1),
        (_sel(current_page), current_page),
        (f"{current_page + 1} ›", current_page + 1),
        (f"{total_pages} ›››", total_pages),
    ]


def crypto_main_keyboard(
    wallets: list[tuple[int, str]],
    current_idx: int = 0,
    lang: str = "ru",
    *,
    coin_page: int = 1,
    coin_total_pages: int = 1,
    is_favorite: bool = False,
    current_address: str | None = None,
    topic_mode: bool = False,
    with_back_to_menu: bool = False,
) -> InlineKeyboardMarkup:
    if wallets and 0 <= current_idx < len(wallets):
        label = wallets[current_idx][1]
        has_prev = current_idx > 0
        has_next = current_idx < len(wallets) - 1
        position = current_idx + 1
    else:
        label = "—"
        has_prev = has_next = False
        position = 1

    # Wallet switcher: empty arrow slots collapse into the "🆕 add wallet" button.
    if has_prev:
        left_btn = InlineKeyboardButton(text="⬅️", callback_data="crypto:prev")
    else:
        left_btn = InlineKeyboardButton(text="🆕", callback_data="crypto:new_menu")
    if has_next:
        right_btn = InlineKeyboardButton(text="➡️", callback_data="crypto:next")
    else:
        right_btn = InlineKeyboardButton(text="🆕", callback_data="crypto:new_menu")
    # Кнопка адреса — копирует полный адрес в буфер при нажатии.
    if current_address:
        addr_btn = InlineKeyboardButton(
            text=label,
            copy_text=CopyTextButton(text=current_address),
        )
    else:
        addr_btn = InlineKeyboardButton(text=label, callback_data="crypto:noop")
    switcher_row: list[InlineKeyboardButton] = [
        left_btn,
        InlineKeyboardButton(
            text="⭐",
            callback_data="crypto:fav",
            style="success" if is_favorite else None,
        ),
        addr_btn,
        InlineKeyboardButton(text=f"№{position}", callback_data="crypto:reorder"),
        right_btn,
    ]

    # Пагинация по монетам — рисуем только если страниц больше одной.
    # При 1 странице визуальный «• 1 •» pill бесполезен и съедает место.
    page_row = [
        InlineKeyboardButton(
            text=label_, callback_data=f"crypto:page:{page_}" if page_ != coin_page else "crypto:noop"
        )
        for label_, page_ in _coin_pagination_buttons(coin_page, coin_total_pages)
    ] if coin_total_pages > 1 else None

    if topic_mode:
        # Внутри топика: убираем свитчер кошельков (в топике он один) и
        # добавляем строки с Чеками/Счетами/Подписками/Рефералами/Настройками,
        # переиспользуя callback'и из главного меню.
        rows: list[list[InlineKeyboardButton]] = []
        if page_row is not None:
            rows.append(page_row)
        rows.extend([
            [
                InlineKeyboardButton(
                    text=t("crypto.deposit", lang),
                    callback_data="crypto:deposit" if wallets else "crypto:noop",
                ),
                InlineKeyboardButton(
                    text=t("crypto.withdraw", lang),
                    callback_data="crypto:withdraw" if wallets else "crypto:noop",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=t("kb_swap_btn", lang),
                    callback_data="crypto:swap" if wallets else "crypto:noop",
                ),
            ],
            [
                InlineKeyboardButton(text=t("menu.yona.checks", lang), callback_data="menu:checks"),
                InlineKeyboardButton(text=t("menu.yona.invoices", lang), callback_data="menu:invoices"),
            ],
            [
                InlineKeyboardButton(callback_data="crypto:history", **with_icon(t("menu.history", lang), "5346302507545044075")),
                InlineKeyboardButton(text=t("menu.yona.subs", lang), callback_data="menu:subs"),
            ],
            [
                InlineKeyboardButton(
                    text=t("crypto.configure_topic", lang),
                    callback_data="crypto:settings",
                ),
            ],
        ])
        # «Назад» в welcome-меню топика — всегда, чтобы юзер мог выйти из
        # экрана кошелька независимо от того, как сюда попал (welcome,
        # crypto:refresh после чеков, и т.д.). Раньше показывалось только
        # при with_back_to_menu=True, и при возврате из чеков юзер залипал.
        rows.append([
            InlineKeyboardButton(
                text=t("back", lang), callback_data="menu:home",
            ),
        ])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    rows: list[list[InlineKeyboardButton]] = [switcher_row]
    if page_row is not None:
        rows.append(page_row)
    rows.extend([
        [
            InlineKeyboardButton(
                text=t("crypto.deposit", lang),
                callback_data="crypto:deposit" if wallets else "crypto:noop",
            ),
            InlineKeyboardButton(
                text=t("crypto.withdraw", lang),
                callback_data="crypto:withdraw" if wallets else "crypto:noop",
            ),
        ],
        [
            InlineKeyboardButton(
                text=t("kb_swap_btn", lang),
                callback_data="crypto:swap" if wallets else "crypto:noop",
            ),
        ],
        [
            InlineKeyboardButton(callback_data="crypto:history", **with_icon(t("menu.history", lang), "5346302507545044075")),
        ],
        [
            InlineKeyboardButton(text=t("crypto.configure", lang), callback_data="crypto:settings"),
        ],
        [
            InlineKeyboardButton(text=t("back", lang), callback_data="menu:home"),
        ],
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_deposit_keyboard(
    lang: str = "ru", *, qr_shown: bool = False,
) -> InlineKeyboardMarkup:
    """Клавиатура экрана пополнения. QR-кнопка переключает показ/скрытие."""
    qr_text = (
        t("crypto.deposit.hide_qr", lang) if qr_shown
        else t("crypto.deposit.show_qr", lang)
    )
    qr_cb = "crypto:dep_hide_qr" if qr_shown else "crypto:dep_show_qr"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=qr_text, callback_data=qr_cb)],
            [InlineKeyboardButton(text=t("back", lang), callback_data="crypto:refresh")],
        ]
    )


import os as _os

# Support contact shown on error/limit screens. Set SUPPORT_URL in .env to your
# own Telegram/website; falls back to Telegram's homepage if unset.
SUPPORT_URL = _os.getenv("SUPPORT_URL", "https://t.me")


def crypto_deposit_help_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    """Экран 'не пришёл депозит?': кнопка поддержки."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text=t("crypto.deposit.support_btn", lang),
                url=SUPPORT_URL,
            )],
            [InlineKeyboardButton(text=t("back", lang), callback_data="crypto:deposit")],
        ]
    )


def crypto_settings_keyboard(
    lang: str = "ru", *, has_wallet: bool = True, is_primary: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_wallet:
        # Основной кошелёк — сверху. Если уже выбран — зелёный фон + другой текст.
        primary_text = (
            t("crypto.btn_primary", lang) if is_primary
            else t("crypto.btn_make_primary", lang)
        )
        rows.append([InlineKeyboardButton(
            text=primary_text,
            callback_data="crypto:fav",
            style="success" if is_primary else None,
        )])
        rows.append([InlineKeyboardButton(callback_data="crypto:display", **with_icon(t("crypto.display_btn", lang), "5346137799844206821"))])
        rows.append([InlineKeyboardButton(callback_data="crypto:info", **with_icon(t("crypto.info_btn", lang), "5346185662959756387"))])
        rows.append([InlineKeyboardButton(text=t("crypto.unlink_btn", lang), callback_data="crypto:unlink_ask")])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="crypto:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_new_wallet_menu_keyboard(lang: str = "ru", *, with_back: bool = True) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=t("crypto.new.create_btn", lang), callback_data="crypto:new_create")],
        [InlineKeyboardButton(text=t("crypto.new.import_btn", lang), callback_data="crypto:new_import")],
    ]
    # В свежем (пустом) топике «Назад» не показываем: уходить некуда — из него
    # можно было бы выйти в главное меню без привязанного кошелька.
    if with_back:
        rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="crypto:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_import_prompt_keyboard(lang: str = "ru", *, back_to: str = "crypto:new_menu") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t("back", lang), callback_data=back_to)]]
    )


def crypto_reorder_keyboard(
    wallets: list[tuple[int, str]],   # (account_id, short label) in current sort order
    lang: str = "ru",
    *,
    selected_account_id: int | None = None,
    selected_position: int | None = None,
) -> InlineKeyboardMarkup:
    """
    Экран переупорядочивания кошельков. Каждая строка — две кнопки:
    [Кошелёк (UQB…kokQ)]   [№N]
    Если что-то выбрано — подсвечиваем зелёным кружком.
    """
    rows: list[list[InlineKeyboardButton]] = []
    for idx, (acc_id, short) in enumerate(wallets):
        position = idx + 1
        rows.append([
            InlineKeyboardButton(
                text=f"{t('crypto.reorder.wallet_short', lang)} ({short})",
                callback_data=f"crypto:reorder_addr:{acc_id}",
                style="success" if selected_account_id == acc_id else None,
            ),
            InlineKeyboardButton(
                text=f"№{position}",
                callback_data=f"crypto:reorder_num:{position}",
                style="success" if selected_position == position else None,
            ),
        ])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="crypto:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_send_coins_keyboard(
    coins: list[tuple[str, str]],   # [(symbol, label_for_btn)] — отсортированы по USD
    *,
    page: int = 1,
    total_pages: int = 1,
    lang: str = "ru",
) -> InlineKeyboardMarkup:
    """3 кнопки в ряд, до 3 рядов = 9 на страницу. Пагинация снизу + back."""
    per_page = 9
    start = (page - 1) * per_page
    chunk = coins[start:start + per_page]
    rows: list[list[InlineKeyboardButton]] = []
    for i in range(0, len(chunk), 3):
        row_chunk = chunk[i:i + 3]
        rows.append([
            InlineKeyboardButton(callback_data=f"crypto:send_coin:{sym}",
                                 **with_icon(label, coin_cid(sym)))
            for sym, label in row_chunk
        ])
    if total_pages > 1:
        rows.append([
            InlineKeyboardButton(
                text=label,
                callback_data=f"crypto:send_coin_page:{p}" if p != page else "crypto:noop",
            )
            for label, p in _coin_pagination_buttons(page, total_pages)
        ])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="crypto:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_send_amount_keyboard(
    *, max_amount: str, symbol: str, lang: str = "ru", enabled: bool = True,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if enabled:
        rows.append([InlineKeyboardButton(
            text=t("crypto.send.btn_max", lang).format(amt=max_amount, sym=display_ticker(symbol)),
            callback_data="crypto:send_max",
        )])
    rows.append([InlineKeyboardButton(
        text=t("crypto.send.btn_pick_coin", lang),
        callback_data="crypto:send_start",
    )])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="crypto:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_send_addr_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=t("crypto.send.btn_pick_addr_recent", lang),
            callback_data="crypto:send_addr_recent",
        )],
        [
            InlineKeyboardButton(
                text=t("crypto.send.btn_pick_addr_book", lang),
                callback_data="crypto:send_addr_book",
            ),
            InlineKeyboardButton(
                text=t("crypto.send.btn_pick_addr_own", lang),
                callback_data="crypto:send_addr_own",
            ),
        ],
        [InlineKeyboardButton(
            text=t("crypto.send.btn_pick_amount", lang),
            callback_data="crypto:send_amount",
        )],
        [InlineKeyboardButton(text=t("back", lang), callback_data="crypto:refresh")],
    ])


def _short_addr_btn(addr: str) -> str:
    if len(addr) <= 12:
        return addr
    return f"{addr[:5]}…{addr[-4:]}"


def crypto_send_addr_recents_keyboard(
    items: list[str], lang: str = "ru",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for i, addr in enumerate(items):
        rows.append([InlineKeyboardButton(
            text=_short_addr_btn(addr),
            callback_data=f"crypto:send_pick_recent:{i}",
        )])
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data="crypto:send_change_addr",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_send_addr_book_keyboard(
    items: list, lang: str = "ru", *, has_room: bool = True,
) -> InlineKeyboardMarkup:
    """items: list of AddressBook entries (id, address, label).

    Layout: одна запись в ряду (имя/адрес слева, 🗑 справа).
    """
    rows: list[list[InlineKeyboardButton]] = []
    for entry in items:
        label = entry.label or _short_addr_btn(entry.address)
        rows.append([
            InlineKeyboardButton(
                text=label[:48],
                callback_data=f"crypto:send_pick_book:{entry.id}",
            ),
            InlineKeyboardButton(
                text="🗑",
                callback_data=f"crypto:book_del_ask:{entry.id}",
            ),
        ])
    if has_room:
        rows.append([InlineKeyboardButton(
            text=t("crypto.send.btn_book_add", lang),
            callback_data="crypto:book_add_pre",
        )])
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data="crypto:send_change_addr",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_book_delete_confirm_keyboard(
    entry_id: int, lang: str = "ru",
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=t("crypto.book.del_yes", lang),
                callback_data=f"crypto:book_del_yes:{entry_id}",
            ),
            InlineKeyboardButton(
                text=t("crypto.book.del_no", lang),
                callback_data="crypto:send_addr_book",
            ),
        ],
    ])


def crypto_send_addr_own_keyboard(
    items: list, current_account_id: int | None, lang: str = "ru",
) -> InlineKeyboardMarkup:
    """items: list of Account rows (own TON wallets except current)."""
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for acc in items:
        if current_account_id is not None and acc.id == current_account_id:
            continue
        label = (acc.display_name or "")[:32] or _short_addr_btn(acc.external_ref or "")
        pair.append(InlineKeyboardButton(
            text=label,
            callback_data=f"crypto:send_pick_own:{acc.id}",
        ))
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([InlineKeyboardButton(
        text=t("back", lang), callback_data="crypto:send_change_addr",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_book_back_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text=t("crypto.send.btn_open_wallet", lang),
            callback_data="crypto:send_open_wallet",
        ),
    ]])


def crypto_send_confirm_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text=t("crypto.send.btn_confirm", lang),
                callback_data="crypto:send_confirm",
            ),
            InlineKeyboardButton(
                text=t("crypto.send.btn_cancel", lang),
                callback_data="crypto:send_cancel",
            ),
        ],
        [InlineKeyboardButton(
            text=t("crypto.send.btn_add_memo", lang),
            callback_data="crypto:send_memo",
        )],
        [InlineKeyboardButton(
            text=t("crypto.send.btn_change_addr", lang),
            callback_data="crypto:send_change_addr",
        )],
        [InlineKeyboardButton(text=t("back", lang), callback_data="crypto:refresh")],
    ])


def crypto_send_memo_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t("back", lang), callback_data="crypto:send_change_addr")],
    ])


def crypto_send_processing_keyboard(
    lang: str = "ru", *, add_book_btn: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if add_book_btn:
        rows.append([InlineKeyboardButton(
            text=t("crypto.send.btn_book_add_after", lang),
            callback_data="crypto:book_add_after",
        )])
    rows.append([InlineKeyboardButton(
        text=t("crypto.send.btn_open_wallet", lang),
        callback_data="crypto:send_open_wallet",
    )])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_create_success_keyboard(lang: str = "ru", *, seed: str = "") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if seed:
        rows.append([
            InlineKeyboardButton(
                text=t("crypto.create.copy_btn", lang),
                copy_text=CopyTextButton(text=seed),
            )
        ])
    rows.append([
        InlineKeyboardButton(text=t("crypto.create.to_wallet_btn", lang), callback_data="crypto:refresh")
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_info_with_copy_keyboard(lang: str = "ru", *, seed: str = "") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if seed:
        rows.append([
            InlineKeyboardButton(
                text=t("crypto.create.copy_btn", lang),
                copy_text=CopyTextButton(text=seed),
            )
        ])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="crypto:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_empty_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t("crypto.new.create_btn", lang), callback_data="crypto:new_create")],
            [InlineKeyboardButton(text=t("crypto.new.import_btn", lang), callback_data="crypto:new_import")],
            [InlineKeyboardButton(text=t("back", lang), callback_data="menu:home")],
        ]
    )


def crypto_display_mode_keyboard(
    current_mode: str, lang: str = "ru"
) -> InlineKeyboardMarkup:
    modes = [
        ("all", "crypto.display.all"),
        ("min1usd", "crypto.display.min1usd"),
    ]
    rows = [
        [
            InlineKeyboardButton(
                text=t(label_key, lang),
                callback_data=f"crypto:display_set:{mode}",
                style="success" if current_mode == mode else None,
            )
        ]
        for mode, label_key in modes
    ]
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="crypto:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def crypto_unlink_confirm_keyboard(lang: str = "ru") -> InlineKeyboardMarkup:
    yes = InlineKeyboardButton(text=t("int.unlink_yes", lang), callback_data="crypto:unlink_yes")
    no = InlineKeyboardButton(text=t("int.unlink_no", lang), callback_data="crypto:settings")
    row = [yes, no]
    random.shuffle(row)
    return InlineKeyboardMarkup(inline_keyboard=[row])


def crypto_rename_keyboard(
    lang: str = "ru", *, has_custom: bool = False
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if has_custom:
        rows.append([
            InlineKeyboardButton(
                text=t("crypto.rename_clear_btn", lang),
                callback_data="crypto:rename_clear",
            )
        ])
    rows.append([InlineKeyboardButton(text=t("back", lang), callback_data="crypto:settings")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
