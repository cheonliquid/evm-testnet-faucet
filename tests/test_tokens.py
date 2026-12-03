"""Test token drips: one drip of each token a day for a member and an address, counted apart from the native coin;
the chain is asked before anything is sent; what is not yet in a block is subtracted from what is left; a drip reverted
on chain is not counted; unconfirmed rows are settled four ways; the status; the setting; the old table."""

import asyncio
import sqlite3
import time

import httpx
import pytest
from starlette.testclient import TestClient

from liquidfaucet import config, signer, web
from liquidfaucet.store import Store

TOKEN = "t" * 40
KEY = "0x" + "46" * 32
FAUCET = signer.address_of(bytes.fromhex(KEY[2:]))
TF = "0x" + "fa" * 20
BTC = "0x" + "b1" * 20
ETH = "0x" + "e1" * 20
ALICE = "0x" + "aa" * 20
BOB = "0x" + "bb" * 20
CAROL = "0x" + "ca" * 20
CONTRACT = "0x" + "cc" * 20
CAP = 20 * 10**18
ONE = CAP // config.TOKEN_DRIP_SHARE
SYMBOLS = {BTC: "tBTC", ETH: "tETH"}


def abi_string(value: str) -> str:
    raw = value.encode()
    return "0x" + web.word(32) + web.word(len(raw)) + raw.hex().ljust(64, "0")


class TokenNode:
    def __init__(self):
        self.balance = 10**24
        self.sent: list[str] = []
        self.pending = 0
        self.latest = 0
        self.left = {BTC: CAP // 2, ETH: CAP // 2}
        self.revert: str | None = None
        self.receipts: dict[str, str | None] = {}
        self.receipt_default: str | None = "0x1"
        self.dripper = FAUCET
        self.fail_reads = False
        self.fail_receipts = False
        self.odd_receipts = False
        self.odd_once = False
        self.slow = 0.0
        self.refuse_send = False
        self.block = 100
        self.logs: list[dict] = []
        self.log_queries: list[tuple[int, int]] = []
        self.fail_logs_after: int | None = None

    def dripped(self, tx, token, to, block):
        """A Dripped log as the node keeps it."""
        self.logs.append({"transactionHash": tx, "blockNumber": hex(block),
                          "topics": [web.DRIPPED, "0x" + web.word(token), "0x" + web.word(to)]})

    async def rpc(self, method, params):
        if self.slow:
            await asyncio.sleep(self.slow)
        if method == "eth_call":
            request = params[0]
            to, data = request["to"].lower(), request["data"]
            if self.fail_reads:
                raise web.NodeError("the node did not answer eth_call")
            if to == TF:
                selector = data[:10]
                if selector == web.COUNT:
                    if self.odd_once:
                        self.odd_once = False
                        raise KeyError("result")
                    return "0x" + web.word(2)
                if selector == web.TOKEN_AT:
                    return "0x" + web.word([BTC, ETH][int(data[10:], 16)])
                if selector == web.CAP_OF:
                    return "0x" + web.word(CAP)
                if selector == web.DRIPPER:
                    return "0x" + web.word(self.dripper)
                if selector == web.LEFT:
                    return "0x" + web.word(self.left["0x" + data[-40:]])
                if data.startswith("0x7f7915a7"):
                    assert request.get("from") == FAUCET
                    if self.revert is not None:
                        raise web.NodeRefused("the node refused eth_call: execution reverted", self.revert)
                    return "0x"
            if data == web.SYMBOL and to in SYMBOLS:
                return abi_string(SYMBOLS[to])
            raise AssertionError(request)
        if method == "eth_getCode":
            return "0x6000" if params[0] == CONTRACT else "0x"
        if method == "eth_getBalance":
            return hex(self.balance)
        if method == "eth_getTransactionCount":
            return hex(self.pending if params[1] == "pending" else self.latest)
        if method == "eth_gasPrice":
            return hex(10**9)
        if method == "eth_blockNumber":
            return hex(self.block)
        if method == "eth_getTransactionByHash":
            return {"hash": params[0]}
        if method == "eth_sendRawTransaction":
            if self.refuse_send:
                raise web.NodeRefused("the node refused eth_sendRawTransaction: nonce too low")
            self.sent.append(params[0])
            tx = "0x" + signer.keccak256(bytes.fromhex(params[0][2:])).hex()
            self.receipts.setdefault(tx, self.receipt_default)
            return tx
        if method == "eth_getTransactionReceipt":
            if self.fail_receipts:
                raise web.NodeRefused("the node refused eth_getTransactionReceipt: tx not found")
            if self.odd_receipts:
                return {"blockNumber": "0x1"}
            status = self.receipts.get(params[0])
            return None if status is None else {"status": status}
        if method == "eth_getLogs":
            query = params[0]
            start, end = int(query["fromBlock"], 16), int(query["toBlock"], 16)
            assert query["address"] == TF and end - start < 2000, query  # the node's own cap
            if self.fail_logs_after is not None:
                if self.fail_logs_after == 0:
                    self.fail_logs_after = None
                    raise web.NodeError("the node did not answer eth_getLogs in time")
                self.fail_logs_after -= 1
            self.log_queries.append((start, end))
            return [entry for entry in self.logs
                    if entry["topics"] == query["topics"] and start <= int(entry["blockNumber"], 16) <= end]
        raise AssertionError(method)


def settings(monkeypatch, token_faucet=TF):
    for name, value in {"LIQUIDFAUCET_TOKEN": TOKEN, "LIQUIDFAUCET_KEY": KEY, "LIQUIDFAUCET_NETWORK": "testnet",
                        "LIQUIDFAUCET_CHAIN_ID": "26112"}.items():
        monkeypatch.setenv(name, value)
    if token_faucet is None:
        monkeypatch.delenv("LIQUIDFAUCET_TOKEN_FAUCET", raising=False)
    else:
        monkeypatch.setenv("LIQUIDFAUCET_TOKEN_FAUCET", token_faucet)
    monkeypatch.setattr(config, "RECEIPT_SECONDS", 1)
    monkeypatch.setattr(config, "TOKEN_RECEIPT_SECONDS", 1)


def status(client):
    return client.get("/v1/status", headers={config.TOKEN_HEADER: TOKEN}).json()


def wait_for_tokens(client, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        if status(client)["tokens"]:
            return
        time.sleep(0.05)
    raise AssertionError("the token list was never read")


@pytest.fixture
def tokens(monkeypatch, tmp_path):
    settings(monkeypatch)
    node = TokenNode()
    clock = [1_800_000_000.0]
    store = Store(str(tmp_path / "f.db"))
    with TestClient(web.build(node, store, clock=lambda: clock[0])) as client:
        wait_for_tokens(client)
        yield client, node, clock, store


def drip(client, token=BTC, member="7", address=ALICE):
    return client.post("/v1/drip-token", json={"member": member, "address": address, "token": token},
                       headers={config.TOKEN_HEADER: TOKEN})


def clq(client, member="7", address=ALICE):
    return client.post("/v1/drip", json={"member": member, "address": address}, headers={config.TOKEN_HEADER: TOKEN})


def test_a_member_gets_each_coin_once_a_day_apart_from_clq(tokens):
    client, node, clock, _ = tokens
    answer = drip(client)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["amount"] == str(ONE) and body["symbol"] == "tBTC" and body["token"] == BTC and body["confirmed"]
    assert "one test tBTC a day for each member" in drip(client).json()["error"]
    assert "for each address" in drip(client, member="8").json()["error"]
    assert drip(client, member="7", address=BOB).status_code == 429
    assert drip(client, token=ETH).status_code == 200
    assert drip(client, token=ETH.upper().replace("0X", "0x"), member="8", address=BOB).status_code == 200
    # The native coin is counted apart: the member's native drip still goes, and token drips are not in its count.
    assert clq(client).status_code == 200
    assert status(client)["dripsLeftToday"] == config.DRIPS_PER_DAY - 1
    clock[0] += 24 * 3600
    assert drip(client).status_code == 200


def test_the_drip_is_a_call_to_the_token_faucet_with_no_value(tokens):
    client, node, _, _ = tokens
    assert drip(client).status_code == 200
    raw = node.sent[0]
    call = "7f7915a7" + "00" * 12 + BTC[2:] + "00" * 12 + ALICE[2:] + f"{ONE:064x}"
    assert TF[2:] in raw and call in raw


def test_bad_input_and_unlisted_tokens_are_refused(tokens):
    client, node, _, _ = tokens
    assert drip(client, token="0x12").status_code == 400
    assert drip(client, token="0x" + "99" * 20).json()["error"] == "not a listed coin's test token"
    assert drip(client, address=CONTRACT).status_code == 400
    assert drip(client, address=FAUCET).status_code == 400
    assert drip(client, member="no spaces").status_code == 400
    assert client.post("/v1/drip-token", json={}, headers={config.TOKEN_HEADER: "x" * 40}).status_code == 401
    assert node.sent == []


def test_all_members_get_at_most_the_days_share_of_a_coin(tokens, monkeypatch):
    client, _, _, _ = tokens
    monkeypatch.setattr(config, "TOKEN_DRIPS_PER_DAY", 2)
    assert drip(client, member="1", address=ALICE).status_code == 200
    assert drip(client, member="2", address=BOB).status_code == 200
    answer = drip(client, member="3", address=CAROL)
    assert answer.status_code == 429 and "for all members are given" in answer.json()["error"]
    assert drip(client, token=ETH, member="3", address=CAROL).status_code == 200


@pytest.mark.parametrize(
    ("revert", "code", "words"),
    [
        (web.OVER_CAP + "00" * 64, 429, "all given for now"),
        (web.NOT_SEEDED, 503, "not open yet"),
        ("0x1309a563", 503, "stopped for now"),
        ("", 503, "stopped for now"),
    ],
)
def test_the_chains_answer_comes_first_and_says_why(tokens, revert, code, words):
    client, node, _, _ = tokens
    node.revert = revert
    answer = drip(client)
    assert answer.status_code == code and words in answer.json()["error"]
    assert node.sent == []
    node.revert = None
    assert drip(client).status_code == 200


def test_another_dripper_stops_the_tokens(tokens):
    client, node, _, _ = tokens
    node.dripper = "0x" + "de" * 20
    answer = drip(client)
    assert answer.status_code == 503 and "stopped for now" in answer.json()["error"]
    assert node.sent == []


def test_what_is_not_yet_in_a_block_is_taken_off_what_is_left(tokens):
    client, node, _, store = tokens
    node.left[BTC] = ONE * 3 // 2
    node.receipt_default = None  # not in a block yet
    first = drip(client, member="1", address=ALICE)
    assert first.status_code == 200 and not first.json()["confirmed"]
    # The chain still says 1.5 drips are left, but one is on its way: the second member is refused before sending.
    answer = drip(client, member="2", address=BOB)
    assert answer.status_code == 429 and "all given for now" in answer.json()["error"]
    assert len(node.sent) == 1
    assert status(client)["tokens"][0]["available"] == str(ONE // 2)
    # It is mined (its nonce is used) but its receipt is not indexed yet. The chain's left already counts it, so it is
    # not taken off again, and one drip left on chain is exactly one drip available.
    node.latest = node.pending = 1
    node.left[BTC] = ONE
    assert status(client)["tokens"][0]["available"] in (str(ONE), str(ONE // 2))  # kept a few seconds
    answer = drip(client, member="2", address=BOB)
    assert answer.status_code == 200, answer.text
    assert len(store.unconfirmed(BTC, 0, 10)) == 2


def test_a_drip_turned_back_on_chain_is_not_counted(tokens):
    client, node, _, _ = tokens
    node.receipt_default = "0x0"
    answer = drip(client)
    assert answer.status_code == 502 and "turned it back" in answer.json()["error"]
    node.receipt_default = "0x1"
    node.latest = node.pending = 1
    assert drip(client).status_code == 200


def test_unconfirmed_rows_are_looked_at_again_four_ways(tokens, monkeypatch):
    client, node, clock, store = tokens
    node.receipt_default = None
    # 1. a receipt that minted: confirmed.
    assert drip(client, member="1", address=ALICE).status_code == 200
    one = store.unconfirmed(BTC, 0, 10)[0]
    node.receipts[one.tx] = "0x1"
    node.latest = node.pending = 1
    assert drip(client, member="2", address=BOB).status_code == 200
    assert one.tx not in [row.tx for row in store.unconfirmed(BTC, 0, 10)]
    assert drip(client, member="1", address=CAROL).status_code == 429  # still counted for member 1
    # 2. a receipt that turned it back: removed, the member may ask again.
    two = store.unconfirmed(BTC, 0, 10)[0]
    node.receipts[two.tx] = "0x0"
    node.latest = node.pending = 2
    assert drip(client, member="2", address=BOB).status_code == 200
    # 3. no receipt, its nonce used by another transaction: seen first, removed GONE_SECONDS later with no log.
    three = [row for row in store.unconfirmed(BTC, 0, 10) if row.nonce == 2][0]
    node.latest = node.pending = 3
    assert drip(client, member="2", address=BOB).status_code == 429  # first look: kept
    clock[0] += config.GONE_SECONDS + 1
    node.logs = []
    assert drip(client, member="2", address=BOB).status_code == 200
    assert three.tx not in [row.tx for row in store.unconfirmed(BTC, 0, 10)]
    # 4. the same, but the TokenFaucet logged its Dripped (mined 2,900 blocks after it was sent, before its nonce was
    # seen used at block 4,100). It counts as confirmed, because only the node's receipt index missed it. The logs are
    # read in parts the node takes, and another member's Dripped of the same token does not count.
    four = [row for row in store.unconfirmed(BTC, 0, 10) if row.nonce == 3][0]
    node.latest = node.pending = 4
    node.block = 4100
    assert drip(client, member="2", address=BOB).status_code == 429
    clock[0] += config.GONE_SECONDS + 1
    node.dripped(four.tx, BTC, ALICE, 3000)  # the wrong account: no
    node.logs[-1]["transactionHash"] = "0x" + "11" * 32
    node.dripped(four.tx, BTC, BOB, 3000)
    node.block = 9000
    node.log_queries.clear()
    assert drip(client, member="2", address=BOB).status_code == 429
    assert four.tx not in [row.tx for row in store.unconfirmed(BTC, 0, 10)]
    assert node.log_queries == [(100, 2099), (2100, 4099)]


def test_a_node_error_or_an_odd_receipt_while_looking_again_leaves_the_row(tokens):
    client, node, clock, store = tokens
    node.receipt_default = None
    assert drip(client, member="1", address=ALICE).status_code == 200
    first = store.unconfirmed(BTC, 0, 10)[0]
    # Its nonce was seen used long ago and there is no log: only a receipt read as "none" could remove it now.
    store.mark_gone(first.tx, int(clock[0]) - config.GONE_SECONDS - 5, 100)
    node.latest = node.pending = 1
    node.fail_receipts = True
    assert drip(client, member="2", address=BOB).status_code == 200
    assert first.tx in [row.tx for row in store.unconfirmed(BTC, 0, 10)]
    node.fail_receipts = False
    node.odd_receipts = True  # a receipt with no status: neither minted nor turned back
    answer = drip(client, member="3", address=CAROL)
    assert answer.status_code == 200 and not answer.json()["confirmed"]
    assert first.tx in [row.tx for row in store.unconfirmed(BTC, 0, 10)]


def test_a_refused_send_is_not_counted_and_the_nonce_follows_clq(tokens):
    client, node, _, _ = tokens
    assert clq(client).status_code == 200
    assert drip(client).status_code == 200
    # The node said pending 0 both times: the token drip used nonce 1 (RLP 0x01 after the list's head).
    assert bytes.fromhex(node.sent[1][2:])[2:3] == b"\x01"
    node.refuse_send = True
    assert drip(client, token=ETH).status_code == 502
    node.refuse_send = False
    assert drip(client, token=ETH).status_code == 200


def test_the_status_lists_each_coin_with_what_is_available_now(tokens, monkeypatch):
    client, node, _, _ = tokens
    monkeypatch.setattr(config, "TOKEN_STATUS_SECONDS", 0)
    listed = status(client)["tokens"]
    assert [(t["token"], t["symbol"], t["amount"]) for t in listed] == [
        (BTC, "tBTC", str(ONE)),
        (ETH, "tETH", str(ONE)),
    ]
    assert listed[0]["available"] == str(CAP // 2)
    node.fail_reads = True
    assert status(client)["tokens"][0]["available"] is None


def test_without_the_setting_the_faucet_gives_clq_only(monkeypatch, tmp_path):
    settings(monkeypatch, token_faucet=None)
    node = TokenNode()
    with TestClient(web.build(node, Store(str(tmp_path / "f.db")))) as client:
        assert status(client)["tokens"] == []
        assert drip(client).status_code == 503
        assert clq(client).status_code == 200


def test_a_malformed_setting_stops_the_start(monkeypatch):
    settings(monkeypatch, token_faucet="0x12")
    with pytest.raises(config.ConfigError):
        web.build(TokenNode(), None)


def test_an_unread_list_is_read_again_later(monkeypatch, tmp_path):
    settings(monkeypatch)
    monkeypatch.setattr(config, "TOKEN_LIST_RETRY_SECONDS", 0.05)
    node = TokenNode()
    node.fail_reads = True
    with TestClient(web.build(node, Store(str(tmp_path / "f.db")))) as client:
        time.sleep(0.2)
        assert status(client)["tokens"] == []
        answer = drip(client)
        assert answer.status_code == 503 and "not open yet" in answer.json()["error"]
        node.fail_reads = False
        wait_for_tokens(client)
        assert drip(client).status_code == 200


def test_the_old_table_gets_the_new_columns(tmp_path):
    path = str(tmp_path / "old.db")
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE drips (id INTEGER PRIMARY KEY, member TEXT NOT NULL, address TEXT NOT NULL, "
        "at INTEGER NOT NULL, tx TEXT NOT NULL, amount TEXT NOT NULL)"
    )
    db.execute("INSERT INTO drips (member, address, at, tx, amount) VALUES ('7', ?, 100, '0x01', '1')", (ALICE,))
    db.commit()
    db.close()
    store = Store(path)
    assert store.count(0, member="7") == 1 and store.count(0, member="7", token=BTC) == 0
    assert store.unconfirmed("", 0, 10) == [] and store.pending("", 0, 0) == 0
    store.close()


def test_rows_older_than_a_day_count_for_nothing(tmp_path):
    store = Store(str(tmp_path / "f.db"))
    store.add("7", ALICE, 1000, "0x01", ONE, token=BTC, nonce=5, block=1)
    assert store.pending(BTC, 0, 999) == ONE and len(store.unconfirmed(BTC, 999, 10)) == 1
    assert store.pending(BTC, 0, 1000) == 0 and store.unconfirmed(BTC, 1000, 10) == []
    assert store.pending(BTC, 6, 999) == 0  # its nonce is used: already in what the chain says is left
    store.close()


def test_the_selectors_and_the_log_topic_are_the_contracts_own():
    def selector(signature):
        return "0x" + signer.keccak256(signature.encode())[:4].hex()

    assert selector("dripper()") == web.DRIPPER and selector("count()") == web.COUNT
    assert selector("tokenAt(uint256)") == web.TOKEN_AT and selector("capOf(address)") == web.CAP_OF
    assert selector("left(address)") == web.LEFT and selector("symbol()") == web.SYMBOL
    assert selector("OverCap(uint256,uint256)") == web.OVER_CAP and selector("NotSeeded()") == web.NOT_SEEDED
    assert "0x" + signer.DRIP_SELECTOR.hex() == selector("drip(address,address,uint256)")
    assert "0x" + signer.keccak256(b"Dripped(address,address,uint256)").hex() == web.DRIPPED


async def test_odd_node_answers_are_node_errors():
    for answer in ([1], {"jsonrpc": "2.0", "id": 1}, "x"):
        transport = httpx.MockTransport(lambda request, answer=answer: httpx.Response(200, json=answer))
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(web.NodeError):
                await web.Node(client, "http://node").rpc("eth_blockNumber", [])
    with pytest.raises(web.NodeError):
        web.quantity(None)
    assert web.outcome({"status": "0x1"}) == "done" and web.outcome({"status": "0x0"}) == "reverted"
    assert web.outcome({}) == "unknown" and web.outcome(None) == "unknown" and web.outcome([1]) == "unknown"


def test_the_list_is_read_again_after_any_failure(monkeypatch, tmp_path):
    settings(monkeypatch)
    monkeypatch.setattr(config, "TOKEN_LIST_RETRY_SECONDS", 0.05)
    node = TokenNode()
    node.odd_once = True  # the first read fails with something that is not a NodeError
    with TestClient(web.build(node, Store(str(tmp_path / "f.db")))) as client:
        wait_for_tokens(client)
        assert drip(client).status_code == 200


def test_a_slow_node_runs_out_of_the_requests_time_before_anything_is_counted(tokens, monkeypatch):
    client, node, _, store = tokens
    monkeypatch.setattr(config, "TOKEN_REQUEST_SECONDS", 0.3)
    node.slow = 0.2
    answer = drip(client)
    assert answer.status_code == 502 and node.sent == [] and store.unconfirmed(BTC, 0, 10) == []
    node.slow = 0.0
    monkeypatch.setattr(config, "TOKEN_REQUEST_SECONDS", 24.0)
    assert drip(client).status_code == 200


def test_a_look_at_the_logs_cut_short_goes_on_next_time(tokens):
    client, node, clock, store = tokens
    node.receipt_default = None
    assert drip(client, member="1", address=ALICE).status_code == 200
    row = store.unconfirmed(BTC, 0, 10)[0]
    store.mark_gone(row.tx, int(clock[0]) - config.GONE_SECONDS - 5, 4100)
    node.latest = node.pending = 1
    node.fail_logs_after = 1  # the first part is read, the second runs out of time
    assert drip(client, member="2", address=BOB).status_code == 200
    assert node.log_queries == [(100, 2099)] and row.tx in [r.tx for r in store.unconfirmed(BTC, 0, 10)]
    node.log_queries.clear()
    assert drip(client, member="3", address=CAROL).status_code == 200
    assert node.log_queries[0] == (2100, 4099) and row.tx not in [r.tx for r in store.unconfirmed(BTC, 0, 10)]


def test_a_row_seen_gone_before_its_head_was_kept_reads_up_to_the_head_now(tokens):
    client, node, clock, store = tokens
    node.receipt_default = None
    assert drip(client, member="1", address=ALICE).status_code == 200
    row = store.unconfirmed(BTC, 0, 10)[0]
    store.mark_gone(row.tx, int(clock[0]) - config.GONE_SECONDS - 5, 4100)
    store._db.execute("UPDATE drips SET gone_block = NULL WHERE tx = ?", (row.tx,))
    node.latest = node.pending = 1
    node.block = 150
    assert drip(client, member="2", address=BOB).status_code == 200
    assert (100, 150) in node.log_queries


def test_a_drip_is_not_recorded_without_time_left_to_send_it(tokens, monkeypatch):
    client, node, _, store = tokens
    monkeypatch.setattr(config, "TOKEN_SEND_SECONDS", 100.0)
    answer = drip(client)
    assert answer.status_code == 503 and "busy" in answer.json()["error"]
    assert node.sent == [] and store.unconfirmed(BTC, 0, 10) == [] and store.count(0, token=BTC) == 0
