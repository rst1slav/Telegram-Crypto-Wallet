import { Blockchain, SandboxContract, TreasuryContract } from '@ton/sandbox';
import { Address, beginCell, Cell, toNano } from '@ton/core';
import { Escrow, loadJettonTransfer } from '../build/Escrow/tact_Escrow';
import '@ton/test-utils';

// Jetton-path unit tests. We DON'T deploy a real jetton here — the escrow only
// ever talks to its own jetton wallet (inbound JettonTransferNotification,
// outbound JettonTransfer). So a treasury acts as the mock jetton wallet; the
// real jetton is exercised on testnet in Phase 5.

const STATUS_INIT = 0n;
const STATUS_FUNDED = 1n;
const STATUS_SETTLED = 2n;

// Raw jetton units (e.g. USDT has 6 decimals; values here are arbitrary units).
const AMOUNT = 100_000_000n;                 // net to buyer
const FEE_BPS = 100n;                        // 1%
const FEE = (AMOUNT * FEE_BPS) / 10000n;     // 1_000_000
const DEPOSIT = AMOUNT + FEE;                // seller deposits amount + fee

// A dummy jetton master address (only used as part of the escrow address).
const JETTON_MASTER = Address.parse('EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs');

// Pull the JettonTransfer bodies that the escrow emitted toward its wallet.
function outgoingJettonTransfers(res: any, from: Address, to: Address) {
    const out: { destination: Address; amount: bigint }[] = [];
    for (const tx of res.transactions) {
        for (const m of tx.outMessages.values()) {
            if (!m.info || m.info.type !== 'internal') continue;
            if (!m.info.src?.equals(from) || !m.info.dest?.equals(to)) continue;
            const body: Cell = m.body;
            const slice = body.beginParse();
            if (slice.remainingBits < 32) continue;
            const op = slice.preloadUint(32);
            if (op !== 0x0f8a7ea5) continue; // JettonTransfer opcode
            const jt = loadJettonTransfer(body.beginParse());
            out.push({ destination: jt.destination, amount: jt.amount });
        }
    }
    return out;
}

describe('Escrow (jetton path)', () => {
    let blockchain: Blockchain;
    let controller: SandboxContract<TreasuryContract>;
    let buyer: SandboxContract<TreasuryContract>;
    let seller: SandboxContract<TreasuryContract>;
    let feeWallet: SandboxContract<TreasuryContract>;
    let jettonWallet: SandboxContract<TreasuryContract>; // mock: escrow's own wallet
    let escrow: SandboxContract<Escrow>;

    const deploy = async () => {
        escrow = blockchain.openContract(
            await Escrow.fromInit(
                controller.address,
                buyer.address,
                seller.address,
                feeWallet.address,
                7n, // tradeId
                FEE_BPS,
                AMOUNT,
                false, // isTon = jetton mode
                JETTON_MASTER,
            ),
        );
        await escrow.send(
            seller.getSender(),
            { value: toNano('0.3') }, // gas budget for later jetton legs
            { $$type: 'Deploy', queryId: 0n },
        );
    };

    const setWallet = async () =>
        escrow.send(
            controller.getSender(),
            { value: toNano('0.05') },
            { $$type: 'SetJettonWallet', queryId: 0n, wallet: jettonWallet.address },
        );

    const fund = async (amount: bigint) =>
        escrow.send(
            jettonWallet.getSender(),
            { value: toNano('0.05') },
            {
                $$type: 'JettonTransferNotification',
                queryId: 0n,
                amount,
                sender: seller.address,
                forwardPayload: beginCell().asSlice(),
            },
        );

    beforeEach(async () => {
        blockchain = await Blockchain.create();
        controller = await blockchain.treasury('controller');
        buyer = await blockchain.treasury('buyer');
        seller = await blockchain.treasury('seller');
        feeWallet = await blockchain.treasury('feeWallet');
        jettonWallet = await blockchain.treasury('jettonWallet');
    });

    it('controller sets the jetton wallet once', async () => {
        await deploy();
        const r = await setWallet();
        expect(r.transactions).toHaveTransaction({
            from: controller.address,
            to: escrow.address,
            success: true,
        });
        // Setting it twice must fail.
        const again = await escrow.send(
            controller.getSender(),
            { value: toNano('0.05') },
            { $$type: 'SetJettonWallet', queryId: 0n, wallet: buyer.address },
        );
        expect(again.transactions).toHaveTransaction({
            from: controller.address,
            to: escrow.address,
            success: false,
        });
    });

    it('funds only from the configured jetton wallet', async () => {
        await deploy();
        await setWallet();
        // A notification from a random sender must be rejected.
        const bad = await escrow.send(
            buyer.getSender(),
            { value: toNano('0.05') },
            {
                $$type: 'JettonTransferNotification',
                queryId: 0n,
                amount: DEPOSIT,
                sender: seller.address,
                forwardPayload: beginCell().asSlice(),
            },
        );
        expect(bad.transactions).toHaveTransaction({
            from: buyer.address,
            to: escrow.address,
            success: false,
        });
        expect(await escrow.getStatus()).toBe(STATUS_INIT);

        // The real jetton wallet funds it.
        await fund(DEPOSIT);
        expect(await escrow.getStatus()).toBe(STATUS_FUNDED);
    });

    it('release sends net to buyer and fee to feeWallet via the jetton wallet', async () => {
        await deploy();
        await setWallet();
        await fund(DEPOSIT);
        const res = await escrow.send(
            controller.getSender(),
            { value: toNano('0.1') },
            { $$type: 'Release', queryId: 0n },
        );
        const legs = outgoingJettonTransfers(res, escrow.address, jettonWallet.address);
        // Two legs: buyer (AMOUNT) + feeWallet (FEE).
        const buyerLeg = legs.find((l) => l.destination.equals(buyer.address));
        const feeLeg = legs.find((l) => l.destination.equals(feeWallet.address));
        expect(buyerLeg?.amount).toBe(AMOUNT);
        expect(feeLeg?.amount).toBe(FEE);
        expect(await escrow.getStatus()).toBe(STATUS_SETTLED);
    });

    it('refund returns the full deposited jetton amount to the seller', async () => {
        await deploy();
        await setWallet();
        await fund(DEPOSIT);
        const res = await escrow.send(
            controller.getSender(),
            { value: toNano('0.1') },
            { $$type: 'Refund', queryId: 0n },
        );
        const legs = outgoingJettonTransfers(res, escrow.address, jettonWallet.address);
        expect(legs).toHaveLength(1);
        expect(legs[0].destination.equals(seller.address)).toBe(true);
        expect(legs[0].amount).toBe(DEPOSIT);
        expect(await escrow.getStatus()).toBe(STATUS_SETTLED);
    });

    it('is idempotent: second release does not emit another payout', async () => {
        await deploy();
        await setWallet();
        await fund(DEPOSIT);
        await escrow.send(
            controller.getSender(),
            { value: toNano('0.1') },
            { $$type: 'Release', queryId: 0n },
        );
        const second = await escrow.send(
            controller.getSender(),
            { value: toNano('0.1') },
            { $$type: 'Release', queryId: 1n },
        );
        const legs = outgoingJettonTransfers(second, escrow.address, jettonWallet.address);
        expect(legs).toHaveLength(0);
    });
});
