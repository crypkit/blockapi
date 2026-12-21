import json
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Dict, List, Literal, Optional, Union

import attr
from pydantic import BaseModel, Field

from blockapi.utils.datetime import parse_dt
from blockapi.utils.num import raw_to_decimals, to_decimal, to_int

UNKNOWN = 'unknown'

NFT_STANDARDS = frozenset(
    {
        'NFT',
        'V1_NFT',
        'V2_NFT',
        'ProgrammableNFT',
        'MplCoreAsset',
        'MplCoreCollection',
    }
)


class Blockchain(str, Enum):
    ABSTRACT = 'abstract'
    ACALA = 'acala'
    AELF = 'aelf'
    AI_LAYER = 'ai-layer'
    AKASH = 'akash'
    ALEPHIUM = 'alephium'
    ALEPH_ZERO = 'aleph-zero'
    ALGORAND = 'algorand'
    ALIEN_X = 'alienx'
    ANCIENT8 = 'ancient8'
    APE = 'ape'
    APECHAIN = 'apechain'
    APTOS = 'aptos'
    ARBITRUM = 'arbitrum'
    ARBITRUM_NOVA = 'arbitrum-nova'
    ARBITRUM_ONE = 'arbitrum-one'
    ARCHWAY = 'archway'
    ARDOR = 'ardor'
    AREON = 'areon'
    ASTAR = 'astar'
    ASTAR_ZKEVM = 'astar-zk-evm'
    AURA = 'aura'
    AURA_NETWORK = 'aura-network'
    AURORA = 'aurora'
    AVALANCHE = 'avalanche'
    AVAX_C = 'avax-c'
    AXIE = 'axie'
    B2 = 'b2'
    BAHAMUT = 'bahamut'
    BASE = 'base'
    BEAM = 'beam'
    BERACHAIN = 'berachain'
    BEVM = 'bevm'
    BIFROST = 'bifrost'
    BINANCECOIN = 'binancecoin'
    BINANCE_SMART_CHAIN = 'binance-smart-chain'
    BITCANNA = 'bitcanna'
    BITCICHAIN = 'bitcichain'
    BITCOIN = 'bitcoin'
    BITCOIN_CASH = 'bitcoin-cash'
    BITGERT = 'bitgert'
    BITKUB_CHAIN = 'bitkub-chain'
    BITROCK = 'bitrock'
    BITSHARES = 'bitshares'
    BIT_LAYER = 'bit-layer'
    BIT_TORRENT = 'bit-torrent'
    BLAST = 'blast'
    BLOCKNET = 'blocknet'
    BNB_BEACON_CHAIN = 'bnb-beacon-chain'
    BOB = 'bob'
    BOBA = 'boba'
    BOS = 'bos'
    BOUNCE_BIT = 'bounce-bit'
    CALLISTO = 'callisto'
    CANTO = 'canto'
    CARDANO = 'cardano'
    CASPER = 'casper'
    CELER_NETWORK = 'celer-network'
    CELESTIA = 'celestia'
    CELO = 'celo'
    CHIA = 'chia'
    CHIHUAHUA = 'chihuahua'
    CHILIZ = 'chiliz'
    CLOVER = 'clover'
    CLV_PARACHAIN = 'clv-parachain'
    CMP = 'cmp'
    COINEX_SMART_CHAIN = 'coinex-smart-chain'
    COLOSSUSXT = 'colossusxt'
    COMBO = 'combo'
    COMDEX = 'comdex'
    CONFLUX = 'conflux'
    COREUM = 'coreum'
    CORE_CHAIN = 'core-chain'
    COSMOS = 'cosmos'
    COUNTERPARTY = 'counterparty'
    CRESCENT = 'crescent'
    CRONOS = 'cronos'
    CRONOS_ZKEVM = 'cronos-zkevm'
    CRYPTO_ORG = 'crypto-org'
    CUBE = 'cube'
    CYBER = 'cyber'
    DARWINIA_CRAB_NETWORK = 'darwinia-crab-network'
    DASH = 'dash'
    DBK = 'dbk'
    DEFI = 'defi'
    DEFICHAIN_EVM = 'defichain-evm'
    DEFIVERSE = 'defiverse'
    DEFI_KINGDOMS = 'defi-kingdoms'
    DEGEN = 'degen'
    DERIVE = 'derive'
    DEX_ALOT = 'dexalot'
    DFK_CHAIN = 'dfk-chain'
    DITHEREUM = 'dithereum'
    DOGECHAIN = 'dogechain'
    DRC_20 = 'drc-20'
    DXCHAIN = 'dxchain'
    DYDX = 'dydx'
    DYMENSION = 'dymension'
    ECHELON = 'echelon'
    ELASTOS = 'elastos'
    ELA_DID_SIDECHAIN = 'ela-did-sidechain'
    ELROND = 'elrond'
    ELYSIUM = 'elysium'
    EMERALD_PARATIME = 'emerald-paratime'
    EMPIRE = 'empire'
    ENDURANCE = 'endurance'
    ENERGI = 'energi'
    ENQ_ENECUUM = 'enq-enecuum'
    EOS = 'eos'
    ERGO = 'ergo'
    ETHEREUM = 'ethereum'
    ETHEREUMPOW = 'ethereumpow'
    ETHEREUM_CLASSIC = 'ethereum-classic'
    ETHERLINK = 'etherlink'
    EVERSCALE = 'everscale'
    EVMOS = 'evmos'
    EXOSAMA = 'exosama'
    EXPANSE_NETWORK = 'expanse-network'
    FACTOM = 'factom'
    FANTOM = 'fantom'
    FILECOIN = 'filecoin'
    FINDORA = 'findora'
    FLARE = 'flare'
    FLOW = 'flow'
    FON_CHAIN = 'fon-chain'
    FRAXTAL = 'fraxtal'
    FUNCTION_X = 'function-x'
    FUSE = 'fuse'
    FUSION_NETWORK = 'fusion-network'
    GALA = 'gala'
    GATEVM = 'gatevm'
    GENESIS_L1 = 'genesis-l1'
    GENESYS = 'genesys'
    GNOSIS = 'gnosis'
    GOCHAIN = 'gochain'
    GODWOKEN = 'godwoken'
    GRAPHLINQ_CHAIN = 'graphlinq-chain'
    GRAVITY = 'gravity'
    GRAVITY_ALPHA = 'gravity-alpha'
    GRAVITY_BRIDGE = 'gravity-bridge'
    HAQQ_NETWORK = 'haqq-network'
    HARMONY = 'harmony'
    HECO = 'heco'
    HEDERA_HASHGRAPH = 'hedera-hashgraph'
    HOO_SMART_CHAIN = 'hoo-smart-chain'
    HORIZEN_EON = 'horizen-eon'
    HUBBLE = 'hubble'
    HUMANODE = 'humanode'
    HUOBI_TOKEN = 'huobi-token'
    HYDRA = 'hydra'
    HYPEREVM = 'hyperevm'
    HYPERLIQUID = 'hyperliquid'
    HYPRA_NETWORK = 'hypra-network'
    ICON = 'icon'
    IMMUTABLE = 'immutable'
    INEVM = 'inevm'
    INJECTIVE = 'injective'
    INTERNET_COMPUTER = 'internet-computer'
    IOTA_EVM = 'iota-evm'
    IOTEX = 'iotex'
    IRIS = 'iris'
    JUNO = 'juno'
    KADENA = 'kadena'
    KARAK = 'karak'
    KARDIACHAIN = 'kardiachain'
    KARURA = 'karura'
    KASPLEX = 'kasplex'
    KAVA = 'kava'
    KCC = 'kcc'
    KI_CHAIN = 'ki-chain'
    KLAYTN_CYPRESS = 'klaytn-cypress'
    KLAY_TOKEN = 'klay-token'
    KOMODO = 'komodo'
    KROMA = 'kroma'
    KUCOIN = 'kucoin'
    KUJIRA = 'kujira'
    KUSAMA = 'kusama'
    LAIKACHAIN = 'laikachain'
    LENS = 'lens'
    LIGHTLINK = 'lightlink'
    LINEA = 'linea'
    LISK = 'lisk'
    LITECOIN = 'litecoin'
    LOOT = 'loot'
    LUKSO = 'lukso'
    MAINNETZ = 'mainnetz'
    MANTA_PACIFIC = 'manta-pacific'
    MANTLE = 'mantle'
    MAP_PROTOCOL = 'map-protocol'
    MASSA = 'massa'
    MEGAETH = 'megaeth'
    MELD = 'meld'
    MERLIN_CHAIN = 'merlin-chain'
    METAL_L2 = 'metal-l2'
    METAVERSE_ETP = 'metaverse-etp'
    METER = 'meter'
    METIS_ANDROMEDA = 'metis-andromeda'
    MIGALOO = 'migaloo'
    MILKOMEDA_C1 = 'milkomeda-c1'
    MILKOMEDA_CARDANO = 'milkomeda-cardano'
    MINT = 'mint'
    MIXIN_NETWORK = 'mixin-network'
    MODE = 'mode'
    MOLTEN = 'molten'
    MOONBEAM = 'moonbeam'
    MOONRIVER = 'moonriver'
    MORPH = 'morph'
    NEAR_PROTOCOL = 'near-protocol'
    NEM = 'nem'
    NEO = 'neo'
    NEON_EVM = 'neon-evm'
    NEUTRON = 'neutron'
    NOBLE = 'noble'
    NULS = 'nuls'
    NXT = 'nxt'
    OASIS_CHAIN = 'oasis-chain'
    OASIS_EMERALD = 'oasis-emerald'
    OASIS_SAPPHIRE = 'oasis-sapphire'
    OASYS = 'oasys'
    OCTA_SPACE = 'octa-space'
    OKEX_CHAIN = 'okex-chain'
    OKT = 'okt'
    OMAX = 'omax'
    OMNI = 'omni'
    OMNIFLIX = 'omniflix'
    ONCHAIN = 'onchain'
    ONTOLOGY = 'ontology'
    ONUS_CHAIN = 'onus-chain'
    OPENLEDGER = 'openledger'
    OPEN_NETWORK = 'open-network'
    OPTIMISM = 'optimism'
    OPTIMISTIC_BNB = 'optimistic-bnb'
    OPTIMISTIC_ETHEREUM = 'optimistic-ethereum'
    ORAI = 'orai'
    ORDERLY = 'orderly'
    ORDINALS = 'ordinals'
    ORENIUM = 'orenium'
    OSMOSIS = 'osmosis'
    PALM = 'palm'
    PEGO = 'pego'
    PERSISTENCE = 'persistence'
    PICASSO = 'picasso'
    PLAT_ON = 'plat-on'
    PLASMA = 'plasma'
    POLIS_CHAIN = 'polis-chain'
    POLKADOT = 'polkadot'
    POLYGON = 'polygon'
    POLYGON_ZK_EVM = 'polygon-zkevm'
    PROOF_OF_MEMES = 'proof-of-memes'
    PROOF_OF_PLAY_APEX = 'proof-of-play-apex'
    PULSE = 'pulse'
    QL1 = 'ql1'
    QTUM = 'qtum'
    QUICKSILVER = 'quicksilver'
    Q_MAINNET = 'q-mainnet'
    RADIX = 'radix'
    RAILS = 'rails'
    RARI = 'rari'
    REAL = 'real'
    REGEN = 'regen'
    REI_NETWORK = 'rei-network'
    REYA = 'reya'
    ROLLUX = 'rollux'
    RONIN = 'ronin'
    ROOTSTOCK = 'rootstock'
    RSK = 'rsk'
    RSS3_VSL = 'rss3-vsl'
    SAAKURU = 'saakuru'
    SAGA = 'saga'
    SAITA = 'saita'
    SANKO = 'sanko'
    SATOSHI_VM_ALPHA = 'satoshi-vm-alpha'
    SCROLL = 'scroll'
    SECRET = 'secret'
    SEED_COIN_NETWORK = 'seed-coin-network'
    SEI = 'sei'
    SEI_NETWORK = 'sei-network'
    SEI_V2 = 'sei-v2'
    SENTINEL = 'sentinel'
    SGE = 'sge'
    SHAPE = 'shape'
    SHIBARIUM = 'shibarium'
    SHIBA_CHAIN = 'shiba-chain'
    SHIDEN_NETWORK = 'shiden-network'
    SHIMMER_EVM = 'shimmer_evm'
    SIFCHAIN = 'sifchain'
    SKALE = 'skale'
    SMART_BITCOIN_CASH = 'smart-bitcoin-cash'
    SOLANA = 'solana'
    SONGBIRD = 'songbird'
    SONGBIRD_CANARY = 'songbird-canary'
    SONIC = 'sonic'
    SORA = 'sora'
    STACKS = 'stacks'
    STARKNET = 'starknet'
    STELLAR = 'stellar'
    STEP_NETWORK = 'step-network'
    STORY = 'story'
    STRATIS = 'stratis'
    SUI = 'sui'
    SUPER_LUMIO = 'super-lumio'
    SUPER_ZERO = 'super-zero'
    SWELL = 'swell'
    SX_NETWORK = 'sx-network'
    SYSCOIN = 'syscoin'
    TAIKO = 'taiko'
    TBWG_CHAIN = 'tbwg-chain'
    TDVV_SIDECHAIN = 'tdvv-sidechain'
    TELOS = 'telos'
    TENET = 'tenet'
    TERRA = 'terra'
    TERRA_2 = 'terra-2'
    TEZOS = 'tezos'
    THAI_CHAIN = 'thai-chain'
    THAI_CHAIN_2_THAI_FI = 'thai-chain-2-thai-fi'
    THETA = 'theta'
    THOR = 'thor'
    THUNDERCORE = 'thundercore'
    TOMBCHAIN = 'tombchain'
    TOMOCHAIN = 'tomochain'
    TRON = 'tron'
    TRUSTLESS_COMPUTER = 'trustless-computer'
    UBIQ = 'ubiq'
    ULTRON = 'ultron'
    UNICHAIN = 'unichain'
    VALOBIT = 'valobit'
    VALORBIT = 'valorbit'
    VECHAIN = 'vechain'
    VELAS = 'velas'
    VENOM = 'venom'
    VITE = 'vite'
    WANCHAIN = 'wanchain'
    WAVES = 'waves'
    WAX = 'wax'
    WEMIX_NETWORK = 'wemix-network'
    WORLD_CHAIN = 'world-chain'
    WYZTH = 'wyzth'
    XAI = 'xai'
    XDAI = 'xdai'
    XDC_NETWORK = 'xdc-network'
    XPLA = 'xpla'
    XRP = 'xrp'
    X_LAYER = 'x-layer'
    YOCOIN = 'yocoin'
    ZEDXION = 'zedxion'
    ZERO = 'zero'
    ZCASH = 'zcash'
    ZETA_CHAIN = 'zetachain'
    ZILLIQA = 'zilliqa'
    ZIRCUIT = 'zircuit'
    ZKFAIR = 'zkfair'
    ZKLINK_NOVA = 'zklink-nova'
    ZKSYNC_ERA = 'zksync-era'
    ZORA = 'zora'


class AssetType(str, Enum):
    AVAILABLE = 'available'
    CLAIMABLE = 'claimable'
    COLLATERAL = 'collateral'
    COMMON = 'common'
    DEBT = 'debt'
    DEPOSITED = 'deposited'
    FARMING = 'farming'
    ILLIQUID = 'illiquid'
    INVESTMENT = 'investment'
    LENDING = 'lending'
    LENDING_BORROW = 'lending_borrow'
    LENDING_REWARDS = 'lending_reward'
    LIQUIDATION_REWARDS = 'liquidation_rewards'
    LIQUIDITY_POOL = 'liquidity_pool'
    LIQUIDITY_POOL_PRINCIPAL = 'liquidity_pool_principal'
    LOCKED = 'locked'
    NFT = 'nft'
    PENDING_TRANSACTION = 'pending_transaction'
    PREDICTION = 'prediction'
    PRICED_VESTING = 'priced_vesting'
    REWARDS = 'rewards'
    STAKED = 'staked'
    VESTING = 'vesting'
    YIELD = 'yield'

    # DEPRECATED
    ASSET = 'asset'


class OperationType(str, Enum):
    UNKNOWN = 'unknown'
    INFLATION = 'inflation'
    TRANSACTION = 'transaction'
    COLLECT_TX_FEE = 'collect-tx-fee'


class OperationDirection(str, Enum):
    OUTGOING = 'outgoing'
    INCOMING = 'incoming'


class TransactionStatus(str, Enum):
    CONFIRMED = 'confirmed'
    PENDING = 'pending'


class CoingeckoId(str, Enum):
    ASTAR = 'astar'
    AURORA = 'aurora-near'
    AVALANCHE = 'avalanche-2'
    BINANCE = 'binancecoin'
    BITCOIN = 'bitcoin'
    BIT_TORRENT = 'bittorrent'
    BOBA = 'boba-network'
    CANTO = 'canto'
    CELO = 'celo'
    CELESTIA = 'celestia'
    COSMOS = 'cosmos'
    CRONOS = 'crypto-com-chain'
    DAI = 'dai'
    DYDX = 'dydx'
    DOGECOIN = 'dogecoin'
    ETHEREUM = 'ethereum'
    EVMOS = 'evmos'
    FANTOM = 'fantom'
    FUSE = 'fuse-network-token'
    HARMONY = 'harmony'
    HUOBI = 'huobi-token'
    HYPERLIQUID = 'hyperliquid'
    IOTEX = 'iotex'
    KLAY = 'klaytn'
    KUCOIN = 'kucoin-shares'
    KUSAMA = 'kusama'
    LITECOIN = 'litecoin'
    LUNA = 'terra-luna'
    MATIC = 'matic-network'
    METIS = 'metis-token'
    MOONBEAM = 'moonbeam'
    MOONBEAM_MOONRIVER = 'moonriver'
    OKT = 'oec-token'
    OPTIMISM = 'optimism'
    OSMOSIS = 'osmosis'
    PERPETUAL = 'perpetual-protocol'
    POLKADOT = 'polkadot'
    POLYMARKET_USD = 'polymarket-usd'
    PRIME = 'echelon-prime'
    RONIN = 'ronin'
    RSK = 'rootstock'
    SHIDEN = 'shiden'
    SOLANA = 'solana'
    SONGBIRD = 'songbird'
    SUI = 'sui'
    TELOS = 'telos'
    USDC = 'usd-coin'
    WANCHAIN = 'wanchain'
    WETH = 'weth'
    XDAI = 'xdai'
    ZCASH = 'zcash'


class NftOfferDirection(str, Enum):
    OFFER = 'offer'
    LISTING = 'listing'


class OfferItemType(str, Enum):
    NATIVE = 'native'
    ERC20 = 'erc-20'
    ERC721 = 'erc-721'
    ERC1155 = 'erc-1155'
    ERC721_WITH_CRITERIA = 'erc-721-limited'
    ERC1155_WITH_CRITERIA = 'erc-1155-limited'


class BtcNftType(str, Enum):
    """Type of NFT of BTC chain"""

    BRC20 = "brc20"
    DOMAIN = "domain"
    COLLECTION = "collection"
    ARC20 = "arc20"
    RUNES = "runes"


@attr.s(auto_attribs=True, slots=True)
class ApiOptions:
    blockchain: Blockchain
    base_url: Optional[str]
    rate_limit: float = 0.0
    testnet: bool = False

    start_offset: Optional[int] = attr.ib(default=None)
    max_items_per_page: Optional[int] = attr.ib(default=None)
    page_offset_step: Optional[int] = attr.ib(default=None)


@attr.s(auto_attribs=True, slots=True, frozen=True)
class CoinInfo:
    tags: List[str] = attr.ib(default=None)
    total_supply: Optional[Decimal] = attr.ib(default=None)
    logo_url: Optional[str] = attr.ib(default=None)
    coingecko_id: Optional[CoingeckoId] = attr.ib(default=None)
    website: Optional[str] = attr.ib(default=None)

    @classmethod
    def from_api(
        cls,
        tags: Optional[List[str]] = None,
        total_supply: Optional[Union[int, float, str]] = None,
        logo_url: Optional[str] = None,
        coingecko_id: Optional[str] = None,
        website: Optional[str] = None,
    ) -> 'CoinInfo':
        return cls(
            tags=tags,
            total_supply=(
                to_decimal(total_supply) if total_supply is not None else None
            ),
            logo_url=logo_url,
            coingecko_id=coingecko_id,
            website=website,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class CoinContract:
    blockchain: Blockchain
    contract: str
    decimals: int

    @classmethod
    def from_api(cls, *, blockchain: Blockchain, contract: str, decimals: int):
        return cls(blockchain=blockchain, contract=contract, decimals=decimals)


@attr.s(auto_attribs=True, slots=True, frozen=True)
class Coin:
    symbol: str
    name: str
    decimals: int
    blockchain: Union[Blockchain, str]
    address: Optional[str] = attr.ib(default=None)
    standards: Optional[List[str]] = attr.ib(default=None)
    protocol_id: Optional[str] = attr.ib(default=None)
    info: Optional[CoinInfo] = attr.ib(default=None)

    @property
    def is_nft(self) -> bool:
        if not self.standards:
            return False
        return bool(set(self.standards) & NFT_STANDARDS)

    @classmethod
    def from_api(
        cls,
        blockchain: Union[Blockchain, str],
        decimals: Union[int, str],
        symbol: Optional[str] = None,
        name: Optional[str] = None,
        address: Optional[str] = None,
        standards: Optional[List[str]] = None,
        protocol_id: Optional[str] = None,
        info: Optional[CoinInfo] = None,
    ) -> 'Coin':
        return cls(
            symbol=symbol if symbol else UNKNOWN,
            name=name if name else UNKNOWN,
            decimals=to_int(decimals) if decimals else 0,
            blockchain=blockchain,
            address=address,
            standards=standards,
            protocol_id=protocol_id,
            info=info,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class CoingeckoMapping:
    symbol: str
    coingecko_id: CoingeckoId
    contracts: set[str]


@attr.s(auto_attribs=True, slots=True, frozen=True)
class Protocol:
    protocol_id: str
    chain: Union[Blockchain, str]
    name: str
    user_deposit: Decimal
    site_url: Optional[str] = attr.ib(default=None)
    logo_url: Optional[str] = attr.ib(default=None)
    has_supported_portfolio: bool = attr.ib(default=False)

    @classmethod
    def from_api(
        cls,
        *,
        protocol_id: str,
        chain: Union[Blockchain, str],
        name: str,
        user_deposit: Union[str, float, int],
        site_url: Optional[str] = None,
        logo_url: Optional[str] = None,
        has_supported_portfolio: Optional[bool] = False,
    ) -> 'Protocol':
        return cls(
            protocol_id=protocol_id,
            chain=chain,
            name=name,
            user_deposit=to_decimal(user_deposit),
            site_url=site_url,
            logo_url=logo_url,
            has_supported_portfolio=has_supported_portfolio,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class PoolInfo:
    pool_id: str
    project_id: str
    name: Optional[str] = attr.ib(default=None)
    adapter_id: Optional[str] = attr.ib(default=None)
    controller: Optional[str] = attr.ib(default=None)
    position_index: Optional[str] = attr.ib(default=None)
    tokens: Optional[list[str]] = attr.ib(default=None)

    @classmethod
    def from_api(
        cls,
        *,
        pool_id: str,
        project_id: str,
        name: Optional[str] = None,
        adapter_id: Optional[str] = None,
        controller: Optional[str] = None,
        position_index: Optional[str] = None,
        tokens: Optional[list[str]] = None,
    ) -> 'PoolInfo':
        return cls(
            pool_id=pool_id,
            project_id=project_id,
            name=name,
            adapter_id=adapter_id,
            controller=controller,
            position_index=position_index,
            tokens=tokens,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class BalanceItem:
    balance: Decimal
    balance_raw: Decimal
    raw: Dict
    coin: Optional[Coin] = attr.ib(default=None)
    coin_contract: Optional[CoinContract] = attr.ib(default=None)
    asset_type: AssetType = AssetType.AVAILABLE
    last_updated: Optional[datetime] = attr.ib(default=None)
    protocol: Optional[Protocol] = attr.ib(default=None)
    is_wallet: bool = True
    pool_info: Optional[PoolInfo] = attr.ib(default=None)

    @classmethod
    def from_api(
        cls,
        *,
        balance_raw: Union[int, float, str, Decimal] = None,
        coin: Optional[Coin] = None,
        coin_contract: Optional[CoinContract] = None,
        asset_type: AssetType = AssetType.AVAILABLE,
        raw: Union[Dict, List[Dict]],
        last_updated: Optional[Union[int, str]] = None,
        protocol: Optional[Protocol] = None,
        is_wallet: bool = True,
        pool_info: Optional[PoolInfo] = None,
        balance: Optional[Decimal] = None,
    ) -> 'BalanceItem':
        if coin is None and coin_contract is None:
            raise ValueError('Either coin or coin_contract must be set')

        raw_balance = to_decimal(balance_raw) if balance_raw else None
        balance = (
            balance
            if balance
            else raw_to_decimals(
                balance_raw, coin.decimals if coin else coin_contract.decimals
            )
        )
        return cls(
            balance_raw=raw_balance,
            balance=balance,
            coin=coin,
            coin_contract=coin_contract,
            asset_type=asset_type,
            raw=raw,
            last_updated=(parse_dt(last_updated) if last_updated is not None else None),
            protocol=protocol,
            is_wallet=is_wallet,
            pool_info=pool_info,
        )

    def __add__(self, other: 'BalanceItem') -> 'BalanceItem':
        """
        Warning: Adding items of different coins leads to wrong results.
        """
        return BalanceItem(
            balance_raw=self.balance_raw + other.balance_raw,
            balance=self.balance + other.balance,
            coin=self.coin,
            coin_contract=self.coin_contract,
            asset_type=self.asset_type,
            raw=self._add_raw(other),
            last_updated=self.last_updated,
            protocol=self.protocol,
            is_wallet=self.is_wallet,
        )

    def _add_raw(self, other):
        """
        Used to skip wrapping of "merged" into "merged" key over and over again.
        """
        if self.raw.get("merged") and isinstance(self.raw.get("merged"), list):
            return {"merged": self.raw.get("merged") + [other.raw]}
        else:
            return {"merged": [self.raw, other.raw]}


@attr.s(auto_attribs=True, slots=True, frozen=True)
class NftToken:
    ident: str
    collection: str
    collection_name: Optional[str]
    contract: str
    standard: str
    name: str
    description: Optional[str]
    amount: Optional[int]
    image_url: str
    metadata_url: Optional[str]
    metadata: Optional[dict]
    updated_time: Optional[datetime]
    is_disabled: bool
    is_nsfw: bool
    asset_type: AssetType
    blockchain: Blockchain
    market_url: str

    @classmethod
    def from_api(
        cls,
        *,
        ident: str,
        collection: str,
        contract: str,
        standard: Literal['erc721', 'erc1155', 'ordinals', 'rune'],
        name: str,
        description: Optional[str],
        amount: int,
        image_url: str,
        metadata_url: Optional[str],
        updated_time: Optional[Union[str, datetime]],
        is_disabled: bool,
        is_nsfw: bool,
        blockchain: Blockchain,
        asset_type: AssetType = AssetType.AVAILABLE,
        collection_name: Optional[str] = None,
        market_url: Optional[str] = None,
    ) -> 'NftToken':
        return cls(
            ident=ident,
            collection=collection,
            contract=contract,
            standard=standard,
            name=name,
            description=description,
            amount=int(amount) if amount else 1,
            image_url=image_url,
            metadata_url=metadata_url,
            metadata=None,
            updated_time=(
                parse_dt(updated_time)
                if updated_time and updated_time.strip()
                else None
            ),
            is_disabled=is_disabled,
            is_nsfw=is_nsfw,
            blockchain=blockchain,
            asset_type=asset_type,
            collection_name=collection_name,
            market_url=market_url,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class NftOffer:
    offer_key: str
    direction: NftOfferDirection
    collection: str
    contract: str
    blockchain: Blockchain
    offerer: str
    start_time: datetime
    end_time: Optional[datetime]

    offer_coin: Optional[Coin]
    offer_contract: Optional[str]
    offer_ident: Optional[str]
    offer_amount: Decimal

    pay_coin: Optional[Coin]
    pay_contract: Optional[str]
    pay_ident: Optional[str]
    pay_amount: Decimal

    @classmethod
    def from_api(
        cls,
        *,
        offer_key: str,
        direction: NftOfferDirection,
        collection: str,
        contract: str,
        blockchain: Blockchain,
        offerer: str,
        start_time: Optional[str],
        end_time: Optional[str],
        offer_coin: Optional[Coin],
        offer_contract: Optional[str],
        offer_ident: Optional[str],
        offer_amount: str,
        pay_coin: Optional[Coin],
        pay_contract: Optional[str],
        pay_ident: Optional[str],
        pay_amount: str,
    ) -> 'NftOffer':
        return cls(
            offer_key=offer_key,
            direction=direction,
            collection=collection,
            contract=contract,
            blockchain=blockchain,
            offerer=offerer,
            start_time=(
                parse_dt(start_time) if start_time else datetime.now(timezone.utc)
            ),
            end_time=parse_dt(end_time) if end_time else None,
            offer_coin=offer_coin,
            offer_contract=offer_contract.lower() if offer_contract else None,
            offer_ident=offer_ident,
            offer_amount=(
                raw_to_decimals(offer_amount, offer_coin.decimals)
                if offer_coin
                else to_decimal(offer_amount)
            ),
            pay_coin=pay_coin,
            pay_contract=pay_contract.lower() if pay_contract else None,
            pay_ident=pay_ident,
            pay_amount=(
                raw_to_decimals(pay_amount, pay_coin.decimals)
                if pay_coin
                else to_decimal(pay_amount)
            ),
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class NftCollectionIntervalStats:
    volume: Decimal
    volume_diff: Decimal
    volume_percent_change: Decimal
    sales_count: int
    sales_diff: int
    average_price: Decimal

    @classmethod
    def from_api(
        cls,
        *,
        volume: str,
        volume_diff: str,
        volume_percent_change: str,
        sales_count: str,
        sales_diff: str,
        average_price: str,
    ) -> 'NftCollectionIntervalStats':
        return cls(
            volume=Decimal(volume) if volume else Decimal('0'),
            volume_diff=Decimal(volume_diff) if volume_diff else Decimal('0'),
            volume_percent_change=(
                Decimal(volume_percent_change)
                if volume_percent_change
                else Decimal('0')
            ),
            sales_count=int(sales_count) if sales_count else 0,
            sales_diff=int(Decimal(sales_diff)) if sales_diff else 0,
            average_price=Decimal(average_price) if average_price else Decimal('0'),
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class NftCollectionTotalStats:
    volume: Decimal
    sales_count: int
    owners_count: int
    market_cap: Decimal
    floor_price: Decimal
    coin: Coin
    average_price: Decimal

    @classmethod
    def from_api(
        cls,
        *,
        volume: str,
        sales_count: str,
        owners_count: str,
        market_cap: str,
        floor_price: str,
        average_price: str,
        coin: Coin,
    ) -> 'NftCollectionTotalStats':
        return cls(
            volume=Decimal(volume) if volume else Decimal('0'),
            sales_count=int(sales_count) if sales_count else 0,
            owners_count=int(owners_count) if owners_count else 0,
            market_cap=Decimal(market_cap) if market_cap else Decimal('0'),
            floor_price=Decimal(floor_price) if floor_price else Decimal('0'),
            average_price=Decimal(average_price) if average_price else Decimal('0'),
            coin=coin,
        )

    @classmethod
    def from_api_convert_decimals(
        cls,
        *,
        volume: str,
        sales_count: str,
        owners_count: str,
        market_cap: str,
        floor_price: str,
        average_price: str,
        coin: Coin,
    ) -> 'NftCollectionTotalStats':
        return cls(
            volume=raw_to_decimals(volume, coin.decimals) if volume else Decimal('0'),
            sales_count=int(sales_count) if sales_count else 0,
            owners_count=int(owners_count) if owners_count else 0,
            market_cap=(
                raw_to_decimals(market_cap, coin.decimals)
                if market_cap
                else Decimal('0')
            ),
            floor_price=(
                raw_to_decimals(floor_price, coin.decimals)
                if floor_price
                else Decimal('0')
            ),
            average_price=(
                raw_to_decimals(average_price, coin.decimals)
                if average_price
                else Decimal('0')
            ),
            coin=coin,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class ContractInfo:
    blockchain: Blockchain
    address: str

    @classmethod
    def from_api(cls, *, blockchain: Blockchain, address: str):
        return cls(blockchain=blockchain, address=address)


@attr.s(auto_attribs=True, slots=True, frozen=True)
class NftPrice:
    coin: Coin
    amount: Decimal

    @classmethod
    def from_api(cls, *, coin: Coin, amount_raw: Union[int, str]):
        return cls(
            coin=coin,
            amount=raw_to_decimals(amount_raw, coin.decimals),
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class NftVolumes:
    coin: Coin
    volume: Decimal
    market_cap: Decimal
    volume_1d: Decimal
    volume_7d: Decimal
    volume_30d: Decimal

    @classmethod
    def from_api(
        cls,
        *,
        coin: Coin,
        market_cap_raw: Union[int, str] = 0,
        volume_raw: Union[int, str] = 0,
        volume_1d_raw: Union[int, str] = 0,
        volume_7d_raw: Union[int, str] = 0,
        volume_30d_raw: Union[int, str] = 0,
    ):
        return cls(
            coin=coin,
            market_cap=raw_to_decimals(market_cap_raw, coin.decimals),
            volume=raw_to_decimals(volume_raw, coin.decimals),
            volume_1d=raw_to_decimals(volume_1d_raw, coin.decimals),
            volume_7d=raw_to_decimals(volume_7d_raw, coin.decimals),
            volume_30d=raw_to_decimals(volume_30d_raw, coin.decimals),
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class NftCollection:
    ident: str
    name: str
    contracts: list[ContractInfo]
    image: Optional[str]
    is_disabled: bool
    is_nsfw: bool
    blockchain: Blockchain
    floor_prices: dict[str, NftPrice]
    best_offers: dict[str, NftPrice]
    volumes: NftVolumes
    total_stats: NftCollectionTotalStats
    day_stats: NftCollectionIntervalStats
    week_stats: NftCollectionIntervalStats
    month_stats: NftCollectionIntervalStats

    @classmethod
    def from_api(
        cls,
        *,
        ident: str,
        name: str,
        contracts: list[ContractInfo],
        image: Optional[str],
        is_disabled: bool,
        is_nsfw: bool,
        blockchain: Blockchain,
        total_stats: Optional[NftCollectionTotalStats] = None,
        day_stats: Optional[NftCollectionIntervalStats] = None,
        week_stats: Optional[NftCollectionIntervalStats] = None,
        month_stats: Optional[NftCollectionIntervalStats] = None,
        floor_prices: Optional[dict[str, NftPrice]] = None,
        best_offers: Optional[dict[str, NftPrice]] = None,
        volumes: Optional[NftVolumes] = None,
    ) -> 'NftCollection':
        return cls(
            ident=ident,
            name=name,
            contracts=contracts,
            image=image,
            is_disabled=is_disabled,
            is_nsfw=is_nsfw,
            blockchain=blockchain,
            total_stats=total_stats,
            day_stats=day_stats,
            week_stats=week_stats,
            month_stats=month_stats,
            floor_prices=floor_prices,
            best_offers=best_offers,
            volumes=volumes,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class OperationItem:
    amount: Decimal
    amount_raw: Decimal
    coin: Coin
    from_address: str
    to_address: str
    hash: str
    type: OperationType
    direction: OperationDirection
    confirmed: Optional[datetime]
    raw: dict

    @classmethod
    def from_api(
        cls,
        *,
        amount_raw: Union[int, float, str],
        coin: Coin,
        from_address: str,
        to_address: str,
        hash: str,
        type: OperationType,
        direction: OperationDirection,
        raw: dict,
        confirmed: Optional[Union[int, str]] = None,
    ) -> 'OperationItem':
        return cls(
            amount_raw=to_decimal(amount_raw),
            amount=raw_to_decimals(amount_raw, coin.decimals),
            coin=coin,
            from_address=from_address,
            to_address=to_address,
            hash=hash,
            type=type,
            direction=direction,
            confirmed=(parse_dt(confirmed) if confirmed is not None else None),
            raw=raw,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class TransactionItem:
    fee: Decimal
    fee_raw: Decimal
    date: datetime
    coin: Coin
    hash: str
    status: TransactionStatus
    operations: List[OperationItem]
    raw: dict

    @classmethod
    def from_api(
        cls,
        *,
        fee_raw: Union[int, float, str],
        coin: Coin,
        date: Union[int, str],
        hash: str,
        status: TransactionStatus = TransactionStatus.CONFIRMED,
        operations: List[OperationItem],
        raw: dict,
    ) -> 'TransactionItem':
        return cls(
            fee_raw=to_decimal(fee_raw or '0'),
            fee=raw_to_decimals(fee_raw or '0', coin.decimals),
            coin=coin,
            date=(parse_dt(date) if date is not None else None),
            hash=hash,
            status=status,
            operations=operations,
            raw=raw,
        )


# uint256.max / 1e18 — Aave's sentinel for "no debt / infinite health factor"
_HEALTH_RATE_SENTINEL_THRESHOLD = Decimal('1e18')


def _normalize_health_rate(value) -> Optional[Decimal]:
    if value is None:
        return None
    d = to_decimal(value)
    if d >= _HEALTH_RATE_SENTINEL_THRESHOLD:
        return None
    return d


@attr.s(auto_attribs=True, slots=True, frozen=True)
class Pool:
    pool_info: PoolInfo
    protocol: Protocol
    items: List[BalanceItem]
    locked_until: Optional[datetime] = attr.ib(default=None)
    health_rate: Optional[Decimal] = attr.ib(default=None)
    detail_types: List[str] = attr.ib(factory=list)
    asset_usd_value: Decimal = attr.ib(default=Decimal('0'))
    debt_usd_value: Decimal = attr.ib(default=Decimal('0'))
    net_usd_value: Decimal = attr.ib(default=Decimal('0'))
    debt_ratio: Optional[Decimal] = attr.ib(default=None)
    update_at: Optional[datetime] = attr.ib(default=None)

    @classmethod
    def from_api(
        cls,
        *,
        pool_info: PoolInfo,
        protocol: Protocol,
        locked_until: Optional[Union[int, str, float]] = None,
        health_rate: Optional[Union[float, str]] = None,
        items: List[BalanceItem],
        detail_types: Optional[List[str]] = None,
        asset_usd_value: Union[float, str] = 0,
        debt_usd_value: Union[float, str] = 0,
        net_usd_value: Union[float, str] = 0,
        debt_ratio: Optional[Union[float, str]] = None,
        update_at: Optional[Union[int, str, float]] = None,
    ) -> 'Pool':
        return cls(
            pool_info=pool_info,
            protocol=protocol,
            items=items,
            locked_until=(parse_dt(locked_until) if locked_until is not None else None),
            health_rate=_normalize_health_rate(health_rate),
            detail_types=detail_types or [],
            asset_usd_value=to_decimal(asset_usd_value),
            debt_usd_value=to_decimal(debt_usd_value),
            net_usd_value=to_decimal(net_usd_value),
            debt_ratio=to_decimal(debt_ratio) if debt_ratio is not None else None,
            update_at=(parse_dt(update_at) if update_at is not None else None),
        )

    def append_items(self, items: List[BalanceItem]) -> None:
        self.items.extend(items)


# --- Debank App Models ---


class DebankModelAppStats(BaseModel):
    """Stats for a portfolio item."""

    asset_usd_value: float
    debt_usd_value: float
    net_usd_value: float


class DebankModelPredictionDetail(BaseModel):
    """Detail for prediction type portfolio items."""

    name: str
    side: str
    amount: float
    price: float
    claimable: bool
    is_market_closed: bool
    event_end_at: Optional[float] = None


class DebankModelDepositToken(BaseModel):
    """Token within deposit/common type portfolio items."""

    id: str
    symbol: str
    name: str
    amount: float
    decimals: int
    app_id: str
    price: float
    logo_url: Optional[str] = None


class DebankModelAppPortfolioItem(BaseModel):
    """Portfolio item within an app."""

    stats: DebankModelAppStats
    name: str
    detail_types: list[str]
    detail: dict
    position_index: str
    asset_dict: Optional[dict] = None
    asset_token_list: list[DebankModelDepositToken] = Field(default_factory=list)
    update_at: Optional[float] = None
    proxy_detail: Optional[dict] = None


class DebankModelApp(BaseModel):
    """Debank App model from complex_app_list endpoint."""

    id: str
    name: str
    portfolio_item_list: list[DebankModelAppPortfolioItem]
    site_url: Optional[str] = None
    logo_url: Optional[str] = None
    has_supported_portfolio: bool = False


@attr.s(auto_attribs=True, slots=True, frozen=True)
class DebankPrediction:
    """Represents a prediction market position (e.g., Polymarket)."""

    prediction_name: str
    side: str
    amount: Decimal
    price: Decimal
    usd_value: Decimal
    claimable: bool
    event_end_at: Optional[datetime]
    is_market_closed: bool
    chain: Optional[Blockchain]
    position_index: Optional[str]
    update_at: Optional[datetime]

    @classmethod
    def from_api(
        cls,
        *,
        prediction_name: str,
        side: str,
        amount: Union[str, float, int],
        price: Union[str, float, int],
        usd_value: Union[str, float, int],
        claimable: bool,
        is_market_closed: bool,
        chain: Optional[Blockchain] = None,
        event_end_at: Optional[Union[int, float]] = None,
        position_index: Optional[str] = None,
        update_at: Optional[Union[int, float]] = None,
    ) -> 'DebankPrediction':
        return cls(
            prediction_name=prediction_name,
            side=side,
            amount=to_decimal(amount),
            price=to_decimal(price),
            usd_value=to_decimal(usd_value),
            claimable=claimable,
            event_end_at=parse_dt(event_end_at) if event_end_at is not None else None,
            is_market_closed=is_market_closed,
            chain=chain,
            position_index=position_index,
            update_at=parse_dt(update_at) if update_at is not None else None,
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class DebankApp:
    """Represents a Debank App with its deposits and predictions."""

    app_id: str
    name: str
    site_url: Optional[str]
    logo_url: Optional[str]
    has_supported_portfolio: bool
    deposits: list[BalanceItem]
    predictions: list[DebankPrediction]

    @classmethod
    def from_api(
        cls,
        *,
        app_id: str,
        name: str,
        site_url: Optional[str] = None,
        logo_url: Optional[str] = None,
        has_supported_portfolio: bool = False,
        deposits: Optional[list[BalanceItem]] = None,
        predictions: Optional[list[DebankPrediction]] = None,
    ) -> 'DebankApp':
        return cls(
            app_id=app_id,
            name=name,
            site_url=site_url,
            logo_url=logo_url,
            has_supported_portfolio=has_supported_portfolio,
            deposits=deposits or [],
            predictions=predictions or [],
        )


@attr.s(auto_attribs=True, slots=True)
class FetchResult:
    status_code: Optional[int] = None
    headers: Optional[dict] = None
    data: Optional[Union[dict, list]] = None
    errors: Optional[list[Union[str, dict]]] = None
    extra: Optional[dict] = None
    cursor: Optional[str] = None
    time: Optional[datetime] = None

    def json(self):
        d = attr.asdict(self)
        return json.dumps({k: v for k, v in d.items() if v}, default=str)

    @classmethod
    def from_dict(cls, **kwargs):
        return cls(data=kwargs)

    @classmethod
    def from_fetch_results(cls, **kwargs):
        if not kwargs:
            return FetchResult()

        return cls(
            data={k: v.data for k, v in kwargs.items()},
            errors=[err for v in kwargs.values() if v.errors for err in v.errors],
        )


@attr.s(auto_attribs=True, slots=True, frozen=True)
class ParseResult:
    data: Optional[
        list[Union[BalanceItem, Pool, NftToken, NftCollection, NftOffer, DebankApp]]
    ] = None
    warnings: Optional[list[Union[str, dict]]] = None
    errors: Optional[list[Union[str, dict]]] = None
    cursor: Optional[str] = None
    time: Optional[datetime] = None
    # Project (protocol) ids whose positions could not be read this time; their
    # last known positions must be kept, not closed. None = not reported.
    incomplete_projects: Optional[list[str]] = None
    # Project ids that returned positions (to gate later fetches). None = not
    # reported.
    found_projects: Optional[list[str]] = None
    # {program: {'name', 'accounts'}} of programs without a decoder that hold
    # the wallet (see SolanaDefiApi.find_unknown_programs). None = not checked.
    unknown_programs: Optional[dict[str, dict]] = None
