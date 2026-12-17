from abc import ABC, abstractmethod
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Callable, Mapping, Optional, Union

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


# (token account, mint, raw amount) of a wallet token
Held = tuple[str, str, int]


@attr.s(auto_attribs=True, frozen=True, slots=True)
class DecoderContext:
    now: datetime
    # Accounts shared by positions (reserves, pools, vaults), fetched once per run.
    shared: dict[str, RawAccount]
    coin: Callable[[str], Coin]
    # (mints, strict=True) -> {mint: MintInfo}, batched and memoized per run;
    # strict raises for an unreadable mint, otherwise it is left out.
    mints: Callable[..., dict[str, MintInfo]]
    # owner -> jsonParsed token accounts of both token programs, read once per run
    # (shared with SolanaApi.fetch_balances of the same sync, 60 s cache).
    token_accounts: Callable[[str], list[dict]]
    # Every decoder's `pdas()` read in one getMultipleAccounts: pk -> account|None.
    pda_accounts: dict[str, Optional[RawAccount]] = attr.Factory(dict)
    # protocol id -> the wallet receipts it converts (see Decoder.receipt_mints).
    receipts: dict[str, list[Held]] = attr.Factory(dict)


class Decoder(ABC):
    protocol: Protocol
    # Programs owning this protocol's accounts; see find_unknown_programs.
    programs: tuple[str, ...]
    # Cheap for wallets without positions (no gPA): runs on every gated fetch.
    always_on: bool = False
    # (rpc, {mint: MintInfo} of the wallet's fungible tokens) -> the mints whose
    # tokens are receipts this decoder converts (LP, kTokens, vault shares).
    # SolanaApi(receipt_decoders=...) drops those from the wallet, and the
    # decoder finds them in `self.receipts(ctx)`. None: no receipts.
    receipt_mints: Optional[Callable[['SolanaRpc', dict[str, MintInfo]], set]] = None

    def pdas(self, owner: str, ctx: DecoderContext) -> list[str]:
        """Accounts derivable from the owner; read for all decoders in one call."""
        return []

    def receipts(self, ctx: DecoderContext) -> list[Held]:
        return ctx.receipts.get(self.protocol.protocol_id, [])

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


def make_pool(
    protocol: Protocol,
    position_pk: str,
    name: Optional[str],
    amounts: Mapping[tuple[str, AssetType], Union[int, Decimal]],
    raw: Optional[dict] = None,
    tokens: Optional[list[str]] = None,
    **pool_kwargs,
) -> list[Pool]:
    """One pool of the positive amounts ((mint, asset type) -> raw amount), or []
    if there are none. Items carry raw {'mint', 'amount', **raw}; SolanaDefiApi
    sets their coins after parsing, reading all mints in one batch."""
    pool_info = PoolInfo.from_api(
        pool_id=position_pk,
        project_id=protocol.protocol_id,
        name=name,
        tokens=tokens,
    )
    items = [
        BalanceItem(
            balance=Decimal(0),  # set with the coin
            balance_raw=amount,
            raw={'mint': mint, 'amount': str(amount), **(raw or {})},
            asset_type=asset_type,
            protocol=protocol,
            is_wallet=False,
            pool_info=pool_info,
        )
        for (mint, asset_type), amount in amounts.items()
        if amount > 0
    ]
    if not items:
        return []
    return [
        Pool.from_api(
            pool_info=pool_info, protocol=protocol, items=items, **pool_kwargs
        )
    ]
