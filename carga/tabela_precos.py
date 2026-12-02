"""Carga da tabela de preços (arquivo JSON fora do repositório) na `preco_tabela` do banco do app.

    python -I -X utf8 carga/tabela_precos.py <tabela_precos.json>            # relatório
    python -I -X utf8 carga/tabela_precos.py <tabela_precos.json> --aplicar  # grava

O produto da tabela casa com o cadastro do banco de vendas pelo nome normalizado. Produto que nunca vendeu
reaproveita o código local que já tem na `preco_tabela` (mesmo nome); só produto novo ganha código local novo
(acima de 900000). Assim recarregar não troca o código de ninguém (pedidos antigos e metas apontam para ele).

A gravação passa pelo mesmo caminho da tela de Preços (`comercial_admin.salvar_preco`): só o que mudou é
gravado, e cada mudança fica no registro de alterações como "Carga da tabela de preços". Nada é desativado:
produto da tabela que não está no arquivo só aparece no relatório (desativa-se na tela, se for o caso).
"""
import json
import os
import sys
import unicodedata
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

APP = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP))
import comercial_admin  # noqa: E402
import pedido  # noqa: E402

CODIGO_LOCAL = 900000


def chave(txt):
    s = unicodedata.normalize("NFKD", str(txt)).encode("ascii", "ignore").decode()
    return " ".join(s.lower().split())


def conectar(analitico=False):
    load_dotenv(APP / ".env")
    pre = "ANALYTICS_DB_" if analitico else "DB_"
    return psycopg2.connect(host=os.getenv(pre + "HOST", os.getenv("DB_HOST", "localhost")),
                            port=os.getenv(pre + "PORT", os.getenv("DB_PORT", "5432")),
                            user=os.getenv(pre + "USER", os.getenv("DB_USER", "postgres")),
                            password=os.getenv(pre + "PASSWORD", os.getenv("DB_PASSWORD", "")),
                            dbname=os.getenv(pre + "NAME"))


def main(arq, aplicar):
    cfg = json.loads(Path(arq).read_text(encoding="utf-8"))
    a = conectar(analitico=True)
    with a.cursor() as cur:
        cur.execute("SELECT codprod, descricao FROM pcprodut")
        cad = {chave(d): c for c, d in cur.fetchall()}
    a.close()
    c = conectar()
    pedido.garantir_tabelas(c)
    comercial_admin.garantir_tabelas(c)
    with c.cursor() as cur:
        cur.execute("SELECT codprod, descricao, ativo FROM preco_tabela")
        existentes = cur.fetchall()
    locais = {chave(d): cod for cod, d, _ in existentes if cod > CODIGO_LOCAL}
    proximo = max([CODIGO_LOCAL] + [cod for cod, _, _ in existentes if cod > CODIGO_LOCAL])
    linhas, novos = [], 0
    for it in cfg["itens"]:
        k = chave(it["produto"])
        cod = cad.get(k) or locais.get(k)
        if cod is None:
            proximo += 1
            novos += 1
            cod = locais[k] = proximo
        linhas.append((cod, it))
        print(f"  {cod:>7} {it['produto']:<22} varejo {it.get('varejo')}  atacado {it.get('atacado')}  IPI {it.get('ipi_pct')}%"
              + ("   (sem venda: código local)" if cod > CODIGO_LOCAL else ""))
    no_arquivo = {cod for cod, _ in linhas}
    fora = [(cod, d) for cod, d, ativo in existentes if ativo and cod not in no_arquivo]
    print(f"{len(linhas)} itens · {sum(1 for cod, _ in linhas if cod <= CODIGO_LOCAL)} casados com o cadastro · "
          f"{novos} código(s) local(is) novo(s)")
    for cod, d in fora:
        print(f"  ativo na tabela e fora do arquivo (fica como está): {cod} {d}")
    if not aplicar:
        print("(relatório — nada gravado; rode com --aplicar)")
        c.close()
        return
    quem = {"id": None, "nome": "Carga da tabela de preços"}
    motivo = "Carga de " + Path(arq).name
    mudaram = 0
    for cod, it in linhas:
        novos_campos = {"descricao": it["produto"], "grupo": it["grupo"], "varejo": it.get("varejo"),
                        "atacado": it.get("atacado"), "ipi_pct": it.get("ipi_pct") or 0, "col_extra": it.get("col_extra"),
                        "meta": it.get("meta"), "ativo": True}
        if comercial_admin.salvar_preco(c, cod, novos_campos, quem, motivo):
            mudaram += 1
        with c.cursor() as cur:  # regra do atacado é texto interno da carga, sem tela
            cur.execute("UPDATE preco_tabela SET regra_atacado = %s WHERE codprod = %s AND regra_atacado IS DISTINCT FROM %s",
                        (cfg.get("regra_atacado") if it.get("atacado") else None, cod,
                         cfg.get("regra_atacado") if it.get("atacado") else None))
        c.commit()
    c.close()
    print(f"gravado em preco_tabela · {mudaram} produto(s) com mudança (no registro de alterações)")


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    main(sys.argv[1], "--aplicar" in sys.argv)
