"""Readers for IOL's new API, offline: account view, order view, charges, account proof
and the date windows of order reads.

HTTP goes through httpx.MockTransport or a fake client. Every symbol, account, order
number, amount and date here is invented.
"""
import logging
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest

from argbot.brokers.iol.iolapi import IOLApiClient, IOLApiExecutionBroker
from argbot.brokers.iol.iolapi_readers import (ART, CASH_BASIS, CHARGE_DAYS, NOT_POSTED, PROOF_DAYS,
                                               PROOF_ORDERS, AccountNotProven, IOLApiReaders, has_proof_orders,
                                               normalize_account, normalize_order, proof_orders,
                                               prove_account, refusal_diagnosis, signed, t1_cash)
from argbot.execution import AccountView, ExecutionBlocked, ExecutionController

BASE = "https://iolapi.invalid"
ACCOUNT = "IOL:inversion_Argentina_Pesos:900001"
TODAY = date(2030, 3, 15)
NUMBERS = ("770101", "770102", "770103", "770104")
SECRETS = ("900001",) + NUMBERS
OPS = "/broker/accounts/activities/operations"
FEES = ("4", "0.84", "0.16")  # commission, vat, other: 5 in all


class FakeAuth:
    base_url = BASE

    def headers(self):
        return {"Authorization": "Bearer test", "Accept": "application/json"}

    def invalidate_access_token(self):
        pass


def envelope(data, **meta):
    return {"meta": {"status_code": 200, **meta}, "data": data, "error": None}


def listing(rows):
    return httpx.Response(200, json=envelope(rows, total_count=len(rows)))


def client_for(handler):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return IOLApiClient(FakeAuth(), http), http


# -- account view ----------------------------------------------------------------

def balances(t0="1500.5", t1="300", committed_t0="0"):
    def block(t0v, t1v):
        return {"t0": t0v, "t1": t1v, "t2": 0, "t3": 0}
    return {"ars": {"currency": "ARS", "totals": block(t0, t1), "available": block(t0, t1),
                    "committed": block(committed_t0, 0), "available_for_withdrawal": t0},
            "usd": {"currency": "USD", "totals": block(0, 0), "available": block(0, 0),
                    "committed": block(0, 0), "available_for_withdrawal": 0}}


def position(symbol, qty):
    return {"instrument": {"symbol": symbol, "lot_size": 1, "minimum_quantity": 1}, "quantity": qty,
            "availability": {"quantity_available": qty, "quantity_held": 0, "quantity_pending": 0}}


def positions(*rows, account="AR"):
    # `account` is the country code, never an account number.
    return {"account": account, "currency": "ARS", "positions": list(rows), "positions_count": len(rows)}


def pending(*numbers):
    return [{"order_id": n, "status": "pending"} for n in numbers]


def test_account_view_from_balances_positions_and_pending():
    view = normalize_account(balances(), positions(position("AAA", 5), position("BBB", 2)),
                             pending("770150"), ACCOUNT)
    assert view == AccountView("1800.5", {"AAA": 5, "BBB": 2}, frozenset({"770150"}), ACCOUNT,
                               "available.t0+t1")
    assert CASH_BASIS == "available.t0+t1"


def test_rows_of_one_symbol_add_up():
    view = normalize_account(balances(), positions(position("AAA", 5), position("AAA", 3)), [], ACCOUNT)
    assert view.positions == {"AAA": 8}


def test_cash_hypothesis_is_isolated():
    # A negative bucket (a buy not yet settled) is kept, not refused.
    assert t1_cash(balances(t0="20", t1="-6")) == Decimal("14")
    broken = balances()
    del broken["ars"]["available"]["t1"]
    with pytest.raises(ValueError):
        t1_cash(broken)


@pytest.mark.parametrize("change", [
    lambda b: b["ars"].update(currency="USD"),
    lambda b: b.update(ars=None),
    lambda b: b["ars"].update(totals={"t0": 1}),
    lambda b: b["ars"]["committed"].update(t2="x"),
    lambda b: b["ars"]["available"].update(t0=True),
])
def test_cash_refuses_incomplete_balances(change):
    data = balances()
    change(data)
    with pytest.raises((ValueError, TypeError)):
        t1_cash(data)


@pytest.mark.parametrize("value", [True, None, "abc", "NaN", "Infinity", [1]])
def test_signed_amounts_must_be_finite_numbers(value):
    with pytest.raises(ValueError):
        signed(value)


@pytest.mark.parametrize("change", ["pending_status", "duplicate", "count", "fraction", "no_symbol"])
def test_account_view_fails_closed(change):
    pend = pending("770150")
    pos = positions(position("AAA", 5))
    if change == "pending_status":
        pend[0]["status"] = "completed"
    elif change == "duplicate":
        pend.append({"order_id": "770150", "status": "pending"})
    elif change == "count":
        pos["positions_count"] = 2
    elif change == "fraction":
        pos["positions"][0]["quantity"] = 1.5
    elif change == "no_symbol":
        pos["positions"][0]["instrument"]["symbol"] = ""
    with pytest.raises(ValueError):
        normalize_account(balances(), pos, pend, ACCOUNT)


# -- order view ------------------------------------------------------------------

def operation(**over):
    """IOL's operations row for a filled buy of 10 AAA at 100 (order 770111)."""
    row = {"order_id": "770111", "ticket_id": "51", "order_date": "2030-03-15T12:30:05.5",
           "execution_date": "2030-03-15T12:30:00", "type": "Compra", "status": "completed",
           "symbol": "AAA", "description": "Aaa", "asset_type": "STOCKS", "term": "T1", "currency": "ARS",
           "order": {"qty": 10, "price": 100, "amount": 0},
           "executed": {"qty": 10, "price": 100, "amount": 1000}}
    row.update(over)
    return row


def activity(order_id="770111", kind="Buy", qty=10, gross="1000", fees=FEES, **over):
    total = sum(Decimal(f) for f in fees)
    net = -(Decimal(gross) + total) if kind == "Buy" else Decimal(gross) - total
    row = {"id": order_id, "ticket_id": "51", "activity_type": kind, "account_type": "CI AR$",
           "trade_date": "2030-03-15T12:30:00", "settlement_date": "2030-03-18T00:00:00", "qty": qty,
           "price": 100, "currency": "ARS", "net_amount": float(net),
           "fees": {"commission": float(fees[0]), "vat": float(fees[1]), "other": float(fees[2])},
           "status": "completed"}
    row.update(over)
    return row


NOTHING_EXECUTED = {"execution_date": "", "ticket_id": "0", "executed": {"qty": 0, "price": 0, "amount": 0}}


def test_filled_order_with_its_charges():
    view = normalize_order(operation(), [activity(), activity(order_id="0", kind="Credit")], ACCOUNT)
    assert (view.broker_id, view.symbol, view.side, view.status) == ("770111", "AAA", "BUY", "filled")
    assert (view.requested_quantity, view.filled_quantity) == (10, 10)
    assert (Decimal(view.gross), Decimal(view.fees), Decimal(view.limit)) == (1000, 5, 100)
    assert view.settlement == "a24horas" and view.account_id == ACCOUNT
    # A one-digit fraction and no offset: an Argentine time (parse_timestamp, Python 3.10 too).
    assert view.submitted_at == "2030-03-15T12:30:05.500000-03:00"
    assert (view.source_submitted_at, view.time_basis) == ("2030-03-15T12:30:05.5", "explicit_ART_convention")


def test_an_explicit_offset_is_kept_as_given():
    view = normalize_order(operation(order_date="2030-03-15T15:30:05+00:00"), [activity()], ACCOUNT)
    assert view.submitted_at == "2030-03-15T15:30:05+00:00"


def test_sale_charges_reconcile_the_other_way():
    view = normalize_order(operation(type="Venta"), [activity(kind="Sell")], ACCOUNT)
    assert view.side == "SELL" and Decimal(view.fees) == 5


def test_charges_split_over_several_rows_add_up():
    rows = [activity(qty=6, gross="600", fees=("2", "0.42", "0.08")),
            activity(qty=4, gross="400", fees=("2", "0.42", "0.08"))]
    assert Decimal(normalize_order(operation(), rows, ACCOUNT).fees) == 5


@pytest.mark.parametrize("term,settlement", [("T0", "inmediata"), ("T1", "a24horas"),
                                             ("T2", "a48horas"), ("T3", "a72horas")])
def test_terms_map_to_the_v2_settlement_names(term, settlement):
    assert normalize_order(operation(term=term), [activity()], ACCOUNT).settlement == settlement


def test_completed_short_of_the_request_is_cancelled_with_its_executions():
    # The last change comes after the execution: order_date is not the submission.
    row = operation(order={"qty": 8, "price": 100, "amount": 0}, executed={"qty": 3, "price": 100, "amount": 300},
                    order_date="2030-03-15T13:40:00.25", execution_date="2030-03-15T12:10:00")
    view = normalize_order(row, [activity(qty=3, gross="300")], ACCOUNT)
    assert (view.status, view.filled_quantity, Decimal(view.gross)) == ("cancelled", 3, 300)


def test_cancelled_without_executions():
    view = normalize_order(operation(status="cancelled", **NOTHING_EXECUTED), [], ACCOUNT)
    assert (view.status, view.filled_quantity, view.gross, view.fees) == ("cancelled", 0, "0", "0")


def test_open_and_rejected_orders():
    open_row = operation(status="pending", **NOTHING_EXECUTED)
    assert normalize_order(open_row, [], ACCOUNT).status == "open"
    assert normalize_order(dict(open_row, status="rejected"), [], ACCOUNT).status == "rejected"


SIDE_KINDS = [("Compra", "Buy", "BUY"), ("Venta", "Sell", "SELL")]


def unposted(case, kind, filled):
    """Activity rows that do not cover `filled` shares yet."""
    gross = str(filled * 100)
    return {"no_rows": [], "row_not_completed": [activity(kind=kind, qty=filled, gross=gross, status="pending")],
            "fewer_shares": [activity(kind=kind, qty=filled - 1, gross=str((filled - 1) * 100))]}[case]


UNPOSTED = ["no_rows", "row_not_completed", "fewer_shares"]


@pytest.mark.parametrize("case", UNPOSTED + ["all_posted"])
@pytest.mark.parametrize("type_,kind,side", SIDE_KINDS)
@pytest.mark.parametrize("filled", [4, 10])  # 10: all executed, still listed as pending
def test_a_partly_executed_order_still_in_the_book_is_open_with_provisional_charges(case, type_, kind, side, filled):
    """Zero even with charges already posted: a charge that moves on an open order is a correction."""
    row = operation(status="pending", type=type_, executed={"qty": filled, "price": 100, "amount": filled * 100})
    acts = [activity(kind=kind, qty=filled, gross=str(filled * 100))] if case == "all_posted" \
        else unposted(case, kind, filled)
    view = normalize_order(row, acts, ACCOUNT)
    assert (view.side, view.status, view.filled_quantity, Decimal(view.gross)) == (side, "open", filled, filled * 100)
    assert (view.fees, view.fees_provisional) == ("0", True)


def test_only_an_open_order_with_executions_has_provisional_charges():
    assert not normalize_order(operation(), [activity()], ACCOUNT).fees_provisional
    assert not normalize_order(operation(status="pending", **NOTHING_EXECUTED), [], ACCOUNT).fees_provisional
    with pytest.raises(ValueError, match="Charges without executions"):
        normalize_order(operation(status="pending", **NOTHING_EXECUTED), [activity()], ACCOUNT)
    with pytest.raises(ValueError, match="Missing operation time"):  # an unknown shape still fails closed
        normalize_order(operation(status="pending", execution_date=""), [], ACCOUNT)


@pytest.mark.parametrize("case", UNPOSTED)
@pytest.mark.parametrize("type_,kind,side", SIDE_KINDS)
@pytest.mark.parametrize("status,filled", [("completed", 10), ("completed", 4), ("cancelled", 4)])
def test_an_order_that_ended_needs_every_charge_posted(case, type_, kind, side, status, filled):
    row = operation(status=status, type=type_, executed={"qty": filled, "price": 100, "amount": filled * 100})
    with pytest.raises(ValueError, match=NOT_POSTED):
        normalize_order(row, unposted(case, kind, filled), ACCOUNT)
    view = normalize_order(row, [activity(kind=kind, qty=filled, gross=str(filled * 100))], ACCOUNT)
    assert Decimal(view.fees) == 5 and not view.fees_provisional
    assert view.status == ("filled" if filled == 10 else "cancelled")


@pytest.mark.parametrize("change", [
    lambda r, a: r.update(status="finished"),
    lambda r, a: r.update(type="Suscripcion"),
    lambda r, a: r.update(term="T9"),
    lambda r, a: r.update(currency="USD"),
    lambda r, a: r["order"].update(price=0),
    lambda r, a: r["executed"].update(qty=11, amount=1100),
    lambda r, a: r["executed"].update(amount=0),
    lambda r, a: r.update(status="completed", **NOTHING_EXECUTED),
    lambda r, a: r.update(status="rejected"),
    lambda r, a: r.update(execution_date=""),
    lambda r, a: r.update(order_date=""),
    lambda r, a: a[0].update(activity_type="Sell"),
    lambda r, a: a[0].update(currency="USD"),
    lambda r, a: a[0].update(net_amount=-1005.01),
    lambda r, a: a.append(activity(qty=1, gross="100")),
])
def test_order_view_fails_closed(change):
    row, acts = operation(), [activity()]
    change(row, acts)
    with pytest.raises(ValueError):
        normalize_order(row, acts, ACCOUNT)


@pytest.mark.parametrize("row,acts,message", [
    (operation(status="cancelled", **NOTHING_EXECUTED), [activity()], "Charges without executions"),
    (operation(status="pending", **dict(NOTHING_EXECUTED, execution_date="2030-03-15T12:30:00")), [],
     "Execution time without executions"),
])
def test_nothing_executed_carries_no_charge_and_no_execution_time(row, acts, message):
    with pytest.raises(ValueError, match=message):
        normalize_order(row, acts, ACCOUNT)


# -- account proof ---------------------------------------------------------------

def book_order(local_id, number, created_at, *, symbol="AAA", side="BUY", qty=10, limit="100",
               state="filled", filled=None):
    filled = (qty if state == "filled" else 0) if filled is None else filled
    return {"local_id": local_id, "symbol": symbol, "side": side, "quantity": qty, "limit": limit,
            "state": state, "filled": filled, "gross": str(filled * 100), "fees": "5" if filled else "0",
            "hold": "0", "created_at": created_at, "broker_id": number}


def book(*orders):
    return {order["local_id"]: order for order in orders}


def recent_book():
    """Four recent numbered orders (the three newest are checked), one never numbered,
    one older than the window."""
    return book(
        book_order("L1", NUMBERS[0], "2030-03-15T14:05:00+00:00"),
        book_order("L2", NUMBERS[1], "2030-03-14T15:00:00+00:00", symbol="BBB", side="SELL", qty=4,
                   limit="250.5"),
        book_order("L3", NUMBERS[2], "2030-03-13T13:40:00+00:00", symbol="CCC", state="cancelled"),
        book_order("L4", NUMBERS[3], "2030-03-12T13:40:00+00:00", symbol="DDD"),
        book_order("L5", None, "2030-03-15T15:00:00+00:00", symbol="EEE", state="rejected"),
        book_order("L6", "770001", "2030-01-10T14:00:00+00:00", symbol="FFF"),
    )


def row_for(order, **over):
    """IOL's operations row for a book order."""
    row = {"order_id": order["broker_id"], "ticket_id": "0", "order_date": "2030-03-15T10:00:00.5",
           "execution_date": "", "type": "Compra" if order["side"] == "BUY" else "Venta",
           "status": "completed", "symbol": order["symbol"], "term": "T1", "currency": "ARS",
           "order": {"qty": order["quantity"], "price": float(order["limit"]), "amount": 0},
           "executed": {"qty": 0, "price": 0, "amount": 0}}
    row.update(over)
    return row


def answering(orders, *, change=None, seen=None):
    """Answers each number's lookup with the book's own order, as IOL would."""
    by_number = {o["broker_id"]: o for o in orders.values() if o["broker_id"]}

    def handler(request):
        if seen is not None:
            seen.append(request)
        assert request.method == "GET" and request.url.path == OPS
        number = request.url.params["transaction_id"]
        rows = [row_for(by_number[number])] if number in by_number else []
        return listing(change(number, rows) if change else rows)
    return handler


def only(number, edit):
    return lambda n, rows: edit(rows) if n == number else rows


def readers_for(orders, today=TODAY, **over):
    return IOLApiReaders(account_id=ACCOUNT, book=orders, today=lambda: today, **over)


def test_proof_checks_the_three_newest_numbered_orders_from_their_own_dates():
    orders, seen = recent_book(), []
    client, http = client_for(answering(orders, seen=seen))
    with http:
        assert prove_account(client, orders, TODAY) == PROOF_ORDERS
    asked = [tuple(r.url.params[k] for k in ("transaction_id", "start_date", "end_date", "state", "country"))
             for r in seen]
    assert asked == [(NUMBERS[0], "2030-03-15", "2030-03-15", "all", "AR"),
                     (NUMBERS[1], "2030-03-14", "2030-03-15", "all", "AR"),
                     (NUMBERS[2], "2030-03-13", "2030-03-15", "all", "AR")]


def test_only_recent_finished_numbered_orders_are_candidates():
    orders = recent_book()
    orders["L7"] = book_order("L7", "770105", "2030-03-15T16:00:00+00:00", symbol="GGG", state="open")
    assert [o["broker_id"] for o in proof_orders(orders, TODAY)] == list(NUMBERS[:3])
    # The window includes its first day, PROOF_DAYS back, and nothing after today.
    assert TODAY - timedelta(days=PROOF_DAYS) == date(2030, 2, 13)
    edge = book(book_order("W1", "770141", "2030-02-13T15:00:00+00:00"),
                book_order("W2", "770142", "2030-02-12T15:00:00+00:00"),
                book_order("W3", "770143", "2030-03-16T15:00:00+00:00"))
    assert [o["broker_id"] for o in proof_orders(edge, TODAY)] == ["770141"]


def test_readers_carry_the_configured_identity_only_after_the_proof():
    orders, seen = recent_book(), []
    proof = answering(orders)

    def handler(request):
        path = request.url.path
        seen.append(path)
        if path == OPS and "transaction_id" in request.url.params:
            return proof(request)
        if path == OPS:
            assert request.url.params["state"] == "pending"
            return listing([])
        if path == "/broker/accounts/AR/balances":
            return httpx.Response(200, json=envelope(balances()))
        if path == "/broker/accounts/AR/positions":
            return httpx.Response(200, json=envelope(positions()))
        raise AssertionError("unexpected request")
    client, http = client_for(handler)
    readers = readers_for(orders)
    with http:
        first = readers.account(client)
        second = readers.account(client)
    assert first.account_id == second.account_id == ACCOUNT  # never positions.account
    # The proof is spent once; each account view then reads its three lists.
    assert len(seen) == PROOF_ORDERS + 6 and seen.count(OPS) == PROOF_ORDERS + 2


@pytest.mark.parametrize("change,reason", [
    (only(NUMBERS[0], lambda rows: []), "order_not_found"),
    (only(NUMBERS[2], lambda rows: []), "order_not_found"),  # every checked order must be there
    (only(NUMBERS[1], lambda rows: [dict(rows[0], symbol="ZZZ")]), "order_mismatch"),
    (only(NUMBERS[1], lambda rows: [dict(rows[0], type="Compra")]), "order_mismatch"),  # booked as a sale
    (only(NUMBERS[0], lambda rows: [dict(rows[0], order={"qty": 11, "price": 100.0, "amount": 0})]),
     "order_mismatch"),
    (only(NUMBERS[1], lambda rows: [dict(rows[0], order={"qty": 4, "price": 250.0, "amount": 0})]),
     "order_mismatch"),
    (only(NUMBERS[0], lambda rows: [dict(rows[0], order_id="770199")]), "order_mismatch"),
    (only(NUMBERS[0], lambda rows: rows + rows), "order_mismatch"),  # filter ignored or ambiguous
])
def test_mismatch_refuses_and_nothing_falls_back(change, reason):
    orders, seen = recent_book(), []
    client, http = client_for(answering(orders, change=change, seen=seen))
    readers = readers_for(orders, identity_check=lambda: pytest.fail("the identity check was called"))
    with http:
        with pytest.raises(AccountNotProven) as caught:
            readers.prove(client)
        sent = len(seen)
        # The refusal is kept: every view stays refused and no request is spent again.
        for call in (lambda: readers.account(client), lambda: readers.order(client, NUMBERS[0]),
                     lambda: readers.prove(client)):
            with pytest.raises(AccountNotProven, match=reason):
                call()
    assert caught.value.reason == reason and len(seen) == sent


UNPROVABLE = [
    {},
    book(book_order("L1", None, "2030-03-15T14:05:00+00:00", state="rejected")),
    book(book_order("L1", "770001", "2030-01-10T14:00:00+00:00")),
    book(book_order("L1", "770001", "2030-03-15T14:05:00+00:00", state="open")),
]


@pytest.mark.parametrize("orders", UNPROVABLE)
def test_no_recent_orders_refuses_without_any_request(orders):
    """Without an identity check, a book with no recent finished order cannot be proven."""
    assert not has_proof_orders(orders, TODAY) and has_proof_orders(recent_book(), TODAY)
    client, http = client_for(lambda request: pytest.fail("no request without a known order"))
    readers = readers_for(orders)
    with http:
        for call in (lambda: readers.account(client), lambda: readers.order(client, "770001")):
            with pytest.raises(AccountNotProven, match="no_recent_orders"):
                call()


@pytest.mark.parametrize("orders", UNPROVABLE)
def test_no_recent_orders_accepts_the_identity_check_once_per_reader(orders):
    checks = []
    client, http = client_for(lambda request: pytest.fail("the proof itself sends nothing here"))
    before = deepcopy(orders)
    readers = readers_for(orders, identity_check=lambda: checks.append(1) or ACCOUNT)
    with http:
        assert readers.prove(client) == readers.prove(client) == ACCOUNT
        assert checks == [1] and orders == before
        # Another session's readers start unproven: they check again.
        readers_for(orders, identity_check=lambda: checks.append(2) or ACCOUNT).prove(client)
    assert checks == [1, 2]


def failing_check():
    raise RuntimeError("account 900001 order 770101")


@pytest.mark.parametrize("check,reason", [
    (failing_check, "v2_check_failed"),
    (lambda: ACCOUNT + "2", "v2_account_mismatch"),
    (lambda: "900001", "v2_account_mismatch"),
    (lambda: None, "v2_account_mismatch"),
    (lambda: True, "v2_account_mismatch"),
])
def test_a_failed_identity_check_refuses_every_view_and_names_no_number(caplog, check, reason):
    caplog.set_level(logging.DEBUG)
    checks = []
    client, http = client_for(lambda request: pytest.fail("no request after a refusal"))
    readers = readers_for({}, identity_check=lambda: checks.append(1) or check())
    refusals = []
    with http:
        for call in (lambda: readers.prove(client), lambda: readers.account(client),
                     lambda: readers.order(client, "770001")):
            with pytest.raises(AccountNotProven) as caught:
                call()
            refusals.append(caught.value)
    assert [r.reason for r in refusals] == [reason] * 3 and checks == [1]
    assert all(r.__cause__ is None for r in refusals)
    texts = [str(r) + repr(r) for r in refusals] + [r.getMessage() for r in caplog.records]
    assert not [text for text in texts if any(secret in text for secret in SECRETS)]


def test_recent_orders_prove_the_account_without_the_identity_check():
    orders = recent_book()
    client, http = client_for(answering(orders))
    readers = readers_for(orders, identity_check=lambda: pytest.fail("the identity check was called"))
    with http:
        assert readers.prove(client) == ACCOUNT


def test_readers_need_the_identity_the_book_and_positive_windows():
    with pytest.raises(ValueError):
        IOLApiReaders(account_id=" ", book={})
    with pytest.raises(TypeError):
        IOLApiReaders(account_id=ACCOUNT, book=None)
    with pytest.raises(ValueError):
        IOLApiReaders(account_id=ACCOUNT, book={}, order_days=0)
    with pytest.raises(TypeError):
        IOLApiReaders(account_id=ACCOUNT, book={}, identity_check=ACCOUNT)
    with pytest.raises(ValueError):
        AccountNotProven("some_other_reason")


def offline(request):
    raise httpx.ConnectError("offline", request=request)


@pytest.mark.parametrize("respond", [
    lambda r: httpx.Response(500, json={"data": None, "error": {"message": "x", "code": "E"}}),
    lambda r: httpx.Response(401, json={}),
    offline,
    lambda r: httpx.Response(200, text="not json"),
    lambda r: httpx.Response(200, json=envelope([], total_count=3)),  # a short page
    lambda r: httpx.Response(200, json=envelope([{"order_id": NUMBERS[0]}], total_count=1)),
])
def test_read_failure_refuses(respond):
    client, http = client_for(respond)
    readers = readers_for(recent_book(), identity_check=lambda: pytest.fail("the identity check was called"))
    with http:
        with pytest.raises(AccountNotProven, match="read_failed"):
            readers.prove(client)
        with pytest.raises(AccountNotProven, match="read_failed"):
            readers.account(client)


def test_refusals_carry_no_account_or_order_number(caplog):
    caplog.set_level(logging.DEBUG)
    refusals = []
    for respond in (answering(recent_book(), change=only(NUMBERS[1], lambda rows: [dict(rows[0], symbol="ZZZ")])),
                    lambda r: httpx.Response(500, text="account 900001 order 770101"),
                    lambda r: httpx.Response(404, json={"data": None,
                                                        "error": {"message": "770101 of 900001", "code": "NF"}})):
        client, http = client_for(respond)
        with http, pytest.raises(AccountNotProven) as caught:
            readers_for(recent_book()).account(client)
        refusals.append(caught.value)
    assert [r.reason for r in refusals] == ["order_mismatch", "read_failed", "read_failed"]
    assert all(r.__cause__ is None for r in refusals)
    texts = [str(r) for r in refusals] + [repr(r) for r in refusals]
    # httpx logs whole URLs, transaction_id included: live wiring must silence it.
    texts += [record.getMessage() for record in caplog.records if record.name.startswith("argbot")]
    assert not [text for text in texts if any(secret in text for secret in SECRETS)]


def test_an_unproven_session_blocks_every_order(tmp_path):
    seen = []
    client, http = client_for(lambda request: seen.append(request) or pytest.fail("nothing to prove with"))
    readers = readers_for({})
    with http:
        broker = IOLApiExecutionBroker(client, read_order=readers.order, read_account=readers.account,
                                       prove_account=readers.prove)
        folder = tmp_path / "c"
        ExecutionController.prepare(folder, ACCOUNT, cash="1000", fee_reserve=".01")
        with ExecutionController(folder, ACCOUNT, broker) as c:
            for side in ("BUY", "SELL"):
                with pytest.raises(ExecutionBlocked, match="AccountNotProven"):
                    c.submit("AAA", side, 1, "100", now=datetime.now(timezone.utc))
            assert not c.exits_only and c.state["orders"] == {}
            last = c.state["last_reconciliation"]
            assert (last["ok"], last["reason"]) == (False, "AccountNotProven")
        with pytest.raises(AccountNotProven):
            broker.prove_account()
    assert seen == []


# -- order reads -----------------------------------------------------------------

class FakeReadClient:
    def __init__(self, rows, acts=(), pend=()):
        self.rows, self.acts, self.pend = rows, list(acts), list(pend)
        self.calls = []

    def positions(self, country):
        self.calls.append("positions")
        return positions(position("AAA", 10))

    def balances(self, country):
        self.calls.append("balances")
        return balances()

    def operations(self, start, end, **filters):
        self.calls.append(("operations", start, end, tuple(sorted(filters.items()))))
        return self.pend if filters.get("state") == "pending" else self.rows

    def activities(self, start, end, **filters):
        self.calls.append(("activities", start, end))
        return self.acts


def proven_readers(today=TODAY, created_at="2030-03-14T14:00:00+00:00"):
    """Readers whose session already proved the account with order 770111."""
    mine = book_order("L111", "770111", created_at)
    readers = IOLApiReaders(account_id=ACCOUNT, book=book(mine), today=lambda: today)
    assert readers.prove(FakeReadClient([row_for(mine)])) == ACCOUNT
    return readers


def test_readers_look_up_by_number_within_a_window():
    readers = proven_readers()
    client = FakeReadClient([operation()], [activity()])
    view = readers.order(client, "770111")
    assert view.status == "filled" and view.account_id == ACCOUNT
    # No positions read: they name no account, the session's proof stands for it.
    assert client.calls == [("operations", date(2030, 3, 5), TODAY,
                             (("country", "AR"), ("state", "all"), ("transaction_id", "770111"))),
                            ("activities", date(2030, 3, 5), TODAY)]
    account = readers.account(FakeReadClient([], pend=pending("770150")))
    assert account.open_order_ids == frozenset({"770150"}) and account.account_id == ACCOUNT


@pytest.mark.parametrize("rows", [[], [operation(), operation()], [operation(order_id="770112")]])
def test_readers_refuse_missing_or_ambiguous_orders(rows):
    with pytest.raises(ValueError):
        proven_readers().order(FakeReadClient(rows, [activity()]), "770111")


READER_LOG = "argbot.brokers.iol.iolapi_readers"


def test_a_refused_order_logs_a_diagnosis_without_amounts_or_numbers(caplog):
    caplog.set_level(logging.DEBUG)
    row = operation(order={"qty": 8, "price": 123.45, "amount": 0},
                    executed={"qty": 3, "price": 123.45, "amount": 370.35})
    acts = [activity(qty=2, gross="246.9"), activity(qty=1, gross="123.45", status="pending"),
            activity(order_id="770112", status="cancelled")]  # another order's row is not counted
    with pytest.raises(ValueError, match=NOT_POSTED):
        proven_readers().order(FakeReadClient([row], acts), "770111")
    (record,) = [r for r in caplog.records if r.name == READER_LOG]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == ("Order refused: status=completed executed=3 requested=8 "
                                   "activity_rows=2 activity_statuses=completed,pending")
    for private in ("770111", "770112", "900001", "123.45", "370.35", "246.9", "AAA"):
        assert private not in record.getMessage()


def test_an_unknown_status_is_named_and_an_accepted_order_logs_nothing(caplog):
    partial = operation(status="partially_filled", executed={"qty": 4, "price": 100, "amount": 400})
    with pytest.raises(ValueError, match="Unsupported order state"):
        proven_readers().order(FakeReadClient([partial]), "770111")
    assert "status=partially_filled executed=4 requested=10 activity_rows=0 activity_statuses=none" in caplog.text
    caplog.clear()
    assert proven_readers().order(FakeReadClient([dict(partial, status="pending")]), "770111").fees_provisional
    assert not [r for r in caplog.records if r.name == READER_LOG]


@pytest.mark.parametrize("row", [
    None, [], {}, {"order_id": "770111", "status": "order 770111 of 900001 for 1005.00"},
    {"order_id": "770111", "status": {"x": "770111"}, "order": 7, "executed": {"qty": "100.5 ARS"}},
    {"order_id": "770111", "status": "x" * 500, "order": {"qty": None}, "executed": {"qty": True}},
])
@pytest.mark.parametrize("acts", [None, "770111", [None, {"id": "770111", "status": "770111"}, {"id": "770111"}]])
def test_the_diagnosis_accepts_any_shape_and_never_quotes_it(row, acts):
    text = refusal_diagnosis(row, acts)
    assert text.startswith("status=unrecognized executed=invalid requested=invalid activity_rows=")
    for private in ("770111", "900001", "1005", "100.5", "xx"):
        assert private not in text


def test_controller_closes_an_order_only_once_charges_are_posted(tmp_path):
    """An execution read before its charge activity is set aside, then closes."""
    stamp = (datetime.now(timezone.utc) + timedelta(seconds=30)).astimezone(ART).replace(tzinfo=None).isoformat()
    reads = FakeReadClient([operation(order_id="770201", order={"qty": 2, "price": 100, "amount": 0},
                                      executed={"qty": 2, "price": 100, "amount": 200},
                                      order_date=stamp, execution_date=stamp)])
    acts = reads.acts
    readers = proven_readers(today=datetime.now(ART).date(), created_at=datetime.now(timezone.utc).isoformat())

    def handler(request):
        return httpx.Response(201, json=envelope({"successful_purchase": True, "messages": [],
                                                  "order_id": "770201"}))
    client, http = client_for(handler)
    with http:
        broker = IOLApiExecutionBroker(client, read_order=lambda c, i: readers.order(reads, i),
                                       read_account=lambda c: AccountView(
                                           "1000", {"AAA": 2} if acts else {}, frozenset(), ACCOUNT))
        folder = tmp_path / "c"
        ExecutionController.prepare(folder, ACCOUNT, cash="1000", fee_reserve=".01")
        with ExecutionController(folder, ACCOUNT, broker) as c:
            local = c.submit("AAA", "BUY", 2, "100", now=datetime.now(timezone.utc) - timedelta(seconds=5))
            assert c.reconcile() is False and c.exits_only and c.failure == "ValueError"
            assert c.state["orders"][local]["state"] == "open"
            acts.append(activity(order_id="770201", qty=2, gross="200", fees=("1", "0.2", "0.1")))
            assert c.reconcile() is True
            order = c.state["orders"][local]
            assert (order["state"], order["filled"], Decimal(order["fees"])) == ("filled", 2, Decimal("1.3"))


# -- old orders: the lookup window follows the booked date ----------------------

def booked_at(day, hour=14):
    return datetime(day.year, day.month, day.day, hour, 5, tzinfo=timezone.utc).isoformat()


def dated_order(local_id, number, day, *, symbol="AAA", qty=10, filled=10):
    return book_order(local_id, number, booked_at(day), symbol=symbol, qty=qty, filled=filled,
                      state="filled" if filled else "cancelled")


def dated_row(o):
    stamp = datetime.fromisoformat(o["created_at"]).astimezone(ART).replace(tzinfo=None).isoformat()
    filled = o["filled"]
    return {"order_id": o["broker_id"], "ticket_id": "1" if filled else "0", "order_date": stamp,
            "execution_date": stamp if filled else "", "type": "Compra",
            "status": "completed" if filled == o["quantity"] else "cancelled",
            "symbol": o["symbol"], "term": "T1", "currency": "ARS",
            "order": {"qty": o["quantity"], "price": 100, "amount": 0},
            "executed": {"qty": filled, "price": 100 if filled else 0, "amount": filled * 100}}


class DatedIOL:
    """operations and activities filtered by their date range, as IOL's list endpoints are."""

    def __init__(self, orders, *, charge_delay=0):
        self.orders = list(orders)
        self.charge_delay = charge_delay
        self.calls = []

    def _day(self, o):
        return datetime.fromisoformat(o["created_at"]).astimezone(ART).date()

    def operations(self, start, end, **filters):
        self.calls.append(("operations", start, end, filters.get("transaction_id")))
        return [dated_row(o) for o in self.orders if start <= self._day(o) <= end
                and filters.get("transaction_id") in (None, o["broker_id"])]

    def activities(self, start, end, **filters):
        self.calls.append(("activities", start, end))
        rows = []
        for o in self.orders:
            posted = self._day(o) + timedelta(days=self.charge_delay)
            if o["filled"] and start <= posted <= end:
                rows.append(activity(order_id=o["broker_id"], qty=o["filled"], gross=str(o["filled"] * 100),
                                     trade_date=f"{posted.isoformat()}T11:00:00"))
        return rows


def dated_readers(orders, today=TODAY):
    r = IOLApiReaders(account_id=ACCOUNT, book=book(*orders), today=lambda: today)
    r.proof = True  # the account proof has its own tests; these are about the order read
    return r


OLD = dated_order("L-old", "770301", TODAY - timedelta(days=40), symbol="QA0")
RECENT = dated_order("L-new", "770302", TODAY - timedelta(days=1), symbol="QA1")


def test_a_booked_order_older_than_the_window_is_found_from_its_booked_date():
    iol = DatedIOL([OLD, RECENT])
    view = dated_readers([OLD, RECENT]).order(iol, "770301")
    assert (view.broker_id, view.status, view.filled_quantity, Decimal(view.fees)) == ("770301", "filled", 10, 5)
    booked = TODAY - timedelta(days=40)
    assert iol.calls == [("operations", booked, TODAY, "770301"),
                         ("activities", booked, booked + timedelta(days=CHARGE_DAYS))]
    # The plain ten-day window would not contain it.
    assert DatedIOL([OLD]).operations(TODAY - timedelta(days=10), TODAY, transaction_id="770301") == []


def test_a_recent_order_keeps_the_ten_day_window():
    iol = DatedIOL([OLD, RECENT])
    dated_readers([OLD, RECENT]).order(iol, "770302")
    assert iol.calls == [("operations", TODAY - timedelta(days=10), TODAY, "770302"),
                         ("activities", TODAY - timedelta(days=10), TODAY)]


def test_an_order_outside_the_book_keeps_the_ten_day_window_and_is_not_found():
    iol = DatedIOL([OLD])
    with pytest.raises(ValueError, match="Order not found"):
        dated_readers([]).order(iol, "770301")
    assert iol.calls == [("operations", TODAY - timedelta(days=10), TODAY, "770301")]


def test_an_old_booked_order_missing_at_iol_is_refused_never_absent():
    with pytest.raises(ValueError, match="Order not found"):
        dated_readers([OLD]).order(DatedIOL([]), "770301")


def test_charges_later_than_the_bounded_window_are_not_posted_never_zero():
    iol = DatedIOL([OLD], charge_delay=CHARGE_DAYS + 1)
    with pytest.raises(ValueError, match=NOT_POSTED):
        dated_readers([OLD]).order(iol, "770301")


def test_charges_inside_the_window_after_the_execution_day_are_found():
    iol = DatedIOL([OLD], charge_delay=CHARGE_DAYS)
    assert dated_readers([OLD]).order(iol, "770301").status == "filled"


def test_an_old_order_without_executions_reads_charges_from_its_booked_date():
    cancelled = dated_order("L-c", "770303", TODAY - timedelta(days=30), filled=0)
    iol = DatedIOL([cancelled])
    view = dated_readers([cancelled]).order(iol, "770303")
    booked = TODAY - timedelta(days=30)
    assert (view.status, view.filled_quantity, view.fees) == ("cancelled", 0, "0")
    assert iol.calls[-1] == ("activities", booked, booked + timedelta(days=CHARGE_DAYS))


def test_the_charge_window_is_bounded_from_the_execution_day():
    week = dated_order("L-w", "770304", TODAY - timedelta(days=12))
    iol = DatedIOL([week])
    dated_readers([week]).order(iol, "770304")
    assert iol.calls[-1] == ("activities", TODAY - timedelta(days=12), TODAY - timedelta(days=2))
    late = dated_order("L-l", "770305", TODAY - timedelta(days=11))
    iol = DatedIOL([late])
    dated_readers([late]).order(iol, "770305")
    assert iol.calls[-1][2] == TODAY - timedelta(days=1)
