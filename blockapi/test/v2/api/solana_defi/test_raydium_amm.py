import base64
from decimal import Decimal

import pytest
from requests_mock import ANY

from blockapi.v2.api import SolanaDefiApi
from blockapi.v2.api.solana import MintInfo, SolanaApi
from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.protocols.raydium_amm import (
    AMM_AUTHORITY,
    CPMM_AUTHORITY,
    RaydiumAmmDecoder,
)
from blockapi.v2.models import AssetType

# Public wallets found via the LP mints' token accounts and the farm ledgers.
CPMM_OWNER = '7xpnCyorxk9kYWVYuDhwDeu91pdMAaTLkywUq6pUH4Ws'  # NEAR-USDC CPMM LP
AMM_OWNER = 'Ci4n3TBke84VEB1siHDwaXmEAiPaky3BFchEs2vA2Ut9'  # WIF-SOL AMM v4 LP
V3_OWNER = 'E7pnf5VRM2LgsmHT8J7GW84Gehun3E4FHRQB7uxUnBiy'  # RAY staking
V5_OWNER = 'ASHLXTP7eL1REunSm1iuvog7ZhrXBHdWorywmNkcuJtN'  # STARS-USDC farm v5
V6_OWNER = '7VemLH1t3AXxZQ7Wo9MgSs84kL1Bdd8zUBDF1jvHrDvr'  # BAR-USDC farm v6

NEAR = '3ZLekZYq2qkZiSpnSvabjit34tUkjSwD1JFuW9as9wBG'
USDC = 'EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v'
WIF = 'EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm'
SOL = 'So11111111111111111111111111111111111111112'
RAY = '4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R'
STARS = 'HCgybxq5Upy8Mccihrp7EsmwwFqYZtrHrsmsKwtGXLgW'
BAR = 'j7DrJEeBXAwyFSwKKqKsUbeybRYcVrgwKzdBSiB6N4b'

LP, STAKED, REWARDS = (
    AssetType.LIQUIDITY_POOL,
    AssetType.STAKED,
    AssetType.REWARDS,
)


@pytest.fixture(autouse=True)
def _decoder_caches():
    RaydiumAmmDecoder._pools = {}
    RaydiumAmmDecoder._farms = {}
    yield
    RaydiumAmmDecoder._pools = {}
    RaydiumAmmDecoder._farms = {}


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [RaydiumAmmDecoder()]
    return api


def run(api, solana_rpc_replay, case, owner):
    solana_rpc_replay(f'raydium_amm/{case}')
    fetched = api.fetch_pools(owner)
    return fetched, api.parse_pools(fetched).data


def amounts(pool) -> dict:
    return {(i.coin.address, i.asset_type): int(i.raw['amount']) for i in pool.items}


def api_share(lp, lp_total, reserve):
    """Raydium API reserves (UI units, read right after recording) -> raw share."""
    return Decimal(lp) * Decimal(reserve) / Decimal(lp_total)


def test_cpmm_wallet_lp(api, solana_rpc_replay):
    fetched, pools = run(api, solana_rpc_replay, 'cpmm', CPMM_OWNER)
    # 2 token-account reads + wallet mints (shared with the wallet fetch in
    # production), 3 farm gPAs, pool gPA (once per process), fresh gMA, DAS.
    assert fetched.data['rpc_calls'] == 9

    (pool,) = pools
    assert pool.pool_info.pool_id == 'gyYigqG8vdEMkDNTTVL6at2msbHdTDWyb6bccyR238U'
    assert pool.pool_info.name == 'Standard pool (CPMM)'
    assert pool.protocol.protocol_id == 'sol_raydium_amm'
    assert pool.protocol.has_supported_portfolio
    got = amounts(pool)
    assert got == {(NEAR, LP): 77238642713921, (USDC, LP): 253123531209}
    # API mintAmountA/B/lpAmount: 86318.382663147 / 282880.148021 / 4125.099886473
    lp = Decimal('3691.195568045')
    for mint, reserve, decimals in (
        (NEAR, '86318.382663147', 9),
        (USDC, '282880.148021', 6),
    ):
        expected = api_share(lp, '4125.099886473', reserve) * 10**decimals
        assert abs(got[mint, LP] - expected) / expected < 1e-3


def test_amm_v4_wallet_lp(api, solana_rpc_replay):
    _, pools = run(api, solana_rpc_replay, 'amm_v4', AMM_OWNER)

    (pool,) = pools
    assert pool.pool_info.name == 'Standard pool (AMM v4)'
    got = amounts(pool)
    assert got == {(WIF, LP): 2997899492, (SOL, LP): 5684970239}
    # API: 14512729.095891 WIF / 27520.290635376 SOL / lpAmount 3100435.381484
    lp = Decimal('640.463316')
    for mint, reserve, decimals in (
        (WIF, '14512729.095891', 6),
        (SOL, '27520.290635376', 9),
    ):
        expected = api_share(lp, '3100435.381484', reserve) * 10**decimals
        assert abs(got[mint, LP] - expected) / expected < 1e-4


def test_second_run_reads_only_farms_and_one_batch(api, solana_rpc_replay):
    run(api, solana_rpc_replay, 'cpmm', CPMM_OWNER)
    fetched = api.fetch_pools(CPMM_OWNER)
    # token accounts, mints, pool identity and coins all come from caches
    assert fetched.data['rpc_calls'] == 4
    assert len(api.parse_pools(fetched).data) == 1


@pytest.mark.parametrize(
    'case, owner, name, expected',
    [
        # deposits equal the owner-v1 API lpAmount (150086683, 42123963,
        # 2692226005); rewards match a simulated harvest formula-for-formula.
        (
            'farm_v3',
            V3_OWNER,
            'Staking (farm v3)',
            {(RAY, STAKED): 150086683, (RAY, REWARDS): 15879693},
        ),
        (
            'farm_v5',
            V5_OWNER,
            'Farm v5 (AMM v4 LP)',
            {
                (STARS, STAKED): 7643246088,
                (USDC, STAKED): 2421029,
                (STARS, REWARDS): 333335547,
            },
        ),
        (
            'farm_v6',
            V6_OWNER,
            'Farm v6 (AMM v4 LP)',
            {
                (BAR, STAKED): 2811993148510636,
                (USDC, STAKED): 2887,
                (BAR, REWARDS): 1317285750583290,
            },
        ),
    ],
)
def test_farm_stakes_and_pending_rewards(
    api, solana_rpc_replay, case, owner, name, expected
):
    _, pools = run(api, solana_rpc_replay, case, owner)
    (pool,) = pools
    assert pool.pool_info.name == name
    assert amounts(pool) == expected


def test_claims_lp_mints_by_authority():
    decoder = RaydiumAmmDecoder()
    info = MintInfo(
        decimals=9, token_program=SolanaApi.TOKEN_PROGRAM_ID, mint_authority=None
    )
    assert decoder.claims_mint('x', MintInfo(9, info.token_program, AMM_AUTHORITY))
    assert decoder.claims_mint('x', MintInfo(9, info.token_program, CPMM_AUTHORITY))
    assert not decoder.claims_mint('x', info)
    assert not decoder.claims_mint('x', MintInfo(9, info.token_program, USDC))


def test_changed_pool_layout_raises(api, solana_rpc_replay):
    solana_rpc_replay('raydium_amm/cpmm')
    fetched = api.fetch_pools(CPMM_OWNER)
    pool = fetched.extra['sol_raydium_amm'][
        'gyYigqG8vdEMkDNTTVL6at2msbHdTDWyb6bccyR238U'
    ]
    pool['data'] = base64.b64encode(base64.b64decode(pool['data']) + bytes(8)).decode()
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_wallet_without_lp_or_farms_returns_empty(api, requests_mock):
    requests_mock.post(ANY, json={'result': {'context': {'slot': 1}, 'value': []}})
    fetched = api.fetch_pools(CPMM_OWNER)
    # 2 token-account reads (shared in production) + 3 farm gPAs
    assert fetched.data['rpc_calls'] == 5
    assert api.parse_pools(fetched).data == []
