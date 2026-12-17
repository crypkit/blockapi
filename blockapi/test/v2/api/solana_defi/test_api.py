import base64
import struct
import time
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Optional

import base58
import pytest
from requests_mock import ANY

from blockapi.v2.api import SolanaDefiApi
from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi.base import Decoder, DecoderLayoutError, make_pool
from blockapi.v2.api.solana_defi.protocols.jupiter_governance import (
    JupiterGovernanceDecoder,
    escrow_address,
)
from blockapi.v2.api.solana_defi.rpc import SolanaRpc, memcmp
from blockapi.v2.base import ApiException, InvalidAddressException
from blockapi.v2.models import AssetType, Coin, Protocol

VOTER = 'voTpe3tHQ7AjQHMapgSue2HJFAh2cGsdokqN3XqmVSj'
JUP_MINT = 'JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN'
OWNER = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'  # random public wallet
MAX_LOCK = 'k8uEmHaBPXq5JBZtB9Frxsgs71iZigUqhNDztAm5UtT'  # JUP staker, max lock
ESCROW_PK = escrow_address(MAX_LOCK)


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [JupiterGovernanceDecoder()]
    return api


def test_fetch_parse_round_trip(api, solana_rpc_replay):
    solana_rpc_replay('jupiter_governance/max_lock')
    fetched = api.fetch_pools(MAX_LOCK)

    assert fetched.data == {'address': MAX_LOCK, 'rpc_calls': 1, 'incomplete': {}}
    assert list(fetched.extra['sol_jupiter_gov']) == [ESCROW_PK]

    parsed = api.parse_pools(fetched)
    assert parsed.incomplete_projects == []
    assert parsed.found_projects == ['sol_jupiter_gov']
    (pool,) = parsed.data
    assert pool.pool_info.pool_id == ESCROW_PK
    (balance,) = pool.items
    assert (balance.coin.address, balance.coin.symbol) == (JUP_MINT, 'JUP')
    assert balance.coin.decimals == 6
    assert balance.balance == Decimal(balance.raw['amount']) / 10**6 > 0
    assert balance.is_wallet is False
    assert balance.protocol == pool.protocol
    assert balance.pool_info == pool.pool_info


@pytest.mark.parametrize('address', ['not-base58-0OIl', 'abc', ''])
def test_invalid_address(address):
    with pytest.raises(InvalidAddressException):
        SolanaDefiApi().fetch_pools(address)


def test_get_multiple_accounts_chunks_and_counts(requests_mock):
    def respond(request, context):
        pks = request.json()['params'][0]
        return {'result': {'context': {'slot': 7}, 'value': [None] * len(pks)}}

    requests_mock.post(ANY, json=respond)
    rpc = SolanaRpc(SolanaDefiApi())
    pks = [f'pk{i}' for i in range(150)] + ['pk0']
    out = rpc.get_multiple_accounts(pks)

    assert rpc.calls == 2
    assert [len(r.json()['params'][0]) for r in requests_mock.request_history] == [
        100,
        50,
    ]
    assert len(out) == 150 and set(out.values()) == {None}


def _mint_value(decimals: int, authority: Optional[str] = None, extra=b'') -> dict:
    """A base64 SPL mint account value (82-byte base layout)."""
    data = (
        struct.pack('<I', 1 if authority else 0)
        + (base58.b58decode(authority) if authority else bytes(32))
        + bytes(8)
        + bytes([decimals, 1])
        + bytes(36)
    )
    return {
        'owner': SolanaApi.TOKEN_PROGRAM_ID,
        'data': [base64.b64encode(data + extra).decode(), 'base64'],
    }


def test_coin_decimals_come_from_the_mint_account(api, requests_mock):
    def respond(request, context):
        body = request.json()
        if body['method'] == 'getAssetBatch':
            return {'error': {'code': -32601, 'message': 'Method not found'}}
        return {
            'result': {
                'context': {'slot': 1},
                'value': [_mint_value(9) for _ in body['params'][0]],
            }
        }

    requests_mock.post(ANY, json=respond)
    ctx = api._context(SolanaRpc(api), datetime.now(timezone.utc), shared={})
    assert ctx.coin(JUP_MINT).decimals == 9
    assert ctx.coin(JUP_MINT).decimals == 9  # memoized per run
    assert [r.json()['method'] for r in requests_mock.request_history] == [
        'getMultipleAccounts',
        'getAssetBatch',
    ]


class StubDecoder(Decoder):
    """Runs `fetch_` / `parse_` (callables or exceptions) and records calls."""

    def __init__(self, protocol_id, fetch_=None, parse_=None, pdas_=(), **attrs):
        self.protocol = Protocol.from_api(
            protocol_id=protocol_id, chain='sol', name=protocol_id, user_deposit=0
        )
        self.fetch_, self.parse_, self.pdas_ = fetch_, parse_, list(pdas_)
        self.seen = []
        self.__dict__.update(attrs)

    def pdas(self, owner, ctx):
        return self.pdas_

    def fetch(self, rpc, owner, ctx):
        self.seen.append((owner, [ctx.pda_accounts.get(pk) for pk in self.pdas_]))
        if isinstance(self.fetch_, Exception):
            raise self.fetch_
        return self.fetch_(rpc) if self.fetch_ else {}

    def parse(self, owner, accounts, ctx):
        if isinstance(self.parse_, Exception):
            raise self.parse_
        return self.parse_(ctx) if self.parse_ else []


def test_failing_decoders_are_isolated_and_reported(api, solana_rpc_replay):
    solana_rpc_replay('jupiter_governance/max_lock')
    api.decoders += [
        StubDecoder('sol_fetch_broken', fetch_=RuntimeError('fetch broke')),
        StubDecoder('sol_parse_broken', parse_=DecoderLayoutError('parse broke')),
    ]
    fetched = api.fetch_pools(MAX_LOCK)
    assert fetched.data['incomplete'] == {
        'sol_fetch_broken': 'RuntimeError: fetch broke'
    }
    assert 'sol_fetch_broken' not in fetched.extra

    parsed = api.parse_pools(fetched)
    assert [p.pool_info.pool_id for p in parsed.data] == [ESCROW_PK]
    assert parsed.incomplete_projects == ['sol_fetch_broken', 'sol_parse_broken']
    assert parsed.found_projects == ['sol_jupiter_gov']


def test_layout_change_raises_instead_of_empty(api, solana_rpc_replay):
    solana_rpc_replay('jupiter_governance/max_lock')
    fetched = api.fetch_pools(MAX_LOCK)
    escrow = fetched.extra['sol_jupiter_gov'][ESCROW_PK]
    escrow['data'] = base64.b64encode(base64.b64decode(escrow['data'])[:-1]).decode()
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


@pytest.mark.parametrize('stage', ['fetch', 'parse'])
def test_all_decoders_failing_raises(stage, requests_mock):
    api = SolanaDefiApi()
    error = RuntimeError(f'{stage} broke')
    api.decoders = [StubDecoder(pid, **{f'{stage}_': error}) for pid in 'ab']
    with pytest.raises(RuntimeError, match=f'{stage} broke'):
        api.parse_pools(api.fetch_pools(OWNER))


def test_invalid_params_from_a_decoder_call_is_a_decoder_failure(requests_mock):
    requests_mock.post(
        ANY, json={'error': {'code': -32602, 'message': 'Invalid param: filter'}}
    )
    api = SolanaDefiApi()
    gpa = lambda rpc: rpc.get_program_accounts(VOTER, [memcmp(0, b'x')])  # noqa
    api.decoders = [StubDecoder('sol_a', fetch_=gpa), StubDecoder('sol_ok')]
    fetched = api.fetch_pools(OWNER)
    assert fetched.data['incomplete'] == {
        'sol_a': 'InvalidAddressException: Invalid address format.'
    }
    assert api.parse_pools(fetched).incomplete_projects == ['sol_a']


def test_pdas_of_all_decoders_are_read_in_one_call(requests_mock):
    def respond(request, context):
        pks = request.json()['params'][0]
        value = {'owner': VOTER, 'data': [base64.b64encode(b'x').decode()]}
        return {
            'result': {
                'context': {'slot': 5},
                'value': [value if pk == ESCROW_PK else None for pk in pks],
            }
        }

    requests_mock.post(ANY, json=respond)
    api = SolanaDefiApi()
    api.decoders = [
        StubDecoder('sol_a', pdas_=[ESCROW_PK]),
        StubDecoder('sol_b', pdas_=[VOTER]),
    ]
    fetched = api.fetch_pools(OWNER)

    assert fetched.data['rpc_calls'] == 1
    (request,) = requests_mock.request_history
    assert request.json()['params'][0] == [ESCROW_PK, VOTER]
    assert api.decoders[0].seen[0][1][0].data == b'x'
    assert api.decoders[1].seen[0][1] == [None]


def test_pda_read_failure_marks_only_pda_decoders_incomplete(requests_mock):
    requests_mock.post(ANY, json={'error': {'code': -32000, 'message': 'boom'}})
    api = SolanaDefiApi()
    api.decoders = [StubDecoder('sol_a', pdas_=[ESCROW_PK]), StubDecoder('sol_ok')]
    fetched = api.fetch_pools(OWNER)
    assert fetched.data['incomplete'] == {'sol_a': 'ApiException: boom'}
    assert api.parse_pools(fetched).incomplete_projects == ['sol_a']


def test_gated_fetch_runs_listed_always_on_and_receipt_decoders(requests_mock):
    _wallet_rpc(requests_mock)
    api = SolanaDefiApi()
    listed, cheap, other = (
        StubDecoder('a'),
        StubDecoder('b', always_on=True),
        StubDecoder('c'),
    )
    receipt = ReceiptDecoder('d')
    api.decoders = [listed, cheap, other, receipt]

    fetched = api.fetch_pools(OWNER, protocols={'a'})
    assert [len(d.seen) for d in api.decoders] == [1, 1, 0, 1]
    assert fetched.extra['receipts'] == {'d': [('ata1', RECEIPT_MINT, 7)]}
    assert api.parse_pools(fetched).incomplete_projects == []

    api.fetch_pools(OWNER, protocols=set())
    assert [len(d.seen) for d in api.decoders] == [1, 2, 0, 2]
    api.fetch_pools(OWNER)  # None: every decoder
    assert [len(d.seen) for d in api.decoders] == [2, 3, 1, 3]


def test_get_program_accounts_paginates_on_helius(requests_mock):
    account = {'owner': VOTER, 'data': [base64.b64encode(b'a').decode(), 'base64']}
    pages = [
        {'accounts': [{'pubkey': 'pk1', 'account': account}], 'paginationKey': 'k1'},
        {'accounts': [], 'paginationKey': 'k2'},  # a short page is not the end
        {'accounts': [{'pubkey': 'pk2', 'account': account}], 'paginationKey': None},
    ]
    requests_mock.post(
        ANY,
        [{'json': {'result': {'context': {'slot': 9}, 'value': p}}} for p in pages],
    )
    rpc = SolanaRpc(SolanaDefiApi(base_url='https://mainnet.helius-rpc.com/'))
    accounts = rpc.get_program_accounts(VOTER, [memcmp(0, b'disc')])

    assert [a.pubkey for a in accounts] == ['pk1', 'pk2']
    assert {a.slot for a in accounts} == {9}
    assert rpc.calls == 3
    bodies = [r.json() for r in requests_mock.request_history]
    assert {b['method'] for b in bodies} == {'getProgramAccountsV2'}
    configs = [b['params'][1] for b in bodies]
    assert [c.get('paginationKey') for c in configs] == [None, 'k1', 'k2']
    assert configs[0]['limit'] == SolanaApi.HELIUS_PROGRAM_ACCOUNTS_PAGE_SIZE
    assert configs[0]['filters'] == [memcmp(0, b'disc')]


def test_get_program_accounts_rejects_repeated_pagination_key(requests_mock):
    page = {'accounts': [], 'paginationKey': 'k1'}
    requests_mock.post(ANY, json={'result': {'context': {'slot': 9}, 'value': page}})
    rpc = SolanaRpc(SolanaDefiApi(base_url='https://mainnet.helius-rpc.com/'))
    with pytest.raises(ApiException, match='repeated pagination key'):
        rpc.get_program_accounts(VOTER, [])


def test_index_is_cached_and_drops_shared_keys(requests_mock):
    def account(pk, key):
        data = base64.b64encode(base58.b58decode(key)).decode()
        return {'pubkey': pk, 'account': {'owner': VOTER, 'data': [data, 'base64']}}

    value = [account('a1', JUP_MINT), account('a2', OWNER), account('a3', OWNER)]
    requests_mock.post(ANY, json={'result': {'context': {'slot': 1}, 'value': value}})
    rpc = SolanaRpc(SolanaDefiApi())
    assert rpc.index(VOTER, b'disc', 8) == {JUP_MINT: 'a1'}
    assert rpc.index(VOTER, b'disc', 8) == {JUP_MINT: 'a1'}
    (request,) = requests_mock.request_history
    assert request.json()['params'][1]['dataSlice'] == {'offset': 8, 'length': 32}


def _token_accounts(*tokens: tuple[str, int, int]) -> dict:
    return {
        'result': {
            'context': {'slot': 1},
            'value': [
                {
                    'pubkey': f'ata{i}',
                    'account': {
                        'data': {
                            'parsed': {
                                'info': {
                                    'mint': mint,
                                    'tokenAmount': {
                                        'amount': str(amount),
                                        'decimals': decimals,
                                        'uiAmountString': str(
                                            Decimal(amount).scaleb(-decimals)
                                        ),
                                    },
                                }
                            }
                        }
                    },
                }
                for i, (mint, amount, decimals) in enumerate(tokens)
            ],
        }
    }


RECEIPT_MINT = 'METvsvVRapdj9cFLzq4Tr43xK4tAjQfwX76z3n6mWQL'
BAD_MINT = 'So11111111111111111111111111111111111111112'


def _wallet_rpc(requests_mock, mints=None):
    def respond(request, context):
        body = request.json()
        method, params = body['method'], body['params']
        if method == 'getBalance':
            return {'result': {'value': 0}}
        if method == 'getTokenAccountsByOwner':
            if params[1]['programId'] == SolanaApi.TOKEN_PROGRAM_ID:
                return _token_accounts(
                    (JUP_MINT, 5_000_000, 6), (RECEIPT_MINT, 7, 6), (BAD_MINT, 9, 9)
                )
            return _token_accounts()
        if method == 'getMultipleAccounts':
            values = (mints or {}).get
            return {
                'result': {
                    'context': {'slot': 1},
                    'value': [values(m, _mint_value(6)) for m in params[0]],
                }
            }
        if method == 'getAssetBatch':
            return {'result': []}
        if method == 'getProgramAccounts':
            return {'result': []}
        raise AssertionError(method)

    requests_mock.post(ANY, json=respond)


class ReceiptDecoder(StubDecoder):
    def receipt_mints(self, rpc, mints):
        return {m for m in mints if m == RECEIPT_MINT}


def test_wallet_drops_receipts_only_with_receipt_decoders(requests_mock):
    _wallet_rpc(requests_mock, mints={BAD_MINT: None})  # BAD_MINT: unreadable
    plain = SolanaApi()
    fetched = plain.fetch_balances(OWNER)
    assert fetched.extra['receipt_mints'] == []
    assert len(plain.parse_balances(fetched).data) == 3
    assert 'getMultipleAccounts' not in {
        r.json()['method'] for r in requests_mock.request_history
    }

    api = SolanaApi(receipt_decoders=[ReceiptDecoder('d'), StubDecoder('e')])
    fetched = api.fetch_balances(OWNER)
    assert fetched.extra['receipt_mints'] == [RECEIPT_MINT]
    mints = {b.coin.address for b in api.parse_balances(fetched).data}
    assert mints == {JUP_MINT, BAD_MINT}


def test_token_accounts_are_reused_from_the_wallet_fetch(requests_mock, monkeypatch):
    _wallet_rpc(requests_mock)
    SolanaApi().fetch_balances(OWNER)
    sent = requests_mock.call_count

    api = SolanaDefiApi()
    ctx = api._context(SolanaRpc(api), datetime.now(timezone.utc), shared={})
    accounts = ctx.token_accounts(OWNER)
    assert [a['account']['data']['parsed']['info']['mint'] for a in accounts] == [
        JUP_MINT,
        RECEIPT_MINT,
        BAD_MINT,
    ]
    assert requests_mock.call_count == sent  # cache hit, no RPC
    ctx.token_accounts(OWNER)
    assert requests_mock.call_count == sent  # read once per run

    other = SolanaDefiApi(base_url='https://other.example/')
    other._context(SolanaRpc(other), None, shared={}).token_accounts(OWNER)
    assert requests_mock.call_count == sent + 2  # the cache is per RPC url

    expired = time.monotonic() + SolanaApi.TOKEN_ACCOUNTS_TTL_SECONDS
    monkeypatch.setattr(time, 'monotonic', lambda: expired)
    api._context(SolanaRpc(api), None, shared={}).token_accounts(OWNER)
    assert requests_mock.call_count == sent + 4


class BrokenReceiptDecoder(StubDecoder):
    def receipt_mints(self, rpc, mints):
        raise ApiException('catalog read failed')


def test_failing_receipt_claim_fails_the_wallet_fetch(requests_mock):
    """Keeping the receipts would double count them if the pools' own catalog
    read then succeeds, so the caller gets the error and aborts the sync."""
    _wallet_rpc(requests_mock)
    api = SolanaApi(receipt_decoders=[BrokenReceiptDecoder('d'), ReceiptDecoder('e')])
    with pytest.raises(ApiException, match='catalog read failed'):
        api.fetch_balances(OWNER)


def test_token_account_cache_expiry_keeps_wallets_apart(requests_mock, monkeypatch):
    def respond(request, context):
        owner = request.json()['params'][0]
        return {'result': {'context': {'slot': 1}, 'value': [{'pubkey': owner}]}}

    requests_mock.post(ANY, json=respond)
    api = SolanaApi()
    api._get_token_accounts(OWNER)
    later = time.monotonic() + SolanaApi.TOKEN_ACCOUNTS_TTL_SECONDS
    monkeypatch.setattr(time, 'monotonic', lambda: later)
    api._get_token_accounts(MAX_LOCK)  # expires OWNER's entry

    spl, _ = api._get_token_accounts(OWNER)
    assert spl['result']['value'] == [{'pubkey': OWNER}]


SPYX = 'XsoCS1TfEyfFhfvj8EtZ528L3CaKBDBRqRapnBbDF2W'  # SP500 xStock, Token-2022
SPYX_SWITCH = 1793454300  # newMultiplierEffectiveTimestamp in the fixture


@pytest.mark.parametrize(
    'now, multiplier',
    [
        (SPYX_SWITCH - 1, Decimal('1.0057321559499792')),
        (SPYX_SWITCH, Decimal('1.007474126658766')),
    ],
)
def test_items_apply_scaled_ui_multiplier(api, solana_rpc_replay, now, multiplier):
    solana_rpc_replay('scaled_ui')
    SolanaDefiApi._das_cache[SPYX] = {}  # no DAS metadata in the fixture
    ctx = api._context(
        SolanaRpc(api), datetime.fromtimestamp(now, timezone.utc), shared={}
    )
    (info,) = ctx.mints([SPYX]).values()
    assert (info.decimals, info.token_program) == (8, SolanaApi.TOKEN_2022_PROGRAM_ID)
    assert info.scaled_ui_multiplier == multiplier

    protocol = JupiterGovernanceDecoder.protocol
    (pool,) = make_pool(protocol, 'pk', None, {(SPYX, AssetType.LIQUIDITY_POOL): 45865})
    (balance,) = api._with_coins(pool, ctx).items
    assert balance.balance_raw == 45865 * multiplier
    assert balance.balance == 45865 * multiplier / 10**8
    assert balance.raw == {
        'mint': SPYX,
        'amount': '45865',
        'scaled_ui_multiplier': str(multiplier),
    }
    assert SPYX not in SolanaApi._mint_cache  # the multiplier is re-read per run


def test_wallet_uses_rpc_scaled_ui_amount():
    raw = _token_accounts((SPYX, 45865, 8))['result']['value'][0]
    # The RPC (checked on mainnet) applies the multiplier in uiAmountString.
    raw['account']['data']['parsed']['info']['tokenAmount'][
        'uiAmountString'
    ] = '0.00046207'
    balance = SolanaApi()._parse_token_balance(raw)
    assert balance.balance_raw == 46207
    assert balance.balance == Decimal('0.00046207')


def test_pool_tokens_become_symbols(api):
    usdc = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
    SolanaDefiApi._das_cache[usdc] = {
        'content': {'metadata': {'symbol': 'USDC', 'name': 'USD Coin'}},
        'token_info': {'decimals': 6},
    }
    SolanaDefiApi._das_cache[SPYX] = {}  # no DAS metadata: the mint stays
    ctx = SimpleNamespace(
        coin=lambda m: Coin.from_api(blockchain='solana', decimals=6, address=m),
        mints=lambda ms: {m: SimpleNamespace(scaled_ui_multiplier=None) for m in ms},
    )
    protocol = JupiterGovernanceDecoder.protocol
    # only USDC has an amount (out of range): SPYX is labelled without a mint read
    (pool,) = make_pool(
        protocol, 'pk', 'LP', {(usdc, AssetType.LIQUIDITY_POOL): 1}, tokens=[usdc, SPYX]
    )
    pool = api._with_coins(pool, ctx)
    assert pool.pool_info.tokens == ['USDC', SPYX]
    assert pool.items[0].pool_info == pool.pool_info
