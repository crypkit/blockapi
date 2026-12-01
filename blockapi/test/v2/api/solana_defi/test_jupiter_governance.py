import base64
import json
from datetime import datetime, timezone

import pytest
from requests_mock import ANY

from blockapi.test.v2.api.solana_defi.conftest import DATA_DIR, PREFETCH_CALLS, _key
from blockapi.v2.api.solana_defi import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.protocols.jupiter_governance import (
    JUP_MINT,
    JupiterGovernanceDecoder,
)
from blockapi.v2.models import AssetType

# Random public escrows found via the program (gPA), one per state.
PENDING_PARTIAL = 'DyPeDV1857AnVmnicCbMx4wfyejsUiZUjguWHd5CMuhz'
EXPIRED_PARTIAL = 'H2dSnkxaT3boix9SHhH2VdrK5m1U6sQD4dMKuTfprYB2'
FULL_UNSTAKE = 'kZttEcwU7PeRqHZGoQ8fAPVUG6YcrMkw5Mi2qFhCQMF'
MAX_LOCK = 'k8uEmHaBPXq5JBZtB9Frxsgs71iZigUqhNDztAm5UtT'
NO_ESCROW = 'voTpe3tHQ7AjQHMapgSue2HJFAh2cGsdokqN3XqmVSj'

PENDING_ESCROW = 'DQ6YwX7FLkh1MFbfmVog77X4RznxfTHuJd8yvZyEs5k'
PENDING_PARTIAL_PK = '1e6AsupbCr98Uwj8ZhNJGyQQAr4sVsQcXF94pWub8Zw'
PARTIAL_EXPIRES = 1796387705  # 2026-12-04 12:35:05 UTC
FULL_UNSTAKE_ENDS = 1746669903  # 2025-05-08, 30-day cooldown of 2025


def at(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [JupiterGovernanceDecoder()]
    return api


def fetch(api, solana_rpc_replay, state, owner):
    solana_rpc_replay(f'jupiter_governance/{state}')
    return api.fetch_pools(owner)


@pytest.mark.parametrize(
    'state, owner, now, calls, items, locked_until',
    [
        (
            'pending_partial',
            PENDING_PARTIAL,
            at(2026, 12, 1),
            2,
            {AssetType.STAKED: 200386629, AssetType.LOCKED: 3500000000},
            PARTIAL_EXPIRES,
        ),
        (
            'pending_partial',
            PENDING_PARTIAL,
            at(2026, 12, 5),
            2,
            {AssetType.STAKED: 200386629, AssetType.CLAIMABLE: 3500000000},
            None,
        ),
        (
            'expired_partial',
            EXPIRED_PARTIAL,
            at(2026, 12, 1),
            2,
            {AssetType.STAKED: 3814535, AssetType.CLAIMABLE: 120000000},
            None,
        ),
        (
            'full_unstake',
            FULL_UNSTAKE,
            at(2025, 5, 1),
            1,
            {AssetType.LOCKED: 6869684},
            FULL_UNSTAKE_ENDS,
        ),
        (
            'full_unstake',
            FULL_UNSTAKE,
            at(2026, 12, 1),
            1,
            {AssetType.CLAIMABLE: 6869684},
            None,
        ),
        ('max_lock', MAX_LOCK, at(2026, 12, 1), 1, {AssetType.STAKED: 25000000}, None),
    ],
)
def test_positions(
    api, solana_rpc_replay, state, owner, now, calls, items, locked_until
):
    fetched = fetch(api, solana_rpc_replay, state, owner)
    fetched.time = now
    (pool,) = api.parse_pools(fetched).data

    assert fetched.data['rpc_calls'] == calls + PREFETCH_CALLS
    assert pool.protocol.protocol_id == 'sol_jupiter_gov'
    assert pool.protocol.has_supported_portfolio
    assert {i.asset_type: int(i.raw['amount']) for i in pool.items} == items
    assert {(i.coin.address, i.coin.decimals) for i in pool.items} == {(JUP_MINT, 6)}
    assert pool.locked_until == (
        datetime.fromtimestamp(locked_until, timezone.utc) if locked_until else None
    )


def test_no_escrow_returns_empty(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'no_escrow', NO_ESCROW)
    assert fetched.data['rpc_calls'] == 1
    assert api.parse_pools(fetched).data == []


def test_escrow_size_change_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'pending_partial', PENDING_PARTIAL)
    escrow = fetched.extra['sol_jupiter_gov'][PENDING_ESCROW]
    escrow['data'] = base64.b64encode(base64.b64decode(escrow['data']) + b'\0').decode()
    with pytest.raises(DecoderLayoutError, match='size'):
        api.parse_pools(fetched)


def test_missing_partial_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'pending_partial', PENDING_PARTIAL)
    del fetched.extra['sol_jupiter_gov'][PENDING_PARTIAL_PK]
    with pytest.raises(DecoderLayoutError, match='partial unstakes sum'):
        api.parse_pools(fetched)


def test_partial_race_rereads_once(api, requests_mock):
    """The first gPA misses the partial (opened mid-read); the re-read sees it."""
    recorded = {
        _key(r['method'], r['params']): r['response']
        for r in (
            json.loads(path.read_text())
            for path in (DATA_DIR / 'jupiter_governance/pending_partial').glob('*')
        )
    }
    gpa_calls = []

    def respond(request, context):
        body = request.json()
        if body['method'] == 'getProgramAccounts':
            gpa_calls.append(body['method'])
            if len(gpa_calls) == 1:
                return {'result': {'context': {'slot': 1}, 'value': []}}
        return recorded[_key(body['method'], body['params'])]

    requests_mock.post(ANY, json=respond)
    fetched = api.fetch_pools(PENDING_PARTIAL)
    fetched.time = at(2026, 12, 1)
    (pool,) = api.parse_pools(fetched).data

    assert fetched.data['rpc_calls'] == 4 + PREFETCH_CALLS  # (gMA + gPA) twice
    assert len(gpa_calls) == 2
    assert {i.asset_type: int(i.raw['amount']) for i in pool.items} == {
        AssetType.STAKED: 200386629,
        AssetType.LOCKED: 3500000000,
    }
