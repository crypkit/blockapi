"""Raydium CLMM positions (principal, uncollected fees, pending rewards) and limit
orders (unfilled input, unsettled output).

Math ported from raydium-clmm `libraries/tick_math.rs`, `liquidity_math.rs`,
`states/tick_array.rs`, `states/pool.rs` and `states/limit_order.rs`; positions
match the program's own `decrease_liquidity_v2` simulation exactly.
"""

import time
from collections import Counter
from functools import lru_cache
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
from blockapi.v2.api.solana_defi.rpc import SolanaRpc, memcmp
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
ORDER_DISC = anchor_discriminator('account', 'LimitOrderState')
NONCE_DISC = anchor_discriminator('account', 'LimitOrderNonce')
POSITION_SIZE, POOL_SIZE, TICK_ARRAY_SIZE, LOCK_SIZE, CLOCK_SIZE = (
    281,
    1544,
    10240,
    241,
    40,
)
ORDER_SIZE, NONCE_SIZE = 173, 81
TICKS_PER_ARRAY, TICK_LEN, TICKS_OFFSET = 60, 168, 44
M128 = (1 << 128) - 1
U64_MAX = (1 << 64) - 1
Q64 = 1 << 64
NOT_POSITIONS_MAX = 500_000
NOT_POSITIONS_TTL = 3600  # s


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
class _Order:
    pool: str
    tick: int
    zero_for_one: bool
    phase: int
    total: int
    filled: int
    settle_base: int
    settled_output: int
    unfilled_ratio_x64: int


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
    order_phase: int
    unfilled_ratio_x64: int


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

    # NFT mints with neither a position nor a lock PDA -> when that was seen. The
    # NFT and its PDA are created in one instruction, but the PDA read may hit an
    # RPC node behind the one that served the token accounts, so entries expire.
    _not_positions: dict[str, float] = {}
    # Immutable: position pk -> (pool, tick_lower, tick_upper); pool -> tick spacing.
    _ranges: dict[str, tuple[str, int, int]] = {}
    _spacing: dict[str, int] = {}

    def pdas(self, owner: str, ctx: DecoderContext) -> list[str]:
        mints = self._nft_mints(owner, ctx)
        return (
            [position_pda(m) for m in mints]
            + [lock_pda(m) for m in mints]
            + [nonce_pda(owner)]
        )

    def fetch(
        self, rpc: SolanaRpc, owner: str, ctx: DecoderContext
    ) -> dict[str, RawAccount]:
        positions, locks = {}, {}
        for mint in self._nft_mints(owner, ctx):
            pos_pk, lock_pk = position_pda(mint), lock_pda(mint)
            if pos_pk not in ctx.pda_accounts or lock_pk not in ctx.pda_accounts:
                continue  # token accounts changed since pdas(); next run has it
            pos, lock = ctx.pda_accounts[pos_pk], ctx.pda_accounts[lock_pk]
            if pos is None and lock is None:
                self._remember_not_position(mint)
            if pos is not None and pos.owner == CLMM:
                positions[pos_pk] = pos
            if lock is not None and lock.owner == LOCK:
                locks[lock_pk] = lock
        orders = self._orders(rpc, owner, ctx)
        if not positions and not locks and not orders:
            return {}

        for pk, account in positions.items():
            pos = _position(account)
            self._ranges[pk] = (pos.pool, pos.tick_lower, pos.tick_upper)
        lock_positions = dict(_lock_position(a) for a in locks.values())
        self._read_immutables(
            rpc,
            lock_positions,
            {p for p, _, _ in map(self._ranges.get, positions)}
            | set(lock_positions.values())
            | {o.pool for o in orders.values()},
        )

        # Pool, tick arrays and position (or order) must share a slot, or fee
        # growth inside can underflow: each group goes whole into one read.
        groups = {}
        for pk in [*positions, *lock_positions]:
            pool, lo, hi = self._ranges[pk]
            ticks = [tick_array_pda(pool, t, self._spacing[pool]) for t in (lo, hi)]
            groups.setdefault(pool, []).append([pool, pk, *ticks])
        for pk, order in orders.items():
            ticks = [tick_array_pda(order.pool, order.tick, self._spacing[order.pool])]
            groups.setdefault(order.pool, []).append([order.pool, pk, *ticks])

        own = {**locks}
        mine = {*positions, *lock_positions, *orders}
        for chunk in _chunks([g for gs in groups.values() for g in gs]):
            for pk, account in rpc.get_multiple_accounts(chunk).items():
                if pk in mine:
                    if account is None and pk not in orders:
                        raise DecoderLayoutError(f'position {pk} closed while fetching')
                    if account is not None:  # a closed order is simply gone
                        own[pk] = account
                elif account is None:
                    continue  # a missing tick array raises in parse if it is needed
                elif pk not in ctx.shared or ctx.shared[pk].slot == account.slot:
                    ctx.shared[pk] = account
                else:  # read again in a later chunk at another slot
                    own[_at_slot(pk, account.slot)] = account
        return own

    def parse(
        self, owner: str, accounts: dict[str, RawAccount], ctx: DecoderContext
    ) -> list[Pool]:
        locked = {}
        for account in accounts.values():
            if account.owner == LOCK:
                position_pk, _ = _lock_position(account)
                locked[position_pk] = Reader(account.data, 137).pubkey()

        pools, now = [], None
        for pk, account in accounts.items():
            if account.owner == LOCK or '@' in pk:
                continue
            if account.owner != CLMM:
                raise DecoderLayoutError(f'{pk}: unexpected owner {account.owner}')
            if account.data.startswith(ORDER_DISC):
                pools.extend(self._order_pool(pk, account, accounts, ctx))
                continue
            if now is None:
                now = _clock(ctx)
            pos = _position(account)
            pool = _pool(_read_with(ctx, accounts, pos.pool, account))
            if pos.liquidity:
                lower, upper = (
                    _tick(
                        _read_with(
                            ctx,
                            accounts,
                            tick_array_pda(pos.pool, t, pool.tick_spacing),
                            account,
                        ),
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

        in_range = pos.tick_lower <= pool.tick_current < pos.tick_upper
        name = 'Concentrated liquidity ({}{})'.format(
            'in range' if in_range else 'out of range',
            ', locked' if lock_mint else '',
        )
        nfts = {'position_nft': pos.nft_mint}
        if lock_mint:
            nfts['lock_nft'] = lock_mint
        return self._make_pool(pk, name, pool, amounts, nfts, ctx)

    def _order_pool(self, pk, account, accounts, ctx) -> list[Pool]:
        order = _order(account)
        pool = _pool(_read_with(ctx, accounts, order.pool, account))
        ta = tick_array_pda(order.pool, order.tick, pool.tick_spacing)
        tick = _tick(
            _read_with(ctx, accounts, ta, account),
            order.pool,
            order.tick,
            pool.tick_spacing,
        )
        unfilled, output = order_amounts(order, tick)
        mints = (pool.mint0, pool.mint1)
        if not order.zero_for_one:
            mints = mints[::-1]
        amounts = Counter(
            {
                (mints[0], AssetType.DEPOSITED): unfilled,
                (mints[1], AssetType.DEPOSITED): output,
            }
        )
        return self._make_pool(pk, 'Limit order', pool, amounts, {}, ctx)

    def _make_pool(self, pk, name, pool, amounts, raw, ctx) -> list[Pool]:
        items = [
            item(mint, amount, asset_type, ctx)
            for (mint, asset_type), amount in amounts.items()
            if amount > 0
        ]
        if not items:
            return []
        # No position_index: the source id must stay `sol_raydium-<pk>` (<= 64
        # chars) so the backend can keep a failed protocol's sources by prefix.
        pool_info = PoolInfo.from_api(
            pool_id=pk,
            project_id=self.protocol.protocol_id,
            name=name,
            tokens=[pool.mint0, pool.mint1],
        )
        return [
            Pool.from_api(
                pool_info=pool_info,
                protocol=self.protocol,
                items=[
                    attr.evolve(
                        i,
                        protocol=self.protocol,
                        pool_info=pool_info,
                        raw={**i.raw, **raw},
                    )
                    for i in items
                ],
            )
        ]

    def _nft_mints(self, owner: str, ctx: DecoderContext) -> list[str]:
        """Mints of the owner's NFTs (amount 1, decimals 0) not known as non-positions."""
        mints, fresh_after = [], time.monotonic() - NOT_POSITIONS_TTL
        for account in ctx.token_accounts(owner):
            info = SolanaApi._extract_token_info(account)
            amount = info['tokenAmount']
            if (
                amount['amount'] == '1'
                and amount['decimals'] == 0
                and self._not_positions.get(info['mint'], 0) < fresh_after
            ):
                mints.append(info['mint'])
        return mints

    def _remember_not_position(self, mint: str) -> None:
        cache = RaydiumClmmDecoder._not_positions
        if len(cache) >= NOT_POSITIONS_MAX:
            cache.clear()  # shortcut: drop all at the bound; LRU only if this churns
        cache[mint] = time.monotonic()

    def _orders(self, rpc: SolanaRpc, owner: str, ctx: DecoderContext) -> dict:
        """Limit orders, searched only for owners that ever opened one.

        Opening an order creates the owner's never-closed nonce account; every
        owner seen on chain (2026-12) has the one at nonce index 0.
        """
        nonce = ctx.pda_accounts.get(nonce_pda(owner))
        if nonce is None or nonce.owner != CLMM:
            return {}
        expect(nonce, NONCE_DISC, NONCE_SIZE)
        found = rpc.get_program_accounts(
            CLMM, [memcmp(0, ORDER_DISC), memcmp(40, owner)]
        )
        return {a.pubkey: _order(a) for a in found}

    def _read_immutables(
        self, rpc: SolanaRpc, lock_positions: dict[str, str], pools: set[str]
    ) -> None:
        """Ranges of locked positions and pool tick spacings, read once per process."""
        new_locks = [pk for pk in lock_positions if pk not in self._ranges]
        new_pools = sorted(pools - self._spacing.keys())
        if not new_locks and not new_pools:
            return
        read = rpc.get_multiple_accounts(new_locks + new_pools)
        for pk in new_locks:
            if read[pk] is None:
                raise DecoderLayoutError(f'locked position {pk} not found')
            pos = _position(read[pk])
            self._ranges[pk] = (pos.pool, pos.tick_lower, pos.tick_upper)
        for pool in new_pools:
            if read[pool] is None:
                raise DecoderLayoutError(f'pool {pool} not found')
            self._spacing[pool] = _pool(read[pool]).tick_spacing


# ---------------------------------------------------------------- accounts


def _chunks(groups: list[list[str]]) -> list[list[str]]:
    """Packs whole groups into reads of at most SolanaRpc.CHUNK keys; the clock
    (reward time only) goes in the first."""
    chunks, chunk = [], [CLOCK]
    for group in groups:
        merged = list(dict.fromkeys(chunk + group))
        if len(merged) > SolanaRpc.CHUNK:
            chunks.append(chunk)
            merged = list(dict.fromkeys(group))
        chunk = merged
    return chunks + [chunk]


def _at_slot(pk: str, slot: int) -> str:
    return f'{pk}@{slot}'


def _read_with(
    ctx: DecoderContext, accounts: dict[str, RawAccount], pk: str, read: RawAccount
) -> RawAccount:
    """The copy of `pk` read in the same slot as `read`."""
    shared = ctx.shared.get(pk)
    if shared is not None and shared.slot == read.slot:
        return shared
    account = accounts.get(_at_slot(pk, read.slot))
    if account is None:
        raise DecoderLayoutError(
            f'{pk} missing or read at another slot than {read.pubkey}'
        )
    return account


def _clock(ctx: DecoderContext) -> int:
    clock = ctx.shared.get(CLOCK)
    if clock is None or clock.owner != SYSVAR or len(clock.data) != CLOCK_SIZE:
        raise DecoderLayoutError('clock sysvar missing or malformed')
    return Reader(clock.data, 32).i64()


@lru_cache(maxsize=65536)
def position_pda(nft_mint: str) -> str:
    return find_program_address([b'position', base58.b58decode(nft_mint)], CLMM)[0]


@lru_cache(maxsize=65536)
def lock_pda(nft_mint: str) -> str:
    return find_program_address([b'locked_position', base58.b58decode(nft_mint)], LOCK)[
        0
    ]


@lru_cache(maxsize=65536)
def nonce_pda(owner: str, index: int = 0) -> str:
    return find_program_address([base58.b58decode(owner), bytes([index])], CLMM)[0]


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


def _order(account: RawAccount) -> _Order:
    expect(account, ORDER_DISC, ORDER_SIZE)
    r = Reader(account.data, 8)
    pool = r.pubkey()
    r.skip(32)  # owner
    tick, zero_for_one, phase = r.i32(), r.bool(), r.u64()
    total, filled, settle_base, settled_output = r.u64(), r.u64(), r.u64(), r.u64()
    ratio = r.skip(8).u128()  # after open_time
    return _Order(
        pool,
        tick,
        zero_for_one,
        phase,
        total,
        filled,
        settle_base,
        settled_output,
        ratio,
    )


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
    fee_growth = (r.u128(), r.u128())
    reward_growths = (r.u128(), r.u128(), r.u128())
    phase = r.u64()
    ratio = r.skip(16).u128()  # after orders_amount, part_filled_orders_remaining
    return _Tick(fee_growth, reward_growths, phase, ratio)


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


def price_at_tick(tick: int, round_up: bool) -> int:
    """Token 0 price (Q64.64): sqrt_price^2 / Q64."""
    prod = sqrt_price_at_tick(tick) ** 2
    return (prod + (Q64 - 1 if round_up else 0)) >> 64


def limit_order_output(amount_in: int, tick: int, zero_for_one: bool) -> int:
    price = price_at_tick(tick, not zero_for_one)
    out = amount_in * price // Q64 if zero_for_one else amount_in * Q64 // price
    if out > U64_MAX:
        raise DecoderLayoutError(f'implausible limit order output {out}')
    return out


def order_amounts(order: _Order, tick: _Tick) -> tuple[int, int]:
    """(unfilled input, unsettled output), as `settle_filled_order` computes them."""
    unfilled = order.total - order.filled
    if order.settle_base == 0 or order.phase == tick.order_phase:
        return unfilled, 0
    if order.phase + 1 == tick.order_phase:  # its cohort is partly filled
        num = order.settle_base * tick.unfilled_ratio_x64
        remaining, rest = divmod(num, order.unfilled_ratio_x64)
        filled = order.settle_base - remaining
        if filled <= 0:
            return unfilled, 0
        effective = filled - 1 if rest else filled  # program's dust deduction
        output = limit_order_output(effective, order.tick, order.zero_for_one)
        return remaining, max(output - order.settled_output, 0)
    if order.phase + 2 <= tick.order_phase:  # fully filled
        output = limit_order_output(order.settle_base, order.tick, order.zero_for_one)
        return 0, max(output - order.settled_output, 0)
    raise DecoderLayoutError(
        f'order phase {order.phase} ahead of tick {tick.order_phase}'
    )
