"""The faucet's HTTP endpoints. Only the calling site may use them (it sends a shared token):

- POST /v1/drip sends one drip of the chain's native coin to a member's account.
- POST /v1/drip-token sends one drip of a listed test token.
- GET /v1/status says what is left.
- /health answers {"ok": true} to anyone.

Run it on a private address that only the calling site can reach.

Drips go out one at a time under a single lock, and only within the limits in config: per member, per address and in
total over the last 24 hours, and only to a plain account (an address with no contract code). Each drip is recorded,
with its transaction hash computed here, before it is sent. If the send gets no answer the record stays, because the
node may have taken the transaction anyway; a lost answer can only make the faucet give less. If the node
answers with a refusal, the record is removed. The nonce is the larger of the node's pending count and the last nonce
this faucet used plus one. When the node no longer knows that last transaction (it dropped out of the mempool), the
faucet goes back to the node's count.

A token drip is a contract call, and a call can land in a block and still revert. So a token drip also stays
unconfirmed until its receipt shows it minted. A reverted receipt removes the record (nothing was given). The next
request for the same token looks again at that token's unconfirmed drips: a receipt settles one, and so does its nonce
being used by another transaction with still no receipt GONE_SECONDS after that was first seen (then it never minted).
Unconfirmed amounts are subtracted from what the chain says is left, so two requests in one block cannot both pass. The
token list is fixed in the contract and read when the faucet starts, outside the lock.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from liquidfaucet import config
from liquidfaucet.signer import address_of, drip_data, keccak256, sign_call, sign_transfer
from liquidfaucet.store import Store

log = logging.getLogger("liquidfaucet")
NO_STORE = {"cache-control": "no-store"}
DAY = 24 * 3600
# Selectors of the TokenFaucet views and of the token's symbol(), the errors its drip reverts with, and the topic of
# its Dripped log (keccak of "Dripped(address,address,uint256)").
DRIPPER = "0x603ea03b"
COUNT = "0x06661abd"
TOKEN_AT = "0x92a91a3a"  # noqa: S105 - a selector, not a secret
CAP_OF = "0x44dfbdaf"
LEFT = "0x99bcc052"
SYMBOL = "0x95d89b41"
OVER_CAP = "0x0b7a0b9b"
NOT_SEEDED = "0x0f473f75"
DRIPPED = "0xc270497d951975bb1f1acc5d5c465b043eb35c2a4158089dc3289ed9f141150b"
MAX_TOKENS = 64
SYMBOL_FORM = re.compile(r"[A-Za-z0-9]{1,12}")


class NodeError(RuntimeError):
    """The node did not answer or refused; the message never carries the key."""


class NodeRefused(NodeError):
    """The node answered, with an error: it did not take the request (`data`: the error's data, a call's revert)."""

    def __init__(self, message: str, data: str = ""):
        super().__init__(message)
        self.data = data


class Node:
    def __init__(self, client: httpx.AsyncClient, url: str):
        self._client = client
        self._url = url
        self._id = 0

    async def rpc(self, method: str, params: list[Any]) -> Any:
        self._id += 1
        try:
            response = await self._client.post(
                self._url, json={"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
            )
            body = response.json()
        except (httpx.HTTPError, ValueError, RecursionError) as error:
            raise NodeError(f"the node did not answer {method}") from error
        if not isinstance(body, dict):
            raise NodeError(f"the node answered {method} with no JSON-RPC object")
        if "error" in body:
            error = body["error"] if isinstance(body["error"], dict) else {}
            message = str(error.get("message", ""))[:200]
            data = error.get("data")
            raise NodeRefused(f"the node refused {method}: {message}", data if isinstance(data, str) else "")
        if "result" not in body:
            raise NodeError(f"the node answered {method} with no result")
        return body["result"]


class Timed:
    """A node whose every call gets only what is left of a time budget (a request's, or a part of one): a call that
    runs out is a NodeError like no answer."""

    def __init__(self, node: Any, seconds: float):
        self._node = node
        self.end = time.monotonic() + seconds

    def left(self) -> float:
        return self.end - time.monotonic()

    def part(self, seconds: float) -> Timed:
        return Timed(self._node, min(seconds, self.left()))

    async def rpc(self, method: str, params: list[Any]) -> Any:
        try:
            return await asyncio.wait_for(self._node.rpc(method, params), max(self.left(), 0.001))
        except TimeoutError as error:
            raise NodeError(f"the node did not answer {method} in time") from error


def refuse(status: int, reason: str) -> JSONResponse:
    return JSONResponse({"error": reason}, status_code=status, headers=NO_STORE)


def outcome(receipt: Any) -> str:
    """A receipt read three ways: "done" (status 0x1), "reverted" (status 0x0: in a block, turned back), "unknown"
    (none yet, or of any other shape)."""
    if isinstance(receipt, dict):
        if receipt.get("status") == "0x1":
            return "done"
        if receipt.get("status") == "0x0":
            return "reverted"
    return "unknown"


async def eth_call(node: Any, to: str, data: str, sender: str | None = None) -> str:
    """eth_call on the latest block: the returned data as 0x-hex (a turned-back call is NodeRefused with its data)."""
    request: dict[str, str] = {"to": to, "data": data}
    if sender is not None:
        request["from"] = sender
    result = await node.rpc("eth_call", [request, "latest"])
    if not isinstance(result, str) or not result.startswith("0x"):
        raise NodeError("the node answered eth_call with no data")
    return result


def quantity(value: Any) -> int:
    """A JSON-RPC quantity (0x-hex) as an int; anything else is a NodeError."""
    if not isinstance(value, str) or not value.startswith("0x"):
        raise NodeError("the node answered no quantity")
    try:
        return int(value, 16)
    except ValueError as error:
        raise NodeError("the node answered no quantity") from error


def word(value: int | str) -> str:
    """One 32-byte ABI word as hex: an address (0x and 40 hex digits) or a whole number."""
    if isinstance(value, str):
        return value[2:].lower().rjust(64, "0")
    return f"{value:064x}"


def number(data: str) -> int:
    """A call's answer as one whole number (its first word)."""
    try:
        raw = bytes.fromhex(data[2:])
    except ValueError as error:
        raise NodeError("a call answered no hex") from error
    if len(raw) < 32:
        raise NodeError("a call answered fewer than 32 bytes")
    return int.from_bytes(raw[:32], "big")


def address_word(data: str) -> str:
    value = number(data)
    if value >> 160:
        raise NodeError("a call answered no address")
    return f"0x{value:040x}"


def text(data: str) -> str:
    """A call's answer as an ABI string."""
    try:
        raw = bytes.fromhex(data[2:])
        at = int.from_bytes(raw[0:32], "big")
        size = int.from_bytes(raw[at:at + 32], "big")
        value = raw[at + 32:at + 32 + size]
        if len(raw) < 64 or len(value) != size:
            raise ValueError("short")
        return value.decode("ascii")
    except (ValueError, UnicodeDecodeError, OverflowError) as error:
        raise NodeError("a call answered no string") from error


@dataclass(frozen=True)
class Coin:
    """A listed test token as the faucet gives it: one drip is `amount` (1/TOKEN_DRIP_SHARE of its daily cap)."""

    token: str
    symbol: str
    amount: int


async def read_tokens(node: Node, token_faucet: str) -> dict[str, Coin]:
    """The TokenFaucet's tokens, symbols and caps (fixed when the contract was deployed). All of them or none."""
    count = number(await eth_call(node, token_faucet, COUNT))
    if count > MAX_TOKENS:
        raise NodeError("more tokens than the faucet reads")
    coins: dict[str, Coin] = {}
    for index in range(count):
        token = address_word(await eth_call(node, token_faucet, TOKEN_AT + word(index)))
        symbol = text(await eth_call(node, token, SYMBOL))
        if not SYMBOL_FORM.fullmatch(symbol):
            raise NodeError("a token's symbol is not letters and digits")
        amount = number(await eth_call(node, token_faucet, CAP_OF + word(token))) // config.TOKEN_DRIP_SHARE
        if amount > 0:
            coins[token] = Coin(token, symbol, amount)
    return coins


def build(node: Node | None = None, store: Store | None = None, clock=time.time) -> Starlette:
    token = config.token()
    key = config.key()
    config.network()
    chain_id = config.chain_id()
    token_faucet = config.token_faucet()
    faucet = address_of(key)
    lock = asyncio.Lock()
    used: dict[str, Any] = {"nonce": -1, "tx": None}
    coins: dict[str, Coin] = {}
    seen: dict[str, Any] = {"at": None, "left": {}}

    async def load_tokens(node_: Node) -> None:
        """Read the token list when the faucet starts, and again every TOKEN_LIST_RETRY_SECONDS until it succeeds."""
        while True:
            try:
                coins.update(await read_tokens(node_, token_faucet))
                log.warning("the test coins' tokens are read: %d", len(coins))
                return
            except Exception as error:  # noqa: BLE001 - any failure: log it and try again later
                log.warning("the test coins' tokens could not be read (again in %ss): %s",
                            config.TOKEN_LIST_RETRY_SECONDS, error)
            await asyncio.sleep(config.TOKEN_LIST_RETRY_SECONDS)

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette):
        async with contextlib.AsyncExitStack() as stack:
            if node is not None and store is not None:
                app.state.node, app.state.store = node, store
            else:
                app.state.store = Store(config.db_path())
                stack.callback(app.state.store.close)
                client = await stack.enter_async_context(
                    httpx.AsyncClient(timeout=httpx.Timeout(config.REQUEST_SECONDS), follow_redirects=False)
                )
                app.state.node = Node(client, config.evm_url())
            reader = asyncio.create_task(load_tokens(app.state.node)) if token_faucet else None
            try:
                yield
            finally:
                if reader is not None:
                    reader.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await reader

    def allowed(request: Request) -> bool:
        given = request.headers.get(config.TOKEN_HEADER, "")
        return hmac.compare_digest(given.encode(), token.encode())

    async def next_nonce(node_: Any) -> int:
        """The larger of the node's pending nonce and the last one used plus one. Falls back to the node's when it no
        longer knows that last transaction."""
        pending = quantity(await node_.rpc("eth_getTransactionCount", [faucet, "pending"]))
        if used["tx"] and pending <= used["nonce"]:
            known = await node_.rpc("eth_getTransactionByHash", [used["tx"]])
            if not known:
                used.update(nonce=-1, tx=None)
        return max(pending, used["nonce"] + 1)

    async def latest_nonce(node_: Any) -> int:
        return quantity(await node_.rpc("eth_getTransactionCount", [faucet, "latest"]))

    async def minted(node_: Any, store_: Store, coin: Coin, row: Any) -> bool:
        """Whether the TokenFaucet logged a Dripped of this token to this address in this row's transaction.

        The logs are read from the block the drip was sent at up to the head at the time its nonce was first seen used
        (if it was ever mined, it was mined by then), in spans of LOG_SPAN blocks, which is what the node accepts in
        one query. Progress is saved, so a look that gets cut short continues next time."""
        last = row.gone_block if row.gone_block is not None else quantity(await node_.rpc("eth_blockNumber", []))
        start = row.block if row.logs_to is None else max(row.block, row.logs_to + 1)
        while start <= last:
            end = min(start + config.LOG_SPAN - 1, last)
            source, topics = token_faucet, [DRIPPED, "0x" + word(coin.token), "0x" + word(row.address)]
            logs = await node_.rpc("eth_getLogs", [{
                "address": source, "fromBlock": hex(start), "toBlock": hex(end), "topics": topics,
            }])
            if not isinstance(logs, list):
                raise NodeError("the node answered eth_getLogs with no list")
            if any(isinstance(entry, dict) and entry.get("transactionHash") == row.tx for entry in logs):
                return True
            store_.mark_logs(row.tx, end)
            start = end + 1
        return False

    async def tidy(node_: Any, store_: Store, coin: Coin, now: int) -> None:
        """Look again at the token's unconfirmed drips from the last day (the oldest TIDY_ROWS, within the share of
        the request's time it is given). A receipt with status 0x1 confirms a drip and 0x0 removes it. A drip with no
        receipt whose nonce was used, that still has none GONE_SECONDS later and has no Dripped log of its own, is
        removed. A node error, or a receipt of any other shape, leaves the row as it is."""
        latest: int | None = None
        for row in store_.unconfirmed(coin.token, now - DAY, config.TIDY_ROWS):
            if node_.left() <= 0:
                return
            try:
                receipt = await node_.rpc("eth_getTransactionReceipt", [row.tx])
                if receipt is not None:
                    found = outcome(receipt)
                    if found == "done":
                        store_.confirm(row.tx)
                        seen["at"] = None
                    elif found == "reverted":
                        store_.remove(row.tx)
                        seen["at"] = None
                        log.warning("a token drip was turned back on chain and is not counted: %s", row.tx)
                    continue
                if latest is None:
                    latest = await latest_nonce(node_)
                if latest <= row.nonce:
                    if now - row.at > config.STUCK_SECONDS:
                        log.warning("a token drip's nonce %d is not reached after %ds (a nonce gap?): %s",
                                    row.nonce, now - row.at, row.tx)
                    continue
                if row.gone_at is None:
                    store_.mark_gone(row.tx, now, quantity(await node_.rpc("eth_blockNumber", [])))
                elif now - row.gone_at >= config.GONE_SECONDS:
                    if await minted(node_, store_, coin, row):
                        store_.confirm(row.tx)
                    else:
                        store_.remove(row.tx)
                        log.warning("a token drip never made it into a block and is not counted: %s", row.tx)
                    seen["at"] = None
            except NodeError as error:
                log.warning("a token drip could not be looked at again: %s", error)

    async def drip(request: Request) -> JSONResponse:
        if not allowed(request):
            return refuse(401, "unauthorized")
        try:
            body = await request.json()
        except ValueError:
            return refuse(400, "a JSON body with member and address")
        member = body.get("member") if isinstance(body, dict) else None
        address = body.get("address") if isinstance(body, dict) else None
        if not isinstance(member, str) or not config.MEMBER.fullmatch(member):
            return refuse(400, "a member id")
        if not isinstance(address, str) or not config.ADDRESS.fullmatch(address):
            return refuse(400, "an account address: 0x and 40 hex digits")
        address = address.lower()
        if address in (faucet, "0x" + "00" * 20):
            return refuse(400, "not that address")
        node_: Node = request.app.state.node
        store_: Store = request.app.state.store
        try:
            async with lock:
                now = int(clock())
                since = now - DAY
                if store_.count(since, member=member) >= config.MEMBER_DRIPS_PER_DAY:
                    return refuse(429, "one drip a day for each member")
                if store_.count(since, address=address) >= config.ADDRESS_DRIPS_PER_DAY:
                    return refuse(429, "one drip a day for each address")
                if store_.count(since) >= config.DRIPS_PER_DAY:
                    return refuse(429, "the faucet has given all it gives today")
                code = await node_.rpc("eth_getCode", [address, "latest"])
                if code not in ("0x", "0x0", ""):
                    return refuse(400, "only a plain account, not a contract")
                balance = quantity(await node_.rpc("eth_getBalance", [faucet, "latest"]))
                if balance < config.DRIP + config.KEEP:
                    return refuse(503, "the faucet is empty")
                nonce = await next_nonce(node_)
                gas_price = quantity(await node_.rpc("eth_gasPrice", []))
                raw = sign_transfer(key, chain_id, nonce, gas_price, address, config.DRIP)
                tx = "0x" + keccak256(raw).hex()
                store_.add(member, address, now, tx, config.DRIP)
                try:
                    await node_.rpc("eth_sendRawTransaction", ["0x" + raw.hex()])
                except NodeRefused as error:
                    # The node answered no: nothing went out, so it does not count (the last nonce used stands).
                    store_.remove(tx)
                    log.warning("a drip to member %s was refused: %s", member, error)
                    return refuse(502, "the chain refused it; try again in a moment")
                except NodeError as error:
                    # No answer: the node may have taken it all the same, so the drip stays counted.
                    log.warning("a drip to member %s may not have gone out (%s): %s", member, tx, error)
                    return refuse(502, "the chain did not answer; the drip counts for today, so look for it later")
                used.update(nonce=nonce, tx=tx)
                log.warning("drip to member %s: %s", member, tx)
        except NodeError as error:
            log.warning("a drip did not go out: %s", error)
            return refuse(502, "the chain did not take it; try again in a moment")
        confirmed = await wait_for(node_, tx)
        return JSONResponse({"tx": tx, "amount": str(config.DRIP), "confirmed": confirmed}, headers=NO_STORE)

    async def drip_token(request: Request) -> JSONResponse:
        if not allowed(request):
            return refuse(401, "unauthorized")
        try:
            body = await request.json()
        except ValueError:
            return refuse(400, "a JSON body with member, address and token")
        fields = body if isinstance(body, dict) else {}
        member, address, asked = fields.get("member"), fields.get("address"), fields.get("token")
        if not isinstance(member, str) or not config.MEMBER.fullmatch(member):
            return refuse(400, "a member id")
        if not isinstance(address, str) or not config.ADDRESS.fullmatch(address):
            return refuse(400, "an account address: 0x and 40 hex digits")
        if not isinstance(asked, str) or not config.ADDRESS.fullmatch(asked):
            return refuse(400, "a token address: 0x and 40 hex digits")
        address, asked = address.lower(), asked.lower()
        if address in (faucet, "0x" + "00" * 20):
            return refuse(400, "not that address")
        if token_faucet is None or not coins:
            return refuse(503, "the test coins are not open yet")
        coin = coins.get(asked)
        if coin is None:
            return refuse(400, "not a listed coin's test token")
        return await give(request, coin, member, address)

    async def give(request: Request, coin: Coin, member: str, address: str) -> JSONResponse:
        """One drip of `coin` to `address` through the TokenFaucet. Recorded before it is sent and confirmed by its
        receipt, as the module docstring describes."""
        sym = coin.symbol
        limits = (config.TOKEN_MEMBER_DRIPS_PER_DAY, config.TOKEN_ADDRESS_DRIPS_PER_DAY, config.TOKEN_DRIPS_PER_DAY)
        to, gas = token_faucet, config.TOKEN_DRIP_GAS
        call = drip_data(coin.token, address, coin.amount)
        store_: Store = request.app.state.store
        # One time budget for the whole request (the calling site gives up at 30 s): waiting for the lock, every node
        # call and the receipt.
        node_ = Timed(request.app.state.node, config.TOKEN_REQUEST_SECONDS)
        try:
            await asyncio.wait_for(lock.acquire(), max(node_.left(), 0.001))
        except TimeoutError:
            return refuse(503, "the faucet is busy; try again in a moment")
        try:
            now = int(clock())
            await tidy(node_.part(config.TIDY_SECONDS), store_, coin, now)
            since = now - DAY
            if store_.count(since, member=member, token=coin.token) >= limits[0]:
                return refuse(429, f"one test {sym} a day for each member")
            if store_.count(since, address=address, token=coin.token) >= limits[1]:
                return refuse(429, f"one test {sym} a day for each address")
            if store_.count(since, token=coin.token) >= limits[2]:
                return refuse(429, f"today's test {sym} for all members are given; more tomorrow")
            code = await node_.rpc("eth_getCode", [address, "latest"])
            if code not in ("0x", "0x0", ""):
                return refuse(400, "only a plain account, not a contract")
            giver = await eth_call(node_, to, DRIPPER)
            if address_word(giver) != faucet:
                return refuse(503, f"test {sym} are stopped for now")
            data = "0x" + call.hex()
            try:
                await eth_call(node_, to, data, sender=faucet)
            except NodeRefused as turned:
                why = turned.data[:10].lower()
                if why == OVER_CAP:
                    return refuse(429, f"today's test {sym} are all given for now; more in a few hours")
                if why == NOT_SEEDED:
                    return refuse(503, f"test {sym} are not open yet")
                return refuse(503, f"test {sym} are stopped for now")
            # Read the nonce first and what is left second. A drip mined between the two reads is then subtracted
            # twice (the faucet gives less), but never zero times.
            latest = await latest_nonce(node_)
            left = number(await eth_call(node_, token_faucet, LEFT + word(coin.token)))
            if left - store_.pending(coin.token, latest, since) < coin.amount:
                return refuse(429, f"today's test {sym} are all given for now; more in a few hours")
            gas_price = quantity(await node_.rpc("eth_gasPrice", []))
            balance = quantity(await node_.rpc("eth_getBalance", [faucet, "latest"]))
            if balance < gas * gas_price:
                return refuse(503, "the faucet is empty")
            block = quantity(await node_.rpc("eth_blockNumber", []))
            nonce = await next_nonce(node_)
            if node_.left() < config.TOKEN_SEND_SECONDS:
                return refuse(503, "the faucet is busy; try again in a moment")
            raw = sign_call(key, chain_id, nonce, gas_price, to, call, gas)
            tx = "0x" + keccak256(raw).hex()
            store_.add(member, address, now, tx, coin.amount, token=coin.token, nonce=nonce, block=block)
            seen["at"] = None
            try:
                await node_.rpc("eth_sendRawTransaction", ["0x" + raw.hex()])
            except NodeRefused as error:
                store_.remove(tx)
                log.warning("a %s drip to member %s was refused: %s", sym, member, error)
                return refuse(502, "the chain refused it; try again in a moment")
            except NodeError as error:
                log.warning("a %s drip to member %s may not have gone out (%s): %s", sym, member, tx, error)
                return refuse(502, "the chain did not answer; the drip counts for today, so look for it later")
            used.update(nonce=nonce, tx=tx)
            log.warning("%s drip to member %s: %s", sym, member, tx)
        except NodeError as error:
            log.warning("a %s drip did not go out: %s", sym, error)
            return refuse(502, "the chain did not take it; try again in a moment")
        finally:
            lock.release()
        found = await receipt_of(request.app.state.node, tx, min(config.TOKEN_RECEIPT_SECONDS, node_.left()))
        if found == "done":
            if store_.confirm(tx) == 0:
                log.warning("a confirmed %s drip's row was already gone: %s", sym, tx)
        elif found == "reverted":
            store_.remove(tx)
            log.warning("a %s drip was turned back on chain and is not counted: %s", sym, tx)
        seen["at"] = None
        if found == "reverted":
            return refuse(502, "the chain turned it back; nothing was given - try again later")
        return JSONResponse(
            {"tx": tx, "token": coin.token, "symbol": sym, "amount": str(coin.amount), "confirmed": found == "done"},
            headers=NO_STORE,
        )

    async def token_status(node_: Any, store_: Store) -> list[dict[str, Any]]:
        """For each token, one drip and what is available now: what the chain says is left, minus this faucet's drips
        from the last day that are not yet in a block, or null when it cannot be read. All tokens are read at once,
        outside the lock, and cached for TOKEN_STATUS_SECONDS. The nonce is read before what is left (see give)."""
        if not coins:
            return []
        now = time.monotonic()
        if seen["at"] is None or now - seen["at"] >= config.TOKEN_STATUS_SECONDS:
            try:
                latest: int | None = await latest_nonce(node_)
            except NodeError:
                latest = None

            async def left_of(coin: Coin) -> int | None:
                try:
                    return number(await eth_call(node_, token_faucet, LEFT + word(coin.token)))
                except NodeError:
                    return None

            values = await asyncio.gather(*(left_of(coin) for coin in coins.values()))
            seen.update(at=time.monotonic(), left=dict(zip(coins, values, strict=True)), latest=latest)
        since = int(clock()) - DAY
        out = []
        for address, coin in coins.items():
            left, latest = seen["left"].get(address), seen.get("latest")
            available = (
                None if left is None or latest is None else max(left - store_.pending(address, latest, since), 0)
            )
            out.append({"token": address, "symbol": coin.symbol, "amount": str(coin.amount),
                        "available": None if available is None else str(available)})
        return out

    async def status(request: Request) -> JSONResponse:
        if not allowed(request):
            return refuse(401, "unauthorized")
        node_: Node = request.app.state.node
        store_: Store = request.app.state.store
        try:
            balance = quantity(await node_.rpc("eth_getBalance", [faucet, "latest"]))
        except NodeError:
            return refuse(502, "the chain did not answer")
        given = store_.count(int(clock()) - DAY)
        try:
            tokens = await token_status(Timed(node_, config.TOKEN_STATUS_READ_SECONDS), store_)
        except Exception as error:  # noqa: BLE001 - the native coin's status is shown whatever the tokens do
            log.warning("the test coins' status could not be read: %s", error)
            tokens = []
        return JSONResponse(
            {
                "address": faucet,
                "balance": str(balance),
                "drip": str(config.DRIP),
                "dripsLeftToday": max(config.DRIPS_PER_DAY - given, 0),
                "memberDripsPerDay": config.MEMBER_DRIPS_PER_DAY,
                "tokens": tokens,
            },
            headers=NO_STORE,
        )

    async def health(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True}, headers=NO_STORE)

    return Starlette(
        routes=[
            Route("/v1/drip", drip, methods=["POST"]),
            Route("/v1/drip-token", drip_token, methods=["POST"]),
            Route("/v1/status", status, methods=["GET"]),
            Route("/health", health, methods=["GET"]),
        ],
        lifespan=lifespan,
    )


async def receipt_of(node: Any, tx: str, seconds: float) -> str:
    """Poll a transaction's receipt for up to `seconds` (each call gets what is left, at least half a second).
    Returns "done", "reverted" or "unknown" (none yet, a node error, or a receipt of another shape)."""
    end = time.monotonic() + seconds
    while True:
        await asyncio.sleep(max(min(1.0, end - time.monotonic()), 0))
        try:
            receipt = await asyncio.wait_for(
                node.rpc("eth_getTransactionReceipt", [tx]), max(end - time.monotonic(), 0.5)
            )
        except (NodeError, TimeoutError):
            receipt = None
        found = outcome(receipt)
        if found != "unknown" or time.monotonic() >= end:
            return found


async def wait_for(node: Node, tx: str) -> bool:
    """Whether the transfer is in a block with success within RECEIPT_SECONDS."""
    return await receipt_of(node, tx, config.RECEIPT_SECONDS) == "done"
