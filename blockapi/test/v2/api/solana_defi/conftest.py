import json
from pathlib import Path

import pytest
from requests_mock import ANY

from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi.protocols.deriverse import DeriverseDecoder
from blockapi.v2.api.solana_defi.protocols.raydium_clmm import RaydiumClmmDecoder

DATA_DIR = Path(__file__).parent / 'data'
# Fetch ends with one getMultipleAccounts of the item mints and one getAssetBatch
# (both process-cached, so only on cold caches as in every test).
PREFETCH_CALLS = 2


def _key(method: str, params) -> str:
    return json.dumps([method, params], sort_keys=True)


def _reset_caches():
    SolanaApi._das_cache = {}
    SolanaApi._mint_cache = {}
    SolanaApi._token_accounts_cache = {}
    DeriverseDecoder._owners_with_lp = set()
    RaydiumClmmDecoder._not_positions = {}
    RaydiumClmmDecoder._ranges = {}
    RaydiumClmmDecoder._spacing = {}


@pytest.fixture(autouse=True)
def _process_caches():
    _reset_caches()
    yield
    _reset_caches()


@pytest.fixture
def solana_rpc_replay(requests_mock):
    """Replay data/<protocol>/*.json ({method, params, status, response}) by
    method + params; an unrecorded call fails the test."""

    def replay(protocol: str):
        recorded = {}
        for path in sorted((DATA_DIR / protocol).glob('*.json')):
            record = json.loads(path.read_text())
            recorded[_key(record['method'], record['params'])] = record

        def respond(request, context):
            body = request.json()
            key = _key(body['method'], body['params'])
            if key not in recorded:
                raise AssertionError(f'unrecorded RPC call: {key[:500]}')
            context.status_code = recorded[key].get('status', 200)
            return recorded[key]['response']

        requests_mock.post(ANY, json=respond)
        return requests_mock

    return replay
