"""One durable HTTP counter for broker reads/writes AND authentication.

Use two BudgetTransport wrappers sharing one counter when auth and IOLClient
have separate httpx clients. Every transport attempt is charged BEFORE send.
"""
import httpx
import json
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs

from argbot.execution import ExecutionBlocked, RequestNotSent

# Password logins per session, failed attempts included: each is charged before it is sent.
PASSWORD_GRANT_LIMIT = 6
# v2 logs in at /token with a form; the new API (iolapi) at /auth/token with JSON.
LOGIN_PATHS = frozenset({'/token', '/auth/token'})
# The IOL API of a configuration without a broker_api key. This is a configuration default
# only: a STATE without a recorded API ran on v2 (see argbot.live.switch_broker_api).
DEFAULT_BROKER_API = 'iolapi'
# The new API needs a quote read and a book read where v2 answered one Cotizacion.
IOLAPI_REQUEST_FACTOR = 2


def session_limits(cfg):
    """(total, reserve): the configured v2-sized budget, scaled for the session's API."""
    factor = IOLAPI_REQUEST_FACTOR if cfg.get('broker_api',DEFAULT_BROKER_API) == 'iolapi' else 1
    return cfg['http_session_budget']*factor, cfg['http_management_reserve']*factor


def grant_type(request):
    """The grant of a login request. An unreadable login body counts as a password login."""
    text = request.content.decode('utf-8','replace')
    if request.url.path == '/auth/token':
        try:
            value = json.loads(text).get('grant_type')
        except (ValueError, AttributeError):
            return 'password'
        return value if isinstance(value, str) else 'password'
    return parse_qs(text).get('grant_type',['password'])[0]


def market_read(path):
    """(market data, symbol, history) for a request path of either API."""
    if '/Cotizacion' in path:
        symbol = path.split('/Titulos/',1)[1].split('/',1)[0] if '/Titulos/' in path else None
        return True, symbol, 'seriehistorica' in path
    for prefix in ('/broker/market-data/', '/broker/assets/'):
        if path.startswith(prefix):
            parts = path[len(prefix):].split('/')
            return True, parts[0] or None, parts[1:] == ['bars']
    return False, None, False


def quote_read(request):
    """Quote and book reads; histories and asset data keep the client timeout."""
    path = request.url.path
    market, _, history = market_read(path)
    return request.method == 'GET' and market and not history and not path.startswith('/broker/assets/')


class SessionBudget:
    def __init__(self, controller, day, total, reserve, *, now=None):
        if type(total) is not int or type(reserve) is not int or not 0 < reserve < total:
            raise ValueError('Invalid HTTP budget')
        self.controller = controller
        self.day, self.total, self.reserve = day.isoformat(), total, reserve
        self.priority = set()
        self.now = now or (lambda:datetime.now(timezone.utc))
        old = controller.state.get('http_budget')
        if old and old['day'] > self.day:
            raise ValueError('Cannot reset budget to an earlier session')
        if old and old['day'] == self.day:
            if (old['total'],old['reserve']) != (total,reserve):
                raise ValueError('Cannot change a consumed budget')
        else:
            state=controller.state
            state['http_budget']={'day':self.day,'total':total,'reserve':reserve,'used':0,'market_data':0}
            controller._commit(state)

    def charge(self,request):
        path=request.url.path
        market_data,symbol,history=market_read(path)
        management=not market_data or (symbol in self.priority and not history)
        state=self.controller.state
        counter=state['http_budget']
        if counter.get('retry_after') and self.now() < datetime.fromisoformat(counter['retry_after']):
            raise ExecutionBlocked('Broker Retry-After active')
        if counter['day'] != self.day:
            raise ExecutionBlocked('HTTP session changed')
        ceiling=self.total if management else self.total-self.reserve
        if counter['used'] >= ceiling:
            raise ExecutionBlocked('HTTP management reserve reached' if not management else 'HTTP budget exhausted')
        if path in LOGIN_PATHS:
            if grant_type(request) != 'refresh_token':
                if counter.get('password_grants',0) >= PASSWORD_GRANT_LIMIT:
                    raise ExecutionBlocked('Session login limit reached')
                counter['password_grants']=counter.get('password_grants',0)+1
        counter['used']+=1
        counter['market_data']+=int(market_data)
        self.controller._commit(state)

    def response(self, response):
        if response.status_code != 429 and 'Retry-After' not in response.headers:
            return
        raw=response.headers.get('Retry-After','60')
        try:
            until=self.now()+timedelta(seconds=max(0,int(raw)))
        except ValueError:
            try:
                until=parsedate_to_datetime(raw)
                if until.tzinfo is None:raise ValueError('Missing timezone')
            except (ValueError,TypeError,OverflowError):
                until=self.now()+timedelta(seconds=60)
        state=self.controller.state
        state['http_budget']['retry_after']=max(self.now(),until).isoformat()
        self.controller._commit(state)


class BudgetTransport(httpx.BaseTransport):
    def __init__(self, transport, budget, *, before_send=None, quote_timeout_seconds=None):
        self.inner,self.budget=transport,budget
        self.before_send=before_send
        if quote_timeout_seconds is not None and (type(quote_timeout_seconds) is not int or quote_timeout_seconds != 5):
            raise ValueError('Unsupported quote timeout policy')
        self.quote_timeout_seconds=quote_timeout_seconds
    def handle_request(self,request):
        try:
            if self.before_send is not None:
                self.before_send(request)
            self.budget.charge(request)
        except Exception as exc:
            # Reads and logins keep their errors. An order mutation refused here never
            # reached the network, so the controller may release it instead of
            # recording an unknown outcome.
            if request.method in {'GET','HEAD','OPTIONS'} or request.url.path in LOGIN_PATHS:
                raise
            raise RequestNotSent(str(exc) if type(exc) is ExecutionBlocked else type(exc).__name__) from exc
        if self.quote_timeout_seconds is not None and quote_read(request):
            # HTTPX inactivity bounds apply only to quote reads. Auth, account,
            # historical reads, POST and DELETE keep their existing behavior.
            request.extensions['timeout']={name:float(self.quote_timeout_seconds)
                                           for name in ('connect','read','write','pool')}
        response=self.inner.handle_request(request)
        self.budget.response(response)
        return response
    def close(self):
        self.inner.close()
