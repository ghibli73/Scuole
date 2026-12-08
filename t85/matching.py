"""Riconoscimento deterministico per parole chiave (config/search/keywords.yaml)."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from t85.connectors.common import load_yaml
from t85.normalize import norm_text


@dataclass(frozen=True)
class KeywordMatch:
    categories: tuple[str, ...]
    notice_signal: str | None
    excluded_by: str | None
    terms: tuple[str, ...]

    @property
    def relevant(self) -> bool:
        return bool(self.categories) and self.excluded_by is None


@lru_cache
def _compiled():
    kw = load_yaml("search/keywords.yaml")
    cats = {c: [norm_text(t) for t in terms] for c, terms in kw["categories"].items()}
    signals = {s: [norm_text(t) for t in terms] for s, terms in kw["notice_signals"].items()}
    excl = [norm_text(t) for t in kw["exclusions"]]
    return cats, signals, excl


def _contains(text: str, term: str) -> bool:
    return f" {term} " in f" {text} "


def match(text: str | None) -> KeywordMatch:
    t = norm_text(text)
    cats, signals, excl = _compiled()
    found_cats, terms = [], []
    for cat, words in cats.items():
        hit = next((w for w in words if _contains(t, w)), None)
        if hit:
            found_cats.append(cat)
            terms.append(hit)
    signal = next((s for s, words in signals.items() if any(_contains(t, w) for w in words)), None)
    excluded = next((w for w in excl if _contains(t, w)), None)
    return KeywordMatch(tuple(found_cats), signal, excluded, tuple(terms))


SIGNAL_TO_NOTICE = {
    "indagine_mercato": "indagine_mercato",
    "esito": "esito",
    "annullamento": "altro",
    "rettifica": "rettifica",
}
