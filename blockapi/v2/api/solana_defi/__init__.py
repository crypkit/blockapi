"""Solana DeFi positions read straight from program accounts (stdlib + base58).

Adding a protocol:
1. Write `protocols/<name>.py` with a `Decoder` subclass: set `protocol`
   (`Protocol.from_api(protocol_id='sol_<name>', chain='sol', ...)`); `fetch`
   reads accounts via `SolanaRpc` (gPA filters always include the discriminator
   `memcmp(0, ...)`, never `data_size` alone) and puts shared ones in
   `ctx.shared`; `parse` decodes with `layout.Reader` and returns
   `make_pool(protocol, pk, name, {(mint, asset type): raw amount})`. Coins are
   set after parse, from one batched read of all mints.
   - Accounts derivable from the owner go in `pdas(owner, ctx)`; the API reads
     every decoder's PDAs in one call and `fetch` finds them in `ctx.pda_accounts`.
   - Wallet token accounts: `ctx.token_accounts(owner)`. Mint data:
     `ctx.mints([...])` -> `MintInfo`, one batched read.
   - Receipt tokens the decoder converts (LP, kTokens, vault shares): implement
     `receipt_mints(rpc, mints)`; the decoder gets the held ones from
     `self.receipts(ctx)`, and `SolanaApi(receipt_decoders=DECODERS)` drops
     exactly those from the wallet. Catalogs of program accounts (e.g. every
     reserve's kToken mint) come from `rpc.index(...)`, cached for an hour.
   - Set `always_on = True` if a wallet without positions costs no gPA.
2. Call `expect(account, disc, size)` on every account; never return [] on errors.
3. Record public-wallet RPC responses to `test/v2/api/solana_defi/data/<name>/`
   and replay them with the `solana_rpc_replay` fixture.
4. Register the decoder instance in `DECODERS` below.

Gating: `fetch_pools(address, protocols)` runs only the decoders in `protocols`,
the `always_on` ones and those whose receipts the wallet holds; None runs all.
`ParseResult.found_projects` lists the protocols that returned positions.

Failure contract (chaingate / accounts_interface):
- A decoder that raises in `pdas`, `fetch` or `parse` (also on an RPC
  invalid-params error: the address is validated first) is logged at ERROR and
  skipped; the other decoders' pools are still returned. Its `protocol_id` is
  listed in `ParseResult.incomplete_projects` (fetch-time failures are carried
  to parse in `FetchResult.data['incomplete']`, {protocol_id: error}).
- The backend must keep, not close, the sources of an incomplete protocol. Pool
  source ids are `safe_file_name(f'{protocol_id}:{pool_id}')`, so the prefix to
  preserve is `safe_file_name(f'{protocol_id}:')`, e.g. `sol_kamino-`. If funds
  move between protocols during such an outage, the move can be counted twice
  until the protocol reads again.
- Only when every decoder that ran failed does fetch or parse raise.
"""

from blockapi.v2.api.solana_defi.api import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import Decoder
from blockapi.v2.api.solana_defi.protocols.deriverse import DeriverseDecoder
from blockapi.v2.api.solana_defi.protocols.fragmetric import FragmetricDecoder
from blockapi.v2.api.solana_defi.protocols.jupiter_governance import (
    JupiterGovernanceDecoder,
)
from blockapi.v2.api.solana_defi.protocols.jupiter_limit_order import (
    JupiterLimitOrderDecoder,
)
from blockapi.v2.api.solana_defi.protocols.kamino_lend import KaminoLendDecoder
from blockapi.v2.api.solana_defi.protocols.kamino_vaults import KaminoVaultsDecoder
from blockapi.v2.api.solana_defi.protocols.loopscale import LoopscaleDecoder
from blockapi.v2.api.solana_defi.protocols.meteora_staking import MeteoraStakingDecoder
from blockapi.v2.api.solana_defi.protocols.raydium_amm import RaydiumAmmDecoder
from blockapi.v2.api.solana_defi.protocols.raydium_clmm import RaydiumClmmDecoder

DECODERS: list[Decoder] = [
    JupiterGovernanceDecoder(),
    MeteoraStakingDecoder(),
    KaminoLendDecoder(),
    KaminoVaultsDecoder(),
    LoopscaleDecoder(),
    RaydiumClmmDecoder(),
    RaydiumAmmDecoder(),
    DeriverseDecoder(),
    JupiterLimitOrderDecoder(),
    FragmetricDecoder(),
]

SolanaDefiApi.decoders = DECODERS
