"""Fragmetric liquid restaking (program `restaking`): receipt tokens and rewards.

A receipt token (fragSOL, fragJTO, ...) in the wallet is the restaked position:
it is claimed via `receipt_mints` (SolanaApi drops it from the wallet) and
reported as STAKED. Receipt tokens of pending withdrawal requests left the
wallet for the fund; they are LOCKED until the batch pays out. Wrapped receipt
tokens (wfragSOL) stay wallet tokens.

Rewards settle lazily: the user's reward account is brought up to date only by
`user_update_reward_pools`, which needs no signer. The decoder simulates it
(paid by the wallet, nothing is sent) and reports settled - claimed of every
claimable reward (e.g. SWTCH) as REWARDS; points (fPoint) are not claimable.
A wallet without SOL cannot pay the simulation, so its rewards fail to read.

Layouts: IDL of npm `@fragmetric-labs/sdk@3.0.2` (the on-chain IDL is outdated).
"""

from collections import defaultdict

import base58

from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    RawAccount,
    expect,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader
from blockapi.v2.api.solana_defi.pda import find_program_address
from blockapi.v2.models import AssetType, Protocol

PROGRAM = 'fragnAis7Bp6FTsMoa6YcH8UffhEw43Ph79qAiK3iF3'
# shortcut: the funds' receipt mints (every RewardAccount, 2026-12-17) are fixed
# so the user PDAs need no catalog read; a new fund stays a wallet token until
# its mint is added here.
FRAGSOL = 'FRAGSEthVFL7fdqM8hxfxkfCZzUvmg21cqPJVvC1qdbo'
RECEIPT_MINTS = (
    FRAGSOL,
    'FRAGJ157KSDfGvBJtCSrsTWUqFnZhrw4aC8N8LqHuoos',
    'FRAGB4KZGLMy3wH1nBajP3Q17MHnecEvTPT6wb4pX5MB',
    'FRAG2gPNXozPpYcn2a8zK7YdtfNXCLsioZNwZXwTQ3cP',
    'FRAGW7L9BxkCMbivRN5HE2iXuA196v3fHA86GY16nV4L',
)

USER_FUND_DISC = bytes([208, 166, 47, 241, 179, 76, 157, 212])
USER_REWARD_DISC = bytes([55, 245, 122, 238, 147, 89, 164, 198])
USER_REWARD_SIZE = 4248
REWARD_DISC = bytes([225, 81, 31, 253, 84, 234, 171, 129])
REWARDS_AT, REWARD_SIZE, MAX_REWARDS = 2680, 352, 16
# Only the header and reward table of the ~180 KB RewardAccount are read.
REWARD_TABLE_END = REWARDS_AT + MAX_REWARDS * REWARD_SIZE
USER_POOLS_AT = (88, 1128)  # base and bonus pool, 1040 bytes each
UPDATE_REWARD_POOLS = bytes([89, 143, 243, 236, 73, 81, 158, 100])
EVENT_AUTHORITY = find_program_address([b'__event_authority'], PROGRAM)[0]


def _pda(*seeds: bytes) -> str:
    return find_program_address(list(seeds), PROGRAM)[0]


def user_fund_address(owner: str, mint: str) -> str:
    return _pda(b'user_fund', base58.b58decode(mint), base58.b58decode(owner))


def user_reward_address(owner: str, mint: str) -> str:
    return _pda(b'user_reward', base58.b58decode(mint), base58.b58decode(owner))


def reward_address(mint: str) -> str:
    return _pda(b'reward', base58.b58decode(mint))


def update_rewards_tx(owner: str, mint: str) -> bytes:
    """Unsigned legacy tx: user_update_reward_pools(None), paid by the owner."""
    keys = [
        owner,
        reward_address(mint),
        user_reward_address(owner, mint),
        mint,
        EVENT_AUTHORITY,
        PROGRAM,
    ]
    data = UPDATE_REWARD_POOLS + b'\0'  # num_blocks_to_settle: None (all)
    # program index, then the instruction's accounts as indexes into `keys`
    ix = bytes([5, 6, 0, 3, 1, 2, 4, 5, len(data)]) + data
    # header: 1 signer (the payer), 0 read-only signed, 3 read-only unsigned
    message = (
        bytes([1, 0, 3, len(keys)])
        + b''.join(base58.b58decode(k) for k in keys)
        + bytes(32)  # blockhash, replaced by the simulation
        + bytes([1])
        + ix
    )
    return bytes([1]) + bytes(64) + message


def withdrawing(account: RawAccount, owner: str, mint: str) -> int:
    """Receipt tokens of the user's pending withdrawal requests (borsh)."""
    expect(account, USER_FUND_DISC, None)
    r = Reader(account.data, 11)
    if (r.pubkey(), r.pubkey()) != (mint, owner):
        raise DecoderLayoutError(f'{account.pubkey}: user fund of another user')
    r.skip(8 + 32)  # receipt_token_amount (mirrors the wallet), reserved
    total = 0
    for _ in range(r.u32()):
        r.skip(16)  # batch_id, request_id
        total += r.u64()
        r.skip(8)  # created_at
        for _ in range(2):  # supported token mint and program: Option<Pubkey>
            if r.bool():
                r.skip(32)
        r.skip(14)
    return total


def claimable_rewards(
    user: RawAccount, rewards: RawAccount, owner: str, mint: str
) -> dict[str, int]:
    """reward mint -> settled - claimed, of the claimable rewards."""
    expect(rewards, REWARD_DISC, REWARD_TABLE_END)
    r = Reader(rewards.data, 11)
    if r.pubkey() != mint:
        raise DecoderLayoutError(f'{rewards.pubkey}: rewards of another mint')
    claimable = {}
    for i in range(r.at(48).u16()):
        r.at(REWARDS_AT + i * REWARD_SIZE)
        reward_id = r.u16()
        if r.skip(14 + 128).bool():  # name, description
            claimable[reward_id] = r.pubkey()

    expect(user, USER_REWARD_DISC, USER_REWARD_SIZE)
    r = Reader(user.data, 11)
    if (r.pubkey(), r.pubkey()) != (mint, owner):
        raise DecoderLayoutError(f'{user.pubkey}: user rewards of another user')
    out = defaultdict(int)
    for pool in USER_POOLS_AT:
        for i in range(r.at(pool + 201).u8()):
            r.at(pool + 272 + i * 48)
            reward_id = r.u16()
            settled, claimed = r.skip(6).u64(), r.skip(24).u64()
            if reward_id in claimable:
                out[claimable[reward_id]] += settled - claimed
    return out


class FragmetricDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_fragmetric',
        chain='sol',
        name='Fragmetric',
        site_url='https://app.fragmetric.xyz',
        user_deposit=0,
        has_supported_portfolio=True,
    )
    always_on = True

    def receipt_mints(self, rpc, mints):
        return mints.keys() & set(RECEIPT_MINTS)

    def pdas(self, owner, ctx):
        return [
            pda
            for mint in RECEIPT_MINTS
            for pda in (
                user_fund_address(owner, mint),
                user_reward_address(owner, mint),
            )
        ]

    def fetch(self, rpc, owner, ctx):
        out, rewarded = {}, []
        for mint in RECEIPT_MINTS:
            fund_pk = user_fund_address(owner, mint)
            if fund := ctx.pda_accounts[fund_pk]:
                out[fund_pk] = fund
            user_pk = user_reward_address(owner, mint)
            if ctx.pda_accounts[user_pk]:
                user = rpc.simulate(update_rewards_tx(owner, mint), [user_pk])[user_pk]
                if user is None:
                    raise DecoderLayoutError(f'{user_pk}: gone after the update')
                out[user_pk] = user
                rewarded.append(reward_address(mint))
        if rewarded:
            ctx.shared.update(
                rpc.get_multiple_accounts(rewarded, data_slice=(0, REWARD_TABLE_END))
            )
        return out

    def parse(self, owner, accounts, ctx):
        held = defaultdict(int)
        for _, mint, amount in self.receipts(ctx):
            held[mint] += amount

        pools = []
        for mint in RECEIPT_MINTS:
            amounts = {(mint, AssetType.STAKED): held[mint]}
            fund_pk = user_fund_address(owner, mint)
            if fund := accounts.get(fund_pk):
                amounts[mint, AssetType.LOCKED] = withdrawing(fund, owner, mint)
            if user := accounts.get(user_reward_address(owner, mint)):
                rewards = ctx.shared.get(reward_address(mint))
                if rewards is None:
                    raise DecoderLayoutError(f'rewards of {mint} not fetched')
                for reward_mint, amount in claimable_rewards(
                    user, rewards, owner, mint
                ).items():
                    amounts[reward_mint, AssetType.REWARDS] = amount
            pools += make_pool(
                self.protocol, fund_pk, 'Restaking', amounts, tokens=[mint]
            )
        return pools
