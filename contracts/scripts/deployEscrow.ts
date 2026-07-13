import { Address, toNano } from '@ton/core';
import { Escrow } from '../build/Escrow/tact_Escrow';
import { NetworkProvider } from '@ton/blueprint';

// Manual testnet smoke-deploy of ONE escrow instance. Production deploys are
// done by the Python backend (per trade); this is only for hands-on
// verification. Edit the params below, then:
//   npx blueprint run deployEscrow --testnet
export async function run(provider: NetworkProvider) {
    const me = provider.sender().address!;

    const escrow = provider.open(
        await Escrow.fromInit(
            me,           // controller (your wallet)
            me,           // buyer  (self, for a smoke test)
            me,           // seller (self)
            me,           // feeWallet (self)
            BigInt(Date.now()), // tradeId — unique
            100n,         // feeBps = 1%
            toNano('0.5'),// amount (net to buyer)
            true,         // isTon
            null,         // jettonMaster (TON mode)
        ),
    );

    await escrow.send(
        provider.sender(),
        { value: toNano('0.05') },
        { $$type: 'Deploy', queryId: 0n },
    );

    await provider.waitForDeploy(escrow.address);
    console.log('Escrow deployed at', escrow.address.toString());
    console.log('status =', await escrow.getStatus());
}
