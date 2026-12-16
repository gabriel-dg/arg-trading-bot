"""IOL's new API client, auth and execution broker, offline over httpx.MockTransport.

Shapes follow IOL's public OpenAPI document. Every symbol, number, account, order id
and date here is invented.
"""
import json
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest

from argbot.brokers.iol.exceptions import IOLAPIError, IOLAuthRejectedError
from argbot.brokers.iol.iolapi import (IOLApiAuth, IOLApiClient, IOLApiExecutionBroker, IOLApiResponseError,
                                       idempotency_key)
from argbot.execution import AccountView, BrokerRejected, ExecutionController

BASE = "https://iolapi.invalid"
ACCOUNT = "IOL:inversion_Argentina_Pesos:900001"


def envelope(data, **meta):
    return {"meta": {"status_code": 200, **meta}, "data": data, "error": None}


class FakeAuth:
    base_url = BASE

    def __init__(self):
        self.invalidations = 0

    def headers(self):
        return {"Authorization": "Bearer test", "Accept": "application/json"}

    def invalidate_access_token(self):
        self.invalidations += 1


def client_for(handler):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return IOLApiClient(FakeAuth(), http), http


# -- auth ------------------------------------------------------------------------

def token(access, expires_in=1200):
    return envelope({"access_token": access, "refresh_token": "r-" + access, "expires_in": expires_in,
                     "expires_at": "2099-01-01T00:00:00.000Z", "token_type": "bearer"})


def test_auth_password_then_refresh_then_password_after_refresh_refusal():
    now = [1000.0]
    grants = []

    def handler(request):
        body = json.loads(request.content)
        grants.append(body["grant_type"])
        assert request.url.path == "/auth/token"
        if body["grant_type"] == "refresh_token" and len(grants) == 3:
            return httpx.Response(401, json={"data": None, "error": {"message": "user secret-user"}})
        return httpx.Response(200, json=token(f"a{len(grants)}"))
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        auth = IOLApiAuth("secret-user", "pw", http_client=http, base_url=BASE, clock=lambda: now[0])
        assert auth.headers()["Authorization"] == "Bearer a1"
        assert auth.headers()["Authorization"] == "Bearer a1"  # still valid: no request
        now[0] += 1200
        assert auth.headers()["Authorization"] == "Bearer a2"
        assert auth.last_grant_used == "refresh_token"
        auth.invalidate_access_token()
        assert auth.headers()["Authorization"] == "Bearer a4"
    assert grants == ["password", "refresh_token", "refresh_token", "password"]


def test_auth_refusal_never_carries_the_response_body():
    def handler(request):
        return httpx.Response(400, json={"data": None, "error": {"message": "bad secret-user"}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        auth = IOLApiAuth("secret-user", "pw", http_client=http, base_url=BASE)
        with pytest.raises(IOLAuthRejectedError) as info:
            auth.headers()
    assert "secret-user" not in str(info.value)


def test_auth_refuses_missing_credentials():
    with pytest.raises(Exception, match="Missing credentials"):
        IOLApiAuth("", "pw", http_client=None)


@pytest.mark.parametrize("data", [
    {"access_token": "", "refresh_token": "r", "expires_in": 1200, "token_type": "bearer"},
    {"access_token": "a", "refresh_token": "r", "expires_in": 0, "token_type": "bearer"},
    {"access_token": "a", "refresh_token": "r", "expires_in": 1200, "token_type": "mac"},
    {"access_token": "a", "expires_in": 1200, "token_type": "bearer"},
])
def test_auth_rejects_incomplete_token_answers(data):
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=envelope(data)))) as http:
        auth = IOLApiAuth("u", "p", http_client=http, base_url=BASE)
        with pytest.raises(Exception, match="Unrecognized token response"):
            auth.headers()


# -- client ----------------------------------------------------------------------

def test_client_unwraps_data_and_checks_list_counts():
    def handler(request):
        if request.url.path.endswith("/balances"):
            return httpx.Response(200, json=envelope({"ars": {}}))
        rows = [{"order_id": "770001"}, {"order_id": "770002"}]
        total = 3 if request.url.params.get("state") == "pending" else 2
        return httpx.Response(200, json=envelope(rows, total_count=total))
    client, http = client_for(handler)
    with http:
        assert client.balances() == {"ars": {}}
        assert len(client.operations(date(2030, 3, 11), date(2030, 3, 14))) == 2
        with pytest.raises(IOLAPIError, match="total_count"):
            client.operations(date(2030, 3, 11), date(2030, 3, 14), state="pending")


@pytest.mark.parametrize("meta", [{}, {"total_count": "2"}, {"total_count": True}])
def test_client_list_without_a_usable_count_fails(meta):
    rows = [{"order_id": "770001"}, {"order_id": "770002"}]
    client, http = client_for(lambda r: httpx.Response(200, json=envelope(rows, **meta)))
    with http, pytest.raises(IOLAPIError):
        client.activities(date(2030, 3, 11), date(2030, 3, 14))


def test_client_error_envelope_keeps_the_code():
    def handler(request):
        return httpx.Response(422, json={"data": None, "error": {"message": "m", "code": "E42", "details": {}}})
    client, http = client_for(handler)
    with http, pytest.raises(IOLApiResponseError) as info:
        client.positions()
    assert info.value.status_code == 422 and info.value.error_code == "E42"


def test_client_read_401_retries_once_but_mutations_never_replay():
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "GET" and calls.count("GET") == 2:
            return httpx.Response(200, json=envelope({"ok": 1}))
        return httpx.Response(401, json={})
    client, http = client_for(handler)
    with http:
        assert client.balances() == {"ok": 1}
        with pytest.raises(IOLAuthRejectedError):
            client.cancel_order("770123")
        with pytest.raises(IOLAuthRejectedError):
            client.place_order({}, idempotency_key("local-1"))
    assert calls == ["GET", "GET", "DELETE", "POST"]
    assert client.auth.invalidations == 1


@pytest.mark.parametrize("symbol", ["../x", "aaa", "", "A/B", "A?x=1"])
def test_client_refuses_symbols_that_change_the_path(symbol):
    client, http = client_for(lambda r: pytest.fail("network forbidden"))
    with http, pytest.raises(ValueError):
        client.quote(symbol)


@pytest.mark.parametrize("order_id", ["", "../1", "77x", "-1"])
def test_client_refuses_order_ids_that_change_the_path(order_id):
    client, http = client_for(lambda r: pytest.fail("network forbidden"))
    with http, pytest.raises(ValueError):
        client.cancel_order(order_id)


def test_client_bars_ask_for_whole_argentine_days():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=envelope({"symbol": "AAA", "bars": [], "total_bars": 0}))
    client, http = client_for(handler)
    with http:
        client.bars("AAA", date(2030, 1, 2), date(2030, 3, 14))
        with pytest.raises(TypeError):
            client.bars("AAA", datetime(2030, 1, 2), date(2030, 3, 14))
    assert len(seen) == 1 and seen[0].url.path == "/broker/market-data/AAA/bars"
    assert dict(seen[0].url.params) == {"market": "BCBA", "from": "2030-01-02 03:00:00",
                                        "to": "2030-03-14 23:59:59"}


def test_client_rejects_a_non_json_or_error_carrying_success():
    answers = iter([httpx.Response(200, text="<html>"),
                    httpx.Response(200, json={"meta": {}, "data": None, "error": {"message": "x"}})])
    client, http = client_for(lambda r: next(answers))
    with http:
        for _ in range(2):
            with pytest.raises(IOLAPIError):
                client.balances()


def test_client_network_failure_names_only_the_kind():
    def handler(request):
        raise httpx.ConnectError("no route", request=request)
    client, http = client_for(handler)
    with http, pytest.raises(IOLAPIError) as info:
        client.balances()
    assert info.value.status_code == 0 and "ConnectError" in str(info.value)


# -- broker ----------------------------------------------------------------------

def intent(**over):
    base = {"local_id": "abc123", "symbol": "AAA", "side": "BUY", "quantity": 3, "limit": "101.5",
            "created_at": "2030-03-14T14:15:00+00:00"}
    return {**base, **over}


def broker_with(handler, **kw):
    client, http = client_for(handler)
    broker = IOLApiExecutionBroker(client, read_order=lambda *a: pytest.fail("no read"),
                                   read_account=lambda *a: pytest.fail("no read"), **kw)
    return broker, http


def accepted(order_id="770001"):
    return httpx.Response(201, json=envelope({"successful_purchase": True, "messages": [],
                                              "order_id": order_id}))


def test_submit_sends_one_limit_order_with_a_stable_idempotency_key():
    seen = []

    def handler(request):
        seen.append(request)
        return accepted("770777")
    broker, http = broker_with(handler)
    with http:
        assert broker.submit(intent()) == "770777"
    request = seen[0]
    assert request.method == "POST" and request.url.path == "/broker/orders"
    assert json.loads(request.content) == {"symbol": "AAA", "market_id": "BCBA", "side": "buy",
                                           "order_type": "limit", "quantity": 3, "limit_price": 101.5,
                                           "due_date": "2030-03-14", "settlement_term": "T1"}
    assert request.headers["X-Idempotency-Key"] == idempotency_key("abc123")
    assert idempotency_key("abc123") == idempotency_key("abc123") != idempotency_key("abc124")


def test_a_sale_is_sent_as_sell():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return accepted()
    broker, http = broker_with(handler)
    with http:
        broker.submit(intent(side="SELL"))
        with pytest.raises(ValueError, match="side"):
            broker.submit(intent(side="SHORT"))
    assert [body["side"] for body in seen] == ["sell"]


@pytest.mark.parametrize("created_at,due_date", [
    ("2030-03-15T02:59:59+00:00", "2030-03-14"),  # 23:59:59 ART: still the 14th in Argentina
    ("2030-03-15T03:00:00+00:00", "2030-03-15"),  # 00:00 ART
    ("2030-03-15T00:30:00+00:00", "2030-03-14"),  # past midnight UTC, 21:30 ART
    ("2030-03-14T23:30:00-03:00", "2030-03-14"),
    ("2030-03-15T08:29:59+05:30", "2030-03-14"),  # another zone: 23:59:59 ART
])
def test_due_date_is_the_argentine_date(created_at, due_date):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return accepted()
    broker, http = broker_with(handler)
    with http:
        broker.submit(intent(created_at=created_at))
    assert seen[0]["due_date"] == due_date


def test_an_order_time_without_timezone_is_refused_before_sending():
    broker, http = broker_with(lambda r: pytest.fail("nothing sent"))
    with http, pytest.raises(ValueError, match="timezone"):
        broker.submit(intent(created_at="2030-03-15T00:30:00"))


@pytest.mark.parametrize("local_id", ["abc123", "local-1", "2030-03-14-AAA-BUY-1"])
def test_idempotency_key_is_a_valid_uuid_v4(local_id):
    key = uuid.UUID(idempotency_key(local_id))
    assert key.version == 4 and key.variant == uuid.RFC_4122
    assert str(key) == idempotency_key(local_id)


@pytest.mark.parametrize("local_id", ["", "   ", None])
def test_idempotency_key_needs_a_local_id(local_id):
    with pytest.raises(ValueError):
        idempotency_key(local_id)


def test_place_order_refuses_a_key_that_is_not_v4():
    client, http = client_for(lambda r: pytest.fail("network forbidden"))
    with http, pytest.raises(ValueError):
        client.place_order({}, str(uuid.uuid5(uuid.NAMESPACE_URL, "x")))


@pytest.mark.parametrize("data,error", [
    ({"successful_purchase": False, "messages": [{"code": "R1", "message": "Saldo insuficiente cuenta 900001"}],
      "order_id": "0"}, BrokerRejected),
    ({"successful_purchase": False, "messages": [], "order_id": "770778"}, ValueError),
    ({"successful_purchase": True, "messages": [], "order_id": "0"}, ValueError),
    ({"successful_purchase": True, "messages": [], "order_id": ""}, ValueError),
    ({"messages": [], "order_id": "770779"}, ValueError),
])
def test_submit_classifies_answers(data, error):
    broker, http = broker_with(lambda r: httpx.Response(201, json=envelope(data)))
    with http, pytest.raises(error) as info:
        broker.submit(intent())
    if error is BrokerRejected:
        assert info.value.code == "explicit_business_rejection"
        assert info.value.detail == "Saldo insuficiente cuenta [numero]"


@pytest.mark.parametrize("status,error,detail", [
    (400, {"message": "Cantidad invalida"}, "HTTP 400: Cantidad invalida"),
    (422, {"message": "Saldo insuficiente cuenta 900001", "code": "E42"},
     "HTTP 422 E42: Saldo insuficiente cuenta [numero]"),
    (403, None, "HTTP 403"),
])
def test_submit_http_4xx_refusal_is_a_rejection_with_its_detail(status, error, detail):
    broker, http = broker_with(lambda r: httpx.Response(status, json={"data": None, "error": error}))
    with http, pytest.raises(BrokerRejected) as info:
        broker.submit(intent(side="SELL"))
    assert info.value.code == "explicit_http_rejection" and info.value.detail == detail


@pytest.mark.parametrize("status", [408, 409, 500, 503])
def test_submit_http_answers_that_do_not_prove_a_refusal_stay_unknown(status):
    broker, http = broker_with(lambda r: httpx.Response(status, json={"data": None, "error": {"message": "x"}}))
    with http, pytest.raises(IOLApiResponseError) as info:
        broker.submit(intent())
    assert info.value.status_code == status


def test_submit_http_rejection_never_carries_the_user_name():
    def handler(request):
        if request.url.path == "/auth/token":
            return httpx.Response(200, json=token("a"))
        return httpx.Response(400, json={"data": None, "error": {"message": "orden rechazada para secret-user"}})
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = IOLApiClient(IOLApiAuth("secret-user", "pw", http_client=http, base_url=BASE), http)
        broker = IOLApiExecutionBroker(client, read_order=lambda *a: None, read_account=lambda *a: None)
        with pytest.raises(BrokerRejected) as info:
            broker.submit(intent())
    assert info.value.detail == "HTTP 400: orden rechazada para [usuario]"


@pytest.mark.parametrize("data,ok", [
    ({"order_id": "770055", "status": "cancelled", "cancelled": True}, True),
    ({"order_id": "770055", "status": "pending", "cancelled": False}, False),
    ({"order_id": "770056", "status": "cancelled", "cancelled": True}, False),
])
def test_cancel_requires_confirmation(data, ok):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json=envelope(data))
    broker, http = broker_with(handler)
    with http:
        if ok:
            broker.cancel("770055")
        else:
            with pytest.raises(ValueError):
                broker.cancel("770055")
    assert seen == [("DELETE", "/broker/orders/770055")]


def test_broker_refuses_another_client_or_missing_readers():
    with pytest.raises(TypeError):
        IOLApiExecutionBroker(object(), read_order=lambda *a: None, read_account=lambda *a: None)
    client, http = client_for(lambda r: pytest.fail("network forbidden"))
    with http:
        with pytest.raises(TypeError):
            IOLApiExecutionBroker(client, read_order=None, read_account=lambda *a: None)
        with pytest.raises(TypeError):
            IOLApiExecutionBroker(client, read_order=lambda *a: None, read_account=lambda *a: None,
                                  prove_account="yes")


def test_account_proof_is_injected_and_required():
    proved = []
    broker, http = broker_with(lambda r: pytest.fail("network forbidden"), prove_account=proved.append)
    with http:
        broker.prove_account()
    assert proved == [broker.client]
    bare, http = broker_with(lambda r: pytest.fail("network forbidden"))
    with http, pytest.raises(TypeError):
        bare.prove_account()


@pytest.mark.parametrize("mode,expected,message", [
    ("accepted", "open", None), ("rejected", "rejected", "no"),
    ("http400", "rejected", "HTTP 400: Cantidad invalida"), ("http422", "rejected", "HTTP 422 E42: Sin saldo"),
    ("http409", "unknown", None), ("http500", "unknown", None), ("timeout", "unknown", None)])
def test_controller_submission_through_the_new_broker(tmp_path, mode, expected, message):
    calls = []

    def handler(request):
        calls.append(request)
        if mode == "timeout":
            raise httpx.ReadTimeout("lost", request=request)
        if mode == "http400":
            return httpx.Response(400, json={"data": None, "error": {"message": "Cantidad invalida"}})
        if mode == "http422":
            return httpx.Response(422, json={"data": None, "error": {"message": "Sin saldo", "code": "E42"}})
        if mode == "http409":
            return httpx.Response(409, json={"data": None, "error": {"message": "x"}})
        if mode == "http500":
            return httpx.Response(500, json={"data": None, "error": {"message": "x"}})
        data = ({"successful_purchase": True, "messages": [], "order_id": "770123"} if mode == "accepted"
                else {"successful_purchase": False, "messages": [{"code": "R", "message": "no"}], "order_id": "0"})
        return httpx.Response(201, json=envelope(data))
    client, http = client_for(handler)
    with http:
        broker = IOLApiExecutionBroker(client, read_order=lambda *a: pytest.fail("no fill guessed"),
                                       read_account=lambda c: AccountView("1000", {}, frozenset(), "fixture"))
        folder = tmp_path / "c"
        ExecutionController.prepare(folder, "fixture", cash="1000", fee_reserve=".01")
        with ExecutionController(folder, "fixture", broker) as c:
            local = c.submit("AAA", "BUY", 2, "100", now=datetime.now(timezone.utc))
            order = c.state["orders"][local]
            assert order["state"] == expected and order.get("broker_message") == message
            assert Decimal(c.state["cash"]) == Decimal("1000" if expected == "rejected" else "798")
            if expected == "unknown":
                assert order["submit_error"] in ("IOLApiResponseError", "IOLAPIError")
    assert len(calls) == 1
