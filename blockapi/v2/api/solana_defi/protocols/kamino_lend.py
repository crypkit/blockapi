"""Kamino Lend (klend): obligations in every market, every obligation type.

One program serves all lending markets, and multiply/leverage/fixed-rate
positions are obligations with another `tag`, so one gPA by owner finds them
all. Accounts are zero-copy, so offsets are fixed (on-chain IDL, klend 1.25).

Reserves are refreshed only when someone touches them, so interest is
projected from the reserve's `last_update` to now, the way the program's next
`refresh_reserve` would (`compound_interest` in klend `reserve.rs`).

Ctokens outside obligations are one pool per reserve: those queued in a
`WithdrawTicket` (DEPOSITED: a crank pays them out, there is no claim step) and
kTokens held in the wallet (LENDING; claimed via `receipt_mints` from the
reserves' ctoken mints, so SolanaApi drops them from the wallet).

Not covered: farm rewards. kVaults are `kamino_vaults`.
"""

from collections import defaultdict
from datetime import datetime
from decimal import Decimal

import attr

from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    RawAccount,
    expect,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import anchor_discriminator
from blockapi.v2.api.solana_defi.rpc import memcmp
from blockapi.v2.models import AssetType, Protocol

PROGRAM = 'KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD'
NULL = '11111111111111111111111111111111'

OBLIGATION_DISC = anchor_discriminator('account', 'Obligation')
OBLIGATION_SIZE = 3344
RESERVE_DISC = anchor_discriminator('account', 'Reserve')
RESERVE_SIZE = 8624
MARKET_DISC = anchor_discriminator('account', 'LendingMarket')
MARKET_SIZE = 4664
TICKET_DISC = anchor_discriminator('account', 'WithdrawTicket')
TICKET_SIZE = 520

SF = 1 << 60  # `Sf` / BigFraction values carry 60 fractional bits
SLOTS_PER_YEAR = 63_072_000
SECONDS_PER_YEAR = 31_536_000
BASIS_PER_SLOT, BASIS_PER_SECOND = 0, 1  # config.interestRateBasis


@attr.s(auto_attribs=True, frozen=True, slots=True)
class Obligation:
    market: str
    deposits: list[tuple[str, int]]  # (reserve, ctokens)
    borrows: list[tuple[str, int, int]]  # (reserve, cumulative rate, borrowed sf)


@attr.s(auto_attribs=True, frozen=True, slots=True)
class Reserve:
    mint: str
    market: str
    collateral_mint: str
    total_supply_sf: Decimal  # projected to now
    ctoken_supply: int
    cumulative_borrow_rate: Decimal  # projected to now, same scale as obligation's

    def deposit(self, ctokens: int) -> int:
        if not self.ctoken_supply:
            return ctokens
        return int(ctokens * self.total_supply_sf / (SF * self.ctoken_supply))

    def borrow(self, obligation_rate: int, borrowed_sf: int) -> int:
        if not borrowed_sf:
            return 0
        if not obligation_rate:
            raise DecoderLayoutError('borrow with zero cumulative borrow rate')
        return int(borrowed_sf * self.cumulative_borrow_rate / obligation_rate / SF)


def decode_obligation(account: RawAccount, owner: str) -> Obligation:
    expect(account, OBLIGATION_DISC, OBLIGATION_SIZE)
    r = Reader(account.data, 32)
    market, obligation_owner = r.pubkey(), r.pubkey()
    if obligation_owner != owner:
        raise DecoderLayoutError(f'{account.pubkey}: owner {obligation_owner}')

    deposits = []
    for i in range(8):
        reserve = r.at(96 + i * 136).pubkey()
        if reserve != NULL:
            deposits.append((reserve, r.u64()))
    borrows = []
    for i in range(5):
        reserve = r.at(1208 + i * 200).pubkey()
        if reserve != NULL:
            rate = int.from_bytes(r.bytes(32), 'little')
            borrows.append((reserve, rate, r.skip(24).u128()))
    return Obligation(market, deposits, borrows)


def decode_reserve(account: RawAccount, now: datetime) -> Reserve:
    expect(account, RESERVE_DISC, RESERVE_SIZE)
    r = Reader(account.data, 16)
    last_slot = r.u64()
    last_timestamp = r.skip(4).u32()
    market = r.pubkey()
    mint = r.at(128).pubkey()
    available, borrowed_sf = r.at(224).u64(), r.u128()
    rate = int.from_bytes(r.at(296).bytes(32), 'little')
    fees_sf = r.at(344).u128() + r.u128() + r.u128()
    collateral_mint, ctoken_supply = r.at(2560).pubkey(), r.u64()
    host_fixed = Decimal(r.at(4858).u16()) / 10_000
    basis = r.at(4865).u8()
    take = Decimal(r.at(4870).u8()) / 100
    r.at(4920)
    curve = [(r.u32(), r.u32()) for _ in range(11)]

    if basis == BASIS_PER_SECOND:
        # A per-second reserve always has a timestamp; 0 only predates v1.25.
        elapsed = int(now.timestamp()) - last_timestamp if last_timestamp else 0
        per_year = SECONDS_PER_YEAR
    elif basis == BASIS_PER_SLOT:
        elapsed, per_year = account.slot - last_slot, SLOTS_PER_YEAR
    else:
        raise DecoderLayoutError(f'{account.pubkey}: interest basis {basis}')
    elapsed = max(elapsed, 0)

    total_sf = available * SF + borrowed_sf - fees_sf
    utilization = Decimal(borrowed_sf) / total_sf if total_sf > 0 else Decimal(0)
    growth = compound(borrow_rate(utilization, curve) + host_fixed, elapsed, per_year)
    fixed_growth = compound(host_fixed, elapsed, per_year)
    # New interest minus the host fixed part and the protocol take goes to depositors.
    supplier_interest = borrowed_sf * (growth - fixed_growth) * (1 - take)
    return Reserve(
        mint=mint,
        market=market,
        collateral_mint=collateral_mint,
        total_supply_sf=total_sf + supplier_interest,
        ctoken_supply=ctoken_supply,
        cumulative_borrow_rate=rate * growth,
    )


def decode_ticket(account: RawAccount, owner: str) -> tuple[str, int]:
    """(reserve, queued ctokens) of a withdraw-queue ticket."""
    expect(account, TICKET_DISC, TICKET_SIZE)
    r = Reader(account.data, 16)
    if r.pubkey() != owner:
        raise DecoderLayoutError(f'{account.pubkey}: ticket owner != {owner}')
    return r.pubkey(), r.at(112).u64()


def borrow_rate(utilization: Decimal, curve: list[tuple[int, int]]) -> Decimal:
    """Piecewise-linear annual borrow rate (`BorrowRateCurve`, bps points)."""
    utilization = min(utilization, Decimal(1)) * 10_000
    for (u0, r0), (u1, r1) in zip(curve, curve[1:]):
        if utilization <= u1:
            if u1 == u0:
                return Decimal(r0) / 10_000
            return (r0 + (r1 - r0) * (utilization - u0) / (u1 - u0)) / 10_000
    return Decimal(curve[-1][1]) / 10_000


def compound(rate: Decimal, n: int, per_year: int) -> Decimal:
    """The program's third-order approximation of (1 + rate/per_year)^n."""
    b = rate / per_year
    return 1 + b * n + b * b * n * (n - 1) / 2 + b**3 * n * (n - 1) * (n - 2) / 6


def market_name(account: RawAccount) -> str:
    expect(account, MARKET_DISC, MARKET_SIZE)
    name = Reader(account.data, 3248).bytes(32).rstrip(b'\0')
    return name.decode('utf-8', 'replace').strip() or account.pubkey


def shared(ctx, pk: str) -> RawAccount:
    if pk not in ctx.shared:
        raise DecoderLayoutError(f'klend account {pk} was not fetched')
    return ctx.shared[pk]


def load(rpc, ctx, keys) -> None:
    """Reads the keys not in ctx.shared yet, in one getMultipleAccounts."""
    if missing := sorted(set(keys) - ctx.shared.keys()):
        fetched = rpc.get_multiple_accounts(missing)
        ctx.shared.update((pk, a) for pk, a in fetched.items() if a)


def ctoken_reserves(rpc) -> dict[str, str]:
    """kToken (collateral) mint -> reserve, of every reserve."""
    return rpc.index(PROGRAM, RESERVE_DISC, 2560)


class KaminoLendDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_kamino',
        chain='sol',
        name='Kamino',
        site_url='https://app.kamino.finance',
        user_deposit=0,
        has_supported_portfolio=True,
    )
    programs = (PROGRAM,)

    def receipt_mints(self, rpc, mints):
        return mints.keys() & ctoken_reserves(rpc).keys()

    def fetch(self, rpc, owner, ctx):
        obligations = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, OBLIGATION_DISC), memcmp(64, owner)]
        )
        # Most ticket owners have no obligation left, so this cannot be gated on
        # the obligations: one more gPA per wallet.
        tickets = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, TICKET_DISC), memcmp(16, owner)]
        )
        keys = set()
        for account in obligations:
            o = decode_obligation(account, owner)
            keys.add(o.market)
            keys.update(d[0] for d in o.deposits)
            keys.update(b[0] for b in o.borrows)
        outside = {decode_ticket(t, owner)[0] for t in tickets}
        if held := self.receipts(ctx):
            outside.update(ctoken_reserves(rpc)[mint] for _, mint, _ in held)
        load(rpc, ctx, keys | outside)
        # Their markets, for the pool name; usually read already.
        load(rpc, ctx, {Reader(shared(ctx, pk).data, 32).pubkey() for pk in outside})
        return {a.pubkey: a for a in obligations + tickets}

    def parse(self, owner, accounts, ctx):
        reserves = {}

        def reserve(pk: str) -> Reserve:
            if pk not in reserves:
                reserves[pk] = decode_reserve(shared(ctx, pk), ctx.now)
            return reserves[pk]

        pools = []
        # reserve -> {asset type: ctokens} queued in tickets or held in the wallet
        outside = defaultdict(lambda: defaultdict(int))
        held = defaultdict(int)  # kToken mint -> amount
        for _, mint, ctokens in self.receipts(ctx):
            held[mint] += ctokens
        for pk, account in sorted(accounts.items()):
            if account.data.startswith(TICKET_DISC):
                reserve_pk, ctokens = decode_ticket(account, owner)
                outside[reserve_pk][AssetType.DEPOSITED] += ctokens
                continue
            o = decode_obligation(account, owner)
            # A market may list one mint in several reserves; one item per mint.
            totals = defaultdict(int)
            for reserve_pk, ctokens in o.deposits:
                res = reserve(reserve_pk)
                totals[res.mint, AssetType.LENDING] += res.deposit(ctokens)
            for reserve_pk, rate, borrowed_sf in o.borrows:
                res = reserve(reserve_pk)
                totals[res.mint, AssetType.LENDING_BORROW] += res.borrow(
                    rate, borrowed_sf
                )
            if max(totals.values(), default=0) > 0:
                name = market_name(shared(ctx, o.market))
                pools += make_pool(self.protocol, pk, name, totals)

        if held:
            by_ctoken = {
                Reader(a.data, 2560).pubkey(): pk
                for pk, a in ctx.shared.items()
                if a.owner == PROGRAM and a.data.startswith(RESERVE_DISC)
            }
            for mint, ctokens in held.items():
                if mint not in by_ctoken:
                    raise DecoderLayoutError(f'reserve of kToken {mint} not fetched')
                outside[by_ctoken[mint]][AssetType.LENDING] += ctokens

        for reserve_pk, ctokens in sorted(outside.items()):
            res = reserve(reserve_pk)
            amounts = {(res.mint, t): res.deposit(c) for t, c in ctokens.items()}
            if max(amounts.values()) > 0:
                name = market_name(shared(ctx, res.market))
                pools += make_pool(self.protocol, reserve_pk, name, amounts)
        return pools
