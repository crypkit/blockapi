import base64
import json
import logging
import zlib
from datetime import datetime, timezone
from decimal import Decimal
from functools import cache
from hashlib import sha256
from typing import Collection, Iterable, Optional

import attr
import base58

from blockapi.v2.api.solana import MintInfo, SolanaApi
from blockapi.v2.api.solana_defi.base import Decoder, DecoderContext, RawAccount
from blockapi.v2.api.solana_defi.pda import find_program_address
from blockapi.v2.api.solana_defi.rpc import SolanaRpc
from blockapi.v2.base import ApiException, InvalidAddressException
from blockapi.v2.models import BalanceItem, Coin, FetchResult, ParseResult, Pool

logger = logging.getLogger(__name__)

# First check of a wallet reads its newest few transactions; later checks
# read every signature since the last check (one RPC page holds 1000), but
# fetch at most UNKNOWN_SCAN_TX_LIMIT of them.
UNKNOWN_FIRST_SCAN_TX_LIMIT = 10
UNKNOWN_SCAN_TX_LIMIT = 100
SIGNATURES_PAGE_LIMIT = 1000
# Programs whose accounts holding a wallet's key are not DeFi positions: the
# runtime, wallet tokens, native stake (SolanaApi reads it), lookup tables,
# token metadata, multisig membership, airdrop claims, bridges, NFTs and
# governance votes.
NOT_POSITIONS = frozenset(
    {
        '11111111111111111111111111111111',
        SolanaApi.TOKEN_PROGRAM_ID,
        SolanaApi.TOKEN_2022_PROGRAM_ID,
        'Stake11111111111111111111111111111111111111',
        'Vote111111111111111111111111111111111111111',
        'AddressLookupTab1e1111111111111111111111111',
        'metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s',
        'SQDS4ep65T869zMMBKyuUq6aD6EgTu8psMjkvj52pCf',
        'SMPLecH534NA9acpos4G6x7uf3LWbCAwZQE9e8ZekMu',
        # airdrop/claim distributors: claim receipts, not positions
        'DiS3nNjFVMieMgmiQFm6wgJL7nevk4NrhXKLbtEH1Z2R',
        'DiSLRwcSFvtwvMWSs7ubBMvYRaYNYupa76ZSuYLe6D7j',
        'MRKGLMizK9XSTaD1d1jbVkdHZbQVCSnPpYiTw9aKQv8',
        'meRjbQXFNf5En86FXT2YPz1dQzLj4Yb3xK8u1MVgqpb',
        'E7HtfkEMhmn9uwL7EFNydcXBWy5WCYN1vFmKKjipEH1x',
        'GenieRGuCtgfDGThwjp2GLreQMFtJoG1fqFE8MF1gAzG',
        'pDisRpxvnFw4osSqDPqMJ62tLsVQGsHL4tMX23ArYrL',
        'ARDPkhymCbfdan375FCgPnBJQvUfHeb7nHVdBfwWSxrp',
        # Wormhole core and NTT bridge records
        'worm2ZoG2kUd4vFXhvjh93UUH596ayRfgQ2MgjNMTth',
        '4T5m5NtRVewiCVzP2mnfeUoMYRqncfkrS21X2dhVCNRT',
        # Metaplex Core NFTs and SPL Governance votes
        'CoREENxT6tW1HoK8ypY1SxRMZTcVPm7R94rH4PZNhX7d',
        'GovaE4iu227srtG2s3tZzB4RmWBzw8sTwrCLZz7kN7rY',
    }
)


class SolanaDefiApi(SolanaApi):
    """Solana DeFi positions decoded from raw program accounts.

    Decoders are isolated: one that raises is logged and reported in
    `ParseResult.incomplete_projects` (fetch-time failures travel in
    `FetchResult.data['incomplete']`), and the others' pools are returned.
    Only when every decoder that ran failed does the call raise, so the caller
    keeps the last known state instead of closing positions on an empty result.

    Parse decodes each protocol once, then reads the mints of all its items in
    one getMultipleAccounts and one getAssetBatch (only the uncached ones).
    """

    decoders: list[Decoder]  # set to DECODERS in solana_defi/__init__.py

    def fetch_pools(
        self, address: str, protocols: Optional[Collection[str]] = None
    ) -> FetchResult:
        """protocols=None runs every decoder. Otherwise only those whose
        protocol_id is in `protocols`, the `always_on` ones and those whose
        receipt tokens the wallet holds (SolanaApi drops them from the wallet)."""
        _validate_address(address)
        rpc = SolanaRpc(self)
        ctx = self._context(rpc, datetime.now(timezone.utc), shared={})
        errors: dict[str, Exception] = {}
        decoders = self._select(rpc, address, ctx, protocols, errors)
        decoders = self._read_pdas(rpc, address, ctx, decoders, errors)

        extra = {}
        for d in decoders:
            pid = d.protocol.protocol_id
            try:
                extra[pid] = _encode(d.fetch(rpc, address, ctx))
            except Exception as e:  # -32602 too: the address was validated above
                errors[pid] = _failed(pid, 'fetch', address, e)

        if errors and not extra:
            raise next(reversed(errors.values()))
        extra['shared'] = _encode(ctx.shared)
        extra['receipts'] = ctx.receipts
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
        """`found_projects`: protocol ids that returned positions."""
        owner = fetch_result.data['address']
        extra = fetch_result.extra
        rpc = SolanaRpc(self)
        ctx = self._context(
            rpc,
            fetch_result.time,
            shared=_decode(extra['shared']),
            receipts=extra.get('receipts') or {},
        )
        incomplete = dict(fetch_result.data.get('incomplete') or {})
        parsed, error = {}, None
        for d in self.decoders:
            pid = d.protocol.protocol_id
            if pid not in extra:
                continue  # not selected, or failed in fetch
            try:
                parsed[pid] = d.parse(owner, _decode(extra[pid]), ctx)
            except Exception as e:
                error = _failed(pid, 'parse', owner, e)
                incomplete[pid] = _error(e)

        mints = [i.raw['mint'] for ps in parsed.values() for p in ps for i in p.items]
        try:  # batch prefetch; `_with_coins` reads and fails per protocol
            ctx.mints(mints, strict=False)
        except Exception as e:
            logger.warning('Solana mint prefetch failed: %s', e)
        self._fetch_das_assets(mints, retry=rpc.retry)
        pools = []
        for pid, ps in parsed.items():
            try:
                pools += [self._with_coins(p, ctx) for p in ps]
            except Exception as e:
                error = _failed(pid, 'coins', owner, e)
                incomplete[pid] = _error(e)

        if error and set(parsed) <= incomplete.keys():  # every decoder failed
            raise error
        return ParseResult(
            data=pools,
            incomplete_projects=sorted(incomplete),
            found_projects=sorted({p.pool_info.project_id for p in pools}),
        )

    def find_unknown_programs(
        self, address: str, until: Optional[str] = None
    ) -> dict[str, dict]:
        """{program: {'name', 'accounts'}} of the live accounts that hold
        `address` in their data and are owned by a program without a decoder,
        among the writable accounts of the wallet's transactions since
        signature `until` (newest UNKNOWN_SCAN_TX_LIMIT successful ones), or
        of its newest UNKNOWN_FIRST_SCAN_TX_LIMIT without `until`. Flags positions opened in a protocol we cannot read yet;
        positions held as tokens or by someone else's key are not seen. The
        name comes from the program's on-chain Anchor IDL (None without one)."""
        _validate_address(address)
        rpc = SolanaRpc(self)
        if until:
            config = {'limit': SIGNATURES_PAGE_LIMIT, 'until': until}
        else:
            config = {'limit': UNKNOWN_FIRST_SCAN_TX_LIMIT}
        signatures = [
            sig['signature']
            for sig in rpc._call('getSignaturesForAddress', [address, config])
            if not sig['err']
        ]
        # shortcut: more new txs than this per sync are skipped (oldest
        # first); raise the limit if busy wallets miss positions
        writable = set()
        for signature in signatures[:UNKNOWN_SCAN_TX_LIMIT]:
            tx = rpc._call(
                'getTransaction',
                [
                    signature,
                    {'encoding': 'jsonParsed', 'maxSupportedTransactionVersion': 1},
                ],
            )
            if tx:  # jsonParsed keys include the lookup-table ones
                keys = tx['transaction']['message']['accountKeys']
                writable.update(k['pubkey'] for k in keys if k['writable'])
        writable.discard(address)

        known = NOT_POSITIONS.union(*(d.programs for d in self.decoders))
        owner_key = base58.b58decode(address)
        found: dict[str, list[str]] = {}
        for pk, account in rpc.get_multiple_accounts(sorted(writable)).items():
            if account and account.owner not in known and owner_key in account.data:
                found.setdefault(account.owner, []).append(pk)
        names = _program_names(rpc, list(found)) if found else {}
        return {
            program: {'name': names.get(program), 'accounts': accounts}
            for program, accounts in found.items()
        }

    def _select(self, rpc, owner, ctx, protocols, errors) -> list[Decoder]:
        """The decoders to run; fills ctx.receipts for the receipt decoders."""
        for d in self.decoders:
            pid = d.protocol.protocol_id
            if not d.receipt_mints:
                continue
            try:  # the wallet reads are memoized per run
                held = SolanaApi.fungible_tokens(ctx.token_accounts(owner))
                infos = ctx.mints((m for _, m, _ in held), strict=False)
                claimed = d.receipt_mints(rpc, infos) if infos else set()
            except Exception as e:
                errors[pid] = _failed(pid, 'receipts', owner, e)
                continue
            if receipts := [h for h in held if h[1] in claimed]:
                ctx.receipts[pid] = receipts

        return [
            d
            for d in self.decoders
            if d.protocol.protocol_id not in errors
            and (
                protocols is None
                or d.protocol.protocol_id in protocols
                or d.always_on
                or d.protocol.protocol_id in ctx.receipts
            )
        ]

    def _read_pdas(
        self,
        rpc: SolanaRpc,
        owner: str,
        ctx: DecoderContext,
        decoders: list[Decoder],
        errors: dict,
    ) -> list[Decoder]:
        """Reads every decoder's PDAs in one call; returns the decoders still ok."""
        pdas = {}
        for d in decoders:
            pid = d.protocol.protocol_id
            try:
                pdas[pid] = d.pdas(owner, ctx)
            except Exception as e:
                errors[pid] = _failed(pid, 'pdas', owner, e)

        keys = [pk for pks in pdas.values() for pk in pks]
        if keys:
            try:
                ctx.pda_accounts.update(rpc.get_multiple_accounts(keys))
            except Exception as e:
                for pid, pks in pdas.items():
                    if pks:
                        errors[pid] = _failed(pid, 'pdas', owner, e)
        return [d for d in decoders if d.protocol.protocol_id not in errors]

    def _context(
        self,
        rpc: SolanaRpc,
        now: datetime,
        shared: dict,
        receipts: Optional[dict] = None,
    ) -> DecoderContext:
        memo: dict[str, Optional[MintInfo]] = {}  # None: not readable
        coins = {}

        def mints(wanted: Iterable[str], strict: bool = True) -> dict[str, MintInfo]:
            wanted = list(dict.fromkeys(wanted))
            if missing := [m for m in wanted if m not in memo]:
                read = self._fetch_mints(missing, now, retry=rpc.retry)
                memo.update((m, read.get(m)) for m in missing)
            if strict and (bad := [m for m in wanted if memo[m] is None]):
                raise ApiException(f'mints not readable: {bad}')
            return {m: memo[m] for m in wanted if memo[m] is not None}

        def coin(mint: str) -> Coin:
            if mint not in coins:
                coins[mint] = self._mint_coin(mint, mints([mint])[mint], rpc)
            return coins[mint]

        return DecoderContext(
            now=now,
            shared=shared,
            coin=coin,
            mints=mints,
            token_accounts=cache(lambda owner: rpc.token_accounts(owner)),
            receipts=receipts if receipts is not None else {},
        )

    def _with_coins(self, pool: Pool, ctx: DecoderContext) -> Pool:
        """The pool with coins set on its make_pool items. Token-2022
        ScaledUiAmount (xStocks) amounts are scaled: prices are per UI token."""
        items = []
        for i in pool.items:
            mint, amount, raw = i.raw['mint'], i.balance_raw, i.raw
            multiplier = ctx.mints([mint])[mint].scaled_ui_multiplier
            if multiplier is not None:
                amount = Decimal(amount) * multiplier
                raw = {**raw, 'scaled_ui_multiplier': str(multiplier)}
            items.append(
                BalanceItem.from_api(
                    balance_raw=amount,
                    coin=ctx.coin(mint),
                    asset_type=i.asset_type,
                    raw=raw,
                    is_wallet=False,
                    protocol=i.protocol,
                    pool_info=i.pool_info,
                )
            )
        return attr.evolve(pool, items=items)

    def _mint_coin(self, mint: str, info: MintInfo, rpc: SolanaRpc) -> Coin:
        if mint not in self._das_cache:
            self._fetch_das_assets([mint], retry=rpc.retry)
        coin = self._resolve_coin(mint, info.decimals)
        # DAS may lack decimals (then 0); the mint account is authoritative.
        if coin.decimals != info.decimals:
            coin = attr.evolve(coin, decimals=info.decimals)
        return coin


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


def _program_names(rpc: SolanaRpc, programs: list[str]) -> dict[str, str]:
    """Names from the programs' Anchor IDL accounts, one batched read; a
    failed read or a program without an IDL gives no name."""
    by_idl = {_anchor_idl_address(p): p for p in programs}
    try:
        accounts = rpc.get_multiple_accounts(list(by_idl))
    except Exception as e:
        logger.warning('Solana IDL read failed: %s', e)
        return {}
    names = {}
    for pk, account in accounts.items():
        try:  # 8 discriminator, 32 authority, u32 length, zlib(json)
            size = int.from_bytes(account.data[40:44], 'little')
            idl = json.loads(zlib.decompress(account.data[44 : 44 + size]))
            names[by_idl[pk]] = idl.get('name') or idl['metadata']['name']
        except Exception:  # no IDL, or not an Anchor IDL account
            continue
    return names


def _anchor_idl_address(program: str) -> str:
    """create_with_seed(find_program_address([], program), 'anchor:idl')."""
    base = base58.b58decode(find_program_address([], program)[0])
    prog = base58.b58decode(program)
    return base58.b58encode(sha256(base + b'anchor:idl' + prog).digest()).decode()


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
