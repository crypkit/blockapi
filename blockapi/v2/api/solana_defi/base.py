from abc import ABC, abstractmethod
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Callable, Iterable, Optional, Union

import attr

from blockapi.v2.api.solana import MintInfo
from blockapi.v2.base import ApiException
from blockapi.v2.models import AssetType, BalanceItem, Coin, Pool, PoolInfo, Protocol

if TYPE_CHECKING:
    from blockapi.v2.api.solana_defi.rpc import SolanaRpc


class DecoderLayoutError(ApiException):
    """On-chain data no longer matches the decoder; fail instead of returning []."""


@attr.s(auto_attribs=True, frozen=True, slots=True)
class RawAccount:
    pubkey: str
    owner: str
    data: bytes
    slot: int


@attr.s(auto_attribs=True, frozen=True, slots=True)
class DecoderContext:
    now: datetime
    # Accounts shared by positions (reserves, pools, vaults), fetched once per run.
    shared: dict[str, RawAccount]
    coin: Callable[[str], Coin]
    # mints -> {mint: MintInfo}, batched and cached; parse is served from the
    # fetch-time read.
    mints: Callable[[Iterable[str]], dict[str, MintInfo]]
    # owner -> jsonParsed token accounts of both token programs, shared with
    # SolanaApi.fetch_balances of the same sync (60 s cache).
    token_accounts: Callable[[str], list[dict]]
    # Every decoder's `pdas()` read in one getMultipleAccounts: pk -> account|None.
    pda_accounts: dict[str, Optional[RawAccount]] = attr.Factory(dict)


class Decoder(ABC):
    protocol: Protocol
    program_ids: tuple[str, ...]

    def pdas(self, owner: str, ctx: DecoderContext) -> list[str]:
        """Accounts derivable from the owner; read for all decoders in one call."""
        return []

    def claims_mint(self, mint: str, info: MintInfo) -> bool:
        """True if wallet tokens of this mint are receipts this decoder converts;
        SolanaApi then drops them from the wallet balances."""
        return False

    @abstractmethod
    def fetch(
        self, rpc: 'SolanaRpc', owner: str, ctx: DecoderContext
    ) -> dict[str, RawAccount]: ...

    @abstractmethod
    def parse(
        self, owner: str, accounts: dict[str, RawAccount], ctx: DecoderContext
    ) -> list[Pool]: ...


def expect(account: RawAccount, disc: bytes, size: Optional[int]) -> None:
    """Check the discriminator and, unless size is None, the exact data size."""
    if not account.data.startswith(disc):
        raise DecoderLayoutError(
            f'{account.pubkey}: discriminator {account.data[:len(disc)].hex()}'
            f' != {disc.hex()}'
        )
    if size is not None and len(account.data) != size:
        raise DecoderLayoutError(
            f'{account.pubkey}: data size {len(account.data)} != {size}'
        )


def item(
    mint: str,
    raw_amount: Union[int, Decimal],
    asset_type: AssetType,
    ctx: DecoderContext,
) -> BalanceItem:
    raw = {'mint': mint, 'amount': str(raw_amount)}
    # Token-2022 ScaledUiAmount (xStocks): prices are per UI token.
    multiplier = ctx.mints([mint])[mint].scaled_ui_multiplier
    if multiplier is not None:
        raw['scaled_ui_multiplier'] = str(multiplier)
        raw_amount = Decimal(raw_amount) * multiplier
    return BalanceItem.from_api(
        balance_raw=raw_amount,
        coin=ctx.coin(mint),
        asset_type=asset_type,
        raw=raw,
        is_wallet=False,
    )


def make_pool(
    protocol: Protocol,
    position_pk: str,
    name: Optional[str],
    items: list[BalanceItem],
    **pool_kwargs,
) -> Pool:
    pool_info = PoolInfo.from_api(
        pool_id=position_pk, project_id=protocol.protocol_id, name=name
    )
    return Pool.from_api(
        pool_info=pool_info,
        protocol=protocol,
        items=[attr.evolve(i, protocol=protocol, pool_info=pool_info) for i in items],
        **pool_kwargs,
    )
