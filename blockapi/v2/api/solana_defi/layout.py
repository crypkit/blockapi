from decimal import Decimal

import base58

from blockapi.v2.api.solana_defi.base import DecoderLayoutError


class Reader:
    """Sequential little-endian reader; reading past the end is a layout error."""

    def __init__(self, data: bytes, offset: int = 0):
        self.data = data
        self.offset = offset

    def bytes(self, n: int) -> bytes:
        end = self.offset + n
        if end > len(self.data):
            raise DecoderLayoutError(
                f'read {n} bytes at {self.offset} past end {len(self.data)}'
            )
        out = self.data[self.offset : end]
        self.offset = end
        return out

    def _int(self, n: int, signed: bool = False) -> int:
        return int.from_bytes(self.bytes(n), 'little', signed=signed)

    def u8(self) -> int:
        return self._int(1)

    def u16(self) -> int:
        return self._int(2)

    def u32(self) -> int:
        return self._int(4)

    def u64(self) -> int:
        return self._int(8)

    def u128(self) -> int:
        return self._int(16)

    def i32(self) -> int:
        return self._int(4, signed=True)

    def i64(self) -> int:
        return self._int(8, signed=True)

    def bool(self) -> bool:
        value = self.u8()
        if value > 1:
            raise DecoderLayoutError(f'bool byte {value} at {self.offset - 1}')
        return value == 1

    def pubkey(self) -> str:
        return base58.b58encode(self.bytes(32)).decode()

    def skip(self, n: int) -> 'Reader':
        self.bytes(n)
        return self

    def at(self, offset: int) -> 'Reader':
        self.offset = offset
        return self


def fraction_u68f60(raw: int) -> Decimal:
    """Kamino `Sf`/BigFraction: integer with 60 fractional bits."""
    return Decimal(raw) / (1 << 60)


def pod_decimal_1e18(data: bytes) -> Decimal:
    """Loopscale PodDecimal: 24-byte little-endian integer scaled by 1e18."""
    if len(data) != 24:
        raise DecoderLayoutError(f'PodDecimal needs 24 bytes, got {len(data)}')
    return Decimal(int.from_bytes(data, 'little')) / 10**18
