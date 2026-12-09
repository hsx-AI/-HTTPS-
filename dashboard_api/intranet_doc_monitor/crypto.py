"""Reproduce edoc2 passport encryptData (DES then 3DES, UTF-16BE zero padding)."""
from __future__ import annotations

from Crypto.Cipher import DES, DES3

# Algorithm constant from the site script — not a user credential.
SEED = 'macrowing'


def _utf16be_zero_pad(text: str) -> bytes:
    """Encode like JavaScript charCodeAt big-endian pairs; pad with zeros to 8-byte blocks.

    When the encoded length is already aligned, do not append an extra block.
    """
    data = text.encode('utf-16-be')
    rem = len(data) % 8
    if rem:
        data += b'\x00' * (8 - rem)
    return data


def intermediate_key_hex(seed: str = SEED) -> str:
    """DES-ECB encrypt UTF-16BE(seed) with the first 8 ASCII bytes of seed; lowercase hex."""
    key = seed.encode('ascii')[:8]
    cipher = DES.new(key, DES.MODE_ECB)
    return cipher.encrypt(_utf16be_zero_pad(seed)).hex()


def encrypt_data(value: str, seed: str = SEED) -> str:
    """Match site encryptData: empty in → empty out; otherwise 3DES-ECB hex ciphertext."""
    if value == '':
        return ''
    key_material = intermediate_key_hex(seed)
    key24 = key_material[:24].encode('ascii')
    cipher = DES3.new(key24, DES3.MODE_ECB)
    return cipher.encrypt(_utf16be_zero_pad(value)).hex()
