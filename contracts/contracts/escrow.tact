import "@stdlib/deploy";

// ===========================================================================
// Per-trade P2P escrow for Segment (@SegmnBot).
//
// One contract instance per P2P trade. Deployed deterministically from the
// trade parameters (tradeId + parties + asset), so the backend can compute the
// address up front and verify funding on-chain before activating the trade.
//
// Funds sit in THIS contract's logic (native TON on its own balance, or a
// jetton balance on the contract's own jetton wallet) — never pooled on a
// shared hot wallet. Every movement is an explicit on-chain op.
//
// Control model (see plan): the bot is the single `controller` (arbiter). It
// signs release/refund/resolve on behalf of the flow. This is NOT a
// cryptographic 2-of-3 (the bot holds all keys) — the win here is fund
// isolation + auditable on-chain settlement, not non-custody.
//
// Fee model: seller deposits `amount + fee`, buyer receives exactly `amount`,
// `fee = amount * feeBps / 10000` goes to `feeWallet`.
// ===========================================================================

// --- Jetton standard (TEP-74) messages we interact with ---
message(0x0f8a7ea5) JettonTransfer {
    queryId: Int as uint64;
    amount: Int as coins;
    destination: Address;
    responseDestination: Address?;
    customPayload: Cell?;
    forwardTonAmount: Int as coins;
    forwardPayload: Slice as remaining;
}

message(0x7362d09c) JettonTransferNotification {
    queryId: Int as uint64;
    amount: Int as coins;
    sender: Address;
    forwardPayload: Slice as remaining;
}

// --- Controller ops ---
message(0x9a01) Release {
    queryId: Int as uint64;
}
message(0x9a02) Refund {
    queryId: Int as uint64;
}
message(0x9a03) Resolve {
    queryId: Int as uint64;
    toBuyer: Bool;
}
// Controller fixes THIS contract's own jetton wallet address (jetton mode).
// Computed off-chain as master.get_wallet_address(escrowAddress); set once,
// before funding. This closes the "wrong jetton" risk: only transfers from
// this exact wallet count as funding.
message(0x9a04) SetJettonWallet {
    queryId: Int as uint64;
    wallet: Address;
}

// Status codes for the get-method.
const STATUS_INIT: Int = 0;
const STATUS_FUNDED: Int = 1;
const STATUS_SETTLED: Int = 2;

// Gas kept for jetton transfer legs (forward + wallet deploy of recipient).
const JETTON_FWD_TON: Int = ton("0.05");

contract Escrow with Deployable {
    controller: Address;      // bot arbiter wallet — the only op sender allowed
    buyer: Address;           // receives crypto on release
    seller: Address;          // funds the escrow; receives crypto on refund
    feeWallet: Address;       // receives the service fee
    tradeId: Int as uint64;   // uniqueness → distinct address per trade
    feeBps: Int as uint16;    // service fee, basis points (100 = 1%)
    amount: Int as coins;     // net amount the buyer must receive (raw units)
    isTon: Bool;              // true = native TON escrow, false = jetton
    jettonMaster: Address?;   // jetton master (jetton mode only); part of address
    jettonWallet: Address?;   // THIS contract's jetton wallet, fixed post-deploy

    funded: Bool;             // deposit observed on-chain
    settled: Bool;            // release/refund already executed (idempotency)
    depositedJetton: Int as coins; // jetton units actually received (refund exactness)

    init(
        controller: Address,
        buyer: Address,
        seller: Address,
        feeWallet: Address,
        tradeId: Int,
        feeBps: Int,
        amount: Int,
        isTon: Bool,
        jettonMaster: Address?,
    ) {
        self.controller = controller;
        self.buyer = buyer;
        self.seller = seller;
        self.feeWallet = feeWallet;
        self.tradeId = tradeId;
        self.feeBps = feeBps;
        self.amount = amount;
        self.isTon = isTon;
        self.jettonMaster = jettonMaster;
        self.jettonWallet = null;
        self.funded = false;
        self.settled = false;
        self.depositedJetton = 0;
    }

    // Plain TON top-up = funding (TON mode). Accept quietly and mark funded
    // once the balance covers amount + fee.
    receive() {
        if (self.isTon && !self.settled) {
            let need: Int = self.amount + self.feeAmount();
            if (myBalance() >= need) {
                self.funded = true;
            }
        }
    }

    // Jetton funding: our jetton wallet forwards a transfer notification here.
    receive(msg: JettonTransferNotification) {
        // Only our own jetton wallet may fund this escrow.
        let jw: Address = self.jettonWallet!!;
        require(sender() == jw, "escrow: wrong jetton wallet");
        require(!self.settled, "escrow: settled");
        self.depositedJetton = self.depositedJetton + msg.amount;
        if (self.depositedJetton >= self.amount + self.feeAmount()) {
            self.funded = true;
        }
    }

    receive(msg: SetJettonWallet) {
        self.requireController();
        require(!self.isTon, "escrow: ton mode");
        require(self.jettonWallet == null, "escrow: wallet already set");
        self.jettonWallet = msg.wallet;
    }

    receive(msg: Release) {
        self.requireController();
        require(!self.settled, "escrow: settled");
        self.settled = true;
        self.payoutBuyer(msg.queryId);
    }

    receive(msg: Refund) {
        self.requireController();
        require(!self.settled, "escrow: settled");
        self.settled = true;
        self.payoutSeller(msg.queryId);
    }

    receive(msg: Resolve) {
        self.requireController();
        require(!self.settled, "escrow: settled");
        self.settled = true;
        if (msg.toBuyer) {
            self.payoutBuyer(msg.queryId);
        } else {
            self.payoutSeller(msg.queryId);
        }
    }

    // --- internals ---

    fun requireController() {
        require(sender() == self.controller, "escrow: not controller");
    }

    fun feeAmount(): Int {
        return self.amount * self.feeBps / 10000;
    }

    // Buyer gets `amount`, feeWallet gets `fee`, leftover gas dust → seller.
    fun payoutBuyer(queryId: Int) {
        let fee: Int = self.feeAmount();
        if (self.isTon) {
            send(SendParameters{
                to: self.buyer,
                value: self.amount,
                mode: SendPayGasSeparately,
                bounce: false,
            });
            if (fee > 0) {
                send(SendParameters{
                    to: self.feeWallet,
                    value: fee,
                    mode: SendPayGasSeparately | SendIgnoreErrors,
                    bounce: false,
                });
            }
            // Sweep remaining gas dust back to the seller and close out.
            send(SendParameters{
                to: self.seller,
                value: 0,
                mode: SendRemainingBalance | SendIgnoreErrors,
                bounce: false,
            });
        } else {
            self.sendJetton(self.buyer, self.amount, queryId, false);
            if (fee > 0) {
                self.sendJetton(self.feeWallet, fee, queryId, true);
            }
            self.sweepTonToSeller();
        }
    }

    // Full deposit back to the seller (no fee on refund/cancel).
    fun payoutSeller(queryId: Int) {
        if (self.isTon) {
            send(SendParameters{
                to: self.seller,
                value: 0,
                mode: SendRemainingBalance | SendIgnoreErrors,
                bounce: false,
            });
        } else {
            self.sendJetton(self.seller, self.depositedJetton, queryId, false);
            self.sweepTonToSeller();
        }
    }

    fun sendJetton(to: Address, jettonAmount: Int, queryId: Int, ignoreErrors: Bool) {
        let jw: Address = self.jettonWallet!!;
        let mode: Int = SendPayGasSeparately;
        if (ignoreErrors) {
            mode = SendPayGasSeparately | SendIgnoreErrors;
        }
        send(SendParameters{
            to: jw,
            value: JETTON_FWD_TON + ton("0.02"),
            mode: mode,
            bounce: false,
            body: JettonTransfer{
                queryId: queryId,
                amount: jettonAmount,
                destination: to,
                responseDestination: self.seller,
                customPayload: null,
                forwardTonAmount: 1, // 1 nanoton so recipient gets a notification
                forwardPayload: emptySlice(),
            }.toCell(),
        });
    }

    fun sweepTonToSeller() {
        send(SendParameters{
            to: self.seller,
            value: 0,
            mode: SendRemainingBalance | SendIgnoreErrors,
            bounce: false,
        });
    }

    // --- getters ---

    get fun status(): Int {
        if (self.settled) {
            return STATUS_SETTLED;
        }
        if (self.funded) {
            return STATUS_FUNDED;
        }
        return STATUS_INIT;
    }

    get fun info(): EscrowInfo {
        return EscrowInfo{
            controller: self.controller,
            buyer: self.buyer,
            seller: self.seller,
            feeWallet: self.feeWallet,
            tradeId: self.tradeId,
            feeBps: self.feeBps,
            amount: self.amount,
            isTon: self.isTon,
            jettonMaster: self.jettonMaster,
            jettonWallet: self.jettonWallet,
            funded: self.funded,
            settled: self.settled,
            depositedJetton: self.depositedJetton,
        };
    }
}

struct EscrowInfo {
    controller: Address;
    buyer: Address;
    seller: Address;
    feeWallet: Address;
    tradeId: Int;
    feeBps: Int;
    amount: Int;
    isTon: Bool;
    jettonMaster: Address?;
    jettonWallet: Address?;
    funded: Bool;
    settled: Bool;
    depositedJetton: Int;
}
