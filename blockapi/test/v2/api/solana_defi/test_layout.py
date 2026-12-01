import struct
from decimal import Decimal

import base58
import pytest

from blockapi.v2.api.solana_defi.base import DecoderLayoutError
from blockapi.v2.api.solana_defi.layout import Reader, fraction_u68f60, pod_decimal_1e18

JUP_MINT = 'JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN'


def test_reader_reads_little_endian_fields_in_sequence():
    data = (
        struct.pack('<BHIQ', 1, 2, 3, 4)
        + (5).to_bytes(16, 'little')
        + struct.pack('<iq?', -6, -7, True)
        + base58.b58decode(JUP_MINT)
    )
    r = Reader(data)
    assert [r.u8(), r.u16(), r.u32(), r.u64(), r.u128()] == [1, 2, 3, 4, 5]
    assert [r.i32(), r.i64(), r.bool()] == [-6, -7, True]
    assert r.pubkey() == JUP_MINT
    assert r.offset == len(data)


def test_reader_at_and_skip():
    data = struct.pack('<QQ', 1, 2)
    assert Reader(data).skip(8).u64() == 2
    assert Reader(data, 8).at(0).u64() == 1


def test_reader_past_end_is_layout_error():
    with pytest.raises(DecoderLayoutError):
        Reader(b'\x00' * 7).u64()


def test_reader_invalid_bool_is_layout_error():
    with pytest.raises(DecoderLayoutError):
        Reader(b'\x02').bool()


def test_fraction_u68f60():
    assert fraction_u68f60(1 << 60) == 1
    assert fraction_u68f60(3 << 59) == Decimal('1.5')
    assert fraction_u68f60(0) == 0


def test_pod_decimal_1e18():
    assert pod_decimal_1e18((25 * 10**17).to_bytes(24, 'little')) == Decimal('2.5')
    with pytest.raises(DecoderLayoutError):
        pod_decimal_1e18(b'\x00' * 16)
