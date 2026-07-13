# Segment P2P escrow contract

Per-trade on-chain escrow for the P2P market (see repo root `CLAUDE.md` and the
plan `.claude/plans/elegant-crunching-robin.md`). One contract instance per
trade holds the funds in its own logic (native TON on its balance, or a jetton
balance on the contract's own jetton wallet) instead of pooling everything on a
shared hot wallet.

## Layout

- `contracts/escrow.tact` — the contract.
- `wrappers/Escrow.compile.ts` — Blueprint compile descriptor (Tact).
- `tests/EscrowTon.spec.ts` — native-TON lifecycle tests.
- `tests/EscrowJetton.spec.ts` — jetton lifecycle tests (jetton wallet mocked
  by a treasury; the real jetton is exercised on testnet).
- `build/Escrow/` — compiler output (`tact_Escrow.code.boc`, wrapper, abi).

## Build & test

```bash
cd contracts
npm install
npx blueprint build Escrow     # -> build/Escrow/tact_Escrow.code.boc
npx jest                       # 12 tests (TON + jetton)
```

## Control model

The bot is the single `controller` (arbiter). Only it may send `Release`,
`Refund`, `Resolve`, `SetJettonWallet`. This is NOT cryptographic 2-of-3 (the
bot holds all keys) — the win is fund isolation + auditable on-chain
settlement, not non-custody. See the plan's "Честное ограничение" note.

## Fee model

Seller deposits `amount + fee`; buyer receives exactly `amount`;
`fee = amount * feeBps / 10000` goes to `feeWallet`. Refund returns the full
deposit to the seller (no fee).

## Message opcodes

| Op | Opcode | Sender | Effect |
|---|---|---|---|
| `JettonTransferNotification` | `0x7362d09c` | escrow's jetton wallet | marks funded (jetton mode) |
| `Release` | `0x9a01` | controller | amount→buyer, fee→feeWallet |
| `Refund` | `0x9a02` | controller | full deposit→seller |
| `Resolve` | `0x9a03` | controller | `toBuyer` ? release : refund |
| `SetJettonWallet` | `0x9a04` | controller | fixes escrow's own jetton wallet (once) |
| (empty body) | — | anyone | TON top-up = funding (TON mode) |

Get-methods: `status()` → 0 init / 1 funded / 2 settled; `info()` → full state.

## StateInit for the Python backend (Phase 2)

The backend recomputes the per-trade address and builds the deploy StateInit in
Python (pytoniq-core), matching Tact's init-data layout exactly:

- **code**: load from `build/Escrow/tact_Escrow.code.boc` (constant).
- **data** cell:
  - `store_uint(0, 1)` — Tact lazy-init flag (leading zero bit)
  - root cell: `controller`, `buyer`, `seller` (addresses), then **ref** →
    - cell B: `feeWallet` (address), `tradeId` (int 257), `feeBps` (int 257),
      then **ref** →
      - cell C: `amount` (int 257), `isTon` (1 bit), `jettonMaster` (address;
        `addr_none` when TON mode)

Address = standard StateInit hash. `tradeId` (+ all init fields) make the
address unique per trade, so the backend can compute it up front and verify
funding on-chain before activating the trade.

### Jetton mode ordering (backend)

1. Compute escrow address from init (with `jettonMaster`, `isTon=false`).
2. Deploy escrow (controller pays deploy gas + a jetton-leg gas budget).
3. Compute `escrowJettonWallet = jettonMaster.get_wallet_address(escrowAddr)`.
4. Controller sends `SetJettonWallet(escrowJettonWallet)`.
5. Seller sends jettons to `escrowAddr` (their jetton wallet routes to the
   escrow's jetton wallet → `JettonTransferNotification` → funded).
6. `Release` / `Refund` / `Resolve` as usual.
