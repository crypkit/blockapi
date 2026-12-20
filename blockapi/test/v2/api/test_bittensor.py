from decimal import Decimal

import pytest

from blockapi.test.v2.api.conftest import read_json_file
from blockapi.v2.api import BittensorApi
from blockapi.v2.base import ApiException, InvalidAddressException
from blockapi.v2.models import AssetType

URL = 'https://entrypoint-finney.opentensor.ai'
# Public coldkeys: one with a Lending short on netuid 43 (stakes kept on netuids
# 0 and 44), one with a buying long on netuid 116
SHORT_HOLDER = '5HpLNkfDffaM4y4Lqr5SWojjWzM6w2KfJMfVDd1kNUh6AEyB'
BUY_LONG_HOLDER = '5DCVcMaxQKKtcBAZLFjA9twRe7MZ1UbBBqvd5Dgfr1UUjVTZ'


def mock_rpc(requests_mock, name: str) -> list:
    """Replays recorded HTTP responses (JSON-RPC batches) in order."""
    responses = read_json_file(f'data/bittensor/{name}.json')
    requests_mock.post(URL, [dict(json=response) for response in responses])
    return responses


@pytest.mark.parametrize(
    'name, address, expected',
    [
        (
            'short',
            SHORT_HOLDER,
            [
                ('TAO', AssetType.AVAILABLE, Decimal('0.276502979')),
                ('TAO', AssetType.LOCKED, Decimal('0.093')),
                # collateral and sale proceeds in custody
                ('TAO', AssetType.LENDING, Decimal('1.015538113')),
                ('TAO', AssetType.REWARDS, Decimal('0.003207821')),
                ('TAO', AssetType.STAKED, Decimal('0.45')),
                # the alpha the short sold and owes
                ('SN43', AssetType.LENDING_BORROW, Decimal('92.965896578')),
                ('SN44', AssetType.STAKED, Decimal('3.312149294')),
            ],
        ),
        (
            'buy_long',
            BUY_LONG_HOLDER,
            [
                ('TAO', AssetType.AVAILABLE, Decimal('294.147213692')),
                # the lifted TAO
                ('TAO', AssetType.LENDING_BORROW, Decimal('12')),
                ('TAO', AssetType.REWARDS, Decimal('0.002893664')),
                ('TAO', AssetType.STAKED, Decimal('0.163190539')),
                # locked alpha collateral, off stake
                ('SN116', AssetType.LENDING, Decimal('7852.231616186')),
                ('SN116', AssetType.STAKED, Decimal('2988.510406792')),
            ],
        ),
    ],
)
def test_balances(requests_mock, name, address, expected):
    responses = mock_rpc(requests_mock, name)

    balances = BittensorApi().get_balance(address)

    assert [(b.coin.symbol, b.asset_type, b.balance) for b in balances] == expected
    # a subnet coin's address is its netuid
    assert all(b.coin.address == b.coin.symbol[2:] for b in balances[-2:])

    # every read pinned to the finalized block
    block = responses[0][0]['result']
    calls = [call for r in requests_mock.request_history[1:] for call in r.json()]
    assert {call['params'][-1] for call in calls} == {block}


def test_frozen_beyond_reserved_is_locked(requests_mock):
    responses = mock_rpc(requests_mock, 'short')
    reads = responses[1]
    account = bytearray.fromhex(reads[0]['result'][2:])
    # reserved is 0.093 TAO; a 0.293 TAO freeze also holds 0.2 TAO of free
    account[32:40] = (293_000_000).to_bytes(8, 'little')
    reads[0]['result'] = '0x' + account.hex()

    balances = BittensorApi().get_balance(SHORT_HOLDER)

    assert [(b.asset_type, b.balance) for b in balances[:2]] == [
        (AssetType.AVAILABLE, Decimal('0.076502979')),
        (AssetType.LOCKED, Decimal('0.293')),
    ]


@pytest.mark.parametrize(
    'address',
    [
        'not-an-address',
        # bad checksum
        '5HpLNkfDffaM4y4Lqr5SWojjWzM6w2KfJMfVDd1kNUh6AEyC',
        # Polkadot format of a valid key
        '138CcrUAWJhux2axy1tacZdK1pUPs4nwmUu9Yhua5YFvjbLE',
    ],
)
def test_invalid_address_raises(address):
    with pytest.raises(InvalidAddressException):
        BittensorApi().get_balance(address)


def test_unknown_stake_layout_raises(requests_mock):
    responses = mock_rpc(requests_mock, 'short')
    responses[1][1]['result'] += '00'

    with pytest.raises(ApiException, match='Unexpected StakeInfo layout'):
        BittensorApi().get_balance(SHORT_HOLDER)
