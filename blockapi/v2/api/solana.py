import base64
import json
import logging
import struct
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable, Optional, Union
from urllib.parse import parse_qsl, urlencode, urlparse

import attr
import base58
from cytoolz import reduceby
from requests import Response
from requests.exceptions import RequestException

from blockapi.utils.user_agent import get_random_user_agent
from blockapi.v2.base import (
    ApiException,
    ApiOptions,
    BalanceMixin,
    BlockchainApi,
    CustomizableBlockchainApi,
    InvalidAddressException,
    ISleepProvider,
)
from blockapi.v2.coins import COIN_SOL
from blockapi.v2.models import (
    NFT_STANDARDS,
    AssetType,
    BalanceItem,
    Blockchain,
    Coin,
    CoinInfo,
    FetchResult,
    ParseResult,
)

logger = logging.getLogger(__name__)


@dataclass
class _HeliusRetry:
    used: bool = False


@attr.s(auto_attribs=True, frozen=True, slots=True)
class MintInfo:
    decimals: int
    token_program: str
    mint_authority: Optional[str]
    # Token-2022 ScaledUiAmount multiplier in effect at read time; None = no extension.
    scaled_ui_multiplier: Optional[Decimal] = None


_MINT_SIZE = 82
_ACCOUNT_TYPE_OFFSET = 165  # Token-2022 extensions follow the account type byte
_ACCOUNT_TYPE_MINT = 1
_EXT_SCALED_UI_AMOUNT = 25  # ExtensionType::ScaledUiAmount
_SCALED_UI_AMOUNT_SIZE = 56  # authority, multiplier f64, effective ts i64, new f64


def parse_mint(mint: str, value: Optional[dict], now: datetime) -> MintInfo:
    """MintInfo from a base64 getAccountInfo/getMultipleAccounts value."""
    if value is None:
        raise ApiException(f'mint {mint} not found')
    data = base64.b64decode(value['data'][0])
    program = value['owner']
    if program not in (SolanaApi.TOKEN_PROGRAM_ID, SolanaApi.TOKEN_2022_PROGRAM_ID):
        raise ApiException(f'mint {mint} owned by {program}')
    if len(data) < _MINT_SIZE:
        raise ApiException(f'mint {mint}: data size {len(data)}')
    has_authority = struct.unpack_from('<I', data)[0]
    return MintInfo(
        decimals=data[44],
        token_program=program,
        mint_authority=base58.b58encode(data[4:36]).decode() if has_authority else None,
        scaled_ui_multiplier=_scaled_ui_multiplier(mint, data, now),
    )


def _scaled_ui_multiplier(mint: str, data: bytes, now: datetime) -> Optional[Decimal]:
    if len(data) <= _ACCOUNT_TYPE_OFFSET:
        return None
    if data[_ACCOUNT_TYPE_OFFSET] != _ACCOUNT_TYPE_MINT:
        raise ApiException(f'mint {mint}: account type {data[_ACCOUNT_TYPE_OFFSET]}')
    offset = _ACCOUNT_TYPE_OFFSET + 1
    while offset + 4 <= len(data):
        ext, size = struct.unpack_from('<HH', data, offset)
        offset += 4
        if ext == _EXT_SCALED_UI_AMOUNT:
            if size != _SCALED_UI_AMOUNT_SIZE:
                raise ApiException(f'mint {mint}: ScaledUiAmount size {size}')
            old, effective_at, new = struct.unpack_from('<dqd', data, offset + 32)
            # str() keeps the shortest float repr, the value the RPC shows.
            return Decimal(str(new if now.timestamp() >= effective_at else old))
        offset += size
    return None


class SolanaApi(CustomizableBlockchainApi, BalanceMixin):
    """Solana JSON-RPC client with DAS metadata integration.

    API docs: https://docs.solana.com/apps/jsonrpc-api

    NFT coverage
    ------------
    This API discovers tokens via ``getTokenAccountsByOwner`` (SPL and
    Token-2022 programs).  NFTs that use these programs (e.g. Metaplex
    legacy, pNFT, Token-2022 NFTs) **are** returned when
    ``include_nfts=True``.

    However, **Metaplex Core assets (MplCoreAsset)** are NOT SPL tokens —
    they have no mint or token account.  They won't appear in
    ``getTokenAccountsByOwner`` results, so this API cannot see them.
    They *are* reachable via the DAS RPC method ``getAssetsByOwner``,
    but this API does not use that method (it uses ``getAssetBatch``
    only to enrich metadata for tokens already found on-chain).
    To get full NFT coverage, use a dedicated NFT provider such as
    ``MagicEdenSolanaApi`` alongside this API.

    Caching architecture
    --------------------
    ``_das_cache`` is a **class-level** attribute shared across all instances.
    This is intentional: DAS metadata is global and rarely changes. Sharing it
    avoids redundant RPC calls when multiple ``SolanaApi`` instances coexist
    (e.g. one per user request in a web service).
    """

    # ── Configuration ──────────────────────────────────────────

    coin = COIN_SOL
    api_options = ApiOptions(
        blockchain=Blockchain.SOLANA,
        base_url='https://api.mainnet-beta.solana.com/',
        # Seconds between standard RPC calls: half of the Helius plan's 10/s.
        rate_limit=0.2,
        start_offset=0,
        max_items_per_page=1000,
        page_offset_step=1,
    )

    # API uses post requests
    supported_requests = {}

    TOKEN_PROGRAM_ID = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'
    TOKEN_2022_PROGRAM_ID = 'TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb'
    STAKE_PROGRAM_ID = 'Stake11111111111111111111111111111111111111'
    STAKE_AUTHORITY_OFFSET = 44
    HELIUS_RPC_DOMAIN = 'helius-rpc.com'
    HELIUS_RETRY_DELAY = 1.1
    # Seconds between DAS calls (getAsset*), which Helius limits separately
    # and lower: 2/s on the free plan, 10/s on Developer.
    DAS_RATE_LIMIT = 1.0
    HELIUS_PROGRAM_ACCOUNTS_PAGE_SIZE = 5000
    DAS_BATCH_SIZE = 1000
    _JSONRPC_INVALID_PARAMS = -32602

    MULTIPLE_ACCOUNTS_BATCH_SIZE = 100
    TOKEN_ACCOUNTS_TTL_SECONDS = 60

    # Class-level cache: shared across instances to avoid redundant DAS RPCs.
    _das_cache: dict[str, dict] = {}
    # Mints without a ScaledUiAmount extension (its multiplier changes over time).
    # The mint authority is cached too: stable for the program-owned receipt mints
    # the DeFi decoders match on.
    # shortcut: unbounded like _das_cache (spam mints accumulate per process);
    # bound it if chaingate memory grows.
    _mint_cache: dict[str, MintInfo] = {}
    # (RPC url, address) -> (monotonic time, both getTokenAccountsByOwner
    # responses), so SolanaDefiApi reuses the wallet read of the same sync: the
    # chaingate pipelines call the two apis separately, with the address only.
    _token_accounts_cache: dict[tuple[str, str], tuple[float, tuple[dict, dict]]] = {}

    # ── Initialization ─────────────────────────────────────────

    def __init__(
        self,
        base_url: Optional[str] = None,
        include_nfts: bool = False,
        sleep_provider: ISleepProvider = None,
        receipt_decoders: Optional[list] = None,
    ):
        super().__init__(base_url, sleep_provider=sleep_provider)
        self._auth_headers = self._move_helius_key_to_header()
        self.include_nfts = include_nfts
        self._request_id = 0
        # solana_defi decoders whose receipt tokens (LP, kTokens, vault shares)
        # the wallet drops, as they report them as positions. Pass them only
        # where their pools are fetched too; None keeps every token.
        self.receipt_decoders = receipt_decoders or []

    # ── Balance API ────────────────────────────────────────────

    def fetch_balances(self, address: str) -> FetchResult:
        """Fetch native SOL, token accounts, DAS metadata, and staking data."""
        retry = _HeliusRetry()
        sol_response = self._request('getBalance', [address], retry=retry)

        raw_token_balances, raw_token2022_balances = self._get_token_accounts(
            address, retry=retry, fresh=True
        )

        mint_addresses = self._collect_mint_addresses(
            raw_token_balances, raw_token2022_balances
        )
        self._fetch_das_assets(mint_addresses, retry=retry)
        receipt_mints = self._receipt_mints(
            raw_token_balances, raw_token2022_balances, retry=retry
        )

        raw_staked_sol = self._fetch_staked_sol(address, retry=retry)

        return FetchResult(
            data=sol_response,
            extra=dict(
                raw_token_balances=raw_token_balances,
                raw_token2022_balances=raw_token2022_balances,
                raw_staked_sol=raw_staked_sol,
                receipt_mints=receipt_mints,
            ),
        )

    def parse_balances(self, fetch_result: FetchResult) -> ParseResult:
        """Parse fetched data into a list of BalanceItems."""
        raw_staked_sol = fetch_result.extra['raw_staked_sol']

        balances = []

        if sol_balance := self._parse_sol_balance(fetch_result.data):
            balances.append(sol_balance)

        if staked_sol_balance := self._parse_staked_balance(raw_staked_sol):
            balances.append(staked_sol_balance)
            balances.append(
                self._parse_rent_reserve(staked_sol_balance, raw_staked_sol)
            )

        all_raw_tokens = (
            fetch_result.extra['raw_token_balances']['result']['value']
            + fetch_result.extra['raw_token2022_balances']['result']['value']
        )
        receipt_mints = set(fetch_result.extra.get('receipt_mints') or ())
        token_balances = [
            b
            for raw in all_raw_tokens
            if self._extract_token_info(raw).get('mint') not in receipt_mints
            and (b := self._parse_token_balance(raw)) is not None
        ]

        if token_balances:
            balances.extend(self.merge_balances_with_same_coin(token_balances))

        return ParseResult(data=balances)

    def get_coin(self, fetch_params: tuple[str, int]) -> Coin:
        """Fetch and build a Coin for a given contract address and decimals."""
        contract, decimals = fetch_params
        self._fetch_das_assets([contract], retry=_HeliusRetry())
        return self._resolve_coin(contract, decimals)

    @staticmethod
    def merge_balances_with_same_coin(
        token_balances: list[BalanceItem],
    ) -> list[BalanceItem]:
        """Merge token balances that share the same coin address."""
        return list(
            reduceby(
                key=lambda b: b.coin.address if b.coin else b.coin_contract.contract,
                binop=lambda v1, v2: v1 + v2,
                seq=token_balances,
            ).values()
        )

    # ── Token processing ───────────────────────────────────────

    def _get_token_accounts(
        self, address: str, retry: Optional[_HeliusRetry] = None, fresh=False
    ) -> tuple[dict, dict]:
        """Both programs' jsonParsed token accounts, reused for up to 60 s."""
        cache = SolanaApi._token_accounts_cache
        now = time.monotonic()
        key = (self.base_url, address)
        cached = cache.get(key)
        if not fresh and cached and now - cached[0] < self.TOKEN_ACCOUNTS_TTL_SECONDS:
            return cached[1]

        responses = tuple(
            self._request(
                'getTokenAccountsByOwner',
                [address, {'programId': program}, {'encoding': 'jsonParsed'}],
                retry=retry,
            )
            for program in (self.TOKEN_PROGRAM_ID, self.TOKEN_2022_PROGRAM_ID)
        )
        for old, (stored_at, _) in list(cache.items()):
            if now - stored_at >= self.TOKEN_ACCOUNTS_TTL_SECONDS:
                cache.pop(old, None)
        cache[key] = (now, responses)
        return responses

    def _fetch_mints(
        self,
        mints: Iterable[str],
        now: datetime,
        retry: Optional[_HeliusRetry] = None,
    ) -> dict[str, MintInfo]:
        """MintInfo per mint: one getMultipleAccounts per 100 mints not cached.
        Mints that cannot be parsed are logged and left out."""
        mints = list(dict.fromkeys(mints))
        out = {m: self._mint_cache[m] for m in mints if m in self._mint_cache}
        missing = [m for m in mints if m not in out]
        for i in range(0, len(missing), self.MULTIPLE_ACCOUNTS_BATCH_SIZE):
            chunk = missing[i : i + self.MULTIPLE_ACCOUNTS_BATCH_SIZE]
            response = self._request(
                'getMultipleAccounts', [chunk, {'encoding': 'base64'}], retry=retry
            )
            for mint, value in zip(chunk, response['result']['value']):
                try:
                    out[mint] = info = parse_mint(mint, value, now)
                except ApiException as e:
                    logger.warning('Solana mint %s not readable: %s', mint, e)
                    continue
                if info.scaled_ui_multiplier is None:
                    self._mint_cache[mint] = info
        return out

    def _receipt_mints(
        self, *token_responses: dict, retry: Optional[_HeliusRetry] = None
    ) -> list[str]:
        """Wallet mints a `receipt_decoders` decoder converts into positions."""
        if not self.receipt_decoders:
            return []
        held = self.fungible_tokens(
            a for r in token_responses for a in r.get('result', {}).get('value', [])
        )
        if not held:
            return []
        # solana_defi imports this module, so its rpc wrapper is imported here.
        from blockapi.v2.api.solana_defi.rpc import SolanaRpc

        now = datetime.now(timezone.utc)
        infos = self._fetch_mints((m for _, m, _ in held), now, retry=retry)
        rpc = SolanaRpc(self)
        # A failing catalog read fails the wallet fetch: keeping the receipts
        # would double count them if the pools' own read then succeeds.
        return sorted(
            set().union(
                *(
                    d.receipt_mints(rpc, infos)
                    for d in self.receipt_decoders
                    if d.receipt_mints
                )
            )
        )

    @classmethod
    def fungible_tokens(
        cls, token_accounts: Iterable[dict]
    ) -> list[tuple[str, str, int]]:
        """(token account, mint, raw amount) of the non-zero tokens with decimals >
        0: the only ones a DeFi decoder may claim as receipts."""
        # shortcut: receipt tokens are fungible, so NFTs (decimals 0) are not read;
        # revisit if a protocol issues 0-decimal receipts.
        held = []
        for account in token_accounts:
            info = cls._extract_token_info(account)
            amount = info.get('tokenAmount', {})
            if (
                info.get('mint')
                and int(amount.get('amount', 0)) > 0
                and int(amount.get('decimals', 0)) > 0
            ):
                held.append((account['pubkey'], info['mint'], int(amount['amount'])))
        return held

    def _collect_mint_addresses(self, *token_responses: dict) -> list[str]:
        """Collect mint addresses from token account responses."""
        mints = []
        for response in token_responses:
            for account in response.get('result', {}).get('value', []):
                info = self._extract_token_info(account)
                amount = int(info.get('tokenAmount', {}).get('amount', 0))
                mint = info.get('mint')
                if amount > 0 and mint:
                    mints.append(mint)
        return mints

    def _resolve_coin(self, mint: str, decimals: int) -> Coin:
        """Resolve a Coin for a mint address, trying DAS cache first."""
        if das_asset := self._das_cache.get(mint):
            if coin := self._build_coin_from_das_asset(das_asset):
                return coin

        return Coin.from_api(
            blockchain=Blockchain.SOLANA,
            decimals=decimals,
            address=mint,
            standards=['SPL'],
        )

    def _parse_token_balance(self, raw: dict) -> Optional[BalanceItem]:
        """Parse a single token account into a BalanceItem."""
        info = self._extract_token_info(raw)
        token_amount = info.get('tokenAmount', {})
        balance_raw = int(token_amount.get('amount', 0))
        if balance_raw == 0:
            return None

        mint = info.get('mint')
        decimals = int(token_amount.get('decimals', 0))
        # The RPC applies Token-2022 ScaledUiAmount (xStocks) and InterestBearing
        # multipliers in uiAmountString; the raw amount does not.
        if ui_amount := token_amount.get('uiAmountString'):
            if (scaled := Decimal(ui_amount).scaleb(decimals)) != balance_raw:
                balance_raw = scaled
        coin = self._resolve_coin(mint, decimals)

        if coin.is_nft and not self.include_nfts:
            return None

        asset_type = AssetType.NFT if coin.is_nft else AssetType.AVAILABLE

        return BalanceItem.from_api(
            balance_raw=balance_raw,
            coin=coin,
            asset_type=asset_type,
            raw=raw,
        )

    @staticmethod
    def _extract_token_info(account: dict) -> dict:
        """Extract parsed token info from an account response."""
        return (
            account.get('account', {}).get('data', {}).get('parsed', {}).get('info', {})
        )

    # ── DAS integration ────────────────────────────────────────

    def _fetch_das_assets(
        self, mint_addresses: list[str], retry: Optional[_HeliusRetry] = None
    ) -> None:
        """Batch-fetch token metadata via DAS and populate cache."""
        uncached = list(
            dict.fromkeys(m for m in mint_addresses if m not in self._das_cache)
        )
        if not uncached:
            return

        for i in range(0, len(uncached), self.DAS_BATCH_SIZE):
            chunk = uncached[i : i + self.DAS_BATCH_SIZE]
            try:
                response = self._request(
                    'getAssetBatch',
                    {'ids': chunk, 'options': {'showFungible': True}},
                    retry=retry,
                )
            except (ApiException, RequestException) as e:
                logger.warning('DAS getAssetBatch failed: %s', e)
                continue

            results = response.get('result', [])
            for asset in results:
                if asset is None:
                    continue
                if mint := asset.get('id'):
                    self._das_cache[mint] = asset

            returned = {asset['id'] for asset in results if asset and asset.get('id')}
            for mint in chunk:
                if mint not in self._das_cache:
                    self._das_cache[mint] = {}

    def _build_coin_from_das_asset(self, asset: dict) -> Optional[Coin]:
        """Build a Coin from a DAS asset response."""
        content = asset.get('content', {})
        metadata = content.get('metadata', {})
        token_info = asset.get('token_info', {})
        links = content.get('links', {})

        symbol = metadata.get('symbol') or token_info.get('symbol')

        standards = ['SPL']
        if interface := asset.get('interface'):
            standards.append(interface)

        # Detect NFTs with non-standard DAS interface (e.g. "Custom"):
        # decimals=0 + supply=1 is the universal Solana NFT signature.
        if interface not in NFT_STANDARDS:
            supply = token_info.get('supply')
            decimals = token_info.get('decimals')
            if decimals == 0 and supply == 1:
                standards.append('V1_NFT')

        return Coin.from_api(
            symbol=symbol,
            name=metadata.get('name'),
            decimals=token_info.get('decimals', 0),
            blockchain=Blockchain.SOLANA,
            address=asset.get('id'),
            standards=standards,
            info=CoinInfo.from_api(
                logo_url=links.get('image'),
                tags=metadata.get('attributes'),
            ),
        )

    # ── Staking ────────────────────────────────────────────────

    def _fetch_staked_sol(
        self, address: str, retry: Optional[_HeliusRetry] = None
    ) -> dict:
        """Fetch staked SOL accounts for a given address."""
        config = {
            'filters': [
                {
                    'memcmp': {
                        'offset': self.STAKE_AUTHORITY_OFFSET,
                        'bytes': address,
                        'encoding': 'base58',
                    }
                }
            ],
            'encoding': 'jsonParsed',
            'commitment': 'finalized',
        }

        if not self._is_helius_rpc():
            return self._request(
                method='getProgramAccounts',
                params=[self.STAKE_PROGRAM_ID, config],
            )

        config['limit'] = self.HELIUS_PROGRAM_ACCOUNTS_PAGE_SIZE
        accounts = []
        seen_pagination_keys = set()

        while True:
            response = self._request(
                method='getProgramAccountsV2',
                params=[self.STAKE_PROGRAM_ID, config],
                retry=retry,
            )
            page = response['result']
            accounts.extend(page['accounts'])

            pagination_key = page.get('paginationKey')
            if pagination_key is None:
                response['result'] = accounts
                return response
            if pagination_key in seen_pagination_keys:
                raise ApiException('Solana RPC returned a repeated pagination key')

            seen_pagination_keys.add(pagination_key)
            config = {**config, 'paginationKey': pagination_key}

    # ── Balance parsing ────────────────────────────────────────

    def _parse_sol_balance(self, response: dict) -> Optional[BalanceItem]:
        """Parse native SOL balance from an RPC response."""
        lamports = response.get('result', {}).get('value', 0)
        if int(lamports) == 0:
            return None

        return BalanceItem.from_api(
            balance_raw=lamports,
            coin=self.coin,
            last_updated=None,
            raw=response,
        )

    def _parse_staked_balance(self, response: dict) -> Optional[BalanceItem]:
        """Parse total staked SOL balance from stake accounts."""
        if not response.get('result'):
            return None

        balance_raw = sum(
            int(
                (r['account']['data']['parsed']['info'].get('stake') or {})
                .get('delegation', {})
                .get('stake', 0)
            )
            for r in response['result']
        )

        return BalanceItem.from_api(
            balance_raw=balance_raw,
            coin=self.coin,
            asset_type=AssetType.STAKED,
            raw=response['result'],
        )

    def _parse_rent_reserve(
        self, staked_sol: BalanceItem, raw_staked_sol: dict
    ) -> BalanceItem:
        """Parse rent reserve from a program accounts response.

        Uses result[].account.lamports already returned by _fetch_staked_sol,
        avoiding a separate getMultipleAccounts call.
        """
        accounts = raw_staked_sol.get('result', [])
        total_raw = sum(r['account']['lamports'] for r in accounts)
        available_raw = total_raw - int(staked_sol.balance_raw)
        return BalanceItem.from_api(
            balance_raw=available_raw,
            coin=self.coin,
            asset_type=AssetType.LOCKED,
            raw=raw_staked_sol,
        )

    # ── Infrastructure ─────────────────────────────────────────

    def _request(
        self,
        method: str,
        params: Union[list, dict],
        retry: Optional[_HeliusRetry] = None,
    ) -> dict:
        """Send a JSON-RPC request to the Solana RPC endpoint."""
        self._request_id += 1
        body = json.dumps(
            {
                'jsonrpc': '2.0',
                'id': self._request_id,
                'method': method,
                'params': params,
            }
        )
        headers = {'Content-Type': 'application/json', **self._auth_headers}
        # One fetch makes many RPC calls, so the caller's per-fetch pacing is not
        # enough. The sleep provider shares the URL's slot with that pacing, so
        # chaingate replicas stay under the limit together.
        # shortcut: without a sleep provider calls are not paced; add a local
        # limiter if another caller hits 429s.
        if self.sleep_provider:
            if method.startswith('getAsset'):
                self.sleep_provider.sleep(f'{self.base_url}#das', self.DAS_RATE_LIMIT)
            else:
                self.sleep_provider.sleep(self.base_url, self.api_options.rate_limit)
        if not self._is_helius_rpc():
            return self.post(body=body, headers=headers)

        response = self._session.post(self.base_url, data=body, headers=headers)
        if (
            response.status_code == 429
            and retry is not None
            and not retry.used
            and response.headers.get('Retry-After', '0').strip() in ('0', '1')
        ):
            retry.used = True
            response.close()
            logger.warning(
                f'Helius {method} rate limited; retrying in {self.HELIUS_RETRY_DELAY}s'
            )
            time.sleep(self.HELIUS_RETRY_DELAY)
            response = self._session.post(self.base_url, data=body, headers=headers)
        return self._check_and_get_from_response(response)

    def _move_helius_key_to_header(self) -> dict:
        # Helius takes the key in a header too, so the URL in errors, logs and
        # sleep-provider keys carries no secret.
        if not self._is_helius_rpc():
            return {}
        url = urlparse(self.base_url)
        params = parse_qsl(url.query)
        keys = [v for k, v in params if k == 'api-key']
        if not keys:
            return {}
        query = urlencode([(k, v) for k, v in params if k != 'api-key'])
        self.base_url = url._replace(query=query).geturl()
        return {'X-Api-Key': keys[0]}

    def _is_helius_rpc(self) -> bool:
        hostname = urlparse(self.base_url).hostname or ''
        return hostname == self.HELIUS_RPC_DOMAIN or hostname.endswith(
            f'.{self.HELIUS_RPC_DOMAIN}'
        )

    def _opt_raise_on_other_error(self, response: Response) -> None:
        """Raise ApiException or InvalidAddressException on RPC errors."""
        json_response = response.json()
        if 'error' not in json_response:
            return

        error = json_response['error']
        message = error.get('message', '')

        if (
            error.get('code') == self._JSONRPC_INVALID_PARAMS
            or 'Invalid param' in message
        ):
            raise InvalidAddressException('Invalid address format.')
        else:
            raise ApiException(message)


class SolscanApi(BlockchainApi):
    coin = COIN_SOL
    api_options = ApiOptions(
        blockchain=Blockchain.SOLANA,
        base_url='https://api.solscan.io/',
        rate_limit=1,
        start_offset=0,
        max_items_per_page=1000,
        page_offset_step=1,
    )

    supported_requests = {'get_stake_balances': 'account/stake?address={address}'}

    def get_staked_balance(self, address: str) -> Optional[BalanceItem]:
        response = self.get(
            'get_stake_balances',
            headers={'User-Agent': get_random_user_agent()},
            address=address,
        )
        if not response['data']:
            return

        balance_raw = sum(int(i['amount']) for i in response['data'].values())

        return BalanceItem.from_api(
            balance_raw=balance_raw,
            coin=self.coin,
            asset_type=AssetType.STAKED,
            last_updated=None,
            raw=response['data'],
        )
