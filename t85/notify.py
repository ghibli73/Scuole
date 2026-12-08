"""Email giornaliera (FASE 6): nuove gare, scadenze entro 72 ore, novita sulle gare seguite.

Configurazione solo da variabili d'ambiente (file .env sul PC, mai nel repository):
T85_SMTP_HOST, T85_SMTP_PORT, T85_SMTP_USER, T85_SMTP_PASSWORD, T85_MAIL_FROM, T85_MAIL_TO, T85_DASHBOARD_URL.
"""
from __future__ import annotations

import html
import os
import smtplib
import ssl
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from zoneinfo import ZoneInfo

from psycopg import Connection

from t85.schoolname import SCHOOL_SQL, school_label

ROME = ZoneInfo("Europe/Rome")
e = html.escape


@dataclass
class MailConfig:
    host: str
    port: int
    user: str
    password: str
    sender: str
    recipients: list[str]
    dashboard_url: str

    @classmethod
    def from_env(cls, env=os.environ) -> "MailConfig | None":
        user = env.get("T85_SMTP_USER", "").strip()
        password = env.get("T85_SMTP_PASSWORD", "").replace(" ", "").strip()
        to = [a.strip() for a in env.get("T85_MAIL_TO", "").split(",") if a.strip()]
        if not (user and password and to):
            return None
        return cls(host=env.get("T85_SMTP_HOST", "smtp.gmail.com").strip(),
                   port=int(env.get("T85_SMTP_PORT", "587")), user=user, password=password,
                   sender=env.get("T85_MAIL_FROM", "").strip() or user, recipients=to,
                   dashboard_url=env.get("T85_DASHBOARD_URL", "http://localhost:8085").rstrip("/"))


@dataclass
class Digest:
    new: list[tuple] = field(default_factory=list)          # (id, score, title, authority, deadline, category, place)
    expiring: list[tuple] = field(default_factory=list)
    followed_changes: list[tuple] = field(default_factory=list)  # (id, title, event_type, occurred_at)
    anomalies: list[tuple] = field(default_factory=list)     # (id, kind, message)
    alert_ids: list[int] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.new or self.expiring or self.followed_changes or self.anomalies)


def _who(authority: str, school: str | None, title: str, descr: str | None) -> str:
    """Istituto in evidenza; la stazione appaltante solo se diversa."""
    name, _ = school_label(school, title, descr)
    if not name:
        return f"Istituto non indicato · gara di {authority}"
    return name if name.strip().lower() == authority.strip().lower() else f"{name} · gara di {authority}"


def collect(conn: Connection, since: datetime | None) -> Digest:
    d = Digest()
    rows = conn.execute(
        f"""SELECT al.id, t.id, t.commercial_score, t.title, a.name, t.deadline_at, t.category::text,
                  concat_ws(', ', t.municipality, t.province), {SCHOOL_SQL}, t.description
           FROM t85.alerts al JOIN t85.tenders t ON t.id = al.tender_id
           JOIN t85.authorities a ON a.id = t.authority_id
           LEFT JOIN t85.tender_feedback f ON f.tender_id = t.id
           WHERE al.kind = 'nuova_opportunita' AND al.notified_at IS NULL AND al.acknowledged_at IS NULL
             AND t.is_relevant AND t.status = 'aperta' AND t.deadline_at > now()
             AND f.decision IS DISTINCT FROM 'scartata'
           ORDER BY t.commercial_score DESC NULLS LAST, t.deadline_at""").fetchall()
    for r in rows:
        d.alert_ids.append(r[0])
        tid, score, title, auth, dl, cat, place, school, descr = r[1:]
        d.new.append((tid, score, title, _who(auth, school, title, descr), dl, cat, place))
    rows = conn.execute(
        f"""SELECT t.id, t.commercial_score, t.title, a.name, t.deadline_at, t.category::text,
                  concat_ws(', ', t.municipality, t.province), {SCHOOL_SQL}, t.description
           FROM t85.v_expiring_72h v JOIN t85.tenders t ON t.id = v.id
           JOIN t85.authorities a ON a.id = t.authority_id
           LEFT JOIN t85.tender_feedback f ON f.tender_id = v.id
           WHERE f.decision IS DISTINCT FROM 'scartata' ORDER BY v.deadline_at""").fetchall()
    d.expiring = [(tid, score, title, _who(auth, school, title, descr), dl, cat, place)
                  for tid, score, title, auth, dl, cat, place, school, descr in rows]
    d.followed_changes = conn.execute(
        """SELECT t.id, t.title, ev.event_type, ev.occurred_at
           FROM t85.tender_events ev JOIN t85.tenders t ON t.id = ev.tender_id
           JOIN t85.tender_feedback f ON f.tender_id = t.id AND f.decision = 'seguo'
           WHERE ev.event_type IN ('deadline_changed', 'rectified', 'updated', 'status_changed', 'closed',
                                   'document_added')
             AND ev.occurred_at > coalesce(%s, now() - interval '1 day')
           ORDER BY ev.occurred_at""", (since,)).fetchall()
    rows = conn.execute(
        """SELECT id, tender_id, kind::text, message FROM t85.alerts
           WHERE notified_at IS NULL AND acknowledged_at IS NULL
             AND kind IN ('anomalia_admin', 'fonte_non_raggiungibile', 'schema_cambiato', 'rettifica')
           ORDER BY created_at""").fetchall()
    for r in rows:
        d.alert_ids.append(r[0])
        d.anomalies.append(r[1:])
    return d


def _when(dt: datetime | None) -> str:
    return dt.astimezone(ROME).strftime("%d/%m/%Y %H:%M") if dt else "da verificare"


EVENT_LABEL = {"deadline_changed": "scadenza cambiata", "rectified": "rettifica", "updated": "dati aggiornati",
               "status_changed": "stato cambiato", "closed": "chiusa", "document_added": "nuovo documento"}


def render(d: Digest, dashboard_url: str, today: datetime) -> tuple[str, str, str]:
    """Restituisce (oggetto, testo, html). Tutti i testi delle fonti passano da escape."""
    day = today.astimezone(ROME).strftime("%d/%m/%Y")
    n = len(d.new)
    subject = (f"T85 gare scuole {day}: {n} nuov{'a gara' if n == 1 else 'e gare'}" if n
               else f"T85 gare scuole {day}: nessuna nuova gara")
    if d.expiring:
        subject += f", {len(d.expiring)} in scadenza"

    def line(r):
        tid, score, title, auth, dl, cat, place = r
        return (f"- [{score if score is not None else '-'}/100] {title}\n  {auth}{' - ' + place if place else ''}"
                f"\n  Scadenza: {_when(dl)}\n  {dashboard_url}/gara/{tid}")

    parts = [f"Riepilogo del {day}", ""]
    if d.new:
        parts += ["NUOVE GARE", *map(line, d.new), ""]
    if d.expiring:
        parts += ["IN SCADENZA ENTRO 72 ORE", *map(line, d.expiring), ""]
    if d.followed_changes:
        parts += ["NOVITA SULLE GARE CHE SEGUITE",
                  *(f"- {t}: {EVENT_LABEL.get(ev, ev)} ({_when(at)})\n  {dashboard_url}/gara/{tid}"
                    for tid, t, ev, at in d.followed_changes), ""]
    if d.anomalies:
        parts += ["SEGNALAZIONI TECNICHE", *(f"- {m}" for _, _, m in d.anomalies), ""]
    if d.empty:
        parts += ["Nessuna novita oggi. Il sistema ha controllato regolarmente le fonti.", ""]
    parts += [f"Dashboard: {dashboard_url}",
              "Email automatica di T85 School Tender Intelligence. Nessuna risposta o candidatura viene inviata "
              "per conto di Turismo 85."]
    text = "\n".join(parts)

    def card(r):
        tid, score, title, auth, dl, cat, place = r
        color = "#1f7a3a" if (score or 0) >= 70 else ("#a86a00" if (score or 0) >= 45 else "#8a8f98")
        return (f'<tr><td style="padding:8px 10px;vertical-align:top"><span style="display:inline-block;min-width:38px;'
                f'text-align:center;background:{color};color:#fff;border-radius:6px;padding:4px 6px;font-weight:700">'
                f'{score if score is not None else "-"}</span></td><td style="padding:8px 10px">'
                f'<a href="{e(dashboard_url)}/gara/{tid}" style="color:#0b5cad;font-weight:600;text-decoration:none">'
                f'{e(title)}</a><br><span style="color:#5d6675;font-size:13px">{e(auth)}'
                f'{" · " + e(place) if place else ""}<br>Scadenza: <b>{e(_when(dl))}</b></span></td></tr>')

    def table(rows):
        return f'<table style="border-collapse:collapse;width:100%">{"".join(map(card, rows))}</table>'

    body = [f'<h2 style="font:600 18px system-ui,sans-serif;margin:0 0 12px">Gare per le scuole · {e(day)}</h2>']
    if d.new:
        body += ['<h3 style="font:600 15px system-ui,sans-serif">Nuove gare</h3>', table(d.new)]
    if d.expiring:
        body += ['<h3 style="font:600 15px system-ui,sans-serif;color:#9a2b2b">In scadenza entro 72 ore</h3>',
                 table(d.expiring)]
    if d.followed_changes:
        body += ['<h3 style="font:600 15px system-ui,sans-serif">Novità sulle gare che seguite</h3><ul>',
                 *(f'<li><a href="{e(dashboard_url)}/gara/{tid}">{e(t)}</a>: {e(EVENT_LABEL.get(ev, ev))} '
                   f'({e(_when(at))})</li>' for tid, t, ev, at in d.followed_changes), "</ul>"]
    if d.anomalies:
        body += ['<h3 style="font:600 15px system-ui,sans-serif;color:#5d6675">Segnalazioni tecniche</h3><ul>',
                 *(f'<li style="color:#5d6675">{e(m)}</li>' for _, _, m in d.anomalies), "</ul>"]
    if d.empty:
        body.append("<p>Nessuna novità oggi. Il sistema ha controllato regolarmente le fonti.</p>")
    body.append(f'<p style="margin-top:18px"><a href="{e(dashboard_url)}" style="background:#1d2330;color:#fff;'
                f'padding:8px 14px;border-radius:6px;text-decoration:none">Apri la dashboard</a></p>'
                '<p style="color:#8a8f98;font-size:12px">Email automatica di T85 School Tender Intelligence. '
                'Nessuna risposta o candidatura viene inviata per conto di Turismo 85.</p>')
    html_body = ('<div style="font:15px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;color:#1d2330;'
                 f'max-width:680px">{"".join(body)}</div>')
    return subject, text, html_body


def build_message(cfg: MailConfig, subject: str, text: str, html_body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("T85 Gare scuole", cfg.sender))
    msg["To"] = ", ".join(cfg.recipients)
    msg["Message-ID"] = make_msgid(domain="t85.local")
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    return msg


def send(cfg: MailConfig, msg: EmailMessage, smtp_factory=smtplib.SMTP) -> None:
    ctx = ssl.create_default_context()
    if cfg.port == 465:
        with smtplib.SMTP_SSL(cfg.host, cfg.port, context=ctx, timeout=60) as s:
            s.login(cfg.user, cfg.password)
            s.send_message(msg)
        return
    with smtp_factory(cfg.host, cfg.port, timeout=60) as s:
        s.starttls(context=ctx)
        s.login(cfg.user, cfg.password)
        s.send_message(msg)


def daily_digest(conn: Connection, *, cfg: MailConfig | None, now: datetime | None = None,
                 smtp_factory=smtplib.SMTP) -> str:
    """Prepara e invia il riepilogo. Restituisce lo stato registrato in notifications_sent."""
    now = now or datetime.now(timezone.utc)
    since = conn.execute("SELECT max(sent_at) FROM t85.notifications_sent WHERE status = 'inviata'").fetchone()[0]
    d = collect(conn, since)
    if cfg is None:
        conn.execute("""INSERT INTO t85.notifications_sent (kind, recipients, tenders, alerts, status, detail)
                        VALUES ('riepilogo_giornaliero', 0, %s, %s, 'saltata', 'email non configurata (.env)')""",
                     (len(d.new), len(d.alert_ids)))
        return "saltata"
    subject, text, html_body = render(d, cfg.dashboard_url, now)
    try:
        send(cfg, build_message(cfg, subject, text, html_body), smtp_factory=smtp_factory)
    except (smtplib.SMTPException, OSError) as exc:
        conn.execute("""INSERT INTO t85.notifications_sent (kind, recipients, tenders, alerts, status, detail)
                        VALUES ('riepilogo_giornaliero', %s, %s, %s, 'errore', %s)""",
                     (len(cfg.recipients), len(d.new), len(d.alert_ids), f"{type(exc).__name__}: {exc}"[:1000]))
        raise
    with conn.transaction():
        if d.alert_ids:
            conn.execute("UPDATE t85.alerts SET notified_at = now() WHERE id = ANY(%s)", (d.alert_ids,))
        conn.execute("""INSERT INTO t85.notifications_sent (kind, recipients, tenders, alerts, status, detail)
                        VALUES ('riepilogo_giornaliero', %s, %s, %s, 'inviata', %s)""",
                     (len(cfg.recipients), len(d.new), len(d.alert_ids), subject))
    return "inviata"
