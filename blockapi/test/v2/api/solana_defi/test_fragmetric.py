import base64
from datetime import datetime, timezone

import pytest

from blockapi.v2.api.solana_defi import SolanaDefiApi
from blockapi.v2.api.solana_defi.api import _decode
from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.protocols.fragmetric import (
    FRAGSOL,
    FragmetricDecoder,
    user_fund_address,
    user_reward_address,
    withdrawing,
)
from blockapi.v2.models import AssetType

# Random public wallet found in Fragmetric's transaction history: fragSWTCH in
# the wallet, fragSOL in a pending withdrawal, unclaimed SWTCH rewards.
OWNER = 'E2Yrok4M6XEJZm5zwxZf4X7333rb32jrc2oMYbTKfLA8'
EMPTY_OWNER = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'
FETCHED_AT = datetime(2026, 12, 17, 16, 10, tzinfo=timezone.utc)
FRAGSWTCH = 'FRAGW7L9BxkCMbivRN5HE2iXuA196v3fHA86GY16nV4L'
SWTCH = 'SW1TCHLmRGTfW5xZknqQdpdarB8PD95sJYWpNp9TbFx'
STAKED, LOCKED, REWARDS = AssetType.STAKED, AssetType.LOCKED, AssetType.REWARDS


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [FragmetricDecoder()]
    return api


@pytest.fixture
def fetched(api, solana_rpc_replay):
    solana_rpc_replay('fragmetric/holder')
    fetched = api.fetch_pools(OWNER)
    fetched.time = FETCHED_AT
    return fetched


def amounts(pool):
    return {(i.coin.address, i.asset_type): int(i.raw['amount']) for i in pool.items}


def test_receipts_withdrawals_and_rewards(api, fetched):
    # 2x token accounts, wallet mints, user PDAs, 2x reward update simulation,
    # reward tables
    assert fetched.data['rpc_calls'] == 7
    pools = {p.pool_info.pool_id: p for p in api.parse_pools(fetched).data}

    assert amounts(pools[user_fund_address(OWNER, FRAGSOL)]) == {
        (FRAGSOL, LOCKED): 13963296623,
        (SWTCH, REWARDS): 591751,
    }
    assert amounts(pools[user_fund_address(OWNER, FRAGSWTCH)]) == {
        (FRAGSWTCH, STAKED): 19937800406,
    }
    for pool in pools.values():
        assert pool.protocol.protocol_id == 'sol_fragmetric'
        assert all(i.balance > 0 and not i.is_wallet for i in pool.items)


def test_wallet_without_fragmetric(api, solana_rpc_replay):
    solana_rpc_replay('fragmetric/empty')
    fetched = api.fetch_pools(EMPTY_OWNER)
    assert fetched.data['rpc_calls'] == 4  # receipt check (3), user PDAs
    assert api.parse_pools(fetched).data == []


def test_rewards_of_another_user_raise(api, fetched):
    pk = user_reward_address(OWNER, FRAGSOL)
    account = fetched.extra['sol_fragmetric'][pk]
    data = bytearray(base64.b64decode(account['data']))
    data[43:75] = bytes(32)  # user
    account['data'] = base64.b64encode(data).decode()
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_withdrawal_requests_with_optional_mints(fetched):
    """Option<Pubkey> fields shift the following requests; a Some must be skipped."""
    fund = _decode(fetched.extra['sol_fragmetric'])[user_fund_address(OWNER, FRAGSOL)]
    data = bytearray(fund.data[:119])  # header, vec len at 115
    request = (1).to_bytes(16, 'little') + (5).to_bytes(8, 'little') + bytes(8)
    some = b'\1' + bytes(32)
    data[115:119] = (2).to_bytes(4, 'little')
    data += request + some + b'\0' + bytes(14)  # mint Some, program None
    data += request + b'\0' + some + bytes(14)
    assert (
        withdrawing(type(fund)(fund.pubkey, fund.owner, bytes(data), 0), OWNER, FRAGSOL)
        == 10
    )
