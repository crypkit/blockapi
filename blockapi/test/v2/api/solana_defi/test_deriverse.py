import struct
from base64 import b64decode, b64encode
from decimal import Decimal

import pytest

from blockapi.v2.api.solana_defi import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import DecoderLayoutError, RawAccount
from blockapi.v2.api.solana_defi.protocols.deriverse import (
    NEXT_ROOT,
    PROGRAM,
    ROOT,
    DeriverseDecoder,
    client_primary_address,
    lp_amounts,
)
from blockapi.v2.models import AssetType

# Random public wallets found via gPA over Deriverse client primary accounts.
TWO_LPS = '8EF8x3FKoh3FZQQAmkn9oMh567NgP28XVjWk6w1k3YqY'
ZERO_LP = 'DcSy5pkuqqFM719tzqqXRwiXSe258AiMDZ9D3wW4LX9K'
NO_CLIENT = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'

SOL_USDC = '8Wk2L1yDovBJifCN1o86X7g7pDcqLau39m6tEsJ9Sheh'
CBBTC_USDC = '3vzgUvXqpqdKH55R4xVcAbThoXt5xusVLojquA3s1YHh'
WSOL = 'So11111111111111111111111111111111111111112'
CBBTC = 'cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij'
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [DeriverseDecoder()]
    return api


def fetch(api, solana_rpc_replay, case, owner):
    solana_rpc_replay(f'deriverse/{case}')
    return api.fetch_pools(owner)


def test_lp_positions(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'lp', TWO_LPS)
    assert fetched.data['rpc_calls'] == 2

    pools = api.parse_pools(fetched).data
    assert {p.pool_info.pool_id: p.pool_info.name for p in pools} == {
        SOL_USDC: 'unknown/USDC',  # public RPC has no DAS symbol for wSOL
        CBBTC_USDC: 'cbBTC/USDC',
    }
    assert {
        p.pool_info.pool_id: {i.coin.address: i.balance for i in p.items} for p in pools
    } == {
        SOL_USDC: {WSOL: Decimal('0.174124631'), USDC: Decimal('12.761193')},
        CBBTC_USDC: {CBBTC: Decimal('0.03209237'), USDC: Decimal('1953.459301')},
    }
    for pool in pools:
        assert pool.protocol.protocol_id == 'sol_deriverse'
        assert pool.protocol.has_supported_portfolio is True
        assert {i.asset_type for i in pool.items} == {AssetType.LIQUIDITY_POOL}


@pytest.mark.parametrize('case, owner', [('no_lp', ZERO_LP), ('no_client', NO_CLIENT)])
def test_no_position_returns_empty(api, solana_rpc_replay, case, owner):
    fetched = fetch(api, solana_rpc_replay, case, owner)
    assert fetched.data['rpc_calls'] == 1
    assert api.parse_pools(fetched).data == []


def test_lp_amounts_fee_share():
    # Whole supply: reserves only. Half: a quarter of the pool fees on top.
    assert lp_amounts(10, 300, 500, 10, 40) == (300, 500)
    assert lp_amounts(5, 300, 500, 10, 40) == (150, 260)


def _tamper(accounts, pk, change):
    accounts[pk] = {
        **accounts[pk],
        'data': b64encode(change(b64decode(accounts[pk]['data']))).decode(),
    }


def test_instrument_size_change_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'lp', TWO_LPS)
    _tamper(fetched.extra['shared'], SOL_USDC, lambda d: d + bytes(8))
    with pytest.raises(DecoderLayoutError, match='data size'):
        api.parse_pools(fetched)


def test_missing_instrument_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'lp', TWO_LPS)
    del fetched.extra['shared'][CBBTC_USDC]
    with pytest.raises(DecoderLayoutError, match='instrument 2 not found'):
        api.parse_pools(fetched)


def test_client_size_change_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'lp', TWO_LPS)
    _tamper(
        fetched.extra['sol_deriverse'],
        client_primary_address(TWO_LPS),
        lambda d: d + bytes(16),
    )
    with pytest.raises(DecoderLayoutError, match='data size'):
        api.parse_pools(fetched)


def test_client_of_other_wallet_raises(api, solana_rpc_replay):
    fetched = fetch(api, solana_rpc_replay, 'lp', TWO_LPS)
    _tamper(
        fetched.extra['sol_deriverse'],
        client_primary_address(TWO_LPS),
        lambda d: d[:8] + bytes(32) + d[40:],
    )
    with pytest.raises(DecoderLayoutError, match='another wallet'):
        api.parse_pools(fetched)


def test_program_version_change_raises(api):
    root = RawAccount(ROOT, PROGRAM, struct.pack('<II', 2, 1) + bytes(304), 0)
    ctx = api._context(None, None, shared={})
    client = client_primary_address(NO_CLIENT)
    ctx.pda_accounts.update({client: None, ROOT: root, NEXT_ROOT: None})
    assert DeriverseDecoder().fetch(None, NO_CLIENT, ctx) == {}
    # A version bump moves every PDA; never report that as "no LP".
    for change in ({NEXT_ROOT: root}, {ROOT: None, NEXT_ROOT: None}):
        ctx.pda_accounts.update(change)
        with pytest.raises(DecoderLayoutError, match='version'):
            DeriverseDecoder().fetch(None, NO_CLIENT, ctx)
