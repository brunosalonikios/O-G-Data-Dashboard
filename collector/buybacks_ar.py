"""Recompras da YPF, registradas à mão.

A YPF só comunica recompras à SEC (6-K) e à CNV argentina, em textos livres que o coletor ainda não lê. Um
programa novo da YPF precisa ser incluído aqui. Os números abaixo vêm dos 6-Ks de 04/06 e 12/06/2026.
"""

_URL = "https://www.sec.gov/Archives/edgar/data/904851/000155485526001343/MainDocument.htm"
_DIAS = [("2026-06-08", 75_000, 82_420.63), ("2026-06-09", 80_000, 80_691.18), ("2026-06-10", 85_000, 83_216.14),
         ("2026-06-11", 140_000, 85_066.37), ("2026-06-12", 81_311, 83_844.79)]
_QTD = sum(q for _, q, _ in _DIAS)

PROGRAMAS = [{
    "empresa": "YPF", "ticker": "YPF", "fonte": "SEC", "moeda": "ARS", "yahoo": "YPFD.BA", "ativo": False,
    "ini": "2026-06-04", "fim": None, "encerrado_em": "2026-06-12", "motivo": "concluído",
    "limite": None, "limite_valor": 38_468_000_000, "comprado": _QTD, "volume": 38_437_009_350,
    "preco_medio": 83_321.25, "ultimo_mes": "2026-06", "ultimo_dia": "2026-06-12",
    "meses_sem_leitura": [], "meses_divergentes": [], "formularios": {},
    # 1.237.737 em carteira em 03/06/2026 (6-K) mais o que foi comprado; antes de entregas a funcionários
    "tesouraria": 1_237_737 + _QTD, "capital": 393_312_793, "url": _URL,
    "ops": [{"d": d, "titular": "YPF", "corretora": None, "tipo": "Compra", "classe": "Classe D", "qtd": q,
             "preco": p, "vol": round(q * p), "url": _URL} for d, q, p in reversed(_DIAS)],
}]
