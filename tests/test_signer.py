from pathlib import Path

import coincurve
import pytest

from liquidfaucet import signer

# EIP-155's own example: the key 0x46...46 signs nonce 9, 20 gwei, 21,000 gas, 1 ether to 0x35...35 on chain 1.
EXAMPLE_KEY = bytes.fromhex("46" * 32)
EXAMPLE_RAW = (
    "f86c098504a817c800825208943535353535353535353535353535353535353535880de0b6b3a7640000"
    "8025a028ef61340bd939bc2195fe537567866003e1a15d3c71ff63e1590620aa636276a067cbe9d8997f761aecb703304b3800ccf555c9f3dc6"
    "4214b297fb1966a3b6d83"
)


def test_the_signature_is_eip155s_own_example():
    raw = signer.sign_transfer(EXAMPLE_KEY, 1, 9, 20 * 10**9, "0x" + "35" * 20, 10**18)
    assert raw.hex() == EXAMPLE_RAW


def test_the_address_of_a_key():
    assert signer.address_of(EXAMPLE_KEY) == "0x9d8a62f656a8d1615c1294fd71e9cfb3e4855a4f"


def test_rlp_of_the_edges():
    assert signer.rlp_int(0) == b"\x80"
    assert signer.rlp_int(0x7F) == b"\x7f"
    assert signer.rlp_int(0x80) == b"\x81\x80"
    assert signer.rlp_bytes(b"a" * 56)[:2] == b"\xb8\x38"
    assert signer.rlp_list([]) == b"\xc0"


def test_the_chain_id_is_in_v():
    raw = signer.sign_transfer(EXAMPLE_KEY, 26112, 0, 10**9, "0x" + "35" * 20, 1)
    # v = recovery id + 35 + 2 * chain id: 52259 or 52260, RLP-encoded as two bytes after 0x82.
    assert b"\x82\xcc\x23" in raw or b"\x82\xcc\x24" in raw


# The token drip: TokenFaucet.drip(token, to, amount) on the faucet contract, with no value.
TF = "0x" + "fa" * 20
BTC = "0x" + "b1" * 20
ALICE = "0x" + "aa" * 20


def rlp_items(raw: bytes) -> list[bytes]:
    """The items of an RLP list of byte strings (a signed legacy transaction)."""
    first = raw[0]
    if first >= 0xF8:
        size = first - 0xF7
        payload = raw[1 + size:1 + size + int.from_bytes(raw[1:1 + size], "big")]
    else:
        payload = raw[1:1 + first - 0xC0]
    items, i = [], 0
    while i < len(payload):
        b = payload[i]
        if b < 0x80:
            items.append(payload[i:i + 1])
            i += 1
        elif b <= 0xB7:
            items.append(payload[i + 1:i + 1 + b - 0x80])
            i += 1 + b - 0x80
        else:
            size = b - 0xB7
            length = int.from_bytes(payload[i + 1:i + 1 + size], "big")
            items.append(payload[i + 1 + size:i + 1 + size + length])
            i += 1 + size + length
    return items


def test_the_drip_selector_is_the_fixed_one():
    # cast sig "drip(address,address,uint256)"
    assert signer.DRIP_SELECTOR.hex() == "7f7915a7"
    data = signer.drip_data(BTC, ALICE, 5)
    assert data == bytes.fromhex("7f7915a7" + "00" * 12 + "b1" * 20 + "00" * 12 + "aa" * 20 + f"{5:064x}")


def test_a_drip_is_signed_by_the_key_to_the_token_faucet_with_no_value():
    raw = signer.sign_drip(EXAMPLE_KEY, 26112, 3, 10**9, TF, BTC, ALICE, 7 * 10**18, 250_000)
    items = rlp_items(raw)
    nonce, price, gas, to, value, data, v, r, s = items
    assert nonce == b"\x03" and int.from_bytes(gas, "big") == 250_000
    assert to == bytes.fromhex("fa" * 20) and value == b"" and data == signer.drip_data(BTC, ALICE, 7 * 10**18)
    unsigned = signer.rlp_list([signer.rlp_bytes(x) for x in items[:6]] + [signer.rlp_int(26112), signer.rlp_int(0),
                                                                            signer.rlp_int(0)])
    recovery = int.from_bytes(v, "big") - 35 - 2 * 26112
    signature = r.rjust(32, b"\0") + s.rjust(32, b"\0") + bytes([recovery])
    public = coincurve.PublicKey.from_signature_and_message(signature, signer.keccak256(unsigned), hasher=None)
    assert "0x" + signer.keccak256(public.format(compressed=False)[1:])[-20:].hex() == signer.address_of(EXAMPLE_KEY)


def test_a_drip_refuses_what_it_cannot_encode():
    for amount in (0, -1, 2**256):
        with pytest.raises(ValueError):
            signer.drip_data(BTC, ALICE, amount)
    for address in ("0x12", "aa" * 21, "0x" + "zz" * 20):
        with pytest.raises(ValueError):
            signer.sign_drip(EXAMPLE_KEY, 26112, 0, 1, address, BTC, ALICE, 1, 250_000)


def test_nothing_outside_the_signer_signs_its_own_fields():
    source = (Path(signer.__file__).parent / "web.py").read_text()
    assert "_sign(" not in source and "rlp_list" not in source
