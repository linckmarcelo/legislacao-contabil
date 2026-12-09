"""
Cliente standalone para o Atlas Público (https://atlaspublico.com.br).

Pivô feito em 09/12/2026: o buscador oficial do DOU (in.gov.br) virou SPA
React e o scraping baseado no Ro-DOU (Liferay portlet SSR) ficou obsoleto
— ver PR #9 e o dump em dou_debug_*.html. O Atlas Público indexa o mesmo
DOU por edição em HTML estável, e já foi a fonte que destravou a rotina
de 09/12 (onde identificamos manualmente o Ato Conjunto RFB/CGIBS 10/2026).

Diferenças em relação à versão anterior:

- O Atlas não tem endpoint de busca por termo; baixamos a edição inteira
  por data e filtramos no cliente por palavras-chave.
- O Atlas filtra "tipo=normas" (atos normativos), que já exclui o grosso
  do ruído (atos de pessoal, licitações, fomento).
- Não há granularidade de seção do DOU (seção 1, extra 1A etc.); o Atlas
  normaliza tudo no mesmo caderno.

Uso típico:

    from atlas_api import AtlasPublicoClient
    from datetime import date, timedelta

    cli = AtlasPublicoClient()
    for d in (date.today() - timedelta(days=i) for i in range(3)):
        hits = cli.list_normas(d)
        # ... filtra por keyword, classifica, deduplica
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import List, Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup


@dataclass
class Hit:
    """Um ato encontrado na listagem do Atlas Público.

    Campos mantidos propositalmente iguais ao Hit antigo (dou_api) onde
    o Atlas fornece o dado; o que não vem na listagem fica em branco e o
    curador (scheduled task do Claude) preenche depois ao abrir o PDF.
    """

    title: str                      # ex.: "Portaria SAES/MS nº 5.480, de 3 de dezembro de 2026"
    href: str                       # URL absoluta no Atlas Público
    date: str                       # "dd/mm/yyyy" (a data da edição varrida)
    section: str = "atlas"          # placeholder — Atlas não dá seção granular
    abstract: str = ""              # Atlas não traz ementa na listagem
    pub_id: str = ""                # extraído do final do slug quando possível
    display_date_sortable: str = ""
    hierarchy_list: list = field(default_factory=list)
    hierarchy_str: str = ""
    arttype: str = ""


class AtlasPublicoClient:
    """Cliente leve de scraping para o Atlas Público.

    O Atlas é uma SPA mais um backend de renderização por data. Para a
    nossa varredura usamos `/atos?data=YYYY-MM-DD&tipo=normas`, que lista
    os atos normativos da edição; cada ato aparece como `<a>` apontando
    para `/regulacao/dou/<slug>-<id>`.
    """

    BASE_URL = "https://atlaspublico.com.br"
    USER_AGENT = (
        "legislacao-contabil/watch-reforma "
        "(+https://github.com/linckmarcelo/legislacao-contabil)"
    )

    def __init__(self, timeout: int = 15, user_agent: Optional[str] = None):
        self.timeout = timeout
        self.user_agent = user_agent or self.USER_AGENT

    def _get(self, path: str, params: Optional[dict] = None) -> requests.Response:
        url = urljoin(self.BASE_URL, path)
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        }
        resp = requests.get(url, params=params, headers=headers,
                            timeout=self.timeout)
        resp.raise_for_status()
        return resp

    def list_normas(self, dia: date, with_retry: bool = True) -> List[Hit]:
        """Lista os atos normativos publicados no DOU em `dia`.

        Retorna uma lista de Hit cujos links apontam para a página do ato
        no Atlas Público (de onde depois dá para ir ao PDF oficial do DOU).

        Dedup no nível do href é feito aqui, já que o Atlas pode repetir
        o mesmo ato em caderno/cartaz distintos.
        """
        try:
            resp = self._get("/atos", params={"data": dia.isoformat(), "tipo": "normas"})
        except requests.exceptions.RequestException as exc:
            if with_retry:
                logging.warning("Atlas %s: %s — tentando novamente em 20s",
                                dia.isoformat(), exc)
                time.sleep(20)
                resp = self._get("/atos", params={"data": dia.isoformat(), "tipo": "normas"})
            else:
                raise

        hits = self._parse_listing(resp, dia)
        logging.info("Atlas %s/normas: %d hit(s)", dia.isoformat(), len(hits))
        return hits

    def _parse_listing(self, resp: requests.Response, dia: date) -> List[Hit]:
        """Extrai os `<a>` que apontam para páginas de ato do DOU.

        Em caso de layout imprevisto, dumpa o HTML em DOU_DEBUG_DIR para
        inspeção — mesma convenção do cliente antigo.
        """
        soup = BeautifulSoup(resp.content, "html.parser")
        seen_hrefs = set()
        hits: List[Hit] = []

        for a in soup.find_all("a", href=True):
            href = a["href"]
            if not href.startswith("/regulacao/dou/"):
                continue
            title = a.get_text(strip=True)
            if not title or len(title) < 10:
                continue
            full_href = urljoin(self.BASE_URL, href)
            if full_href in seen_hrefs:
                continue
            seen_hrefs.add(full_href)

            # O id numérico interno do Atlas vem no fim do slug: ...-974130
            pub_id = ""
            tail = href.rstrip("/").split("-")[-1]
            if tail.isdigit():
                pub_id = tail

            hits.append(Hit(
                title=title,
                href=full_href,
                date=dia.strftime("%d/%m/%Y"),
                pub_id=pub_id,
            ))

        if not hits:
            # Layout imprevisto — pode ser bloqueio, edição vazia, ou mudança
            # de template. Dumpa para inspeção.
            self._dump_debug(resp, dia, reason="sem-links-regulacao-dou")

        return hits

    def _dump_debug(self, resp: requests.Response, dia: date, reason: str) -> None:
        debug_dir = os.environ.get("DOU_DEBUG_DIR", "/tmp")
        try:
            os.makedirs(debug_dir, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = os.path.join(debug_dir,
                                f"atlas_debug_{dia.isoformat()}_{reason}_{stamp}.html")
            with open(path, "wb") as f:
                f.write(resp.content)
            logging.warning("Atlas: %s em %s | status=%s bytes=%d | dump=%s",
                            reason, dia.isoformat(), resp.status_code,
                            len(resp.content), path)
        except OSError as exc:
            logging.error("Atlas: falhou ao dumpar debug HTML: %s", exc)


__all__ = ["AtlasPublicoClient", "Hit"]
