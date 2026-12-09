"""
Cliente standalone para o buscador oficial do DOU (Imprensa Nacional).

Adaptado de https://github.com/gestaogovbr/Ro-dou (src/hooks/dou_hook.py
+ src/utils/search_domains.py), sob licença MIT. O módulo original herda
de `airflow.sdk.bases.hook.BaseHook`; aqui removemos essa dependência e
mantemos apenas `requests` + `BeautifulSoup`, para que a varredura possa
rodar em qualquer scheduled task sem precisar levantar Airflow.

Uso típico:

    from dou_api import DOUClient, Section, SearchDate

    cli = DOUClient()
    hits = cli.search(
        query='"IBS" AND "CBS"',
        sections=[Section.SECAO_1, Section.EDICAO_EXTRA, Section.EDICAO_EXTRA_1A,
                  Section.EDICAO_EXTRA_1B, Section.EDICAO_EXTRA_1D],
        reference_date=datetime.now(),
        search_date=SearchDate.SEMANA,
        is_exact_search=False,  # query já traz aspas onde preciso
    )
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from typing import Iterable, List, Optional

import requests
from bs4 import BeautifulSoup


# --------------------------------------------------------------------------- #
# Domínios (seções, campos, janelas) — cópia enxuta de search_domains.py do Ro-DOU
# --------------------------------------------------------------------------- #

class Section(Enum):
    """Seções do DOU usadas como parâmetro `s` da API pública."""

    SECAO_1 = "do1"
    SECAO_2 = "do2"
    SECAO_3 = "do3"
    EDICAO_EXTRA = "doe"
    EDICAO_EXTRA_1A = "do1_extra_a"
    EDICAO_EXTRA_1B = "do1_extra_b"
    EDICAO_EXTRA_1D = "do1_extra_d"
    EDICAO_EXTRA_2A = "do2_extra_a"
    EDICAO_EXTRA_2B = "do2_extra_b"
    EDICAO_EXTRA_2D = "do2_extra_d"
    EDICAO_EXTRA_3A = "do3_extra_a"
    EDICAO_EXTRA_3B = "do3_extra_b"
    EDICAO_EXTRA_3D = "do3_extra_d"
    EDICAO_SUPLEMENTAR = "do1a"
    TODOS = "todos"


SECTION_LABEL = {
    Section.SECAO_1: "Seção 1",
    Section.SECAO_2: "Seção 2",
    Section.SECAO_3: "Seção 3",
    Section.EDICAO_EXTRA: "Edição Extra",
    Section.EDICAO_EXTRA_1A: "Seção 1 — Extra A",
    Section.EDICAO_EXTRA_1B: "Seção 1 — Extra B",
    Section.EDICAO_EXTRA_1D: "Seção 1 — Extra D",
    Section.EDICAO_EXTRA_2A: "Seção 2 — Extra A",
    Section.EDICAO_EXTRA_2B: "Seção 2 — Extra B",
    Section.EDICAO_EXTRA_2D: "Seção 2 — Extra D",
    Section.EDICAO_EXTRA_3A: "Seção 3 — Extra A",
    Section.EDICAO_EXTRA_3B: "Seção 3 — Extra B",
    Section.EDICAO_EXTRA_3D: "Seção 3 — Extra D",
    Section.EDICAO_SUPLEMENTAR: "Edição Suplementar",
    Section.TODOS: "Todas",
}


class SearchDate(Enum):
    """Janela de busca; a conversão para `publishFrom` usa o `reference_date`."""

    DIA = "dia"
    SEMANA = "semana"
    MES = "mes"
    ANO = "ano"


class Field(Enum):
    """Campo onde o termo é procurado."""

    TUDO = "tudo"
    TITULO = "title_pt_BR"
    CONTEUDO = "ddm__text__21040__texto_pt_BR"


def calculate_from_datetime(publish_to_date: datetime, search_date: SearchDate) -> datetime:
    """Calcula o `publishFrom` a partir de `publishTo` e da janela."""

    if search_date == SearchDate.DIA:
        return publish_to_date
    if search_date == SearchDate.SEMANA:
        return publish_to_date - timedelta(days=6)
    if search_date == SearchDate.MES:
        end_prev_month = publish_to_date.replace(day=1) - timedelta(days=1)
        publish_from_date = end_prev_month.replace(day=publish_to_date.day)
        return publish_from_date - timedelta(days=1)
    if search_date == SearchDate.ANO:
        return publish_to_date - timedelta(days=364)
    raise ValueError(f"search_date desconhecido: {search_date}")


# --------------------------------------------------------------------------- #
# Resultado estruturado
# --------------------------------------------------------------------------- #

@dataclass
class Hit:
    """Uma publicação encontrada no DOU."""

    section: str            # pubName (ex.: "DOU1", "DOU1E")
    title: str              # título da matéria
    href: str               # URL em in.gov.br/web/dou/-/<slug>
    abstract: str           # trecho com destaque
    date: str               # pubDate — "dd/mm/yyyy"
    pub_id: str             # classPK — id interno, usado para paginação
    display_date_sortable: str
    hierarchy_list: list
    hierarchy_str: str
    arttype: str            # tipo do ato (DECRETO, PORTARIA, ...)

    @classmethod
    def from_api(cls, content: dict, web_base_url: str) -> "Hit":
        return cls(
            section=content["pubName"].lower(),
            title=content["title"],
            href=web_base_url + content["urlTitle"],
            abstract=content["content"],
            date=content["pubDate"],
            pub_id=content["classPK"],
            display_date_sortable=content["displayDateSortable"],
            hierarchy_list=content["hierarchyList"],
            hierarchy_str=content["hierarchyStr"],
            arttype=content["artType"],
        )


# --------------------------------------------------------------------------- #
# Cliente
# --------------------------------------------------------------------------- #

class DOUClient:
    """Cliente leve para `https://www.in.gov.br/consulta/-/buscar/dou`.

    A API é a mesma que o buscador público usa. Não precisa de chave; só
    de um User-Agent razoável e paginação a partir do último `id` visto.
    """

    IN_WEB_BASE_URL = "https://www.in.gov.br/web/dou/-/"
    IN_API_BASE_URL = "https://www.in.gov.br/consulta/-/buscar/dou"
    # HTTP headers são latin-1 only — nada de em-dash ou aspas tipográficas.
    USER_AGENT = (
        "legislacao-contabil/watch-reforma "
        "(+https://github.com/linckmarcelo/legislacao-contabil) "
        "baseado em Ro-DOU"
    )

    def __init__(self, timeout: int = 10, user_agent: Optional[str] = None):
        self.timeout = timeout
        self.user_agent = user_agent or self.USER_AGENT

    # --- baixo nível ------------------------------------------------------- #

    def _build_query(self, term: str, field: Field, is_exact_search: bool) -> str:
        """Monta o parâmetro `q`. Para expressões com AND/OR/NOT, passar
        `is_exact_search=False` e colocar as aspas direto no termo."""

        if is_exact_search:
            term = f'"{term}"'
        if field == Field.TUDO:
            return term
        return f"{field.value}-{term}"

    def _request(self, payload: dict, with_retry: bool = True) -> requests.Response:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Cache-Control": "no-cache",
        }
        try:
            resp = requests.get(
                self.IN_API_BASE_URL,
                params=payload,
                headers=headers,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            return resp
        except requests.exceptions.RequestException as exc:
            logging.error("DOU API: %s", exc)
            if with_retry:
                logging.info("Tentando novamente em 30 s…")
                time.sleep(30)
                resp = requests.get(
                    self.IN_API_BASE_URL,
                    params=payload,
                    headers=headers,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                return resp
            raise

    # --- alto nível -------------------------------------------------------- #

    def search(
        self,
        query: str,
        sections: Iterable[Section] = (Section.TODOS,),
        reference_date: Optional[datetime] = None,
        search_date: SearchDate = SearchDate.SEMANA,
        field: Field = Field.TUDO,
        is_exact_search: bool = False,
        with_retry: bool = True,
        max_pages: int = 20,
    ) -> List[Hit]:
        """Executa uma busca e devolve todos os resultados da janela.

        - `query`: expressão de busca; aceita operadores `AND`, `OR`, `NOT`,
          parênteses e aspas. Ex.: `'"IBS" AND ("CBS" OR "Imposto Seletivo")'`.
        - `sections`: seções do DOU a filtrar. `[Section.TODOS]` cobre tudo.
        - `reference_date`: âncora de `publishTo`. Default: agora.
        - `search_date`: janela retroativa. Default: SEMANA (7 dias).
        - `is_exact_search`: se True, embrulha o `query` inteiro em aspas —
          use apenas para termos simples. Com expressões booleanas deixe
          False e coloque aspas onde precisar.
        - `max_pages`: trava de segurança contra loop de paginação.
        """
        if reference_date is None:
            reference_date = datetime.now()

        sections = list(sections)
        publish_from = calculate_from_datetime(reference_date, search_date)

        payload = {
            "q": self._build_query(query, field, is_exact_search),
            "exactDate": "personalizado",
            "publishFrom": publish_from.strftime("%d-%m-%Y"),
            "publishTo": reference_date.strftime("%d-%m-%Y"),
            "sortType": "0",
            "s": [s.value for s in sections],
        }
        logging.info("DOU payload: %s", payload)

        page = self._request(payload, with_retry=with_retry)
        soup = BeautifulSoup(page.content, "html.parser")

        # Quantas páginas?
        last_btn = soup.find("button", id="lastPage")
        if last_btn is not None:
            n_pages = int(last_btn.text.strip())
        elif soup.find("button", id="2btn"):
            n_pages = 2
        else:
            n_pages = 1
        n_pages = min(n_pages, max_pages)

        all_hits: List[Hit] = []
        last_item: Optional[Hit] = None

        for page_num in range(n_pages):
            if page_num > 0 and last_item is not None:
                payload.update(
                    {
                        "id": last_item.pub_id,
                        "displayDate": last_item.display_date_sortable,
                        "newPage": page_num + 1,
                        "currentPage": page_num,
                    }
                )
                page = self._request(payload, with_retry=with_retry)
                soup = BeautifulSoup(page.content, "html.parser")

            script_tag = soup.find(
                "script",
                id="_br_com_seatecnologia_in_buscadou_BuscaDouPortlet_params",
            )
            if script_tag is None:
                # Diagnóstico: salva a página inteira num arquivo e imprime pistas
                # (status, content-type, tamanho, title, primeiros 800 chars).
                # O caminho vai para a env DOU_DEBUG_DIR, default /tmp.
                debug_dir = os.environ.get("DOU_DEBUG_DIR", "/tmp")
                os.makedirs(debug_dir, exist_ok=True)
                stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
                dump_path = os.path.join(debug_dir, f"dou_debug_{stamp}.html")
                try:
                    with open(dump_path, "wb") as f:
                        f.write(page.content)
                except OSError as exc:
                    logging.warning("Falha ao salvar debug HTML em %s: %s",
                                    dump_path, exc)
                    dump_path = "(não salvo)"

                title_tag = soup.find("title")
                title_text = title_tag.text.strip() if title_tag else "(sem <title>)"
                body_bytes = page.content or b""
                snippet = body_bytes[:800].decode("utf-8", errors="replace")

                logging.error("DOU parse-fail — status: %s | content-type: %s | "
                              "bytes: %d | title: %r | debug: %s",
                              page.status_code,
                              page.headers.get("Content-Type", "?"),
                              len(body_bytes),
                              title_text,
                              dump_path)
                logging.error("Primeiros 800 chars da resposta:\n%s", snippet)

                raise RuntimeError(
                    "Buscador do DOU mudou de estrutura: tag de parâmetros "
                    "'_br_com_seatecnologia_in_buscadou_BuscaDouPortlet_params' "
                    f"não encontrada. HTML salvo em {dump_path} para inspeção."
                )

            data = json.loads(script_tag.contents[0])["jsonArray"]
            for content in data:
                hit = Hit.from_api(content, self.IN_WEB_BASE_URL)
                all_hits.append(hit)
                last_item = hit

        return all_hits


__all__ = [
    "DOUClient",
    "Hit",
    "Section",
    "SECTION_LABEL",
    "SearchDate",
    "Field",
    "calculate_from_datetime",
]
