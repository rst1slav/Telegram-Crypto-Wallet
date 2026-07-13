import { Address, toNano } from '@ton/core';
import { Escrow } from '../build/Escrow/tact_Escrow';

// Reference vector for the Python backend's address/data-cell construction.
// Run: npx jest _addr — copy the printed values into the Python parity test.
const A = 'UQCtzdgIU-KmAY62L3Sis-EjHExNNTtmyeeQbTt7GCAZGfNx';

it('prints a reference escrow address (TON mode)', async () => {
    const c = await Escrow.fromInit(
        Address.parse(A), // controller
        Address.parse(A), // buyer
        Address.parse(A), // seller
        Address.parse(A), // feeWallet
        12345n,
        100n,
        toNano('1'),
        true,
        null,
    );
    // eslint-disable-next-line no-console
    console.log('REF_TON_ADDRESS=' + c.address.toString({ bounceable: true, testOnly: false }));
    console.log('REF_TON_ADDRESS_RAW=' + c.address.toRawString());
    expect(c.address).toBeTruthy();
});

it('prints a reference escrow address (jetton mode)', async () => {
    const master = 'EQCxE6mUtQJKFnGfaROTKOt1lZbDiiX1kCixRv7Nw2Id_sDs';
    const c = await Escrow.fromInit(
        Address.parse(A),
        Address.parse(A),
        Address.parse(A),
        Address.parse(A),
        999n,
        100n,
        1000000n,
        false,
        Address.parse(master),
    );
    console.log('REF_JETTON_ADDRESS_RAW=' + c.address.toRawString());
    expect(c.address).toBeTruthy();
});
