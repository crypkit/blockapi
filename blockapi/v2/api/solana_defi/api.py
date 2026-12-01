import base64
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable, Optional

import attr
import base58

from blockapi.v2.api.solana import MintInfo, SolanaApi
from blockapi.v2.api.solana_defi.base import Decoder, DecoderContext, RawAccount
from blockapi.v2.api.solana_defi.rpc import SolanaRpc
from blockapi.v2.base import InvalidAddressException
from blockapi.v2.models import Blockchain, Coin, FetchResult, ParseResult

logger = logging.getLogger(__name__)


class SolanaDefiApi(SolanaApi):
    """Solana DeFi positions decoded from raw program accounts.

    Decoders are isolated: one that raises is logged and reported in
    `ParseResult.incomplete_projects` (fetch-time failures travel in
    `FetchResult.data['incomplete']`), and the others' pools are returned.
    Only when every decoder failed does the call raise, so the caller keeps
    the last known state instead of closing positions on an empty result.

    Fetch also runs a dry parse to learn the mints, then reads them in one
    getMultipleAccounts and one getAssetBatch, so parse makes no RPC calls.
    """

    decoders: list[Decoder]  # set to DECODERS in solana_defi/__init__.py

    def fetch_pools(self, address: str) -> FetchResult:
        _validate_address(address)
        rpc = SolanaRpc(self)
        ctx = self._context(rpc, datetime.now(timezone.utc), shared={})
        errors: dict[str, Exception] = {}
        decoders = self._read_pdas(rpc, address, ctx, errors)

        extra = {}
        dry_ctx, coin_mints, item_mints = _dry_context(ctx)
        for d in decoders:
            pid = d.protocol.protocol_id
            try:
                accounts = d.fetch(rpc, address, ctx)
            except InvalidAddressException:
                raise
            except Exception as e:
                errors[pid] = _failed(pid, 'fetch', address, e)
                continue
            extra[pid] = _encode(accounts)
            try:
                d.parse(address, accounts, dry_ctx)
            except Exception:
                pass  # the real parse raises it again and reports it

        if self.decoders and len(errors) == len(self.decoders):
            raise next(reversed(errors.values()))
        try:
            ctx.mints(item_mints)
            self._fetch_das_assets(coin_mints, retry=rpc.retry)
        except Exception as e:  # parse re-reads what is missing
            logger.warning('solana_defi mint prefetch failed for %s: %s', address, e)

        extra['shared'] = _encode(ctx.shared)
        extra['mints'] = {m: _encode_mint(i) for m, i in ctx.mints.memo.items()}
        return FetchResult(
            data={
                'address': address,
                'rpc_calls': rpc.calls,
                'incomplete': {pid: _error(e) for pid, e in errors.items()},
            },
            extra=extra,
            time=ctx.now,
        )

    def parse_pools(self, fetch_result: FetchResult) -> ParseResult:
        owner = fetch_result.data['address']
        extra = fetch_result.extra
        ctx = self._context(
            SolanaRpc(self),
            fetch_result.time,
            shared=_decode(extra['shared']),
            mints={m: _decode_mint(i) for m, i in extra.get('mints', {}).items()},
        )
        incomplete = dict(fetch_result.data.get('incomplete') or {})
        error = None
        pools = []
        for d in self.decoders:
            pid = d.protocol.protocol_id
            if pid not in extra:
                incomplete.setdefault(pid, 'not fetched')
                continue
            try:
                pools.extend(d.parse(owner, _decode(extra[pid]), ctx))
            except Exception as e:
                error = _failed(pid, 'parse', owner, e)
                incomplete[pid] = _error(e)

        if self.decoders and len(incomplete) == len(self.decoders) and error:
            raise error
        return ParseResult(data=pools, incomplete_projects=sorted(incomplete))

    def _read_pdas(
        self, rpc: SolanaRpc, owner: str, ctx: DecoderContext, errors: dict
    ) -> list[Decoder]:
        """Reads every decoder's PDAs in one call; returns the decoders still ok."""
        pdas = {}
        for d in self.decoders:
            pid = d.protocol.protocol_id
            try:
                pdas[pid] = d.pdas(owner, ctx)
            except Exception as e:
                errors[pid] = _failed(pid, 'pdas', owner, e)

        keys = [pk for pks in pdas.values() for pk in pks]
        if keys:
            try:
                ctx.pda_accounts.update(rpc.get_multiple_accounts(keys))
            except InvalidAddressException:
                raise
            except Exception as e:
                for pid, pks in pdas.items():
                    if pks:
                        errors[pid] = _failed(pid, 'pdas', owner, e)
        return [d for d in self.decoders if d.protocol.protocol_id not in errors]

    def _context(
        self,
        rpc: SolanaRpc,
        now: datetime,
        shared: dict,
        mints: Optional[dict[str, MintInfo]] = None,
    ) -> DecoderContext:
        coins = {}

        def coin(mint: str) -> Coin:
            if mint not in coins:
                coins[mint] = self._mint_coin(mint, get_mints([mint])[mint], rpc)
            return coins[mint]

        def get_mints(wanted: Iterable[str]) -> dict[str, MintInfo]:
            wanted = list(dict.fromkeys(wanted))
            memo = get_mints.memo
            if missing := [m for m in wanted if m not in memo]:
                memo.update(self._fetch_mints(missing, now, retry=rpc.retry))
            return {m: memo[m] for m in wanted}

        get_mints.memo = dict(mints or {})  # this run's reads, saved for parse
        return DecoderContext(
            now=now,
            shared=shared,
            coin=coin,
            mints=get_mints,
            token_accounts=lambda owner: rpc.token_accounts(owner),
        )

    def _mint_coin(self, mint: str, info: MintInfo, rpc: SolanaRpc) -> Coin:
        if mint not in self._das_cache:
            self._fetch_das_assets([mint], retry=rpc.retry)
        coin = self._resolve_coin(mint, info.decimals)
        # DAS may lack decimals (then 0); the mint account is authoritative.
        if coin.decimals != info.decimals:
            coin = attr.evolve(coin, decimals=info.decimals)
        return coin


def _dry_context(ctx: DecoderContext):
    """A context that records the mints a parse asks for, with placeholder values
    for those not read yet; returns (ctx, coin mints, all mints)."""
    coin_mints, all_mints = {}, {}
    placeholder = MintInfo(
        decimals=0, token_program=SolanaApi.TOKEN_PROGRAM_ID, mint_authority=None
    )

    def coin(mint: str) -> Coin:
        coin_mints[mint] = all_mints[mint] = None
        return Coin.from_api(blockchain=Blockchain.SOLANA, decimals=0, address=mint)

    def mints(wanted: Iterable[str]) -> dict[str, MintInfo]:
        known = ctx.mints.memo
        out = {}
        for m in wanted:
            all_mints[m] = None
            out[m] = known.get(m, placeholder)
        return out

    return attr.evolve(ctx, coin=coin, mints=mints), coin_mints, all_mints


def _failed(pid: str, stage: str, owner: str, error: Exception) -> Exception:
    logger.error(
        'solana_defi %s %s failed for %s: %s',
        pid,
        stage,
        owner,
        _error(error),
        exc_info=error,
    )
    return error


def _error(error: Exception) -> str:
    return f'{type(error).__name__}: {error}'


def _encode_mint(info: MintInfo) -> list:
    m = info.scaled_ui_multiplier
    return [
        info.decimals,
        info.token_program,
        info.mint_authority,
        None if m is None else str(m),
    ]


def _decode_mint(value: list) -> MintInfo:
    decimals, program, authority, multiplier = value
    return MintInfo(
        decimals=decimals,
        token_program=program,
        mint_authority=authority,
        scaled_ui_multiplier=None if multiplier is None else Decimal(multiplier),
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
