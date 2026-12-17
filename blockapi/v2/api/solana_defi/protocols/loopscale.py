"""Loopscale lending vaults (core program): vault LP valued in principal.

Staked LP (VaultStake) and LP held in the wallet are summed per vault; the wallet
LP mints are claimed (`receipt_mints`, from the vaults' LP mints), so SolanaApi
drops them from the wallet.

Interest policy: NAV is the strategy's booked value plus interest accrued since
its last on-chain update. That projection is skipped while the protocol is
frozen or the strategy has originations disabled (paused or winding down), since
its loans may have stopped paying; the vault is then valued at its last booked
NAV (`raw['interest_projected']` says which).
"""

from datetime import datetime
from decimal import Decimal

import attr
import base58

from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    expect,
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


def lp_vaults(rpc) -> dict[str, str]:
    """LP mint -> vault, of every vault."""
    return rpc.index(PROGRAM, VAULT_DISC, 81)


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


def vault_nav(strategy: StrategyState, now: datetime, project: bool) -> Decimal:
    """NAV with interest accrued since the last on-chain update (else ~5e-5 low)."""
    if not project:
        return Decimal(strategy.nav)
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
    programs = (PROGRAM,)

    def receipt_mints(self, rpc, mints):
        return mints.keys() & lp_vaults(rpc).keys()

    def fetch(self, rpc, owner, ctx):
        # No dataSize filter: a grown layout must fail in parse, not vanish.
        stakes = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, STAKE_DISC), memcmp(73, owner)]
        )
        held = self.receipts(ctx)
        if not stakes and not held:
            return {}
        vaults = {Reader(s.data, 8).pubkey() for s in stakes}
        if held:
            vaults |= {lp_vaults(rpc)[mint] for _, mint, _ in held}
        wanted = [ADMIN_STATE] + sorted(
            pk for v in vaults for pk in (v, strategy_address(v))
        )
        missing = [pk for pk in wanted if pk not in ctx.shared]
        if missing:
            for pk, account in rpc.get_multiple_accounts(missing).items():
                if account is None:
                    raise DecoderLayoutError(f'Loopscale account {pk} not found')
                ctx.shared[pk] = account
        return {a.pubkey: a for a in stakes}

    def parse(self, owner, accounts, ctx):
        lp: dict[str, list[int]] = {}  # vault -> [staked LP, wallet LP]
        for account in accounts.values():
            expect(account, STAKE_DISC, STAKE_SIZE)
            r = Reader(account.data, 8)
            vault, user = r.pubkey(), r.at(73).pubkey()
            if user != owner:
                raise DecoderLayoutError(f'{account.pubkey}: LP owner != {owner}')
            lp.setdefault(vault, [0, 0])[0] += r.u64()
        by_lp_mint = {
            decode_vault(a).lp_mint: pk
            for pk, a in ctx.shared.items()
            if a.owner == PROGRAM and a.data.startswith(VAULT_DISC)
        }
        for _, mint, amount in self.receipts(ctx):
            if mint not in by_lp_mint:
                raise DecoderLayoutError(f'vault of LP mint {mint} not fetched')
            lp.setdefault(by_lp_mint[mint], [0, 0])[1] += amount

        if not any(sum(v) for v in lp.values()):
            return []
        admin = ctx.shared[ADMIN_STATE]
        expect(admin, ADMIN_DISC, ADMIN_SIZE)
        frozen = Reader(admin.data, 104).bool()

        pools = []
        for vault_pk, (staked, held) in sorted(lp.items()):
            if not staked + held:
                continue
            vault = decode_vault(ctx.shared[vault_pk])
            strategy = decode_strategy(ctx.shared[strategy_address(vault_pk)])
            if (strategy.lender, strategy.principal_mint) != (
                vault_pk,
                vault.principal_mint,
            ):
                raise DecoderLayoutError(f'{vault_pk}: strategy does not match vault')
            if not vault.lp_supply:
                raise DecoderLayoutError(f'{vault_pk}: LP held but lp_supply 0')

            project = not frozen and strategy.originations_enabled
            nav = vault_nav(strategy, ctx.now, project)
            amount = int((staked + held) * nav / vault.lp_supply)
            if amount <= 0:
                continue
            flags = {
                'protocol_frozen': frozen,
                'deposits_enabled': vault.deposits_enabled,
                'originations_enabled': strategy.originations_enabled,
                'interest_projected': project,
            }
            name = 'Lending Vault' + (' (protocol frozen)' if frozen else '')
            pools += make_pool(
                self.protocol,
                vault_pk,
                name,
                {(vault.principal_mint, AssetType.DEPOSITED): amount},
                raw={
                    'vault': vault_pk,
                    'lp': str(staked),
                    'wallet_lp': str(held),
                    **flags,
                },
            )
        return pools
