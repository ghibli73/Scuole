"""Mappa schematica delle province pilota (SVG, nessun servizio esterno: i dati restano sul PC)."""
from __future__ import annotations

import html
from math import sqrt

# capoluoghi di provincia: (regione, nome, latitudine, longitudine)
PROVINCES = {
    "UD": ("FVG", "Udine", 46.06, 13.24), "PN": ("FVG", "Pordenone", 45.96, 12.66),
    "GO": ("FVG", "Gorizia", 45.94, 13.62), "TS": ("FVG", "Trieste", 45.65, 13.78),
    "BL": ("VEN", "Belluno", 46.14, 12.22), "TV": ("VEN", "Treviso", 45.67, 12.24),
    "VE": ("VEN", "Venezia", 45.44, 12.33), "PD": ("VEN", "Padova", 45.41, 11.88),
    "VI": ("VEN", "Vicenza", 45.55, 11.55), "VR": ("VEN", "Verona", 45.44, 10.99),
    "RO": ("VEN", "Rovigo", 45.07, 11.79),
    "SO": ("LOM", "Sondrio", 46.17, 9.87), "CO": ("LOM", "Como", 45.81, 9.09),
    "LC": ("LOM", "Lecco", 45.86, 9.40), "VA": ("LOM", "Varese", 45.82, 8.83),
    "BG": ("LOM", "Bergamo", 45.70, 9.67), "BS": ("LOM", "Brescia", 45.54, 10.21),
    "MB": ("LOM", "Monza e Brianza", 45.58, 9.27), "MI": ("LOM", "Milano", 45.46, 9.19),
    "LO": ("LOM", "Lodi", 45.31, 9.50), "PV": ("LOM", "Pavia", 45.19, 9.16),
    "CR": ("LOM", "Cremona", 45.13, 10.02), "MN": ("LOM", "Mantova", 45.16, 10.79),
}
REGION_COLOR = {"FVG": "#0b5cad", "VEN": "#1f7a3a", "LOM": "#a86a00"}
W, H = 900, 420
LON0, LON1, LAT0, LAT1 = 8.5, 14.1, 44.85, 46.45


def _xy(lat: float, lon: float) -> tuple[float, float]:
    x = 30 + (lon - LON0) / (LON1 - LON0) * (W - 60)
    y = 20 + (LAT1 - lat) / (LAT1 - LAT0) * (H - 60)
    return round(x, 1), round(y, 1)


def svg(counts: dict[str, int], best: dict[str, int], link) -> str:
    """counts: gare per provincia; best: punteggio migliore; link(sigla) -> URL dell'elenco filtrato."""
    e = html.escape
    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="Gare per provincia" '
           f'style="width:100%;height:auto;background:#f9fafb;border-radius:8px">']
    hq = _xy(46.06, 13.24)
    for prov, (reg, name, lat, lon) in PROVINCES.items():
        x, y = _xy(lat, lon)
        n = counts.get(prov, 0)
        r = 7 + 6 * sqrt(n) if n else 5
        fill = REGION_COLOR[reg] if n else "#c4c8cf"
        title = f"{name}: {n} gare" + (f", migliore {best[prov]}/100" if prov in best else "")
        out.append(f'<a href="{e(link(prov))}"><title>{e(title)}</title>'
                   f'<circle cx="{x}" cy="{y}" r="{r:.1f}" fill="{fill}" fill-opacity="0.8" stroke="#fff" stroke-width="2"/>'
                   + (f'<text x="{x}" y="{y + 4}" text-anchor="middle" font-size="12" font-weight="700" fill="#fff">{n}</text>'
                      if n else "")
                   + f'<text x="{x}" y="{y + r + 13:.1f}" text-anchor="middle" font-size="12" fill="#1d2330">{e(name)}</text></a>')
    out.append(f'<text x="{hq[0] + 14}" y="{hq[1] - 14}" font-size="11" fill="#5d6675">★ sede T85</text>')
    for reg, label, (lat, lon) in (("LOM", "LOMBARDIA", (46.4, 9.6)), ("VEN", "VENETO", (46.4, 11.6)),
                                   ("FVG", "FRIULI VENEZIA GIULIA", (46.4, 13.1))):
        x, y = _xy(lat, lon)
        out.append(f'<text x="{x}" y="{y}" text-anchor="middle" font-size="13" letter-spacing="2" fill="{REGION_COLOR[reg]}" '
                   f'font-weight="600">{label}</text>')
    out.append("</svg>")
    return "".join(out)
