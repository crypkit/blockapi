from decimal import Decimal
from unittest.mock import Mock

import pytest
from requests.exceptions import ReadTimeout

from blockapi.test.v2.api.conftest import read_file
from blockapi.test.v2.test_data import nano_test_address
from blockapi.v2.api import NanoRpcApi
from blockapi.v2.base import ApiException
from blockapi.v2.coins import COIN_XNO
from blockapi.v2.models import Blockchain, FetchResult

URL = 'https://node.somenano.com/proxy'


def test_fetch_balances(requests_mock):
    requests_mock.post(URL, text=read_file('data/nano_account_balance_response.json'))
    api = NanoRpcApi()
    balances = api.get_balance(nano_test_address)
    assert len(balances) == 1
    assert balances[0].balance_raw == Decimal('325586539664609129644855132177')
    # balance_raw is exact; balance goes through raw_to_decimals, which works in
    # the default 28-digit decimal context.
    assert balances[0].balance == Decimal('0.3255865396646091296448551322')
    assert balances[0].coin == COIN_XNO
    assert requests_mock.last_request.json() == {
        'action': 'account_balance',
        'account': nano_test_address,
    }
    assert requests_mock.last_request.timeout == (3.0, 10.0)


def test_coin():
    assert COIN_XNO.symbol == 'XNO'
    assert COIN_XNO.decimals == 30
    assert COIN_XNO.blockchain == Blockchain.NANO
    assert COIN_XNO.info.coingecko_id == 'nano'


def test_receivable_is_not_balance(requests_mock):
    requests_mock.post(
        URL, json={'balance': '0', 'pending': '1000', 'receivable': '1000'}
    )
    assert NanoRpcApi().get_balance(nano_test_address) == []


def test_one_xno(requests_mock):
    requests_mock.post(URL, json={'balance': '1' + '0' * 30, 'receivable': '0'})
    balances = NanoRpcApi().get_balance(nano_test_address)
    assert balances[0].balance == Decimal(1)


@pytest.mark.parametrize(
    'response',
    [
        None,
        {},
        {'error': 'Bad account number'},
        *[{'balance': value} for value in [None, 1, '', '-1', '1.5', 'NaN']],
    ],
)
def test_invalid_response_is_not_zero(response):
    with pytest.raises(ApiException):
        NanoRpcApi().parse_balances(FetchResult(data=response))


@pytest.mark.parametrize('status', [429, 502])
def test_http_failure_does_not_retry_or_return_zero(requests_mock, status):
    requests_mock.post(URL, status_code=status, json={})
    sleep_provider = Mock()
    api = NanoRpcApi(sleep_provider=sleep_provider)
    with pytest.raises(ApiException):
        api.get_balance(nano_test_address)
    assert requests_mock.call_count == 1
    sleep_provider.sleep.assert_not_called()


def test_read_timeout_is_not_zero(requests_mock):
    requests_mock.post(URL, exc=ReadTimeout('stalled'))
    with pytest.raises(ApiException):
        NanoRpcApi().get_balance(nano_test_address)
