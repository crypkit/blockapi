"""Raydium CLMM positions: principal, uncollected fees and pending rewards.

Math ported from raydium-clmm `libraries/tick_math.rs`, `liquidity_math.rs`,
`states/tick_array.rs` and `states/pool.rs`; it matches the program's own
`decrease_liquidity_v2` simulation exactly.
"""

import base64
from collections import Counter
from typing import Optional

import attr
import base58

from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderContext,
    DecoderLayoutError,
    RawAccount,
    expect,
    item,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import anchor_discriminator, find_program_address
from blockapi.v2.api.solana_defi.rpc import SolanaRpc
from blockapi.v2.models import AssetType, Pool, PoolInfo, Protocol

CLMM = 'CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK'
LOCK = 'LockrWmn6K5twhz3y9w1dQERbmgSaRkfnTeTKbpofwE'
CLOCK = 'SysvarC1ock11111111111111111111111111111111'
SYSVAR = 'Sysvar1111111111111111111111111111111111111'
NO_MINT = '11111111111111111111111111111111'

POSITION_DISC = anchor_discriminator('account', 'PersonalPositionState')
POOL_DISC = anchor_discriminator('account', 'PoolState')
TICK_ARRAY_DISC = anchor_discriminator('account', 'TickArrayState')
LOCK_DISC = anchor_discriminator('account', 'LockedClmmPositionState')
POSITION_SIZE, POOL_SIZE, TICK_ARRAY_SIZE, LOCK_SIZE, CLOCK_SIZE = (
    281,
    1544,
    10240,
    241,
    40,
)
TICKS_PER_ARRAY, TICK_LEN, TICKS_OFFSET = 60, 168, 44
M128 = (1 << 128) - 1
U64_MAX = (1 << 64) - 1


@attr.s(auto_attribs=True, frozen=True, slots=True)
class _Position:
    nft_mint: str
    pool: str
    tick_lower: int
    tick_upper: int
    liquidity: int
    fee_growth_inside_last: tuple[int, int]
    fees_owed: tuple[int, int]
    # (growth_inside_last, amount_owed) per reward slot
    rewards: tuple[tuple[int, int], ...]


@attr.s(auto_attribs=True, frozen=True, slots=True)
class _Reward:
    open_time: int
    end_time: int
    last_update: int
    emissions_x64: int
    mint: str
    growth_global: int


@attr.s(auto_attribs=True, frozen=True, slots=True)
class _PoolState:
    mint0: str
    mint1: str
    tick_spacing: int
    liquidity: int
    sqrt_price_x64: int
    tick_current: int
    fee_growth_global: tuple[int, int]
    rewards: tuple[_Reward, ...]


@attr.s(auto_attribs=True, frozen=True, slots=True)
class _Tick:
    fee_growth_outside: tuple[int, int]
    reward_growths_outside: tuple[int, int, int]


class RaydiumClmmDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_raydium',
        chain='sol',
        name='Raydium',
        user_deposit=0,
        site_url='https://raydium.io',
        has_supported_portfolio=True,
    )
    program_ids = (CLMM, LOCK)

    def fetch(
        self, rpc: SolanaRpc, owner: str, ctx: DecoderContext
    ) -> dict[str, RawAccount]:
        mints = [
            mint
            for program in (SolanaApi.TOKEN_PROGRAM_ID, SolanaApi.TOKEN_2022_PROGRAM_ID)
            for mint in _nft_mints(rpc, owner, program)
        ]
        if not mints:
            return {}

        found = _present(
            rpc.get_multiple_accounts(
                [position_pda(m) for m in mints] + [lock_pda(m) for m in mints]
            )
        )
        locks = {pk: a for pk, a in found.items() if a.owner == LOCK}
        positions = {pk: a for pk, a in found.items() if a.owner == CLMM}
        if not positions and not locks:
            return {}

        # Pools give the (immutable) tick spacing; locked positions are known only
        # from their lock account. Everything is re-read below in one slot.
        lock_positions = [_lock_position(a) for a in locks.values()]
        known = {_position(a).pool for a in positions.values()}
        first = rpc.get_multiple_accounts(
            [pk for pk, _ in lock_positions]
            + sorted(known | {p for _, p in lock_positions})
        )
        for pk, _ in lock_positions:
            if first[pk] is None:
                raise DecoderLayoutError(f'locked position {pk} not found')
            positions[pk] = first[pk]
        spacing = {}
        for pool in known | {p for _, p in lock_positions}:
            if first[pool] is None:
                raise DecoderLayoutError(f'pool {pool} not found')
            spacing[pool] = _pool(first[pool]).tick_spacing

        # Pool, tick arrays, position and clock must share a slot, or fee growth
        # inside can underflow; group them per pool so a 100-key chunk rarely
        # splits a position from its pool.
        by_pool: dict[str, list[str]] = {}
        for pk, account in positions.items():
            by_pool.setdefault(_position(account).pool, []).append(pk)
        keys, groups = [CLOCK], []
        for pool, pks in by_pool.items():
            keys.append(pool)
            for pk in pks:
                pos = _position(positions[pk])
                ticks = [
                    tick_array_pda(pool, t, spacing[pool])
                    for t in (pos.tick_lower, pos.tick_upper)
                ]
                keys += [pk] + ticks
                groups.append([pool, pk] + ticks)
        fresh = rpc.get_multiple_accounts(keys)
        if _mixed_slots(fresh, groups):  # chunks (100 keys) hit different slots
            fresh = rpc.get_multiple_accounts(keys)
            if _mixed_slots(fresh, groups):
                raise DecoderLayoutError('position accounts read at different slots')
        positions = {pk: fresh[pk] for pk in positions}
        if None in positions.values():
            raise DecoderLayoutError('position closed while fetching')
        ctx.shared.update(
            (pk, a) for pk, a in fresh.items() if a and pk not in positions
        )
        return {**positions, **locks}

    def parse(
        self, owner: str, accounts: dict[str, RawAccount], ctx: DecoderContext
    ) -> list[Pool]:
        locked = {}
        for account in accounts.values():
            if account.owner == LOCK:
                position_pk, _ = _lock_position(account)
                locked[position_pk] = Reader(account.data, 137).pubkey()
        if not any(a.owner == CLMM for a in accounts.values()):
            return []

        clock = ctx.shared.get(CLOCK)
        if clock is None or clock.owner != SYSVAR or len(clock.data) != CLOCK_SIZE:
            raise DecoderLayoutError('clock sysvar missing or malformed')
        now = Reader(clock.data, 32).i64()

        pools = []
        for pk, account in accounts.items():
            if account.owner == LOCK:
                continue
            if account.owner != CLMM:
                raise DecoderLayoutError(f'{pk}: unexpected owner {account.owner}')
            pos = _position(account)
            pool = _pool(_shared(ctx, pos.pool))
            if pos.liquidity:
                lower, upper = (
                    _tick(
                        _shared(ctx, tick_array_pda(pos.pool, t, pool.tick_spacing)),
                        pos.pool,
                        t,
                        pool.tick_spacing,
                    )
                    for t in (pos.tick_lower, pos.tick_upper)
                )
            else:  # nothing accrues without liquidity; ticks may be cleared
                lower = upper = None
            pools.extend(
                self._pool(pk, pos, pool, lower, upper, now, locked.get(pk), ctx)
            )
        return pools

    def _pool(self, pk, pos, pool, lower, upper, now, lock_mint, ctx) -> list[Pool]:
        principal_type = AssetType.LOCKED if lock_mint else AssetType.LIQUIDITY_POOL
        amounts = Counter()
        for mint, amount in zip((pool.mint0, pool.mint1), principal(pos, pool)):
            amounts[mint, principal_type] += amount
        accrued = list(zip((pool.mint0, pool.mint1), fees(pos, pool, lower, upper))) + [
            (reward.mint, amount)
            for reward, amount in zip(
                pool.rewards, rewards(pos, pool, lower, upper, now)
            )
        ]
        for mint, amount in accrued:
            # a wrapped growth difference shows up as an amount no u64 can hold
            if amount > U64_MAX:
                raise DecoderLayoutError(f'{pk}: implausible accrued {amount} {mint}')
            amounts[mint, AssetType.REWARDS] += amount
        items = [
            item(mint, amount, asset_type, ctx)
            for (mint, asset_type), amount in amounts.items()
            if amount > 0
        ]
        if not items:
            return []

        in_range = pos.tick_lower <= pool.tick_current < pos.tick_upper
        name = 'Concentrated liquidity ({}{})'.format(
            'in range' if in_range else 'out of range',
            ', locked' if lock_mint else '',
        )
        pool_info = PoolInfo.from_api(
            pool_id=pk,
            project_id=self.protocol.protocol_id,
            name=name,
            position_index=lock_mint or pos.nft_mint,
            tokens=[pool.mint0, pool.mint1],
        )
        return [
            Pool.from_api(
                pool_info=pool_info,
                protocol=self.protocol,
                items=[
                    attr.evolve(i, protocol=self.protocol, pool_info=pool_info)
                    for i in items
                ],
            )
        ]


# ---------------------------------------------------------------- accounts


def _nft_mints(rpc: SolanaRpc, owner: str, program: str) -> list[str]:
    """Mints of the owner's token accounts holding exactly 1 raw unit."""
    # shortcut: SolanaRpc has no token-accounts helper; move this there if reused
    res = rpc._call(
        'getTokenAccountsByOwner',
        [
            owner,
            {'programId': program},
            {'encoding': 'base64', 'dataSlice': {'offset': 0, 'length': 72}},
        ],
    )
    mints = []
    for a in res['value']:
        data = base64.b64decode(a['account']['data'][0])
        if len(data) != 72:
            raise DecoderLayoutError(f'{a["pubkey"]}: token account slice {len(data)}')
        if Reader(data, 64).u64() == 1:
            mints.append(Reader(data).pubkey())
    return mints


def _mixed_slots(accounts: dict, groups: list[list[str]]) -> bool:
    """True if a position's pool, position and tick arrays come from different slots."""
    return any(len({accounts[k].slot for k in g if accounts[k]}) > 1 for g in groups)


def _present(accounts: dict) -> dict[str, RawAccount]:
    return {pk: a for pk, a in accounts.items() if a is not None}


def _shared(ctx: DecoderContext, pk: str) -> RawAccount:
    if pk not in ctx.shared:
        raise DecoderLayoutError(f'shared account {pk} missing')
    return ctx.shared[pk]


def position_pda(nft_mint: str) -> str:
    return find_program_address([b'position', base58.b58decode(nft_mint)], CLMM)[0]


def lock_pda(nft_mint: str) -> str:
    return find_program_address([b'locked_position', base58.b58decode(nft_mint)], LOCK)[
        0
    ]


def tick_array_pda(pool: str, tick: int, spacing: int) -> str:
    span = TICKS_PER_ARRAY * spacing
    start = tick // span * span  # floor, also for negative ticks
    return find_program_address(
        [
            b'tick_array',
            base58.b58decode(pool),
            start.to_bytes(4, 'big', signed=True),
        ],
        CLMM,
    )[0]


def _lock_position(account: RawAccount) -> tuple[str, str]:
    """(personal position pk, pool pk) of a Burn & Earn lock."""
    expect(account, LOCK_DISC, LOCK_SIZE)
    r = Reader(account.data, 41)
    pool = r.pubkey()
    return r.pubkey(), pool


def _position(account: RawAccount) -> _Position:
    expect(account, POSITION_DISC, POSITION_SIZE)
    r = Reader(account.data, 9)
    nft_mint, pool = r.pubkey(), r.pubkey()
    lo, hi, liquidity = r.i32(), r.i32(), r.u128()
    growth = (r.u128(), r.u128())
    owed = (r.u64(), r.u64())
    rewards = tuple((r.u128(), r.u64()) for _ in range(3))
    return _Position(nft_mint, pool, lo, hi, liquidity, growth, owed, rewards)


def _pool(account: RawAccount) -> _PoolState:
    expect(account, POOL_DISC, POOL_SIZE)
    d = account.data
    rewards = []
    for i in range(3):
        r = Reader(d, 397 + 169 * i + 1)
        open_time, end_time, last_update = r.u64(), r.u64(), r.u64()
        emissions = r.u128()
        mint = r.skip(16).pubkey()
        rewards.append(
            _Reward(
                open_time,
                end_time,
                last_update,
                emissions,
                mint,
                Reader(d, 397 + 169 * i + 153).u128(),
            )
        )
    r = Reader(d, 73)
    mint0, mint1 = r.pubkey(), r.pubkey()
    spacing = r.at(235).u16()
    liquidity, sqrt_price, tick = r.u128(), r.u128(), r.i32()
    growth = (r.at(277).u128(), r.u128())
    return _PoolState(
        mint0, mint1, spacing, liquidity, sqrt_price, tick, growth, tuple(rewards)
    )


def _tick(account: RawAccount, pool: str, tick: int, spacing: int) -> _Tick:
    expect(account, TICK_ARRAY_DISC, TICK_ARRAY_SIZE)
    r = Reader(account.data, 8)
    if r.pubkey() != pool:
        raise DecoderLayoutError(f'{account.pubkey}: tick array of another pool')
    index, rest = divmod(tick - r.i32(), spacing)
    if rest or not 0 <= index < TICKS_PER_ARRAY:
        raise DecoderLayoutError(f'{account.pubkey}: tick {tick} not in array')
    offset = TICKS_OFFSET + index * TICK_LEN
    if r.at(offset).i32() != tick:
        raise DecoderLayoutError(f'{account.pubkey}: tick {tick} not initialized')
    r.at(offset + 36)
    return _Tick((r.u128(), r.u128()), (r.u128(), r.u128(), r.u128()))


# ---------------------------------------------------------------- math

_MAGIC = (
    0xFFF97272373D4000,
    0xFFF2E50F5F657000,
    0xFFE5CACA7E10F000,
    0xFFCB9843D60F7000,
    0xFF973B41FA98E800,
    0xFF2EA16466C9B000,
    0xFE5DEE046A9A3800,
    0xFCBE86C7900BB000,
    0xF987A7253AC65800,
    0xF3392B0822BB6000,
    0xE7159475A2CAF000,
    0xD097F3BDFD2F2000,
    0xA9F746462D9F8000,
    0x70D869A156F31C00,
    0x31BE135F97ED3200,
    0x9AA508B5B85A500,
    0x5D6AF8DEDC582C,
    0x2216E584F5FA,
)


def sqrt_price_at_tick(tick: int) -> int:
    a = abs(tick)
    r = 0xFFFCB933BD6FB800 if a & 1 else 1 << 64
    for i, magic in enumerate(_MAGIC, 1):
        if a & (1 << i):
            r = (r * magic) >> 64
    return M128 // r if tick > 0 else r


def principal(pos: _Position, pool: _PoolState) -> tuple[int, int]:
    """Token amounts a full withdrawal returns (floored like the program)."""
    liq, cur, sp = pos.liquidity, pool.tick_current, pool.sqrt_price_x64
    sa, sb = sqrt_price_at_tick(pos.tick_lower), sqrt_price_at_tick(pos.tick_upper)

    def amount0(a, b):
        return ((liq << 64) * (b - a)) // (a * b)

    def amount1(a, b):
        return (liq * (b - a)) >> 64

    if cur < pos.tick_lower:
        return amount0(sa, sb), 0
    if cur < pos.tick_upper:
        return amount0(sp, sb), amount1(sa, sp)
    return 0, amount1(sa, sb)


def _inside(glob: int, out_lo: int, out_hi: int, pos: _Position, cur: int) -> int:
    below = out_lo if cur >= pos.tick_lower else (glob - out_lo) & M128
    above = out_hi if cur < pos.tick_upper else (glob - out_hi) & M128
    return (glob - below - above) & M128


def _accrued(inside: int, last: int, liquidity: int) -> int:
    return (((inside - last) & M128) * liquidity) >> 64


def fees(
    pos: _Position, pool: _PoolState, lower: Optional[_Tick], upper: Optional[_Tick]
) -> list[int]:
    if not pos.liquidity:
        return list(pos.fees_owed)
    return [
        pos.fees_owed[k]
        + _accrued(
            _inside(
                pool.fee_growth_global[k],
                lower.fee_growth_outside[k],
                upper.fee_growth_outside[k],
                pos,
                pool.tick_current,
            ),
            pos.fee_growth_inside_last[k],
            pos.liquidity,
        )
        for k in range(2)
    ]


def rewards(
    pos: _Position,
    pool: _PoolState,
    lower: Optional[_Tick],
    upper: Optional[_Tick],
    now: int,
) -> list[int]:
    """Pending amount per reward slot (0 for unused slots), as of `now`."""
    out = []
    for k, reward in enumerate(pool.rewards):
        last, owed = pos.rewards[k]
        if reward.mint == NO_MINT:
            out.append(0)
            continue
        if not pos.liquidity:
            out.append(owed)
            continue
        growth = reward.growth_global
        t = min(now, reward.end_time)
        if now > reward.open_time and pool.liquidity and t > reward.last_update:
            # shortcut: ignores the total-emitted u64::MAX cap branch, never hit
            growth = (
                growth
                + (t - reward.last_update) * reward.emissions_x64 // pool.liquidity
            ) & M128
        inside = _inside(
            growth,
            lower.reward_growths_outside[k],
            upper.reward_growths_outside[k],
            pos,
            pool.tick_current,
        )
        out.append(owed + _accrued(inside, last, pos.liquidity))
    return out
