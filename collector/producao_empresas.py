"""Produção mensal divulgada pelas próprias empresas (PRIO, Brava, PetroReconcavo).

As três publicam na CVM, no começo de cada mês, um comunicado com a produção do mês anterior
(participação da empresa, boe/d). Esses números saem uns 40 dias antes do arquivo por poço da ANP,
então servem para mostrar o trimestre corrente. Cada comunicado lido fica em cache pelo protocolo.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
import zipfile

CVM_IPE = "https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/IPE/DADOS/ipe_cia_aberta_{ano}.zip"
EMPRESAS = {"22187": "PRIO", "25291": "Brava Energia", "25780": "PetroReconcavo"}
ASSUNTO = re.compile(r"Dados\s+(Operacionais|de\s+Produ)|Comunicado\s+de\s+Produ", re.I)
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro",
         "outubro", "novembro", "dezembro"]
ABREV = {m[:3].upper(): i + 1 for i, m in enumerate(MESES)}
ANO_INICIO = 2023
VERSAO = 4   # mude para reler os comunicados já em cache (ex.: parser novo)


def _n(t: str):
    t = t.strip()
    if t in ("-", "–"):
        return 0.0
    if not re.fullmatch(r"\d{1,3}(\.\d{3})*(,\d+)?|\d+(,\d+)?", t):
        return None
    return float(t.replace(".", "").replace(",", "."))


def _texto(pdf: bytes) -> str:
    import pdfplumber
    with pdfplumber.open(io.BytesIO(pdf)) as p:
        return "\n".join((pg.extract_text() or "") for pg in p.pages[:3])


def _ano_titulo(t: str) -> int | None:
    m = re.search(r"(?:DE|–|-)\s*(" + "|".join(MESES) + r")\s*(?:/|DE\s*)?\s*(20\d\d|\d\d)\b", t[:600], re.I)
    if not m:
        return None
    a = int(m.group(2))
    return a + 2000 if a < 100 else a


def _mes_linhas(t: str, ano: int, ler):
    """Linhas que começam com o nome do mês (tabelas de PRIO e PetroReconcavo)."""
    out = {}
    for ln in t.split("\n"):
        m = re.match(r"^(" + "|".join(MESES) + r")\s+(.*)$", ln.strip(), re.I)
        if not m:
            continue
        mes = MESES.index(m.group(1).lower()) + 1
        resto = re.split(r"\s(?:" + "|".join(MESES) + r")\b", m.group(2), flags=re.I)[0]
        resto = re.sub(r"[¹²³⁴⁵⁶⁷⁸⁹⁰]", " ", resto)
        toks = [x for x in re.sub(r"\(\d\)(\s*,\s*\(\d\))*", " ", resto).split()]
        vals = [_n(x) for x in toks]
        if not vals or any(v is None for v in vals):
            continue
        r = ler(vals)
        if r and f"{ano}-{mes:02d}" not in out:   # primeira tabela do documento = produção
            out[f"{ano}-{mes:02d}"] = r
    return out


def _prio(t: str) -> dict:
    ano = _ano_titulo(t)
    if not ano:
        return {}
    t = re.split(r"\n\s*Vendas", t)[0]

    def ler(v):
        # layout 2025: Frade, Polvo + TBMT, Albacora Leste, Peregrino, Total (boe/d, sem abrir óleo e gás)
        if len(v) == 5 and abs(sum(v[:4]) - v[4]) <= max(5, 0.002 * v[4]):
            nomes = ["Valente (Frade + Wahoo)", "Bravo (Polvo + TBMT)", "Albacora Leste", "Peregrino"]
            return {"boe": v[4], "oil": None, "gas": None, "ativos": {n: [x, 0.0] for n, x in zip(nomes, v[:4])}, "so_boe": 1}
        if len(v) < 3 or len(v) % 2 == 0:
            return None
        oil, gas, tot = sum(v[:-1:2]), sum(v[1:-1:2]), v[-1]
        if abs(oil + gas - tot) > max(50, 0.01 * tot):
            return None
        r = {"oil": oil, "gas": gas, "boe": tot}
        if len(v) == 9:   # Valente (Frade+Wahoo), Albacora Leste, Bravo (Polvo+TBMT), Peregrino
            r["ativos"] = {n: [v[2 * i], v[2 * i + 1]] for i, n in enumerate(ATIVOS_PRIO)}
        return r
    return _mes_linhas(t, ano, ler)


def _recv(t: str) -> dict:
    ano = _ano_titulo(t)
    if not ano:
        return {}
    t = re.split(r"Operational Data", t)[0]

    def ler(v):
        # ... Total: óleo, gás, total (boe/d) seguidos da entrega do mês (3 números)
        if len(v) < 6:
            return None
        oil, gas, tot = v[-6], v[-5], v[-4]
        if abs(oil + gas - tot) > 3 or tot < 1000:
            return None
        r = {"oil": oil, "gas": gas, "boe": tot}
        if len(v) == 12:  # Potiguar (óleo, gás, total), Bahia (idem), total, entrega
            r["ativos"] = {"Potiguar": [v[0], v[1]], "Bahia": [v[3], v[4]]}
        return r
    out = _mes_linhas(t, ano, ler)
    if not out:   # tabela em imagem: usa o texto ("registrada em outubro foi de 22,5 mil boe/dia")
        m = re.search(r"(?:registrada em|m[ée]dia (?:do m[êe]s )?(?:de )?|No m[êe]s de )(\w+)[^.]{0,40}? foi de ([\d,]+) mil boe", t, re.I)
        if m and m.group(1).lower() in MESES:
            oil = sum(float(x.replace(",", ".")) for x in re.findall(r"produ[çc][ãa]o de petr[óo]leo de ([\d,]+) mil", t))
            gas = sum(float(x.replace(",", ".")) for x in re.findall(r"e ([\d,]+) mil boe/dia de g[áa]s", t))
            r = {"boe": float(m.group(2).replace(",", ".")) * 1000, "oil": oil * 1000 or None, "gas": gas * 1000 or None}
            at = {}
            for nome in ("Potiguar", "Bahia"):
                a = re.search(r"No\s+Ativo\s+" + nome + r"[^.]*?produ[çc][ãa]o\s+de\s+petr[óo]leo\s+de\s+([\d,]+)\s+mil\s+bbl/dia\s+e\s+(?:a\s+de\s+)?(?:g[áa]s\s+(?:natural\s+)?de\s+)?([\d,]+)\s+mil\s+boe/dia", t, re.I | re.S)
                if a:
                    at[nome] = [float(a.group(1).replace(",", ".")) * 1000, float(a.group(2).replace(",", ".")) * 1000]
            if len(at) == 2:
                r["ativos"] = at
                r["oil"] = sum(x[0] for x in at.values())
                r["gas"] = sum(x[1] for x in at.values())
            out[f"{ano}-{MESES.index(m.group(1).lower()) + 1:02d}"] = r
    return out


def _brava(t: str) -> dict:
    lin = t.split("\n")
    hdr = next((l for l in lin if re.search(r"boe/d", l, re.I) and re.search(r"\b(" + "|".join(ABREV) + r")\b", l)), None)
    if not hdr:
        return {}
    toks = hdr.split("boe/d", 1)[-1].split()
    cols, i = [], 0
    while i < len(toks):
        a = toks[i].upper()
        if a[:3] in ABREV and i + 1 < len(toks) and re.fullmatch(r"\d\d", toks[i + 1]):
            cols.append(f"20{toks[i + 1]}-{ABREV[a[:3]]:02d}")
            i += 2
        else:
            cols.append(None)
            i += 1

    def linha(rx):
        l = next((l for l in lin if re.match(rx, l.strip(), re.I)), None)
        if not l:
            return None
        v = [_n(x) for x in l.split()]
        v = [x for x in v if x is not None]
        return v[-len(cols):] if len(v) >= len(cols) else None
    tot, oil, gas = linha(r"^Produ[çc][ãa]o\s+Total"), linha(r"^[ÓO]leo\s*\|"), linha(r"^G[áa]s\s*\|")
    if not tot:
        return {}
    # linhas por ativo: a 1ª ocorrência é do óleo, a 2ª do gás
    at = {}
    for nome, rx in ATIVOS_BRAVA:
        ls = [l for l in lin if re.match(rx, l.strip(), re.I)]
        vals = []
        for l in ls[:2]:
            v = [_n(x) for x in l.split()]
            v = [x for x in v if x is not None]
            vals.append(v[-len(cols):] if len(v) >= len(cols) else None)
        if len(vals) == 2 and all(vals):
            at[nome] = vals
    # layout até 2025: Peroá, Manati e Pescada em linhas separadas
    if "Peroá + Manati + Pescada" in at and not any(re.match(r"^Pero[áa]\s*\+", l.strip()) for l in lin):
        for rx in (r"^Manati\b", r"^Pescada\b"):
            ls = [l for l in lin if re.match(rx, l.strip(), re.I)][:2]
            for k, l in enumerate(ls):
                v = [_n(x) for x in l.split()]
                v = [x for x in v if x is not None]
                if len(v) >= len(cols):
                    at["Peroá + Manati + Pescada"][k] = [a + b for a, b in zip(at["Peroá + Manati + Pescada"][k], v[-len(cols):])]
    out = {}
    for j, c in enumerate(cols):
        if c:
            out[c] = {"boe": tot[j], "oil": oil[j] if oil else None, "gas": gas[j] if gas else None}
            if at:
                out[c]["ativos"] = {n: [o[j], g[j]] for n, (o, g) in at.items()}
    return out


ATIVOS_PRIO = ["Valente (Frade + Wahoo)", "Albacora Leste", "Bravo (Polvo + TBMT)", "Peregrino"]
ATIVOS_BRAVA = [("Potiguar", r"^Potiguar\b"), ("Recôncavo", r"^Rec[ôo]ncavo\b"), ("Papa-Terra", r"^Papa-Terra\b"),
                ("Atlanta", r"^Atlanta\b"), ("Parque das Conchas", r"^Parque das Conchas\b"),
                ("Peroá + Manati + Pescada", r"^Pero[áa]\b")]

PARSER = {"PRIO": _prio, "Brava Energia": _brava, "PetroReconcavo": _recv}


def build(get, cache: dict) -> dict:
    """cache: {"docs": {protocolo: {"empresa", "entrega", "meses": {...}}}}."""
    docs = cache.setdefault("docs", {})
    alvo = []
    for ano in range(ANO_INICIO, dt.date.today().year + 1):
        try:
            z = zipfile.ZipFile(io.BytesIO(get(CVM_IPE.format(ano=ano)).content))
        except Exception as e:  # noqa: BLE001
            print(f"IPE {ano} falhou: {e}")
            continue
        for name in z.namelist():
            for r in csv.DictReader(io.StringIO(z.read(name).decode("latin1")), delimiter=";"):
                emp = EMPRESAS.get(r["Codigo_CVM"])
                if emp and ASSUNTO.search(r["Assunto"] or "") and r["Categoria"].startswith("Comunicado"):
                    alvo.append((r["Data_Entrega"], emp, r["Protocolo_Entrega"], r["Link_Download"]))
    lidos = falhas = 0
    # mais recentes primeiro: o último comunicado de PRIO e PetroReconcavo já traz o ano inteiro
    for entrega, emp, prot, url in sorted(alvo, reverse=True):
        if prot in docs and docs[prot].get("v") == VERSAO:
            continue
        if lidos >= 20 or falhas >= 6:     # o site da CVM é instável; o resto entra nas próximas rodadas
            break
        lidos += 1
        try:
            pdf = get(url).content
            if not pdf.startswith(b"%PDF"):
                raise RuntimeError("não é PDF")
            meses = PARSER[emp](_texto(pdf))
        except Exception as e:  # noqa: BLE001
            falhas += 1
            print(f"comunicado {emp} {entrega} falhou: {str(e)[:80]}")
            continue
        docs[prot] = {"empresa": emp, "entrega": entrega, "meses": meses, "v": VERSAO}
    # documento mais recente prevalece (revisões)
    serie = {e: {} for e in PARSER}
    fonte = {e: {} for e in PARSER}
    for d in sorted(docs.values(), key=lambda d: d["entrega"]):
        for m, v in d["meses"].items():
            serie[d["empresa"]][m] = {k: (x if k == "ativos" else round(x) if x is not None else None) for k, x in v.items()}
            fonte[d["empresa"]][m] = d["entrega"]
    return {"empresas": {e: dict(sorted(s.items())) for e, s in serie.items()},
            "ultimo_comunicado": {e: max(f.values()) if f else None for e, f in fonte.items()}}


# ------------------------------------------------ Petrobras: relatório trimestral
PBR_CVM = "9512"
PBR_LINHAS = [("boe", r"^Produ[çc][ãa]o de [óo]leo, LGN e g[áa]s natural\s*[–-]\s*(Brasil|$)"),
              ("oil", r"^[ÓO]leo e LGN \(mbpd\)"), ("raso", r"^Terra e [áa]guas rasas"),
              ("pos", r"^P[óo]s-sal profundo"), ("pre", r"^Pr[ée]-sal\s+\d"), ("gas", r"^G[áa]s natural \(mboed\)"),
              ("operada", r"^Produ[çc][ãa]o total operada")]


def _pbr(t: str) -> dict:
    """Tabela de E&P do Relatório de Produção e Vendas: colunas tri atual, tri anterior, mesmo tri do
    ano anterior (mil boe/d)."""
    m = re.search(r"VENDAS\W+([1-4])T(\d\d)\b", t[:2000]) or re.search(r"\b([1-4])T(\d\d)\b", t[:2000])
    if not m:
        return {}
    q, a = int(m.group(1)), int(m.group(2))
    tris = [(q, a), ((q - 2) % 4 + 1, a - (q == 1)), (q, a - 1)]
    lin = t.split("\n")
    out = {f"{x}T{y:02d}": {} for x, y in tris}
    for chave, rx in PBR_LINHAS:
        for i, l in enumerate(lin):
            if not re.match(rx, l.strip(), re.I):
                continue
            # números podem estar na mesma linha ou na seguinte (rótulo quebrado)
            for cand in (l, lin[i + 1] if i + 1 < len(lin) else ""):
                v = [_n(x) for x in re.sub(r"\(\d\)", " ", cand).split()]
                v = [x for x in v if x is not None]
                if len(v) >= 3:
                    for (x, y), val in zip(tris, v[:3]):
                        out[f"{x}T{y:02d}"][chave] = val * 1000
                    break
            break
    return {k: d for k, d in out.items() if d.get("boe")}


def petrobras(get, cache: dict) -> dict:
    """{"3T26": {"boe", "oil", "pre", "pos", "raso", "gas", "operada"} (boe/d)}; o relatório mais novo
    prevalece. cache: {"docs": {protocolo: {...}}}."""
    docs = cache.setdefault("docs", {})
    alvo = []
    for ano in range(ANO_INICIO, dt.date.today().year + 1):
        try:
            z = zipfile.ZipFile(io.BytesIO(get(CVM_IPE.format(ano=ano)).content))
        except Exception as e:  # noqa: BLE001
            print(f"IPE {ano} falhou: {e}")
            continue
        for name in z.namelist():
            for r in csv.DictReader(io.StringIO(z.read(name).decode("latin1")), delimiter=";"):
                if r["Codigo_CVM"].lstrip("0") == PBR_CVM and re.search(r"Relat[óo]rio de Produ[çc][ãa]o e Vendas", r["Assunto"] or "", re.I):
                    alvo.append((r["Data_Entrega"], r["Protocolo_Entrega"], r["Link_Download"]))
    lidos = 0
    for entrega, prot, url in sorted(alvo, reverse=True):
        if prot in docs or lidos >= 6:
            continue
        lidos += 1
        try:
            import pdfplumber
            pdf = get(url).content
            with pdfplumber.open(io.BytesIO(pdf)) as p:
                pg = [x.extract_text() or "" for x in p.pages[:14]]
            t = pg[0] + "\n" + next((x for x in pg if re.search(r"Produ[çc][ãa]o total operada \(mboed\)", x, re.I)), "")
            docs[prot] = {"entrega": entrega, "tris": _pbr(t)}
        except Exception as e:  # noqa: BLE001
            print(f"relatório Petrobras {entrega} falhou: {str(e)[:80]}")
    out = {}
    for d in sorted(docs.values(), key=lambda d: d["entrega"]):
        for k, v in d["tris"].items():
            out[k] = {a: round(b) for a, b in v.items()}
    return dict(sorted(out.items(), key=lambda kv: (kv[0][-2:], kv[0][0])))
