# Segment — a TON crypto wallet that lives inside Telegram

Segment is a **non-custodial TON cryptocurrency wallet** implemented entirely as
a Telegram bot. Users create or import wallets, send/receive TON and jettons
(USDT, USDC, …), swap on DeDust, create shareable cheques and invoices, sell
paid subscriptions, and trade P2P with on-chain escrow — without ever leaving
their Telegram chat.

Because the bot runs in **Threaded Mode** (a BotFather setting), the private chat
behaves like a forum: **each forum topic is one wallet**. On first `/start` a
wallet is auto-created and bound to an auto-created topic.

> Non-custodial: private keys (seed phrases) are generated on the server,
> encrypted at rest (Fernet), and the funds are always the user's. There is no
> admin custody of balances.

---

## Features

- **Wallets** — create / import by seed phrase, multi-wallet, per-coin balances,
  send flow (coin → amount → address → memo → confirm), receive, QR.
- **Swap** — TON ↔ jettons via DeDust.
- **Cheques** — treasury-backed, optimistic UI, inline-mode creation, activation
  via deep link (`?start=cheque_<slug>`), optional limits (premium / referral /
  password / channel-subscription / boost).
- **Invoices** — direct payer → creator transfers (`?start=invoice_<slug>`).
- **Subscriptions** — paid channel/group access with tariffs and auto-renew.
- **P2P market** — ads, deals with on-chain smart-contract escrow, reviews and
  ratings, blacklist.
- **Referrals** — deep-link `?start=ref<code>`, pending USD balance, withdraw to
  the primary wallet.
- **Notifications** — 3-state per-category toggles, quiet hours.
- **Income analytics** — every fee is written to a `fee_ledger` table and can be
  exported as CSV for Google Sheets.

## Tech stack

Python 3.11+ · [aiogram 3](https://docs.aiogram.dev/) · SQLAlchemy 2 (async) ·
FastAPI + uvicorn (card image hosting) · httpx · APScheduler · Pillow /
matplotlib / cairosvg (card rendering) · cryptography (Fernet) · qrcode.

TON access via [TonAPI](https://tonapi.io) and
[tonutils](https://github.com/nessshon/tonutils) (WalletV5R1), plus tonsdk /
ton-core / pytoniq-core / bip_utils for key derivation.

**Database:** PostgreSQL 16 in production (SQLite works for local dev). Tables are
created by `Base.metadata.create_all()` on startup; incremental column additions
live in `app/main.py::_PENDING_COLUMN_MIGRATIONS` (no Alembic in the hot path).

## Repository layout

```
app/
├── main.py            # init_db (create_all + column migrations) + run_bot (polling | webhook)
├── config.py          # pydantic Settings, loaded from .env
├── web.py             # FastAPI: card upload/hosting + /income.csv export
├── localization.py    # t.KEY translation helper; languages/*.toml (ru/en/uk)
├── db/                # SQLAlchemy models, async session
├── bot/
│   ├── main.py        # dispatcher (middlewares + routers), bot factory
│   ├── panel.py       # single-message UI panel per (chat, user, thread)
│   ├── throttle.py    # global outgoing-call pacer + FloodWait retry
│   ├── keyboards.py, cards.py, ...
│   └── handlers/      # topics, transactions, profile, settings, history,
│                        cheques, invoices, subscriptions, swap, p2p*, ...
├── services/          # ton_service, send_service, swap_service, cheque_service,
│                        invoice_service, sub_service, p2p_*, referral_service,
│                        fee_ledger_service, ...
└── workers/           # scheduler.py (sync + deposit notify), ton_stream.py (SSE)
```

### Key concepts

- **Topics = wallets.** `Account.topic_id` is the forum `message_thread_id`
  (NULL = global wallet).
- **One panel per (chat, user, thread).** `panel.py` edits a single message in
  place instead of spamming the chat.
- **Primary wallet.** Exactly one `Account.is_favorite = True`; cheque and
  referral payouts target it.
- **TonAPI key pool** (`tonapi_pool.py`): round-robins over `TON_API_KEYS` with a
  60 s cooldown on HTTP 429.

## Getting started

### 1. Prerequisites

- Python 3.11+
- A Telegram bot token from [@BotFather](https://t.me/BotFather) with
  **Threaded Mode enabled**
- (Production) PostgreSQL 16 and one or more free
  [TonAPI](https://tonconsole.com) keys

### 2. Install

```bash
git clone <your-fork-url> segment && cd segment
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e .
```

### 3. Configure

```bash
cp .env.example .env
# then edit .env — at minimum set BOT_TOKEN
```

Important variables (see `.env.example` and `app/config.py` for the full list):

| Variable | Purpose |
|---|---|
| `BOT_TOKEN` | Telegram bot token (required) |
| `DATABASE_URL` | Postgres DSN; empty → local SQLite `money_bot.db` |
| `ENCRYPTION_KEY` | Fernet key for encrypting seeds; empty → auto-generated at `.secrets/fernet.key` |
| `TON_API_KEYS` | Comma-separated TonAPI keys (round-robined) |
| `PUBLIC_BASE_URL` | Public URL of the card-web service (for card link previews) |
| `SUPPORT_URL` | Support contact shown on error screens |
| `USE_WEBHOOK` / `WEBHOOK_*` | Switch from long-polling to webhook |
| `INCOME_TOKEN` | Token guarding the `/income.csv` export |
| treasury / escrow / gas-sponsor / referral-payout seeds | Feature wallets — see `.env.example` |

**Never commit `.env`, `.secrets/`, or any seed/token** — they are git-ignored.

### 4. Run

```bash
# Telegram bot (long-polling by default)
python -m app.main

# Card-hosting web service (separate process)
uvicorn app.web:app --host 0.0.0.0 --port 8080
```

In production both run as separate systemd units. Deploy = `git pull` + restart
the unit(s).

## Fees

Segment charges configurable fees on money-moving operations (send, swap,
invoice, subscription, P2P), with per-source referral revenue sharing. The
exact percentages live in the respective service modules
(`profile.py`, `swap_service.py`, `invoice_service.py`, `sub_service.py`,
`p2p_service.py`) and `referral_service.py`. Set them to `0` if you want a
fee-free fork.

## Notes for forkers

- This code originally powered the bot **@SegmnBot**. The bot username and
  card-host domain appear in a few deep-link builders (search the code for
  `SegmnBot`) — replace them with your own bot's username, or wire them to
  `bot.get_me()`.
- The project auto-creates DB tables on startup; for a fresh deployment just
  point `DATABASE_URL` at an empty database.
- There is no admin ban/moderation subsystem in this release.

## Disclaimer

This software is provided **as is**, without warranty of any kind. It handles
real cryptocurrency and private keys — review the code, run on testnet-style
funds first, and operate at your own risk. Nothing here is financial advice.

## License

Released under the [MIT License](LICENSE). Change it to whatever suits your fork.
