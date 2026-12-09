"""
Varredura da reforma tributária no DOU via Atlas Público.

Projetado para ser chamado pela GitHub Action (ou localmente, se o
atlaspublico.com.br estiver acessível). Devolve uma lista deduplicada de
candidatos recentes, cruzada com o `catalogo/legislacao-tributaria.json`
para pular o que já está catalogado.

Diferente da primeira iteração (que ia direto no buscador do in.gov.br
via Ro-DOU), aqui baixamos a edição inteira por data e filtramos no
cliente por palavras-chave. Motivo: o Atlas Público não tem endpoint de
busca por termo, mas tem HTML estável — o in.gov.br virou SPA React e
não serve mais resultados no HTML inicial. Ver PR #9 / dou_debug_*.html.

Uso programático:

    from watch_reforma.scan import scan
    candidatos = scan(days=3)

Uso CLI:

    python3 watch-reforma/scan.py --days 3 [--json] [--verbose]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, List, Optional, Set

# Permite rodar como script: `python3 watch-reforma/scan.py`
sys.path.insert(0, str(Path(__file__).resolve().parent))
from atlas_api import AtlasPublicoClient, Hit  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO_ROOT / "catalogo" / "legislacao-tributaria.json"


# --------------------------------------------------------------------------- #
# Palavras-chave de interesse (reforma tributária)
# --------------------------------------------------------------------------- #

# Como o Atlas Público não permite busca por termo, baixamos a edição inteira
# (tipo=normas) e filtramos aqui. Match é case-insensitive e tira acento com
# NFKD, para "reforma tributária" bater com "REFORMA TRIBUTARIA" etc.
#
# Grupos espelham o escopo do prompt da rotina 'Watch reforma tributária'.
REFORMA_KEYWORDS: tuple[str, ...] = (
    # Núcleo IBS/CBS/IS e governança
    "IBS", "CBS", "Imposto Seletivo", "reforma tributária",
    "CGIBS", "Comitê Gestor do IBS", "CGSN",
    # Simples Nacional, MEI, nanoempreendedor
    "Simples Nacional", "Estatuto da ME e EPP", "MEI",
    "nanoempreendedor", "microempreendedor individual",
    # Operacionais / documentos fiscais
    "split payment", "apuração assistida", "cClassTrib", "CST IBS",
    # Leis-âncora e CTN
    "LC 214", "LC 227",
    "Lei Complementar nº 214", "Lei Complementar nº 227",
    "Lei nº 5.172",
    # Famílias de ato que, pelo tipo, sempre são reforma tributária
    "Ato Conjunto RFB/CGIBS", "Ato Técnico Conjunto RFB",
    "Resolução CGIBS", "Resolução CGSN",
)


def _norm(text: str) -> str:
    """Normaliza para comparação: minúsculas + sem acento."""
    s = unicodedata.normalize("NFKD", text)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return s.lower()


_KW_NORM = tuple(_norm(k) for k in REFORMA_KEYWORDS)


def matches_reforma(title: str) -> bool:
    """True se o título contém pelo menos uma keyword da reforma."""
    normalized = _norm(title)
    return any(kw in normalized for kw in _KW_NORM)


# --------------------------------------------------------------------------- #
# Classificação (família + código normalizado) — inalterado desde PR #7
# --------------------------------------------------------------------------- #

@dataclass
class Candidato:
    codigo_normalizado: str
    familia: str
    titulo: str
    data_publicacao: str   # ISO (YYYY-MM-DD)
    secao: str
    url: str
    hit: Hit


_NUM = r"(\d+(?:[.\-]\d+)*)"
_DATA_SUFFIX = r"\s*,?\s*DE\s+.+?\s+DE\s+(\d{4})"

_FAMILIA_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ATO CONJUNTO",
     re.compile(r"ATO\s+CONJUNTO\s+(?:RFB|SRFB)[\s/]+CGIBS\s*N[º°]?\s*" + _NUM + _DATA_SUFFIX,
                re.IGNORECASE)),
    ("ATO CONJUNTO",
     re.compile(r"ATO\s+T[ÉE]CNICO\s+CONJUNTO[^\n]*?CGIBS[^\n]*?N[º°]?\s*" + _NUM + _DATA_SUFFIX,
                re.IGNORECASE)),
    ("LC",
     re.compile(r"LEI\s+COMPLEMENTAR\s+N[º°]?\s*" + _NUM + _DATA_SUFFIX, re.IGNORECASE)),
    ("LEI",
     re.compile(r"\bLEI\s+N[º°]?\s*" + _NUM + _DATA_SUFFIX, re.IGNORECASE)),
    ("MP",
     re.compile(r"MEDIDA\s+PROVIS[ÓO]RIA\s+N[º°]?\s*" + _NUM + _DATA_SUFFIX, re.IGNORECASE)),
    ("DECRETO",
     re.compile(r"\bDECRETO\s+N[º°]?\s*" + _NUM + _DATA_SUFFIX, re.IGNORECASE)),
    ("RES-CGSN",
     re.compile(r"RESOLU[ÇC][ÃA]O\s+CGSN\s+N[º°]?\s*" + _NUM + _DATA_SUFFIX, re.IGNORECASE)),
    ("RES-CGIBS",
     re.compile(r"RESOLU[ÇC][ÃA]O\s+CGIBS\s+N[º°]?\s*" + _NUM + _DATA_SUFFIX, re.IGNORECASE)),
    ("IN",
     re.compile(r"INSTRU[ÇC][ÃA]O\s+NORMATIVA\s+RFB\s+N[º°]?\s*" + _NUM + _DATA_SUFFIX,
                re.IGNORECASE)),
    ("PORTARIA",
     re.compile(r"PORTARIA\s+(?:CONJUNTA\s+)?(?:MF|MGI/MF|MF/CGIBS)[^\n]*?N[º°]?\s*" + _NUM + _DATA_SUFFIX,
                re.IGNORECASE)),
)


def _normalize_codigo(familia: str, numero: str, ano: str) -> str:
    if familia == "ATO CONJUNTO":
        return f"Ato Conjunto RFB/CGIBS {numero}/{ano}"
    if familia == "LC":        return f"LC {numero}/{ano}"
    if familia == "LEI":       return f"Lei {numero}/{ano}"
    if familia == "MP":        return f"MP {numero}/{ano}"
    if familia == "DECRETO":   return f"Decreto {numero}/{ano}"
    if familia == "RES-CGSN":  return f"Resolução CGSN {numero}/{ano}"
    if familia == "RES-CGIBS": return f"Resolução CGIBS {numero}/{ano}"
    if familia == "IN":        return f"IN RFB {numero}/{ano}"
    if familia == "PORTARIA":  return f"Portaria MF {numero}/{ano}"
    return f"{familia} {numero}/{ano}"


def classify(hit: Hit) -> tuple[Optional[str], Optional[str]]:
    """A partir do título, devolve (família, código). (None, None) se nada bateu."""
    title = hit.title or ""
    for familia, regex in _FAMILIA_REGEXES:
        m = regex.search(title)
        if m:
            numero, ano = m.group(1), m.group(2)
            return familia, _normalize_codigo(familia, numero, ano)
    return None, None


def load_catalog_codes() -> Set[str]:
    """Lê o catálogo e devolve um set normalizado de códigos já conhecidos.
    Trata 'Ato Técnico Conjunto RFB/CGIBS N/AAAA' como o mesmo slot de
    'Ato Conjunto RFB/CGIBS N/AAAA'."""
    if not CATALOG_PATH.exists():
        return set()
    with CATALOG_PATH.open(encoding="utf-8") as f:
        data = json.load(f)
    codes: Set[str] = set()
    for p in data.get("pecas", []):
        cod = (p.get("codigo") or "").strip()
        if not cod:
            continue
        codes.add(cod.lower())
        m = re.search(
            r"ato\s+(?:t[ée]cnico\s+)?conjunto\s+rfb/cgibs\s+(\d+)/(\d{4})",
            cod.lower(),
        )
        if m:
            codes.add(f"ato conjunto rfb/cgibs {m.group(1)}/{m.group(2)}")
    return codes


# --------------------------------------------------------------------------- #
# Varredura
# --------------------------------------------------------------------------- #

def scan(
    days: int = 3,
    reference_date: Optional[date] = None,
    known_codes: Optional[Set[str]] = None,
    client: Optional[AtlasPublicoClient] = None,
) -> List[Candidato]:
    """Varre o Atlas Público nos últimos `days` dias (incluindo hoje) e devolve
    só os candidatos não catalogados cujo título bate com REFORMA_KEYWORDS.
    Lista ordenada por data ascendente."""

    reference_date = reference_date or date.today()
    known_codes = known_codes if known_codes is not None else load_catalog_codes()
    client = client or AtlasPublicoClient()

    seen_hrefs: Set[str] = set()
    candidatos: List[Candidato] = []

    for i in range(days):
        dia = reference_date - timedelta(days=i)
        hits = client.list_normas(dia)
        for hit in hits:
            if hit.href in seen_hrefs:
                continue
            seen_hrefs.add(hit.href)

            if not matches_reforma(hit.title):
                continue

            familia, codigo = classify(hit)
            if codigo and codigo.lower() in known_codes:
                continue

            candidatos.append(Candidato(
                codigo_normalizado=codigo or f"[não normalizado] {hit.title[:80]}",
                familia=familia or "?",
                titulo=hit.title,
                data_publicacao=dia.isoformat(),
                secao=hit.section,
                url=hit.href,
                hit=hit,
            ))

    candidatos.sort(key=lambda c: (c.data_publicacao, c.codigo_normalizado))
    return candidatos


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _as_dict(c: Candidato) -> dict:
    d = asdict(c)
    d["hit"] = asdict(c.hit)
    return d


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Varre o Atlas Público em busca de normas da reforma tributária.",
    )
    ap.add_argument("--days", type=int, default=3,
                    help="Janela em dias, incluindo hoje (default: 3).")
    ap.add_argument("--json", action="store_true",
                    help="Imprime JSON em vez do resumo legível.")
    ap.add_argument("--verbose", "-v", action="store_true",
                    help="Logging detalhado (hits por dia, dumps de parse-fail).")
    args = ap.parse_args(argv)

    import logging as _logging
    _logging.basicConfig(
        level=_logging.INFO if args.verbose else _logging.WARNING,
        format="%(levelname)s: %(message)s",
        stream=sys.stderr,
    )

    candidatos = scan(days=args.days)

    if args.json:
        json.dump([_as_dict(c) for c in candidatos], sys.stdout,
                  ensure_ascii=False, indent=2)
        print()
        return 0

    if not candidatos:
        print(f"Nenhum candidato novo nos últimos {args.days} dia(s).")
        return 0

    print(f"{len(candidatos)} candidato(s) nos últimos {args.days} dia(s):\n")
    for c in candidatos:
        print(f"  • [{c.data_publicacao}] {c.codigo_normalizado}")
        print(f"      família: {c.familia}  |  título: {c.titulo}")
        print(f"      url    : {c.url}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
