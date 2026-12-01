"""Loopscale lending vaults (core program): staked vault LP valued in principal.

shortcut: wallet LP stays a wallet token (valued only if currencies prices it),
convert it once we dedupe wallet vs pool.
"""

from datetime import datetime
from decimal import Decimal

import attr
import base58

from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    expect,
    item,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader, pod_decimal_1e18
from blockapi.v2.api.solana_defi.pda import anchor_discriminator, find_program_address
from blockapi.v2.api.solana_defi.rpc import memcmp
from blockapi.v2.models import AssetType, Protocol

PROGRAM = '1oopBoJG58DgkUVKkEzKgyG9dvRmpgeEm1AVjoHkF78'
ADMIN_STATE = find_program_address([b'protocol_admin_state'], PROGRAM)[0]

# Live sizes; the on-chain IDL is 8 bytes short on Vault and VaultStake.
VAULT_DISC, VAULT_SIZE = anchor_discriminator('account', 'Vault'), 170
STAKE_DISC, STAKE_SIZE = anchor_discriminator('account', 'VaultStake'), 158
STRATEGY_DISC, STRATEGY_SIZE = (
    anchor_discriminator('account', 'Strategy'),
    8460,
)
ADMIN_DISC, ADMIN_SIZE = (
    anchor_discriminator('account', 'ProtocolAdminState'),
    105,
)


def strategy_address(vault: str) -> str:
    return find_program_address([b'strategy', base58.b58decode(vault)], PROGRAM)[0]


@attr.s(auto_attribs=True, frozen=True, slots=True)
class VaultState:
    lp_supply: int
    lp_mint: str
    principal_mint: str
    deposits_enabled: bool


@attr.s(auto_attribs=True, frozen=True, slots=True)
class StrategyState:
    principal_mint: str
    lender: str
    originations_enabled: bool
    interest_per_second: Decimal
    last_accrued: int
    nav: int  # token balance + external yield + deployed + outstanding interest


def decode_vault(account) -> VaultState:
    expect(account, VAULT_DISC, VAULT_SIZE)
    r = Reader(account.data, 73)
    return VaultState(
        lp_supply=r.u64(),
        lp_mint=r.pubkey(),
        principal_mint=r.pubkey(),
        deposits_enabled=r.skip(8).bool(),
    )


def decode_strategy(account) -> StrategyState:
    expect(account, STRATEGY_DISC, STRATEGY_SIZE)
    r = Reader(account.data, 42)
    principal_mint, lender = r.pubkey(), r.pubkey()
    originations_enabled = r.bool()
    interest_per_second = pod_decimal_1e18(r.skip(1).bytes(24))
    last_accrued = r.u64()
    token_balance = r.skip(8).u64()
    nav = token_balance + sum(r.at(o).u64() for o in (188, 196, 204))
    return StrategyState(
        principal_mint=principal_mint,
        lender=lender,
        originations_enabled=originations_enabled,
        interest_per_second=interest_per_second,
        last_accrued=last_accrued,
        nav=nav,
    )


def vault_nav(strategy: StrategyState, now: datetime) -> Decimal:
    """NAV with interest accrued since the last on-chain update (else ~5e-5 low)."""
    elapsed = max(0, int(now.timestamp()) - strategy.last_accrued)
    return strategy.nav + strategy.interest_per_second * elapsed


class LoopscaleDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_loopscale',
        chain='sol',
        name='Loopscale',
        user_deposit=0,
        site_url='https://app.loopscale.com',
        has_supported_portfolio=True,
    )
    program_ids = (PROGRAM,)

    def fetch(self, rpc, owner, ctx):
        # No dataSize filter: a grown layout must fail in parse, not vanish.
        stakes = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, STAKE_DISC), memcmp(73, owner)]
        )
        if not stakes:
            return {}
        vaults = {Reader(s.data, 8).pubkey() for s in stakes}
        wanted = [ADMIN_STATE] + sorted(
            pk for v in vaults for pk in (v, strategy_address(v))
        )
        missing = [pk for pk in wanted if pk not in ctx.shared]
        if missing:
            for pk, account in rpc.get_multiple_accounts(missing).items():
                if account is None:
                    raise DecoderLayoutError(f'Loopscale account {pk} not found')
                ctx.shared[pk] = account
        return {s.pubkey: s for s in stakes}

    def parse(self, owner, accounts, ctx):
        staked: dict[str, int] = {}
        for account in accounts.values():
            expect(account, STAKE_DISC, STAKE_SIZE)
            r = Reader(account.data, 8)
            vault = r.pubkey()
            if r.at(73).pubkey() != owner:
                raise DecoderLayoutError(f'{account.pubkey}: stake user != {owner}')
            staked[vault] = staked.get(vault, 0) + r.u64()

        if not any(staked.values()):
            return []
        admin = ctx.shared[ADMIN_STATE]
        expect(admin, ADMIN_DISC, ADMIN_SIZE)
        frozen = Reader(admin.data, 104).bool()

        pools = []
        for vault_pk, lp in sorted(staked.items()):
            if not lp:
                continue
            vault = decode_vault(ctx.shared[vault_pk])
            strategy = decode_strategy(ctx.shared[strategy_address(vault_pk)])
            if (strategy.lender, strategy.principal_mint) != (
                vault_pk,
                vault.principal_mint,
            ):
                raise DecoderLayoutError(f'{vault_pk}: strategy does not match vault')
            if not vault.lp_supply:
                raise DecoderLayoutError(f'{vault_pk}: staked LP but lp_supply 0')

            nav = vault_nav(strategy, ctx.now)
            amount = int(lp * nav / vault.lp_supply)
            if amount <= 0:
                continue
            flags = {
                'protocol_frozen': frozen,
                'deposits_enabled': vault.deposits_enabled,
                'originations_enabled': strategy.originations_enabled,
            }
            balance = item(vault.principal_mint, amount, AssetType.DEPOSITED, ctx)
            balance = attr.evolve(
                balance,
                raw={**balance.raw, 'vault': vault_pk, 'lp': str(lp), **flags},
            )
            name = 'Lending Vault' + (' (protocol frozen)' if frozen else '')
            pools.append(make_pool(self.protocol, vault_pk, name, [balance]))
        return pools
