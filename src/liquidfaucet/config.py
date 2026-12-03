"""All settings of the faucet.

The key, the calling site's token and the node's address come from the environment, and a missing one stops the start.
The faucet runs on a test network only; any other network stops the start. The limits are constants in this module.
"""

from __future__ import annotations

import os
import re

TOKEN_HEADER = "x-liquid-token"  # noqa: S105 - a header's name
REQUEST_SECONDS = 10.0
# One drip is 100 coins of the chain's native coin (18 decimals). A member gets one a day, an address gets one a day,
# and the faucet gives at most DRIPS_PER_DAY a day in total, whatever its balance. Fund it with far less than the
# bonded stake, so faucet coin can never add up to a meaningful share of it.
DRIP = 100 * 10**18
MEMBER_DRIPS_PER_DAY = 1
ADDRESS_DRIPS_PER_DAY = 1
DRIPS_PER_DAY = 200
# Native coin the faucet keeps back for its own gas.
KEEP = 10 * 10**18
# Test tokens, minted by the TokenFaucet contract when this faucet's key calls it. One drip of a token is
# 1/TOKEN_DRIP_SHARE of that token's daily cap on chain. A member and an address get one of each token a day, and all
# members together get TOKEN_DRIPS_PER_DAY of a token (which is the contract's cap).
TOKEN_DRIP_SHARE = 20
TOKEN_MEMBER_DRIPS_PER_DAY = 1
TOKEN_ADDRESS_DRIPS_PER_DAY = 1
TOKEN_DRIPS_PER_DAY = 20
# Twice the gas of the most expensive drip measured on chain (a token's first drip to an address that never held it:
# 121,649).
TOKEN_DRIP_GAS = 250_000
# A token drip request gets TOKEN_REQUEST_SECONDS in total (the calling site gives up at 30): waiting for the lock,
# every node call (each gets only what is left) and at most TOKEN_RECEIPT_SECONDS waiting for the receipt.
TOKEN_REQUEST_SECONDS = 24.0
TOKEN_RECEIPT_SECONDS = 12.0
# A drip is recorded and sent only if at least this much of the request's time is left for the send. A send cut short
# would leave a drip counted that may never have gone out.
TOKEN_SEND_SECONDS = 5.0
# The status endpoint reads the tokens within this time (the native coin's status is answered regardless).
TOKEN_STATUS_READ_SECONDS = 8.0
# The token list is read when the faucet starts, and again every TOKEN_LIST_RETRY_SECONDS until that succeeds.
TOKEN_LIST_RETRY_SECONDS = 30
# The status of each token is cached this long (a drip clears the cache).
TOKEN_STATUS_SECONDS = 10
# An unconfirmed token drip whose nonce another transaction used is dropped only if it still has no receipt this long
# after that was first seen. A receipt the node indexes late does not mean the drip never happened.
GONE_SECONDS = 60
# At most this many unconfirmed rows of a token (the oldest from the last day) are checked again per request, within
# TIDY_SECONDS of the request's time.
TIDY_ROWS = 5
TIDY_SECONDS = 5.0
# Before such a row is dropped, the TokenFaucet's Dripped logs are read from its block onward, this many blocks per
# query (the node's own limit).
LOG_SPAN = 2000
# An unconfirmed token drip whose nonce is still not reached this long after it was sent is logged, since a nonce gap
# stalls every later transaction from the faucet.
STUCK_SECONDS = 600
# How long a drip waits for its receipt before answering (the transfer goes ahead either way).
RECEIPT_SECONDS = 20
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
KEY = re.compile(r"0x[0-9a-fA-F]{64}")
MEMBER = re.compile(r"[A-Za-z0-9:_-]{1,64}")


class ConfigError(RuntimeError):
    """A setting is missing or malformed. Its message names the setting, never a secret's value."""


def required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} must be set")
    return value


def port() -> int:
    return int(required("LIQUIDFAUCET_PORT"))


# How long a kept-open connection may sit idle before the faucet closes it. This must be longer than the caller keeps
# an idle connection (httpx's default is 5 s), so the two sides never close at the same moment; when they did between
# two other services, requests failed now and then with "RemoteProtocolError".
KEEP_ALIVE_SECONDS = 15


def token() -> str:
    """The shared token the calling site sends; only that site may use the faucet."""
    value = required("LIQUIDFAUCET_TOKEN")
    if len(value) < 32:
        raise ConfigError("LIQUIDFAUCET_TOKEN must be at least 32 characters")
    return value


def key() -> bytes:
    """The faucet's own key (a test network account that holds the faucet's coin)."""
    value = required("LIQUIDFAUCET_KEY")
    if not KEY.fullmatch(value):
        raise ConfigError("LIQUIDFAUCET_KEY must be 0x and 64 hex digits")
    return bytes.fromhex(value[2:])


def network() -> str:
    value = required("LIQUIDFAUCET_NETWORK")
    if value != "testnet":
        raise ConfigError("the faucet runs on the test network only")
    return value


def chain_id() -> int:
    return int(required("LIQUIDFAUCET_CHAIN_ID"))


def evm_url() -> str:
    """The node's EVM JSON-RPC URL (keep it on a private network)."""
    return required("LIQUIDFAUCET_EVM")


def db_path() -> str:
    return required("LIQUIDFAUCET_DB")


def token_faucet() -> str | None:
    """The TokenFaucet contract that mints the test tokens (a public address, not a secret). If it is not set, the
    faucet gives the native coin only. If it is set but malformed, the start stops."""
    value = os.environ.get("LIQUIDFAUCET_TOKEN_FAUCET", "").strip()
    if not value:
        return None
    if not ADDRESS.fullmatch(value):
        raise ConfigError("LIQUIDFAUCET_TOKEN_FAUCET must be 0x and 40 hex digits")
    return value.lower()
