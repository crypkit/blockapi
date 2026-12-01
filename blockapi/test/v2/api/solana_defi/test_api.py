import base64
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from requests_mock import ANY

from blockapi.v2.api import SolanaDefiApi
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
from blockapi.v2.base import InvalidAddressException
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

    assert fetched.data == {'address': OWNER, 'rpc_calls': 2}
    assert list(fetched.extra['sol_dummy']) == [ESCROW]
    assert list(fetched.extra['shared']) == [LOCKER]

    (pool,) = api.parse_pools(fetched).data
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
        'sol_loopscale',
        'sol_raydium',
        'sol_deriverse',
        'sol_jupiter_lo',
    }


def test_empty_decoders_return_empty_result_without_rpc(requests_mock):
    api = SolanaDefiApi()
    api.decoders = []
    fetched = api.fetch_pools(OWNER)
    assert fetched.data == {'address': OWNER, 'rpc_calls': 0}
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


def test_coin_uses_das_cache_without_rpc(api, requests_mock):
    SolanaDefiApi._das_cache[JUP_MINT] = {
        'id': JUP_MINT,
        'content': {'metadata': {'symbol': 'JUP', 'name': 'Jupiter'}},
        'token_info': {'decimals': 6},
    }
    ctx = api._context(SolanaRpc(api), datetime.now(timezone.utc), shared={})
    coin = ctx.coin(JUP_MINT)
    assert (coin.symbol, coin.decimals, coin.blockchain) == (
        'JUP',
        6,
        Blockchain.SOLANA,
    )
    assert not requests_mock.called


def test_coin_falls_back_to_mint_account_decimals(api, requests_mock):
    mint_data = bytes(44) + bytes([9]) + bytes(37)

    def respond(request, context):
        if request.json()['method'] == 'getAssetBatch':
            return {'error': {'code': -32601, 'message': 'Method not found'}}
        value = {
            'owner': 'Tokenkeg',
            'data': [base64.b64encode(mint_data).decode()],
        }
        return {'result': {'context': {'slot': 1}, 'value': value}}

    requests_mock.post(ANY, json=respond)
    ctx = api._context(SolanaRpc(api), datetime.now(timezone.utc), shared={})
    assert ctx.coin(JUP_MINT).decimals == 9
    assert ctx.coin(JUP_MINT).decimals == 9  # memoized per run
    assert [r.json()['method'] for r in requests_mock.request_history] == [
        'getAssetBatch',
        'getAccountInfo',
    ]
