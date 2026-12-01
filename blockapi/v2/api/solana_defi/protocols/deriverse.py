"""Deriverse spot AMM LP (program `DRVSpZ2...`).

LP is not an SPL token but an internal balance in the wallet's client primary
account, so wallet scanners never see it. The program is closed-source, not
Anchor and has no IDL: the layouts are ported from npm `@deriverse/kit@1.0.77`
(`dist/structure_models.js`, `engine/account-helpers.js`). Every account
starts with `u32 tag, u32 version` instead of a discriminator, and the version
is part of every PDA seed, so a program version bump moves all accounts.
"""

import struct
from collections import Counter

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
from blockapi.v2.api.solana_defi.rpc import memcmp
from blockapi.v2.models import AssetType, Protocol

PROGRAM = 'DRVSpZ2YUYYKgZP8XtLhAGtT1zYSCKzeHfb4DgRnrgqD'
VERSION = 1

TAG_INSTRUMENT = 7
INSTRUMENT_SIZE = 2344
TAG_CLIENT_PRIMARY = 31
CLIENT_HEADER_SIZE = 376
ASSET_SLOT_SIZE = 16
SLOT_TAG_LP = 2  # asset slot `info >> 28`; low 28 bits are the instrument id


def _tag(tag: int) -> bytes:
    return struct.pack('<II', tag, VERSION)


def client_primary_address(owner: str) -> str:
    # Seeds put the version first; account data puts the tag first.
    seed = struct.pack('<II', VERSION, TAG_CLIENT_PRIMARY)
    return find_program_address([seed, base58.b58decode(owner)], PROGRAM)[0]


def lp_balances(client, owner: str) -> Counter:
    """Raw LP balance per instrument id from the client primary account."""
    count = Reader(client.data, 300).u32()
    expect(
        client, _tag(TAG_CLIENT_PRIMARY), CLIENT_HEADER_SIZE + ASSET_SLOT_SIZE * count
    )
    if Reader(client.data, 8).pubkey() != owner:
        raise DecoderLayoutError(f'{client.pubkey}: client of another wallet')

    lps = Counter()
    for i in range(count):
        r = Reader(client.data, CLIENT_HEADER_SIZE + ASSET_SLOT_SIZE * i)
        info = r.u32()
        amount = r.skip(4).i64()
        if info >> 28 != SLOT_TAG_LP:
            continue
        if amount < 0:
            raise DecoderLayoutError(f'{client.pubkey}: negative LP {amount}')
        lps[info & 0x0FFFFFFF] += amount
    return +lps


def lp_amounts(
    lp: int, asset_tokens: int, crncy_tokens: int, supply: int, pool_fees: int
) -> tuple[int, int]:
    """Asset and USDC paid out by selling `lp` back to the pool."""
    asset = lp * asset_tokens // supply
    # shortcut: the sell also pays part of pool_fees by a closed-source rule; the
    # fit share*(1-share)*pool_fees matched 8 simulated sells to <= 10 raw units
    # (2026-12). If it drifts, simulate the LP sell: 1 call per position, the
    # wallet must hold SOL as fee payer.
    fee_share = lp * (supply - lp) * pool_fees // supply**2
    return asset, lp * crncy_tokens // supply + fee_share


class DeriverseDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_deriverse',
        chain='sol',
        name='Deriverse',
        site_url='https://deriverse.io',
        user_deposit=0,
        has_supported_portfolio=True,
    )
    program_ids = (PROGRAM,)
    # Owners whose client account held LP in this process. The program version
    # is a PDA seed, so a version bump makes the client PDA vanish: raise then
    # instead of closing the positions.
    _owners_with_lp: set[str] = set()

    def pdas(self, owner, ctx):
        return [client_primary_address(owner)]

    def fetch(self, rpc, owner, ctx):
        client_pk = client_primary_address(owner)
        client = ctx.pda_accounts[client_pk]
        if client is None:
            if owner in self._owners_with_lp:
                raise DecoderLayoutError(
                    f'{client_pk}: client account with LP vanished (version bump?)'
                )
            return {}
        if lp_balances(client, owner):
            self._owners_with_lp.add(owner)
            # Only a handful of instruments exist and the client account holds
            # just their ids, not the token ids their PDAs need.
            instruments = rpc.get_program_accounts(
                PROGRAM, [memcmp(0, _tag(TAG_INSTRUMENT))]
            )
            ctx.shared.update((a.pubkey, a) for a in instruments)
        return {client_pk: client}

    def parse(self, owner, accounts, ctx):
        client = accounts.get(client_primary_address(owner))
        if client is None:
            return []
        lps = lp_balances(client, owner)
        if not lps:
            return []

        instruments = {}
        for pk, account in ctx.shared.items():
            if account.owner == PROGRAM and account.data.startswith(
                _tag(TAG_INSTRUMENT)
            ):
                expect(account, _tag(TAG_INSTRUMENT), INSTRUMENT_SIZE)
                instruments[Reader(account.data, 8).u32()] = account

        pools = []
        for instr_id, lp in sorted(lps.items()):
            instrument = instruments.get(instr_id)
            if instrument is None:
                raise DecoderLayoutError(f'Deriverse instrument {instr_id} not found')
            r = Reader(instrument.data, 144)
            asset_tokens, crncy_tokens, supply, pool_fees = (
                r.i64(),
                r.i64(),
                r.i64(),
                r.i64(),
            )
            asset_mint = r.at(416).pubkey()
            crncy_mint = r.at(448).pubkey()
            if lp > supply or min(asset_tokens, crncy_tokens, pool_fees) < 0:
                raise DecoderLayoutError(
                    f'{instrument.pubkey}: LP {lp} vs supply {supply}, reserves '
                    f'{asset_tokens}/{crncy_tokens}, fees {pool_fees}'
                )

            amounts = lp_amounts(lp, asset_tokens, crncy_tokens, supply, pool_fees)
            items = [
                item(mint, amount, AssetType.LIQUIDITY_POOL, ctx)
                for mint, amount in zip((asset_mint, crncy_mint), amounts)
                if amount > 0
            ]
            if items:
                name = f'{ctx.coin(asset_mint).symbol}/{ctx.coin(crncy_mint).symbol}'
                # One client account holds every LP; the instrument tells them apart.
                pools.append(make_pool(self.protocol, instrument.pubkey, name, items))
        return pools
