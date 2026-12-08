"""Nome dell'istituto scolastico da mettere in evidenza (dashboard ed email).

Ordine: scuola collegata dall'anagrafe MIM, stazione appaltante se e una scuola,
altrimenti un nome di istituto trovato nell'oggetto o nella descrizione (es. gare di Regioni o centrali).
"""
from __future__ import annotations

import re

# SQL comune: richiede gli alias t (tenders), a (authorities)
SCHOOL_SQL = """coalesce(
    (SELECT s.name FROM t85.schools s WHERE s.id = t.school_id),
    (SELECT s.name FROM t85.schools s WHERE s.id = a.school_id),
    CASE WHEN a.is_school THEN a.name END)"""

_PREFIX = (r"(?i:istituto\s+comprensivo(?:\s+statale)?|istituto\s+(?:d['’]|di\s+)istruzione\s+superiore|"
           r"istituto\s+tecnico(?:\s+\w+)?|istituto\s+professionale|istituto\s+statale|istituto\s+omnicomprensivo|"
           r"liceo(?:\s+(?:scientifico|classico|linguistico|artistico|statale|delle\s+scienze\s+umane))*|"
           r"convitto\s+nazionale|educandato|direzione\s+didattica)|I\.\s?C\.|I\.\s?I\.\s?S\.|I\.S\.I\.S\.|"
           r"\bIC\b|\bIIS\b|\bISIS\b|\bITIS\b|\bITC\b|\bITET\b|\bIPSIA\b")
# Nome: parole con iniziale maiuscola, numeri, particelle (di, del, ...) o un nome tra virgolette.
_WORD = r"""(?:[A-ZÀ-Ý][\w'’.]*|\d{1,3}|"[^"]{2,50}"|“[^”]{2,50}”)"""
_NAME = re.compile("(?:" + _PREFIX + ")" + r"\s+(?:(?:di|de|del|della|dei|delle)\s+)?" + _WORD
                   + r"(?:\s+(?:(?:di|de|del|della|e|-)\s+)?" + _WORD + r"){0,4}")


def from_text(*texts: str | None) -> str | None:
    for text in texts:
        if not text:
            continue
        m = _NAME.search(text)
        if m:
            name = re.sub(r"\s+", " ", m.group(0)).strip(" -–,;:")
            if len(name) >= 6:
                return name[:120]
    return None


def school_label(linked: str | None, title: str | None, description: str | None) -> tuple[str | None, bool]:
    """(nome, ricavato_dal_testo)."""
    if linked:
        return linked, False
    found = from_text(title, description)
    return (found, True) if found else (None, False)
