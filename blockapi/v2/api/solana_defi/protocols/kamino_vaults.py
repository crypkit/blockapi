"""Kamino Earn vaults (kvault program): shares valued in the vault's token.

Shares are an SPL token: held in the wallet (DEPOSITED; claimed via
`receipt_mints`, so SolanaApi drops them) or staked in a Kamino farm (STAKED).
tokens = shares * AUM / shares issued, where AUM = idle tokens + every
allocation's ctokens at the klend deposit rate (projected to now, as in
`kamino_lend`) - pending fees; Kamino's API `tokensPerShare` computes the same.

Farm stakes come from one gPA of the owner's farm `UserState`s; only farms whose
staked token is a kVault's shares mint count, and that vault must read back as
a kVault with that shares mint (else the decoder fails rather than report the
stake as gone). Delegated farms mirror positions
held elsewhere (e.g. klend obligations), so they are skipped. Farm rewards and
other Kamino farms (e.g. KMNO staking) are not covered.
"""

from collections import defaultdict
from decimal import Decimal

from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    RawAccount,
    expect,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import anchor_discriminator
from blockapi.v2.api.solana_defi.protocols.kamino_lend import (
    NULL,
    SF,
    decode_reserve,
    load,
    shared,
)
from blockapi.v2.api.solana_defi.rpc import memcmp
from blockapi.v2.models import AssetType, Protocol

PROGRAM = 'KvauGMspG5k6rtzrqqn7WNn3oZdyKqLKwK2XWQ8FLjd'
FARMS = 'FarmsPZpWu9i7Kky8tPN37rs2TpmMrAZrC7S7vJa91Hr'
VAULT_DISC = anchor_discriminator('account', 'VaultState')
VAULT_SIZE = 62552
FARM_DISC = anchor_discriminator('account', 'FarmState')
FARM_SIZE = 8336
USER_DISC = anchor_discriminator('account', 'UserState')
USER_SIZE = 920
WAD = 10**18
ALLOCATIONS, ALLOCATION_SIZE = 25, 2160


def shares_vaults(rpc) -> dict[str, str]:
    """shares mint -> vault, of every vault."""
    return rpc.index(PROGRAM, VAULT_DISC, 184)


def vault_shares_mint(account: RawAccount) -> str:
    expect(account, VAULT_DISC, VAULT_SIZE)
    return Reader(account.data, 184).pubkey()


def vault_reserves(account: RawAccount) -> list[tuple[str, int]]:
    """(reserve, ctokens) of the vault's allocations."""
    r = Reader(account.data)
    out = []
    for i in range(ALLOCATIONS):
        reserve = r.at(312 + i * ALLOCATION_SIZE).pubkey()
        if reserve != NULL:
            out.append((reserve, r.at(312 + i * ALLOCATION_SIZE + 1104).u64()))
    return out


def decode_user(account: RawAccount, owner: str) -> tuple[str, bool, int, int]:
    """(farm, delegated, active stake scaled, pending tokens scaled)."""
    expect(account, USER_DISC, USER_SIZE)
    r = Reader(account.data, 16)
    farm, user = r.pubkey(), r.pubkey()
    if user != owner:
        raise DecoderLayoutError(f'{account.pubkey}: farm user != {owner}')
    delegated = r.bool()
    active, pending_deposit = r.at(408).u128(), r.u128()
    pending_withdrawal = r.at(448).u128()
    return farm, delegated, active, pending_deposit + pending_withdrawal


def staked_vault(farm: RawAccount, shares_vaults: dict[str, str]):
    """(vault, total staked, total active stake scaled) if the farm stakes kVault
    shares and is not delegated, else None."""
    expect(farm, FARM_DISC, FARM_SIZE)
    r = Reader(farm.data)
    mint = r.at(72).pubkey()
    if r.at(7362).bool() or mint not in shares_vaults:
        return None
    return shares_vaults[mint], r.at(7248).u64(), r.at(7408).u128()


class KaminoVaultsDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_kamino_vault',
        chain='sol',
        name='Kamino Vaults',
        site_url='https://app.kamino.finance/earn',
        user_deposit=0,
        has_supported_portfolio=True,
    )
    programs = (PROGRAM, FARMS)

    def receipt_mints(self, rpc, mints):
        return mints.keys() & shares_vaults(rpc).keys()

    def fetch(self, rpc, owner, ctx):
        users = []
        for account in rpc.get_program_accounts(
            FARMS, [memcmp(0, USER_DISC), memcmp(48, owner)]
        ):
            _, delegated, active, pending = decode_user(account, owner)
            if (active or pending) and not delegated:
                users.append(account)
        held = self.receipts(ctx)
        if not users and not held:
            return {}
        farms = {decode_user(u, owner)[0] for u in users}
        load(rpc, ctx, farms)
        mints = {Reader(shared(ctx, f).data, 72).pubkey() for f in farms}
        mints |= {mint for _, mint, _ in held}
        index = shares_vaults(rpc)
        vaults = {index[m]: m for m in mints if m in index}
        load(rpc, ctx, vaults)
        for vault, mint in vaults.items():
            if vault_shares_mint(shared(ctx, vault)) != mint:
                raise DecoderLayoutError(f'{vault}: not the vault of shares {mint}')
        load(rpc, ctx, {r for v in vaults for r, _ in vault_reserves(shared(ctx, v))})
        return {a.pubkey: a for a in users}

    def parse(self, owner, accounts, ctx):
        by_shares = {
            vault_shares_mint(a): pk
            for pk, a in ctx.shared.items()
            if a.owner == PROGRAM and a.data.startswith(VAULT_DISC)
        }
        shares = defaultdict(lambda: defaultdict(Decimal))  # vault -> type -> raw
        for account in accounts.values():
            farm_pk, delegated, active, pending = decode_user(account, owner)
            staked = staked_vault(shared(ctx, farm_pk), by_shares)
            if delegated or not staked:
                continue
            vault, total_staked, total_active = staked
            # Stake units -> tokens at the farm's own rate (total staked / total
            # stake); pending (warmup, cooldown) amounts are tokens scaled by 1e18.
            if total_active:
                pending += Decimal(active) * total_staked * WAD / total_active
            shares[vault][AssetType.STAKED] += Decimal(pending) / WAD
        for _, mint, amount in self.receipts(ctx):
            if mint not in by_shares:
                raise DecoderLayoutError(f'vault of shares mint {mint} not fetched')
            shares[by_shares[mint]][AssetType.DEPOSITED] += amount

        pools = []
        for vault_pk, parts in sorted(shares.items()):
            account = shared(ctx, vault_pk)
            expect(account, VAULT_DISC, VAULT_SIZE)
            r = Reader(account.data, 80)
            token_mint = r.pubkey()
            available, issued = r.at(224).u64(), r.u64()
            pending_fees = r.at(296).u128()
            if not issued:
                raise DecoderLayoutError(f'{vault_pk}: shares held but none issued')
            aum = available - Decimal(pending_fees) / SF
            for reserve_pk, ctokens in vault_reserves(account):
                aum += decode_reserve(shared(ctx, reserve_pk), ctx.now).deposit(ctokens)
            amounts = {
                (token_mint, t): int(amount * aum / issued)
                for t, amount in parts.items()
            }
            if max(amounts.values()) > 0:
                name = r.at(58528).bytes(40).rstrip(b'\0').decode('utf-8', 'replace')
                name = name.strip() or vault_pk
                pools += make_pool(self.protocol, vault_pk, name, amounts)
        return pools
