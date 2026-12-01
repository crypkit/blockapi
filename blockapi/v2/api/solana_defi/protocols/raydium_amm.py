"""Raydium standard pools (AMM v4, CPMM): wallet LP and LP staked in farms v3/v5/v6.

LP tokens are recognised by their mint authority, so `SolanaApi` drops them from
the wallet and this decoder reports the underlying tokens instead. Farm pending
rewards follow raydium-sdk-V2 `farm/util.ts`; they match the program's own
harvest (simulated `deposit(0)`) exactly.
"""

from collections import Counter
from typing import Optional

import attr

from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    RawAccount,
    expect,
    item,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import anchor_discriminator, find_program_address
from blockapi.v2.api.solana_defi.rpc import data_size, memcmp
from blockapi.v2.models import AssetType, Protocol

AMM_V4 = '675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8'
CPMM = 'CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C'
FARM_V3 = 'EhhTKczWMGQt46ynNeRX1WfeagwwJd7ufHvCDjRxjo5Q'
FARM_V5 = '9KEPoZmtHUrBbhWN1v1KWLMkkvwY6WLtAVUCPRtRjP4z'
FARM_V6 = 'FarmqiPv5eAj3j1GMdMCMUGXqPUvmquZtMy86QH6rzhG'
CLOCK = 'SysvarC1ock11111111111111111111111111111111'
SYSVAR = 'Sysvar1111111111111111111111111111111111111'
NO_KEY = '11111111111111111111111111111111'
TOKEN_PROGRAMS = (SolanaApi.TOKEN_PROGRAM_ID, SolanaApi.TOKEN_2022_PROGRAM_ID)

# LP mint authorities: these PDAs mint nothing but pool LP.
AMM_AUTHORITY = find_program_address([b'amm authority'], AMM_V4)[0]
CPMM_AUTHORITY = find_program_address([b'vault_and_lp_mint_auth_seed'], CPMM)[0]

AMM_SIZE, AMM_LP_MINT_AT = 752, 464  # AMM v4 has no discriminator
CPMM_DISC, CPMM_SIZE, CPMM_LP_MINT_AT = (
    anchor_discriminator('account', 'PoolState'),
    637,
    136,
)
U64_MAX = (1 << 64) - 1


@attr.s(auto_attribs=True, frozen=True, slots=True)
class _FarmProgram:
    version: int
    head: bytes  # u64 at 0 that every ledger starts with (no Anchor discriminator)
    owner_at: int
    farm_at: int
    deposited_at: int
    # ledger size -> rewards reported; legacy v1 ledgers (88/96 bytes) were not
    # checked against the program, so only their deposit is reported.
    ledgers: dict[int, bool]
    state_size: int
    lp_vault_at: int


_ONE, _TWO = (1).to_bytes(8, 'little'), (2).to_bytes(8, 'little')
FARMS = {
    FARM_V3: _FarmProgram(3, _ONE, 40, 8, 72, {232: True, 88: False}, 200, 16),
    FARM_V5: _FarmProgram(5, _ONE, 40, 8, 72, {248: True, 96: False}, 224, 16),
    FARM_V6: _FarmProgram(6, _TWO, 48, 16, 80, {296: True}, 1976, 104),
}
# v3/v5 per-slot reward share precision (raydium-sdk-V2 updateFarmPoolInfo) and
# per reward: (reward vault, per-share u128, per-slot u64) offsets in the state.
LEGACY_MULTIPLIER = {3: 10**9, 5: 10**15}
LEGACY_REWARDS = {3: [(48, 168, 192)], 5: [(48, 88, 104), (113, 160, 176)]}


@attr.s(auto_attribs=True, frozen=True, slots=True)
class _Pool:
    pubkey: str
    lp_mint: str
    mints: tuple[str, str]
    reserves: tuple[int, int]
    lp_total: int
    kind: str  # 'AMM v4' or 'CPMM'

    def underlying(self, lp: int) -> list[tuple[str, int]]:
        if not self.lp_total:
            raise DecoderLayoutError(f'{self.pubkey}: LP held but pool LP total is 0')
        return [(m, lp * r // self.lp_total) for m, r in zip(self.mints, self.reserves)]


@attr.s(auto_attribs=True, frozen=True, slots=True)
class _Farm:
    lp_vault: str
    lp_mint: str
    reward_vaults: tuple[str, ...]  # v3/v5 only; v6 keeps reward mints in its state


class RaydiumAmmDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_raydium_amm',
        chain='sol',
        name='Raydium AMM',
        user_deposit=0,
        site_url='https://raydium.io',
        has_supported_portfolio=True,
    )
    program_ids = (AMM_V4, CPMM, FARM_V3, FARM_V5, FARM_V6)

    # Immutable identities, cached for the process: lp mint -> (pool, vault0,
    # vault1) and farm -> _Farm.
    _pools: dict[str, tuple[str, str, str]] = {}
    _farms: dict[str, _Farm] = {}

    def claims_mint(self, mint, info):
        return info.mint_authority in (AMM_AUTHORITY, CPMM_AUTHORITY)

    def fetch(self, rpc, owner, ctx):
        lp_accounts = self._wallet_lp(owner, ctx)
        # shortcut: one gPA per farm program on every run (3 calls, also for
        # wallets without farms); staked value is v3 $66M (RAY staking), v5 $7.9M,
        # v6 $0.8M (2026-12). Gate per wallet if the call budget gets tight.
        ledgers = {
            a.pubkey: a
            for program, farm in FARMS.items()
            for a in rpc.get_program_accounts(
                program, [memcmp(0, farm.head), memcmp(farm.owner_at, owner)]
            )
        }
        staked = {pk: a for pk, a in ledgers.items() if _deposited(a)}
        if not lp_accounts and not staked:
            return {}

        farms = self._read_farms(rpc, {_farm_id(a) for a in staked.values()})
        lp_mints = set(lp_accounts.values()) | {f.lp_mint for f in farms.values()}
        infos = ctx.mints(lp_mints)
        pools = [
            self._pool_keys(rpc, m, infos[m].mint_authority)
            for m in sorted(lp_mints)
            if self.claims_mint(m, infos[m])
        ]
        keys = [
            *lp_accounts,
            *(k for p in pools for k in p),
            *farms,
            *(k for f in farms.values() for k in (f.lp_vault, *f.reward_vaults)),
        ]
        if staked:
            keys.append(CLOCK)
        accounts = rpc.get_multiple_accounts(keys)
        if missing := [pk for pk, a in accounts.items() if a is None]:
            raise DecoderLayoutError(f'Raydium AMM accounts not found: {missing}')
        return {**accounts, **staked}

    def parse(self, owner, accounts, ctx):
        pools = {
            p.lp_mint: p
            for a in accounts.values()
            if a.owner in (AMM_V4, CPMM)
            for p in [_decode_pool(a, accounts)]
        }
        out = []

        held = Counter()
        for a in accounts.values():
            if a.owner in TOKEN_PROGRAMS and _token(a)[1] == owner:
                mint, _, amount = _token(a)
                if mint not in pools:
                    raise DecoderLayoutError(f'{a.pubkey}: no pool for LP mint {mint}')
                held[mint] += amount
        for mint, lp in sorted(held.items()):
            pool = pools[mint]
            amounts = Counter(
                {(m, AssetType.LIQUIDITY_POOL): x for m, x in pool.underlying(lp)}
            )
            name = f'Standard pool ({pool.kind})'
            out += _pool(self.protocol, pool.pubkey, name, amounts, ctx)

        for a in accounts.values():
            if a.owner in FARMS and len(a.data) in FARMS[a.owner].ledgers:
                out += self._ledger_pool(owner, a, accounts, pools, ctx)
        return out

    def _ledger_pool(self, owner, ledger, accounts, pools, ctx):
        program = FARMS[ledger.owner]
        expect(ledger, program.head, None)
        r = Reader(ledger.data)
        farm_id = r.at(program.farm_at).pubkey()
        if r.at(program.owner_at).pubkey() != owner:
            raise DecoderLayoutError(f'{ledger.pubkey}: ledger owner != {owner}')
        deposited = r.at(program.deposited_at).u64()
        if not deposited:
            return []

        state = _account(accounts, farm_id)
        if state.owner != ledger.owner or len(state.data) != program.state_size:
            raise DecoderLayoutError(f'{farm_id}: not a farm v{program.version}')
        lp_vault_pk = Reader(state.data, program.lp_vault_at).pubkey()
        lp_mint, _, lp_staked = _token(_account(accounts, lp_vault_pk))
        amounts = Counter()
        if lp_mint in pools:
            for mint, amount in pools[lp_mint].underlying(deposited):
                amounts[mint, AssetType.STAKED] += amount
            name = f'Farm v{program.version} ({pools[lp_mint].kind} LP)'
        else:  # single-token staking, e.g. RAY in farm v3
            amounts[lp_mint, AssetType.STAKED] += deposited
            name = f'Staking (farm v{program.version})'

        if program.ledgers[len(ledger.data)]:
            clock = _account(accounts, CLOCK)
            if clock.owner != SYSVAR or len(clock.data) != 40:
                raise DecoderLayoutError(f'{CLOCK}: not the Clock sysvar')
            if program.version == 6:
                now = Reader(clock.data, 32).i64()
                rewards = _rewards_v6(state, ledger, deposited, lp_staked, now)
            else:
                slot = Reader(clock.data).u64()
                rewards = _rewards_legacy(
                    program.version, state, ledger, deposited, lp_staked, slot, accounts
                )
            for mint, amount in rewards:
                if amount > U64_MAX:
                    raise DecoderLayoutError(f'{ledger.pubkey}: implausible reward')
                amounts[mint, AssetType.REWARDS] += amount
        return _pool(self.protocol, ledger.pubkey, name, amounts, ctx)

    def _wallet_lp(self, owner, ctx) -> dict[str, str]:
        """Wallet token account -> LP mint, for exactly the tokens SolanaApi drops
        (amount > 0, decimals > 0, claimed)."""
        fungible = {}
        for account in ctx.token_accounts(owner):
            info = SolanaApi._extract_token_info(account)
            amount = info.get('tokenAmount', {})
            if (
                info.get('mint')
                and int(amount.get('amount', 0)) > 0
                and int(amount.get('decimals', 0)) > 0
            ):
                fungible[account['pubkey']] = info['mint']
        infos = ctx.mints(fungible.values())
        return {
            pk: mint
            for pk, mint in fungible.items()
            if self.claims_mint(mint, infos[mint])
        }

    def _pool_keys(self, rpc, lp_mint, authority) -> tuple[str, str, str]:
        """(pool, vault0, vault1) of an LP mint: one gPA the first time per process."""
        if lp_mint not in self._pools:
            if authority == AMM_AUTHORITY:
                # dataSize + lp mint: AMM v4 has no discriminator to filter on.
                filters = [data_size(AMM_SIZE), memcmp(AMM_LP_MINT_AT, lp_mint)]
                found = rpc.get_program_accounts(AMM_V4, filters)
            else:
                filters = [memcmp(0, CPMM_DISC), memcmp(CPMM_LP_MINT_AT, lp_mint)]
                found = rpc.get_program_accounts(CPMM, filters)
            if len(found) != 1:
                raise DecoderLayoutError(f'{len(found)} pools for LP mint {lp_mint}')
            r = Reader(found[0].data)
            at = (336, 368) if authority == AMM_AUTHORITY else (72, 104)
            self._pools[lp_mint] = (
                found[0].pubkey,
                *(r.at(offset).pubkey() for offset in at),
            )
        return self._pools[lp_mint]

    def _read_farms(self, rpc, farm_ids) -> dict[str, _Farm]:
        """Farm identities (lp vault, lp mint, v3/v5 reward vaults), cached."""
        if missing := sorted(set(farm_ids) - set(self._farms)):
            found, legacy = {}, {}
            for pk, state in rpc.get_multiple_accounts(missing).items():
                program = FARMS.get(state.owner) if state else None
                if not program or len(state.data) != program.state_size:
                    raise DecoderLayoutError(f'{pk}: not a Raydium farm')
                r = Reader(state.data)
                lp_vault = r.at(program.lp_vault_at).pubkey()
                if program.version == 6:
                    found[pk] = _Farm(lp_vault, r.at(72).pubkey(), ())
                else:
                    vaults = [
                        r.at(at).pubkey()
                        for at, _, _ in LEGACY_REWARDS[program.version]
                    ]
                    legacy[pk] = (lp_vault, [v for v in vaults if v != NO_KEY])
            # v3/v5 states do not store the LP mint; the LP vault does.
            if legacy:
                vaults = rpc.get_multiple_accounts([v for v, _ in legacy.values()])
                for pk, (lp_vault, reward_vaults) in legacy.items():
                    mint = _token(_account(vaults, lp_vault))[0]
                    found[pk] = _Farm(lp_vault, mint, tuple(reward_vaults))
            self._farms.update(found)
        return {f: self._farms[f] for f in farm_ids}


def _deposited(ledger: RawAccount) -> int:
    program = FARMS[ledger.owner]
    if len(ledger.data) not in program.ledgers:
        raise DecoderLayoutError(
            f'{ledger.pubkey}: farm ledger size {len(ledger.data)}'
        )
    return Reader(ledger.data, program.deposited_at).u64()


def _farm_id(ledger: RawAccount) -> str:
    return Reader(ledger.data, FARMS[ledger.owner].farm_at).pubkey()


def _account(accounts, pk) -> RawAccount:
    if accounts.get(pk) is None:
        raise DecoderLayoutError(f'Raydium AMM account {pk} missing')
    return accounts[pk]


def _token(account: RawAccount) -> tuple[str, str, int]:
    """(mint, owner, amount) of an SPL / Token-2022 token account."""
    if account.owner not in TOKEN_PROGRAMS or len(account.data) < 165:
        raise DecoderLayoutError(f'{account.pubkey}: not a token account')
    r = Reader(account.data)
    return r.pubkey(), r.pubkey(), r.u64()


def _decode_pool(account: RawAccount, accounts) -> _Pool:
    r = Reader(account.data)
    if account.owner == AMM_V4:
        if len(account.data) != AMM_SIZE:
            raise DecoderLayoutError(
                f'{account.pubkey}: AMM v4 size {len(account.data)}'
            )
        pnl = (r.at(192).u64(), r.u64())
        vaults = (r.at(336).pubkey(), r.pubkey())
        mints = (r.pubkey(), r.pubkey())
        lp_mint = r.pubkey()
        fees, lp_total, kind = pnl, r.at(720).u64(), 'AMM v4'
    else:
        expect(account, CPMM_DISC, CPMM_SIZE)
        vaults = (r.at(72).pubkey(), r.pubkey())
        lp_mint = r.pubkey()
        mints = (r.pubkey(), r.pubkey())
        lp_total, kind = r.at(333).u64(), 'CPMM'
        # protocol + fund + creator fees sit in the vaults but belong to no LP
        fees = tuple(
            sum(r.at(o + 8 * k).u64() for o in (341, 357, 397)) for k in (0, 1)
        )
    reserves = []
    for vault, mint, fee in zip(vaults, mints, fees):
        vault_mint, _, amount = _token(_account(accounts, vault))
        if vault_mint != mint or amount < fee:
            raise DecoderLayoutError(f'{account.pubkey}: vault {vault} inconsistent')
        reserves.append(amount - fee)
    return _Pool(account.pubkey, lp_mint, mints, tuple(reserves), lp_total, kind)


def _rewards_v6(state, ledger, deposited, lp_staked, now):
    """Pending rewards per reward slot, advanced to the Clock's unix time."""
    s = Reader(state.data)
    if s.u64() != 1:
        raise DecoderLayoutError(f'{state.pubkey}: farm v6 state tag')
    count, multiplier = s.at(24).u64(), s.u128()
    if count > 5 or not multiplier:
        raise DecoderLayoutError(f'{state.pubkey}: farm v6 reward header')
    out = []
    for i in range(count):
        s.at(136 + 304 * i)
        on, opened, end, last, total, emitted = (s.u64() for _ in range(6))
        per_second = s.skip(8).u64()
        acc = s.u128()
        mint = s.skip(32).pubkey()
        t = min(now, end)
        if on and opened < t and t > last and lp_staked:
            acc += (
                min((t - last) * per_second, total - emitted) * multiplier // lp_staked
            )
        debt = Reader(ledger.data, 88 + 16 * i).u128()
        if mint != NO_KEY:
            out.append((mint, max(0, deposited * acc // multiplier - debt)))
    return out


def _rewards_legacy(version, state, ledger, deposited, lp_staked, slot, accounts):
    """v3 (one reward) / v5 (two) pending rewards, advanced to the Clock's slot."""
    s = Reader(state.data)
    multiplier = LEGACY_MULTIPLIER[version]
    last = s.at(184).u64()
    out = []
    for i, (vault_at, share_at, per_slot_at) in enumerate(LEGACY_REWARDS[version]):
        vault = s.at(vault_at).pubkey()
        per_share, per_slot = s.at(share_at).u128(), s.at(per_slot_at).u64()
        if slot > last and lp_staked:
            per_share += per_slot * (slot - last) * multiplier // lp_staked
        debt = Reader(ledger.data, 80 + 16 * i).u128()
        pending = deposited * per_share // multiplier - debt
        if vault != NO_KEY and pending > 0:
            out.append((_token(_account(accounts, vault))[0], pending))
    return out


def _pool(protocol, pk, name, amounts, ctx):
    items = [
        item(mint, amount, asset_type, ctx)
        for (mint, asset_type), amount in amounts.items()
        if amount > 0
    ]
    return [make_pool(protocol, pk, name, items)] if items else []
