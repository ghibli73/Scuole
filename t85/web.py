"""Dashboard web locale (FASE 6): elenco delle gare per punteggio, dettaglio, "la seguo / scarta".

Solo libreria standard (WSGI). Pensata per girare sul PC di Turismo 85 su 127.0.0.1.
Tutti i testi provenienti dalle fonti sono dati: vengono sempre sottoposti a escape HTML.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import time
from http.cookies import SimpleCookie
import re
import uuid
from datetime import datetime, timezone
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlencode, urlsplit
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from zoneinfo import ZoneInfo

import psycopg

from t85.schoolname import SCHOOL_SQL, from_text, school_label
from t85.webmap import PROVINCES

ROME = ZoneInfo("Europe/Rome")
REGIONS = {"FVG": "Friuli Venezia Giulia", "VEN": "Veneto", "LOM": "Lombardia"}
CATEGORIES = {
    "stage_linguistico": "Stage / soggiorno linguistico", "soggiorno_studio": "Soggiorno studio",
    "mobilita_erasmus": "Erasmus+", "pcto_estero": "PCTO all'estero", "viaggio_istruzione": "Viaggio d'istruzione",
    "campo_scuola": "Campo scuola", "settimana_bianca": "Settimana bianca", "uscita_didattica": "Uscita didattica",
    "servizi_accessori": "Servizi accessori", "trasporto": "Trasporto", "non_pertinente": "Non pertinente",
}
PARTICIPATION = {"mepa": "MePA", "piattaforma_telematica": "Piattaforma telematica", "pec": "PEC", "email": "Email",
                 "consegna_cartacea": "Consegna cartacea", "non_indicata": "Non indicata"}
VIEWS = {
    "aperte": "Aperte",
    "da_verificare": "Da verificare",
    "grandi": "Gare grandi",
    "seguite": "Le seguo",
    "scartate": "Scartate",
}
# Gare grandi: stessa regola di t85.classify.is_big_tender (valore oltre 140.000 EUR, Consip, CUC, regioni).
BIG_SQL = ("(t.estimated_value >= 140000 OR t.relevance_note ILIKE '%%gara grande%%')")


def _is_big(value, authority) -> bool:
    from t85.classify import is_big_tender
    return is_big_tender({"estimated_value": value, "authority_name": authority})


SCORE_LABELS = {"relevance": ("Tipo di gara", 30), "value": ("Valore", 20), "t85_fit": ("Adatta a T85", 20),
                "time": ("Tempo per rispondere", 15), "completeness": ("Dati completi", 10),
                "proximity": ("Vicinanza a Udine", 5)}

e = html.escape


def _fmt_dt(dt: datetime | None) -> str:
    return dt.astimezone(ROME).strftime("%d/%m/%Y %H:%M") if dt else "—"


def _days_left(dt: datetime | None, now: datetime) -> str:
    if not dt:
        return ""
    delta = dt - now
    if delta.total_seconds() < 0:
        return "scaduta"
    days = delta.days
    if days == 0:
        hours = int(delta.total_seconds() // 3600)
        return f"tra {hours} ore"
    return f"tra {days} giorni" if days > 1 else "domani"


def _safe_url(url: str | None) -> str | None:
    if url and re.match(r"^https?://[^\s\"'<>]+$", url):
        return url
    return None


def _money(v) -> str:
    if v is None:
        return "—"
    return f"€ {float(v):,.0f}".replace(",", ".")


def _score_class(score: int | None) -> str:
    if score is None:
        return "s-none"
    return "s-high" if score >= 70 else ("s-mid" if score >= 45 else "s-low")


CSS = """
:root{--ink:#1d2330;--muted:#5d6675;--line:#e3e6eb;--bg:#f6f7f9;--accent:#0b5cad;--hi:#1f7a3a;--mid:#a86a00;--lo:#8a8f98}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;color:var(--ink);background:var(--bg)}
header{background:#fff;border-bottom:1px solid var(--line);padding:14px 24px;display:flex;align-items:baseline;gap:16px;flex-wrap:wrap}
header h1{font-size:18px;margin:0}header .sub{color:var(--muted);font-size:13px}
main{max-width:1180px;margin:0 auto;padding:18px 24px 48px}
nav.tabs{display:flex;gap:6px;margin-bottom:12px;flex-wrap:wrap}
nav.tabs a{padding:7px 14px;border-radius:18px;text-decoration:none;color:var(--ink);background:#fff;border:1px solid var(--line)}
nav.tabs a.on{background:var(--ink);color:#fff;border-color:var(--ink)}
form.filters{display:flex;gap:10px;align-items:center;margin-bottom:14px;flex-wrap:wrap}
select,input[type=text]{font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px;background:#fff}
button{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid var(--line);background:#fff;cursor:pointer}
button.follow{border-color:var(--hi);color:var(--hi)}button.discard{color:#9a2b2b;border-color:#e2b8b8}
.card{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:10px;display:grid;grid-template-columns:64px 1fr auto;gap:14px;align-items:start}
.score{font-size:22px;font-weight:700;text-align:center;border-radius:8px;padding:8px 0;color:#fff}
.s-high{background:var(--hi)}.s-mid{background:var(--mid)}.s-low{background:var(--lo)}.s-none{background:#c4c8cf}
.title{font-weight:600;color:var(--ink);text-decoration:none}.title:hover{text-decoration:underline}
.meta{color:var(--muted);font-size:13px;margin-top:4px}.school{font-size:14px;margin-top:4px}.meta b{color:var(--ink);font-weight:600}
.tag{display:inline-block;font-size:12px;padding:1px 8px;border-radius:10px;background:#eef2f7;margin-right:4px}
.tag.urgent{background:#fdecea;color:#9a2b2b}.tag.follow{background:#e7f4ea;color:var(--hi)}.tag.big{background:#eef0fb;color:#33408f}
.actions{display:flex;flex-direction:column;gap:6px;min-width:110px}
.empty{color:var(--muted);padding:30px;text-align:center;background:#fff;border:1px dashed var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;background:#fff}td,th{border-bottom:1px solid var(--line);padding:7px 8px;text-align:left;vertical-align:top;font-size:14px}
th{color:var(--muted);font-weight:600;width:220px}
section{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px}
section h2{font-size:15px;margin:0 0 10px}
.bar{height:8px;background:#eef0f3;border-radius:4px;overflow:hidden}.bar i{display:block;height:100%;background:var(--accent)}
blockquote{margin:4px 0 0;padding:6px 10px;border-left:3px solid var(--line);color:var(--muted);font-size:13px;background:#fafbfc}
a{color:var(--accent)}
nav.top{margin-left:auto;display:flex;gap:14px;flex-wrap:wrap}nav.top a{text-decoration:none;font-size:14px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:10px;margin-bottom:14px}
.kpi{background:#fff;border:1px solid var(--line);border-radius:10px;padding:12px 14px}.kpi b{display:block;font-size:24px}
.cal{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:4px}.cal div{background:#fff;border:1px solid var(--line);border-radius:6px;min-height:84px;padding:4px 6px;font-size:12px}
.cal .dow{min-height:0;background:none;border:none;color:var(--muted);font-weight:600}.cal .off{background:#f1f2f4}.cal .today{border-color:var(--accent)}
.cal a{display:block;margin-top:3px;padding:2px 4px;border-radius:4px;text-decoration:none;color:#fff;overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
.exp a{margin-left:8px}
@media (max-width:720px){.card{grid-template-columns:52px 1fr}.actions{grid-column:1/-1;flex-direction:row;flex-wrap:wrap}
.grid2{grid-template-columns:1fr}main{padding:12px}header{padding:12px}th{width:auto}.cal div{min-height:60px;font-size:10px}}
"""


def _page(title: str, body: str) -> bytes:
    return f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{e(title)} – T85 Gare scuole</title>
<style>{CSS}</style></head><body>
<header><h1><a href="/" style="color:inherit;text-decoration:none">T85 · Gare per le scuole</a></h1>
<span class="sub">Viaggi d'istruzione, soggiorni linguistici, Erasmus+ · FVG, Veneto, Lombardia</span>
<nav class="top"><a href="/">Gare</a><a href="/calendario">Calendario</a><a href="/panoramica">Mappa e analisi</a>
<a href="/notifiche">Notifiche</a><a href="/stato">Stato</a><a href="/esci">Esci</a></nav></header>
<main>{body}</main></body></html>""".encode("utf-8")


def _school_html(school: str | None, guessed: bool, authority: str) -> str:
    """Istituto in evidenza; la stazione appaltante solo se diversa."""
    if school:
        out = f"<b>{e(school)}</b>"
        if school.strip().lower() != (authority or "").strip().lower():
            out += f' <span class="meta">· gara di {e(authority)}</span>'
        return out
    return f'<b>Istituto non indicato</b> <span class="meta">· gara di {e(authority)}</span>'


SESSION_COOKIE = "t85s"
SESSION_DAYS = 30


class Dashboard:
    def __init__(self, dsn: str, now=lambda: datetime.now(timezone.utc), password: str | None = None):
        """password: se impostata (T85_DASHBOARD_PASSWORD), ogni pagina chiede l'accesso. Serve quando la
        dashboard e raggiungibile da altri dispositivi della rete (telefono, PC delle colleghe)."""
        self.dsn = dsn
        self.now = now
        self.password = password or None
        self._key = hashlib.sha256(b"t85-dashboard:" + password.encode()).digest() if password else b""
        self._failures: dict[str, list[float]] = {}

    # -- accesso ----------------------------------------------------------------

    def _sign(self, expiry: int) -> str:
        return f"{expiry}.{hmac.new(self._key, str(expiry).encode(), hashlib.sha256).hexdigest()}"

    def _logged_in(self, environ) -> bool:
        if not self.password:
            return True
        cookies = SimpleCookie(environ.get("HTTP_COOKIE", ""))
        token = cookies[SESSION_COOKIE].value if SESSION_COOKIE in cookies else ""
        try:
            expiry = int(token.split(".", 1)[0])
        except ValueError:
            return False
        return expiry > time.time() and hmac.compare_digest(token, self._sign(expiry))

    def _too_many_failures(self, ip: str) -> bool:
        recent = [t for t in self._failures.get(ip, []) if t > time.time() - 600]
        self._failures[ip] = recent
        return len(recent) >= 10

    def login_page(self, error: str = "", nxt: str = "/") -> bytes:
        msg = f'<p class="tag urgent">{e(error)}</p>' if error else ""
        return _page("Accesso", f"""<section style="max-width:380px;margin:40px auto"><h2>Accesso</h2>{msg}
<form method="post" action="/accesso" class="filters" style="flex-direction:column;align-items:stretch">
<input type="hidden" name="dopo" value="{e(nxt)}">
<input type="password" name="password" placeholder="Password" autofocus required
 style="font:inherit;padding:8px;border:1px solid var(--line);border-radius:6px">
<button type="submit">Entra</button></form>
<p class="meta">La password e nel file .env del PC (T85_DASHBOARD_PASSWORD).</p></section>""")

    def _login(self, environ, start_response):
        ip = environ.get("REMOTE_ADDR", "")
        form = self._form(environ)
        nxt = form.get("dopo", "/")
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        if not self._same_origin(environ):
            return self._error(start_response, "403 Forbidden", "Richiesta non consentita")
        if self._too_many_failures(ip):
            return self._ok(start_response, self.login_page("Troppi tentativi: riprovare tra 10 minuti.", nxt))
        if hmac.compare_digest(form.get("password", "").encode(), self.password.encode()):
            expiry = int(time.time()) + SESSION_DAYS * 86400
            cookie = (f"{SESSION_COOKIE}={self._sign(expiry)}; Path=/; Max-Age={SESSION_DAYS * 86400}; "
                      "HttpOnly; SameSite=Lax")
            start_response("303 See Other", [("Location", nxt), ("Set-Cookie", cookie)])
            return [b""]
        self._failures.setdefault(ip, []).append(time.time())
        time.sleep(1)
        return self._ok(start_response, self.login_page("Password non corretta.", nxt))

    def _conn(self) -> psycopg.Connection:
        c = psycopg.connect(self.dsn, autocommit=True)
        c.execute("SET search_path = t85, public")
        return c

    # -- WSGI ---------------------------------------------------------------

    def __call__(self, environ, start_response):
        method = environ["REQUEST_METHOD"]
        path = environ.get("PATH_INFO", "/")
        if not self.password and path in ("/esci", "/accesso"):
            start_response("303 See Other", [("Location", "/")])
            return [b""]
        if self.password and path not in ("/salute",):
            if path == "/accesso" and method == "POST":
                return self._login(environ, start_response)
            if path == "/esci":
                start_response("303 See Other", [("Location", "/accesso"),
                                                  ("Set-Cookie", f"{SESSION_COOKIE}=; Path=/; Max-Age=0")])
                return [b""]
            if not self._logged_in(environ):
                if method != "GET":
                    return self._error(start_response, "403 Forbidden", "Accesso richiesto")
                nxt = path + ("?" + environ["QUERY_STRING"] if environ.get("QUERY_STRING") else "")
                return self._ok(start_response, self.login_page(nxt=nxt if path != "/accesso" else "/"))
            if path == "/accesso":
                start_response("303 See Other", [("Location", "/")])
                return [b""]
        try:
            if method == "GET" and path == "/":
                return self._ok(start_response, self.list_page(parse_qs(environ.get("QUERY_STRING", ""))))
            if method == "GET" and path == "/stato":
                from t85.quality import as_text, report
                with self._conn() as c:
                    txt = as_text(report(c))
                return self._ok(start_response, _page("Stato del sistema",
                                f'<p><a href="/">← Torna all\'elenco</a></p><section><h2>Stato del sistema</h2>'
                                f'<pre style="white-space:pre-wrap;font-size:13px">{e(txt)}</pre></section>'))
            if method == "GET" and path in ("/esporta.csv", "/esporta.xlsx"):
                ext = path.rsplit(".", 1)[1]
                body = self.export(parse_qs(environ.get("QUERY_STRING", "")), ext, environ.get("HTTP_HOST", ""))
                ctype = "text/csv; charset=utf-8" if ext == "csv" else \
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                start_response("200 OK", [("Content-Type", ctype), ("Content-Length", str(len(body))),
                                          ("Content-Disposition", f'attachment; filename="gare-t85-'
                                           f'{self.now().astimezone(ROME):%Y%m%d}.{ext}"'),
                                          ("X-Content-Type-Options", "nosniff")])
                return [body]
            if method == "GET" and path == "/calendario":
                return self._ok(start_response, self.calendar_page(parse_qs(environ.get("QUERY_STRING", ""))))
            if method == "GET" and path == "/panoramica":
                return self._ok(start_response, self.overview_page())
            if method == "GET" and path == "/notifiche":
                return self._ok(start_response, self.notifications_page())
            m = re.fullmatch(r"/allerta/(\d+)/letta", path)
            if method == "POST" and m:
                if not self._same_origin(environ):
                    return self._error(start_response, "403 Forbidden", "Richiesta non consentita")
                with self._conn() as c:
                    c.execute("UPDATE alerts SET acknowledged_at = now() WHERE id = %s AND acknowledged_at IS NULL",
                              (int(m.group(1)),))
                start_response("303 See Other", [("Location", "/notifiche")])
                return [b""]
            if method == "GET" and path == "/salute":
                with self._conn() as c:
                    c.execute("SELECT 1")
                return self._ok(start_response, json.dumps({"stato": "ok"}).encode(), "application/json")
            m = re.fullmatch(r"/gara/([0-9a-f-]{36})", path)
            if method == "GET" and m:
                body = self.detail_page(m.group(1))
                if body is None:
                    return self._error(start_response, "404 Not Found", "Gara non trovata")
                return self._ok(start_response, body)
            m = re.fullmatch(r"/gara/([0-9a-f-]{36})/decisione", path)
            if method == "POST" and m:
                if not self._same_origin(environ):
                    return self._error(start_response, "403 Forbidden", "Richiesta non consentita")
                form = self._form(environ)
                self.decide(m.group(1), form.get("decisione", ""), form.get("nome", "")[:80] or None)
                back = form.get("torna", "/")
                if not back.startswith("/") or back.startswith("//"):
                    back = "/"
                start_response("303 See Other", [("Location", back)])
                return [b""]
            return self._error(start_response, "404 Not Found", "Pagina non trovata")
        except psycopg.OperationalError:
            return self._error(start_response, "503 Service Unavailable",
                               "Database non raggiungibile: controllare che Docker Desktop sia acceso.")

    @staticmethod
    def _ok(start_response, body: bytes, ctype="text/html; charset=utf-8"):
        start_response("200 OK", [("Content-Type", ctype), ("Content-Length", str(len(body))),
                                  ("X-Content-Type-Options", "nosniff"), ("X-Frame-Options", "DENY"),
                                  ("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'")])
        return [body]

    @staticmethod
    def _error(start_response, status, msg):
        body = _page("Errore", f'<div class="empty">{e(msg)}</div>')
        start_response(status, [("Content-Type", "text/html; charset=utf-8")])
        return [body]

    @staticmethod
    def _same_origin(environ) -> bool:
        host = environ.get("HTTP_HOST", "")
        origin = environ.get("HTTP_ORIGIN") or environ.get("HTTP_REFERER") or ""
        return bool(origin) and urlsplit(origin).netloc == host

    @staticmethod
    def _form(environ) -> dict:
        try:
            size = min(int(environ.get("CONTENT_LENGTH") or 0), 10_000)
        except ValueError:
            size = 0
        data = parse_qs(environ["wsgi.input"].read(size).decode("utf-8", "replace"))
        return {k: v[0] for k, v in data.items()}

    # -- azioni ---------------------------------------------------------------

    def decide(self, tender_id: str, decision: str, by: str | None) -> None:
        uuid.UUID(tender_id)
        with self._conn() as c:
            if decision == "annulla":
                c.execute("DELETE FROM tender_feedback WHERE tender_id = %s", (tender_id,))
            elif decision in ("seguo", "scartata"):
                c.execute("""INSERT INTO tender_feedback (tender_id, decision, decided_by) VALUES (%s, %s, %s)
                             ON CONFLICT (tender_id) DO UPDATE SET decision = EXCLUDED.decision,
                                 decided_by = EXCLUDED.decided_by, decided_at = now()""",
                          (tender_id, decision, by))

    # -- pagine ---------------------------------------------------------------

    @staticmethod
    def _filters(q: dict) -> dict:
        def one(k):
            return (q.get(k) or [""])[0].strip()
        view = one("vista") if one("vista") in VIEWS else "aperte"
        region = one("regione") if one("regione") in REGIONS else ""
        cat = one("categoria") if one("categoria") in CATEGORIES else ""
        prov = one("provincia").upper() if one("provincia").upper() in PROVINCES else ""
        return {"vista": view, "regione": region, "categoria": cat, "provincia": prov, "cerca": one("cerca")[:80]}

    @staticmethod
    def _where(f: dict) -> tuple[list[str], list]:
        view = f["vista"]
        where = ["t.is_relevant IS TRUE"]
        params: list = []
        if view == "aperte":
            where += ["t.status = 'aperta'", "t.deadline_at > now()", "f.decision IS DISTINCT FROM 'scartata'"]
        elif view == "da_verificare":
            where += ["t.status = 'da_verificare'", "(t.deadline_at IS NULL OR t.deadline_at > now())",
                      "f.decision IS DISTINCT FROM 'scartata'"]
        elif view == "grandi":
            # utente 2026-12-14: Consip, CUC/centrali di committenza e gare sopra soglia tornano nella ricerca
            where += [BIG_SQL, "t.status IN ('da_verificare','aperta','sospesa')",
                      "(t.deadline_at IS NULL OR t.deadline_at > now())", "f.decision IS DISTINCT FROM 'scartata'"]
        elif view == "seguite":
            where = ["f.decision = 'seguo'", "t.status IN ('da_verificare','aperta','sospesa')"]
        else:
            where = ["f.decision = 'scartata'", "t.status IN ('da_verificare','aperta','sospesa')"]
        if f["regione"]:
            where.append("t.region = %s")
            params.append(f["regione"])
        if f["categoria"]:
            where.append("t.category = %s")
            params.append(f["categoria"])
        if f["provincia"]:
            where.append("t.province = %s")
            params.append(f["provincia"])
        if f["cerca"]:
            # ricerca per istituto, stazione appaltante, comune o oggetto
            where.append(f"""(t.title ILIKE %s OR a.name ILIKE %s OR t.municipality ILIKE %s
                             OR coalesce({SCHOOL_SQL}, '') ILIKE %s OR t.description ILIKE %s)""")
            like = "%" + f["cerca"].replace("\\", "").replace("%", "").replace("_", " ") + "%"
            params += [like] * 5
        return where, params

    def _rows(self, c, f: dict, limit: int = 300):
        where, params = self._where(f)
        return c.execute(
            f"""SELECT t.id, t.commercial_score, t.title, a.name, t.deadline_at, t.region::text, t.province,
                       t.municipality, t.category::text, t.participation::text, t.estimated_value,
                       t.destinations, f.decision, f.decided_by, {SCHOOL_SQL}, t.description,
                       t.status::text, t.primary_source_url
                FROM tenders t JOIN authorities a ON a.id = t.authority_id
                LEFT JOIN tender_feedback f ON f.tender_id = t.id
                WHERE {' AND '.join(where)}
                ORDER BY t.commercial_score DESC NULLS LAST, t.deadline_at NULLS LAST LIMIT %s""",
            params + [limit]).fetchall()

    def list_page(self, q: dict) -> bytes:
        f = self._filters(q)
        view = f["vista"]
        with self._conn() as c:
            rows = self._rows(c, f)
            counts = dict(c.execute(
                f"""SELECT 'aperte', count(*) FROM tenders t LEFT JOIN tender_feedback f ON f.tender_id = t.id
                   WHERE t.is_relevant AND t.status = 'aperta' AND t.deadline_at > now()
                     AND f.decision IS DISTINCT FROM 'scartata'
                   UNION ALL
                   SELECT 'da_verificare', count(*) FROM tenders t LEFT JOIN tender_feedback f ON f.tender_id = t.id
                   WHERE t.is_relevant AND t.status = 'da_verificare'
                     AND (t.deadline_at IS NULL OR t.deadline_at > now()) AND f.decision IS DISTINCT FROM 'scartata'
                   UNION ALL
                   SELECT 'grandi', count(*) FROM tenders t LEFT JOIN tender_feedback f ON f.tender_id = t.id
                   WHERE t.is_relevant AND {BIG_SQL} AND t.status IN ('da_verificare','aperta','sospesa')
                     AND (t.deadline_at IS NULL OR t.deadline_at > now()) AND f.decision IS DISTINCT FROM 'scartata'
                   UNION ALL
                   SELECT 'seguite', count(*) FROM tender_feedback f JOIN tenders t ON t.id = f.tender_id
                   WHERE f.decision = 'seguo' AND t.status IN ('da_verificare','aperta','sospesa')""").fetchall())
            last = c.execute("SELECT max(finished_at) FROM monitoring_runs WHERE status IN ('success','partial')"
                             ).fetchone()[0]
        now = self.now()
        base = {k: v for k, v in f.items() if k != "vista" and v}
        tabs = "".join(
            f'<a class="{"on" if k == view else ""}" href="/?{e(urlencode({**base, "vista": k}))}">{e(label)}'
            f'{f" ({counts[k]})" if k in counts else ""}</a>' for k, label in VIEWS.items())
        reg_opts = '<option value="">Tutte le regioni</option>' + "".join(
            f'<option value="{k}"{" selected" if k == f["regione"] else ""}>{e(v)}</option>' for k, v in REGIONS.items())
        prov_opts = '<option value="">Tutte le province</option>' + "".join(
            f'<option value="{k}"{" selected" if k == f["provincia"] else ""}>{e(v[1])} ({k})</option>'
            for k, v in sorted(PROVINCES.items(), key=lambda kv: (kv[1][0], kv[1][1]))
            if not f["regione"] or v[0] == f["regione"])
        cat_opts = '<option value="">Tutti i tipi</option>' + "".join(
            f'<option value="{k}"{" selected" if k == f["categoria"] else ""}>{e(v)}</option>'
            for k, v in CATEGORIES.items() if k != "non_pertinente")
        qs = e(urlencode({**base, "vista": view}))
        filters = (f'<form class="filters" method="get"><input type="hidden" name="vista" value="{e(view)}">'
                   f'<input type="text" name="cerca" value="{e(f["cerca"])}" placeholder="Istituto, comune o parola">'
                   f'<select name="regione">{reg_opts}</select><select name="provincia">{prov_opts}</select>'
                   f'<select name="categoria">{cat_opts}</select><button type="submit">Filtra</button>'
                   f'<span class="meta exp">Scarica: <a href="/esporta.xlsx?{qs}">Excel</a><a href="/esporta.csv?{qs}">CSV</a></span>'
                   f'<span class="meta">Ultimo aggiornamento: {_fmt_dt(last)}</span></form>')
        back = "/?" + urlencode({**base, "vista": view})
        cards = "".join(self._card(r[:16], now, back) for r in rows) or \
            '<div class="empty">Nessuna gara in questo elenco.</div>'
        return _page(VIEWS[view], f'<nav class="tabs">{tabs}</nav>{filters}{cards}')

    EXPORT_HEADER = ["Punteggio", "Istituto", "Stazione appaltante", "Oggetto", "Tipo", "Regione", "Provincia",
                     "Comune", "Scadenza", "Giorni rimasti", "Valore stimato (€)", "Partecipazione", "Destinazioni",
                     "Stato", "Decisione", "Scheda", "Avviso originale"]

    def export(self, q: dict, ext: str, host: str) -> bytes:
        from t85.export import to_csv, to_xlsx
        f = self._filters(q)
        now = self.now()
        with self._conn() as c:
            rows = self._rows(c, f, limit=5000)
        base = f"http://{host or 'localhost:8085'}"
        out = []
        for (tid, score, title, authority, deadline, region, province, municipality, cat, part, value, dests,
             decision, by, school, descr, status, src) in rows:
            school, _ = school_label(school, title, descr)
            school = school or from_text(authority)   # es. "ISTITUTO D'ISTRUZIONE SUPERIORE ..." come stazione appaltante
            days = (deadline - now).days if deadline else None
            out.append([score, school or "", authority, title, CATEGORIES.get(cat or "", cat or ""),
                        REGIONS.get(region or "", region or ""), province or "", municipality or "",
                        deadline.astimezone(ROME) if deadline else "", days if days is not None else "",
                        float(value) if value is not None else "", PARTICIPATION.get(part, part or ""),
                        ", ".join(dests or []), (status or "").replace("_", " "),
                        (f"{'la segue' if decision == 'seguo' else 'scartata'} {by or ''}".strip() if decision else ""),
                        f"{base}/gara/{tid}", _safe_url(src) or ""])
        if ext == "csv":
            return to_csv(self.EXPORT_HEADER, [[(v.strftime("%d/%m/%Y %H:%M") if isinstance(v, datetime) else v)
                                                for v in r] for r in out])
        return to_xlsx(self.EXPORT_HEADER, out)

    def calendar_page(self, q: dict) -> bytes:
        import calendar as cal
        now = self.now().astimezone(ROME)
        try:
            y, mth = (int(x) for x in (q.get("mese") or [""])[0].split("-"))
            first = datetime(y, mth, 1, tzinfo=ROME)
        except ValueError:
            first = datetime(now.year, now.month, 1, tzinfo=ROME)
        nxt = datetime(first.year + (first.month == 12), first.month % 12 + 1, 1, tzinfo=ROME)
        prev = datetime(first.year - (first.month == 1), (first.month - 2) % 12 + 1, 1, tzinfo=ROME)
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT t.id, t.deadline_at, t.title, t.commercial_score, {SCHOOL_SQL}, a.name, f.decision
                    FROM tenders t JOIN authorities a ON a.id = t.authority_id
                    LEFT JOIN tender_feedback f ON f.tender_id = t.id
                    WHERE t.is_relevant AND t.status IN ('aperta','da_verificare','sospesa')
                      AND f.decision IS DISTINCT FROM 'scartata'
                      AND t.deadline_at >= %s AND t.deadline_at < %s ORDER BY t.deadline_at""",
                (first, nxt)).fetchall()
        by_day: dict[int, list] = {}
        for tid, dl, title, score, school, authority, decision in rows:
            by_day.setdefault(dl.astimezone(ROME).day, []).append((tid, dl, title, score, school or authority, decision))
        mesi = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre",
                "ottobre", "novembre", "dicembre"]
        colors = {"s-high": "#1f7a3a", "s-mid": "#a86a00", "s-low": "#8a8f98", "s-none": "#8a8f98"}
        cells = "".join(f'<div class="dow">{d}</div>' for d in ("Lun", "Mar", "Mer", "Gio", "Ven", "Sab", "Dom"))
        for week in cal.Calendar(firstweekday=0).monthdayscalendar(first.year, first.month):
            for d in week:
                if not d:
                    cells += '<div class="off"></div>'
                    continue
                today = " today" if (first.year, first.month, d) == (now.year, now.month, now.day) else ""
                items = "".join(
                    f'<a href="/gara/{tid}" style="background:{colors[_score_class(sc)]}" '
                    f'title="{e(f"{dl.astimezone(ROME):%H:%M} · {sc or "–"}/100 · {who} · {title}")}">'
                    f'{dl.astimezone(ROME):%H:%M} {"★ " if dec == "seguo" else ""}{e(who[:40])}</a>'
                    for tid, dl, title, sc, who, dec in by_day.get(d, []))
                cells += f'<div class="{today.strip()}"><b>{d}</b>{items}</div>'
        body = (f'<section><h2>Scadenze di {mesi[first.month - 1]} {first.year} ({len(rows)})</h2>'
                f'<p><a href="/calendario?mese={prev:%Y-%m}">← mese prima</a> · '
                f'<a href="/calendario">oggi</a> · <a href="/calendario?mese={nxt:%Y-%m}">mese dopo →</a></p>'
                f'<div class="cal">{cells}</div>'
                f'<p class="meta">Colore = punteggio (verde 70+, arancio 45-69, grigio sotto). ★ = la segue qualcuno. '
                f'Sono escluse le gare scartate.</p></section>')
        return _page("Calendario scadenze", body)

    def overview_page(self) -> bytes:
        from t85.webmap import svg
        active = """t.is_relevant AND t.status IN ('aperta','da_verificare','sospesa')
                    AND (t.deadline_at IS NULL OR t.deadline_at > now()) AND f.decision IS DISTINCT FROM 'scartata'"""
        with self._conn() as c:
            regions = c.execute(
                f"""SELECT t.region::text, count(*) FILTER (WHERE t.status = 'aperta'),
                           count(*) FILTER (WHERE t.status <> 'aperta'), count(*) FILTER (WHERE f.decision = 'seguo'),
                           coalesce(sum(t.estimated_value), 0), max(t.commercial_score)
                    FROM tenders t LEFT JOIN tender_feedback f ON f.tender_id = t.id
                    WHERE {active} GROUP BY 1""").fetchall()
            provinces = c.execute(
                f"""SELECT t.province, count(*), max(t.commercial_score), min(t.deadline_at),
                           count(*) FILTER (WHERE t.status = 'aperta')
                    FROM tenders t LEFT JOIN tender_feedback f ON f.tender_id = t.id
                    WHERE {active} AND t.province IS NOT NULL GROUP BY 1 ORDER BY 2 DESC""").fetchall()
            cats = c.execute(
                f"""SELECT t.category::text, count(*), round(avg(t.commercial_score))
                    FROM tenders t LEFT JOIN tender_feedback f ON f.tender_id = t.id
                    WHERE {active} GROUP BY 1 ORDER BY 2 DESC""").fetchall()
            top = c.execute(
                f"""SELECT t.id, t.commercial_score, t.title, {SCHOOL_SQL}, a.name, t.deadline_at
                    FROM tenders t JOIN authorities a ON a.id = t.authority_id
                    LEFT JOIN tender_feedback f ON f.tender_id = t.id
                    WHERE {active} ORDER BY t.commercial_score DESC NULLS LAST LIMIT 10""").fetchall()
        now = self.now()
        reg = {r[0]: r for r in regions}
        kpis = ""
        for code, name in REGIONS.items():
            r = reg.get(code, (code, 0, 0, 0, 0, None))
            kpis += (f'<a class="kpi" style="text-decoration:none;color:inherit" href="/?regione={code}">'
                     f'<span class="meta">{e(name)}</span><b>{r[1]}</b>aperte · {r[2]} da verificare'
                     f'<div class="meta">{r[3]} seguite · valore {_money(r[4])}</div></a>')
        tot = sum(r[1] for r in regions), sum(r[2] for r in regions)
        kpis = (f'<div class="kpi"><span class="meta">Tre regioni</span><b>{tot[0]}</b>aperte · {tot[1]} da verificare'
                f'</div>{kpis}')
        counts = {p: n for p, n, *_ in provinces}
        best = {p: b for p, _, b, *_ in provinces if b is not None}
        open_by = {p: op for p, _, _, _, op in provinces}
        mapsvg = svg(counts, best, lambda p: f"/?provincia={p}&vista={'aperte' if open_by.get(p) else 'da_verificare'}")
        prov_rows = "".join(
            f'<tr><td><a href="/?provincia={p}">{e(PROVINCES.get(p, ("", p))[1])} ({e(p)})</a></td><td>{n}</td>'
            f'<td>{op}</td><td>{b if b is not None else "–"}</td><td>{_fmt_dt(dl)}</td></tr>'
            for p, n, b, dl, op in provinces) or '<tr><td colspan="5" class="meta">Nessuna gara attiva</td></tr>'
        mx = max([n for _, n, _ in cats] or [1])
        cat_rows = "".join(
            f'<tr><td>{e(CATEGORIES.get(k or "", k or "—"))}</td><td style="width:45%"><div class="bar">'
            f'<i style="width:{int(100 * n / mx)}%"></i></div></td><td>{n}</td><td>{int(a) if a is not None else "–"}</td></tr>'
            for k, n, a in cats)
        top_rows = "".join(
            f'<tr><td><span class="score {_score_class(sc)}" style="display:inline-block;width:38px;padding:2px 0;'
            f'font-size:14px">{sc if sc is not None else "–"}</span></td><td><a href="/gara/{tid}">{e(title[:90])}</a>'
            f'<div class="meta">{e(school or authority)}</div></td><td>{_fmt_dt(dl)}'
            f'<div class="meta">{e(_days_left(dl, now))}</div></td></tr>'
            for tid, sc, title, school, authority, dl in top)
        body = (f'<div class="kpis">{kpis}</div>'
                f'<section><h2>Mappa delle gare attive per provincia</h2>{mapsvg}'
                f'<p class="meta">Tocca una provincia per vedere le sue gare. Cerchio più grande = più gare.</p></section>'
                f'<div class="grid2"><section><h2>Per provincia</h2><table><tr><th>Provincia</th><th>Gare</th>'
                f'<th>Aperte</th><th>Punteggio migliore</th><th>Prima scadenza</th></tr>{prov_rows}</table></section>'
                f'<section><h2>Per tipo</h2><table><tr><th>Tipo</th><th></th><th>Gare</th><th>Punteggio medio</th></tr>'
                f'{cat_rows}</table></section></div>'
                f'<section><h2>Le 10 opportunità migliori</h2><table>{top_rows}</table></section>')
        return _page("Mappa e analisi", body)

    def notifications_page(self) -> bytes:
        import os
        recipients = [a.strip() for a in os.environ.get("T85_MAIL_TO", "").split(",") if a.strip()]
        with self._conn() as c:
            sent = c.execute("""SELECT sent_at, status, recipients, tenders, alerts, detail FROM notifications_sent
                                ORDER BY sent_at DESC LIMIT 20""").fetchall()
            alerts = c.execute("""SELECT al.id, al.created_at, al.severity::text, al.kind::text, al.message, al.tender_id
                                  FROM alerts al WHERE al.acknowledged_at IS NULL
                                  ORDER BY al.created_at DESC LIMIT 100""").fetchall()
        if recipients:
            mail = (f'<p>Il riepilogo arriva dal lunedì al sabato alle 7:30 a: <b>{e(", ".join(recipients))}</b>.</p>'
                    '<p class="meta">Per aggiungere una collega: scrivere il suo indirizzo in T85_MAIL_TO nel file .env '
                    'del PC (indirizzi separati da virgola) e riavviare il worker.</p>')
        else:
            mail = '<p>Destinatari non indicati: manca T85_MAIL_TO nel file .env del PC.</p>'
        sent_rows = "".join(f'<tr><td>{_fmt_dt(t)}</td><td>{e(s)}</td><td>{n} gare, {a} avvisi a {r} destinatari'
                            f'{" – " + e(d[:200]) if d else ""}</td></tr>' for t, s, r, n, a, d in sent) or \
            '<tr><td class="meta">Nessun invio registrato</td></tr>'
        kinds = {"nuova_opportunita": "Nuova gara", "rettifica": "Rettifica", "cambio_stato": "Cambio",
                 "anomalia_admin": "Da controllare", "fonte_non_raggiungibile": "Fonte irraggiungibile",
                 "schema_cambiato": "Fonte cambiata", "scadenza_72h": "Scade entro 72 ore"}
        al_rows = "".join(
            f'<tr><td>{_fmt_dt(t)}</td><td><span class="tag{" urgent" if sev in ("warning", "critical") else ""}">'
            f'{e(kinds.get(k, k.replace("_", " ")))}</span></td><td>{e(msg[:400])}'
            f'{f" · <a href=/gara/{tid}>scheda</a>" if tid else ""}</td><td><form method="post" '
            f'action="/allerta/{aid}/letta"><button type="submit">Letta</button></form></td></tr>'
            for aid, t, sev, k, msg, tid in alerts) or '<tr><td class="meta">Nessun avviso da leggere</td></tr>'
        body = (f'<section><h2>Email giornaliera</h2>{mail}<table>{sent_rows}</table></section>'
                f'<section><h2>Avvisi da leggere ({len(alerts)})</h2><table>{al_rows}</table></section>')
        return _page("Notifiche", body)

    def _card(self, r, now, back) -> str:
        (tid, score, title, authority, deadline, region, province, municipality, cat, part, value, dests,
         decision, by, school, descr) = r
        school, guessed = school_label(school, title, descr)
        urgent = deadline and (deadline - now).total_seconds() < 72 * 3600
        place = ", ".join(x for x in (municipality, province) if x) or REGIONS.get(region or "", "")
        tags = f'<span class="tag">{e(CATEGORIES.get(cat or "", cat or ""))}</span>'
        if dests:
            tags += f'<span class="tag">{e(", ".join(dests[:4]))}</span>'
        if _is_big(value, authority):
            tags += '<span class="tag big">Gara grande</span>'
        if decision == "seguo":
            tags += f'<span class="tag follow">La segue {e(by or "")}</span>'
        dl = f'<b>{_fmt_dt(deadline)}</b> ({e(_days_left(deadline, now))})' if deadline else "<b>scadenza da verificare</b>"
        if urgent:
            dl = f'<span class="tag urgent">Scade presto</span> {dl}'
        if decision:
            actions = (f'<input type="hidden" name="decisione" value="annulla">'
                       f'<button type="submit">Annulla scelta</button>')
        else:
            actions = ('<input type="text" name="nome" placeholder="Il tuo nome" size="10">'
                       '<button class="follow" type="submit" name="decisione" value="seguo">La seguo</button>'
                       '<button class="discard" type="submit" name="decisione" value="scartata">Scarta</button>')
        return f"""<div class="card"><div class="score {_score_class(score)}">{score if score is not None else "–"}</div>
<div><a class="title" href="/gara/{tid}">{e(title)}</a>
<div class="school">{_school_html(school, guessed, authority)}{f" · {e(place)}" if place else ""}</div>
<div class="meta">Scadenza: {dl} · Valore: {_money(value)} · Partecipazione: {e(PARTICIPATION.get(part, part))}</div>
<div class="meta">{tags}</div></div>
<form class="actions" method="post" action="/gara/{tid}/decisione"><input type="hidden" name="torna" value="{e(back)}">{actions}</form></div>"""

    def detail_page(self, tender_id: str) -> bytes | None:
        with self._conn() as c:
            t = c.execute(
                """SELECT t.title, t.description, a.name, a.fiscal_code, t.status::text, t.deadline_at,
                          t.deadline_verified, t.participation::text, t.participation_url, t.estimated_value,
                          t.cpv_codes, t.region::text, t.province, t.municipality, t.category::text,
                          t.commercial_score, t.relevance_note, t.primary_source_url, t.destinations,
                          t.published_at, t.notice_type::text, f.decision, f.decided_by, {SCHOOL_SQL}
                   FROM tenders t JOIN authorities a ON a.id = t.authority_id
                   LEFT JOIN tender_feedback f ON f.tender_id = t.id WHERE t.id = %s""".format(SCHOOL_SQL=SCHOOL_SQL),
                (tender_id,)).fetchone()
            if t is None:
                return None
            cls = c.execute(
                """SELECT score_relevance, score_value, score_t85_fit, score_time, score_completeness,
                          score_proximity, score_explanation FROM classifications
                   WHERE tender_id = %s ORDER BY version DESC LIMIT 1""", (tender_id,)).fetchone()
            ids = c.execute("SELECT scheme, value FROM tender_identifiers WHERE tender_id = %s AND scheme IN "
                            "('CIG','PVL_AVVISO','TED_PN') ORDER BY scheme", (tender_id,)).fetchall()
            docs = c.execute("SELECT kind, source_url, extraction_status, analysis, last_error FROM documents "
                             "WHERE tender_id = %s ORDER BY id", (tender_id,)).fetchall()
            events = c.execute("SELECT occurred_at, event_type, note FROM tender_events WHERE tender_id = %s "
                               "ORDER BY occurred_at DESC LIMIT 20", (tender_id,)).fetchall()
        (title, descr, authority, cf, status, deadline, verified, part, part_url, value, cpv, region, province,
         municipality, cat, score, note, src, dests, published, notice, decision, by, school) = t
        school, guessed = school_label(school, title, descr)
        now = self.now()

        def row(label, val):
            return f"<tr><th>{e(label)}</th><td>{val}</td></tr>"

        link = _safe_url(part_url)
        part_html = e(PARTICIPATION.get(part, part)) + (f' · <a href="{e(link)}" rel="noopener noreferrer" '
                                                         f'target="_blank">{e(link[:80])}</a>' if link else "")
        srcl = _safe_url(src)
        info = "".join([
            row("Istituto", f"<b>{e(school)}</b>" + (" <span class='meta'>(dal testo dell'avviso)</span>"
                                                     if guessed else "") if school else
                "<span class='meta'>non indicato nell'avviso</span>"),
            row("Stazione appaltante", e(authority) + (f" (CF {e(cf)})" if cf else "")),
            row("Luogo", e(", ".join(x for x in (municipality, province, REGIONS.get(region or "", "")) if x) or "—")),
            row("Tipo", e(CATEGORIES.get(cat or "", cat or "—"))),
            row("Avviso", e((notice or "").replace("_", " "))),
            row("Stato", e(status.replace("_", " "))),
            row("Scadenza", f"{_fmt_dt(deadline)}" + (f" ({e(_days_left(deadline, now))})" if deadline else "")
                            + ("" if verified or not deadline else " (da verificare)")),
            row("Pubblicata", _fmt_dt(published)),
            row("Partecipazione", part_html),
            row("Valore stimato", _money(value)),
            row("Destinazioni", e(", ".join(dests or []) or "—")),
            row("Identificativi", e(", ".join(f"{s} {v}" for s, v in ids) or "—")),
            row("CPV", e(", ".join(cpv or []) or "—")),
            row("Fonte", f'<a href="{e(srcl)}" rel="noopener noreferrer" target="_blank">apri l\'avviso</a>'
                if srcl else "—"),
        ])
        score_html = ""
        if cls:
            expl = cls[6] or {}
            for (key, (label, mx)), pts in zip(SCORE_LABELS.items(), cls[:6]):
                why = expl.get(key)
                why = "; ".join(why) if isinstance(why, list) else (why or "")
                score_html += (f'<tr><th>{e(label)} <span class="meta">{pts}/{mx}</span></th><td>'
                               f'<div class="bar"><i style="width:{int(100 * pts / mx)}%"></i></div>'
                               f'<div class="meta">{e(str(why))}</div></td></tr>')
        doc_html = ""
        for kind, url, st, analysis, err in docs:
            u = _safe_url(url)
            head = f'<a href="{e(u)}" rel="noopener noreferrer" target="_blank">{e(kind)}</a>' if u else e(kind)
            fields = (analysis or {}).get("fields", {}) if isinstance(analysis, dict) else {}
            items = "".join(
                f'<li><b>{e(k.replace("_", " "))}</b>: {e(str(v.get("value")))} '
                f'<span class="meta">(pag. {e(str(v.get("page") or "?"))})</span>'
                f'<blockquote>{e(str(v.get("quote", "")))}</blockquote></li>' for k, v in fields.items())
            doc_html += (f"<li>{head} <span class='meta'>{e(st)}{' – ' + e(err) if err else ''}</span>"
                         f"{f'<ul>{items}</ul>' if items else ''}</li>")
        ev_html = "".join(f"<tr><th>{_fmt_dt(o)}</th><td>{e(t_.replace('_', ' '))}"
                          f"{' – ' + e(n[:300]) if n else ''}</td></tr>" for o, t_, n in events)
        if decision:
            fb = (f'<p>{"La segue" if decision == "seguo" else "Scartata da"} {e(by or "")}.</p>'
                  f'<form method="post" action="/gara/{tender_id}/decisione"><input type="hidden" name="torna" '
                  f'value="/gara/{tender_id}"><input type="hidden" name="decisione" value="annulla">'
                  f'<button type="submit">Annulla scelta</button></form>')
        else:
            fb = (f'<form method="post" action="/gara/{tender_id}/decisione" class="filters">'
                  f'<input type="hidden" name="torna" value="/gara/{tender_id}">'
                  f'<input type="text" name="nome" placeholder="Il tuo nome">'
                  f'<button class="follow" type="submit" name="decisione" value="seguo">La seguo</button>'
                  f'<button class="discard" type="submit" name="decisione" value="scartata">Scarta</button></form>')
        body = f"""<p><a href="/">← Torna all'elenco</a></p>
<div class="card" style="grid-template-columns:64px 1fr"><div class="score {_score_class(score)}">{score if score is not None else "–"}</div>
<div><div class="title">{e(title)}</div><div class="school">{_school_html(school, guessed, authority)}</div>
<div class="meta">{e(note or "")}</div></div></div>
<section><h2>Decisione</h2>{fb}</section>
<section><h2>Dati della gara</h2><table>{info}</table>
{f'<p class="meta" style="margin-top:10px">{e(descr[:1500])}</p>' if descr and descr != title else ''}</section>
<section><h2>Perché questo punteggio</h2><table>{score_html or '<tr><td>Non ancora calcolato</td></tr>'}</table></section>
<section><h2>Documenti</h2>{f'<ul>{doc_html}</ul>' if doc_html else '<p class="meta">Nessun documento collegato.</p>'}</section>
<section><h2>Storico</h2><table>{ev_html}</table></section>"""
        return _page(title[:60], body)


class _ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, fmt, *args):  # niente log di ogni richiesta
        pass


def serve(dsn: str, host: str = "127.0.0.1", port: int = 8085) -> None:
    app = Dashboard(dsn, password=os.environ.get("T85_DASHBOARD_PASSWORD", "").strip() or None)
    exposed = os.environ.get("T85_DASHBOARD_BIND", "127.0.0.1") not in ("127.0.0.1", "localhost", "")
    if exposed and (not app.password or len(app.password) < 8):
        raise SystemExit("Dashboard aperta sulla rete (T85_DASHBOARD_BIND) senza una password di almeno 8 caratteri "
                         "in T85_DASHBOARD_PASSWORD: non parto.")
    print("Accesso con password: " + ("attivo" if app.password else "non attivo (solo da questo PC)"), flush=True)
    with make_server(host, port, app, server_class=_ThreadingServer, handler_class=_QuietHandler) as srv:
        print(f"Dashboard su http://{'localhost' if host in ('0.0.0.0', '127.0.0.1') else host}:{port}", flush=True)
        srv.serve_forever()
