import json
from base64 import b64decode, b64encode
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from requests_mock import ANY

from blockapi.test.v2.api.solana_defi.conftest import PREFETCH_CALLS, _key
from blockapi.v2.api.solana_defi import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.protocols.meteora_staking import (
    MET,
    MeteoraStakingDecoder,
    escrow_address,
)
from blockapi.v2.models import AssetType

# Random public wallets found via gPA over the main MET pool's escrows.
STAKED = '2xDkMKBnWWTjruL6hqF1XQ5beTYTAtWG1fAa7P9g6TKB'
STAKED_LOCKED = 'D2AsfVx7XAMjnm9keQAJwdFezaXH8t9zhycbfK8duswF'
STAKED_CLAIMABLE = '7xfmJNi3Babq9rkoUKaGE8ZJcyys6JXzz9AoaKsEQBF'
LOCKED_CLAIMABLE = 'EgagThRcX6JmK1fjJqwmBKd5cTcHFAF29XPXU54pQFD3'
EMPTY_ESCROW = '9vLPYwqm2cSmLggDyCAUh9P3o8RQeXM7Kzz42mS2Pxma'
NO_ESCROW = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'

RECORDED_AT = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [MeteoraStakingDecoder()]
    return api


def fetch(api, solana_rpc_replay, case, owner, now=RECORDED_AT):
    solana_rpc_replay(f'meteora_staking/{case}')
    fetched = api.fetch_pools(owner)
    fetched.time = now  # unstakes turn claimable by time; pin it
    return fetched


def amounts(pool):
    return {i.asset_type: i.balance for i in pool.items}


@pytest.mark.parametrize(
    'case, owner, rpc_calls, expected',
    [
        ('staked', STAKED, 1, {AssetType.STAKED: Decimal('3797.572436')}),
        (
            'staked_locked',
            STAKED_LOCKED,
            2,
            {AssetType.STAKED: Decimal('7418.634166'), AssetType.LOCKED: 3000},
        ),
        (
            'staked_claimable',
            STAKED_CLAIMABLE,
            2,
            {AssetType.STAKED: Decimal('228.89702'), AssetType.CLAIMABLE: 700},
        ),
        (
            'locked_claimable',
            LOCKED_CLAIMABLE,
            2,
            {
                AssetType.LOCKED: Decimal('5002.560842'),
                AssetType.CLAIMABLE: 5000,
            },
        ),
    ],
)
def test_positions(api, solana_rpc_replay, case, owner, rpc_calls, expected):
    fetched = fetch(api, solana_rpc_replay, case, owner)
    assert fetched.data['rpc_calls'] == rpc_calls + PREFETCH_CALLS

    (pool,) = api.parse_pools(fetched).data
    assert pool.pool_info.pool_id == escrow_address(owner)
    assert pool.protocol.protocol_id == 'sol_meteora_stake'
    assert pool.protocol.has_supported_portfolio is True
    assert amounts(pool) == expected
    assert {i.coin.address for i in pool.items} == {MET}


def test_unstakes_become_claimable_after_cooldown(api, solana_rpc_replay):
    later = datetime(2027, 1, 1, tzinfo=timezone.utc)
    fetched = fetch(api, solana_rpc_replay, 'locked_claimable', LOCKED_CLAIMABLE, later)
    (pool,) = api.parse_pools(fetched).data
    assert amounts(pool) == {AssetType.CLAIMABLE: Decimal('10002.560842')}


@pytest.mark.parametrize('case, owner', [('empty', EMPTY_ESCROW), ('none', NO_ESCROW)])
def test_no_position_returns_empty(api, solana_rpc_replay, case, owner):
    fetched = fetch(api, solana_rpc_replay, case, owner)
    assert fetched.data['rpc_calls'] == 1
    assert api.parse_pools(fetched).data == []


def _tamper(fetched, pk, data):
    accounts = fetched.extra['sol_meteora_stake']
    accounts[pk] = {**accounts[pk], 'data': data(accounts[pk]['data'])}


def test_escrow_size_change_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'staked', STAKED)
    _tamper(
        fetched,
        escrow_address(STAKED),
        lambda d: b64encode(b64decode(d) + bytes(8)).decode(),
    )
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_missing_unstake_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'locked_claimable', LOCKED_CLAIMABLE)
    accounts = fetched.extra['sol_meteora_stake']
    del accounts[next(pk for pk in accounts if pk != escrow_address(LOCKED_CLAIMABLE))]
    with pytest.raises(DecoderLayoutError, match='partial'):
        api.parse_pools(fetched)


def test_unstake_discriminator_change_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'staked_locked', STAKED_LOCKED)
    unstake = next(
        pk
        for pk in fetched.extra['sol_meteora_stake']
        if pk != escrow_address(STAKED_LOCKED)
    )
    _tamper(fetched, unstake, lambda d: 'A' + d[1:])
    with pytest.raises(DecoderLayoutError, match='discriminator'):
        api.parse_pools(fetched)


def test_unstake_race_is_reread_once(api, requests_mock):
    """First gPA misses an unstake (race), the re-read is consistent."""
    data = Path(__file__).parent / 'data' / 'meteora_staking' / 'locked_claimable'
    records = {}
    for path in data.glob('*.json'):
        record = json.loads(path.read_text())
        records[_key(record['method'], record['params'])] = record['response']
    (full,) = (r for k, r in records.items() if 'getProgramAccounts' in k)
    partial = json.loads(json.dumps(full))
    partial['result']['value'] = partial['result']['value'][1:]
    gpa = [partial, full]

    def respond(request, context):
        body = request.json()
        if body['method'] == 'getProgramAccounts':
            return gpa.pop(0)
        return records[_key(body['method'], body['params'])]

    requests_mock.post(ANY, json=respond)
    fetched = api.fetch_pools(LOCKED_CLAIMABLE)
    fetched.time = RECORDED_AT

    assert fetched.data['rpc_calls'] == 4 + PREFETCH_CALLS  # (gMA + gPA) twice
    (pool,) = api.parse_pools(fetched).data
    assert amounts(pool) == {
        AssetType.LOCKED: Decimal('5002.560842'),
        AssetType.CLAIMABLE: 5000,
    }
