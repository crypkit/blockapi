"""Jupiter limit orders: Trigger v1 (`limit_order_2`) and legacy LO v1.

An open order escrows the remaining input in its reserve token account, so the
order's `making_amount` is what the maker still owns (reserve balance equals it
on chain). Fills pay the maker directly, so there is no claimable output.
Expired orders keep their funds until cancelled and still count.

Trigger v2 is not covered: its orders live off-chain and funds sit in a
Privy-managed custodial vault that only an authenticated per-user API reveals.
"""

import attr

from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderContext,
    DecoderLayoutError,
    RawAccount,
    expect,
    item,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import anchor_discriminator
from blockapi.v2.api.solana_defi.rpc import SolanaRpc, memcmp
from blockapi.v2.models import AssetType, Pool, Protocol

TRIGGER_PROGRAM = 'j1o2qRpjcyUwEvwtcfhEQefh773ZgjxcVRry7LDqg5X'
LEGACY_PROGRAM = 'jupoNjAxXgZ4rjzxzPMP4oxduvQsQtZzyknqvzYNrNu'
ORDER_DISC = anchor_discriminator('account', 'Order')

# program -> (order size, pool name, offsets of making/taking amount)
ORDERS = {
    # maker, input_mint, output_mint, 3 more pubkeys, unique_id, ori_making,
    # ori_taking, making, taking (IDL `limit_order_2`)
    TRIGGER_PROGRAM: (372, 'Trigger Order', 224, 232),
    # maker, input_mint, output_mint, waiting, ori_making, ori_taking, making,
    # taking (IDL `limit_order`)
    LEGACY_PROGRAM: (315, 'Limit Order', 121, 129),
}


class JupiterLimitOrderDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_jupiter_lo',
        chain='sol',
        name='Jupiter Limit Order',
        user_deposit=0,
        site_url='https://jup.ag/limit',
        has_supported_portfolio=True,
    )
    program_ids = (TRIGGER_PROGRAM, LEGACY_PROGRAM)

    def fetch(
        self, rpc: SolanaRpc, owner: str, ctx: DecoderContext
    ) -> dict[str, RawAccount]:
        return {
            a.pubkey: a
            for program in ORDERS
            # No dataSize filter: a resized order must fail in parse, not vanish.
            for a in rpc.get_program_accounts(
                program, [memcmp(0, ORDER_DISC), memcmp(8, owner)]
            )
        }

    def parse(
        self, owner: str, accounts: dict[str, RawAccount], ctx: DecoderContext
    ) -> list[Pool]:
        pools = []
        for pk, account in accounts.items():
            size, name, making_at, taking_at = ORDERS[account.owner]
            expect(account, ORDER_DISC, size)
            r = Reader(account.data, 8)
            maker, input_mint, output_mint = r.pubkey(), r.pubkey(), r.pubkey()
            making, taking = r.at(making_at).u64(), r.at(taking_at).u64()
            if maker != owner:
                raise DecoderLayoutError(f'{pk}: maker {maker} != {owner}')
            if not making:
                continue

            deposit = item(input_mint, making, AssetType.DEPOSITED, ctx)
            # Expected output is informational only, never counted as value.
            deposit = attr.evolve(
                deposit,
                raw={
                    **deposit.raw,
                    'output_mint': output_mint,
                    'taking_amount': str(taking),
                },
            )
            pools.append(make_pool(self.protocol, pk, name, [deposit]))
        return pools
