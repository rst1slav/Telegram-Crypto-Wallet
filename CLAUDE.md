# CLAUDE.md

Guidance for working in this repository. Keep it secret-free — no tokens, seeds,
server IPs or SSH details belong in this file.

## What this is

**Segment** (`@SegmnBot`) — a non-custodial TON cryptocurrency wallet that lives
entirely inside Telegram. Built on **aiogram 3** + **SQLAlchemy 2 (async)** +
**FastAPI** (card hosting), talking to TON via **TonAPI** and **tonutils**.

Threaded Mode is enabled in @BotFather, so the private chat with the bot behaves
like a forum: **each forum topic = one wallet**. On first `/start` a wallet is
auto-created and bound to an auto-created topic.

## Stack

Python 3.12 · aiogram 3.x · SQLAlchemy 2 (async) · FastAPI/uvicorn · httpx ·
apscheduler · Pillow · matplotlib · tonutils 2.x (WalletV5R1) · tonsdk ·
ton-core · pytoniq-core · bip_utils · cryptography (Fernet) · qrcode.

DB: **PostgreSQL 16** (`DATABASE_URL`). New tables are created by
`Base.metadata.create_all()` on startup; lightweight column adds live in
`app/main.py::_PENDING_COLUMN_MIGRATIONS`. No Alembic in the hot path.

## Layout

```
app/
├── main.py              # init_db (create_all + column migrations) + run_bot (polling | webhook)
├── config.py            # pydantic Settings (loads .env): bot_token, database_url, ton_api_*, webhook_*, …
├── web.py               # FastAPI: card upload/hosting (/upload, /c/<id>, /i/<id>.png) + /income.csv
├── localization.py      # t.KEY / t.lang(code).KEY / t("key", lang); languages/*.toml (ru/en/uk)
├── i18n.py, i18n_keys.py
├── db/{models.py, session.py, base.py}
├── bot/
│   ├── main.py          # create_dispatcher (middlewares + routers), create_bot (ThrottleMiddleware)
│   ├── panel.py         # single-message UI panel per (chat,user,thread); push_text/photo_panel; ack()
│   ├── throttle.py      # global outgoing-call pacer + priority queue + FloodWait retry
│   ├── keyboards.py, cards.py (Pillow cards + inline icons), pending_state.py
│   └── handlers/        # topics, transactions, profile, settings, history, cheques,
│                          invoices, subscriptions, swap, p2p, p2p_ads, p2p_market,
│                          p2p_settings, p2p_trades
├── services/            # ton_service, send_service, swap_service, cheque_service,
│                          invoice_service, sub_service, p2p_service, p2p_escrow_service,
│                          p2p_rate_service, referral_service, fee_ledger_service,
│                          ledger_service, fx_service, card_service,
│                          qr_service, report_service, notification_service,
│                          history_service, tonapi_pool, wallet_derive, security
└── workers/{scheduler.py, ton_stream.py}
```

## Middleware order (app/bot/main.py)

`PrivateOnly` → `Lang` (sets ContextVar lang for `t.KEY`) →
`TopicRecovery` (background topic restore on any update) → `ThreadContext`
(message_thread_id → ContextVar, used by `push_*_panel`) → `CancelPending` →
routers. Outgoing calls additionally pass through `ThrottleMiddleware` on the
bot session.

## Key concepts

- **Topics = wallets.** `Account.topic_id` = forum `message_thread_id` (NULL =
  global wallet). `topics.py` handles forum_topic_created/edited/closed/deleted,
  the free-topic seed auto-import, and the orphan (re-seed) flow.
- **Single panel per (chat, user, thread).** `panel.py` edits one message in
  place; `ack()` clears the inline-button spinner in the background (don't
  `await callback.answer()` for a plain spinner-clear — use `ack(callback)`).
- **Primary wallet.** Exactly one `Account.is_favorite=True`; cheque payouts and
  referral payouts target it.
- **TonAPI key pool** (`tonapi_pool.py`): round-robin over `TON_API_KEYS` with
  60s cooldown on 429. `next_key()` returns None when all keys are cooling.

## Features

- **Wallets:** create/import (seed), send (coin → amount → address → memo →
  confirm), receive, swap (DeDust), multi-wallet, per-coin display.
- **Cheques:** treasury-backed, optimistic UI, inline-mode creation, activation
  via `/start cheque_<slug>`, limits (premium/referral/password/subscription).
- **Invoices:** direct payer→creator transfer, `/start invoice_<slug>`.
- **Subscriptions:** paid channel/group access, tariffs, auto-renew, offers.
- **P2P market:** ads, deals with on-chain escrow, reviews/rating, blacklist.
- **Referrals:** deeplink `?start=ref<code>`, pending USD, withdraw to primary.
- **Notifications:** 3-state per-category toggles.
- **Income tracking** (`fee_ledger`): see below.

## Fees (sources of revenue)

| Source | Fee | Code |
|---|---|---|
| Send | 0.6% (`same`) / 0.5% (`ton`), min $0.05, cap $0.20 | `profile.py` (`SEND_FEE_*`) |
| Swap | 0.7% → 0.6% (≥$100) → 0.5% (≥$1000), min $0.10 | `swap_service.py` |
| Invoice | 0.5%, no threshold | `invoice_service.py` (`INVOICE_FEE_PCT`) |
| Subscription | 3% | `sub_service.py` (`SUB_FEE_PCT`) |
| P2P | 1% on sell, 0% on buy | `p2p_service.py` (`P2P_SELL_FEE_PCT`) |

Send/swap/invoice fees go to the FEE wallet (a fee-leg on each tx); P2P fee stays
on the escrow wallet. **Referral shares of the fee:** send 30% / P2P 20% /
invoice 15% / swap 15% (`referral_service.py`); subscription referral % is set
per-tariff by the channel owner.

## Income/expense analytics (`fee_ledger`)

- `FeeLedger` table + `app/services/fee_ledger_service.py` (`income()` /
  `expense()`, own transaction, never raises — analytics must not break ops).
- Recorded at each operation's success point: income for send/swap/invoice/
  subscription (incl. renewal)/p2p; expense for referral payouts and gas-sponsor
  topups (TON→USD).
- `GET /income.csv?token=…&year=YYYY` (app/web.py) aggregates by category ×
  month for Google Sheets `=IMPORTDATA(...)`. Token via `INCOME_TOKEN` env.
  Data accrues forward only.

## Workers

- `scheduler.py`: periodic account sync + deposit notify loop (interval scales
  with TonAPI tier/keys); cheque-payout reconciliation; cache pruning.
- `ton_stream.py`: realtime deposit detection via TonAPI SSE (falls back to the
  poller when SSE is unavailable).

## Running / deploy

- Settings come from `.env` (see `app/config.py` for the variable names —
  `BOT_TOKEN`, `DATABASE_URL`, `TON_API_KEYS`, `ENCRYPTION_KEY`, `USE_WEBHOOK`,
  `WEBHOOK_*`, `INCOME_TOKEN`, plus treasury/escrow/gas-sponsor seeds & the
  referral payout seed). **Never commit `.env` or any seed/token.**
- Two systemd units in production: the bot (long-polling by default;
  `USE_WEBHOOK=true` switches to an aiohttp webhook) and the FastAPI card-web
  service. Deploy = `git pull` + restart the unit(s).
- Bot run modes live in `app/main.py::run_bot`. Webhook is single-worker; the
  default is polling.

## Gotchas

- **CRLF noise:** several files perpetually show as modified due to LF↔CRLF only.
  Stage *specific* files you actually edited; don't `git add .`. Check
  `git diff --stat` — content-less changes are EOL only.
- **File truncation:** an external tool occasionally truncates large files
  (e.g. `models.py`, `profile.py`) — a `git diff --stat` showing large deletions
  you didn't make is corruption. Restore with `git checkout HEAD -- <file>` and
  re-apply your edit; never commit the truncation.
- **`ack` collisions:** some p2p handlers define a *local* `async def ack()`.
  `panel.ack(callback)` (module-level) is the background spinner-clear; don't
  conflate them.
- New tables: just add the model — `create_all` creates it on next start. New
  columns need an entry in `_PENDING_COLUMN_MIGRATIONS`.
