import pytest
from starlette.testclient import TestClient

from liquidfaucet import config, signer, web
from liquidfaucet.store import Store

TOKEN = "t" * 40
KEY = "0x" + "46" * 32
ALICE = "0x" + "aa" * 20
BOB = "0x" + "bb" * 20
CONTRACT = "0x" + "cc" * 20


class FakeNode:
    def __init__(self, balance=10**24):
        self.balance = balance
        self.sent = []
        self.fail_send = False
        self.refuse_send = False
        self.forgot = False
        self.pending = 0

    async def rpc(self, method, params):
        if method == "eth_getCode":
            return "0x6000" if params[0] == CONTRACT else "0x"
        if method == "eth_getBalance":
            return hex(self.balance)
        if method == "eth_getTransactionCount":
            return hex(self.pending)
        if method == "eth_gasPrice":
            return hex(10**9)
        if method == "eth_getTransactionByHash":
            return None if self.forgot else {"hash": params[0]}
        if method == "eth_sendRawTransaction":
            if self.refuse_send:
                raise web.NodeRefused("nonce too low")
            if self.fail_send:
                self.sent.append(params[0])
                raise web.NodeError("timed out")
            self.sent.append(params[0])
            return "0x" + signer.keccak256(bytes.fromhex(params[0][2:])).hex()
        if method == "eth_getTransactionReceipt":
            return {"status": "0x1"}
        raise AssertionError(method)


@pytest.fixture
def faucet(monkeypatch, tmp_path):
    for name, value in {"LIQUIDFAUCET_TOKEN": TOKEN, "LIQUIDFAUCET_KEY": KEY, "LIQUIDFAUCET_NETWORK": "testnet",
                        "LIQUIDFAUCET_CHAIN_ID": "26112"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(config, "RECEIPT_SECONDS", 1)
    node = FakeNode()
    clock = [1_800_000_000.0]
    with TestClient(web.build(node, Store(str(tmp_path / "f.db")), clock=lambda: clock[0])) as client:
        yield client, node, clock


def drip(client, member="7", address=ALICE, token=TOKEN):
    return client.post("/v1/drip", json={"member": member, "address": address}, headers={config.TOKEN_HEADER: token})


def test_a_drip_sends_the_drip_once_a_day_per_member_and_address(faucet):
    client, node, clock = faucet
    answer = drip(client)
    assert answer.status_code == 200 and answer.json()["amount"] == str(config.DRIP) and answer.json()["confirmed"]
    assert drip(client).status_code == 429
    assert drip(client, member="8").status_code == 429
    assert drip(client, member="7", address=BOB).status_code == 429
    assert drip(client, member="8", address=BOB).status_code == 200
    clock[0] += 24 * 3600
    assert drip(client).status_code == 200
    # Three transfers, nonces 0, 1, 2, each to the right account.
    assert len(node.sent) == 3
    assert ALICE[2:] in node.sent[0] and BOB[2:] in node.sent[1]


def test_the_faucet_answers_only_the_sites_token(faucet):
    client, node, _ = faucet
    assert drip(client, token="x" * 40).status_code == 401
    assert client.get("/v1/status").status_code == 401
    assert node.sent == []


def test_bad_input_contracts_and_the_faucets_own_address_are_refused(faucet):
    client, node, _ = faucet
    assert drip(client, address="0x1234").status_code == 400
    assert drip(client, member="no spaces").status_code == 400
    assert drip(client, address=CONTRACT).status_code == 400
    assert drip(client, address=signer.address_of(bytes.fromhex(KEY[2:]))).status_code == 400
    assert node.sent == []


def test_the_daily_budget_and_an_empty_faucet_stop_it(faucet, monkeypatch):
    client, node, _ = faucet
    monkeypatch.setattr(config, "DRIPS_PER_DAY", 1)
    assert drip(client).status_code == 200
    assert drip(client, member="9", address=BOB).status_code == 429
    monkeypatch.setattr(config, "DRIPS_PER_DAY", 100)
    node.balance = config.DRIP
    assert drip(client, member="9", address=BOB).status_code == 503


def test_status_says_what_is_left(faucet):
    client, _, _ = faucet
    drip(client)
    body = client.get("/v1/status", headers={config.TOKEN_HEADER: TOKEN}).json()
    assert body["dripsLeftToday"] == config.DRIPS_PER_DAY - 1 and body["balance"] == str(10**24)


def test_only_the_test_network(monkeypatch):
    monkeypatch.setenv("LIQUIDFAUCET_TOKEN", TOKEN)
    monkeypatch.setenv("LIQUIDFAUCET_KEY", KEY)
    monkeypatch.setenv("LIQUIDFAUCET_CHAIN_ID", "26111")
    monkeypatch.setenv("LIQUIDFAUCET_NETWORK", "mainnet")
    with pytest.raises(config.ConfigError):
        web.build(FakeNode(), None)


def test_a_drip_whose_send_is_not_answered_still_counts(faucet):
    client, node, _ = faucet
    node.fail_send = True
    assert drip(client).status_code == 502
    node.fail_send = False
    # The member's drip for today is used up: a lost answer can only make the faucet give less.
    assert drip(client).status_code == 429


def test_nonces_never_go_back_even_when_the_node_lags(faucet):
    client, node, _ = faucet
    drip(client, member="1", address=ALICE)
    drip(client, member="2", address=BOB)
    # The node reported pending 0 both times; the second transfer still used nonce 1.
    first, second = node.sent
    assert first != second
    # After the list's two-byte head comes the nonce: 0 is 0x80 in RLP, 1 is 0x01.
    assert bytes.fromhex(first[2:])[2:3] == b"\x80"
    assert bytes.fromhex(second[2:])[2:3] == b"\x01"


def test_a_refused_drip_does_not_count(faucet):
    client, node, _ = faucet
    node.refuse_send = True
    assert drip(client).status_code == 502
    node.refuse_send = False
    assert drip(client).status_code == 200


def test_the_faucet_goes_back_to_the_nodes_nonce_when_its_last_transfer_is_gone(faucet):
    client, node, _ = faucet
    drip(client, member="1", address=ALICE)
    # The node still reports pending 0 and no longer knows the first transfer (it left the mempool).
    node.forgot = True
    drip(client, member="2", address=BOB)
    assert bytes.fromhex(node.sent[1][2:])[2:3] == b"\x80"


def test_the_faucet_keeps_an_idle_connection_longer_than_the_site_does():
    # The caller's client keeps an idle connection for 5 s; the faucet must not close it at the same moment.
    from pathlib import Path

    source = (Path(__file__).resolve().parent.parent / "src" / "liquidfaucet" / "__main__.py").read_text()
    assert "timeout_keep_alive=config.KEEP_ALIVE_SECONDS" in source and config.KEEP_ALIVE_SECONDS > 5
