import base64
from datetime import datetime, timezone

import base58

from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderContext,
    DecoderLayoutError,
    RawAccount,
)
from blockapi.v2.api.solana_defi.rpc import SolanaRpc
from blockapi.v2.base import InvalidAddressException
from blockapi.v2.models import Blockchain, Coin, FetchResult, ParseResult

SPL_MINT_DECIMALS_OFFSET = 44


class SolanaDefiApi(SolanaApi):
    """Solana DeFi positions decoded from raw program accounts.

    Any RPC or decoder error fails the whole fetch, so the caller keeps the
    last known state instead of closing positions on an empty result.
    """

    decoders: list[Decoder]  # set to DECODERS in solana_defi/__init__.py

    def fetch_pools(self, address: str) -> FetchResult:
        _validate_address(address)
        rpc = SolanaRpc(self)
        ctx = self._context(rpc, datetime.now(timezone.utc), shared={})
        extra = {
            d.protocol.protocol_id: _encode(d.fetch(rpc, address, ctx))
            for d in self.decoders
        }
        extra['shared'] = _encode(ctx.shared)
        return FetchResult(
            data={'address': address, 'rpc_calls': rpc.calls},
            extra=extra,
            time=ctx.now,
        )

    def parse_pools(self, fetch_result: FetchResult) -> ParseResult:
        owner = fetch_result.data['address']
        extra = fetch_result.extra
        ctx = self._context(
            SolanaRpc(self), fetch_result.time, shared=_decode(extra['shared'])
        )
        pools = []
        for d in self.decoders:
            pools.extend(d.parse(owner, _decode(extra[d.protocol.protocol_id]), ctx))
        return ParseResult(data=pools)

    def _context(self, rpc: SolanaRpc, now: datetime, shared: dict) -> DecoderContext:
        coins = {}

        def coin(mint: str) -> Coin:
            if mint not in coins:
                coins[mint] = self._mint_coin(rpc, mint)
            return coins[mint]

        return DecoderContext(now=now, shared=shared, coin=coin)

    def _mint_coin(self, rpc: SolanaRpc, mint: str) -> Coin:
        if mint not in self._das_cache:
            self._fetch_das_assets([mint], retry=rpc.retry)
        das = self._das_cache.get(mint) or {}
        decimals = das.get('token_info', {}).get('decimals')
        if decimals is not None:
            return self._resolve_coin(mint, decimals)

        # DAS is Helius-only and may lack decimals; the mint account has them.
        account = rpc.get_account(mint)
        if account is None or len(account.data) <= SPL_MINT_DECIMALS_OFFSET:
            raise DecoderLayoutError(f'mint {mint} not found or not a mint')
        return Coin.from_api(
            blockchain=Blockchain.SOLANA,
            decimals=account.data[SPL_MINT_DECIMALS_OFFSET],
            address=mint,
            standards=['SPL'],
        )


def _validate_address(address: str) -> None:
    try:
        valid = len(base58.b58decode(address)) == 32
    except ValueError:
        valid = False
    if not valid:
        raise InvalidAddressException('Invalid address format.')


def _encode(accounts: dict[str, RawAccount]) -> dict:
    return {
        pk: {
            'owner': a.owner,
            'data': base64.b64encode(a.data).decode(),
            'slot': a.slot,
        }
        for pk, a in accounts.items()
    }


def _decode(accounts: dict) -> dict[str, RawAccount]:
    return {
        pk: RawAccount(
            pubkey=pk,
            owner=a['owner'],
            data=base64.b64decode(a['data']),
            slot=a['slot'],
        )
        for pk, a in accounts.items()
    }
