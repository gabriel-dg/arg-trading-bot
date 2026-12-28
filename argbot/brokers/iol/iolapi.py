"""Client for IOL's new API (api.iolinversiones.com), the default one; v2 is the legacy API.

Source: IOL's public OpenAPI document (version 1.0.0). Every 2xx body is
{meta, data, error}; an error carries data null and error {message, code, details}.

Rules this module keeps from the v2 boundary:
- a mutation (POST, DELETE) is never replayed: a 401 or a lost answer is an
  unknown outcome for the durable controller, not a reason to log in and resend;
- no credentials are read here and no token is written to disk;
- a list whose meta.total_count disagrees with its rows fails: the spec documents
  no pagination, so a short page must not pass for the whole list;
- error texts carry no response body for logins (it can echo the user name).

A session uses one API for its whole life. Nothing here mixes it with v2.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from datetime import date, datetime
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import httpx

from argbot.brokers.iol.adapter import broker_message
from argbot.brokers.iol.exceptions import (
    IOLAPIError,
    IOLAuthError,
    IOLAuthNetworkError,
    IOLAuthRejectedError,
    IOLAuthServerError,
)
from argbot.execution import BrokerRejected, parse_timestamp

LOG = logging.getLogger("argbot.brokers.iol.iolapi")
# Session events (refused refreshes, fallback logins), fixed codes only: never a token,
# a credential or a response body.
AUTH_EVENTS = logging.getLogger("argbot.brokers.iol.auth_events")

ART = ZoneInfo("America/Argentina/Buenos_Aires")
BASE_URL = "https://api.iolinversiones.com"
TOKEN_PATH = "/auth/token"
REFRESH_MARGIN_SECONDS = 60
# The documentation gives the access token 15 minutes. The API may state a longer
# expires_in; an answer without expires_in gets the shorter documented life.
DOCUMENTED_ACCESS_SECONDS = 900
MAX_RECORDED_FAILURES = 50
_FAILURE_TEXTS = {"no_answer": "No answer", "server_error": "Server error", "refused": "Refused",
                  "unexpected_status": "Unexpected status",
                  "unrecognized_response": "Unrecognized token response",
                  "no_refresh_token": "No refresh token held", "token_refused": "Token refused"}
# Fixed namespace: the idempotency key of an order is derived from the bot's durable
# local order id, so the same intent always carries the same key. The spec asks for a
# UUID v4, so the derived bytes carry the version 4 bits.
IDEMPOTENCY_NAMESPACE = uuid.UUID("3b8e0f52-7c19-4d6a-a4e3-91f2c05d8b67")
# 4xx answers to an order that do not prove it was refused (see IOLApiExecutionBroker).
AMBIGUOUS_4XX = frozenset({408, 409})
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9.]{0,19}$")
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class IOLApiResponseError(IOLAPIError):
    """A 4xx/5xx answer. `error_code` is IOL's code when the envelope has one."""

    def __init__(self, status_code: int, message: str, *, error_code=None, body=None, error_message=None):
        self.error_code = error_code
        self.error_message = error_message  # IOL's error.message, unmasked: mask before keeping it
        super().__init__(status_code, message, body=body)


def _symbol(value: str) -> str:
    if not isinstance(value, str) or not _SYMBOL.match(value):
        raise ValueError("Invalid symbol for a URL path")
    return value


def _day(value: date) -> str:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise TypeError("Expected a date")
    return value.isoformat()


def _positive_number(value) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and value > 0


def auth_failure(kind, grant, status, reason, fields=(), *, where=TOKEN_PATH):
    """An auth error with non-sensitive details only: `grant`, `status_code` (None
    without an answer), a fixed `reason` and, for an unreadable answer, the names of the
    fields at fault. Never a token, a credential or a response body."""
    text = f"{_FAILURE_TEXTS.get(reason, reason)} on {where} ({grant or 'request'}"
    text += f", HTTP {status})" if status is not None else ")"
    if fields:
        text += " [" + ", ".join(fields) + "]"
    exc = kind(text)
    exc.grant, exc.status_code, exc.reason, exc.fields = grant, status, reason, tuple(fields)
    return exc


def failure_detail(exc) -> dict:
    """The recordable part of an auth error (see auth_failure)."""
    return {"grant": getattr(exc, "grant", None), "http_status": getattr(exc, "status_code", None),
            "reason": getattr(exc, "reason", type(exc).__name__), "fields": list(getattr(exc, "fields", ()))}


class IOLApiAuth:
    """Password and refresh grants against /auth/token, tokens kept in memory only.

    The token is renewed while it is still valid, because a refresh sent after the
    access token expired may be refused: once less than `refresh_margin` seconds
    remain, capped at half the token's life so a new token is never renewed at once.
    The margin must cover the longest gap between two requests; a caller that sleeps
    longer renews on time with `refresh_due_at` / `refresh_if_due`. The life is
    expires_in (expires_at when earlier); without expires_in the shorter documented
    life (900 s) is assumed.

    A refresh without an answer or answered 5xx keeps the refresh token and raises: the
    next request tries again, no password login is spent. A refused refresh (4xx,
    another status, an unreadable answer) is followed by one password login, counted in
    `fallback_logins` and warned on argbot.brokers.iol.auth_events. Every failure is
    kept in `failures` (see auth_failure). Each attempt goes through the caller's HTTP
    client, so a session budget wrapped around it counts every login.
    The spec states no clear refresh-token lifetime, nor whether a refresh is accepted
    once the access token has expired.
    """

    def __init__(self, username: str, password: str, *, http_client: httpx.Client,
                 base_url: str = BASE_URL, clock: Callable[[], float] = time.time,
                 refresh_margin: float = REFRESH_MARGIN_SECONDS):
        if not username or not password:
            raise IOLAuthError("Missing credentials")
        if isinstance(refresh_margin, bool) or not isinstance(refresh_margin, (int, float)) or refresh_margin < 0:
            raise ValueError("Invalid refresh margin")
        self.base_url = base_url
        self._username, self._password = username, password
        self._http = http_client
        self._clock = clock
        self.refresh_margin = float(refresh_margin)
        self._access: Optional[str] = None
        self._access_granted_at = 0.0
        self._access_expires_at = 0.0
        self._refresh: Optional[str] = None
        self.last_grant_used: Optional[str] = None
        self.failures: list[dict] = []
        self.fallback_logins = 0

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token()}", "Accept": "application/json"}

    def invalidate_access_token(self) -> None:
        self._access_expires_at = 0.0

    def _margin(self) -> float:
        life = max(0.0, self._access_expires_at - self._access_granted_at)
        return min(self.refresh_margin, life / 2)

    def _fresh(self) -> bool:
        return bool(self._access) and self._clock() + self._margin() < self._access_expires_at

    def refresh_due_at(self) -> Optional[float]:
        """When the held access token falls due for renewal (clock seconds); None without one."""
        if not self._access or not self._refresh:
            return None
        return self._access_expires_at - self._margin()

    def refresh_if_due(self) -> bool:
        """Renews the access token now if it is due; True when a grant was made."""
        due = self.refresh_due_at()
        if due is None or self._clock() < due:
            return False
        self._token()
        return True

    def _token(self) -> str:
        if self._fresh():
            return self._access
        if self._refresh:
            try:
                return self._grant({"grant_type": "refresh_token", "refresh_token": self._refresh})
            except (IOLAuthNetworkError, IOLAuthServerError):
                raise  # no answer: the refresh token is kept for the next request
            except IOLAuthError as exc:
                self._refresh = None
                self.fallback_logins += 1
                AUTH_EVENTS.warning("New API refresh refused (HTTP %s, %s): fallback password login %d",
                                    getattr(exc, "status_code", None), getattr(exc, "reason", None),
                                    self.fallback_logins)
        return self._grant({"grant_type": "password", "username": self._username,
                            "password": self._password})

    def _failure(self, kind, grant, status, reason, fields=()):
        exc = auth_failure(kind, grant, status, reason, fields)
        if len(self.failures) < MAX_RECORDED_FAILURES:
            self.failures.append(failure_detail(exc))
        return exc

    def _grant(self, payload: dict) -> str:
        grant = payload["grant_type"]
        url = f"{self.base_url}{TOKEN_PATH}"
        started = time.monotonic()
        try:
            resp = self._http.post(url, json=payload, headers={"Accept": "application/json"})
        except httpx.HTTPError:
            raise self._failure(IOLAuthNetworkError, grant, None, "no_answer") from None
        status = resp.status_code
        LOG.info("POST %s grant=%s -> %s (%.0f ms)", TOKEN_PATH, grant, status,
                 (time.monotonic() - started) * 1000)
        if status != 200:
            # The kind comes from the status code only, never from the body.
            if status >= 500:
                raise self._failure(IOLAuthServerError, grant, status, "server_error")
            if status >= 400:
                raise self._failure(IOLAuthRejectedError, grant, status, "refused")
            raise self._failure(IOLAuthError, grant, status, "unexpected_status")
        try:
            data = resp.json()["data"]
        except (ValueError, KeyError, TypeError):
            raise self._failure(IOLAuthError, grant, status, "unrecognized_response", ["data"]) from None
        if not isinstance(data, dict):
            raise self._failure(IOLAuthError, grant, status, "unrecognized_response", ["data"])
        access, refresh = data.get("access_token"), data.get("refresh_token")
        expires_in, token_type = data.get("expires_in"), data.get("token_type")
        wrong = [name for name, ok in (
            ("access_token", isinstance(access, str) and bool(access)),
            ("refresh_token", isinstance(refresh, str) and bool(refresh)),
            ("expires_in", expires_in is None or _positive_number(expires_in)),
            ("token_type", isinstance(token_type, str) and token_type.lower() == "bearer")) if not ok]
        if wrong:
            raise self._failure(IOLAuthError, grant, status, "unrecognized_response", wrong)
        now = self._clock()
        expires_at = now + (float(expires_in) if expires_in is not None else float(DOCUMENTED_ACCESS_SECONDS))
        raw_at = data.get("expires_at")
        if isinstance(raw_at, str) and raw_at:
            try:
                stated = parse_timestamp(raw_at).timestamp()
            except ValueError:
                stated = None
            # An earlier stated expiry wins. One already past by this clock means the two
            # clocks differ, not that the token is dead: it would renew on every request.
            if stated is not None and now < stated < expires_at:
                expires_at = stated
        self._access, self._refresh = access, refresh
        self._access_granted_at, self._access_expires_at = now, expires_at
        self.last_grant_used = grant
        return access


class IOLApiClient:
    """Thin HTTP layer: one method per endpoint the bot needs, returning `data`."""

    def __init__(self, auth, http_client: httpx.Client):
        self.auth = auth
        self._http = http_client

    # -- transport -------------------------------------------------------------
    def _request(self, method: str, path: str, *, params=None, json_body=None,
                 headers=None, listing=False) -> Any:
        mutation = method.upper() not in _SAFE_METHODS
        # A mutation starts as already retried: a 401 is never answered with a resend.
        return self._send(method, path, params, json_body, headers, listing, retried=mutation)

    def _send(self, method, path, params, json_body, headers, listing, retried):
        url = f"{self.auth.base_url}{path}"
        all_headers = dict(self.auth.headers())
        all_headers.update(headers or {})
        started = time.monotonic()
        try:
            resp = self._http.request(method, url, params=params, json=json_body, headers=all_headers)
        except httpx.HTTPError as exc:
            raise IOLAPIError(0, f"Network error on {method} {path}: {type(exc).__name__}") from exc
        elapsed = (time.monotonic() - started) * 1000
        if resp.status_code == 401 and not retried:
            LOG.warning("%s %s -> 401 (%.0f ms); new access token, one retry", method, path, elapsed)
            self.auth.invalidate_access_token()
            return self._send(method, path, params, json_body, headers, listing, retried=True)
        LOG.info("%s %s -> %s (%.0f ms, %d bytes)", method, path, resp.status_code, elapsed,
                 len(resp.content))
        if resp.status_code == 401:
            raise auth_failure(IOLAuthRejectedError, None, 401, "token_refused", where=f"{method} {path}")
        try:
            body = resp.json()
        except ValueError:
            raise IOLAPIError(resp.status_code, f"Non-JSON answer on {method} {path}",
                              body=resp.text[:500]) from None
        if resp.status_code >= 400:
            error = body.get("error") if isinstance(body, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
            raise IOLApiResponseError(resp.status_code, f"{method} {path}", error_code=code,
                                      body=resp.text[:500],
                                      error_message=message if isinstance(message, str) else None)
        if not isinstance(body, dict) or body.get("error") is not None or "data" not in body:
            raise IOLAPIError(resp.status_code, f"Unrecognized envelope on {method} {path}",
                              body=resp.text[:500])
        data = body["data"]
        if listing:
            meta = body.get("meta")
            total = meta.get("total_count") if isinstance(meta, dict) else None
            if not isinstance(data, list):
                raise IOLAPIError(resp.status_code, f"Expected a list on {method} {path}")
            if isinstance(total, bool) or not isinstance(total, int) or total != len(data):
                raise IOLAPIError(resp.status_code, f"List count disagrees with meta.total_count on {path}")
        return data

    # -- market data -----------------------------------------------------------
    def quote(self, symbol: str, *, market: str = "BCBA", term: str = "T1") -> dict:
        return self._request("GET", f"/broker/market-data/{_symbol(symbol)}/quote",
                             params={"market": market, "term": term})

    def depth(self, symbol: str, *, market: str = "BCBA", term: str = "T1") -> dict:
        return self._request("GET", f"/broker/market-data/{_symbol(symbol)}/depth",
                             params={"market": market, "term": term})

    def bars(self, symbol: str, start: date, end: date, *, market: str = "BCBA") -> dict:
        # Format "yyyy-MM-dd HH:mm:ss"; the spec's own example starts at 03:00:00
        # (midnight in Argentina) and ends at 23:59:59. One bar per day.
        return self._request("GET", f"/broker/market-data/{_symbol(symbol)}/bars",
                             params={"market": market, "from": f"{_day(start)} 03:00:00",
                                     "to": f"{_day(end)} 23:59:59"})

    def asset(self, symbol: str, *, market: str = "BCBA") -> dict:
        return self._request("GET", f"/broker/assets/{_symbol(symbol)}", params={"market": market})

    # -- account ---------------------------------------------------------------
    def balances(self, country: str = "AR") -> dict:
        return self._request("GET", f"/broker/accounts/{country}/balances")

    def positions(self, country: str = "AR") -> dict:
        return self._request("GET", f"/broker/accounts/{country}/positions")

    def operations(self, start: date, end: date, **filters) -> list:
        params = {"start_date": _day(start), "end_date": _day(end), **filters}
        return self._request("GET", "/broker/accounts/activities/operations", params=params,
                             listing=True)

    def activities(self, start: date, end: date, **filters) -> list:
        params = {"start_date": _day(start), "end_date": _day(end), **filters}
        return self._request("GET", "/broker/accounts/activities", params=params, listing=True)

    # -- orders ----------------------------------------------------------------
    def place_order(self, body: dict, idempotency_key: str) -> dict:
        if uuid.UUID(idempotency_key).version != 4:
            raise ValueError("Idempotency key must be a UUID v4")
        return self._request("POST", "/broker/orders", json_body=body,
                             headers={"X-Idempotency-Key": idempotency_key})

    def cancel_order(self, order_id: str) -> dict:
        if not isinstance(order_id, str) or not order_id.isdigit():
            raise ValueError("Invalid order id")
        return self._request("DELETE", f"/broker/orders/{order_id}")


def idempotency_key(local_id: str) -> str:
    if not isinstance(local_id, str) or not local_id.strip():
        raise ValueError("Order intent has no local id")
    return str(uuid.UUID(bytes=uuid.uuid5(IDEMPOTENCY_NAMESPACE, local_id).bytes, version=4))


def _order_number(value) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    text = str(value).strip()
    return text if text.isdigit() and int(text) > 0 else None


def _messages_text(rows) -> Optional[str]:
    """IOL's {code, message} rows, masked and capped like v2 rejection texts."""
    if not isinstance(rows, list):
        return None
    return broker_message([{"description": row.get("message")} for row in rows if isinstance(row, dict)])


class IOLApiExecutionBroker:
    """The Broker protocol over the new API. Same contract as IOLExecutionBroker.

    Readers are injected and MUST return complete confirmed fills and charges.
    Two answers become BrokerRejected: the documented shape (201 with successful_purchase
    false and no order number) and an HTTP 4xx refusal of the order itself, kept with
    its status, IOL's code and its masked message. A 4xx is a refusal before the order
    exists, except 408 (the request timed out) and 409 (a conflict, possibly the same
    idempotency key as an order already accepted): those, a 401, a 5xx, a timeout or no
    answer stay an unknown outcome for the controller to reconcile.
    `prove_account` is an injected account proof: it raises unless this session reads
    the expected account.
    """

    def __init__(self, client: IOLApiClient, *, read_order, read_account, prove_account=None,
                 market: str = "BCBA", settlement: str = "T1"):
        if not isinstance(client, IOLApiClient):
            raise TypeError("Mutations require IOLApiClient")
        if not callable(read_order) or not callable(read_account):
            raise TypeError("Explicit verified broker readers are required")
        if prove_account is not None and not callable(prove_account):
            raise TypeError("The account proof must be callable")
        self.client = client
        self.read_order, self.read_account = read_order, read_account
        self._prove_account = prove_account
        self.market, self.settlement = market, settlement

    def _http_rejection(self, exc) -> str:
        """'HTTP 422 CODE: IOL's message', masked like v2 rejection texts and without the
        user name, which an IOL answer could echo."""
        head = f"HTTP {exc.status_code}"
        if isinstance(exc.error_code, str) and exc.error_code.strip():
            head += " " + exc.error_code.strip()
        text = head + (f": {exc.error_message}" if exc.error_message else "")
        user = getattr(self.client.auth, "_username", None)
        if isinstance(user, str) and user:
            text = text.replace(user, "[usuario]")
        return broker_message([{"description": text}]) or head

    def prove_account(self) -> None:
        """Shows this session reads the expected account; the injected proof raises otherwise."""
        if self._prove_account is None:
            raise TypeError("No account proof configured")
        self._prove_account(self.client)

    def submit(self, intent: dict) -> str:
        if intent["side"] not in ("BUY", "SELL"):
            raise ValueError("Unknown order side")
        created = parse_timestamp(intent["created_at"])
        if created.tzinfo is None:
            raise ValueError("Order time without timezone")
        # A day order is valid until the end of its Argentine trading day, whatever the
        # machine's zone or UTC date (00:30 UTC is still 21:30 the day before).
        body = {"symbol": _symbol(intent["symbol"]), "market_id": self.market,
                "side": "buy" if intent["side"] == "BUY" else "sell", "order_type": "limit",
                "quantity": int(intent["quantity"]), "limit_price": float(intent["limit"]),
                "due_date": created.astimezone(ART).date().isoformat(),
                "settlement_term": self.settlement}
        try:
            data = self.client.place_order(body, idempotency_key(intent["local_id"]))
        except IOLApiResponseError as exc:
            if 400 <= exc.status_code < 500 and exc.status_code not in AMBIGUOUS_4XX:
                raise BrokerRejected("explicit_http_rejection", detail=self._http_rejection(exc)) from None
            raise
        if not isinstance(data, dict) or not isinstance(data.get("successful_purchase"), bool):
            raise ValueError("Unrecognized submission response")
        number = _order_number(data.get("order_id"))
        if data["successful_purchase"] is False:
            if number is not None:
                raise ValueError("Contradictory submission response")
            raise BrokerRejected("explicit_business_rejection", detail=_messages_text(data.get("messages")))
        if number is None:
            raise ValueError("Submission response has no valid operation number")
        return number

    def order(self, broker_id: str):
        return self.read_order(self.client, broker_id)

    def account(self):
        return self.read_account(self.client)

    def cancel(self, broker_id: str) -> None:
        data = self.client.cancel_order(str(broker_id))
        if (not isinstance(data, dict) or str(data.get("order_id")) != str(broker_id)
                or data.get("cancelled") is not True):
            raise ValueError("Cancellation not confirmed")
