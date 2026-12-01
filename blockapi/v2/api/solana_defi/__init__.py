"""Solana DeFi positions read straight from program accounts (stdlib + base58).

Adding a protocol:
1. Write `protocols/<name>.py` with a `Decoder` subclass: set `protocol`
   (`Protocol.from_api(protocol_id='sol_<name>', chain='sol', ...)`) and
   `program_ids`; `fetch` reads accounts via `SolanaRpc` (gPA filters always
   include the discriminator `memcmp(0, ...)`, never `data_size` alone) and puts
   shared ones in `ctx.shared`; `parse` decodes with `layout.Reader` and returns
   `make_pool(...)` built from `item(...)`.
   - Accounts derivable from the owner go in `pdas(owner, ctx)`; the API reads
     every decoder's PDAs in one call and `fetch` finds them in `ctx.pda_accounts`.
   - Wallet token accounts: `ctx.token_accounts(owner)` (shared with the wallet
     fetch). Mint data: `ctx.mints([...])` -> `MintInfo` (decimals, token program,
     mint authority, ScaledUiAmount multiplier), one batched read.
   - Receipt tokens the decoder converts (LP, kTokens, vault shares): return True
     from `claims_mint(mint, info)`; `SolanaApi` then drops them from the wallet.
2. Call `expect(account, disc, size)` on every account; never return [] on errors.
3. Record public-wallet RPC responses to `test/v2/api/solana_defi/data/<name>/`
   and replay them with the `solana_rpc_replay` fixture.
4. Register the decoder instance in `DECODERS` below.

Failure contract (chaingate / accounts_interface):
- A decoder that raises in `pdas`, `fetch` or `parse` is logged at ERROR and
  skipped; the other decoders' pools are still returned. Its `protocol_id` is
  listed in `ParseResult.incomplete_projects` (fetch-time failures are carried
  to parse in `FetchResult.data['incomplete']`, {protocol_id: error}).
- The backend must keep, not close, the sources of an incomplete protocol. Pool
  source ids are `safe_file_name(f'{protocol_id}:{pool_id}')`, so the prefix to
  preserve is `safe_file_name(f'{protocol_id}:')`, e.g. `sol_kamino-`.
- Only when every decoder failed does fetch or parse raise (whole-fetch failure).
"""

from blockapi.v2.api.solana import SolanaApi
from blockapi.v2.api.solana_defi.api import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import Decoder
from blockapi.v2.api.solana_defi.protocols.deriverse import DeriverseDecoder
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
]

SolanaDefiApi.decoders = DECODERS
SolanaApi.receipt_decoders = [
    d for d in DECODERS if type(d).claims_mint is not Decoder.claims_mint
]
