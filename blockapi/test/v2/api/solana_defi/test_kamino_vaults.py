import base64
from datetime import datetime, timezone

import pytest

from blockapi.v2.api.solana_defi import SolanaDefiApi
from blockapi.v2.api.solana_defi.api import _decode
from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.protocols.kamino_vaults import (
    FARMS,
    KaminoVaultsDecoder,
)
from blockapi.v2.models import AssetType

# Random public wallet found via the vault farm's UserState gPA: shares staked
# in the farm plus a dust of shares in the wallet.
OWNER = '6UaCmjUDgTWmuN1B5Tu3MyyfataobEBt6W5gdT7yDups'
EMPTY_OWNER = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'
FETCHED_AT = datetime.fromtimestamp(1796145640, timezone.utc)  # recording time
VAULT = 'A2wsxhA7pF4B2UKVfXocb6TAAP9ipfPJam6oMKgDE5BK'
SHARES_MINT = 'DCqyVY1SFCwq8unnexv9pjujVAC7jsmjfoUWBrNLvbY'
PYUSD = '2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo'
STAKED, DEPOSITED = AssetType.STAKED, AssetType.DEPOSITED

EXPECTED = {(PYUSD, STAKED): 12378657558064, (PYUSD, DEPOSITED): 27}
# Kamino API: stakedShares 12034181.706017824 * tokensPerShare, minutes earlier.
KAMINO_API_STAKED = 12378652095612


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [KaminoVaultsDecoder()]
    return api


@pytest.fixture
def fetched(api, solana_rpc_replay):
    solana_rpc_replay('kamino_vaults')
    fetched = api.fetch_pools(OWNER)
    fetched.time = FETCHED_AT
    return fetched


def amounts(pool):
    return {(i.coin.address, i.asset_type): int(i.raw['amount']) for i in pool.items}


def test_staked_and_wallet_shares(api, fetched):
    # 2x token accounts, wallet mints, vault catalog (hourly), farm users, farm,
    # vault, reserves
    assert fetched.data['rpc_calls'] == 8
    (pool,) = api.parse_pools(fetched).data

    assert pool.pool_info.pool_id == VAULT
    assert pool.pool_info.name == 'Sentora PYUSD'
    assert pool.protocol.protocol_id == 'sol_kamino_vault'
    assert pool.protocol.has_supported_portfolio
    assert amounts(pool) == EXPECTED
    assert EXPECTED[PYUSD, STAKED] == pytest.approx(KAMINO_API_STAKED, rel=1e-5)
    assert all(i.balance > 0 and not i.is_wallet for i in pool.items)


def test_wallet_without_vault_positions(api, solana_rpc_replay):
    solana_rpc_replay('kamino_vaults/empty')
    fetched = api.fetch_pools(EMPTY_OWNER)
    assert fetched.data['rpc_calls'] == 5  # receipt check (4), farm users
    assert api.parse_pools(fetched).data == []


def _patch(fetched, pk, offset, value: bytes, key='sol_kamino_vault'):
    account = fetched.extra[key][pk]
    data = bytearray(base64.b64decode(account['data']))
    data[offset : offset + len(value)] = value
    account['data'] = base64.b64encode(data).decode()


def test_delegated_farm_stake_is_skipped(api, fetched):
    user = next(
        pk for pk, a in fetched.extra['sol_kamino_vault'].items() if a['owner'] == FARMS
    )
    _patch(fetched, user, 80, b'\1')  # isFarmDelegated
    (pool,) = api.parse_pools(fetched).data
    assert amounts(pool) == {(PYUSD, DEPOSITED): 27}


def test_layout_change_raises(api, fetched):
    _patch(fetched, VAULT, 0, b'\0', key='shared')
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_missing_vault_behind_a_farm_raises(api, fetched):
    """A farm staking known kVault shares whose vault does not read back must
    fail the decoder, not look like a withdrawn stake."""
    ctx = api._context(None, FETCHED_AT, shared=_decode(fetched.extra['shared']))
    del ctx.shared[VAULT]
    users = list(_decode(fetched.extra['sol_kamino_vault']).values())

    class Rpc:
        def get_program_accounts(self, program, filters):
            return users

        def index(self, program, disc, offset):
            return {SHARES_MINT: VAULT}

        def get_multiple_accounts(self, pks):
            return {pk: None for pk in pks}

    with pytest.raises(DecoderLayoutError, match='not fetched'):
        KaminoVaultsDecoder().fetch(Rpc(), OWNER, ctx)
