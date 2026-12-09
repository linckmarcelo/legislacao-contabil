"""
Abre (ou reutiliza) a issue do dia com a lista de candidatos achados pela
varredura. Usa apenas o `gh` CLI (já autenticado via GITHUB_TOKEN).

Uso: python3 watch-reforma/open_issue.py /tmp/candidatos.json
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date
from pathlib import Path


def _gh(*args: str, input_text: str | None = None) -> str:
    """Chama o gh CLI e devolve stdout; levanta se exit != 0."""
    cp = subprocess.run(
        ["gh", *args],
        check=True,
        input=input_text,
        text=True,
        capture_output=True,
    )
    return cp.stdout


def _format_body(candidatos: list[dict], today: str) -> str:
    linhas: list[str] = []
    linhas.append("Varredura automática via GitHub Actions "
                  f"(`.github/workflows/watch-reforma.yml`) em {today}.")
    linhas.append("")
    linhas.append(f"## {len(candidatos)} candidato(s) novo(s)")
    linhas.append("")
    for c in candidatos:
        linhas.append(f"### {c['codigo_normalizado']}")
        linhas.append("")
        linhas.append(f"- **Família:** `{c['familia']}`")
        linhas.append(f"- **Publicação (DOU):** {c['data_publicacao']}  "
                      f"| **seção:** `{c['secao']}`")
        linhas.append(f"- **Título:** {c['titulo']}")
        linhas.append(f"- **URL:** {c['url']}")
        linhas.append("")
        linhas.append("- [ ] confirmar número + ementa no PDF oficial")
        linhas.append("- [ ] adicionar ao `catalogo/legislacao-tributaria.json` "
                      "(situacao, tags, pendencia)")
        linhas.append("- [ ] regerar `catalogo/legislacao-tributaria.md` "
                      "via `python3 catalogo/gera-md-legislacao.py`")
        linhas.append("- [ ] baixar PDF do DOU, criar pasta "
                      f"`{c['codigo_normalizado'].lower().replace(' ', '-').replace('/', '-')}/` "
                      "e rodar `converter.py`")
        linhas.append("- [ ] virar `no_repo: true` via `catalogo/flip-no-repo.py`")
        linhas.append("")
    linhas.append("---")
    linhas.append("")
    linhas.append("_Candidatos não classificados chegam como `[não normalizado] <título>`_ — "
                  "verifique se cabem no catálogo e ajuste o regex em "
                  "`watch-reforma/scan.py` se for um padrão recorrente.")
    return "\n".join(linhas)


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("uso: open_issue.py <candidatos.json>", file=sys.stderr)
        return 2
    candidatos = json.loads(Path(argv[1]).read_text(encoding="utf-8"))
    if not candidatos:
        print("Nenhum candidato — nada a fazer.")
        return 0

    today = date.today().isoformat()
    title = f"Reforma tributária — {today}: {len(candidatos)} candidato(s) detectado(s)"
    body = _format_body(candidatos, today)

    # Já existe uma issue aberta com esse mesmo título? (varredura idempotente)
    existing = _gh(
        "issue", "list",
        "--state", "open",
        "--search", f"in:title \"{title}\"",
        "--json", "number,title",
    )
    matches = [i for i in json.loads(existing) if i["title"] == title]

    if matches:
        number = matches[0]["number"]
        _gh("issue", "edit", str(number), "--body-file", "-", input_text=body)
        print(f"Issue #{number} atualizada.")
    else:
        # --label falha silenciosamente se a label não existir no repo
        try:
            _gh("issue", "create", "--title", title,
                "--body-file", "-", "--label", "watch-reforma",
                input_text=body)
        except subprocess.CalledProcessError:
            _gh("issue", "create", "--title", title,
                "--body-file", "-", input_text=body)
        print("Issue criada.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
