"""Loopscale lending vaults (core program): vault LP valued in principal.

Staked LP (VaultStake) and LP held in the wallet are summed per vault; the wallet
LP mints are claimed (`claims_mint`), so SolanaApi drops them from the wallet.

Interest policy: NAV is the strategy's booked value plus interest accrued since
its last on-chain update. That projection is skipped while the protocol is
frozen or the strategy has originations disabled (paused or winding down), since
its loans may have stopped paying; the vault is then valued at its last booked
NAV (`raw['interest_projected']` says which).
"""

import logging
from datetime import datetime
from decimal import Decimal

import attr
import base58

from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi.base import (
    Decoder,
    DecoderLayoutError,
    RawAccount,
    expect,
    item,
    make_pool,
)
from blockapi.v2.api.solana_defi.layout import Reader, pod_decimal_1e18
from blockapi.v2.api.solana_defi.pda import anchor_discriminator, find_program_address
from blockapi.v2.api.solana_defi.rpc import memcmp
from blockapi.v2.models import AssetType, Protocol

logger = logging.getLogger(__name__)

TOKEN_PROGRAMS = (SolanaApi.TOKEN_PROGRAM_ID, SolanaApi.TOKEN_2022_PROGRAM_ID)
PROGRAM = '1oopBoJG58DgkUVKkEzKgyG9dvRmpgeEm1AVjoHkF78'
ADMIN_STATE = find_program_address([b'protocol_admin_state'], PROGRAM)[0]

# Live sizes; the on-chain IDL is 8 bytes short on Vault and VaultStake.
VAULT_DISC, VAULT_SIZE = anchor_discriminator('account', 'Vault'), 170
STAKE_DISC, STAKE_SIZE = anchor_discriminator('account', 'VaultStake'), 158
STRATEGY_DISC, STRATEGY_SIZE = (
    anchor_discriminator('account', 'Strategy'),
    8460,
)
ADMIN_DISC, ADMIN_SIZE = (
    anchor_discriminator('account', 'ProtocolAdminState'),
    105,
)

# shortcut: the 55 live vaults on 2026-12-01 (research/scripts/loopscale_lp_mints.py).
# A vault is PDA(['vault', random nonce]), so neither it nor its LP mint can be
# recognised from the mint alone; a newer vault's wallet LP stays a plain wallet
# token. Regenerate the list, or derive it from a cached Vault gPA once
# `claims_mint` can read the chain.
LP_MINT_VAULTS = {
    '2JDyZAz5Ne6LwXZf6ug3xnP5kB7Z8JYWsjL2GFjobbfT': 'ecQMV14gN8ER9Z3ofWV8rR2MHZbRBP4edHeaW5JWd8K',
    '2KWiD5LYLSbNVvY5ZGFZ6KNpsyZML3eDjcutTTiMPuL5': 'AzQavRjTFn14RRBvLW2Rt9RzEqLw1Hne7kbrUFWpujx1',
    '2hZ78Q84RSHyV14qG1WbKKcPvnRUWtdGbxST8wr22aE1': 'BqtHwfxtfKNjK98TA2UTspsWwNb8t2SZASsdr35VyNzN',
    '2pFYmjE16HrhURuknbha4eWPZacK1mPaE3VFkniTbS2V': 'H3gHjzuit74xoqmLYE6cs6Rpj9unhxxoBH3gotZQw4bH',
    '336aHmnqRYoz1W5p4fdxMxWkUCQBgBKGYAFb3vvaHeSF': 'Djc9ivkygzUT5drjtL8ycxrsnUZBuvwNafySCbSn8e2',
    '3PQotuGMnMgEXrErizQbzPPhSMb79xQgkEDn2hk2KPWn': '3s3vAaYpwkyjrgzpBRwgSDxpwHPD1jic25mb1VDzM8Rk',
    '3j34JWTxqUoynskGpV5XYGFwkfMnc8Eh2WHAMWW3fKaX': 'E2x1ZmsrFyBcEsuL2sbeykJKAjnCJds2cN7ggi3ykCC9',
    '3vw1HqUJEhSL5hLnprPcyd8TFWokF2AcyRASEfVhW66h': '86NcAjrjKK6wUTTLaH573K4cM7ccB7pDSBwKBxzvQxFW',
    '3xU1ZsAZ4G8m5EZtNnUoc5WrK8YSc5qLS2Jw2U6vzD1E': 'Bif5zZsJeRphkTF4anjowJLUfhtuKrT9sV4moksqmnmh',
    '4FVrmKibfdZmcQA3Qn2aJKUpxLG863r4zxr4TGFWcQxc': 'GiKGBN1DdtC6msi7U3WCsc3zsnKjzyoYxkayzBL9y1Du',
    '4J4MN2YLskSWTU8KGkT5xdNGjcjqGzaG2eUd1ba8jo4G': '9WWNCEnjyYedjGDaxy3HwQiy67HvZmFNbNKDbnX7qnRV',
    '4U4VbZ3vNcrdoUMNxR9qdDLYtQuxA1mtYd9Jwb1mknva': '2HMwx7urutbqH8AMrpcKA7QPyLsLd28ECCHUtdNUmctG',
    '4mLbrWnoPsPWiJMyAkcRwJRgEgYPgbPTEYxwFNvKNE9J': 'HtA4oy8H8ebm6GVcprQ9NF8URTG3YEF55xtjCEH2DEfJ',
    '6rPAoT5Z4XRZus9dHPX4iK3GNQccx6QB6MaemXe6U68u': '3Poc8EoDyTdtLXf4AUQf3dHvaxUJNb1wspRkizrbe5jR',
    '7dgJYHkQsRgG4j9V77DMhnziFoioXsNoJ7ALxDUn7dZj': 'DqiESNyEVU4khDNRozgAAdqq8bgFxYm3GQHdzE2NJf7f',
    '8VQx43wbTGtKZXvwTdhusw776WdoHt53zGjDRjeUU4KU': 'Akfvh4Zn2MdmzzC1B8fnZ1gbFnh1xyBtAtERefVemPYk',
    '8YPLhRzawnBV7vBT33G4hvxx12eNtDvNteizrQREeJzS': '5yzgSykytMEzroWg27gDa13rtzbjVxid3ax5KM4weMp9',
    '8oiU4hotYZntejsfgW1ugddSSktN61sBrooisAPnABtu': 'B8bhzZb3i4BMXbUkp1uo6thxoSZWjbXvEAKknfzF6YTN',
    '8ojcE3LHGRLYxqkvymaMWvNcBicNUruUKY3tx6QVPKUR': 'AeHm6gcGZkvFjsv3HRL95dh8cxVp39jDuT43YBYDB3vk',
    '8yjoTxM1p3YhEMgvUi7zqnuqgXPLrBEJukFH3W54ZPQT': 'F4sbt3EoX13rwbFexPftqmKrxwM9AfTUruEhvVnTrAft',
    '9SGPnxGKeQAhDLFnZmWvv7KzikJqgoN4b5ft9xdtZbqe': 'DDbTeB1XDUBhsq27zcQ9zonc41JsRVC6PhGAjTffoxhm',
    '9fifNmmJ4mWSRxWv2y5RmfbLs9s2TyTWYccUDE5d2AXQ': 'HMBQXRBpdMcXeLLrgGRHKWptZz12JGXdisEp4C3vdTso',
    '9gsvkaj5cfNe3yVXz2HNhk11f5q65GSEDYQEx2pn6nHM': 'CVoiqaGRtANHMJK42PNJC8hWzEqXXaRXXN5hg5tkTp8f',
    '9nHYLLXsigUSv8bMDdwXNQKowAPRrqgU4JQNuiSwJqrx': 'FLu6RJEr4bKAfd37oqCdZE6zoiyUZQELN7WYBN3VR3hP',
    'ALrhuuaRzm19KBWbq99hyveBQ3GxcE5YAt41PVYx3UrE': 'GN8UyrNmkWhWHkHYdv2oFmx9GEbxrhYfdHYGMWJhKSUd',
    'B6bHE2CH8jsoBm88iDcUEygquWMCa8J8Zz5aNE7mvP2i': '4pHmnuYos8B6PdZ1BPihTuxtoMntXv18P362bmfA5Tqm',
    'B7jaFzy2h4u9Mozc1mLxBfMVsheAKKRSB9BBgipG2bZt': 'BZxLxHxRYaBe6bFSTDPEDiGjqvRyeBqWcEecuGEa8NMC',
    'BCpvma4MZWig38aD5WLzFF4oQ68QBH5BPNFeKKf9Ssd7': 'HnjZG8M5F97JUE7cbgUVvAghYeCCoT4YfznRZ6UnF5oE',
    'BUobfBLQfZmmHs2RsoEsB3C4hpncHqtLYYuZHqZACCTT': '7rxUqqPJhmnVuSnmWME45U5RVfk9x4vQy3KYCNhruDkw',
    'BeDYx6yNZjR1zV7dBrqoet4yNmYsBY2us1X4brRPa2H7': '3gcVWr7Bgpp2EmbuF1VjjW6djHBik1d3vqjZLw2po6os',
    'BiCJF5gsCBmzJd5w77amf3JFGhtNQU9DifVbwAT8TUbs': 'CnzmsXzfphu7KMbPCGdFZJtwYCUsptvBhqekC2cgj6cY',
    'BrgZ3MUzcnigCCVACjKmLYJn78UUTgXDs8xY52UimfaJ': '31vgw6Bvg7AtiQb8RJmdYohvVVASQ9zGmGu33AhYe6pH',
    'DA3HhWvfxLrTYdRrspqPrB9DhUCjB5FwC2JGH5TLpZeb': 'DtUKDjdh2x2fqamBN6hPgD79WvxAo6tMW4VYyDrLJ2Wt',
    'DHBw47grvJ11x9qbrrSzqa5aYzFTSazF7pcL34jqEAwr': 'HLrsS6quUFDVGcU5ndMjE1NhUMTLSJYFS2j8mdgZFYD3',
    'DPny41HgUcrMAmmGZq9BaFaHwxuNJ5GLPjHnCiNMzuE4': 'EZ8sq2FNnmqQo254irAMGNp7c6B7DPuKh22SyXAwuXSn',
    'DRwcgSYF53LmijHuMKqvtBV7CZRkTW8RPKB2G8epKiyi': 'TuD5gZJUV5WLZCYnD6oDh6Nmq1NdjWcv7HycwJeSjCU',
    'Dny5bxobT2Lqni13nQKVkDdx3wgBc9ePVmSXn7gEiqc6': 'FwsBUQwJnu8ZR6KipQzKRoCx2mJezhZyYDe2aiAQUXDL',
    'DwwBXNVPH9shkkL68AAFzHbnLYz9T5pibZn7iZN1LbPc': 'Bs54bVqsZcKc1uZ1wVd2oj9TCrSazX6Ahv1RYyXJNebi',
    'E61S6WaDtUoqzM7Zuea7x7mz6LV6HVYH1KHBzboADVSm': '7n5F6vLutwTPuVju9t4ZC22vHyJNyGbHKzaokdyWycjy',
    'EMEX8ZtAy3jLTerzRPbTXjWc27aLAaiAdcn1k3vJ4FWB': 'BpfxbcoTP4ZYKLZJ1kosXxzjMMa6ccZM723xRErgKS4Z',
    'EQMezRQNjTt54Xghm6N77jb6NJnJBCui4jWg84J6Crqd': 'HRZWwU9ozqQMZUagqWa9DfaFfmXqv69p7MXKmasJ6vkg',
    'ERbYE2BH4k7ituuLq8tBJmpNNeS1HnLsQxtn7UDyLUbd': 'Hb681PyyDgUmixkX2UVhDFnzHe3DSwvLTxQkRGbuP33K',
    'EVG7UpGgiJZUjCDeSU7zGMs1xzXwPRaCipSTxNKAUuGE': 'JB88rXUGV3D9FLLM1VvKuhzcjj6aXwSysoLqiALnZcDg',
    'EcavGkpwLqEk5kGkNivVTJgE6nQ7iahEDBrm8EoaUA4n': '5rdccr2kaiSrWf2YtjyshznL3mTW7uQ9kndDiLrczkZM',
    'EoAjsrGdajqxQjyeJiWPikD1gF9ymqHgoGzGCe71hr9b': '3t4PsWyPc1r4rjqiToQhDZ5UWLeSjt1o3SUCj8pZS8u7',
    'Et8xo3D6s5jbhr4kKuZr6XeYx7LyRtzJRdrd8rJicGRt': '8Fm99pB76gWxfHRtY9Uoxn22tL5TNStarjNEwbZNBMM8',
    'FEakRQjYAB7hUhmqGzpDVgUU2yHgjwY3PCTFYVwwxX5d': '7PeYxZpM2dpc4RRDQovexMJ6tkSVLWtRN4mbNywsU3e6',
    'FSAhu1RLWmDUuM4HTcknKaEGt7szyEp4gVMGJ8FRFYUQ': 'FAwvEGeXQVyJMrNaRLEgRzzYkU3kueweNPhhRmJyvW75',
    'FsRJJcBPHgHJbpD4txWqs3G799NYuCp87u6VvE3mEu5v': '5cgL1RvfQMWkTDp2sY7TDrqJXDw8GLQ6eHLySWYVGn3M',
    'GMGm82jMiMCVQZfnHcD96b8YF8BXvLHteKhEaj3fZjDe': 'U1h9yhtpZgZsgVzMZe1iSpa6DSTBkSH89Egt59MXRYe',
    'GvEMgNT6GKiYTvg7TskDio6RKzQdCuhwmH55tVCLaJTe': '4rXteUmbxiXvgLqP14eQwtqkLyVNXVCBHnXyLQ9vZkSh',
    'Hj3avy8d4k1skU3aScok7VWxEQSw6Bchuu5C9oV6vNz5': 'AXanCP4dJHtWd7zY4X7nwxN5t5Gysfy2uG3XTxSmXdaB',
    'HkYgx9tzp6uj5RUiYLLZgXiYVfVfDGkmUCNyAcBBqiR8': '2jJBxobEJguj9nnFCHr2iXxjELUYt7ziW9pv8JGviJ66',
    'JA9ZdVGs63Sw2TkoQ7BBjXaLGswcYmuvK2gLftaxX86x': 'GSNzEUkyC6w24oSwjAWyYFyVLrLTjDSuSHzUyuaTJVnH',
    'pNMLnyyhvAwEAEBcDN41EGYh2B1kfyEsxXS6JrXwdik': '5H2KtbPuQahqCVBz3xc5CYVM3yfLqtM3njBJSzJxCTQU',
}


def strategy_address(vault: str) -> str:
    return find_program_address([b'strategy', base58.b58decode(vault)], PROGRAM)[0]


@attr.s(auto_attribs=True, frozen=True, slots=True)
class VaultState:
    lp_supply: int
    lp_mint: str
    principal_mint: str
    deposits_enabled: bool


@attr.s(auto_attribs=True, frozen=True, slots=True)
class StrategyState:
    principal_mint: str
    lender: str
    originations_enabled: bool
    interest_per_second: Decimal
    last_accrued: int
    nav: int  # token balance + external yield + deployed + outstanding interest


def decode_vault(account) -> VaultState:
    expect(account, VAULT_DISC, VAULT_SIZE)
    r = Reader(account.data, 73)
    return VaultState(
        lp_supply=r.u64(),
        lp_mint=r.pubkey(),
        principal_mint=r.pubkey(),
        deposits_enabled=r.skip(8).bool(),
    )


def decode_strategy(account) -> StrategyState:
    expect(account, STRATEGY_DISC, STRATEGY_SIZE)
    r = Reader(account.data, 42)
    principal_mint, lender = r.pubkey(), r.pubkey()
    originations_enabled = r.bool()
    interest_per_second = pod_decimal_1e18(r.skip(1).bytes(24))
    last_accrued = r.u64()
    token_balance = r.skip(8).u64()
    nav = token_balance + sum(r.at(o).u64() for o in (188, 196, 204))
    return StrategyState(
        principal_mint=principal_mint,
        lender=lender,
        originations_enabled=originations_enabled,
        interest_per_second=interest_per_second,
        last_accrued=last_accrued,
        nav=nav,
    )


def vault_nav(strategy: StrategyState, now: datetime, project: bool) -> Decimal:
    """NAV with interest accrued since the last on-chain update (else ~5e-5 low)."""
    if not project:
        return Decimal(strategy.nav)
    elapsed = max(0, int(now.timestamp()) - strategy.last_accrued)
    return strategy.nav + strategy.interest_per_second * elapsed


class LoopscaleDecoder(Decoder):
    protocol = Protocol.from_api(
        protocol_id='sol_loopscale',
        chain='sol',
        name='Loopscale',
        user_deposit=0,
        site_url='https://app.loopscale.com',
        has_supported_portfolio=True,
    )
    program_ids = (PROGRAM,)

    def claims_mint(self, mint, info):
        return mint in LP_MINT_VAULTS

    def fetch(self, rpc, owner, ctx):
        # No dataSize filter: a grown layout must fail in parse, not vanish.
        stakes = rpc.get_program_accounts(
            PROGRAM, [memcmp(0, STAKE_DISC), memcmp(73, owner)]
        )
        held = wallet_lp(owner, ctx)
        if not stakes and not held:
            return {}
        vaults = {Reader(s.data, 8).pubkey() for s in stakes}
        if new := vaults - set(LP_MINT_VAULTS.values()):
            logger.warning('Loopscale vaults missing in LP_MINT_VAULTS: %s', new)
        vaults |= {LP_MINT_VAULTS[Reader(a.data).pubkey()] for a in held}
        wanted = [ADMIN_STATE] + sorted(
            pk for v in vaults for pk in (v, strategy_address(v))
        )
        missing = [pk for pk in wanted if pk not in ctx.shared]
        if missing:
            for pk, account in rpc.get_multiple_accounts(missing).items():
                if account is None:
                    raise DecoderLayoutError(f'Loopscale account {pk} not found')
                ctx.shared[pk] = account
        return {a.pubkey: a for a in stakes + held}

    def parse(self, owner, accounts, ctx):
        lp: dict[str, list[int]] = {}  # vault -> [staked LP, wallet LP]
        for account in accounts.values():
            if account.owner in TOKEN_PROGRAMS:
                r = Reader(account.data)
                vault, user, i = LP_MINT_VAULTS[r.pubkey()], r.pubkey(), 1
            else:
                expect(account, STAKE_DISC, STAKE_SIZE)
                r = Reader(account.data, 8)
                vault, user, i = r.pubkey(), r.at(73).pubkey(), 0
            if user != owner:
                raise DecoderLayoutError(f'{account.pubkey}: LP owner != {owner}')
            lp.setdefault(vault, [0, 0])[i] += r.u64()

        if not any(sum(v) for v in lp.values()):
            return []
        admin = ctx.shared[ADMIN_STATE]
        expect(admin, ADMIN_DISC, ADMIN_SIZE)
        frozen = Reader(admin.data, 104).bool()

        pools = []
        for vault_pk, (staked, held) in sorted(lp.items()):
            if not staked + held:
                continue
            vault = decode_vault(ctx.shared[vault_pk])
            strategy = decode_strategy(ctx.shared[strategy_address(vault_pk)])
            if (strategy.lender, strategy.principal_mint) != (
                vault_pk,
                vault.principal_mint,
            ):
                raise DecoderLayoutError(f'{vault_pk}: strategy does not match vault')
            if held and LP_MINT_VAULTS.get(vault.lp_mint) != vault_pk:
                raise DecoderLayoutError(f'{vault_pk}: LP mint does not match vault')
            if not vault.lp_supply:
                raise DecoderLayoutError(f'{vault_pk}: LP held but lp_supply 0')

            project = not frozen and strategy.originations_enabled
            nav = vault_nav(strategy, ctx.now, project)
            amount = int((staked + held) * nav / vault.lp_supply)
            if amount <= 0:
                continue
            flags = {
                'protocol_frozen': frozen,
                'deposits_enabled': vault.deposits_enabled,
                'originations_enabled': strategy.originations_enabled,
                'interest_projected': project,
            }
            balance = item(vault.principal_mint, amount, AssetType.DEPOSITED, ctx)
            balance = attr.evolve(
                balance,
                raw={
                    **balance.raw,
                    'vault': vault_pk,
                    'lp': str(staked),
                    'wallet_lp': str(held),
                    **flags,
                },
            )
            name = 'Lending Vault' + (' (protocol frozen)' if frozen else '')
            pools.append(make_pool(self.protocol, vault_pk, name, [balance]))
        return pools


def wallet_lp(owner: str, ctx) -> list[RawAccount]:
    """Wallet LP token accounts as their SPL layout prefix (mint, owner, amount),
    so parse needs no token-account read."""
    out = []
    for a in ctx.token_accounts(owner):
        info = a['account']['data']['parsed']['info']
        amount = int(info['tokenAmount']['amount'])
        if info['mint'] in LP_MINT_VAULTS and amount:
            data = b''.join(base58.b58decode(info[k]) for k in ('mint', 'owner'))
            data += amount.to_bytes(8, 'little')
            out.append(RawAccount(a['pubkey'], a['account']['owner'], data, 0))
    return out
