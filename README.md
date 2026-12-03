# evm-testnet-faucet

A small HTTP service that hands out test coins on an EVM test network, a little at a time, with daily limits per member,
per address and in total. It was written for the CHEON:LIQUID test network, where the website calls it on behalf of
signed-in members.

## Endpoints

Every endpoint except `/health` needs the header `x-liquid-token` with the shared token, so only the calling site can
use the faucet.

- `POST /v1/drip` with `{member, address}` sends one drip (100 of the chain's native coin) to a plain account. Each
  member and each address gets one a day, and the faucet gives at most 200 a day in total. Contracts and the faucet's
  own address are refused. The answer has the transaction hash and whether it was in a block within 20 seconds.
- `POST /v1/drip-token` with `{member, address, token}` sends one drip of a listed test token, minted by a TokenFaucet
  contract when this faucet's key calls it. One drip is 1/20 of the token's daily cap on chain. Each member and each
  address gets one of each token a day (counted apart from the native coin), and all members together get at most 20
  of a token a day. Before sending, the faucet checks that it is still the contract's dripper and simulates the drip,
  which fails while the contract is stopped, when the cap is used up or before the token is seeded. It then subtracts
  its own drips that are not yet in a block from what the chain says is left. A drip that reverts on chain is not
  counted.
- `GET /v1/status` returns the faucet's address and balance, the drip size, the drips left today, and each token with
  its drip size and the amount available now.
- `GET /health` returns `{"ok": true}` to anyone.

Limits are counted over a rolling 24 hours from a SQLite table with one row per drip. A drip is recorded before it is
sent. If the node does not answer the send, the drip still counts, because the node may have taken it; a lost answer
can only make the faucet give less. If the node refuses the send, the record is removed.

## Signing

The faucet signs legacy EIP-155 transactions itself: RLP encoding in `signer.py`, signatures from libsecp256k1 through
coincurve, checked against the example in EIP-155. It signs two kinds of transaction: a value transfer with no data, and
a TokenFaucet `drip` call with no value whose call data is built from its three arguments. No other code path signs
anything.

## The TokenFaucet contract it expects

The contract is in the separate `token-faucet-contracts` repository. The faucet uses:

- `dripper() returns (address)`, which must equal the faucet's own address
- `count() returns (uint256)` and `tokenAt(uint256) returns (address)`, the list of tokens
- `capOf(address) returns (uint256)` and `left(address) returns (uint256)`, a token's daily cap and what may be minted
  now
- `drip(address token, address to, uint256 amount)`
- errors `OverCap(uint256,uint256)` and `NotSeeded()`
- event `Dripped(address indexed token, address indexed to, uint256 amount)`

Each token must answer `symbol()`.

## Configuration

| Variable | Meaning |
| --- | --- |
| `LIQUIDFAUCET_KEY` | the faucet account's private key, `0x` and 64 hex digits |
| `LIQUIDFAUCET_TOKEN` | the shared token the calling site sends, at least 32 characters |
| `LIQUIDFAUCET_NETWORK` | must be `testnet`; anything else stops the start |
| `LIQUIDFAUCET_CHAIN_ID` | the chain ID used in signatures |
| `LIQUIDFAUCET_EVM` | the node's EVM JSON-RPC URL |
| `LIQUIDFAUCET_DB` | path of the SQLite file |
| `LIQUIDFAUCET_PORT` | the port to listen on |
| `LIQUIDFAUCET_TOKEN_FAUCET` | optional TokenFaucet address; without it the faucet gives the native coin only |

A missing or malformed setting stops the start. The token list is read at start and again every 30 seconds until that
succeeds. The faucet can only give what you send to its address, so fund it with far less than the network's bonded
stake.

## Running

```sh
pip install -e .
python -m liquidfaucet
```

Keep the port on a private address that only the calling site can reach. The `Dockerfile` builds an image that runs as
an unprivileged user under tini.

## Checks

```sh
pip install -e ".[dev]"
ruff check .
pytest
```
