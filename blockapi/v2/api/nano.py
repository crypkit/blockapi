from decimal import Decimal

from blockapi.v2.base import ApiException, BalanceMixin, BlockchainApi
from blockapi.v2.coins import COIN_XNO
from blockapi.v2.models import (
    ApiOptions,
    AssetType,
    BalanceItem,
    Blockchain,
    FetchResult,
    ParseResult,
)


class NanoRpcApi(BlockchainApi, BalanceMixin):
    """
    Nano (XNO) account balances from a public Nano node RPC:
    https://docs.nano.org/commands/rpc-protocol/#account_balance

    The default node is SomeNano's keyless public proxy; pass base_url to use
    another node. Only the settled ``balance`` is reported: ``receivable``
    funds are not spendable until the account owner receives them.
    """

    coin = COIN_XNO
    api_options = ApiOptions(
        blockchain=Blockchain.NANO,
        base_url='https://node.somenano.com',
        rate_limit=0.5,
    )
    supported_requests = {
        'get_balance': '/proxy',
    }
    http_timeout = (3.0, 10.0)
    max_rate_limit_retries = 1

    def fetch_balances(self, address: str) -> FetchResult:
        return self.get_data('get_balance', address=address)

    def _get_response(self, request_method, headers, params, req_args):
        url = self._build_request_url(request_method)
        return self._session.post(
            url,
            json={'action': 'account_balance', 'account': req_args['address']},
            headers=headers,
            timeout=self.http_timeout,
        )

    def parse_balances(self, fetch_result: FetchResult) -> ParseResult:
        response = fetch_result.data
        if not isinstance(response, dict) or 'error' in response:
            raise ApiException('Nano node balance request was not successful')

        balance = response.get('balance')
        if not isinstance(balance, str) or not balance.isdigit():
            raise ApiException('Invalid Nano account balance')

        # The node answers in raw: 1 XNO = 10^30 raw.
        balance_raw = Decimal(balance)
        if not balance_raw:
            return ParseResult()

        return ParseResult(
            data=[
                BalanceItem.from_api(
                    balance_raw=balance_raw,
                    coin=self.coin,
                    asset_type=AssetType.AVAILABLE,
                    raw=response,
                )
            ]
        )
