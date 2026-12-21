"""Recompras de Vista e Alpek, a partir dos avisos diários da Bolsa Mexicana (BMV).

No México a empresa avisa a bolsa a cada dia em que negocia as próprias ações: corretora, quantidade, preço,
saldo em tesouraria e quanto sobra do fundo de recompra. O limite é em dinheiro (pesos), não em ações.

A busca pública da BMV às vezes omite avisos. Como cada aviso traz o saldo anterior e o novo, um dia omitido
aparece como diferença entre dois avisos seguidos e entra como um ajuste sem corretora ("Sem detalhe").
"""
from __future__ import annotations

import datetime as dt
import io
import json
import re

BMV = "https://www.bmv.com.mx"
UA = {"User-Agent": "og-dashboard/1.0 (automated data collector)"}
VERSAO = 1
MAX_DOCS = 80
MAX_FALHAS = 5
SEM_DETALHE = "Sem detalhe"

# fora: ações que a BMV conta como tesouraria mas a empresa não (nunca circularam ou vêm de antes da fusão).
#   Vista: confere com os comunicados à SEC de 11/08/2026 (1.534.351 em tesouraria) e 18/12/2026 (2.574.351).
#   Alpek: confere com o relatório do 3T26 (1.677.030 em tesouraria em 30/09/2026).
# capital: total de ações; None = circulação + tesouraria do próprio aviso, menos "fora".
# tes_ini: tesouraria (BMV) quando o fundo foi aprovado; None = a do primeiro aviso.
# extras: avisos que existem no site da BMV mas a busca não devolve.
EMPRESAS = {
    "VISTA": {"nome": "Vista", "yahoo": "VISTAA.MX", "ini": "2026-04-28", "fora": 5_669_381, "capital": None, "tes_ini": None,
              "prazo_curto": "2026/27", "prazo": "Exercício de 2026; a sobra pode ser usada em 2027",
              "url": BMV + "/docs-pub/acueorda/acueorda_1552359_1.pdf", "extras": []},
    "ALPEK": {"nome": "Alpek", "yahoo": "ALPEKA.MX", "ini": "2026-03-03", "fora": 17_573_509, "capital": 2_084_502_837,
              "tes_ini": 17_573_509,
              "prazo_curto": "AGO 2027",
              "prazo": "Até a assembleia anual de 2027", "url": "https://www.alpek.com/wp-content/uploads/2026/03/Alpek-Comunicado-Asamblea-General-Ordinaria-2026-ESP.pdf",
              "extras": [1567094, 1567349, 1568104, 1568783, 1570019, 1576602]},
}
CORRETORAS = {"CITI": "Citi", "FMX": "Finamex", "GBM": "GBM", "ACTIN": "Actinver", "BTGP": "BTG Pactual",
              "MS": "Morgan Stanley", "JPM": "J.P. Morgan", "UBS": "UBS", "SANT": "Santander", "BBVA": "BBVA"}


def _i(t):
    return int(t.replace(",", ""))


def ler_aviso(texto: str) -> dict:
    """Um aviso da BMV: saldos e negócios da série A (a primeira do documento)."""
    def um(rx, t):
        m = re.search(rx, t)
        if not m:
            raise RuntimeError(f"aviso sem o campo {rx[:24]}")
        return m
    d, m, a = um(r"FECHA DE OPERACI.N\s+(\d\d)/(\d\d)/(\d{4})", texto).groups()
    rem = um(r"Al .ltimo reporte\s+([\d,]+)\s+Al presente\s+([\d,]+)", texto)
    s = um(r"(?s)SERIE A\b(.*?)(?=SERIE [B-Z]\b|\Z)", texto).group(1)
    s0 = um(r"Al .ltimo reporte\s+([\d,]+)\s+([\d,]+)", s)
    s1 = um(r"Al presente reporte\s+([\d,]+)\s+([\d,]+)", s)
    # o saldo em circulação novo vem impresso duas vezes no PDF, uma sobre a outra: calcula pelo anterior
    casa = re.search(r"CASA DE BOLSA[ \t]+(\S+)", s)
    ops = [{"tipo": t, "qtd": _i(q), "preco": float(p.replace(",", "")), "vol": float(v.replace(",", ""))}
           for t, q, p, v in re.findall(r"\d+\s+(Compra|Venta)\s+([\d,]+)\s+\$\s*([\d,.]+)\s+\$\s*([\d,.]+)", s)]
    lim = re.search(r"monto m.ximo autorizado.{0,200}?\$\s*([\d,´'’]+)", texto, re.S | re.I)
    return {"d": f"{a}-{m}-{d}", "rem0": _i(rem[1]), "rem1": _i(rem[2]), "tes0": _i(s0[1]), "tes1": _i(s1[1]),
            "circ": _i(s0[2]) - _i(s1[1]) + _i(s0[1]), "casa": casa[1] if casa else None, "ops": ops,
            "limite": int(re.sub(r"\D", "", lim[1])) if lim else None}


def _buscar(post, token, emissora, desde):
    """Avisos de recompra da emissora na busca pública da BMV, do mais novo até a data."""
    out, ini = {}, 0
    while ini < 600:
        pag = {"startRow": ini, "endRow": ini + 20, "rowGroupCols": [], "valueCols": [], "pivotCols": [],
               "pivotMode": False, "groupKeys": [], "filterModel": {},
               "sortModel": [{"colId": "_source.fecha_recepcion", "sort": "desc"}]}
        r = post(BMV + "/api/searchservice/v1", timeout=40, headers={**UA, "Authorization": "Bearer " + token},
                 json={"lang": "es", "requestJson": json.dumps(pag),
                       "payload": {"term": "RECOMPRAS", "term2": emissora, "termT": "RECOMPRAS " + emissora,
                                   "searchType": "busquedaPrefijo"}})
        r.raise_for_status()
        hits = r.json()["response"]["prefijosDocumentos"]["emisorasDocumentos"]["documentos"]["hits"]
        for h in (x["_source"] for x in hits):
            m = re.fullmatch(r"/docs-pub/recompra/recompra_(\d+)_1\.pdf", h["documento_html"]["url_documento"])
            if m and h["cve_empresa"] == emissora and h["fecha_recepcion"][:10] >= desde:
                out[int(m[1])] = h["fecha_recepcion"][:10]
        if not hits or hits[-1]["_source"]["fecha_recepcion"][:10] < desde:
            break
        ini += 20
    return out


def _url(i):
    return f"{BMV}/docs-pub/recompra/recompra_{i}_1.pdf"


def _texto(pdf):
    import pdfplumber
    with pdfplumber.open(io.BytesIO(pdf)) as p:
        return "\n".join(pg.extract_text() or "" for pg in p.pages)


def montar(emissora: str, avisos: dict) -> dict:
    """avisos: {id: aviso}. Monta o programa mais recente da emissora."""
    e = EMPRESAS[emissora]
    dia = {}
    for i in sorted(avisos):   # correção do mesmo dia: vale o último aviso
        dia[avisos[i]["d"]] = (i, avisos[i])
    seq = [dia[d] for d in sorted(dia)]
    # fundo novo: o que sobra muda muito mais do que as ações negociadas entre os dois avisos explicam
    corte = 0
    for k in range(1, len(seq)):
        a, b = seq[k - 1][1], seq[k][1]
        preco = next((o["preco"] for o in b["ops"] + a["ops"]), 0)
        if abs(b["rem0"] - a["rem1"] + (b["tes0"] - a["tes1"]) * preco) > 0.1 * a["rem1"]:
            corte = k
    seq = seq[corte:]
    prim, ult = seq[0][1], seq[-1][1]
    limite = next((a["limite"] for _, a in reversed(seq) if a["limite"]), None) or prim["rem0"]
    ops, sem = [], 0
    tes_ini = prim["tes0"] if corte or e["tes_ini"] is None else e["tes_ini"]
    ant = {"rem1": limite, "tes1": tes_ini}
    for i, a in seq:
        dq, dv = a["tes0"] - ant["tes1"], ant["rem1"] - a["rem0"]
        if abs(dv) > 1 or dq:   # negócios de dias cujo aviso a busca da BMV não devolveu
            sem += 1
            ops.append({"d": a["d"], "titular": e["nome"], "corretora": None, "tipo": SEM_DETALHE,
                        "classe": "", "qtd": dq, "preco": None, "vol": dv, "url": None})
        for tipo, nome in (("Compra", "Compra"), ("Venta", "Venda")):
            L = [o for o in a["ops"] if o["tipo"] == tipo]
            if L:   # a Alpek fecha dezenas de lotes pequenos por dia
                q, v = sum(o["qtd"] for o in L), sum(o["vol"] for o in L)
                ops.append({"d": a["d"], "titular": e["nome"], "corretora": CORRETORAS.get(a["casa"], a["casa"]),
                            "tipo": nome, "classe": "Série A", "qtd": q, "preco": round(v / q, 4), "vol": v, "url": _url(i)})
        ant = a
    ops.reverse()
    comprado = ult["tes1"] - tes_ini
    gasto = limite - ult["rem1"]
    tes = ult["tes1"] - e["fora"]
    capital = e["capital"] or ult["circ"] + tes
    # conferência: as operações lidas têm de explicar a variação do saldo no próprio aviso
    difs = [a["d"] for _, a in seq
            if sum(o["qtd"] * (1 if o["tipo"] == "Compra" else -1) for o in a["ops"]) != a["tes1"] - a["tes0"]]
    for d in difs:
        print(f"buyback {e['nome']} {d}: saldo não bate com os negócios lidos")
    return {"empresa": e["nome"], "ticker": emissora, "fonte": "BMV", "moeda": "MXN", "yahoo": e["yahoo"], "ativo": True,
            "ini": prim["d"] if corte else e["ini"], "fim": None,
            "prazo": "Até a próxima assembleia anual" if corte else e["prazo"],
            "prazo_curto": f"AGO {int(prim['d'][:4]) + 1}" if corte else e["prazo_curto"], "encerrado_em": None, "motivo": None, "limite": None,
            "limite_valor": limite, "comprado": comprado, "volume": gasto,
            "preco_medio": round(gasto / comprado, 4) if comprado > 0 and gasto > 0 else None, "ultimo_mes": ult["d"][:7],
            "ultimo_dia": ult["d"], "meses_sem_leitura": [], "meses_divergentes": sorted({d[:7] for d in difs}),
            "dias_sem_detalhe": sem, "formularios": {}, "tesouraria": tes if tes >= 0 else None, "capital": capital,
            "url": e["url"], "ops": ops}


def build(get, post, cache: dict) -> dict:
    """cache: {"v", "avisos": {emissora: {id: aviso}}}."""
    if cache.get("v") != VERSAO:
        cache.clear()
        cache["v"] = VERSAO
    todos = cache.setdefault("avisos", {})
    token = get(BMV + "/rest/tokenservice/token", headers={**UA, "Accept": "application/json"}, timeout=30,
                tries=2).json()["response"]["access_token"]
    out, falhas, lidos = [], 0, 0
    for em, e in EMPRESAS.items():
        av = todos.setdefault(em, {})
        ids = set(_buscar(post, token, em, e["ini"])) | set(e["extras"])
        for i in sorted(ids, reverse=True):
            if str(i) in av or falhas >= MAX_FALHAS or lidos >= MAX_DOCS:
                continue
            try:
                av[str(i)] = ler_aviso(_texto(get(_url(i), headers=UA, timeout=40, tries=2).content))
                lidos += 1
            except Exception as x:  # noqa: BLE001
                falhas += 1
                print(f"buyback {e['nome']} aviso {i} falhou: {str(x)[:80]}")
        if av:
            out.append(montar(em, {int(k): v for k, v in av.items()}))
    return {"programas": out, "pendentes": falhas}
