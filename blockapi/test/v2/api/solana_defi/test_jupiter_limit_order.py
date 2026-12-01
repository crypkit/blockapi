import base64
from decimal import Decimal

import pytest

from blockapi.test.v2.api.solana_defi.conftest import PREFETCH_CALLS
from blockapi.v2.api import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.protocols.jupiter_limit_order import (
    JupiterLimitOrderDecoder,
)
from blockapi.v2.models import AssetType

# random public makers found via getProgramAccounts on both order programs
MAKER = '9U1R8nzszQefHgT81HLpnh4ErLQqr2YEi7T4KzP1vpSb'
NO_ORDERS = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'
LEGACY_ORDER = '3Ah3HtcVNNbEHfa9iwWWyNnuwx5m3BAM1c1tHSmi8LwZ'
TRIGGER_ORDER = 'AeXaSSLPDLni5LcrNRTcRsLbnTvRgSGHH3GikB7s8ytj'


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [JupiterLimitOrderDecoder()]
    return api


@pytest.fixture
def fetched(api, solana_rpc_replay):
    solana_rpc_replay('jupiter_limit_order/mixed')
    return api.fetch_pools(MAKER)


def _patch(fetched, order, patch):
    account = fetched.extra['sol_jupiter_lo'][order]
    account['data'] = base64.b64encode(
        patch(bytearray(base64.b64decode(account['data'])))
    ).decode()


def test_orders_of_both_programs(api, fetched):
    assert fetched.data['rpc_calls'] == 2 + PREFETCH_CALLS
    pools = {p.pool_info.pool_id: p for p in api.parse_pools(fetched).data}

    # 5 Trigger v1 + 1 legacy orders, all matched lite-api.jup.ag trigger/v1
    names = sorted(p.pool_info.name for p in pools.values())
    assert names == ['Limit Order'] + ['Trigger Order'] * 5
    for pool in pools.values():
        assert pool.protocol.protocol_id == 'sol_jupiter_lo'
        assert pool.protocol.has_supported_portfolio
        (deposit,) = pool.items
        assert deposit.asset_type == AssetType.DEPOSITED
        assert deposit.balance > 0
        assert deposit.raw['output_mint'] != deposit.coin.address

    (legacy,) = pools[LEGACY_ORDER].items
    assert legacy.coin.address == 'GXyag6Way7vNsNvkYQwAnrRpmN4sApUwcfcuNiPgQBux'
    assert legacy.balance == Decimal('198844.301173')
    (trigger,) = pools[TRIGGER_ORDER].items
    assert trigger.coin.address == 'AsjDpEEmQgGboRLzq3iJ4ZSKHQuM8E138WVkXm1d3hat'
    assert trigger.balance == Decimal('22601.486521')


def test_wallet_without_orders(api, solana_rpc_replay):
    solana_rpc_replay('jupiter_limit_order/empty')
    fetched = api.fetch_pools(NO_ORDERS)
    assert fetched.data['rpc_calls'] == 2
    assert api.parse_pools(fetched).data == []


def test_filled_order_is_skipped(api, fetched):
    def zero_making(data):
        data[121:129] = bytes(8)
        return data

    _patch(fetched, LEGACY_ORDER, zero_making)
    pools = api.parse_pools(fetched).data
    assert len(pools) == 5
    assert LEGACY_ORDER not in {p.pool_info.pool_id for p in pools}


@pytest.mark.parametrize(
    'patch',
    [
        lambda data: data[:-1],
        lambda data: bytes(8) + data[8:],
        lambda data: data[:8] + bytes(32) + data[40:],
    ],
    ids=['size', 'discriminator', 'maker'],
)
def test_layout_mismatch_raises(api, fetched, patch):
    _patch(fetched, TRIGGER_ORDER, patch)
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)
