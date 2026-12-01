"""Jupiter Governance (JUP staking): the Locked Voter escrow and its partial unstakes.

ASR rewards are out of scope: unclaimed ASR sits in an off-chain Merkle
distributor and needs Jupiter's proof, so plain RPC cannot read it.
"""

from typing import Optional

import base58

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
from blockapi.v2.api.solana_defi.pda import anchor_discriminator, find_program_address
from blockapi.v2.api.solana_defi.rpc import SolanaRpc, memcmp
from blockapi.v2.models import AssetType, Pool, Protocol

PROGRAM = 'voTpe3tHQ7AjQHMapgSue2HJFAh2cGsdokqN3XqmVSj'
# The JUP DAO locker; other lockers with the JUP mint are test or abandoned DAOs.
LOCKER = 'CVMdMd79no569tjc5Sq7kzz8isbfCcFyBS5TLGsrZ5dN'
JUP_MINT = 'JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN'

ESCROW_DISC = anchor_discriminator('account', 'Escrow')
ESCROW_SIZE = 322
PARTIAL_DISC = anchor_discriminator('account', 'PartialUnstaking')


def escrow_address(owner: str) -> str:
    return find_program_address(
        [b'Escrow', base58.b58decode(LOCKER), base58.b58decode(owner)], PROGRAM
    )[0]


class JupiterGovernanceDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_jupiter_gov',
        chain='sol',
        name='Jupiter Governance',
        user_deposit=0,
        site_url='https://vote.jup.ag',
        has_supported_portfolio=True,
    )
    program_ids = (PROGRAM,)

    def pdas(self, owner: str, ctx: DecoderContext) -> list[str]:
        return [escrow_address(owner)]

    def fetch(
        self, rpc: SolanaRpc, owner: str, ctx: DecoderContext
    ) -> dict[str, RawAccount]:
        pk = escrow_address(owner)
        accounts = _read(rpc, owner, pk, ctx.pda_accounts[pk])
        if not _consistent(accounts, pk, owner):
            # A partial unstake opened or closed between the two calls; parse
            # stays strict, so read once more instead of failing the fetch.
            escrow = rpc.get_multiple_accounts([pk])[pk]
            accounts = _read(rpc, owner, pk, escrow)
        return accounts

    def parse(
        self, owner: str, accounts: dict[str, RawAccount], ctx: DecoderContext
    ) -> list[Pool]:
        pk = escrow_address(owner)
        if pk not in accounts:
            return []

        escrow = _escrow(accounts[pk], owner)
        now = int(ctx.now.timestamp())
        amounts = {AssetType.STAKED: 0, AssetType.LOCKED: 0, AssetType.CLAIMABLE: 0}
        unlocks = []

        def add(amount: int, unlock_at: int) -> None:
            if not amount:
                return
            if unlock_at > now:
                amounts[AssetType.LOCKED] += amount
                unlocks.append(unlock_at)
            else:
                amounts[AssetType.CLAIMABLE] += amount

        if escrow['is_max_lock']:
            # ends_at is 0 or stale while max-locked; the stake never unlocks by itself.
            amounts[AssetType.STAKED] += escrow['amount']
        else:
            add(escrow['amount'], escrow['ends_at'])

        partials = _partials(accounts, pk)
        for amount, expiration in partials:
            add(amount, expiration)
        partial_sum = sum(amount for amount, _ in partials)
        if partial_sum != escrow['partial_amount']:
            raise DecoderLayoutError(
                f'{pk}: partial unstakes sum {partial_sum}'
                f' != escrow.partial_unstaking_amount {escrow["partial_amount"]}'
            )

        items = [
            item(JUP_MINT, amount, asset_type, ctx)
            for asset_type, amount in amounts.items()
            if amount > 0
        ]
        if not items:
            return []
        # The position is fully unlocked once the last cooldown has expired.
        locked_until = max(unlocks) if unlocks else None
        return [
            make_pool(
                self.protocol, pk, 'JUP Staking', items, locked_until=locked_until
            )
        ]


def _read(
    rpc: SolanaRpc, owner: str, pk: str, escrow: Optional[RawAccount]
) -> dict[str, RawAccount]:
    if escrow is None:
        return {}
    accounts = {pk: escrow}
    if _escrow(escrow, owner)['partial_amount']:
        # Partial unstakes are keypair accounts (not PDAs) with a variable-size memo.
        partials = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, PARTIAL_DISC), memcmp(8, pk)]
        )
        accounts.update((a.pubkey, a) for a in partials)
    return accounts


def _consistent(accounts: dict[str, RawAccount], pk: str, owner: str) -> bool:
    if pk not in accounts:
        return True
    partial_sum = sum(amount for amount, _ in _partials(accounts, pk))
    return partial_sum == _escrow(accounts[pk], owner)['partial_amount']


def _partials(accounts: dict[str, RawAccount], pk: str) -> list[tuple[int, int]]:
    """(amount, expiration) of each PartialUnstaking of escrow pk."""
    out = []
    for account in accounts.values():
        if account.pubkey == pk:
            continue
        expect(account, PARTIAL_DISC, None)
        r = Reader(account.data, 8)
        if r.pubkey() != pk:
            raise DecoderLayoutError(f'{account.pubkey}: not a partial of {pk}')
        out.append((r.u64(), r.i64()))
    return out


def _escrow(account: RawAccount, owner: str) -> dict:
    expect(account, ESCROW_DISC, ESCROW_SIZE)
    r = Reader(account.data, 8)
    locker, escrow_owner = r.pubkey(), r.pubkey()
    if (locker, escrow_owner) != (LOCKER, owner):
        raise DecoderLayoutError(f'{account.pubkey}: locker/owner mismatch')
    r.skip(1 + 32)  # bump, tokens
    amount, _started_at, ends_at = r.u64(), r.i64(), r.i64()
    r.skip(32)  # vote_delegate
    return {
        'amount': amount,
        'ends_at': ends_at,
        'is_max_lock': r.bool(),
        'partial_amount': r.u64(),
    }
