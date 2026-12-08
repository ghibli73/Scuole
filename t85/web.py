"""Dashboard web locale (FASE 6): elenco delle gare per punteggio, dettaglio, "la seguo / scarta".

Solo libreria standard (WSGI). Pensata per girare sul PC di Turismo 85 su 127.0.0.1.
Tutti i testi provenienti dalle fonti sono dati: vengono sempre sottoposti a escape HTML.
"""
from __future__ import annotations

import html
import json
import re
import uuid
from datetime import datetime, timezone
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlencode, urlsplit
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server
from zoneinfo import ZoneInfo

import psycopg

from t85.schoolname import SCHOOL_SQL, school_label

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
    "seguite": "Le seguo",
    "scartate": "Scartate",
}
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
.tag.urgent{background:#fdecea;color:#9a2b2b}.tag.follow{background:#e7f4ea;color:var(--hi)}
.actions{display:flex;flex-direction:column;gap:6px;min-width:110px}
.empty{color:var(--muted);padding:30px;text-align:center;background:#fff;border:1px dashed var(--line);border-radius:10px}
table{border-collapse:collapse;width:100%;background:#fff}td,th{border-bottom:1px solid var(--line);padding:7px 8px;text-align:left;vertical-align:top;font-size:14px}
th{color:var(--muted);font-weight:600;width:220px}
section{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px;margin-bottom:14px}
section h2{font-size:15px;margin:0 0 10px}
.bar{height:8px;background:#eef0f3;border-radius:4px;overflow:hidden}.bar i{display:block;height:100%;background:var(--accent)}
blockquote{margin:4px 0 0;padding:6px 10px;border-left:3px solid var(--line);color:var(--muted);font-size:13px;background:#fafbfc}
a{color:var(--accent)}
"""


def _page(title: str, body: str) -> bytes:
    return f"""<!DOCTYPE html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{e(title)} – T85 Gare scuole</title>
<style>{CSS}</style></head><body>
<header><h1><a href="/" style="color:inherit;text-decoration:none">T85 · Gare per le scuole</a></h1>
<span class="sub">Viaggi d'istruzione, soggiorni linguistici, Erasmus+ · FVG, Veneto, Lombardia</span></header>
<main>{body}</main></body></html>""".encode("utf-8")


def _school_html(school: str | None, guessed: bool, authority: str) -> str:
    """Istituto in evidenza; la stazione appaltante solo se diversa."""
    if school:
        out = f"<b>{e(school)}</b>"
        if school.strip().lower() != (authority or "").strip().lower():
            out += f' <span class="meta">· gara di {e(authority)}</span>'
        return out
    return f'<b>Istituto non indicato</b> <span class="meta">· gara di {e(authority)}</span>'


class Dashboard:
    def __init__(self, dsn: str, now=lambda: datetime.now(timezone.utc)):
        self.dsn = dsn
        self.now = now

    def _conn(self) -> psycopg.Connection:
        c = psycopg.connect(self.dsn, autocommit=True)
        c.execute("SET search_path = t85, public")
        return c

    # -- WSGI ---------------------------------------------------------------

    def __call__(self, environ, start_response):
        method = environ["REQUEST_METHOD"]
        path = environ.get("PATH_INFO", "/")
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

    def list_page(self, q: dict) -> bytes:
        view = (q.get("vista") or ["aperte"])[0]
        view = view if view in VIEWS else "aperte"
        region = (q.get("regione") or [""])[0]
        region = region if region in REGIONS else ""
        cat = (q.get("categoria") or [""])[0]
        cat = cat if cat in CATEGORIES else ""
        where = ["t.is_relevant IS TRUE"]
        params: list = []
        if view == "aperte":
            where += ["t.status = 'aperta'", "t.deadline_at > now()", "f.decision IS DISTINCT FROM 'scartata'"]
        elif view == "da_verificare":
            where += ["t.status = 'da_verificare'", "(t.deadline_at IS NULL OR t.deadline_at > now())",
                      "f.decision IS DISTINCT FROM 'scartata'"]
        elif view == "seguite":
            where = ["f.decision = 'seguo'", "t.status IN ('da_verificare','aperta','sospesa')"]
        else:
            where = ["f.decision = 'scartata'", "t.status IN ('da_verificare','aperta','sospesa')"]
        if region:
            where.append("t.region = %s")
            params.append(region)
        if cat:
            where.append("t.category = %s")
            params.append(cat)
        with self._conn() as c:
            rows = c.execute(
                f"""SELECT t.id, t.commercial_score, t.title, a.name, t.deadline_at, t.region::text, t.province,
                           t.municipality, t.category::text, t.participation::text, t.estimated_value,
                           t.destinations, f.decision, f.decided_by, {SCHOOL_SQL}, t.description
                    FROM tenders t JOIN authorities a ON a.id = t.authority_id
                    LEFT JOIN tender_feedback f ON f.tender_id = t.id
                    WHERE {' AND '.join(where)}
                    ORDER BY t.commercial_score DESC NULLS LAST, t.deadline_at NULLS LAST LIMIT 300""",
                params).fetchall()
            counts = dict(c.execute(
                """SELECT 'aperte', count(*) FROM tenders t LEFT JOIN tender_feedback f ON f.tender_id = t.id
                   WHERE t.is_relevant AND t.status = 'aperta' AND t.deadline_at > now()
                     AND f.decision IS DISTINCT FROM 'scartata'
                   UNION ALL
                   SELECT 'da_verificare', count(*) FROM tenders t LEFT JOIN tender_feedback f ON f.tender_id = t.id
                   WHERE t.is_relevant AND t.status = 'da_verificare'
                     AND (t.deadline_at IS NULL OR t.deadline_at > now()) AND f.decision IS DISTINCT FROM 'scartata'
                   UNION ALL
                   SELECT 'seguite', count(*) FROM tender_feedback f JOIN tenders t ON t.id = f.tender_id
                   WHERE f.decision = 'seguo' AND t.status IN ('da_verificare','aperta','sospesa')""").fetchall())
            last = c.execute("SELECT max(finished_at) FROM monitoring_runs WHERE status IN ('success','partial')"
                             ).fetchone()[0]
        now = self.now()
        base = {"regione": region, "categoria": cat}
        tabs = "".join(
            f'<a class="{"on" if k == view else ""}" href="/?{e(urlencode({**base, "vista": k}))}">{e(label)}'
            f'{f" ({counts[k]})" if k in counts else ""}</a>' for k, label in VIEWS.items())
        reg_opts = '<option value="">Tutte le regioni</option>' + "".join(
            f'<option value="{k}"{" selected" if k == region else ""}>{e(v)}</option>' for k, v in REGIONS.items())
        cat_opts = '<option value="">Tutti i tipi</option>' + "".join(
            f'<option value="{k}"{" selected" if k == cat else ""}>{e(v)}</option>'
            for k, v in CATEGORIES.items() if k != "non_pertinente")
        filters = (f'<form class="filters" method="get"><input type="hidden" name="vista" value="{e(view)}">'
                   f'<select name="regione">{reg_opts}</select><select name="categoria">{cat_opts}</select>'
                   f'<button type="submit">Filtra</button>'
                   f'<span class="meta">Ultimo aggiornamento: {_fmt_dt(last)} · <a href="/stato">stato del sistema</a></span></form>')
        back = "/?" + urlencode({**base, "vista": view})
        cards = "".join(self._card(r, now, back) for r in rows) or \
            '<div class="empty">Nessuna gara in questo elenco.</div>'
        return _page(VIEWS[view], f'<nav class="tabs">{tabs}</nav>{filters}{cards}')

    def _card(self, r, now, back) -> str:
        (tid, score, title, authority, deadline, region, province, municipality, cat, part, value, dests,
         decision, by, school, descr) = r
        school, guessed = school_label(school, title, descr)
        urgent = deadline and (deadline - now).total_seconds() < 72 * 3600
        place = ", ".join(x for x in (municipality, province) if x) or REGIONS.get(region or "", "")
        tags = f'<span class="tag">{e(CATEGORIES.get(cat or "", cat or ""))}</span>'
        if dests:
            tags += f'<span class="tag">{e(", ".join(dests[:4]))}</span>'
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
    with make_server(host, port, Dashboard(dsn), server_class=_ThreadingServer, handler_class=_QuietHandler) as srv:
        print(f"Dashboard su http://{'localhost' if host in ('0.0.0.0', '127.0.0.1') else host}:{port}", flush=True)
        srv.serve_forever()
