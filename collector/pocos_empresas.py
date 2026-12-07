"""Produção por poço de cada empresa, mês a mês, para o detalhamento do gráfico trimestral, e a
produção na parcela de cada empresa (participação nos contratos) para comparar com os comunicados.

- Meses com arquivo mensal da ANP (produção por zona): poços dos campos que a empresa opera.
- Meses depois disso: Painel Dinâmico de Produção Diária da ANP, poço a poço (média dos dias que já
  saíram), para os grupos que o painel cobre bem.
- Parcela da empresa: Painel Dinâmico de Produção (mensal) da ANP, que reparte a produção de cada
  contrato entre os concessionários.

Cada empresa/mês vira um arquivo pequeno em site/data/pocos/<empresa>/<AAAA-MM>.json, que o site só
baixa quando alguém clica na barra.
"""
from __future__ import annotations

import gzip
import json
from pathlib import Path

import requests

CLUSTER = "https://wabi-brazil-south-d-primary-api.analysis.windows.net"
CHAVE_MENSAL = "75f72534-5654-4dea-997b-70d03acb1e21"   # Painel Dinâmico de Produção (mensal)
EMPRESAS = ["Petrobras", "Brava Energia", "PetroReconcavo", "PRIO"]
SLUG = {"Petrobras": "petrobras", "Brava Energia": "brava", "PetroReconcavo": "petroreconcavo", "PRIO": "prio"}
GRUPO_DIARIO = {"Petrobras": "Sistema Petrobras", "PRIO": "PetroRio"}   # o diário só cobre bem esses dois
BBL = 6.28981
UA = "Mozilla/5.0 (compatible; og-dashboard/1.0)"


def concessionario(nome: str) -> str | None:
    n = (nome or "").lower()
    if n.startswith("petrobras"):
        return "Petrobras"
    if n.startswith(("prio", "petro rio", "petrorio")):
        return "PRIO"
    if n.startswith(("brava", "3r ", "enauta")):
        return "Brava Energia"
    if "recôncavo" in n or "reconcavo" in n or "tiêta" in n or "tieta" in n:
        return "PetroReconcavo"
    return None


# ------------------------------------------------------------------ Power BI público
def _decode(d) -> list:
    ds = d["results"][0]["result"]["data"]["dsr"]["DS"][0]
    vd = ds.get("ValueDicts", {})
    out, prev, schema = [], None, None
    for row in ds["PH"][0].get("DM0", []):
        if "S" in row:
            schema = row["S"]
            prev = [None] * len(schema)
        rep, nul = row.get("R", 0), row.get("Ø", 0)
        vals = iter(row.get("C", []))
        cur = []
        for i, s in enumerate(schema):
            if rep >> i & 1:
                v = prev[i]
            elif nul >> i & 1:
                v = None
            else:
                v = next(vals)
                if "DN" in s and isinstance(v, int):
                    v = vd[s["DN"]][v]
            cur.append(v)
        out.append(cur)
        prev = cur
    return out


class PBI:
    def __init__(self, chave: str):
        self.s = requests.Session()
        self.s.headers.update({"X-PowerBI-ResourceKey": chave, "User-Agent": UA})
        r = self.s.get(f"{CLUSTER}/public/reports/{chave}/modelsAndExploration?preferReadOnlySession=true", timeout=120)
        r.raise_for_status()
        self.mid = r.json()["models"][0]["id"]

    @staticmethod
    def col(src, p):
        return {"Column": {"Expression": {"SourceRef": {"Source": src}}, "Property": p}, "Name": f"{src}.{p}"}

    @staticmethod
    def meas(src, p):
        return {"Measure": {"Expression": {"SourceRef": {"Source": src}}, "Property": p}, "Name": f"{src}.{p}"}

    @staticmethod
    def igual(src, p, v):
        return {"Condition": {"Comparison": {"ComparisonKind": 0, "Left": {"Column": {"Expression": {"SourceRef": {"Source": src}}, "Property": p}},
                                             "Right": {"Literal": {"Value": f"'{v}'"}}}}}

    def query(self, frm, select, where=None, count=30000) -> list:
        q = {"Version": 2, "From": [{"Name": n, "Entity": e, "Type": 0} for n, e in frm], "Select": select}
        if where:
            q["Where"] = where
        body = {"version": "1.0.0", "queries": [{"Query": {"Commands": [{"SemanticQueryDataShapeCommand": {
            "Query": q, "Binding": {"Primary": {"Groupings": [{"Projections": list(range(len(select)))}]},
                                    "DataReduction": {"DataVolume": 4, "Primary": {"Window": {"Count": count}}}, "Version": 1}}}]}}],
            "cancelQueries": [], "modelId": self.mid}
        r = self.s.post(f"{CLUSTER}/public/reports/querydata?synchronous=true", json=body, timeout=300)
        r.raise_for_status()
        return _decode(r.json())


# ------------------------------------------------------------------ parcela da empresa (mensal)
def parcela(desde: str = "2023/01") -> dict:
    """{empresa: {"AAAA-MM": [óleo bbl/d, gás boe/d]}} pela participação nos contratos (ANP)."""
    p = PBI(CHAVE_MENSAL)
    out = {e: {} for e in EMPRESAS}
    sel = [p.col("p", "Período"), p.col("p", "Concessionário"), p.meas("m", "Petróleo (bbl/d)"), p.meas("m", "Gás Natural (boe/d)")]
    for per, conc, oil, gas in p.query([("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas")], sel):
        emp = concessionario(conc)
        if not emp or not per or per < desde:
            continue
        m = per.replace("/", "-")
        o = out[emp].setdefault(m, [0.0, 0.0])
        o[0] += float(oil or 0)
        o[1] += float(gas or 0)
    return {e: {m: [round(v[0]), round(v[1])] for m, v in sorted(s.items())} for e, s in out.items()}


# ------------------------------------------------------------------ poço a poço
def _grava(path: Path, obj) -> bool:
    txt = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    if path.exists() and path.read_text() == txt:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(txt)
    return True


def _nome_campo(c: str) -> str:
    return (c or "").replace("_", " ").title()


def mensal(cache_dir: Path, operador, out_dir: Path) -> dict:
    """Arquivos por empresa/mês a partir do cache mensal da ANP. Retorna {empresa: [meses]}."""
    idx = {e: [] for e in EMPRESAS}
    for f in sorted(cache_dir.glob("*.json.gz")):
        m = f.name[:7]
        d = json.loads(gzip.decompress(f.read_bytes()))
        por = {e: [] for e in EMPRESAS}
        for poco, v in d.items():
            e = operador(v[2])
            if e in por:
                por[e].append([poco, _nome_campo(v[2]), "Mar" if v[4] == "MAR" else "Terra", round(v[0]), round(v[1], 1)])
        for e, lst in por.items():
            if not lst:
                continue
            lst.sort(key=lambda r: -(r[3] + r[4] * BBL))
            _grava(out_dir / SLUG[e] / f"{m}.json", {"empresa": e, "mes": m, "fonte": "mensal", "pocos": lst})
            idx[e].append(m)
    return idx


def diario(chave: str, ultimo_mensal: str, dias_por_mes: dict, out_dir: Path) -> dict:
    """Meses depois do último arquivo mensal, poço a poço, do painel diário. dias_por_mes:
    {empresa: {"AAAA-MM": (dias com dado, último dia)}}. Retorna {empresa: [meses]}."""
    p = PBI(chave)
    idx = {}
    frm = [("d", "Datas"), ("m", "Medidas"), ("e", "Empresas SIGEP"), ("w", "v_poco_instalacao_sigep_ultimo")]
    sel = [p.col("d", "periodo"), p.col("w", "NOME POÇO ANP"), p.col("w", "Campo (Poço)"), p.col("w", "TERRA OU MAR?"),
           p.meas("m", "Petróleo"), p.meas("m", "Gás Mm3")]
    for emp, grupo in GRUPO_DIARIO.items():
        por = {}
        for per, poco, campo, amb, oil, gas in p.query(frm, sel, [p.igual("e", "NOM_GRUPO", grupo)]):
            m = (per or "").replace("/", "-")
            if not m or m <= ultimo_mensal or not poco:
                continue
            por.setdefault(m, []).append([poco, _nome_campo(campo), amb, float(oil or 0), float(gas or 0)])
        for m, lst in sorted(por.items()):
            n, ate = dias_por_mes.get(emp, {}).get(m, (0, None))
            if not n:
                continue
            pocos = [[a, b, "Terra" if str(c).upper().startswith("T") else "Mar", round(o / n), round(g / n, 1)]
                     for a, b, c, o, g in lst if o > 0 or g > 0]
            pocos.sort(key=lambda r: -(r[3] + r[4] * BBL))
            _grava(out_dir / SLUG[emp] / f"{m}.json", {"empresa": emp, "mes": m, "fonte": "diario", "dias": n, "ate": ate, "pocos": pocos})
            idx.setdefault(emp, []).append(m)
    return idx


def limpa(out_dir: Path, manter: dict):
    for e, slug in SLUG.items():
        for f in (out_dir / slug).glob("*.json"):
            if f.stem not in manter.get(e, []):
                f.unlink()


def dias_do_diario(anp_diario: dict) -> dict:
    """{empresa: {mês: (dias com dado, último dia)}} a partir do bloco anp_diario."""
    out = {}
    for e, dias in (anp_diario or {}).get("dias", {}).items():
        for d in dias:
            m = d[:7]
            n, ate = out.setdefault(e, {}).get(m, (0, ""))
            out[e][m] = (n + 1, max(ate, d))
    return out



def painel_mensal(operador, depois_de: str, out_dir: Path) -> tuple[dict, dict]:
    """Meses que já estão no Painel Dinâmico de Produção (mensal) mas ainda não no arquivo de dados
    abertos: poço a poço, produção operada (100% do campo). Retorna ({empresa: [meses]},
    {empresa: {mês: [óleo bbl/d, gás mil m³/d]}})."""
    p = PBI(CHAVE_MENSAL)
    meses = sorted({r[0] for r in p.query([("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas")],
                                                  [p.col("p", "Período"), p.meas("m", "Petróleo (bbl/d)")], count=5000)
                    if r[0] and r[0].replace("/", "-") > depois_de})
    idx, tot = {}, {}
    frm = [("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas"), ("w", "v_poco_instalacao_sigep_ultimo")]
    sel = [p.col("w", "Nome Poço ANP"), p.col("w", "Campo (Poço)"), p.col("w", "TERRA OU MAR?"),
           p.meas("m", "Petróleo (bbl/d)"), p.meas("m", "Gás Natural (mil m3/d)")]
    for per in meses:
        m = per.replace("/", "-")
        por = {e: {} for e in EMPRESAS}
        for poco, campo, amb, oil, gas in p.query(frm, sel, [p.igual("p", "Período", per)]):
            e = operador(campo or "")
            if e not in por or not poco:
                continue
            r = por[e].setdefault(poco, [poco, _nome_campo(campo), "Terra" if str(amb).upper().startswith("T") else "Mar", 0.0, 0.0])
            r[3] += float(oil or 0)
            r[4] += float(gas or 0)
        for e, d in por.items():
            lst = [[a, b, c, round(o), round(g, 1)] for a, b, c, o, g in d.values() if o > 0 or g > 0]
            if not lst:
                continue
            lst.sort(key=lambda r: -(r[3] + r[4] * BBL))
            _grava(out_dir / SLUG[e] / f"{m}.json", {"empresa": e, "mes": m, "fonte": "painel_mensal", "pocos": lst})
            idx.setdefault(e, []).append(m)
            tot.setdefault(e, {})[m] = [round(sum(r[3] for r in lst)), round(sum(r[4] for r in lst), 1)]
    return idx, tot
