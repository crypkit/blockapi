import base64
from datetime import datetime, timedelta, timezone

import pytest
from requests_mock import ANY

from blockapi.test.v2.api.solana_defi.conftest import PREFETCH_CALLS
from blockapi.v2.api import SolanaDefiApi
from blockapi.v2.api.solana import MintInfo, SolanaApi
from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.protocols.loopscale import (
    ADMIN_STATE,
    LoopscaleDecoder,
    strategy_address,
)
from blockapi.v2.models import AssetType

OWNER = 'DwhCDzB8ZsSMYwHbfeWumbU5fBbYXWAAhKn2Qt7UfB43'  # public vault staker
USDC_ONRE = '7PeYxZpM2dpc4RRDQovexMJ6tkSVLWtRN4mbNywsU3e6'
HYUSD = 'B8bhzZb3i4BMXbUkp1uo6thxoSZWjbXvEAKknfzF6YTN'
SOL = 'U1h9yhtpZgZsgVzMZe1iSpa6DSTBkSH89Egt59MXRYe'
RECORDED_AT = datetime(2026, 12, 1, 15, 7, 30, tzinfo=timezone.utc)

# vault -> (principal mint, raw amount at RECORDED_AT, Loopscale API amountSupplied)
EXPECTED = {
    USDC_ONRE: (
        'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v',
        821709756,
        821709723,
    ),
    HYUSD: (
        '5YMkXAYccHSGnHn9nob9xEvv6Pvka9DZWH7nTbotTu9E',
        41059559,
        41059558,
    ),
    SOL: (
        'So11111111111111111111111111111111111111112',
        1052951177,
        1052951155,
    ),
}


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [LoopscaleDecoder()]
    return api


@pytest.fixture
def fetched(api, solana_rpc_replay):
    solana_rpc_replay('loopscale')
    fetched = api.fetch_pools(OWNER)
    fetched.time = RECORDED_AT
    return fetched


def amounts(pools):
    return {p.pool_info.pool_id: int(p.items[0].raw['amount']) for p in pools}


def set_byte(fetched, pk, offset, value):
    account = fetched.extra['shared'][pk]
    data = bytearray(base64.b64decode(account['data']))
    data[offset] = value
    account['data'] = base64.b64encode(bytes(data)).decode()


def test_staked_lp_valued_in_principal(api, fetched):
    # gPA, 2 token-account reads (reused from the wallet fetch in production), gMA
    assert fetched.data['rpc_calls'] == 4 + PREFETCH_CALLS
    pools = api.parse_pools(fetched).data

    assert amounts(pools) == {v: e[1] for v, e in EXPECTED.items()}
    for pool in pools:
        mint, amount, api_amount = EXPECTED[pool.pool_info.pool_id]
        assert abs(amount - api_amount) / api_amount < 1e-6
        assert pool.protocol.protocol_id == 'sol_loopscale'
        assert pool.protocol.has_supported_portfolio
        assert pool.pool_info.name == 'Lending Vault'
        (balance,) = pool.items
        assert balance.coin.address == mint
        assert balance.asset_type == AssetType.DEPOSITED
        assert balance.raw['protocol_frozen'] is False


def test_interest_accrues_since_last_update(api, fetched):
    before = amounts(api.parse_pools(fetched).data)
    fetched.time = RECORDED_AT + timedelta(days=1)
    after = amounts(api.parse_pools(fetched).data)
    assert all(after[v] > before[v] for v in EXPECTED)


def test_frozen_protocol_is_flagged_and_not_projected(api, fetched):
    set_byte(fetched, ADMIN_STATE, 104, 1)
    pools = api.parse_pools(fetched).data
    assert {p.pool_info.name for p in pools} == {'Lending Vault (protocol frozen)'}
    assert all(p.items[0].raw['protocol_frozen'] for p in pools)
    assert not any(p.items[0].raw['interest_projected'] for p in pools)

    booked = amounts(pools)
    assert all(booked[v] < e[1] for v, e in EXPECTED.items())
    fetched.time = RECORDED_AT + timedelta(days=1)
    assert amounts(api.parse_pools(fetched).data) == booked


def test_paused_strategy_is_not_projected(api, fetched):
    set_byte(fetched, strategy_address(USDC_ONRE), 106, 0)  # originations_enabled
    fetched.time = RECORDED_AT + timedelta(days=1)
    pools = {p.pool_info.pool_id: p for p in api.parse_pools(fetched).data}

    assert not pools[USDC_ONRE].items[0].raw['interest_projected']
    assert int(pools[USDC_ONRE].items[0].raw['amount']) < EXPECTED[USDC_ONRE][1]
    assert int(pools[SOL].items[0].raw['amount']) > EXPECTED[SOL][1]


def test_grown_stake_layout_raises(api, fetched):
    stake = next(iter(fetched.extra['sol_loopscale'].values()))
    stake['data'] = base64.b64encode(
        base64.b64decode(stake['data']) + bytes(8)
    ).decode()
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_wallet_without_stakes_returns_empty(api, requests_mock):
    requests_mock.post(ANY, json={'result': {'context': {'slot': 1}, 'value': []}})
    fetched = api.fetch_pools(OWNER)
    assert fetched.data['rpc_calls'] == 3
    assert api.parse_pools(fetched).data == []


# Staked 10 LP (API amountSupplied 10170199 at recording) plus 38.4 LP in the wallet.
LP_OWNER = 'n6gVMVATVhDWeo3hgdujETY4NbXrZAoTfbVZz3ozerU'
USD_INFRA_VAULT = '4rXteUmbxiXvgLqP14eQwtqkLyVNXVCBHnXyLQ9vZkSh'
USD_INFRA_LP = 'GvEMgNT6GKiYTvg7TskDio6RKzQdCuhwmH55tVCLaJTe'


def test_wallet_lp_merges_into_the_vault_pool(api, solana_rpc_replay):
    solana_rpc_replay('loopscale/wallet_lp')
    fetched = api.fetch_pools(LP_OWNER)
    fetched.time = datetime(2026, 12, 1, 16, 53, 50, tzinfo=timezone.utc)
    (pool,) = api.parse_pools(fetched).data

    assert pool.pool_info.pool_id == USD_INFRA_VAULT
    (balance,) = pool.items
    assert balance.asset_type == AssetType.DEPOSITED
    assert (balance.raw['lp'], balance.raw['wallet_lp']) == ('10000000', '38435553')
    # (10000000 + 38435553) LP * NAV 10000365824596 + 16484.36/s * 7453 s
    # / lp_supply 9833129282100: staked part 10170199 == API, wallet part 39089724.
    assert int(balance.raw['amount']) == 49259923


def test_claims_only_vault_lp_mints():
    decoder = LoopscaleDecoder()
    info = MintInfo(6, SolanaApi.TOKEN_2022_PROGRAM_ID, USD_INFRA_VAULT)
    assert decoder.claims_mint(USD_INFRA_LP, info)
    assert not decoder.claims_mint(EXPECTED[USDC_ONRE][0], info)
    assert LoopscaleDecoder in {type(d) for d in SolanaApi.receipt_decoders}
