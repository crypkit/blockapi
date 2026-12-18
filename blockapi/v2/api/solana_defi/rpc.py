import base64
import time
from typing import Optional, Union

import base58

from blockapi.v2.api.solana import SolanaApi, _HeliusRetry
from blockapi.v2.api.solana_defi.base import DecoderLayoutError, RawAccount
from blockapi.v2.base import ApiException

INDEX_TTL_SECONDS = 3600
# (program, discriminator, offset) -> (monotonic time, index); see SolanaRpc.index
_indexes: dict[tuple[str, bytes, int], tuple[float, dict[str, str]]] = {}


def memcmp(offset: int, value: Union[bytes, str]) -> dict:
    """gPA memcmp filter; bytes (e.g. a discriminator) or a base58 pubkey."""
    if isinstance(value, bytes):
        value = base58.b58encode(value).decode()
    return {'memcmp': {'offset': offset, 'bytes': value}}


def data_size(size: int) -> dict:
    return {'dataSize': size}


class SolanaRpc:
    """Account reads over SolanaApi._request (Helius retry, rate limit).

    `calls` counts every request the api sent since, DAS and mint reads included.
    """

    CHUNK = SolanaApi.MULTIPLE_ACCOUNTS_BATCH_SIZE

    def __init__(self, api: 'SolanaApi'):
        self._api = api
        self.retry = _HeliusRetry()
        self._first_request_id = api._request_id

    @property
    def calls(self) -> int:
        return self._api._request_id - self._first_request_id

    def _call(self, method: str, params: list) -> dict:
        return self._api._request(method, params, retry=self.retry)['result']

    def token_accounts(self, owner: str) -> list[dict]:
        """jsonParsed token accounts of both token programs (60 s cache)."""
        responses = self._api._get_token_accounts(owner, retry=self.retry)
        return [a for r in responses for a in r['result']['value']]

    def get_multiple_accounts(
        self, pks: list[str], data_slice: Optional[tuple[int, int]] = None
    ) -> dict[str, Optional[RawAccount]]:
        pks = list(dict.fromkeys(pks))
        config = {'encoding': 'base64'}
        if data_slice:
            config['dataSlice'] = {'offset': data_slice[0], 'length': data_slice[1]}
        out = {}
        for i in range(0, len(pks), self.CHUNK):
            chunk = pks[i : i + self.CHUNK]
            res = self._call('getMultipleAccounts', [chunk, config])
            slot = res['context']['slot']
            out.update(
                (pk, _raw(pk, value, slot)) for pk, value in zip(chunk, res['value'])
            )
        return out

    def simulate(
        self, transaction: bytes, pks: list[str]
    ) -> dict[str, Optional[RawAccount]]:
        """The accounts `pks` after simulating the unsigned `transaction` (any
        blockhash); nothing is sent. A failed simulation raises."""
        config = {
            'encoding': 'base64',
            'sigVerify': False,
            'replaceRecentBlockhash': True,
            'accounts': {'encoding': 'base64', 'addresses': pks},
        }
        tx = base64.b64encode(transaction).decode()
        res = self._call('simulateTransaction', [tx, config])
        if err := res['value']['err']:
            raise ApiException(f'simulation failed: {err}')
        slot = res['context']['slot']
        return {
            pk: _raw(pk, value, slot)
            for pk, value in zip(pks, res['value']['accounts'])
        }

    def get_program_accounts(
        self,
        program: str,
        filters: list[dict],
        data_slice: Optional[tuple[int, int]] = None,
    ) -> list[RawAccount]:
        config = {
            'encoding': 'base64',
            'filters': filters,
            'withContext': True,
        }
        if data_slice:
            config['dataSlice'] = {
                'offset': data_slice[0],
                'length': data_slice[1],
            }
        if not self._api._is_helius_rpc():
            res = self._call('getProgramAccounts', [program, config])
            slot = res['context']['slot']
            return [_raw(a['pubkey'], a['account'], slot) for a in res['value']]

        # Helius serves gPA paginated (cheaper, no timeouts on big programs); a
        # short page is not the end, only a null paginationKey is.
        config['limit'] = self._api.HELIUS_PROGRAM_ACCOUNTS_PAGE_SIZE
        out, seen = [], set()
        while True:
            res = self._call('getProgramAccountsV2', [program, config])
            slot = res['context']['slot']
            out += [
                _raw(a['pubkey'], a['account'], slot) for a in res['value']['accounts']
            ]
            key = res['value'].get('paginationKey')
            if key is None:
                return out
            if key in seen:
                raise ApiException('Solana RPC returned a repeated pagination key')
            seen.add(key)
            config = {**config, 'paginationKey': key}

    def index(self, program: str, disc: bytes, offset: int) -> dict[str, str]:
        """{pubkey at `offset`: account} over every account of `program` with
        discriminator `disc`, e.g. receipt mint -> reserve. One gPA reading 32
        bytes per account, cached for the process for an hour, so an account
        created since is missed until then."""
        key = (program, disc, offset)
        cached = _indexes.get(key)
        if cached and time.monotonic() - cached[0] < INDEX_TTL_SECONDS:
            return cached[1]
        accounts = self.get_program_accounts(
            program, [memcmp(0, disc)], data_slice=(offset, 32)
        )
        index, repeated = {}, set()
        for a in accounts:
            if len(a.data) != 32:
                raise DecoderLayoutError(f'{a.pubkey}: no pubkey at {offset}')
            pubkey = base58.b58encode(a.data).decode()
            if pubkey in index:
                repeated.add(pubkey)
            index[pubkey] = a.pubkey
        # A pubkey several accounts share (e.g. 10 kToken mints of legacy-size
        # klend reserves, 2026-12) names none of them.
        for pubkey in repeated:
            del index[pubkey]
        _indexes[key] = (time.monotonic(), index)
        return index


def _raw(pk: str, value: Optional[dict], slot: int) -> Optional[RawAccount]:
    if value is None:
        return None
    return RawAccount(
        pubkey=pk,
        owner=value['owner'],
        data=base64.b64decode(value['data'][0]),
        slot=slot,
    )
