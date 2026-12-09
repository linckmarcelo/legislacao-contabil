# watch-reforma

Varredura automática de normas da reforma tributária publicadas no DOU,
via [Atlas Público](https://atlaspublico.com.br).

## Histórico rápido

- **PR #7 / #8 / #9:** primeira versão baseada no [Ro-DOU](https://github.com/gestaogovbr/Ro-dou)
  (gestaogovbr/MGI, MIT), batendo direto no buscador do in.gov.br. Funcionou
  no classificador, mas o diagnóstico mostrou que o **in.gov.br virou SPA
  React** — os resultados não vêm mais no HTML inicial, e o parser Liferay
  do Ro-DOU ficou obsoleto. Ver `dou_debug_*.html` nos artifacts da Action.
- **Este PR:** pivota para o Atlas Público, que indexa o DOU por edição em
  HTML estável e foi a fonte que destravou a rotina de 09/12/2026.

## O que faz

Para cada dia da janela (default 3), baixa a listagem de atos normativos
daquela edição no Atlas Público (`/atos?data=YYYY-MM-DD&tipo=normas`),
filtra os títulos por uma lista de palavras-chave (IBS, CBS, Imposto
Seletivo, reforma tributária, CGIBS, CGSN, Simples Nacional, MEI,
nanoempreendedor, split payment, cClassTrib, LC 214, LC 227, CTN; atos
conjuntos RFB/CGIBS), classifica por família (LC, LEI, MP, Decreto,
Portaria MF, IN RFB, Ato Conjunto, Res CGSN, Res CGIBS) e deduplica
contra `catalogo/legislacao-tributaria.json`.

## Por que não roda dentro da scheduled task do Claude

O proxy do ambiente onde rodam as scheduled tasks do Claude tem
allowlist restrita. Testei em 09/12/2026: tanto `in.gov.br` quanto
`atlaspublico.com.br` retornam `403 Forbidden (agent proxy: no rule or
network setting allows this host)` para requests feitos com `requests`.
Por isso a varredura mora numa **GitHub Action**, que roda em runner
público sem essa restrição; a scheduled task do Claude continua sendo
o **curador** — lê a issue aberta pela Action, baixa o PDF oficial e
dispara `converter.py`.

## Arquitetura

```
┌──────────────────────┐    cron 12h UTC    ┌──────────────────────┐
│ GitHub Actions       │ ─────────────────▶ │ scan.py              │
│ watch-reforma.yml    │                    │  AtlasPublicoClient  │
└─────────┬────────────┘                    │  keyword filter      │
          │                                 │  classify + dedup    │
          │                                 └──────────┬───────────┘
          │ se count > 0                               │ JSON stdout
          ▼                                            ▼
   ┌───────────────────────┐    gh issue     ┌────────────────────────┐
   │ open_issue.py         │ ──────────────▶ │ Issue "Reforma         │
   │  monta body/checklist │                 │ tributária — AAAA-MM-DD│
   └───────────────────────┘                 │ : N candidatos"        │
                                             └─────────┬──────────────┘
                   Claude scheduled task (curador) ◀───┘
                      - lê a issue
                      - baixa PDF do DOU
                      - cataloga + roda converter
                      - fecha checklist
```

## Uso local

Requer rede aberta para `atlaspublico.com.br`:

```bash
pip install requests beautifulsoup4

# resumo legível
python3 watch-reforma/scan.py --days 3 --verbose

# JSON (o que a Action usa)
python3 watch-reforma/scan.py --days 3 --json
```

## Arquivos

| arquivo | função |
|---|---|
| `atlas_api.py` | cliente standalone do Atlas Público (`requests` + `BeautifulSoup`) |
| `scan.py` | keywords + classificador regex + deduplicador + CLI |
| `open_issue.py` | abre/atualiza (idempotente por título) a issue do dia via `gh` |
| `../.github/workflows/watch-reforma.yml` | dispara a varredura em cron e sobe debug HTML em caso de falha |

## Como mudar os termos monitorados

Edite `REFORMA_KEYWORDS` em `scan.py`. Cada string é um substring
case-insensitive e sem acento procurado no título do ato na listagem do
Atlas. Exemplo:

```python
REFORMA_KEYWORDS = (
    "IBS", "CBS", "Imposto Seletivo", "reforma tributária",
    "CGIBS", "CGSN", "Simples Nacional", "MEI",
    # ... adicione o que quiser monitorar
)
```

## Como adicionar uma família de norma nova

1. Em `scan.py`, acrescente um par `(familia, regex)` em
   `_FAMILIA_REGEXES`. O regex deve capturar `(número)` e `(ano)` nessa
   ordem — o template `_NUM + _DATA_SUFFIX` cobre o padrão
   "Nº X, DE Y DE MÊS DE AAAA".
2. Se o nome canônico no catálogo for diferente, acrescente o caso em
   `_normalize_codigo()`.

## Testes

Validação offline (sem rede), que confirma filtro por keyword, classificador
e dedup contra o catálogo:

```bash
python3 - <<'PY'
import sys; sys.path.insert(0, "watch-reforma")
from atlas_api import Hit
from scan import matches_reforma, classify, load_catalog_codes

# Keyword
assert matches_reforma("Resolução CGIBS nº 23, de 2 de dezembro de 2026")
assert matches_reforma("LEI COMPLEMENTAR Nº 227, DE 13 DE JANEIRO DE 2026")
assert not matches_reforma("Resolução BCB nº 612, de 3 de dezembro de 2026")

# Classify
hit = Hit(title="Ato Conjunto RFB/CGIBS nº 10, de 4 de dezembro de 2026",
          href="", date="")
_, cod = classify(hit)
assert cod == "Ato Conjunto RFB/CGIBS 10/2026", cod

# Dedup
known = load_catalog_codes()
assert "ato conjunto rfb/cgibs 10/2026" in known
print(f"OK ({len(known)} códigos canonicalizados)")
PY
```

## Diagnóstico de falhas

Quando o scanner não consegue parsear a resposta do Atlas (listagem vazia,
layout imprevisto, bloqueio), ele dumpa o HTML em `$DOU_DEBUG_DIR/`
(default `/tmp`). A Action sobe esse diretório como artifact
`dou-debug-<run_id>` por 7 dias. Para inspecionar localmente:

```bash
DOU_DEBUG_DIR=/tmp/dou-debug python3 watch-reforma/scan.py --verbose --days 3
```

Se precisar voltar ao in.gov.br (improvável — quebrado em 09/12/2026),
`dou_api.py` foi apagado neste PR mas continua no git history (SHA
`0566c60`, PR #9).
