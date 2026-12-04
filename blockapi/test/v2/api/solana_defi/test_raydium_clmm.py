import base64
import copy
import json
import os
from collections import Counter
from datetime import datetime, timezone

import base58
import pytest

from blockapi.v2.api.solana import MintInfo, SolanaApi
from blockapi.v2.api.solana_defi import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import (
    DecoderContext,
    DecoderLayoutError,
    RawAccount,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.protocols.raydium_clmm import (
    CLMM,
    CLOCK,
    LOCK,
    SYSVAR,
    TICKS_PER_ARRAY,
    RaydiumClmmDecoder,
    _Order,
    _Tick,
    lock_pda,
    nonce_pda,
    order_amounts,
    position_pda,
    sqrt_price_at_tick,
)
from blockapi.v2.api.solana_defi.rpc import SolanaRpc
from blockapi.v2.models import AssetType, Blockchain, Coin

from .conftest import DATA_DIR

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
    'limit_orders': '12xcLTmMoGChNgZF8DwABdEwqAffMrdTF11iLgvejBQd',
}
# settle_limit_order simulated by the program (research clmm_limit_order_verify.py)
# at the recorded state: (unfilled input, output paid).
SETTLE_SIMULATION = {
    '3HKrnoSp16YPKXB5EPyXAE9oyXVfVdNrFcgieb4ZcT5s': (37, 45601239646),
    '52Ad7J6xkrYtmEgffjq7rQhqPY2WSgGsLWJeMz3XdsSy': (1, 5884898281),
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


def _accounts(fetched):
    return fetched.extra['sol_raydium']


def _same_slot(fetched, pk):
    """The key of pk's copy read with the positions (`pk@slot`)."""
    (key,) = [k for k in _accounts(fetched) if k.startswith(f'{pk}@')]
    return key


def _position(fetched):
    (pk,) = [
        pk
        for pk, a in _accounts(fetched).items()
        if '@' not in pk and a['owner'] == CLMM
    ]
    return _accounts(fetched)[pk]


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
    assert fetched.data['rpc_calls'] <= 5
    positions = [pk for pk in _accounts(fetched) if pk in SIMULATION]
    assert positions

    for pk in positions:
        sim = SIMULATION[pk]
        position = base64.b64decode(_accounts(fetched)[pk]['data'])
        pool_id = Reader(position, 41).pubkey()
        same_state = copy.deepcopy(fetched)
        _accounts(same_state)[_same_slot(fetched, pool_id)]['data'] = sim['pool_after']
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
        assert len(info.tokens) == 2 and info.position_index is None
        # the backend source id keeps its prefix only up to 64 chars
        assert len(f'sol_raydium-{info.pool_id}') <= 64
        assert 'range' in info.name
        assert all(i.raw['position_nft'] for i in pool.items)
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
    # the fee-key NFT the wallet holds, not the custodied one
    fee_key = Reader(base64.b64decode(lock['data']), 137).pubkey()
    assert {i.raw['lock_nft'] for i in pool.items} == {fee_key}


def test_wallet_without_positions_returns_empty(api, fetch):
    fetched = fetch('no_positions')
    assert fetched.data['rpc_calls'] == 3  # 2 token accounts (shared) + 1 PDA read
    assert api.parse_pools(fetched).data == []


def test_nfts_without_positions_are_not_derived_again(api, fetch):
    owner = WALLETS['no_positions']
    fetch('no_positions')
    ctx = api._context(SolanaRpc(api), datetime.now(timezone.utc), shared={})
    # token accounts come from the 60 s cache; the NFTs are known non-positions
    assert RaydiumClmmDecoder._not_positions
    assert RaydiumClmmDecoder().pdas(owner, ctx) == [nonce_pda(owner)]


def test_second_run_reads_only_pdas_and_fresh_state(api, fetch):
    first = fetch('sol_usdt')  # every NFT of this wallet is a position
    second = api.fetch_pools(WALLETS['sol_usdt'])
    # token accounts are cached (60 s); PDAs, pool spacings and fresh state
    assert second.data['rpc_calls'] == 3
    assert first.data['rpc_calls'] == 2 + 3
    assert len(api.parse_pools(second).data) == 3


def test_layout_change_raises(api, fetch):
    fetched = fetch('zero_sol')
    account = _position(fetched)
    account['data'] = base64.b64encode(
        base64.b64decode(account['data']) + b'\0'
    ).decode()
    with pytest.raises(DecoderLayoutError):
        api.parse_pools(fetched)


def test_missing_tick_array_raises(api, fetch):
    fetched = fetch('zero_sol')
    accounts = _accounts(fetched)
    tick_arrays = [pk for pk, a in accounts.items() if len(a['data']) > 10000]
    del accounts[tick_arrays[0]]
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


def test_pool_read_at_another_slot_raises(api, fetch):
    fetched = fetch('zero_sol')
    pool_id = Reader(base64.b64decode(_position(fetched)['data']), 41).pubkey()
    key = _same_slot(fetched, pool_id)
    pool = _accounts(fetched).pop(key)
    _accounts(fetched)[f'{pool_id}@{pool["slot"] + 1}'] = pool
    with pytest.raises(DecoderLayoutError, match='another slot'):
        api.parse_pools(fetched)


def test_implausible_accrued_amount_raises(api, fetch):
    fetched = fetch('zero_sol')
    account = _position(fetched)
    data = bytearray(base64.b64decode(account['data']))
    last = int.from_bytes(data[97:113], 'little')  # fee_growth_inside_0_last
    data[97:113] = ((last + (1 << 127)) % (1 << 128)).to_bytes(16, 'little')
    account['data'] = base64.b64encode(bytes(data)).decode()
    with pytest.raises(DecoderLayoutError, match='implausible'):
        api.parse_pools(fetched)


def _recorded_account(label, owner_program, size):
    """(pubkey, data) of the first recorded account with this owner and size."""
    for path in sorted((DATA_DIR / 'raydium_clmm' / label).glob('*Multiple*')):
        record = json.loads(path.read_text())
        for pk, value in zip(
            record['params'][0], record['response']['result']['value']
        ):
            data = value and base64.b64decode(value['data'][0])
            if value and value['owner'] == owner_program and len(data) == size:
                return pk, data
    raise AssertionError('not recorded')


def test_more_than_100_keys_are_read_in_whole_groups():
    """40 positions in one pool, each with its own tick arrays (121 keys); the
    second read lands at another slot and must still parse."""
    pool_pk, pool_data = _recorded_account('zero_sol', CLMM, 1544)
    _, template = _recorded_account('zero_sol', CLMM, 281)
    spacing = Reader(pool_data, 235).u16()
    owner = WALLETS['no_positions']
    mints = [base58.b58encode(os.urandom(32)).decode() for _ in range(40)]
    positions = {}
    for n, mint in enumerate(mints):
        data = bytearray(template)
        data[9:41] = base58.b58decode(mint)
        data[41:73] = base58.b58decode(pool_pk)
        span = TICKS_PER_ARRAY * spacing
        lower, upper = 2 * n * span, (2 * n + 1) * span
        data[73:81] = lower.to_bytes(4, 'little', signed=True) + upper.to_bytes(
            4, 'little', signed=True
        )
        data[81:97] = bytes(16)  # no liquidity: tick arrays are read, not parsed
        data[129:145] = (1000 + n).to_bytes(8, 'little') + (7).to_bytes(8, 'little')
        positions[position_pda(mint)] = RawAccount(
            position_pda(mint), CLMM, bytes(data), 1
        )

    reads = []

    class Rpc:
        def get_multiple_accounts(self, keys):
            assert len(keys) <= 100
            reads.append(keys)
            slot = 10 + len(reads)
            out = {}
            for pk in keys:
                if pk == pool_pk:
                    out[pk] = RawAccount(pk, CLMM, pool_data, slot)
                elif pk == CLOCK:
                    out[pk] = RawAccount(pk, SYSVAR, bytes(40), slot)
                elif pk in positions:
                    out[pk] = RawAccount(pk, CLMM, positions[pk].data, slot)
                else:  # tick array
                    out[pk] = RawAccount(pk, CLMM, b'', slot)
            return out

    def coin(mint):
        return Coin.from_api(blockchain=Blockchain.SOLANA, decimals=6, address=mint)

    info = MintInfo(
        decimals=6, token_program=SolanaApi.TOKEN_PROGRAM_ID, mint_authority=None
    )
    tokens = [
        {
            'account': {
                'data': {
                    'parsed': {
                        'info': {
                            'mint': m,
                            'tokenAmount': {'amount': '1', 'decimals': 0},
                        }
                    }
                }
            }
        }
        for m in mints
    ]
    ctx = DecoderContext(
        now=datetime.now(timezone.utc),
        shared={},
        coin=coin,
        mints=lambda wanted, strict=True: {m: info for m in wanted},
        token_accounts=lambda _: tokens,
        pda_accounts={
            **positions,
            **{lock_pda(m): None for m in mints},
            nonce_pda(owner): None,
        },
    )
    decoder = RaydiumClmmDecoder()
    accounts = decoder.fetch(Rpc(), owner, ctx)
    pools = decoder.parse(owner, accounts, ctx)

    first, *fresh = reads
    assert first == [pool_pk]  # tick spacing, then cached
    assert len(fresh) == 2 and all(pool_pk in keys for keys in fresh)
    assert any('@' in pk for pk in accounts)  # the pool again, at the 2nd slot
    assert len(pools) == 40
    assert {int(i.raw['amount']) for p in pools for i in p.items} >= {1000, 1039, 7}


def test_limit_orders_match_program_settle(api, fetch):
    fetched = fetch('limit_orders')
    # 2 token accounts (shared), PDAs (shared), orders gPA, spacing, fresh state
    assert fetched.data['rpc_calls'] == 6
    pools = {p.pool_info.pool_id: p for p in api.parse_pools(fetched).data}

    assert len(pools) >= 3
    for pk, (unfilled, paid) in SETTLE_SIMULATION.items():
        pool = pools[pk]
        assert pool.pool_info.name == 'Limit order'
        input_mint, output_mint = _order_mints(fetched, pk)
        assert _amounts(pool) == {
            (input_mint, AssetType.DEPOSITED): unfilled,
            (output_mint, AssetType.DEPOSITED): paid,
        }


def _order_mints(fetched, pk):
    data = base64.b64decode(_accounts(fetched)[pk]['data'])
    pool_key = _same_slot(fetched, Reader(data, 8).pubkey())
    pool = base64.b64decode(_accounts(fetched)[pool_key]['data'])
    mints = Reader(pool, 73).pubkey(), Reader(pool, 105).pubkey()
    return mints if data[76] else mints[::-1]


Q64 = 1 << 64


def _order(phase, total=1000, filled=0, base=1000, settled=0, ratio=Q64):
    return _Order('pool', 0, True, phase, total, filled, base, settled, ratio)


def _tick_state(phase, ratio=Q64):
    return _Tick((0, 0), (0, 0, 0), phase, ratio)


@pytest.mark.parametrize(
    'order,tick,expected',
    [
        # same cohort, never matched: all input is still unfilled
        (_order(3), _tick_state(3), (1000, 0)),
        # cohort 40% filled (exact ratio) at tick 0 (price 1): 600 left, 400 out
        (_order(3), _tick_state(4, Q64 * 3 // 5 + 1), (600, 399)),
        (_order(3), _tick_state(4, Q64 // 2), (500, 500)),
        # already paid 200 of the 500
        (_order(3, settled=200), _tick_state(4, Q64 // 2), (500, 300)),
        # cohort fully filled
        (_order(3, settled=200), _tick_state(5), (0, 800)),
        # settled and fully filled: only waits to be closed
        (_order(3, filled=1000, base=0), _tick_state(9), (0, 0)),
    ],
)
def test_limit_order_amounts_follow_settle_filled_order(order, tick, expected):
    assert order_amounts(order, tick) == expected


def test_limit_order_ahead_of_its_tick_raises():
    with pytest.raises(DecoderLayoutError, match='ahead'):
        order_amounts(_order(5), _tick_state(4))
