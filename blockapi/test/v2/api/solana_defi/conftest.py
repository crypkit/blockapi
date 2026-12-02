import json
from pathlib import Path

import pytest
from requests_mock import ANY

from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi import rpc
from blockapi.v2.api.solana_defi.protocols.raydium_amm import RaydiumAmmDecoder
from blockapi.v2.api.solana_defi.protocols.raydium_clmm import RaydiumClmmDecoder

DATA_DIR = Path(__file__).parent / 'data'
# Recordings every replay can use: program catalogs (rpc.index), trimmed to the
# accounts the test wallets touch, the Deriverse root PDAs and the token
# accounts of the empty test wallet.
SHARED_DIR = DATA_DIR / '_shared'


def _key(method: str, params) -> str:
    return json.dumps([method, params], sort_keys=True)


def _reset_caches():
    SolanaApi._das_cache = {}
    SolanaApi._mint_cache = {}
    SolanaApi._token_accounts_cache = {}
    rpc._indexes.clear()
    RaydiumAmmDecoder._pools = {}
    RaydiumClmmDecoder._not_positions = {}


@pytest.fixture(autouse=True)
def _process_caches():
    _reset_caches()
    yield
    _reset_caches()


def _load(*dirs: Path) -> list[dict]:
    return [
        json.loads(path.read_text()) for d in dirs for path in sorted(d.glob('*.json'))
    ]


@pytest.fixture
def solana_rpc_replay(requests_mock):
    """Replay data/<protocol>/*.json ({method, params, status, response}) by
    method + params; an unrecorded call fails the test. getMultipleAccounts and
    getAssetBatch are also answered key by key from any recorded batch, so a
    batch may combine keys recorded in several calls."""
    unrecorded = []  # decoder isolation would swallow the raise below

    def replay(protocol: str):
        records = _load(SHARED_DIR, DATA_DIR / protocol)
        recorded = {_key(r['method'], r['params']): r for r in records}
        accounts, assets = {}, {}  # pk -> (value, slot); asset id -> asset|None
        for r in records:
            result = r['response'].get('result')
            if r['method'] == 'getMultipleAccounts' and result:
                slot = result['context']['slot']
                for pk, value in zip(r['params'][0], result['value']):
                    accounts.setdefault(pk, (value, slot))
            if r['method'] == 'getAssetBatch' and result is not None:
                found = {a['id']: a for a in result if a}
                for mint in r['params']['ids']:
                    assets.setdefault(mint, found.get(mint))

        def respond(request, context):
            body = request.json()
            method, params = body['method'], body['params']
            key = _key(method, params)
            if key in recorded:
                context.status_code = recorded[key].get('status', 200)
                return recorded[key]['response']
            if method == 'getMultipleAccounts' and set(params[0]) <= accounts.keys():
                values = [accounts[pk] for pk in params[0]]
                slot = values[0][1]  # batches mixing recordings: the first one's
                result = {'context': {'slot': slot}, 'value': [v for v, _ in values]}
                return {'jsonrpc': '2.0', 'result': result, 'id': body['id']}
            if method == 'getAssetBatch' and set(params['ids']) <= assets.keys():
                result = [assets[m] for m in params['ids'] if assets[m]]
                return {'jsonrpc': '2.0', 'result': result, 'id': body['id']}
            unrecorded.append(key[:500])
            raise AssertionError(f'unrecorded RPC call: {key[:500]}')

        requests_mock.post(ANY, json=respond)
        return requests_mock

    yield replay
    assert not unrecorded, unrecorded
