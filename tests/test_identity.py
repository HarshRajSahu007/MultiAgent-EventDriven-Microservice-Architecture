"""Signed identities between services: who may call, for whom, and with whose yes."""

import base64
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import given
from hypothesis import strategies as st

from common.config import ConfigError
from common.identity import (
    TASK_AUDIENCE,
    TASK_HEADER,
    Identity,
    TokenError,
    caller_from_headers,
    proposal_id,
    task_from_headers,
)
from common.web import ApiError

NAMES = ("gateway", "orchestrator", "help-agent", "orders-agent", "orders-tools")
KEYS = {name: Ed25519PrivateKey.generate() for name in NAMES}
BUNDLE = {n: base64.b64encode(k.public_key().public_bytes_raw()).decode() for n, k in KEYS.items()}
ID = {name: Identity(name, KEYS[name], BUNDLE) for name in NAMES}


def task_token(signer="gateway", user="u1", task="t1", scope="orders:read"):
    return ID[signer].sign(
        "task+jwt", TASK_AUDIENCE, 60, sub=user, task=task, conv="c1", scope=scope
    )


def test_a_call_token_names_caller_receiver_person_and_task():
    token = ID["orchestrator"].call_token("orders-agent", "u1", "t1")
    claims = ID["orders-agent"].verify(
        token, typ="call+jwt", audience="orders-agent", issuers={"orchestrator"}
    )
    assert (claims["iss"], claims["sub"], claims["task"]) == ("orchestrator", "u1", "t1")


def test_a_token_for_one_service_does_not_open_another():
    token = ID["orchestrator"].call_token("help-agent")
    with pytest.raises(TokenError):
        ID["orders-agent"].verify(
            token, typ="call+jwt", audience="orders-agent", issuers={"orchestrator"}
        )


def test_only_listed_callers_get_in():
    token = ID["help-agent"].call_token("orders-tools")
    with pytest.raises(TokenError):
        ID["orders-tools"].verify(
            token, typ="call+jwt", audience="orders-tools", issuers={"orders-agent"}
        )


def test_a_service_cannot_sign_in_the_name_of_another():
    """The help-centre agent's key, with "orchestrator" written in the header."""
    now = int(time.time())
    payload = {"iss": "orchestrator", "aud": "orders-agent", "iat": now, "exp": now + 60}
    forged = jwt.encode(
        payload, KEYS["help-agent"], "EdDSA", headers={"kid": "orchestrator", "typ": "call+jwt"}
    )
    with pytest.raises(TokenError):
        ID["orders-agent"].verify(
            forged, typ="call+jwt", audience="orders-agent", issuers={"orchestrator"}
        )


def test_a_key_outside_the_bundle_is_never_trusted():
    outsider = Identity("orchestrator", Ed25519PrivateKey.generate(), {})
    token = outsider.call_token("orders-agent")
    with pytest.raises(TokenError):
        ID["orders-agent"].verify(
            token, typ="call+jwt", audience="orders-agent", issuers={"orchestrator"}
        )


def test_one_kind_of_token_cannot_pass_for_another():
    """A proposal is signed by orders-tools for the gateway. It must not work as a grant."""
    proposal = ID["orders-tools"].sign(
        "proposal+jwt", "orders-tools", 60, sub="u1", task="t1", pid="p"
    )
    with pytest.raises(TokenError):
        ID["orders-tools"].verify(
            proposal, typ="grant+jwt", audience="orders-tools", issuers={"orders-tools"}
        )


def test_expired_tokens_are_refused():
    token = ID["orchestrator"].sign("call+jwt", "orders-agent", -30)
    with pytest.raises(TokenError):
        ID["orders-agent"].verify(
            token, typ="call+jwt", audience="orders-agent", issuers={"orchestrator"}
        )


def test_unsigned_tokens_are_refused():
    now = int(time.time())
    payload = {"iss": "orchestrator", "aud": "orders-agent", "iat": now, "exp": now + 60}
    unsigned = jwt.encode(payload, None, "none", headers={"kid": "orchestrator", "typ": "call+jwt"})
    with pytest.raises(TokenError):
        ID["orders-agent"].verify(
            unsigned, typ="call+jwt", audience="orders-agent", issuers={"orchestrator"}
        )


def test_a_wrong_key_in_the_bundle_stops_the_service_from_starting():
    with pytest.raises(ConfigError):
        Identity("gateway", Ed25519PrivateKey.generate(), BUNDLE)


def headers_for(call_task="t1", token=None):
    call = ID["orchestrator"].call_token("orders-agent", "u1", call_task)
    return {"authorization": f"Bearer {call}", TASK_HEADER.lower(): token or task_token()}


def test_the_task_token_must_be_about_the_same_person_and_task_as_the_call():
    headers = headers_for(call_task="another-task")
    caller = caller_from_headers(ID["orders-agent"], headers, {"orchestrator"})
    with pytest.raises(ApiError) as found:
        task_from_headers(ID["orders-agent"], headers, caller)
    assert found.value.status == 403


def test_only_the_gateway_can_start_a_task():
    headers = headers_for(token=task_token(signer="orchestrator"))
    caller = caller_from_headers(ID["orders-agent"], headers, {"orchestrator"})
    with pytest.raises(ApiError) as found:
        task_from_headers(ID["orders-agent"], headers, caller)
    assert found.value.status == 401


def test_scopes_limit_what_a_task_may_do():
    headers = headers_for(token=task_token(scope="kb:read orders:read"))
    caller = caller_from_headers(ID["orders-agent"], headers, {"orchestrator"})
    task = task_from_headers(ID["orders-agent"], headers, caller)
    task.require("orders:read")
    with pytest.raises(ApiError) as found:
        task.require("orders:refund")
    assert found.value.status == 403


@given(st.integers(1, 10**6), st.integers(1, 10**6), st.sampled_from(["damaged", "other"]))
def test_a_proposal_id_names_one_exact_action(order, other, reason):
    one = proposal_id("u1", "t1", "request_refund", {"order_id": order, "reason": reason})
    assert one == proposal_id("u1", "t1", "request_refund", {"reason": reason, "order_id": order})
    if other != order:
        assert one != proposal_id(
            "u1", "t1", "request_refund", {"order_id": other, "reason": reason}
        )
    assert one != proposal_id("u2", "t1", "request_refund", {"order_id": order, "reason": reason})
    assert one != proposal_id("u1", "t2", "request_refund", {"order_id": order, "reason": reason})
