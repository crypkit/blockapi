import base64
import struct
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

import base58
import pytest
from requests_mock import ANY

from blockapi.test.v2.api.solana_defi.conftest import PREFETCH_CALLS
from blockapi.v2.api import SolanaDefiApi
from blockapi.v2.api.solana import MintInfo, SolanaApi
from blockapi.v2.api.solana_defi import DECODERS
from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    expect,
    item,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import anchor_discriminator, find_program_address
from blockapi.v2.api.solana_defi.rpc import SolanaRpc, data_size, memcmp
from blockapi.v2.base import ApiException, InvalidAddressException
from blockapi.v2.models import AssetType, Blockchain, Protocol

VOTER = 'voTpe3tHQ7AjQHMapgSue2HJFAh2cGsdokqN3XqmVSj'
LOCKER = 'CVMdMd79no569tjc5Sq7kzz8isbfCcFyBS5TLGsrZ5dN'
JUP_MINT = 'JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN'
OWNER = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'  # random public wallet
ESCROW = '82q8SMBk9y6cMG7K85Jb3SoQQ9mmfXWSa7ReKDkp73K7'
MISSING = find_program_address([b'missing'], VOTER)[0]
ESCROW_DISC = anchor_discriminator('account', 'Escrow')


class DummyEscrowDecoder(Decoder):
    """Test-only decoder exercising gPA, gMA, ctx.shared and the pool helpers."""

    protocol = Protocol.from_api(
        protocol_id='sol_dummy', chain='sol', name='Dummy', user_deposit=0
    )
    program_ids = (VOTER,)
    escrow_size = 322

    def fetch(self, rpc, owner, ctx):
        escrows = rpc.get_program_accounts(
            VOTER,
            [
                memcmp(0, ESCROW_DISC),
                memcmp(8, LOCKER),
                memcmp(40, owner),
                data_size(322),
            ],
        )
        shared = rpc.get_multiple_accounts([LOCKER, MISSING])
        ctx.shared.update((pk, a) for pk, a in shared.items() if a)
        return {a.pubkey: a for a in escrows}

    def parse(self, owner, accounts, ctx):
        assert LOCKER in ctx.shared
        pools = []
        for pk, account in accounts.items():
            expect(account, ESCROW_DISC, self.escrow_size)
            amount = Reader(account.data, 105).u64()
            pools.append(
                make_pool(
                    self.protocol,
                    pk,
                    'Escrow',
                    [item(JUP_MINT, amount, AssetType.STAKED, ctx)],
                )
            )
        return pools


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [DummyEscrowDecoder()]
    return api


def test_fetch_parse_round_trip(api, solana_rpc_replay):
    solana_rpc_replay('dummy')
    fetched = api.fetch_pools(OWNER)

    assert fetched.data == {
        'address': OWNER,
        'rpc_calls': 2 + PREFETCH_CALLS,
        'incomplete': {},
    }
    assert list(fetched.extra['sol_dummy']) == [ESCROW]
    assert list(fetched.extra['shared']) == [LOCKER]

    parsed = api.parse_pools(fetched)
    assert parsed.incomplete_projects == []
    (pool,) = parsed.data
    assert pool.pool_info.pool_id == ESCROW
    assert pool.pool_info.project_id == 'sol_dummy'
    (balance,) = pool.items
    assert balance.coin.address == JUP_MINT
    assert balance.coin.decimals == 6
    assert balance.balance == Decimal(balance.raw['amount']) / 10**6 > 0
    assert balance.asset_type == AssetType.STAKED
    assert balance.is_wallet is False
    assert balance.protocol == DummyEscrowDecoder.protocol
    assert balance.pool_info == pool.pool_info


def test_layout_change_raises_instead_of_empty(api, solana_rpc_replay):
    solana_rpc_replay('dummy')
    api.decoders[0].escrow_size = 330
    fetched = api.fetch_pools(OWNER)
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_rpc_error_propagates(api, requests_mock):
    requests_mock.post(ANY, json={'error': {'code': -32000, 'message': 'boom'}})
    with pytest.raises(Exception, match='boom'):
        api.fetch_pools(OWNER)


def test_all_protocols_registered():
    assert {d.protocol.protocol_id for d in DECODERS} == {
        'sol_jupiter_gov',
        'sol_meteora_stake',
        'sol_kamino',
        'sol_kamino_vault',
        'sol_loopscale',
        'sol_raydium',
        'sol_raydium_amm',
        'sol_deriverse',
        'sol_jupiter_lo',
    }


def test_empty_decoders_return_empty_result_without_rpc(requests_mock):
    api = SolanaDefiApi()
    api.decoders = []
    fetched = api.fetch_pools(OWNER)
    assert fetched.data == {'address': OWNER, 'rpc_calls': 0, 'incomplete': {}}
    assert api.parse_pools(fetched).data == []
    assert not requests_mock.called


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


def test_coin_uses_caches_without_rpc(api, requests_mock):
    SolanaDefiApi._das_cache[JUP_MINT] = {
        'id': JUP_MINT,
        'content': {'metadata': {'symbol': 'JUP', 'name': 'Jupiter'}},
        'token_info': {'decimals': 6},
    }
    SolanaDefiApi._mint_cache[JUP_MINT] = MintInfo(6, SolanaApi.TOKEN_PROGRAM_ID, None)
    ctx = api._context(SolanaRpc(api), datetime.now(timezone.utc), shared={})
    coin = ctx.coin(JUP_MINT)
    assert (coin.symbol, coin.decimals, coin.blockchain) == (
        'JUP',
        6,
        Blockchain.SOLANA,
    )
    assert not requests_mock.called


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


class FailingDecoder(Decoder):
    program_ids = (VOTER,)

    def __init__(self, protocol_id: str, stage: str):
        self.protocol = Protocol.from_api(
            protocol_id=protocol_id, chain='sol', name=protocol_id, user_deposit=0
        )
        self.stage = stage

    def fetch(self, rpc, owner, ctx):
        if self.stage == 'fetch':
            raise RuntimeError('fetch broke')
        return {}

    def parse(self, owner, accounts, ctx):
        if self.stage == 'parse':
            raise DecoderLayoutError('parse broke')
        return []


def test_failing_decoders_are_isolated_and_reported(api, solana_rpc_replay):
    solana_rpc_replay('dummy')
    api.decoders += [
        FailingDecoder('sol_fetch_broken', 'fetch'),
        FailingDecoder('sol_parse_broken', 'parse'),
    ]
    fetched = api.fetch_pools(OWNER)
    assert fetched.data['incomplete'] == {
        'sol_fetch_broken': 'RuntimeError: fetch broke'
    }
    assert 'sol_fetch_broken' not in fetched.extra

    parsed = api.parse_pools(fetched)
    assert [p.pool_info.pool_id for p in parsed.data] == [ESCROW]
    assert parsed.incomplete_projects == ['sol_fetch_broken', 'sol_parse_broken']


@pytest.mark.parametrize('stage', ['fetch', 'parse'])
def test_all_decoders_failing_raises(stage, requests_mock):
    api = SolanaDefiApi()
    api.decoders = [FailingDecoder('sol_a', stage), FailingDecoder('sol_b', stage)]
    if stage == 'fetch':
        with pytest.raises(RuntimeError, match='fetch broke'):
            api.fetch_pools(OWNER)
        return
    with pytest.raises(DecoderLayoutError, match='parse broke'):
        api.parse_pools(api.fetch_pools(OWNER))


class PdaDecoder(Decoder):
    program_ids = (VOTER,)

    def __init__(self, protocol_id: str, pda: str):
        self.protocol = Protocol.from_api(
            protocol_id=protocol_id, chain='sol', name=protocol_id, user_deposit=0
        )
        self.pda = pda
        self.seen = None

    def pdas(self, owner, ctx):
        return [self.pda]

    def fetch(self, rpc, owner, ctx):
        self.seen = ctx.pda_accounts[self.pda]
        return {}

    def parse(self, owner, accounts, ctx):
        return []


def test_pdas_of_all_decoders_are_read_in_one_call(requests_mock):
    def respond(request, context):
        pks = request.json()['params'][0]
        value = {'owner': VOTER, 'data': [base64.b64encode(b'x').decode()]}
        return {
            'result': {
                'context': {'slot': 5},
                'value': [value if pk == ESCROW else None for pk in pks],
            }
        }

    requests_mock.post(ANY, json=respond)
    api = SolanaDefiApi()
    api.decoders = [PdaDecoder('sol_a', ESCROW), PdaDecoder('sol_b', LOCKER)]
    fetched = api.fetch_pools(OWNER)

    assert fetched.data['rpc_calls'] == 1
    (request,) = requests_mock.request_history
    assert request.json()['method'] == 'getMultipleAccounts'
    assert request.json()['params'][0] == [ESCROW, LOCKER]
    assert api.decoders[0].seen.data == b'x'
    assert api.decoders[1].seen is None


def test_pda_read_failure_marks_only_pda_decoders_incomplete(api, requests_mock):
    requests_mock.post(ANY, json={'error': {'code': -32000, 'message': 'boom'}})
    api.decoders = [PdaDecoder('sol_a', ESCROW), FailingDecoder('sol_ok', 'none')]
    fetched = api.fetch_pools(OWNER)
    assert fetched.data['incomplete'] == {'sol_a': 'ApiException: boom'}
    assert api.parse_pools(fetched).incomplete_projects == ['sol_a']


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
    accounts = rpc.get_program_accounts(VOTER, [memcmp(0, ESCROW_DISC)])

    assert [a.pubkey for a in accounts] == ['pk1', 'pk2']
    assert {a.slot for a in accounts} == {9}
    assert rpc.calls == 3
    bodies = [r.json() for r in requests_mock.request_history]
    assert {b['method'] for b in bodies} == {'getProgramAccountsV2'}
    configs = [b['params'][1] for b in bodies]
    assert [c.get('paginationKey') for c in configs] == [None, 'k1', 'k2']
    assert configs[0]['limit'] == SolanaApi.HELIUS_PROGRAM_ACCOUNTS_PAGE_SIZE
    assert configs[0]['filters'] == [memcmp(0, ESCROW_DISC)]


def test_get_program_accounts_rejects_repeated_pagination_key(requests_mock):
    page = {'accounts': [], 'paginationKey': 'k1'}
    requests_mock.post(ANY, json={'result': {'context': {'slot': 9}, 'value': page}})
    rpc = SolanaRpc(SolanaDefiApi(base_url='https://mainnet.helius-rpc.com/'))
    with pytest.raises(ApiException, match='repeated pagination key'):
        rpc.get_program_accounts(VOTER, [])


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
RECEIPT_AUTHORITY = LOCKER


def _wallet_rpc(requests_mock):
    def respond(request, context):
        body = request.json()
        method, params = body['method'], body['params']
        if method == 'getBalance':
            return {'result': {'value': 0}}
        if method == 'getTokenAccountsByOwner':
            if params[1]['programId'] == SolanaApi.TOKEN_PROGRAM_ID:
                return _token_accounts((JUP_MINT, 5_000_000, 6), (RECEIPT_MINT, 7, 6))
            return _token_accounts()
        if method == 'getMultipleAccounts':
            authority = {RECEIPT_MINT: RECEIPT_AUTHORITY}
            values = [_mint_value(6, authority.get(m)) for m in params[0]]
            return {'result': {'context': {'slot': 1}, 'value': values}}
        if method == 'getAssetBatch':
            return {'result': []}
        if method == 'getProgramAccounts':
            return {'result': []}
        raise AssertionError(method)

    requests_mock.post(ANY, json=respond)


class ReceiptDecoder(Decoder):
    protocol = DummyEscrowDecoder.protocol
    program_ids = (VOTER,)

    def claims_mint(self, mint, info):
        return info.mint_authority == RECEIPT_AUTHORITY

    def fetch(self, rpc, owner, ctx):
        return {}

    def parse(self, owner, accounts, ctx):
        return []


def test_wallet_drops_receipt_tokens_claimed_by_a_decoder(requests_mock, monkeypatch):
    _wallet_rpc(requests_mock)
    monkeypatch.setattr(SolanaApi, 'receipt_decoders', [ReceiptDecoder()])
    api = SolanaApi()
    fetched = api.fetch_balances(OWNER)

    assert fetched.extra['receipt_mints'] == [RECEIPT_MINT]
    mints = {b.coin.address for b in api.parse_balances(fetched).data}
    assert mints == {JUP_MINT}
    gma = [
        r.json()['params'][0]
        for r in requests_mock.request_history
        if r.json()['method'] == 'getMultipleAccounts'
    ]
    assert gma == [[JUP_MINT, RECEIPT_MINT]]


def test_receipt_decoders_are_the_ones_that_claim_mints():
    assert {d.protocol.protocol_id for d in SolanaApi.receipt_decoders} == {
        'sol_kamino',
        'sol_kamino_vault',
        'sol_loopscale',
        'sol_raydium_amm',
    }


def test_token_accounts_are_reused_from_the_wallet_fetch(requests_mock, monkeypatch):
    _wallet_rpc(requests_mock)
    monkeypatch.setattr(SolanaApi, 'receipt_decoders', [])
    SolanaApi().fetch_balances(OWNER)
    sent = requests_mock.call_count

    api = SolanaDefiApi()
    ctx = api._context(SolanaRpc(api), datetime.now(timezone.utc), shared={})
    accounts = ctx.token_accounts(OWNER)
    assert [a['account']['data']['parsed']['info']['mint'] for a in accounts] == [
        JUP_MINT,
        RECEIPT_MINT,
    ]
    assert requests_mock.call_count == sent  # cache hit, no RPC

    expired = time.monotonic() + SolanaApi.TOKEN_ACCOUNTS_TTL_SECONDS
    monkeypatch.setattr(time, 'monotonic', lambda: expired)
    ctx.token_accounts(OWNER)
    assert requests_mock.call_count == sent + 2


SPYX = 'XsoCS1TfEyfFhfvj8EtZ528L3CaKBDBRqRapnBbDF2W'  # SP500 xStock, Token-2022
SPYX_SWITCH = 1793454300  # newMultiplierEffectiveTimestamp in the fixture


@pytest.mark.parametrize(
    'now, multiplier',
    [
        (SPYX_SWITCH - 1, Decimal('1.0057321559499792')),
        (SPYX_SWITCH, Decimal('1.007474126658766')),
    ],
)
def test_item_applies_scaled_ui_multiplier(api, solana_rpc_replay, now, multiplier):
    solana_rpc_replay('scaled_ui')
    SolanaDefiApi._das_cache[SPYX] = {}  # no DAS metadata in the fixture
    ctx = api._context(
        SolanaRpc(api), datetime.fromtimestamp(now, timezone.utc), shared={}
    )
    (info,) = ctx.mints([SPYX]).values()
    assert (info.decimals, info.token_program) == (8, SolanaApi.TOKEN_2022_PROGRAM_ID)
    assert info.scaled_ui_multiplier == multiplier

    balance = item(SPYX, 45865, AssetType.LIQUIDITY_POOL, ctx)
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
