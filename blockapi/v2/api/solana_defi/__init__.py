"""Solana DeFi positions read straight from program accounts (stdlib + base58).

Adding a protocol:
1. Write `protocols/<name>.py` with a `Decoder` subclass: set `protocol`
   (`Protocol.from_api(protocol_id='sol_<name>', chain='sol', ...)`) and
   `program_ids`; `fetch` reads accounts via `SolanaRpc` (`memcmp`/`data_size`
   filters, `pda` helpers) and puts shared ones in `ctx.shared`; `parse` decodes
   with `layout.Reader` and returns `make_pool(...)` built from `item(...)`.
2. Call `expect(account, disc, size)` on every account; never return [] on errors.
3. Record public-wallet RPC responses to `test/v2/api/solana_defi/data/<name>/`
   and replay them with the `solana_rpc_replay` fixture.
4. Register the decoder instance in `DECODERS` below.
"""

from blockapi.v2.api.solana_defi.api import SolanaDefiApi
from blockapi.v2.api.solana_defi.base import Decoder

DECODERS: list[Decoder] = []

SolanaDefiApi.decoders = DECODERS
