import base64
import copy
import json
from collections import Counter

import attr
import pytest

from blockapi.v2.api.solana_defi import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.protocols.raydium_clmm import (
    CLOCK,
    LOCK,
    RaydiumClmmDecoder,
    sqrt_price_at_tick,
)
from blockapi.v2.api.solana_defi.rpc import SolanaRpc
from blockapi.v2.models import AssetType

from .conftest import DATA_DIR, PREFETCH_CALLS

NO_MINT = '11111111111111111111111111111111'
# Random public wallets found through CLMM / lock program accounts.
WALLETS = {
    'spl_nft': 'AorUjwVPUy7Rst9wk2jp1h6n3LzPRZQPYkUTUv7sCcQN',
    't22_multi': '5X8h8rsvqUAut4p4sak8rKDYzYFMDP3BWtxSP25M6vTm',
    'sol_usdt': 'G1b5RP6sdXACjMFpJiQGLDVTTCNrym1ykeWjFsHksw8N',
    'with_lock': 'bosPviQb6jb96Rs7675DPfn5FJF4bqYo89ki1aGS9DE',
    'lock_only': 'GzNYMnM3VfEJ4JXhEj15QEHkMz8dqEx48Mr7kiqTpkky',
    'zero_sol': 'FFpPS8r559oiZCBGyFFuCG6VWmttffREqUieLY9W1JWU',
    'no_positions': 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF',
}
# decrease_liquidity_v2(full liquidity) simulated by the program right after the
# recording, plus the pool state the simulation saw (busy pools move in between).
SIMULATION = json.loads((DATA_DIR / 'raydium_clmm' / 'simulation.json').read_text())


@pytest.fixture
def api():
    api = SolanaDefiApi()
    api.decoders = [RaydiumClmmDecoder()]
    return api


@pytest.fixture
def fetch(api, solana_rpc_replay):
    def fetch(label):
        solana_rpc_replay(f'raydium_clmm/{label}')
        return api.fetch_pools(WALLETS[label])

    return fetch


def _amounts(pool):
    return {(i.coin.address, i.asset_type): int(i.raw['amount']) for i in pool.items}


def _expected(sim, pool_data):
    r = Reader(pool_data, 73)
    mint0, mint1 = r.pubkey(), r.pubkey()
    out = Counter()
    out[mint0, AssetType.LIQUIDITY_POOL] += sim['amount0']
    out[mint1, AssetType.LIQUIDITY_POOL] += sim['amount1']
    out[mint0, AssetType.REWARDS] += sim['fee0']
    out[mint1, AssetType.REWARDS] += sim['fee1']
    for mint, amount in zip(sim['reward_mints'], sim['rewards']):
        if mint != NO_MINT:
            out[mint, AssetType.REWARDS] += amount
    return {k: v for k, v in out.items() if v}


@pytest.mark.parametrize(
    'label', ['spl_nft', 't22_multi', 'sol_usdt', 'with_lock', 'zero_sol']
)
def test_positions_match_program_simulation(api, fetch, label):
    fetched = fetch(label)
    assert fetched.data['rpc_calls'] <= 5 + PREFETCH_CALLS
    positions = [pk for pk in fetched.extra['sol_raydium'] if pk in SIMULATION]
    assert positions

    for pk in positions:
        sim = SIMULATION[pk]
        position = base64.b64decode(fetched.extra['sol_raydium'][pk]['data'])
        pool_id = Reader(position, 41).pubkey()
        same_state = copy.deepcopy(fetched)
        same_state.extra['shared'][pool_id]['data'] = sim['pool_after']
        (pool,) = [
            p for p in api.parse_pools(same_state).data if p.pool_info.pool_id == pk
        ]
        assert _amounts(pool) == _expected(sim, base64.b64decode(sim['pool_after']))


def test_simulation_covers_enough_positions():
    assert len(SIMULATION) >= 10
    programs = {s['nft_program'] for s in SIMULATION.values()}
    assert len(programs) == 2  # classic SPL and Token-2022 position NFTs


def test_pool_shape(api, fetch):
    pools = api.parse_pools(fetch('spl_nft')).data

    assert len(pools) == 3
    for pool in pools:
        info = pool.pool_info
        assert pool.protocol.protocol_id == info.project_id == 'sol_raydium'
        assert pool.protocol.has_supported_portfolio
        assert len(info.tokens) == 2 and info.position_index
        assert 'range' in info.name
        keys = [(i.coin.address, i.asset_type) for i in pool.items]
        assert len(keys) == len(set(keys))
        assert all(i.balance > 0 and i.balance_raw > 0 for i in pool.items)
        assert all(i.pool_info == info and not i.is_wallet for i in pool.items)


def test_locked_position_reports_principal_as_locked(api, fetch):
    fetched = fetch('lock_only')
    (lock,) = [a for a in fetched.extra['sol_raydium'].values() if a['owner'] == LOCK]
    (pool,) = api.parse_pools(fetched).data

    assert pool.pool_info.name.endswith('locked)')
    types = {i.asset_type for i in pool.items}
    assert types == {AssetType.LOCKED, AssetType.REWARDS}
    # position_index is the fee-key NFT the wallet holds, not the custodied one
    fee_key = Reader(base64.b64decode(lock['data']), 137).pubkey()
    assert pool.pool_info.position_index == fee_key


def test_wallet_without_positions_returns_empty(api, fetch):
    fetched = fetch('no_positions')
    assert fetched.data['rpc_calls'] == 3
    assert api.parse_pools(fetched).data == []


def test_layout_change_raises(api, fetch):
    fetched = fetch('zero_sol')
    (account,) = fetched.extra['sol_raydium'].values()
    account['data'] = base64.b64encode(
        base64.b64decode(account['data']) + b'\0'
    ).decode()
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_missing_tick_array_raises(api, fetch):
    fetched = fetch('zero_sol')
    shared = fetched.extra['shared']
    tick_arrays = [pk for pk, a in shared.items() if len(a['data']) > 10000]
    del shared[tick_arrays[0]]
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


@pytest.mark.parametrize(
    'tick,expected',
    [
        (0, 1 << 64),
        (-443636, 4295048016),  # MIN_SQRT_PRICE_X64
        (443636, 79226673521066979257578248091),  # MAX_SQRT_PRICE_X64
    ],
)
def test_sqrt_price_at_tick(tick, expected):
    assert sqrt_price_at_tick(tick) == expected


@pytest.mark.parametrize('skewed_reads', [1, 2])
def test_read_split_across_slots_is_reread_once_then_raises(
    api, fetch, monkeypatch, skewed_reads
):
    original = SolanaRpc.get_multiple_accounts
    left = [skewed_reads]

    def skewed(self, pks):
        out = original(self, pks)
        if CLOCK in pks and left[0]:  # the same-slot read; skew a tick array
            left[0] -= 1
            out[pks[-1]] = attr.evolve(out[pks[-1]], slot=out[pks[-1]].slot + 1)
        return out

    monkeypatch.setattr(SolanaRpc, 'get_multiple_accounts', skewed)
    if skewed_reads == 2:
        with pytest.raises(DecoderLayoutError, match='different slots'):
            fetch('zero_sol')
        return
    fetched = fetch('zero_sol')
    assert fetched.data['rpc_calls'] == 6 + PREFETCH_CALLS
    assert len(api.parse_pools(fetched).data) == 1


def test_implausible_accrued_amount_raises(api, fetch):
    fetched = fetch('zero_sol')
    (account,) = fetched.extra['sol_raydium'].values()
    data = bytearray(base64.b64decode(account['data']))
    last = int.from_bytes(data[97:113], 'little')  # fee_growth_inside_0_last
    data[97:113] = ((last + (1 << 127)) % (1 << 128)).to_bytes(16, 'little')
    account['data'] = base64.b64encode(bytes(data)).decode()
    with pytest.raises(DecoderLayoutError, match='implausible'):
        api.parse_pools(fetched)
