import base64
from typing import TYPE_CHECKING, Optional, Union

import base58

from blockapi.v2.api.solana import _HeliusRetry
from blockapi.v2.api.solana_defi.base import RawAccount

if TYPE_CHECKING:
    from blockapi.v2.api.solana import SolanaApi


def memcmp(offset: int, value: Union[bytes, str]) -> dict:
    """gPA memcmp filter; bytes (e.g. a discriminator) or a base58 pubkey."""
    if isinstance(value, bytes):
        value = base58.b58encode(value).decode()
    return {'memcmp': {'offset': offset, 'bytes': value}}


def data_size(size: int) -> dict:
    return {'dataSize': size}


class SolanaRpc:
    """Account reads over SolanaApi._request (Helius retry, rate limit); counts calls."""

    CHUNK = 100

    def __init__(self, api: 'SolanaApi'):
        self._api = api
        self.retry = _HeliusRetry()
        self.calls = 0

    def _call(self, method: str, params: list) -> dict:
        self.calls += 1
        return self._api._request(method, params, retry=self.retry)['result']

    def get_account(self, pk: str) -> Optional[RawAccount]:
        res = self._call('getAccountInfo', [pk, {'encoding': 'base64'}])
        return _raw(pk, res['value'], res['context']['slot'])

    def get_multiple_accounts(self, pks: list[str]) -> dict[str, Optional[RawAccount]]:
        pks = list(dict.fromkeys(pks))
        out = {}
        for i in range(0, len(pks), self.CHUNK):
            chunk = pks[i : i + self.CHUNK]
            res = self._call('getMultipleAccounts', [chunk, {'encoding': 'base64'}])
            slot = res['context']['slot']
            out.update(
                (pk, _raw(pk, value, slot)) for pk, value in zip(chunk, res['value'])
            )
        return out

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
        res = self._call('getProgramAccounts', [program, config])
        slot = res['context']['slot']
        return [_raw(a['pubkey'], a['account'], slot) for a in res['value']]


def _raw(pk: str, value: Optional[dict], slot: int) -> Optional[RawAccount]:
    if value is None:
        return None
    return RawAccount(
        pubkey=pk,
        owner=value['owner'],
        data=base64.b64decode(value['data'][0]),
        slot=slot,
    )
