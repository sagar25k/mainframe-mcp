from __future__ import annotations

import time

from mainframe_mcp.safety.tokens import TokenStore


def _issue(store: TokenStore, target="ADCDB.X(Y)", op="edit"):
    return store.issue(
        target=target,
        change_type="logic",
        description="test edit",
        diff="some diff",
        payload={"op": op, "new_content": "hello"},
    )


def test_issue_returns_unique_tokens():
    store = TokenStore(ttl_seconds=60)
    a = _issue(store)
    b = _issue(store)
    assert a.token != b.token


def test_consume_returns_payload_once():
    store = TokenStore(ttl_seconds=60)
    p = _issue(store)
    got = store.consume(p.token)
    assert got is not None and got.target == "ADCDB.X(Y)"
    assert store.consume(p.token) is None  # second consume → None


def test_reject_removes_pending():
    store = TokenStore(ttl_seconds=60)
    p = _issue(store)
    assert store.reject(p.token) is True
    assert store.consume(p.token) is None


def test_expired_token_returns_none():
    store = TokenStore(ttl_seconds=0.05)
    p = _issue(store)
    time.sleep(0.1)
    assert store.consume(p.token) is None


def test_list_pending_excludes_expired():
    store = TokenStore(ttl_seconds=0.05)
    _issue(store, target="ADCDB.A(B)")
    time.sleep(0.1)
    _issue(store, target="ADCDB.C(D)")
    pending = store.list_pending()
    assert len(pending) == 1
    assert pending[0].target == "ADCDB.C(D)"


def test_unknown_token_returns_none():
    store = TokenStore(ttl_seconds=60)
    assert store.consume("nope") is None
    assert store.reject("nope") is False
