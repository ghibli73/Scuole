"""Client HTTP conforme alle regole di accesso delle fonti (sez. 11).

- Verifica robots.txt prima di ogni richiesta (cache per host, 24 ore).
- Rispetta un intervallo minimo per host: il maggiore tra configurazione e Crawl-delay.
- Si ferma su autenticazione richiesta o CAPTCHA: non tenta di aggirarli.
- Limita la dimensione delle risposte.
"""
from __future__ import annotations

import time
import urllib.robotparser
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

DEFAULT_UA = "T85-TenderIntelligence/0.3 (monitoraggio gare pubbliche; rispetta robots.txt)"
CAPTCHA_MARKERS = ("g-recaptcha", "h-captcha", "frc-captcha", "friendlycaptcha", "cf-challenge", "captcha-container")
LOGIN_MARKERS = ("login_check", "/login?", "spid", "accedi con cie")


class AccessError(Exception):
    """Errore di accesso che richiede l'intervento dell'amministratore."""


class RobotsDenied(AccessError):
    pass


class SourceUnreachable(AccessError):
    """robots.txt (e quindi la fonte) non raggiungibile: per prudenza non si procede."""


class AuthRequired(AccessError):
    pass


class CaptchaDetected(AccessError):
    pass


class ResponseTooLarge(AccessError):
    pass


@dataclass
class _HostState:
    robots: urllib.robotparser.RobotFileParser | None
    fetched_at: float
    last_request: float = 0.0


@dataclass
class PoliteClient:
    min_interval: float = 2.0
    user_agent: str = DEFAULT_UA
    max_bytes: int = 25 * 1024 * 1024
    timeout: float = 30.0
    robots_ttl: float = 24 * 3600
    transport: httpx.BaseTransport | None = None
    sleep: callable = time.sleep
    clock: callable = time.monotonic
    _hosts: dict[str, _HostState] = field(default_factory=dict)
    _client: httpx.Client | None = None

    def __post_init__(self) -> None:
        self._client = httpx.Client(
            headers={"User-Agent": self.user_agent, "Accept-Language": "it-IT,it;q=0.9"},
            timeout=self.timeout,
            follow_redirects=True,
            transport=self.transport,
        )

    def close(self) -> None:
        self._client.close()

    # -- robots.txt -------------------------------------------------------

    def _host_state(self, url: str) -> _HostState:
        parts = urlsplit(url)
        host = f"{parts.scheme}://{parts.netloc}"
        state = self._hosts.get(host)
        if state is None or self.clock() - state.fetched_at > self.robots_ttl:
            state = _HostState(robots=self._load_robots(host), fetched_at=self.clock(),
                               last_request=state.last_request if state else 0.0)
            self._hosts[host] = state
        return state

    def _load_robots(self, host: str) -> urllib.robotparser.RobotFileParser | None:
        rp = urllib.robotparser.RobotFileParser()
        try:
            resp = self._client.get(f"{host}/robots.txt")
        except httpx.HTTPError as exc:
            # robots.txt non raggiungibile: comportamento prudente, nessuna richiesta alla fonte.
            raise SourceUnreachable(f"{host}: {type(exc).__name__}") from exc
        if resp.status_code in (401, 403):
            rp.parse(["User-agent: *", "Disallow: /"])
        elif resp.status_code >= 400:
            return None  # nessun robots.txt: accesso consentito (RFC 9309)
        else:
            rp.parse(resp.text.splitlines())
        return rp

    def allowed(self, url: str) -> bool:
        state = self._host_state(url)
        return state.robots is None or state.robots.can_fetch(self.user_agent, url)

    def _interval_for(self, state: _HostState) -> float:
        delay = None
        if state.robots is not None:
            delay = state.robots.crawl_delay(self.user_agent)
        return max(self.min_interval, float(delay or 0))

    # -- richieste --------------------------------------------------------

    def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        if not url.startswith("https://"):
            raise AccessError(f"solo HTTPS consentito: {url}")
        state = self._host_state(url)
        if state.robots is not None and not state.robots.can_fetch(self.user_agent, url):
            raise RobotsDenied(url)
        wait = state.last_request + self._interval_for(state) - self.clock()
        if wait > 0:
            self.sleep(wait)
        state.last_request = self.clock()
        resp = self._client.request(method, url, **kwargs)
        self._check(resp)
        return resp

    def get(self, url: str, **kwargs) -> httpx.Response:
        return self.request("GET", url, **kwargs)

    def post_json(self, url: str, payload: dict) -> httpx.Response:
        return self.request("POST", url, json=payload)

    def _check(self, resp: httpx.Response) -> None:
        if resp.status_code == 401:
            raise AuthRequired(str(resp.url))
        length = resp.headers.get("content-length")
        if (length and int(length) > self.max_bytes) or len(resp.content) > self.max_bytes:
            raise ResponseTooLarge(str(resp.url))
        ctype = resp.headers.get("content-type", "")
        if "html" in ctype:
            low = resp.text[:200_000].lower()
            if any(m in low for m in CAPTCHA_MARKERS):
                raise CaptchaDetected(str(resp.url))
            final = str(resp.url).lower()
            if any(m in final for m in LOGIN_MARKERS):
                raise AuthRequired(str(resp.url))
        resp.raise_for_status()
