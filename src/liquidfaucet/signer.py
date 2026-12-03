"""Signing the faucet's transactions: legacy (EIP-155) transactions, RLP-encoded here and signed with libsecp256k1
(coincurve), with no general-purpose wallet library between the key and what gets signed.

The faucet signs two kinds of transaction: a value transfer to an account with no data (sign_transfer), and a call to
the TokenFaucet contract's drip(token, to, amount) with no value (sign_drip, or sign_call with drip_data). The call data
is built here from those three arguments, so no signed byte comes from outside. All of them go through _sign, which
nothing outside this module calls. The key never leaves the caller and is never formatted into text.
"""

from __future__ import annotations

import coincurve
from Crypto.Hash import keccak

TRANSFER_GAS = 21_000
# Selector of drip(address,address,uint256).
DRIP_SELECTOR = bytes.fromhex("7f7915a7")


def keccak256(data: bytes) -> bytes:
    h = keccak.new(digest_bits=256)
    h.update(data)
    return h.digest()


def _length(n: int, offset: int) -> bytes:
    if n < 56:
        return bytes([offset + n])
    size = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([offset + 55 + len(size)]) + size


def rlp_bytes(value: bytes) -> bytes:
    if len(value) == 1 and value[0] < 0x80:
        return value
    return _length(len(value), 0x80) + value


def rlp_int(value: int) -> bytes:
    if value < 0:
        raise ValueError("RLP integers are not negative")
    return rlp_bytes(b"" if value == 0 else value.to_bytes((value.bit_length() + 7) // 8, "big"))


def rlp_list(items: list[bytes]) -> bytes:
    payload = b"".join(items)
    return _length(len(payload), 0xC0) + payload


def address_of(key: bytes) -> str:
    """The account address of a secp256k1 private key: the last 20 bytes of the keccak of its public key."""
    public = coincurve.PrivateKey(key).public_key.format(compressed=False)[1:]
    return "0x" + keccak256(public)[-20:].hex()


def _address(value: str) -> bytes:
    if not isinstance(value, str) or len(value) != 42 or not value.startswith("0x"):
        raise ValueError("not an address")
    raw = bytes.fromhex(value[2:])
    if len(raw) != 20:
        raise ValueError("not an address")
    return raw


def _sign(key: bytes, chain_id: int, fields: list[bytes]) -> bytes:
    """The six fields (nonce, gas price, gas, to, value, data) signed under EIP-155; the raw transaction."""
    unsigned = rlp_list(fields + [rlp_int(chain_id), rlp_int(0), rlp_int(0)])
    signature = coincurve.PrivateKey(key).sign_recoverable(keccak256(unsigned), hasher=None)
    r = int.from_bytes(signature[:32], "big")
    s = int.from_bytes(signature[32:64], "big")
    v = signature[64] + 35 + 2 * chain_id
    return rlp_list(fields + [rlp_int(v), rlp_int(r), rlp_int(s)])


def sign_transfer(
    key: bytes, chain_id: int, nonce: int, gas_price: int, to: str, value: int, gas: int = TRANSFER_GAS
) -> bytes:
    """A signed EIP-155 transaction sending `value` to `to` (no data). Returns the raw transaction."""
    recipient = _address(to)
    fields = [rlp_int(nonce), rlp_int(gas_price), rlp_int(gas), rlp_bytes(recipient), rlp_int(value), rlp_bytes(b"")]
    return _sign(key, chain_id, fields)


def drip_data(token: str, to: str, amount: int) -> bytes:
    """drip(token, to, amount)'s call data: the selector, then two addresses and the amount as 32-byte words."""
    if not isinstance(amount, int) or not 0 < amount < 2**256:
        raise ValueError("an amount above zero and below 2^256")
    return DRIP_SELECTOR + bytes(12) + _address(token) + bytes(12) + _address(to) + amount.to_bytes(32, "big")


def sign_drip(
    key: bytes, chain_id: int, nonce: int, gas_price: int, token_faucet: str, token: str, to: str, amount: int, gas: int
) -> bytes:
    """A signed EIP-155 transaction calling TokenFaucet.drip(token, to, amount) on `token_faucet`, with no value."""
    data = drip_data(token, to, amount)
    fields = [rlp_int(nonce), rlp_int(gas_price), rlp_int(gas), rlp_bytes(_address(token_faucet)), rlp_int(0),
              rlp_bytes(data)]
    return _sign(key, chain_id, fields)



def sign_call(key: bytes, chain_id: int, nonce: int, gas_price: int, to: str, data: bytes, gas: int) -> bytes:
    """A signed EIP-155 transaction calling `to` with `data` and no value."""
    fields = [rlp_int(nonce), rlp_int(gas_price), rlp_int(gas), rlp_bytes(_address(to)), rlp_int(0), rlp_bytes(data)]
    return _sign(key, chain_id, fields)
