import base58
import pytest

from blockapi.v2.api.solana_defi.pda import (
    anchor_discriminator,
    associated_token_address,
    create_with_seed,
    find_program_address,
)

# Public on-chain vectors (Jupiter Locked Voter), found through the program.
VOTER = 'voTpe3tHQ7AjQHMapgSue2HJFAh2cGsdokqN3XqmVSj'
LOCKER = 'CVMdMd79no569tjc5Sq7kzz8isbfCcFyBS5TLGsrZ5dN'
OWNER = 'gCr8vd8Dtc2QsumFZf21EdeqA6zmKRSd994aSBE3nDF'
ESCROW = '82q8SMBk9y6cMG7K85Jb3SoQQ9mmfXWSa7ReKDkp73K7'
ESCROW_JUP_ATA = 'AE6Woq1H82R64hfTm38U9Qdqv7oHALhxmZMZkt932HoL'
JUP_MINT = 'JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN'
TOKEN_PROGRAM = 'TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA'
VOTER_IDL_ACCOUNT = 'k5XMAWnYZZQUNoz7hgky35uuGu1vYmqkPx11arNMy2X'


def test_find_program_address_escrow():
    seeds = [b'Escrow', base58.b58decode(LOCKER), base58.b58decode(OWNER)]
    assert find_program_address(seeds, VOTER) == (ESCROW, 255)


def test_find_program_address_rejects_undecoded_pubkey_seed():
    with pytest.raises(ValueError):
        find_program_address([OWNER.encode()], VOTER)


def test_associated_token_address():
    assert associated_token_address(ESCROW, JUP_MINT, TOKEN_PROGRAM) == ESCROW_JUP_ATA


def test_create_with_seed_anchor_idl_account():
    base, _ = find_program_address([], VOTER)
    assert create_with_seed(base, 'anchor:idl', VOTER) == VOTER_IDL_ACCOUNT


def test_anchor_discriminator():
    assert base58.b58encode(anchor_discriminator('account', 'Escrow')) == b'6Kq5Q7N59ES'
