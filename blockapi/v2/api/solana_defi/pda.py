import hashlib

import base58

_P = 2**255 - 19
_D = -121665 * pow(121666, _P - 2, _P) % _P


def _on_curve(key: bytes) -> bool:
    """ed25519 point decompression check; PDAs must be off the curve."""
    y = int.from_bytes(key, 'little') & ((1 << 255) - 1)
    if y >= _P:
        return False
    u = (y * y - 1) % _P
    v = (_D * y * y + 1) % _P
    x2 = u * pow(v, _P - 2, _P) % _P
    return x2 == 0 or pow(x2, (_P - 1) // 2, _P) == 1


def _b58(data: bytes) -> str:
    return base58.b58encode(data).decode()


def find_program_address(seeds: list[bytes], program: str) -> tuple[str, int]:
    if len(seeds) > 16 or any(len(s) > 32 for s in seeds):
        raise ValueError('max 16 seeds of max 32 bytes (pass pubkeys decoded)')
    prog = base58.b58decode(program)
    for bump in range(255, -1, -1):
        h = hashlib.sha256(
            b''.join(seeds) + bytes([bump]) + prog + b'ProgramDerivedAddress'
        ).digest()
        if not _on_curve(h):
            return _b58(h), bump
    raise ValueError('no program address found')


def create_with_seed(base: str, seed: str, program: str) -> str:
    return _b58(
        hashlib.sha256(
            base58.b58decode(base) + seed.encode() + base58.b58decode(program)
        ).digest()
    )


def anchor_discriminator(kind: str, name: str) -> bytes:
    """kind is 'account' or 'global' (instructions)."""
    return hashlib.sha256(f'{kind}:{name}'.encode()).digest()[:8]


ASSOCIATED_TOKEN_PROGRAM_ID = 'ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL'


def associated_token_address(owner: str, mint: str, token_program: str) -> str:
    return find_program_address(
        [
            base58.b58decode(owner),
            base58.b58decode(token_program),
            base58.b58decode(mint),
        ],
        ASSOCIATED_TOKEN_PROGRAM_ID,
    )[0]
