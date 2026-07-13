import { Blockchain, SandboxContract, TreasuryContract } from '@ton/sandbox';
import { Address, toNano } from '@ton/core';
import { Escrow } from '../build/Escrow/tact_Escrow';
import '@ton/test-utils';

// Status codes mirror the contract constants.
const STATUS_INIT = 0n;
const STATUS_FUNDED = 1n;
const STATUS_SETTLED = 2n;

const AMOUNT = toNano('10');      // net to buyer
const FEE_BPS = 100n;            // 1%
const FEE = (AMOUNT * FEE_BPS) / 10000n; // 0.1 TON
const DEPOSIT = AMOUNT + FEE;    // seller deposits amount + fee

describe('Escrow (TON path)', () => {
    let blockchain: Blockchain;
    let controller: SandboxContract<TreasuryContract>;
    let buyer: SandboxContract<TreasuryContract>;
    let seller: SandboxContract<TreasuryContract>;
    let feeWallet: SandboxContract<TreasuryContract>;
    let escrow: SandboxContract<Escrow>;

    const deployAndFund = async () => {
        escrow = blockchain.openContract(
            await Escrow.fromInit(
                controller.address,
                buyer.address,
                seller.address,
                feeWallet.address,
                1n, // tradeId
                FEE_BPS,
                AMOUNT,
                true, // isTon
                null, // jettonWallet
            ),
        );
        // 1) Deploy (seller pays a small deploy value).
        const dep = await escrow.send(
            seller.getSender(),
            { value: toNano('0.1') },
            { $$type: 'Deploy', queryId: 0n },
        );
        expect(dep.transactions).toHaveTransaction({
            to: escrow.address,
            deploy: true,
            success: true,
        });
        // 2) Fund: plain TON transfer (empty body) of amount + fee + gas.
        //    The empty-body receiver flips `funded` once the balance covers it.
        const fund = await escrow.send(
            seller.getSender(),
            { value: DEPOSIT + toNano('0.1') },
            null,
        );
        expect(fund.transactions).toHaveTransaction({
            from: seller.address,
            to: escrow.address,
            success: true,
        });
    };

    beforeEach(async () => {
        blockchain = await Blockchain.create();
        controller = await blockchain.treasury('controller');
        buyer = await blockchain.treasury('buyer');
        seller = await blockchain.treasury('seller');
        feeWallet = await blockchain.treasury('feeWallet');
    });

    it('is funded after the seller deposits amount + fee', async () => {
        await deployAndFund();
        expect(await escrow.getStatus()).toBe(STATUS_FUNDED);
    });

    it('release sends net amount to buyer and fee to feeWallet', async () => {
        await deployAndFund();
        const res = await escrow.send(
            controller.getSender(),
            { value: toNano('0.05') },
            { $$type: 'Release', queryId: 0n },
        );
        // Buyer receives exactly AMOUNT.
        expect(res.transactions).toHaveTransaction({
            from: escrow.address,
            to: buyer.address,
            value: AMOUNT,
            success: true,
        });
        // feeWallet receives the fee.
        expect(res.transactions).toHaveTransaction({
            from: escrow.address,
            to: feeWallet.address,
            value: FEE,
            success: true,
        });
        expect(await escrow.getStatus()).toBe(STATUS_SETTLED);
    });

    it('refund returns the whole balance to the seller (no fee)', async () => {
        await deployAndFund();
        const res = await escrow.send(
            controller.getSender(),
            { value: toNano('0.05') },
            { $$type: 'Refund', queryId: 0n },
        );
        expect(res.transactions).toHaveTransaction({
            from: escrow.address,
            to: seller.address,
            success: true,
        });
        // Buyer and feeWallet get nothing on refund.
        expect(res.transactions).not.toHaveTransaction({
            from: escrow.address,
            to: buyer.address,
        });
        expect(res.transactions).not.toHaveTransaction({
            from: escrow.address,
            to: feeWallet.address,
        });
        expect(await escrow.getStatus()).toBe(STATUS_SETTLED);
    });

    it('resolve(toBuyer=true) pays the buyer', async () => {
        await deployAndFund();
        const res = await escrow.send(
            controller.getSender(),
            { value: toNano('0.05') },
            { $$type: 'Resolve', queryId: 0n, toBuyer: true },
        );
        expect(res.transactions).toHaveTransaction({
            from: escrow.address,
            to: buyer.address,
            value: AMOUNT,
            success: true,
        });
        expect(await escrow.getStatus()).toBe(STATUS_SETTLED);
    });

    it('resolve(toBuyer=false) refunds the seller', async () => {
        await deployAndFund();
        const res = await escrow.send(
            controller.getSender(),
            { value: toNano('0.05') },
            { $$type: 'Resolve', queryId: 0n, toBuyer: false },
        );
        expect(res.transactions).toHaveTransaction({
            from: escrow.address,
            to: seller.address,
            success: true,
        });
        expect(await escrow.getStatus()).toBe(STATUS_SETTLED);
    });

    it('rejects ops from a non-controller sender', async () => {
        await deployAndFund();
        const res = await escrow.send(
            buyer.getSender(),
            { value: toNano('0.05') },
            { $$type: 'Release', queryId: 0n },
        );
        expect(res.transactions).toHaveTransaction({
            from: buyer.address,
            to: escrow.address,
            success: false, // require(sender() == controller) aborts
        });
        // No payout happened; still funded.
        expect(await escrow.getStatus()).toBe(STATUS_FUNDED);
    });

    it('is idempotent: a second release is rejected (no double payout)', async () => {
        await deployAndFund();
        await escrow.send(
            controller.getSender(),
            { value: toNano('0.05') },
            { $$type: 'Release', queryId: 0n },
        );
        expect(await escrow.getStatus()).toBe(STATUS_SETTLED);
        const second = await escrow.send(
            controller.getSender(),
            { value: toNano('0.05') },
            { $$type: 'Release', queryId: 1n },
        );
        // Second release must not produce a buyer payout.
        expect(second.transactions).not.toHaveTransaction({
            from: escrow.address,
            to: buyer.address,
            value: AMOUNT,
        });
    });
});
