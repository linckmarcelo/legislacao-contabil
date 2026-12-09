"""
Varredura da reforma tributária no DOU oficial, usando `dou_api.DOUClient`.

Projetado para ser chamado pela scheduled task 'Watch reforma tributária —
pendências repo'. Devolve uma lista deduplicada de candidatos recentes do
DOU, cruzada com o `catalogo/legislacao-tributaria.json` para pular o que
já está catalogado.

Uso programático:

    from watch_reforma.scan import scan
    candidatos = scan(days=3)

Uso CLI (local):

    python3 watch-reforma/scan.py --days 3 [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable, List, Optional, Set

# Permite rodar como script: `python3 watch-reforma/scan.py`
sys.path.insert(0, str(Path(__file__).resolve().parent))
from dou_api import DOUClient, Hit, SearchDate, Section  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO_ROOT / "catalogo" / "legislacao-tributaria.json"


# --------------------------------------------------------------------------- #
# Seções que importam para a reforma tributária
# --------------------------------------------------------------------------- #

# Normas federais da reforma saem na Seção 1 e, com frequência, em edições
# extras — vide Ato Conjunto RFB/CGIBS 10/2026 (Ed. Extra do DOU de 07/12/2026)
# e Ato Técnico Conjunto RFB/SUFIS/CGIBS 14/2026 (Ed. Extra B de 04/12/2026).
REFORMA_SECTIONS: tuple[Section, ...] = (
    Section.SECAO_1,
    Section.EDICAO_EXTRA,
    Section.EDICAO_EXTRA_1A,
    Section.EDICAO_EXTRA_1B,
    Section.EDICAO_EXTRA_1D,
    Section.EDICAO_SUPLEMENTAR,
)


# --------------------------------------------------------------------------- #
# Expressões booleanas de busca (uma query = uma chamada ao DOU)
# --------------------------------------------------------------------------- #

# A sintaxe aceita AND/OR/NOT/parênteses/aspas. Um termo com acento é
# matcheado com ou sem acento pelo próprio buscador do in.gov.br, mas
# para termos com várias palavras é obrigatório o uso de aspas.
#
# As queries foram pensadas para cobrir os temas listados no prompt da
# rotina ('IBS, CBS, Imposto Seletivo, reforma tributária, CGIBS, CGSN,
# Simples Nacional, split payment, cClassTrib/CST IBS, documento fiscal
# eletrônico IBS/CBS, LC 214/2025, LC 227/2026, alteração do CTN').
REFORMA_QUERIES: tuple[str, ...] = (
    # Núcleo IBS/CBS/IS e governança da reforma
    '"IBS" OR "CBS" OR "Imposto Seletivo" OR "reforma tributária" OR "CGIBS"',
    # Simples Nacional e microempreendedor
    '"Simples Nacional" OR "CGSN" OR "MEI" OR "nanoempreendedor"',
    # Operacionais / documentos fiscais
    '"split payment" OR "apuração assistida" OR "cClassTrib" OR "CST IBS"',
    # Leis-âncora e CTN
    '"LC 214" OR "LC 227" OR "Lei Complementar nº 214" OR "Lei Complementar nº 227" OR "Lei nº 5.172"',
)


# --------------------------------------------------------------------------- #
# Modelo de candidato e deduplicação
# --------------------------------------------------------------------------- #

@dataclass
class Candidato:
    """Candidato a nova norma, pronto para virar entrada no catálogo."""

    codigo_normalizado: str   # ex.: "LC 237/2026", "Ato Conjunto RFB/CGIBS 10/2026"
    familia: str              # "LC", "LEI", "DECRETO", "MP", "IN", "PORTARIA",
                              # "ATO CONJUNTO", "RES-CGSN", "RES-CGIBS", "NT", "?"
    titulo: str
    data_publicacao: str      # ISO (YYYY-MM-DD)
    secao: str                # pubName (ex.: "dou1", "dou1e")
    url: str
    hit: Hit                  # payload original para debug/pendência


# Normalizadores: a API devolve títulos como "PORTARIA RFB Nº 688, DE 28 DE
# MAIO DE 2026" ou "ATO TÉCNICO CONJUNTO RFB/SUFIS/CGIBS/DIRETORIA-EXECUTIVA
# Nº 14, DE 3 DE DEZEMBRO DE 2026". A função abaixo extrai família + número
# + ano para cruzar com o catálogo.

# Regex-template comum: número (com possíveis '.' ou '-' internos) + ", DE ... DE <ano>".
# Entre o número e o ano aparece algo como ", DE 4 DE DEZEMBRO DE ", que CONTÉM dígitos (o dia),
# então usamos .+? non-greedy em vez de [^\d]+.
_NUM = r"(\d+(?:[.\-]\d+)*)"
_DATA_SUFFIX = r"\s*,?\s*DE\s+.+?\s+DE\s+(\d{4})"

_FAMILIA_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Ato Conjunto puro (RFB/CGIBS) — 2 grupos (número, ano)
    ("ATO CONJUNTO",
     re.compile(r"ATO\s+CONJUNTO\s+(?:RFB|SRFB)[\s/]+CGIBS\s*N[º°]?\s*" + _NUM + _DATA_SUFFIX,
                re.IGNORECASE)),
    # Ato Técnico Conjunto (SUFIS, DIRETORIA-EXECUTIVA e outras combinações)
    ("ATO CONJUNTO",
     re.compile(r"ATO\s+T[ÉE]CNICO\s+CONJUNTO[^\n]*?CGIBS[^\n]*?N[º°]?\s*" + _NUM + _DATA_SUFFIX,
                re.IGNORECASE)),
    # LC e Lei ordinária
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
    """Produz um código canônico, alinhado ao estilo usado no catálogo."""
    if familia == "ATO CONJUNTO":
        # No catálogo: "Ato Conjunto RFB/CGIBS 10/2026" e
        # "Ato Técnico Conjunto RFB/CGIBS 14/2026" — ambos convivem.
        # Aqui devolvemos o rótulo "Ato Conjunto RFB/CGIBS N/AAAA" como
        # chave de dedup; o chamador checa ambos os formatos no catálogo.
        return f"Ato Conjunto RFB/CGIBS {numero}/{ano}"
    if familia == "LC":
        return f"LC {numero}/{ano}"
    if familia == "LEI":
        return f"Lei {numero}/{ano}"
    if familia == "MP":
        return f"MP {numero}/{ano}"
    if familia == "DECRETO":
        return f"Decreto {numero}/{ano}"
    if familia == "RES-CGSN":
        return f"Resolução CGSN {numero}/{ano}"
    if familia == "RES-CGIBS":
        return f"Resolução CGIBS {numero}/{ano}"
    if familia == "IN":
        return f"IN RFB {numero}/{ano}"
    if familia == "PORTARIA":
        return f"Portaria MF {numero}/{ano}"
    return f"{familia} {numero}/{ano}"


def classify(hit: Hit) -> tuple[Optional[str], Optional[str]]:
    """A partir do título, devolve (família, código_normalizado). (None, None)
    se nenhum padrão bateu — nesses casos o candidato ainda é retornado como
    'não normalizado' e vai para revisão manual na issue."""
    title = hit.title or ""
    for familia, regex in _FAMILIA_REGEXES:
        m = regex.search(title)
        if m:
            numero, ano = m.group(1), m.group(2)
            codigo = _normalize_codigo(familia, numero, ano)
            return familia, codigo
    return None, None


def load_catalog_codes() -> Set[str]:
    """Lê o catálogo e devolve um set normalizado de códigos já conhecidos.
    Lida com variações como 'Ato Conjunto RFB/CGIBS 10/2026' e
    'Ato Técnico Conjunto RFB/CGIBS 10/2026' (mesmo número → mesmo slot)."""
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
        # Também grava a forma "ato conjunto" canônica, para absorver variantes
        # "Ato Técnico Conjunto RFB/CGIBS N/AAAA" ↔ "Ato Conjunto RFB/CGIBS N/AAAA"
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

def _parse_pub_date(ddmmaaaa: str) -> Optional[str]:
    """Converte 'dd/mm/yyyy' (ou 'dd-mm-yyyy') para ISO 'yyyy-mm-dd'."""
    for fmt in ("%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(ddmmaaaa, fmt).date().isoformat()
        except (ValueError, TypeError):
            continue
    return None


def scan(
    days: int = 3,
    reference_date: Optional[datetime] = None,
    queries: Iterable[str] = REFORMA_QUERIES,
    sections: Iterable[Section] = REFORMA_SECTIONS,
    known_codes: Optional[Set[str]] = None,
    client: Optional[DOUClient] = None,
) -> List[Candidato]:
    """Varre o DOU nos últimos `days` dias e devolve apenas o que não está
    catalogado ainda. Lista ordenada por data de publicação ascendente."""

    reference_date = reference_date or datetime.now()
    known_codes = known_codes if known_codes is not None else load_catalog_codes()
    client = client or DOUClient()

    # O DOUClient só aceita SearchDate pré-definidos (DIA/SEMANA/MES/ANO).
    # Para `days <= 1` usamos DIA; para 2..7 usamos SEMANA e filtramos depois;
    # para >7 usamos MES. O filtro local garante a janela exata.
    if days <= 1:
        search_date = SearchDate.DIA
    elif days <= 7:
        search_date = SearchDate.SEMANA
    else:
        search_date = SearchDate.MES

    cutoff = (reference_date - timedelta(days=days)).date()

    # Dedup por URL (uma mesma matéria pode cair em várias queries)
    seen_hrefs: Set[str] = set()
    candidatos: List[Candidato] = []

    for query in queries:
        hits = client.search(
            query=query,
            sections=sections,
            reference_date=reference_date,
            search_date=search_date,
            is_exact_search=False,
        )
        for hit in hits:
            if hit.href in seen_hrefs:
                continue
            seen_hrefs.add(hit.href)

            iso_date = _parse_pub_date(hit.date)
            if iso_date is None:
                # Sem data parseável, mantém mas vai para o fim da fila
                iso_date = "9999-12-31"
            # Filtro de janela local (mais rígido que a API)
            if iso_date != "9999-12-31":
                if datetime.fromisoformat(iso_date).date() < cutoff:
                    continue

            familia, codigo = classify(hit)
            # Dedup contra o catálogo
            if codigo and codigo.lower() in known_codes:
                continue

            candidatos.append(
                Candidato(
                    codigo_normalizado=codigo or f"[não normalizado] {hit.title[:80]}",
                    familia=familia or "?",
                    titulo=hit.title,
                    data_publicacao=iso_date,
                    secao=hit.section,
                    url=hit.href,
                    hit=hit,
                )
            )

    candidatos.sort(key=lambda c: (c.data_publicacao, c.codigo_normalizado))
    return candidatos


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def _as_dict(c: Candidato) -> dict:
    d = asdict(c)
    # Hit vira dict também
    d["hit"] = asdict(c.hit)
    return d


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Varre o DOU em busca de normas da reforma tributária.")
    ap.add_argument("--days", type=int, default=3, help="Janela em dias (default: 3).")
    ap.add_argument("--json", action="store_true", help="Imprime JSON em vez do resumo legível.")
    ap.add_argument("--verbose", "-v", action="store_true",
                    help="Logging detalhado (DOU payloads, parse-fail dumps).")
    args = ap.parse_args(argv)

    # Logging básico: INFO para -v, WARNING caso contrário. O ERROR do parse-fail
    # sempre aparece — ele precisa aparecer no log da Action para diagnóstico.
    import logging as _logging
    _logging.basicConfig(
        level=_logging.INFO if args.verbose else _logging.WARNING,
        format="%(levelname)s: %(message)s",
        stream=sys.stderr,
    )

    candidatos = scan(days=args.days)

    if args.json:
        json.dump([_as_dict(c) for c in candidatos], sys.stdout, ensure_ascii=False, indent=2)
        print()
        return 0

    if not candidatos:
        print(f"Nenhum candidato novo nos últimos {args.days} dia(s).")
        return 0

    print(f"{len(candidatos)} candidato(s) nos últimos {args.days} dia(s):\n")
    for c in candidatos:
        print(f"  • [{c.data_publicacao}] {c.codigo_normalizado}")
        print(f"      família: {c.familia}  |  seção: {c.secao}")
        print(f"      título : {c.titulo}")
        print(f"      url    : {c.url}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
