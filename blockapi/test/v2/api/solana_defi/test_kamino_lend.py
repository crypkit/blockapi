import base64
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import attr
import pytest

from blockapi.test.v2.api.solana_defi.conftest import PREFETCH_CALLS
from blockapi.v2.api.solana import MintInfo, SolanaApi
from blockapi.v2.api.solana_defi import SolanaDefiApi
from blockapi.v2.api.solana_defi.api import _decode
from blockapi.v2.api.solana_defi.base import DecoderLayoutError, RawAccount
from blockapi.v2.api.solana_defi.protocols import kamino_lend
from blockapi.v2.api.solana_defi.protocols.kamino_lend import (
    OBLIGATION_DISC,
    SLOTS_PER_YEAR,
    KaminoLendDecoder,
    borrow_rate,
    compound,
    ctoken_reserve,
    decode_reserve,
)
from blockapi.v2.api.solana_defi.rpc import memcmp
from blockapi.v2.models import AssetType

# Random public wallet found via gPA: vanilla, multiply and leverage
# obligations in the main market.
OWNER = '3JzAM9jAhagjSCM7qnGtQFnVA1qsfP3w2cKjLtX64vyp'
EMPTY_OWNER = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'
MAIN_MARKET = '7u3HeHxYDLhnCoErrtycNokbQYbWGzLs6JSDqGAv5PfF'
SOL_RESERVE = 'd4A2prbA2whesmvHaL88BH6Ewn5N4bTSU2Ze8P6Bc4Q'  # per second
JITOSOL_RESERVE = 'EVbyPKrHG6WBfm4dLxLMJpUDY43cCAcHSpV3KYjKsktW'  # per slot
FETCHED_AT = datetime.fromtimestamp(1796138160, timezone.utc)  # recording time

SOL = 'So11111111111111111111111111111111111111112'
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
JITOSOL = 'J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn'
MSOL = 'mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So'
LEND, BORROW = AssetType.LENDING, AssetType.LENDING_BORROW

EXPECTED = {
    'ADMKzZiLLhz2WpSK4fdoHYhh7HSL83YgqFSDP4uiVZiN': {  # multiply
        (JITOSOL, LEND): 163759246,
        (SOL, BORROW): 107784352,
    },
    'H7EVKo1eWiRrPB41xXo7TkVnUcqM8Ggs8REc7iSzZws5': {  # leverage
        (SOL, LEND): 195261885,
        (USDC, BORROW): 8674333,
    },
    'xVBVZcX3Zna7nKuZ2PjeAWQp2fKQSC9Cs9ZfWRg6ZTD': {  # vanilla
        (SOL, LEND): 336736021,
        (MSOL, LEND): 190107658,
        (JITOSOL, BORROW): 258726698,
    },
}
# Kamino API (obligation metrics history) snapshot taken about an hour earlier.
KAMINO_API = {
    'ADMKzZiLLhz2WpSK4fdoHYhh7HSL83YgqFSDP4uiVZiN': {
        (JITOSOL, LEND): 163759247,
        (SOL, BORROW): 107784071,
    },
    'H7EVKo1eWiRrPB41xXo7TkVnUcqM8Ggs8REc7iSzZws5': {
        (SOL, LEND): 195261515,
        (USDC, BORROW): 8674305,
    },
    'xVBVZcX3Zna7nKuZ2PjeAWQp2fKQSC9Cs9ZfWRg6ZTD': {
        (SOL, LEND): 336735383,
        (MSOL, LEND): 190107658,
        (JITOSOL, BORROW): 258726333,
    },
}


# Random public wallet found via gPA: one obligation, two withdraw-queue tickets
# and unstaked kTokens of the same reserve in the wallet.
QUEUED_OWNER = '3WptyCyWoizMNVX1FQiP4AVSTofuchwNJfpeNz83Zvoy'
QUEUED_AT = datetime.fromtimestamp(1796145588, timezone.utc)
CY_USDC_RESERVE = 'C2Wp6bpsVevig3AZ1KSCkgHZhsWfN2tw9eQ4kG9z7U7J'
CY_USDC_KTOKEN = 'H2B7h13z7FjKcu6q7S77dNBzU5pD2UmXXQ3GNr9Phzk5'
PYUSD = '2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo'
MAIN_MARKET_AUTHORITY = '9DrvZvyWh1HuAoZxvYWMvkf2XCzryCpGgHqrMjyDWpmo'  # PDA(lma)
DEPOSITED = AssetType.DEPOSITED
QUEUED_EXPECTED = {
    'GosSSKNrr51i8W3c6QN8mgBQxCzNvi34DFhPFXbE9DiH': {(PYUSD, LEND): 50028891834},
    CY_USDC_RESERVE: {(USDC, DEPOSITED): 122620555667, (USDC, LEND): 10015840},
}
# ctokens * Kamino API reserve `totalSupply` / ctoken supply, minutes earlier.
QUEUED_API = {(USDC, DEPOSITED): 122620243996, (USDC, LEND): 10015815}


@pytest.fixture(autouse=True)
def _ctoken_cache():
    kamino_lend._ctoken_reserves.clear()
    yield
    kamino_lend._ctoken_reserves.clear()


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [KaminoLendDecoder()]
    return api


@pytest.fixture
def fetched(api, solana_rpc_replay):
    solana_rpc_replay('kamino_lend')
    fetched = api.fetch_pools(OWNER)
    fetched.time = FETCHED_AT
    return fetched


def amounts(pools):
    return {
        p.pool_info.pool_id: {
            (i.coin.address, i.asset_type): int(i.raw['amount']) for i in p.items
        }
        for p in pools
    }


def test_obligations_of_every_type(api, fetched):
    # obligations, tickets, 2x token accounts, wallet mints, reserves
    assert fetched.data['rpc_calls'] == 6 + PREFETCH_CALLS
    pools = api.parse_pools(fetched).data

    assert amounts(pools) == EXPECTED
    for pool in pools:
        assert pool.protocol.protocol_id == 'sol_kamino'
        assert pool.protocol.has_supported_portfolio
        assert pool.pool_info.name == 'SOL/BTC Market'
        assert len({(i.coin.address, i.asset_type) for i in pool.items}) == len(
            pool.items
        )
        assert all(i.balance > 0 and not i.is_wallet for i in pool.items)


def test_matches_kamino_api(api, fetched):
    ours = amounts(api.parse_pools(fetched).data)
    for obligation, positions in KAMINO_API.items():
        for key, api_amount in positions.items():
            # The gap is interest accrued since the hourly snapshot.
            assert ours[obligation][key] == pytest.approx(api_amount, rel=1e-5)


def test_wallet_without_obligations(api, solana_rpc_replay):
    solana_rpc_replay('kamino_lend')
    fetched = api.fetch_pools(EMPTY_OWNER)
    assert fetched.data['rpc_calls'] == 5  # + tickets, token accounts, mints
    assert api.parse_pools(fetched).data == []


def test_shared_reserves_are_not_refetched(api, fetched):
    ctx = api._context(None, FETCHED_AT, shared=_decode(fetched.extra['shared']))
    ctx = attr.evolve(ctx, token_accounts=lambda owner: [])

    class NoRpc:
        def get_program_accounts(self, program, filters):
            if filters[0] != memcmp(0, OBLIGATION_DISC):
                return []
            return list(_decode(fetched.extra['sol_kamino']).values())

    KaminoLendDecoder().fetch(NoRpc(), OWNER, ctx)  # no get_multiple_accounts


def test_projection_basis(fetched):
    shared = _decode(fetched.extra['shared'])
    later = FETCHED_AT + timedelta(days=1)

    sol = shared[SOL_RESERVE]  # per second: follows the clock, not the slot
    moved = attr.evolve(sol, slot=sol.slot + 10**6)
    assert decode_reserve(moved, FETCHED_AT) == decode_reserve(sol, FETCHED_AT)
    assert (
        decode_reserve(sol, later).cumulative_borrow_rate
        > decode_reserve(sol, FETCHED_AT).cumulative_borrow_rate
    )

    jito = shared[JITOSOL_RESERVE]  # per slot: follows the slot, not the clock
    assert decode_reserve(jito, later) == decode_reserve(jito, FETCHED_AT)
    stale = decode_reserve(jito, FETCHED_AT)
    year = decode_reserve(attr.evolve(jito, slot=jito.slot + SLOTS_PER_YEAR), later)
    growth = year.cumulative_borrow_rate / stale.cumulative_borrow_rate
    assert Decimal('1.0001') < growth < Decimal('1.5')
    assert year.total_supply_sf > stale.total_supply_sf


def test_compound_matches_exact_power_for_few_periods():
    rate = Decimal('0.1')
    for n in range(4):
        assert compound(rate, n, 10) == (1 + rate / 10) ** n


def test_borrow_rate_curve():
    curve = [(0, 0), (8000, 1000), (10000, 5000)] + [(10000, 5000)] * 8
    assert borrow_rate(Decimal('0.4'), curve) == Decimal('0.05')
    assert borrow_rate(Decimal('0.9'), curve) == Decimal('0.3')
    assert borrow_rate(Decimal('1.2'), curve) == Decimal('0.5')


def test_layout_change_raises(api, fetched):
    data = bytearray(_decode(fetched.extra['shared'])[SOL_RESERVE].data)
    data[0] ^= 1
    fetched.extra['shared'][SOL_RESERVE]['data'] = base64.b64encode(data).decode()
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_missing_reserve_raises(api, fetched):
    del fetched.extra['shared'][SOL_RESERVE]
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_queued_and_wallet_ctokens(api, solana_rpc_replay):
    solana_rpc_replay('kamino_lend/outside')
    fetched = api.fetch_pools(QUEUED_OWNER)
    fetched.time = QUEUED_AT
    # + the kToken -> reserve gPA and the queued reserve's market
    assert fetched.data['rpc_calls'] == 8 + PREFETCH_CALLS
    pools = api.parse_pools(fetched).data

    assert amounts(pools) == QUEUED_EXPECTED
    queued = next(p for p in pools if p.pool_info.pool_id == CY_USDC_RESERVE)
    assert queued.pool_info.name == 'Institutional CY Market'
    for key, api_amount in QUEUED_API.items():
        ours = amounts([queued])[CY_USDC_RESERVE][key]
        assert ours == pytest.approx(api_amount, rel=1e-5)


def test_claims_ktokens_by_market_authority():
    decoder = KaminoLendDecoder()
    ktoken = MintInfo(6, SolanaApi.TOKEN_PROGRAM_ID, MAIN_MARKET_AUTHORITY)
    assert decoder.claims_mint(CY_USDC_KTOKEN, ktoken)
    assert not decoder.claims_mint(USDC, attr.evolve(ktoken, mint_authority=OWNER))
    assert not decoder.claims_mint(CY_USDC_KTOKEN, attr.evolve(ktoken, decimals=0))
    assert not decoder.claims_mint(USDC, attr.evolve(ktoken, mint_authority=None))


def test_ktoken_reserve_lookup_is_cached():
    calls = []

    class Rpc:
        def get_program_accounts(self, program, filters, data_slice=None):
            calls.append(filters)
            return [RawAccount(CY_USDC_RESERVE, kamino_lend.PROGRAM, b'', 0)]

    assert ctoken_reserve(Rpc(), CY_USDC_KTOKEN) == CY_USDC_RESERVE
    assert ctoken_reserve(Rpc(), CY_USDC_KTOKEN) == CY_USDC_RESERVE
    assert len(calls) == 1


def test_wallet_ktokens_of_another_owner_raise(api, solana_rpc_replay):
    solana_rpc_replay('kamino_lend/outside')
    fetched = api.fetch_pools(QUEUED_OWNER)
    accounts = fetched.extra['sol_kamino']
    held = next(
        a for a in accounts.values() if a['owner'] == SolanaApi.TOKEN_PROGRAM_ID
    )
    data = bytearray(base64.b64decode(held['data']))
    data[32:64] = bytes(32)
    held['data'] = base64.b64encode(data).decode()
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)
