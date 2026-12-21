"""Programas de recompra de ações (buybacks) das empresas de O&G listadas na B3.

Duas fontes, ambas da CVM:
- Fatos relevantes e comunicados (base IPE): abertura do programa (limite de ações, prazo) e encerramento.
- Formulário individual do art. 11 da antiga Instrução CVM 358 (hoje Resolução CVM 44): todo mês, até o dia
  10, a companhia lista cada negócio com as próprias ações, dela e das controladas: dia, corretora,
  quantidade, preço e volume.

Os PDFs lidos ficam em cache pelo protocolo; cada rodada só baixa o que é novo.
"""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor

CVM_IPE = "https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/IPE/DADOS/ipe_cia_aberta_{ano}.zip"
CVM_ITR = "https://dados.cvm.gov.br/dados/CIA_ABERTA/DOC/ITR/DADOS/itr_cia_aberta_{ano}.zip"
ANO_INICIO = 2024
VERSAO = 1            # mude para reler tudo o que está em cache
MAX_DOCS = 60         # por rodada; o site da CVM é instável, o resto entra na próxima
MAX_FALHAS = 8

# código CVM -> (nome, ticker). Quem não tem programa aberto simplesmente não aparece.
EMPRESAS = {
    "9512": ("Petrobras", "PETR4"), "22187": ("PRIO", "PRIO3"), "25291": ("Brava Energia", "BRAV3"),
    "25780": ("PetroReconcavo", "RECV3"), "21237": ("Eneva", "ENEV3"), "25534": ("OceanPact", "OPCT3"),
    "24295": ("Vibra", "VBBR3"), "18465": ("Ultrapar", "UGPA3"), "25917": ("Raízen", "RAIZ4"),
    "19836": ("Cosan", "CSAN3"), "25127": ("Compass", "PASS3"), "4820": ("Braskem", "BRKM5"),
}

MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho", "agosto", "setembro",
         "outubro", "novembro", "dezembro"]
ABRE = re.compile(r"recompra|aquisi[çc][ãa]o de a[çc][õo]es de emiss[ãa]o (?:da )?pr[óo]pria", re.I)
FECHA = re.compile(r"encerramento|conclus[ãa]o|t[ée]rmino", re.I)
# recompra de dívida e OPA não são buyback
FORA = re.compile(r"\bnotas?\b|\bbonds?\b|t[íi]tulos|senior|deb[êe]ntures|oferta|\bOPA\b|cancelamento", re.I)


def _n(t):
    t = (t or "").strip()
    if not re.fullmatch(r"-?\d{1,3}(\.\d{3})*(,\d+)?|-?\d+(,\d+)?", t):
        return None
    return float(t.replace(".", "").replace(",", "."))


def _limpa(t):
    return re.sub(r"\s+", " ", t or "").strip()


# ------------------------------------------------------------ formulário mensal
def ler_formulario(pdf: bytes) -> dict:
    """{"titulares": [{"nome", "ini", "fim", "ops": [...]}]}: saldos de ações e movimentações do mês."""
    import pdfplumber
    tits, cur, estado, col = [], None, None, {}
    with pdfplumber.open(io.BytesIO(pdf)) as p:
        linhas = [r for pg in p.pages for t in pg.extract_tables() if len(t[0]) >= 5 for r in t]
    for r in linhas:
        a = _limpa(r[0])
        if a.startswith("Nome:"):
            cur = {"nome": _limpa(a[5:]), "ini": 0, "fim": 0, "ops": []}
            tits.append(cur)
            estado = None
        elif a.startswith("Saldo Inicial"):
            estado = "ini"
        elif a.startswith("Saldo Final"):
            estado = "fim"
        elif a.startswith("Movimenta"):
            estado = "mov"
        elif a.replace(" ", "").startswith("ValorMobili"):
            tit = [_limpa(x) for x in r]
            if "Dia" in tit:   # o número de colunas muda entre versões do formulário: vale o cabeçalho
                col = {k: next(i for i, x in enumerate(tit) if x.startswith(k))
                       for k in ("Caracter", "Intermedi", "Opera", "Dia", "Quantidade", "Preço", "Volume")}
        elif cur is None or a.startswith(("Denomina", "Qualifica")):
            continue
        elif estado in ("ini", "fim"):
            q = next((v for v in (_n(x) for x in reversed(r[1:])) if v is not None), None)
            if q is not None and re.match(r"A[çc][õo]es|Units", a, re.I):
                cur[estado] += int(q)
        elif estado == "mov" and col and len(r) > col["Volume"]:
            dia, qtd, preco, vol = (_n(r[col[k]]) for k in ("Dia", "Quantidade", "Preço", "Volume"))
            if dia is None or qtd is None:
                continue
            cur["ops"].append({"ativo": a, "classe": _limpa(r[col["Caracter"]]), "corretora": _limpa(r[col["Intermedi"]]),
                               "op": _limpa(r[col["Opera"]]), "dia": int(dia), "qtd": int(qtd),
                               "preco": preco, "vol": vol})
    if not tits:
        raise RuntimeError("formulário sem titular")
    return {"titulares": tits}


# ------------------------------------------------------------ fato relevante
def _data(m):
    d, mes, a = int(m[0]), MESES.index(m[1].lower()) + 1, int(m[2])
    return dt.date(a, mes, d).isoformat()


def _mais_meses(iso, n):
    a, m, d = map(int, iso.split("-"))
    k = a * 12 + m - 1 + n
    a, m = divmod(k, 12)
    for dd in (d, 30, 29, 28):
        try:
            return dt.date(a, m + 1, dd).isoformat()
        except ValueError:
            pass


def ler_programa(texto: str, entrega: str) -> dict:
    """Limite de ações e prazo a partir do texto do fato relevante."""
    t = _limpa(texto)
    rx_data = r"(\d{1,2})[ºo]? de (" + "|".join(MESES) + r") de (20\d\d)"
    limite = None
    for m in re.finditer(r"(?:\bat[ée]|limite de|m[áa]ximo de) (?:o limite de )?(\d{1,3}(?:\.\d{3})+)(?!,)(?! ?%)", t, re.I):
        if re.search(r"R\$ ?$", t[:m.start(1)]):
            continue
        if re.search(r"a[çc][õo]es", t[m.end():m.end() + 260], re.I):
            limite = int(m.group(1).replace(".", ""))
            break
    lim_aq = (dt.date.fromisoformat(entrega) + dt.timedelta(days=60)).isoformat()
    lim_max = _mais_meses(entrega, 20)
    # fim: data futura (2 a 20 meses após a aprovação) mais distante citada no texto
    datas = [_data(m) for m in re.findall(rx_data, t, re.I)]
    fins = [d for d in datas if lim_aq < d <= lim_max]
    fim = max(fins) if fins else None
    m = re.search(r"(?:partir de|entre|in[íi]cio em|iniciando-se em) " + rx_data, t, re.I)
    ini = _data(m.groups()) if m and abs((dt.date.fromisoformat(_data(m.groups())) - dt.date.fromisoformat(entrega)).days) <= 30 else entrega
    prazo_txt = fim is not None
    if not fim:
        m = re.search(r"(\d{1,2}) ?(?:\([^)]*\) ?)?meses", t, re.I)
        if m and int(m.group(1)) <= 18:
            fim = (dt.date.fromisoformat(_mais_meses(ini, int(m.group(1)))) - dt.timedelta(days=1)).isoformat()
    return {"limite": limite, "ini": ini, "fim": fim, "fim_no_texto": prazo_txt}


# ------------------------------------------------------------ corretoras e tipos
CORRETORAS = [("Itaú", r"ita[úu]"), ("BTG Pactual", r"btg"), ("XP", r"\bxp\b"), ("Bradesco", r"bradesco"),
              ("Ágora", r"[áa]gora"), ("Santander", r"santander"), ("Morgan Stanley", r"morgan stanley"),
              ("J.P. Morgan", r"j\.? ?p\.? ?morgan"), ("Citi", r"citi"), ("Safra", r"safra"), ("UBS", r"\bubs"),
              ("Credit Suisse", r"credit suisse"), ("Goldman Sachs", r"goldman"), ("Merrill Lynch", r"merrill|bofa|bank of america"), ("Genial", r"genial")]


def corretora(t):
    t = _limpa(t)
    return next((n for n, rx in CORRETORAS if re.search(rx, t, re.I)), t) or None


TIPOS = [("Empréstimo de ações", r"emprestimo"), ("Cancelamento", r"cancelam"),
         ("Derivativo", r"swap|derivativ|recontra|liquidac"), ("Reorganização societária", r"cisao|incorpora"),
         ("Entrega a executivos", r"plano|programa|stock|remunera|beneficia|exercicio|entrega|transfer"),
         ("Venda", r"venda")]


def tipo_op(o):
    """Categoria da movimentação. O PDF quebra palavras no meio, então compara sem espaços nem acentos."""
    t = unicodedata.normalize("NFD", o["op"].lower())
    t = re.sub(r"[^a-z]", "", t)
    if e_compra(o):
        return "Compra"
    return next((n for n, rx in TIPOS if re.search(rx, t)), _limpa(o["op"]).capitalize())


def saldo_nao_bate(t):
    """Compras do mês que não explicam a variação do saldo (só dá para testar se não houve outra coisa)."""
    if any(not e_compra(o) for o in t["ops"]):
        return False
    return t["ini"] + sum(o["qtd"] for o in t["ops"]) != t["fim"]


def e_compra(o):
    return bool(re.match(r"compra", o["op"], re.I)) and bool(re.match(r"A[çc][õo]es|Units", o["ativo"], re.I)) \
        and o["qtd"] > 0 and (o["preco"] or 0) > 0


def _indice(get):
    out = []
    for ano in range(ANO_INICIO, dt.date.today().year + 1):
        try:
            z = zipfile.ZipFile(io.BytesIO(get(CVM_IPE.format(ano=ano), timeout=60, tries=2).content))
        except Exception as e:  # noqa: BLE001
            if ano == dt.date.today().year and dt.date.today().month == 1:
                print(f"IPE {ano} ainda não publicado: {e}")   # primeiros dias do ano
                continue
            raise
        for name in z.namelist():
            for r in csv.DictReader(io.StringIO(z.read(name).decode("latin1")), delimiter=";"):
                r["cod"] = (r["Codigo_CVM"] or "").lstrip("0")
                if r["cod"] in EMPRESAS:
                    out.append(r)
    return out


def _capital(get, cache, cnpj):
    """{código CVM: {data-base: total de ações}} dos ITRs, relido uma vez por semana."""
    c = cache.get("capital") or {}
    hoje = dt.date.today()
    if c.get("em", "") > (hoje - dt.timedelta(days=7)).isoformat():
        return c["total"]
    total = c.get("total", {})
    for ano in (hoje.year, hoje.year - 1):   # até maio ainda não há ITR do ano corrente
        nome = f"itr_cia_aberta_composicao_capital_{ano}.csv"
        try:
            z = zipfile.ZipFile(io.BytesIO(get(CVM_ITR.format(ano=ano), timeout=90, tries=2).content))
            linhas = list(csv.DictReader(io.StringIO(z.read(nome).decode("latin1")), delimiter=";"))
        except Exception as e:  # noqa: BLE001
            print(f"ITR {ano} falhou: {str(e)[:80]}")
            continue
        for r in sorted(linhas, key=lambda r: int(r["VERSAO"])):
            cod, q = cnpj.get(r["CNPJ_CIA"]), int(r["QT_ACAO_TOTAL_CAP_INTEGR"] or 0)
            if cod and q:   # algumas empresas informam em milhares; todas aqui têm mais de 20 milhões de ações
                total.setdefault(cod, {})[r["DT_REFER"]] = q * 1000 if q < 20_000_000 else q
        cache["capital"] = {"em": hoje.isoformat(), "total": total}
    return total


def _capital_em(serie, mes):
    """Total de ações no último trimestre publicado até o mês (ou o primeiro disponível)."""
    antes = [d for d in sorted(serie) if d[:7] <= mes]
    return serie[antes[-1]] if antes else serie[min(serie)] if serie else None


def _baixa(get, url):
    pdf = get(url, timeout=45, tries=2).content
    if not pdf.startswith(b"%PDF"):
        raise RuntimeError("não é PDF")
    return pdf


def build(get, cache: dict, max_docs: int = MAX_DOCS) -> dict:
    """cache: {"v", "forms": {protocolo: {...}}, "progs": {protocolo: {...}}}."""
    if cache.get("v") != VERSAO:
        cache.clear()
        cache["v"] = VERSAO
    forms, progs = cache.setdefault("forms", {}), cache.setdefault("progs", {})
    idx = _indice(get)
    capital = _capital(get, cache, {r["CNPJ_Companhia"]: r["cod"] for r in idx})

    # ---- documentos a ler
    abre, fecha, form = [], {}, {}
    for r in idx:
        cat, ass = r["Categoria"] or "", r["Assunto"] or ""
        if (r["Tipo"] or "").startswith("Posição Individual"):
            k = (r["cod"], r["Data_Referencia"][:7])
            if k not in form or int(r["Versao"]) > int(form[k]["Versao"]):   # reapresentação substitui
                form[k] = r
        elif cat.startswith(("Fato Relevante", "Comunicado")) and ABRE.search(ass) and not FORA.search(ass):
            if FECHA.search(ass):
                fecha.setdefault(r["cod"], []).append((r["Data_Entrega"], r["Link_Download"]))
            elif cat.startswith("Fato"):
                abre.append(r)

    fila = [("prog", r) for r in sorted(abre, key=lambda r: r["Data_Entrega"], reverse=True)
            if r["Protocolo_Entrega"] not in progs]
    falhas = 0

    def le(item):
        tipo, r = item
        try:
            pdf = _baixa(get, r["Link_Download"])
            if tipo == "form":
                return tipo, r, ler_formulario(pdf), None
            import pdfplumber
            with pdfplumber.open(io.BytesIO(pdf)) as p:
                txt = "\n".join((pg.extract_text() or "") for pg in p.pages[:6])
            return tipo, r, ler_programa(txt, r["Data_Entrega"]), None
        except Exception as e:  # noqa: BLE001
            return tipo, r, None, str(e)[:80]

    def processa(lote):
        nonlocal falhas
        for i in range(0, len(lote), 6):
            if falhas >= MAX_FALHAS:
                break
            with ThreadPoolExecutor(3) as ex:
                for tipo, r, d, erro in ex.map(le, lote[i:i + 6]):
                    if erro:
                        falhas += 1
                        print(f"buyback {EMPRESAS[r['cod']][0]} {tipo} {r['Data_Referencia'][:7]} falhou: {erro}")
                    elif tipo == "form":
                        forms[r["Protocolo_Entrega"]] = d
                    else:
                        progs[r["Protocolo_Entrega"]] = {**d, "entrega": r["Data_Entrega"]}

    hoje = dt.date.today().isoformat()
    corte = _mais_meses(hoje, -12)
    processa(fila)
    # formulários: só dos meses cobertos por programas que ainda aparecem na página
    janela = {}
    for r in abre:
        p = progs.get(r["Protocolo_Entrega"])
        if p and (p["fim"] or hoje) >= corte:
            janela[r["cod"]] = min(janela.get(r["cod"], "9999"), p["ini"][:7])
    fila = [("form", r) for (cod, mes), r in sorted(form.items(), key=lambda kv: kv[0][1], reverse=True)
            if cod in janela and mes >= janela[cod] and r["Protocolo_Entrega"] not in forms]
    processa(fila[:max_docs])

    # ---- monta os programas de cada empresa
    out = []
    for cod, (nome, ticker) in EMPRESAS.items():
        ps = sorted((r for r in abre if r["cod"] == cod and r["Protocolo_Entrega"] in progs),
                    key=lambda r: r["Data_Entrega"])
        meses = sorted((k[1], r) for k, r in form.items() if k[0] == cod)
        for i, r in enumerate(ps):
            p = progs[r["Protocolo_Entrega"]]
            ini, fim = p["ini"], p["fim"]
            enc = next((f for f in sorted(fecha.get(cod, [])) if f[0] >= ini
                        and (i + 1 >= len(ps) or f[0] <= ps[i + 1]["Data_Entrega"])), None)
            fim_real, motivo = None, None
            if enc:
                fim_real, motivo = enc[0], "encerrado pela empresa"
            elif i + 1 < len(ps):
                prox = progs[ps[i + 1]["Protocolo_Entrega"]]["ini"]
                fim_real, motivo = (fim, "prazo vencido") if fim and fim < prox else (prox, "substituído por um novo programa")
            elif fim and fim < hoje:
                fim_real, motivo = fim, "prazo vencido"
            if fim_real and fim_real < corte:
                continue
            ate = fim_real or hoje
            ops, faltam, difs, urls, ult = [], [], [], {}, None
            for mes, fr in meses:
                if mes < ini[:7] or mes > ate[:7]:
                    continue
                f = forms.get(fr["Protocolo_Entrega"])
                if not f:
                    faltam.append(mes)
                    continue
                ult = mes
                urls[mes] = fr["Link_Download"]
                for t in f["titulares"]:
                    if saldo_nao_bate(t) and mes not in difs:
                        difs.append(mes)
                        print(f"buyback {nome} {mes}: saldo de {t['nome']} não bate com as compras lidas")
                    for o in t["ops"]:
                        d = f"{mes}-{o['dia']:02d}"
                        # no dia da troca de programa a operação fica só no programa novo
                        if d < ini or d > ate or (fim_real and motivo.startswith("subst") and d >= ate):
                            continue
                        ops.append({"d": d, "titular": t["nome"], "corretora": corretora(o["corretora"]),
                                    "tipo": tipo_op(o), "classe": o["classe"], "qtd": o["qtd"],
                                    "preco": o["preco"], "vol": o["vol"]})
            ops.sort(key=lambda o: o["d"], reverse=True)
            compras = [o for o in ops if o["tipo"] == "Compra"]
            qtd = sum(o["qtd"] for o in compras)
            vol = sum(o["vol"] or o["qtd"] * o["preco"] for o in compras)
            tes = None
            if ult:
                f = forms[form[(cod, ult)]["Protocolo_Entrega"]]
                tes = sum(t["fim"] for t in f["titulares"])
            out.append({
                "empresa": nome, "ticker": ticker, "ativo": fim_real is None, "ini": ini, "fim": fim,
                "encerrado_em": fim_real, "motivo": motivo, "limite": p["limite"], "comprado": qtd,
                "volume": round(vol, 2), "preco_medio": round(vol / qtd, 4) if qtd else None,
                "ultimo_mes": ult, "meses_sem_leitura": faltam, "meses_divergentes": difs, "formularios": urls, "tesouraria": tes,
                "fonte": "CVM", "moeda": "BRL", "yahoo": ticker + ".SA",
                "capital": _capital_em(capital.get(cod, {}), ult) if ult else None,
                "url": r["Link_Download"], "ops": ops})
    if not out:
        raise RuntimeError("nenhum programa de recompra encontrado")
    out.sort(key=lambda p: (not p["ativo"], -(p["volume"] or 0)))
    return {"programas": out, "pendentes": sum(len(p["meses_sem_leitura"]) for p in out) + falhas,
            "monitoradas": [n for n, _ in EMPRESAS.values()]}
