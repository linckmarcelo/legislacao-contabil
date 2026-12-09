# watch-reforma

Varredura automática do DOU para normas da reforma tributária.

## O que faz

Bate direto no buscador oficial da Imprensa Nacional
(`https://www.in.gov.br/consulta/-/buscar/dou`) com 4 queries booleanas
cobrindo os temas de interesse da rotina (IBS/CBS/IS, Simples/CGSN,
CGIBS, split payment, cClassTrib, LC 214, LC 227, CTN). Para cada hit:

1. **Classifica** o título (regex por família: LC, LEI, MP, Decreto,
   Portaria MF, IN RFB, Ato Conjunto RFB/CGIBS, Resolução CGSN, Resolução
   CGIBS).
2. **Deduplica** contra `catalogo/legislacao-tributaria.json` (inclusive
   reconhecendo "Ato Técnico Conjunto" como variante do "Ato Conjunto").
3. **Devolve** só o que é novo, dentro da janela de dias passada.

## Por que não roda dentro da scheduled task do Claude

O proxy do ambiente em que rodam as scheduled tasks do Claude tem
allowlist restrita; `www.in.gov.br` não está nela, e tentar bater
devolve `403 Forbidden` do proxy. Por isso a varredura mora numa **GitHub
Action** (`.github/workflows/watch-reforma.yml`), que roda em runner
público sem essa restrição, e a scheduled task do Claude continua
rodando — só que agora como **curadora**: lê a issue aberta pela Action,
baixa o PDF oficial e dispara `converter.py`.

## Arquitetura

```
┌──────────────────────┐    cron 12h UTC   ┌───────────────────────┐
│ GitHub Actions       │ ────────────────▶ │ scan.py (CLI)         │
│ watch-reforma.yml    │                   │   DOUClient           │
└─────────┬────────────┘                   │   classify+dedup      │
          │                                └───────┬───────────────┘
          │ se count > 0                           │ JSON stdout
          ▼                                        ▼
   ┌───────────────────────┐    gh issue    ┌────────────────────┐
   │ open_issue.py         │ ─────────────▶ │ Issue "Reforma     │
   │  monta body + checklist│               │ tributária — AAAA- │
   │                       │                │ MM-DD: N candidatos"│
   └───────────────────────┘                └────────┬───────────┘
                                                     │
                   Claude scheduled task (curador) ◀─┘
                      - lê a issue
                      - baixa PDF do DOU
                      - cataloga + roda converter
                      - fecha checklist
```

## Uso local

```bash
pip install requests beautifulsoup4

# resumo legível
python3 watch-reforma/scan.py --days 3

# JSON (o que a Action usa)
python3 watch-reforma/scan.py --days 3 --json
```

## Arquivos

| arquivo | função |
|---|---|
| `dou_api.py` | cliente standalone do buscador do DOU (adaptado de [Ro-DOU](https://github.com/gestaogovbr/Ro-dou), MIT) |
| `scan.py` | queries, classificador, deduplicador, CLI |
| `open_issue.py` | abre/atualiza a issue do dia via `gh` |
| `../.github/workflows/watch-reforma.yml` | dispara tudo em cron |

## Como mudar os termos monitorados

Edite `REFORMA_QUERIES` em `scan.py`. A sintaxe aceita `AND`/`OR`/`NOT`,
parênteses e aspas duplas para expressões multipalavra. Exemplo:

```python
REFORMA_QUERIES = (
    '"IBS" OR "CBS" OR "Imposto Seletivo" OR "reforma tributária" OR "CGIBS"',
    # ... adicione mais queries se quiser; cada uma vira 1 chamada ao DOU
)
```

As seções do DOU filtradas estão em `REFORMA_SECTIONS` (hoje: Seção 1 +
todas as edições extras e suplementar).

## Como adicionar uma família de norma nova

1. Em `scan.py`, acrescente um par `(familia, regex)` em
   `_FAMILIA_REGEXES`. O regex deve capturar `(número)` e `(ano)` nessa
   ordem — o template `_NUM + _DATA_SUFFIX` já cobre o padrão oficial
   "Nº X, DE Y DE MÊS DE AAAA".
2. Se o nome canônico no catálogo for diferente, acrescente o caso em
   `_normalize_codigo()`.
3. Rode o bloco de testes offline (no fim deste README) para conferir.

## Testes

Validação offline (sem rede), que confirma classificador e dedup contra
casos reais:

```bash
python3 - <<'PY'
import sys; sys.path.insert(0, "watch-reforma")
from dou_api import Hit
from scan import classify, load_catalog_codes

casos = [
    ("ATO CONJUNTO RFB/CGIBS Nº 10, DE 4 DE DEZEMBRO DE 2026",
     "Ato Conjunto RFB/CGIBS 10/2026"),
    ("LEI COMPLEMENTAR Nº 239, DE 24 DE NOVEMBRO DE 2026", "LC 239/2026"),
    ("RESOLUÇÃO CGIBS Nº 23, DE 2 DE DEZEMBRO DE 2026", "Resolução CGIBS 23/2026"),
]
for titulo, esperado in casos:
    hit = Hit("", titulo, "", "", "", "", "", [], "", "")
    _, cod = classify(hit)
    assert cod == esperado, (cod, esperado)
    print(f"OK {cod}")

known = load_catalog_codes()
assert "ato conjunto rfb/cgibs 10/2026" in known
print(f"OK dedup ({len(known)} códigos)")
PY
```

## Licença

Este diretório contém código adaptado do projeto [Ro-DOU](https://github.com/gestaogovbr/Ro-dou)
da Secretaria de Gestão e Inovação do Ministério da Gestão e da Inovação
em Serviços Públicos (MGI), distribuído sob **MIT License**. A nota de
copyright original é preservada em `dou_api.py`.
