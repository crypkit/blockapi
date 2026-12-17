import base64
import json
import os
import zlib

import base58
from requests_mock import ANY

from blockapi.v2.api import SolanaDefiApi
from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi import DECODERS
from blockapi.v2.api.solana_defi.api import _anchor_idl_address
from blockapi.v2.api.solana_defi.protocols.kamino_lend import PROGRAM as KLEND


def _pk() -> str:
    return base58.b58encode(os.urandom(32)).decode()


WALLET, UNKNOWN = _pk(), _pk()
POSITION, KNOWN, TOKEN_ACC, POOL, READ_ONLY = (_pk() for _ in range(5))


def _account(owner: str, data: bytes) -> dict:
    return {'owner': owner, 'data': [base64.b64encode(data).decode(), 'base64']}


def test_find_unknown_programs(requests_mock):
    holds_wallet = b'\x01' * 8 + base58.b58decode(WALLET) + b'\x00' * 16
    accounts = {
        POSITION: _account(UNKNOWN, holds_wallet),
        KNOWN: _account(KLEND, holds_wallet),
        TOKEN_ACC: _account(SolanaApi.TOKEN_PROGRAM_ID, holds_wallet),
        POOL: _account(UNKNOWN, b'\x02' * 64),  # does not hold the wallet
        _anchor_idl_address(UNKNOWN): _account(UNKNOWN, _idl({'name': 'perps'})),
    }
    calls = []

    def respond(request, context):
        body = request.json()
        method, params = body['method'], body['params']
        calls.append((method, params))
        if method == 'getSignaturesForAddress':
            result = [
                {'signature': 'ok', 'err': None},
                {'signature': 'failed', 'err': {'InstructionError': [0, 'Custom']}},
            ]
        elif method == 'getTransaction':
            keys = [WALLET, POSITION, KNOWN, TOKEN_ACC, POOL]
            result = {
                'transaction': {
                    'message': {
                        'accountKeys': [
                            *({'pubkey': k, 'writable': True} for k in keys),
                            {'pubkey': READ_ONLY, 'writable': False},
                        ]
                    }
                }
            }
        else:
            assert method == 'getMultipleAccounts'
            result = {
                'context': {'slot': 1},
                'value': [accounts.get(pk) for pk in params[0]],
            }
        return {'jsonrpc': '2.0', 'id': body['id'], 'result': result}

    requests_mock.post(ANY, json=respond)
    api = SolanaDefiApi()
    api.decoders = DECODERS

    assert api.find_unknown_programs(WALLET, until='last') == {
        UNKNOWN: {'name': 'perps', 'accounts': [POSITION]}
    }
    assert calls[0] == (
        'getSignaturesForAddress',
        [WALLET, {'limit': 10, 'until': 'last'}],
    )
    # the failed transaction is not read; the wallet and read-only keys are not
    assert [c[1][0] for c in calls if c[0] == 'getTransaction'] == ['ok']
    assert set(calls[-2][1][0]) == {POSITION, KNOWN, TOKEN_ACC, POOL}
    assert calls[-1][1][0] == [_anchor_idl_address(UNKNOWN)]


def _idl(idl: dict) -> bytes:
    """Anchor IDL account: discriminator, authority, u32 length, zlib(json)."""
    packed = zlib.compress(json.dumps(idl).encode())
    return b'\x00' * 40 + len(packed).to_bytes(4, 'little') + packed
