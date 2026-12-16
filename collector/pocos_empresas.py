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
import statistics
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


# ------------------------------------------------------------------ participação por poço
def _norm(c: str) -> str:
    import unicodedata
    c = unicodedata.normalize("NFKD", c or "").encode("ascii", "ignore").decode()
    return "".join(ch for ch in c.upper() if ch.isalnum())


class Participacoes:
    """Participação de cada empresa em cada poço, mês a mês (painel mensal da ANP), e a classe do
    poço (pré-sal, pós-sal, terra e águas rasas). Cache por mês; refaz só os 2 meses mais novos."""

    def __init__(self, cache_dir: Path, meses: list[str]):
        self.cache_dir = cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)
        self.p = PBI(CHAVE_MENSAL)
        per = sorted({r[0] for r in self.p.query([("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas")],
                                                    [self.p.col("p", "Período"), self.p.meas("m", "Petróleo (bbl/d)")], count=5000) if r[0]})
        tot = {}
        for r in self.p.query([("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas")],
                              [self.p.col("p", "Período"), self.p.meas("m", "Petróleo (bbl/d)")], count=5000):
            if r[0]:
                tot[r[0]] = float(r[1] or 0)
        cheio = sorted(x for x in per if tot.get(x, 0) > 1e6)      # meses já publicados de verdade
        self.painel = [x.replace("/", "-") for x in cheio]
        cs = [r[0] for r in self.p.query([("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas")],
                                         [self.p.col("p", "Concessionário"), self.p.meas("m", "Petróleo (bbl/d)")], count=5000)]
        self.conc = [c for c in cs if c and concessionario(c)]
        self.dados = {}
        recentes = set(self.painel[-2:])
        for m in sorted(set(meses) | set(self.painel[-1:])):
            alvo = m if m in self.painel else (self.painel[-1] if m > self.painel[-1] else None)
            if not alvo or alvo in self.dados:
                continue
            f = cache_dir / f"{alvo}.json.gz"
            if f.exists() and alvo not in recentes:
                self.dados[alvo] = json.loads(gzip.decompress(f.read_bytes()))
                continue
            try:
                d = self._busca(alvo)
            except Exception as e:  # noqa: BLE001
                print(f"participação {alvo} falhou: {e}")
                if f.exists():
                    self.dados[alvo] = json.loads(gzip.decompress(f.read_bytes()))
                continue
            f.write_bytes(gzip.compress(json.dumps(d, ensure_ascii=False).encode()))
            self.dados[alvo] = d

    def _busca(self, mes: str) -> dict:
        p, per = self.p, mes.replace("-", "/")
        frm = [("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas"), ("w", "v_poco_instalacao_sigep_ultimo")]
        inn = {"Condition": {"In": {"Expressions": [{"Column": {"Expression": {"SourceRef": {"Source": "p"}}, "Property": "Concessionário"}}],
                                    "Values": [[{"Literal": {"Value": f"'{c}'"}}] for c in self.conc]}}}
        tot = {}
        for poco, o, g in p.query(frm, [p.col("w", "Nome Poço ANP"), p.meas("m", "Petróleo (bbl/d)"), p.meas("m", "Gás Natural (boe/d)")],
                                  [p.igual("p", "Período", per)]):
            if poco:
                tot[poco] = float(o or 0) + float(g or 0)
        eq, cmpo = {}, {}
        for poco, cmp, conc, o, g in p.query(frm, [p.col("w", "Nome Poço ANP"), p.col("w", "Campo (Poço)"), p.col("p", "Concessionário"),
                                                   p.meas("m", "Petróleo (bbl/d)"), p.meas("m", "Gás Natural (boe/d)")],
                                             [p.igual("p", "Período", per), inn]):
            e = concessionario(conc)
            if not e or not poco:
                continue
            d = eq.setdefault(poco, {})
            d[e] = d.get(e, 0) + float(o or 0) + float(g or 0)
            cmpo[poco] = _norm(cmp)
        part, campo = {}, {}
        for poco, d in eq.items():
            t = tot.get(poco) or 0
            if t <= 0:
                continue
            part[poco] = {e: round(min(1.0, v / t), 4) for e, v in d.items()}
            for e, v in d.items():
                c = campo.setdefault(cmpo[poco], {}).setdefault(e, [0.0, 0.0])
                c[0] += v
        for poco, c in cmpo.items():
            t = tot.get(poco) or 0
            for e in campo.get(c, {}):
                campo[c][e][1] += t
        classe = {}
        for poco, amb, lam, _ in p.query(frm, [p.col("w", "Nome Poço ANP"), p.col("p", "Ambiente Produção"), p.col("w", "LÂMINA D¿ÁGUA"),
                                               p.meas("m", "Petróleo Equivalente (boe/d)")], [p.igual("p", "Período", per)]):
            if not poco:
                continue
            a = str(amb or "").lower()
            try:
                lam = float(str(lam).replace(",", "."))
            except (TypeError, ValueError):
                lam = None
            classe[poco] = "pre" if "pré" in a or "pre-sal" in a else "raso" if "terra" in a or (lam is not None and lam < 300) else "pos"
        return {"part": part, "campo": {c: {e: round(min(1.0, v[0] / v[1]), 4) for e, v in d.items() if v[1] > 0} for c, d in campo.items()},
                "classe": classe}

    def mes(self, m: str) -> dict:
        if m in self.dados:
            return self.dados[m]
        if self.painel and m > self.painel[-1]:
            return self.dados.get(self.painel[-1], {})
        return {}

    def empresas(self, m: str, poco: str) -> dict:
        return self.mes(m).get("part", {}).get(poco, {})

    def frac(self, m: str, poco: str, campo: str, e: str, operada: bool):
        d = self.mes(m)
        f = d.get("part", {}).get(poco, {}).get(e)
        if f is None:
            f = d.get("campo", {}).get(_norm(campo), {}).get(e)
        if f is None:
            f = 1.0 if operada else 0.0
        return round(f, 4)


# --------------------------------------------- agrupamento como as empresas reportam
ATIVO_CAMPO = {
    "PRIO": {"FRADE": "Valente (Frade + Wahoo)", "WAHOO": "Valente (Frade + Wahoo)", "ALBACORALESTE": "Albacora Leste",
             "POLVO": "Bravo (Polvo + TBMT)", "TUBARAOMARTELO": "Bravo (Polvo + TBMT)", "PEREGRINO": "Peregrino",
             "ALBACORALESTE": "Albacora Leste", "ALBACORA": "Albacora Leste"},
    "Brava Energia": {"ATLANTA": "Atlanta", "PAPATERRA": "Papa-Terra", "ABALONE": "Parque das Conchas", "ARGONAUTA": "Parque das Conchas",
                      "OSTRA": "Parque das Conchas", "PEROA": "Peroá + Manati + Pescada", "CANGOA": "Peroá + Manati + Pescada",
                      "MANATI": "Peroá + Manati + Pescada", "PESCADA": "Peroá + Manati + Pescada", "ARABAIANA": "Peroá + Manati + Pescada"},
}
# participação que a empresa divulga e que o contrato na ANP ainda não mostra
# (PRIO comprou da BP a fatia de Wahoo; na ANP o contrato segue com a BPRL)
AJUSTE_PART = {("PRIO", "WAHOO"): ("2026-01", 1.0)}
CLASSE_PBR = {"pre": "Pré-sal", "pos": "Pós-sal profundo e ultraprofundo", "raso": "Terra e águas rasas"}


def ativo(e: str, poco: str, campo: str, local: str, classe: str | None) -> str:
    uf = poco.rsplit("-", 1)[-1].upper()
    if e == "Petrobras":
        if local == "Terra":
            return CLASSE_PBR["raso"]
        return CLASSE_PBR.get(classe or "", CLASSE_PBR["pos"])
    m = ATIVO_CAMPO.get(e, {})
    n = _norm(campo)
    for k, v in m.items():
        if n.startswith(k):
            return v
    if e == "PetroReconcavo":
        return "Bahia" if uf.startswith("BA") else "Potiguar" if uf[:2] in ("RN", "CE") else "Outros"
    if e == "Brava Energia":
        return "Recôncavo" if uf.startswith("BA") else "Potiguar" if uf[:2] in ("RN", "CE") else "Outros"
    return "Outros"


def _linhas(e: str, m: str, brutos: list, P, operador) -> list:
    """brutos: [poço, campo, local, óleo, gás] -> + [participação, operada (0/1), ativo]."""
    out = []
    for poco, campo, local, o, g in brutos:
        op = operador(campo) == e
        fr = P.frac(m, poco, campo, e, op) if P else (1.0 if op else 0.0)
        aj = AJUSTE_PART.get((e, _norm(campo)))
        if aj and m >= aj[0] and fr > 0:
            fr = aj[1]
        if not op and fr <= 0:
            continue
        cl = P.mes(m).get("classe", {}).get(poco) if P else None
        out.append([poco, _nome_campo(campo), local, round(o), round(g, 1), fr, int(op), ativo(e, poco, campo, local, cl)])
    out.sort(key=lambda r: -(r[3] + r[4] * BBL))
    return out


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


def mensal(cache_dir: Path, operador, out_dir: Path, P=None) -> dict:
    """Arquivos por empresa/mês a partir do cache mensal da ANP: poços que a empresa opera e poços
    de campos em que ela é sócia. Retorna {empresa: [meses]}."""
    idx = {e: [] for e in EMPRESAS}
    for f in sorted(cache_dir.glob("*.json.gz")):
        m = f.name[:7]
        d = json.loads(gzip.decompress(f.read_bytes()))
        # arquivos da ANP até mai/25: petróleo vem dividido pelos dias do mês (igual a pocos_br)
        import pocos_br
        d = pocos_br.corrige_oleo(m, d, cache_dir)
        por = {e: [] for e in EMPRESAS}
        for poco, v in d.items():
            alvo = {operador(v[2])} | {e for e, x in (P.empresas(m, poco) if P else {}).items() if x > 0}
            for e in alvo & set(por):
                por[e].append([poco, v[2], "Mar" if v[4] == "MAR" else "Terra", v[0], v[1]])
        for e, brutos in por.items():
            lst = _linhas(e, m, brutos, P, operador)
            if not lst:
                continue
            _grava(out_dir / SLUG[e] / f"{m}.json", {"empresa": e, "mes": m, "fonte": "mensal", "pocos": lst})
            idx[e].append(m)
    return idx


def diario(chave: str, ultimo_mensal: str, dias_por_mes: dict, out_dir: Path, operador=None, P=None) -> dict:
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
            por.setdefault(m, []).append([poco, campo or "", amb, float(oil or 0), float(gas or 0)])
        for m, lst in sorted(por.items()):
            n, ate = dias_por_mes.get(emp, {}).get(m, (0, None))
            if not n:
                continue
            brutos = [[a, b, "Terra" if str(c).upper().startswith("T") else "Mar", o / n, g / n]
                      for a, b, c, o, g in lst if o > 0 or g > 0]
            pocos = _linhas(emp, m, brutos, P, lambda c: emp)     # o diário vem pelo grupo operador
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



def painel_mensal(operador, depois_de: str, out_dir: Path, P=None) -> tuple[dict, dict]:
    """Meses que já estão no Painel Dinâmico de Produção (mensal) mas ainda não no arquivo de dados
    abertos: poço a poço, produção operada (100% do campo). Retorna ({empresa: [meses]},
    {empresa: {mês: [óleo bbl/d, gás mil m³/d]}})."""
    p = PBI(CHAVE_MENSAL)
    tot_mes = {r[0]: float(r[1] or 0) for r in p.query([("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas")],
                                                       [p.col("p", "Período"), p.meas("m", "Petróleo (bbl/d)")], count=5000) if r[0]}
    # mês que a ANP ainda está carregando (só uns poucos poços) não conta: senão ele "ocupa" o mês e
    # o diário deixa de cobri-lo (aconteceu com nov/26 em 16/12: 104 poços, 917 bbl/d)
    med = statistics.median(tot_mes.values()) if tot_mes else 0
    meses = sorted(per for per, v in tot_mes.items() if per.replace("/", "-") > depois_de and v > 0.5 * med)
    idx, tot = {}, {}
    frm = [("p", "v_pbi_producao_poco_sigep"), ("m", "_Medidas"), ("w", "v_poco_instalacao_sigep_ultimo")]
    sel = [p.col("w", "Nome Poço ANP"), p.col("w", "Campo (Poço)"), p.col("w", "TERRA OU MAR?"),
           p.meas("m", "Petróleo (bbl/d)"), p.meas("m", "Gás Natural (mil m3/d)")]
    for per in meses:
        m = per.replace("/", "-")
        por = {e: {} for e in EMPRESAS}
        for poco, campo, amb, oil, gas in p.query(frm, sel, [p.igual("p", "Período", per)]):
            if not poco:
                continue
            alvo = {operador(campo or "")} | {e for e, x in (P.empresas(m, poco) if P else {}).items() if x > 0}
            for e in alvo & set(por):
                r = por[e].setdefault(poco, [poco, campo or "", "Terra" if str(amb).upper().startswith("T") else "Mar", 0.0, 0.0])
                r[3] += float(oil or 0)
                r[4] += float(gas or 0)
        for e, d in por.items():
            lst = _linhas(e, m, [r for r in d.values() if r[3] > 0 or r[4] > 0], P, lambda c: operador(c or ""))
            if not lst:
                continue
            _grava(out_dir / SLUG[e] / f"{m}.json", {"empresa": e, "mes": m, "fonte": "painel_mensal", "pocos": lst})
            idx.setdefault(e, []).append(m)
            op = [r for r in lst if r[6]]
            tot.setdefault(e, {})[m] = [round(sum(r[3] for r in op)), round(sum(r[4] for r in op), 1)]
    return idx, tot
