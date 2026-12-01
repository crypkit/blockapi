"""Meteora MET staking ("Referral Staking", program `referral`).

Closed-source, upgradeable program; the IDL ships only in npm
`@meteora-ag/referral@0.0.4`. Accounts are zero-copy repr(C), so the offsets
are fixed and the discriminators and sizes are pinned.

USDC rewards are claimed off-chain on meteora.ag/referral and are not
readable from this program, so they are not reported.
"""

import base58

from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    expect,
    item,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import find_program_address
from blockapi.v2.api.solana_defi.rpc import data_size, memcmp
from blockapi.v2.models import AssetType, Protocol

PROGRAM = 'refnrNncADccJPZEB5hHuiFVb3trY5LH39ykwMD59Ht'
# Main MET pool; a second MET pool exists but is empty.
STAKING = 'metLXa9nEUV7GJYptkhN7WR1CQ3uNuYS7bRh6LuZeF6'
MET = 'METvsvVRapdj9cFLzq4Tr43xK4tAjQfwX76z3n6mWQL'

ESCROW_DISC = bytes([31, 213, 123, 187, 186, 22, 218, 155])
ESCROW_SIZE = 280
UNSTAKE_DISC = bytes([154, 148, 131, 67, 52, 244, 244, 19])
UNSTAKE_SIZE = 216


def escrow_address(owner: str) -> str:
    return find_program_address(
        [b'escrow', base58.b58decode(STAKING), base58.b58decode(owner)], PROGRAM
    )[0]


class MeteoraStakingDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_meteora_stake',
        chain='sol',
        name='Meteora Staking',
        site_url='https://www.meteora.ag/referral',
        user_deposit=0,
        has_supported_portfolio=True,
    )
    program_ids = (PROGRAM,)

    def pdas(self, owner, ctx):
        return [escrow_address(owner)]

    def fetch(self, rpc, owner, ctx):
        escrow_pk = escrow_address(owner)
        escrow = ctx.pda_accounts[escrow_pk]
        # An unstake created or withdrawn between the two calls makes the read
        # inconsistent; re-read once so a race does not fail the fetch.
        for attempt in range(2):
            if attempt:
                escrow = rpc.get_multiple_accounts([escrow_pk])[escrow_pk]
            accounts = self._read(rpc, escrow_pk, escrow)
            unstaked = sum(
                Reader(a.data, 104).u64() for a in accounts.values() if a is not escrow
            )
            if escrow is None or unstaked == Reader(escrow.data, 80).u64():
                break
        return accounts

    def _read(self, rpc, escrow_pk, escrow):
        if escrow is None:
            return {}

        expect(escrow, ESCROW_DISC, ESCROW_SIZE)
        if not Reader(escrow.data, 80).u64():  # partial_unstaked_amount
            return {escrow_pk: escrow}

        # Unstake records are keypair accounts, so they can only be searched.
        unstakes = rpc.get_program_accounts(
            PROGRAM,
            [
                memcmp(0, UNSTAKE_DISC),
                memcmp(40, escrow_pk),
                data_size(UNSTAKE_SIZE),
            ],
        )
        return {escrow_pk: escrow, **{a.pubkey: a for a in unstakes}}

    def parse(self, owner, accounts, ctx):
        escrow_pk = escrow_address(owner)
        escrow = accounts.get(escrow_pk)
        if escrow is None:
            return []

        expect(escrow, ESCROW_DISC, ESCROW_SIZE)
        r = Reader(escrow.data, 8)
        staking, escrow_owner = r.pubkey(), r.pubkey()
        staked, partial = r.u64(), r.u64()
        if (staking, escrow_owner) != (STAKING, owner):
            raise DecoderLayoutError(f'{escrow_pk}: escrow of {staking}/{escrow_owner}')

        now = ctx.now.timestamp()
        locked = claimable = 0
        for pk, account in accounts.items():
            if pk == escrow_pk:
                continue
            expect(account, UNSTAKE_DISC, UNSTAKE_SIZE)
            r = Reader(account.data, 40)
            if (r.pubkey(), r.pubkey()) != (escrow_pk, STAKING):
                raise DecoderLayoutError(f'{pk}: unstake of another escrow')
            amount, withdrawable_at = r.u64(), r.u64()
            if withdrawable_at > now:
                locked += amount
            else:
                claimable += amount

        # The program keeps this sum on the escrow; a mismatch means layout drift.
        if locked + claimable != partial:
            raise DecoderLayoutError(
                f'{escrow_pk}: unstakes {locked + claimable} != partial {partial}'
            )

        amounts = (
            (staked, AssetType.STAKED),
            (locked, AssetType.LOCKED),
            (claimable, AssetType.CLAIMABLE),
        )
        items = [item(MET, a, t, ctx) for a, t in amounts if a > 0]
        if not items:
            return []
        return [make_pool(self.protocol, escrow_pk, 'MET staking', items)]
