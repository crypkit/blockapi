import hashlib
from collections import defaultdict
from typing import Iterable, Optional

import base58
from requests import Response

from blockapi.v2.api.subscan import _is_ss58_address
from blockapi.v2.base import (
    ApiException,
    BalanceMixin,
    CustomizableBlockchainApi,
    InvalidAddressException,
)
from blockapi.v2.coins import COIN_TAO
from blockapi.v2.models import (
    ApiOptions,
    AssetType,
    BalanceItem,
    Blockchain,
    Coin,
    FetchResult,
    ParseResult,
)

SS58_PREFIX = 42
# Storage prefixes twox128(pallet) + twox128(item); see _storage_key for the rest
SYSTEM_ACCOUNT_PREFIX = (
    '0x26aa394eea5630e07c48ae0c9558cef7b99d880ec681799c0cf30e8886371da9'
)
LENDING_PREFIX = '0xdd16f7b10cde22d7f3f35de6fcd954eb'
HOLDER_POSITIONS_PREFIX = LENDING_PREFIX + 'c12f43904adae6965ec40bea1bde54f7'
SHORT_ROOT_COLLATERAL_PREFIX = LENDING_PREFIX + '21885a5439bd7d721230c2e8202a5dbc'
# Lending Side -> its positions map: Short, Long, BuyLong
SHORT = 0
POSITION_PREFIXES = {
    SHORT: LENDING_PREFIX + '9a4ea0593d7f97323d947a42bc6c2639',
    1: LENDING_PREFIX + '24bb891857121520c825e2d872f71c52',
    2: LENDING_PREFIX + 'd4c42a8629f49b7a97279ed1f38dcd3c',
}
# AccountInfo: 4 x u32 counters, then u64 free, reserved, frozen and u128 flags
ACCOUNT_INFO_SIZE = 56
ROOT_NETUID = 0


def subnet_coin(netuid: int) -> Coin:
    # CoinGecko lists subnet tokens on platform 'bittensor' under their netuid.
    return Coin(
        symbol=f'SN{netuid}',
        name=f'Bittensor Subnet {netuid}',
        decimals=COIN_TAO.decimals,
        blockchain=Blockchain.BITTENSOR,
        address=str(netuid),
    )


class _ScaleReader:
    """Reads SCALE, the binary encoding of Substrate runtime data."""

    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def bytes(self, size: int) -> bytes:
        chunk = self.data[self.pos : self.pos + size]
        if len(chunk) != size:
            raise ApiException('Truncated SCALE data')
        self.pos += size
        return chunk

    def compact(self) -> int:
        first = self.bytes(1)[0]
        mode = first & 0b11
        if mode == 3:
            return int.from_bytes(self.bytes((first >> 2) + 4), 'little')
        self.pos -= 1
        return int.from_bytes(self.bytes(1 << mode), 'little') >> 2


class BittensorApi(CustomizableBlockchainApi, BalanceMixin):
    """
    Native TAO, stakes, unclaimed root dividends and Lending positions of a
    coldkey, read from a Subtensor node.

    API docs: https://docs.learnbittensor.org/subtensor-nodes/
    Explorer: https://taostats.io
    """

    coin = COIN_TAO
    # Public nodes allow about 100 HTTP requests a minute per IP; a fetch is
    # 2 requests (3 with Lending positions).
    api_options = ApiOptions(
        blockchain=Blockchain.BITTENSOR,
        base_url='https://entrypoint-finney.opentensor.ai',
        rate_limit=2,
    )

    # JSON-RPC: every call posts to the base url
    supported_requests = {}

    def fetch_balances(self, address: str) -> FetchResult:
        account = _coldkey(address)
        coldkey = '0x' + account.hex()
        # All reads come from one finalized block, so a stake move between
        # them cannot be counted twice or missed.
        (block,) = self._rpc(('chain_getFinalizedHead', []))
        account_info, stake_info, root_basket_owed, holder_positions = self._rpc(
            ('state_getStorage', [_storage_key(SYSTEM_ACCOUNT_PREFIX, account), block]),
            (
                'state_call',
                ['StakeInfoRuntimeApi_get_stake_info_for_coldkey', coldkey, block],
            ),
            (
                'state_call',
                ['BetaBasketRuntimeApi_get_root_basket_owed', coldkey, block],
            ),
            (
                'state_getStorage',
                [_storage_key(HOLDER_POSITIONS_PREFIX, account), block],
            ),
        )
        positions = []
        if open_positions := _parse_holder_positions(holder_positions):
            # The position and, for a short, the root stake lock backing it
            keys = [
                (
                    _storage_key(POSITION_PREFIXES[side], account, netuid),
                    (
                        _storage_key(SHORT_ROOT_COLLATERAL_PREFIX, account, netuid)
                        if side == SHORT
                        else None
                    ),
                )
                for side, netuid in open_positions
            ]
            # One call for all keys: a batch of one call per key can be too large
            (changes,) = self._rpc(
                (
                    'state_queryStorageAt',
                    [[key for pair in keys for key in pair if key], block],
                )
            )
            values = dict(changes[0]['changes'])
            positions = [
                dict(
                    side=side,
                    netuid=netuid,
                    position=values[position],
                    root_lock=values.get(root_lock),
                )
                for (side, netuid), (position, root_lock) in zip(open_positions, keys)
            ]

        return FetchResult(
            data=dict(
                block=block,
                account_info=account_info,
                stake_info=stake_info,
                root_basket_owed=root_basket_owed,
                positions=positions,
            )
        )

    def parse_balances(self, fetch_result: FetchResult) -> ParseResult:
        data = fetch_result.data
        balances = list(self._yield_account_balances(data['account_info']))
        # (netuid, asset type) -> raw amount; netuid 0 is TAO
        holdings = {
            (netuid, AssetType.STAKED): stake
            for netuid, stake in _parse_stakes(data['stake_info']).items()
        }
        # Root dividends wait in validator baskets; a claim pays them as TAO
        holdings[ROOT_NETUID, AssetType.REWARDS] = _parse_u64(data['root_basket_owed'])
        holdings.update(_parse_positions(data['positions']))
        for (netuid, asset_type), amount in sorted(holdings.items()):
            if amount:
                balances.append(
                    BalanceItem.from_api(
                        balance_raw=amount,
                        coin=(
                            self.coin if netuid == ROOT_NETUID else subnet_coin(netuid)
                        ),
                        asset_type=asset_type,
                        raw=dict(netuid=netuid),
                    )
                )

        return ParseResult(data=balances)

    def _yield_account_balances(
        self, account_info: Optional[str]
    ) -> Iterable[BalanceItem]:
        if account_info is None:  # account never held anything
            return

        data = bytes.fromhex(account_info[2:])
        if len(data) != ACCOUNT_INFO_SIZE:
            raise ApiException(f'Unexpected AccountInfo size {len(data)}')

        free, reserved, frozen = (
            int.from_bytes(data[start : start + 8], 'little') for start in (16, 24, 32)
        )
        raw = dict(free=free, reserved=reserved, frozen=frozen)
        # A freeze covers reserved funds first (pallet_balances reducible_balance)
        frozen_free = min(free, max(frozen - reserved, 0))
        if available := free - frozen_free:
            yield BalanceItem.from_api(balance_raw=available, coin=self.coin, raw=raw)
        if locked := reserved + frozen_free:
            yield BalanceItem.from_api(
                balance_raw=locked,
                coin=self.coin,
                asset_type=AssetType.LOCKED,
                raw=raw,
            )

    def _rpc(self, *calls: tuple[str, list]) -> list:
        """Results of JSON-RPC calls sent as one batch, one HTTP request."""
        body = [
            dict(jsonrpc='2.0', id=i, method=method, params=params)
            for i, (method, params) in enumerate(calls)
        ]
        response = sorted(self.post(json=body), key=lambda item: item['id'])
        return [item['result'] for item in response]

    def _opt_raise_on_other_error(self, response: Response) -> None:
        data = response.json()
        for item in data if isinstance(data, list) else [data]:
            if error := item.get('error'):
                raise ApiException(error.get('message'))


def _coldkey(address: str) -> bytes:
    if not _is_ss58_address(address):
        raise InvalidAddressException('Invalid address format.')

    raw = base58.b58decode(address)
    if raw[0] != SS58_PREFIX:
        raise InvalidAddressException('Not a Bittensor address.')

    return raw[1:33]


def _storage_key(prefix: str, account: bytes, netuid: Optional[int] = None) -> str:
    # Identity(netuid) for the per-subnet maps, then blake2_128_concat(account)
    subnet = '' if netuid is None else netuid.to_bytes(2, 'little').hex()
    return (
        prefix
        + subnet
        + hashlib.blake2b(account, digest_size=16).hexdigest()
        + account.hex()
    )


def _parse_u64(value: str) -> int:
    data = bytes.fromhex(value[2:])
    if len(data) != 8:
        raise ApiException('Unexpected root basket layout')

    return int.from_bytes(data, 'little')


def _parse_holder_positions(value: Optional[str]) -> list[tuple[int, int]]:
    """(side, netuid) of every open Lending position: Vec<(Side, NetUid)>."""
    if value is None:
        return []

    reader = _ScaleReader(bytes.fromhex(value[2:]))
    positions = [
        (reader.bytes(1)[0], int.from_bytes(reader.bytes(2), 'little'))
        for _ in range(reader.compact())
    ]
    if reader.pos != len(reader.data) or any(
        side not in POSITION_PREFIXES for side, _ in positions
    ):
        raise ApiException('Unexpected HolderPositions layout')

    return positions


def _parse_positions(positions: list[dict]) -> dict[tuple[int, AssetType], int]:
    """Collateral and debt of Lending positions by netuid (0 is TAO)."""
    totals = defaultdict(int)
    for item in positions:
        # Both position types start with three u64 amounts
        reader = _ScaleReader(bytes.fromhex(item['position'][2:]))
        first, second, collateral = (
            int.from_bytes(reader.bytes(8), 'little') for _ in range(3)
        )
        netuid = item['netuid']
        if item['side'] == SHORT:
            # Owes the q alpha it sold. Custody holds the TAO collateral C and
            # the sale proceeds P; a root-backed C stays in the root stake.
            collateral = 0 if item['root_lock'] else collateral
            totals[ROOT_NETUID, AssetType.LENDING] += second + collateral
            totals[netuid, AssetType.LENDING_BORROW] += first
        else:
            # A long owes the lifted TAO L. Its alpha collateral is on no
            # stake, so StakeInfo misses it; the lifted alpha is the pool's.
            totals[netuid, AssetType.LENDING] += collateral
            totals[ROOT_NETUID, AssetType.LENDING_BORROW] += first

    return totals


def _parse_stakes(stake_info: str) -> dict[int, int]:
    """Raw stake per netuid from Vec<StakeInfo>, summed over hotkeys."""
    reader = _ScaleReader(bytes.fromhex(stake_info[2:]))
    stakes = defaultdict(int)
    for _ in range(reader.compact()):
        reader.bytes(64)  # hotkey, coldkey
        netuid, stake = reader.compact(), reader.compact()
        for _ in range(4):  # locked, emission, tao_emission, drain
            reader.compact()
        reader.bytes(1)  # is_registered
        if stake:
            stakes[netuid] += stake

    if reader.pos != len(reader.data):
        raise ApiException('Unexpected StakeInfo layout')

    return stakes
