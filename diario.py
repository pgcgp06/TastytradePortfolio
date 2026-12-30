#!/usr/bin/env python3
"""Diário de trades: histórico em SQLite, transações da tastytrade e livro.

Usado pelo tastytrade_portfolio.py em cada execução e, à mão, para notas:

    python3 diario.py listar                          trades abertos no livro
    python3 diario.py nota 219 --entrada "IVR alto, suporte"
    python3 diario.py nota 219 --saida "50% do crédito"
    python3 diario.py nota 65 --ano 2025 --saida "..."
    python3 diario.py exportar                        reescreve diario_trades.csv

A base de dados fica fora do OneDrive (ver db_path): um SQLite aberto numa
pasta sincronizada pode corromper-se. O Trading_book.xlsx é SÓ LIDO - quem o
atualiza é a rotina do livro. Só biblioteca padrão, nada para instalar.
"""

import argparse
import csv
import json
import math
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
CSV_EXPORT = SCRIPT_DIR / "diario_trades.csv"
BOOK_DEFAULT = SCRIPT_DIR.parent / "Trading_book.xlsx"
BOOK_FIRST_YEAR = 2024   # as folhas anteriores têm outra estrutura de colunas
HISTORY_START = 2018     # primeiro ano pedido à API na primeira importação
EPS = 1e-6

# $ por ponto, por raiz do contrato. Usado quando a API não devolve multiplicador.
FUTURE_MULT = {
    "/MCL": 100, "/CL": 1000, "/QM": 500, "/MNG": 1000, "/NG": 10000,
    "/MES": 5, "/ES": 50, "/MNQ": 2, "/NQ": 20, "/M2K": 5, "/RTY": 50,
    "/MYM": 0.5, "/YM": 5, "/MGC": 10, "/GC": 100, "/SIL": 1000, "/SI": 5000,
    "/HG": 25000, "/ZC": 50, "/ZS": 50, "/ZW": 50, "/ZM": 100, "/ZL": 600,
    "/ZB": 1000, "/ZN": 1000, "/ZF": 1000, "/ZT": 2000, "/UB": 1000,
    "/6E": 125000, "/6J": 12500000, "/6B": 62500, "/6A": 100000,
    "/6C": 100000, "/6S": 125000, "/6M": 500000,
}


def app_dir():
    """Pasta por utilizador, fora do repositório e do OneDrive."""
    if os.environ.get("LOCALAPPDATA"):
        base = Path(os.environ["LOCALAPPDATA"])
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "TastytradePortfolio"


def db_path():
    return app_dir() / "diario.sqlite3"


def num(v):
    """float, ou None se não for um número finito ("NaN" incluído)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def future_root(underlying):
    """'/MCLQ6' -> '/MCL' (tira o código de mês e ano)."""
    if not underlying or not underlying.startswith("/"):
        return underlying
    return re.sub(r"[FGHJKMNQUVXZ]\d{1,2}$", "", underlying)


# ── Base de dados ───────────────────────────────────────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS execucoes (
  id INTEGER PRIMARY KEY, quando TEXT NOT NULL, conta TEXT NOT NULL,
  net_liq REAL, option_bp REAL, stock_bp REAL, vx REAL, posicoes TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ivr_diario (
  dia TEXT NOT NULL, simbolo TEXT NOT NULL, ivr REAL, preco REAL,
  PRIMARY KEY (dia, simbolo));
CREATE TABLE IF NOT EXISTS transacoes (
  id INTEGER PRIMARY KEY, conta TEXT NOT NULL, executada TEXT NOT NULL,
  dados TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_trans ON transacoes (conta, executada);
CREATE TABLE IF NOT EXISTS importacoes (
  conta TEXT PRIMARY KEY, ate TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS notas (
  chave TEXT NOT NULL, tipo TEXT NOT NULL, texto TEXT NOT NULL, quando TEXT NOT NULL,
  PRIMARY KEY (chave, tipo));
"""


def connect(path=None):
    path = Path(path) if path else db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    return con


def save_run(con, account, payload, ivrs):
    """Um registo por execução, mais o IVR do dia (serve de IVR de entrada)."""
    with con:
        con.execute(
            "INSERT INTO execucoes (quando, conta, net_liq, option_bp, stock_bp, vx, posicoes)"
            " VALUES (?,?,?,?,?,?,?)",
            (payload["fetchedAt"], account, payload["netLiq"], payload["optionBp"],
             payload["stockBp"], payload["vix"], json.dumps(payload["data"]["positions"])))
        con.executemany(
            "INSERT OR REPLACE INTO ivr_diario VALUES (?,?,?,?)",
            [(payload["asOf"], s, v.get("ivr"), v.get("price")) for s, v in ivrs.items()
             if v.get("ivr") is not None])


# ── Importar transações ─────────────────────────────────────────────────────

def _fetch_range(api, token, account, start, end):
    offset = 0
    while True:
        resp = api("GET", f"/accounts/{account}/transactions?start-date={start}&end-date={end}"
                          f"&per-page=1000&page-offset={offset}&sort=Asc", token=token)
        items = [t for t in (resp.get("data") or {}).get("items") or [] if isinstance(t, dict)]
        yield from items
        pages = (resp.get("pagination") or {}).get("total-pages")
        offset += 1
        # Sem bloco de paginação, uma página curta é a última.
        if not items or (offset >= pages if pages is not None else len(items) < 1000):
            return


def import_transactions(con, api, token, account, today=None):
    """Importa o que falta. Repete os últimos 10 dias para apanhar correções;
    o id da transação é a chave, por isso nada fica duplicado."""
    today = today or date.today()
    row = con.execute("SELECT ate FROM importacoes WHERE conta=?", (account,)).fetchone()
    first = (date.fromisoformat(row[0]) - timedelta(days=10)) if row else date(HISTORY_START, 1, 1)
    novas = 0
    start = first
    while start <= today:
        end = min(date(start.year, 12, 31), today)
        batch = [(int(t["id"]), account, t.get("executed-at") or t.get("transaction-date") or "",
                  json.dumps(t)) for t in _fetch_range(api, token, account, start, end)
                 if t.get("id") is not None]
        with con:  # cada ano fica gravado, mesmo que um seguinte falhe
            before = con.execute("SELECT COUNT(*) FROM transacoes").fetchone()[0]
            if batch:  # o que a corretora entretanto retirou ou substituiu também sai daqui
                con.execute("DELETE FROM transacoes WHERE conta=? AND substr(executada,1,10)>?"
                            " AND substr(executada,1,10)<=?", (account, start.isoformat(), end.isoformat()))
            con.executemany("INSERT OR REPLACE INTO transacoes VALUES (?,?,?,?)", batch)
            novas += con.execute("SELECT COUNT(*) FROM transacoes").fetchone()[0] - before
            con.execute("INSERT OR REPLACE INTO importacoes VALUES (?,?)", (account, end.isoformat()))
        start = end + timedelta(days=1)
    return novas


# ── Transações -> trades ────────────────────────────────────────────────────

def parse_option(symbol):
    """(vencimento, 'Put'|'Call', strike) de um símbolo OCC ou de opção de futuro."""
    tail = (symbol or "").split()[-1:] or [""]
    m = re.match(r"^(\d{6})([CP])(\d{8})$", tail[0])
    if m and not symbol.startswith("./"):
        strike = int(m.group(3)) / 1000.0
    else:
        # A tastytrade escreve './MESM7MS2EK7270514P5000', às vezes com espaço antes da data.
        m = re.search(r"(\d{6})([CP])(\d+(?:\.\d+)?)$", tail[0])
        if not m:
            return None
        strike = float(m.group(3))
    d = m.group(1)
    return (f"20{d[:2]}-{d[2:4]}-{d[4:]}", "Call" if m.group(2) == "C" else "Put", strike)


def signed(tx, field):
    """Valor com sinal: crédito +, débito -."""
    v = abs(num(tx.get(field)) or 0.0)
    return -v if tx.get(field + "-effect") == "Debit" else v


FEES = ("commission", "clearing-fees", "regulatory-fees", "proprietary-index-option-fees",
        "other-charge")
REMOVALS = ("expiration", "assignment", "exercise")
CORPORATE = ("split", "symbol change", "merger", "spinoff", "spin off", "acquisition")


def local_day(iso):
    """Dia local (o do livro) de um instante da API, que vem em UTC."""
    m = re.match(r"^(\d{4}-\d\d-\d\d)T(\d\d:\d\d)(?::\d\d(?:\.\d+)?)?(Z|[+-]\d\d:?\d\d)$", iso or "")
    if not m:
        return (iso or "")[:10]
    off = "+0000" if m.group(3) == "Z" else m.group(3).replace(":", "")
    return datetime.strptime(f"{m.group(1)} {m.group(2)} {off}", "%Y-%m-%d %H:%M %z").astimezone().date().isoformat()


def infer_strategy(legs):
    """Nome da estratégia com o vocabulário do Trading_book."""
    opts = [l for l in legs if l["tipo"] in ("Put", "Call")]
    if opts and len(opts) < len(legs):  # ações e opções na mesma ordem
        qtd = sum(l["qtd"] for l in legs if l["tipo"] == "Stock")
        if qtd > 0 and all(l["tipo"] == "Call" and l["qtd"] < 0 for l in opts):
            return "Covered Call"
        return "Outro"
    if not opts:
        return "Futuro" if any(l["tipo"] == "Futuro" for l in legs) else "Stock"
    agg = defaultdict(float)
    for l in opts:
        agg[(l["vencimento"], l["tipo"], l["strike"])] += l["qtd"]
    o = [(v, t, s, q) for (v, t, s), q in agg.items() if abs(q) > EPS]
    if not o:
        return "Outro"
    if len({v for v, *_ in o}) > 1:
        tipos = [[(s, q) for _, t, s, q in o if t == k] for k in ("Put", "Call")]
        if all(len(x) == 2 and x[0][1] * x[1][1] < 0 for x in tipos):  # duplo
            return "Calendar" if all(x[0][0] == x[1][0] for x in tipos) else "Diagonal"
        if len({t for _, t, _, _ in o}) > 1 or len({q > 0 for *_, q in o}) == 1:
            return "Outro"
        same = len({s for _, _, s, _ in o}) == 1
        return "Calendar" if same else "Diagonal"
    puts, calls = sorted(x[2:] for x in o if x[1] == "Put"), sorted(x[2:] for x in o if x[1] == "Call")
    if len(o) == 1:
        return o[0][1]
    if len(o) == 2:
        (s1, q1), (s2, q2) = o[0][2:], o[1][2:]
        if puts and calls:
            if q1 * q2 < 0:
                return "Sintético"
            return "Straddle" if s1 == s2 else "Strangle"
        if q1 * q2 > 0:
            return o[0][1]
        return "Spread" if abs(q1 + q2) < EPS else "Ratio Spread"
    if len(o) == 3:
        side = puts or calls
        if len(side) == 3:
            return "BWB" if side[1][1] * side[0][1] < 0 and side[1][1] * side[2][1] < 0 else "Outro"
        return "Jade Lizard" if all(any(q < 0 for _, q in x) for x in (puts, calls)) else "Outro"
    if len(o) == 4 and len(puts) == 2 and len(calls) == 2:
        return "Iron Condor"
    return "Outro"


def _curto(sym):
    o = parse_option(sym)
    return f"{o[1]} {o[2]:g}" if o else sym


def _preco(price, value, qty, tx):
    """Preço como no livro: valor/100 nas opções (também nas de futuros)."""
    p = abs(value) / qty / 100 if "Option" in (tx.get("instrument-type") or "") else price
    return "?" if p is None else f"{p:.6g}"


def build_trades(txs):
    """Liga aberturas a fechos (FIFO por símbolo) e calcula o P&L realizado.

    Cada ordem de abertura é um trade; os fechos podem vir de várias ordens.
    Devolve (trades, avisos). Fechos sem abertura conhecida nunca são adivinhados:
    entram nos avisos.
    """
    trades, lots, avisos = {}, defaultdict(list), []

    def cash(tx):
        fees = sum(signed(tx, f) for f in FEES)
        inst = tx.get("instrument-type") or ""
        return (0.0 if inst == "Future" else signed(tx, "value")), fees

    def close(sym, direction, qty, value, fees, price, when, tx, reason):
        """Fecha até qty contratos cujo sinal aberto é `direction`. Devolve o que sobra."""
        left = qty
        for lot in lots[sym]:
            if left <= EPS:
                break
            if lot["qtd"] * direction <= 0:
                continue
            take = min(left, abs(lot["qtd"]))
            share = take / qty
            t = trades[lot["trade"]]
            pnl = value * share + fees * share + lot["unit_cash"] * take
            if (lot["mult"] and price is None) or lot["sem_pnl"]:
                t["_sem_pnl"] = True
            if lot["mult"]:  # futuro: o dinheiro passa por mark-to-market, conta a diferença de preço
                pnl += ((price or 0) - lot["price"]) * lot["mult"] * take * direction
            t["pnl"] += pnl
            t["_mov"].append(f"{local_day(when)} {reason} {take:g} {_curto(sym)} a {_preco(price, value, qty, tx)}")
            t["_saida"].append(reason)
            t["_fecho"] = max(t["_fecho"] or when, when)
            lot["qtd"] -= take * direction
            left -= take
        lots[sym] = [l for l in lots[sym] if abs(l["qtd"]) > EPS]
        return left

    def open_(sym, qty, value, fees, price, when, tx, sem_pnl=False):
        inst = tx.get("instrument-type") or ""
        # Nos futuros o underlying-symbol é só a raiz ('/MES'); o contrato está no símbolo.
        und = sym if inst == "Future" else tx.get("underlying-symbol") or sym
        order = tx.get("order-id")
        key = f"T{order}" if order else f"X{tx['id']}"
        key += f":{und}"
        opt = parse_option(sym) if "Option" in inst else None
        if "Option" in inst and not opt:
            avisos.append(f"{when[:10]} {sym}: símbolo de opção não reconhecido")
            return
        mult = None
        if inst == "Future":
            mult = FUTURE_MULT.get(future_root(und if und.startswith("/") else sym))
            if mult is None:
                avisos.append(f"{when[:10]} {sym}: multiplicador desconhecido, P&L não calculado")
                return
        t = trades.setdefault(key, {
            "chave": key, "simbolo": und, "aberto": when, "pernas": [], "pnl": 0.0,
            "credito": 0.0, "_saida": [], "_fecho": None, "_ordem": order, "_sem_pnl": False, "_ajuste": sem_pnl, "_mov": []})
        t["_sem_pnl"] = t["_sem_pnl"] or sem_pnl
        t["aberto"] = min(t["aberto"], when)
        tipo = opt[1] if opt else ("Futuro" if inst == "Future" else "Stock")
        q = abs(qty)
        # Preço por unidade como no livro: valor/100 nas opções (também nas de futuros).
        unit = abs(value) / q / 100 if opt else (price or 0)
        t["pernas"].append({"simbolo": sym, "tipo": tipo, "strike": opt[2] if opt else None,
                            "vencimento": opt[0] if opt else None, "qtd": qty, "preco": unit})
        t["credito"] += value
        t["_mov"].append(f"{local_day(when)} {'Compra' if qty > 0 else 'Venda'} {q:g} {_curto(sym)} a {_preco(price, value, q, tx)}")
        lots[sym].append({"trade": key, "qtd": qty, "unit_cash": (value + fees) / q,
                          "price": price or 0, "mult": mult,
                          "sem_pnl": sem_pnl or (mult is not None and price is None)})

    # Uma transação anulada e a que a anula não contam.
    ids = {tx["id"] for tx in txs}
    void = {i for tx in txs if tx.get("reverses-id") in ids for i in (tx["id"], tx["reverses-id"])}
    txs = [tx for tx in txs if tx["id"] not in void]

    first_id = {}
    for tx in txs:
        k = tx.get("order-id") or tx["id"]
        first_id[k] = min(first_id.get(k, int(tx["id"])), int(tx["id"]))

    def order_key(tx):
        # À mesma hora vale a ordem de chegada; dentro de uma ordem que fecha e abre
        # (roll), o fecho vem primeiro.
        return (tx.get("executed-at") or tx.get("transaction-date") or "",
                first_id[tx.get("order-id") or tx["id"]], "Open" in (tx.get("action") or ""), int(tx["id"]))

    closing_orders = set()
    for tx in sorted(txs, key=order_key):
        ttype, sub = tx.get("transaction-type") or "", (tx.get("transaction-sub-type") or "")
        sym, qty = tx.get("symbol"), abs(num(tx.get("quantity")) or 0)
        if ttype not in ("Trade", "Receive Deliver") or not sym or qty <= EPS:
            continue
        when = tx.get("executed-at") or tx.get("transaction-date") or ""
        if not re.match(r"^\d{4}-\d\d-\d\d", when):
            avisos.append(f"{date.today().isoformat()} {sym}: transação {tx['id']} sem data, ignorada")
            continue
        action, price = (tx.get("action") or ""), num(tx.get("price"))
        value, fees = cash(tx)
        inst = tx.get("instrument-type") or ""

        if ttype == "Receive Deliver" and any(k in sub.lower() for k in CORPORATE):
            # Split, fusão ou mudança de símbolo: a quantidade e o custo mudam e a API não
            # diz como. Segue a posição, mas sem P&L: um número errado é pior que nenhum.
            avisos.append(f"{when[:10]} {sym}: {sub}. P&L destas posições não calculado, confirmar à mão")
            if action.startswith(("Buy", "Sell")):
                sign = 1 if action.startswith("Buy") else -1
                if action.endswith("to Open"):
                    open_(sym, sign * qty, 0, 0, price, when, tx, sem_pnl=True)
                else:
                    for lot in lots[sym]:
                        lot["sem_pnl"] = True
                    close(sym, -sign, qty, 0, 0, price, when, tx, sub)
            else:
                for lot in lots[sym]:
                    lot["sem_pnl"] = True
                    trades[lot["trade"]]["_sem_pnl"] = True
            continue

        if "Option" in inst and any(k in sub.lower() for k in REMOVALS):
            # A opção desaparece da conta; se houver ações, chegam noutra transação.
            held = sum(l["qtd"] for l in lots[sym])
            if abs(held) <= EPS:
                avisos.append(f"{when[:10]} {sym}: {sub} sem abertura conhecida")
                continue
            left = close(sym, 1 if held > 0 else -1, qty, value, fees, 0, when, tx, sub)
            if left > EPS:
                avisos.append(f"{when[:10]} {sym}: {sub} de {left:g} contrato(s) a mais")
            continue

        text = action or sub
        if text.startswith("Buy"):
            sign = 1
        elif text.startswith("Sell"):
            sign = -1
        else:
            avisos.append(f"{when[:10]} {sym}: {sub or ttype} não tratado, confirmar à mão")
            continue
        if text.endswith("to Open"):
            open_(sym, sign * qty, value, fees, price, when, tx)
            continue
        # "to Close", ou "Buy"/"Sell" simples (futuros): fecha primeiro o que houver.
        left = close(sym, -sign, qty, value, fees, price, when, tx, "Fecho")
        if left < qty - EPS and tx.get("order-id"):
            closing_orders.add(tx["order-id"])
        if left > EPS:
            if text.endswith("to Close"):
                avisos.append(f"{when[:10]} {sym}: fecho de {left:g} sem abertura conhecida")
            else:
                f = left / qty
                open_(sym, sign * left, value * f, fees * f, price, when, tx)

    still = defaultdict(float)
    for ls in lots.values():
        for l in ls:
            still[l["trade"]] += abs(l["qtd"])
    out = []
    for t in trades.values():
        aberto = still.get(t["chave"], 0) > EPS
        out.append({
            "chave": t["chave"], "simbolo": t["simbolo"], "estrategia": infer_strategy(t["pernas"]),
            "aberto": local_day(t["aberto"]), "fechado": None if aberto or not t["_fecho"] else local_day(t["_fecho"]),
            "parcial": aberto and bool(t["_saida"]), "pnl": None if t["_sem_pnl"] else round(t["pnl"], 2),
            "credito": round(t["credito"], 2), "pernas": t["pernas"],
            "mov": t["_mov"], "roll": t["_ordem"] in closing_orders,
            # Aberto ou fechado por um split, fusão ou mudança de símbolo.
            "ajuste": t["_ajuste"] or any(k in r.lower() for r in t["_saida"] for k in CORPORATE),
            "saida": None if aberto or not t["_saida"] else Counter(t["_saida"]).most_common(1)[0][0],
        })
    out.sort(key=lambda t: (t["aberto"], t["chave"]))
    return out, avisos


def load_trades(con, account):
    txs = [json.loads(d) for (d,) in con.execute(
        "SELECT dados FROM transacoes WHERE conta=? ORDER BY executada, id", (account,))]
    return build_trades(txs)


def attach_ivr(con, trades):
    """IVR registado no dia da abertura (ou na véspera útil, até 4 dias)."""
    for t in trades:
        d = date.fromisoformat(t["aberto"])
        row = con.execute(
            "SELECT ivr FROM ivr_diario WHERE simbolo=? AND dia<=? AND dia>=? ORDER BY dia DESC LIMIT 1",
            (t["simbolo"], d.isoformat(), (d - timedelta(days=4)).isoformat())).fetchone()
        t["ivr"] = row[0] if row else None


# ── Livro (Trading_book.xlsx, só leitura) ───────────────────────────────────

_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


_TOK = re.compile(r'\s*(?:(\d+\.?\d*(?:[eE][+-]?\d+)?|\.\d+)|"((?:[^"]|"")*)"|(\$?[A-Z]{1,3}\$?\d+)(?::(\$?[A-Z]{1,3}\$?\d+))?'
                  r'|([A-Z]+)(?=\()|(<>|<=|>=|[-+*/^=<>(),]))')


class Formulas:
    """Calcula as fórmulas simples do livro (IF, SUM, ABS, LEFT e contas).

    Quando o livro é gravado por um programa e não pelo Excel, as fórmulas ficam sem
    valor guardado. Calculá-las dá o mesmo que abrir o ficheiro no Excel. O que não
    souber calcular fica None: nunca um número inventado.
    """

    def __init__(self, rows, formulas):
        self.rows, self.formulas = rows, formulas

    def cell(self, ref):
        m = re.match(r"([A-Z]+)(\d+)", ref.replace("$", ""))
        col = 0
        for ch in m.group(1):
            col = col * 26 + ord(ch) - 64
        return self.value(int(m.group(2)) - 1, col - 1)

    def value(self, r, c):
        if (r, c) in self.formulas:
            text = self.formulas.pop((r, c))  # sai já: uma referência circular dá None
            try:
                self._set(r, c, self._eval(text))
            except (ValueError, TypeError, ZeroDivisionError, IndexError, OverflowError, RecursionError):
                pass
        row = self.rows[r] if r < len(self.rows) else []
        return row[c] if c < len(row) else None

    def _set(self, r, c, v):
        row = self.rows[r]
        row += [None] * (c + 1 - len(row))
        row[c] = v

    def _eval(self, text):
        toks, pos = [], 0
        while pos < len(text.rstrip()):
            m = _TOK.match(text, pos)
            if not m:
                raise ValueError(text)
            n, s, a, b, f, op = m.groups()
            toks.append(("n", float(n)) if n is not None else ("s", s.replace('""', '"')) if s is not None
                        else ("r", (a, b)) if b else ("c", a) if a else ("f", f) if f else ("o", op))
            pos = m.end()
        at = [0]

        def peek():
            return toks[at[0]] if at[0] < len(toks) else (None, None)

        def take(op=None):
            t = toks[at[0]]
            if op and t != ("o", op):
                raise ValueError(text)
            at[0] += 1
            return t

        def number(v):
            if v is None:
                return 0.0
            if isinstance(v, str):
                raise ValueError(v)
            return float(v)

        # Um erro (dividir por célula vazia) é um valor, como no Excel: só conta se o
        # resultado depender dele. As fórmulas do livro têm-no no ramo que o IF não usa.
        def safe(fn, *args):
            for a in args:
                if isinstance(a, Exception):
                    return a
            try:
                return fn(*args)
            except (ZeroDivisionError, ValueError) as e:
                return e

        def binary(sub, ops):
            def run():
                v = sub()
                while peek()[0] == "o" and peek()[1] in ops:
                    v = safe(ops[take()[1]], v, sub())
                return v
            return run

        def atom():
            kind, v = take()
            if kind in "ns":
                return v
            if kind == "c":
                return self.cell(v)
            if kind == "o" and v in "+-":
                return safe(lambda x: -number(x) if v == "-" else number(x), atom())
            if kind == "o" and v == "(":
                x = compare()
                take(")")
                return x
            if kind == "f":
                take("(")
                args = []
                while peek() != ("o", ")"):
                    if peek()[0] == "r":
                        a, b = take()[1]
                        (c1, r1), (c2, r2) = (re.match(r"([A-Z]+)(\d+)", x.replace("$", "")).groups() for x in (a, b))
                        idx = [0, 0]
                        for i, letters in enumerate((c1, c2)):
                            for ch in letters:
                                idx[i] = idx[i] * 26 + ord(ch) - 64
                        args.append([self.value(r, c) for r in range(int(r1) - 1, int(r2)) for c in range(idx[0] - 1, idx[1])])
                    else:
                        args.append(compare())
                    if peek() == ("o", ","):
                        take()
                take(")")
                if v == "SUM":
                    flat = [x for a in args for x in (a if isinstance(a, list) else [a])]
                    for x in flat:
                        if isinstance(x, Exception):
                            return x
                    return sum(float(x) for x in flat if isinstance(x, (int, float)))
                if v == "ABS":
                    return safe(lambda x: abs(number(x)), args[0])
                if v == "LEFT":
                    return str(args[0] if args[0] is not None else "")[:int(args[1]) if len(args) > 1 else 1]
                if v == "IF":
                    if isinstance(args[0], Exception):
                        return args[0]
                    return args[1] if args[0] else args[2] if len(args) > 2 else False
            raise ValueError(text)

        def same(a, b):
            if a is None or b is None:
                a, b = (x if x is not None else ("" if isinstance(y, str) else 0.0) for x, y in ((a, b), (b, a)))
            return a.lower() == b.lower() if isinstance(a, str) and isinstance(b, str) else a == b

        mul = binary(atom, {"*": lambda a, b: number(a) * number(b), "/": lambda a, b: number(a) / number(b)})
        add = binary(mul, {"+": lambda a, b: number(a) + number(b), "-": lambda a, b: number(a) - number(b)})
        compare = binary(add, {"=": same, "<>": lambda a, b: not same(a, b),
                               ">": lambda a, b: number(a) > number(b), "<": lambda a, b: number(a) < number(b),
                               ">=": lambda a, b: number(a) >= number(b), "<=": lambda a, b: number(a) <= number(b)})
        out = compare()
        if at[0] != len(toks) or isinstance(out, Exception):
            raise ValueError(text)
        return out


def xlsx_sheets(path, wanted):
    """{nome: linhas} com os valores das folhas pedidas; cada linha é uma lista e a
    posição na lista é o número da linha no Excel menos um.

    Um .xlsx é um zip de XML: chega a biblioteca padrão. Datas vêm como número de
    série do Excel; fórmulas, com o valor guardado ou, se faltar, calculado aqui.
    """
    with zipfile.ZipFile(path) as z:
        texts = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.parse(z.open("xl/sharedStrings.xml")).getroot():
                texts.append("".join(t.text or "" for r in si if r.tag != _NS + "rPh" for t in r.iter(_NS + "t")))
        targets = {r.get("Id"): r.get("Target") for r in ET.parse(z.open("xl/_rels/workbook.xml.rels")).getroot()}
        out = {}
        for s in ET.parse(z.open("xl/workbook.xml")).getroot().iter(_NS + "sheet"):
            if not wanted(s.get("name")):
                continue
            t = targets[s.get(_REL)]
            rows, formulas = out.setdefault(s.get("name"), []), {}
            for _, el in ET.iterparse(z.open(t.lstrip("/") if t.startswith("/") else "xl/" + t)):
                if el.tag != _NS + "row":
                    continue
                row = []
                for i, c in enumerate(el.iter(_NS + "c")):
                    col = 0
                    for ch in re.match(r"[A-Z]*", c.get("r") or "").group():
                        col = col * 26 + ord(ch) - 64
                    col = col - 1 if col else i
                    row += [None] * (col + 1 - len(row))
                    v, kind, f = c.find(_NS + "v"), c.get("t", "n"), c.find(_NS + "f")
                    if f is not None and f.text and (v is None or v.text is None):
                        formulas[(int(el.get("r") or len(rows) + 1) - 1, col)] = f.text.lstrip("=")
                    if kind == "inlineStr":
                        row[col] = "".join(x.text or "" for x in c.iter(_NS + "t"))
                    elif v is None or v.text is None or kind == "e":
                        continue
                    elif kind == "s":
                        row[col] = texts[int(v.text)]
                    elif kind in ("str", "d"):
                        row[col] = v.text
                    elif kind == "n":
                        row[col] = float(v.text)
                rows += [[] for _ in range(int(el.get("r") or len(rows) + 1) - 1 - len(rows))]
                rows.append(row)
                el.clear()
            calc = Formulas(rows, formulas)
            for r, c in list(formulas):
                calc.value(r, c)
        return out


def _n(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0


def _day(v):
    """Data ISO a partir do número de série do Excel (ou de texto AAAA-MM-DD)."""
    if isinstance(v, float) and 20000 < v < 80000:
        return (date(1899, 12, 30) + timedelta(days=int(v))).isoformat()
    m = re.match(r"\d{4}-\d\d-\d\d", v) if isinstance(v, str) else None
    return m.group() if m else None


def read_book(path):
    """Trades do livro, de BOOK_FIRST_YEAR em diante."""
    out = []
    sheets = xlsx_sheets(path, lambda n: n.isdigit() and int(n) >= BOOK_FIRST_YEAR)
    for name, rows in sheets.items():
        cur, year = None, int(name)
        for row in rows[1:]:
            row = row + [None] * (24 - len(row))
            a = row[0]
            if not isinstance(a, (int, float)) or isinstance(a, bool):
                continue
            a = int(a)
            if a > 1900:            # separador de ano (posições que transitaram)
                cur, year = None, a
                continue
            if row[5]:              # linha-resumo
                ivr = row[9]
                cur = {"n": a, "folha": int(name), "ano": year,
                       "simbolo": str(row[4] or "").strip().upper(),
                       "estrategia": str(row[5]).strip(), "gestao": row[6],
                       "aberto": _day(row[1]), "fechado": _day(row[2]), "dte": num(row[11]),
                       "ivr": round(ivr * 100, 1) if isinstance(ivr, (int, float)) else None,
                       "_x": row[23], "pernas": []}
                out.append(cur)
            elif cur and a == cur["n"]:
                cur["pernas"].append({
                    "tipo": str(row[14] or "").strip(), "strike": num(row[15]),
                    "qtd": _n(row[16]), "preco": _n(row[17])})
    # Uma posição que transita aparece em várias folhas: vale a mais recente.
    latest = {}
    for t in out:
        k = (t["ano"], t["n"], t["simbolo"], t["aberto"])
        if k not in latest or t["folha"] >= latest[k]["folha"]:
            latest[k] = t
    trades = []
    for t in latest.values():
        x = t.pop("_x")
        if not t["fechado"]:
            t["pnl"] = None
        else:  # coluna X (Net_Liq)
            t["pnl"] = round(float(x), 2) if isinstance(x, (int, float)) else None
        trades.append(t)
    trades.sort(key=lambda t: (t["aberto"] or "", t["n"]))
    # A chave não leva o número: ao renumerar o livro, as notas ficam no trade certo.
    seen = Counter()
    for t in trades:
        legs = ",".join(sorted(f"{l['tipo']}{l['strike'] or 0:g}x{l['qtd']:g}" for l in t["pernas"]))
        k = f"L{t['aberto']}-{t['simbolo']}-{legs}"
        seen[k] += 1
        t["chave"] = k if seen[k] == 1 else f"{k}~{seen[k]}"
    return trades


def _signature(t):
    agg = defaultdict(float)
    for l in t["pernas"]:
        tipo = l["tipo"] if l["tipo"] in ("Put", "Call") else "Stock"
        agg[(tipo, None if tipo == "Stock" else round(l["strike"] or 0, 4))] += l["qtd"]
    # Nos futuros a quantidade do livro não é em contratos (varia): conta só o sentido.
    fut = t["simbolo"].startswith("/")
    return frozenset((k, (1 if v > 0 else -1) if fut and k[0] == "Stock" else round(v, 4))
                     for k, v in agg.items() if abs(v) > EPS)


def legs_text(t):
    """'-1 Put 90 / +1 Put 85', para comparar a olho."""
    agg = defaultdict(float)
    for l in t["pernas"]:
        tipo = l["tipo"] if l["tipo"] in ("Put", "Call") else "ações" if not t["simbolo"].startswith("/") else "futuro"
        agg[(tipo, l["strike"] if tipo in ("Put", "Call") else None)] += l["qtd"]
    return " / ".join(f"{q:+g} {tp}" + (f" {k:g}" if k is not None else "")
                      for (tp, k), q in sorted(agg.items(), key=str) if abs(q) > EPS) or "sem pernas"


def match_book(trades, book, today=None):
    """Casa trades da conta com o livro e devolve as diferenças do ano corrente e do que
    está aberto; o resto do histórico não gera ruído.

    Só casa quando a hipótese é única dos dois lados: mesmo símbolo, data e pernas; as
    mesmas pernas com a data ao lado; ou várias ordens do dia que somam uma linha do
    livro. Quando é quase igual, diz numa só linha o que não bate, sem casar.
    """
    year = str((today or date.today()).year)
    diffs, acc, bk = [], [t for t in trades], [b for b in book]

    def recent(t):
        return not t["fechado"] or t["fechado"] >= year or (t["aberto"] or "") >= year

    def link(ts, b):
        for t in ts:
            t["livro"], t["livro_ano"], t["chave_livro"] = b["n"], b["ano"], b["chave"]
            if t.get("ivr") is None:
                t["ivr"] = b["ivr"]
        tag = f"#{b['n']} {b['simbolo']}"
        if not (recent(b) or any(recent(t) for t in ts)) or any(t.get("ajuste") for t in ts):
            return
        if ts[0]["aberto"] != b["aberto"]:
            diffs.append(f"{tag}: aberto a {ts[0]['aberto']} na conta, a {b['aberto']} no livro")
        fechos = [t["fechado"] for t in ts]
        fechado = max(fechos) if all(fechos) else None
        if fechado and not b["fechado"]:
            diffs.append(f"{tag}: fechado na conta a {fechado}, aberto no livro")
        elif b["fechado"] and not fechado:
            diffs.append(f"{tag}: fechado no livro a {b['fechado']}, aberto na conta")
        elif fechado:
            pnls = [t["pnl"] for t in ts]
            if None not in pnls + [b["pnl"]] and abs(sum(pnls) - b["pnl"]) > 5:
                diffs.append(f"{tag}: P&L {sum(pnls):.2f} na conta, {b['pnl']:.2f} no livro. Na conta: "
                             + "; ".join(m for t in ts for m in t.get("mov", [])))
            if abs((date.fromisoformat(fechado) - date.fromisoformat(b["fechado"])).days) > 1:
                diffs.append(f"{tag}: fechado a {fechado} na conta, a {b['fechado']} no livro")

    def group(items, key):
        g = defaultdict(list)
        for x in items:
            g[key(x)].append(x)
        return g

    def drop(ts, bs):
        gone = {id(x) for x in ts + bs}
        acc[:] = [t for t in acc if id(t) not in gone]
        bk[:] = [b for b in bk if id(b) not in gone]

    # 1. Símbolo, data e pernas iguais.
    full = lambda t: (t["simbolo"].upper(), t["aberto"], _signature(t))  # noqa: E731
    gb = group(bk, full)
    for k, ts in group(acc, full).items():
        bs = gb.get(k, [])
        if len(ts) == len(bs) == 1:
            link(ts, bs[0])
            drop(ts, bs)
    # 2. Várias ordens do mesmo dia que, somadas, são uma linha do livro.
    day = lambda t: (t["simbolo"].upper(), t["aberto"])  # noqa: E731
    ga = group(acc, day)
    for k, bs in group(bk, day).items():
        ts = ga.get(k, [])
        if len(bs) == 1 and len(ts) > 1:
            soma = {"simbolo": bs[0]["simbolo"], "pernas": [l for t in ts for l in t["pernas"]]}
            if _signature(soma) == _signature(bs[0]):
                link(ts, bs[0])
                drop(ts, bs)
    # 3. As mesmas pernas, com a data de abertura até 3 dias ao lado.
    legs = lambda t: (t["simbolo"].upper(), _signature(t))  # noqa: E731
    gb = group([b for b in bk if b["aberto"]], legs)
    for k, ts in group([t for t in acc if not t.get("ajuste")], legs).items():
        near = [(t, b) for t in ts for b in gb.get(k, [])
                if abs((date.fromisoformat(t["aberto"]) - date.fromisoformat(b["aberto"])).days) <= 3]
        for t, b in near:
            if sum(x is t for x, _ in near) == 1 and sum(y is b for _, y in near) == 1:
                link([t], b)
                drop([t], [b])
    # Futuros iguais no mesmo dia: o P&L ao cêntimo distingue-os. O livro regista o preço
    # de venda e o de compra, não a ordem, por isso o sentido não conta aqui.
    ga = group([t for t in acc if t["simbolo"].startswith("/") and t["pnl"] is not None and t["estrategia"] == "Futuro"], day)
    for k, bs in group([b for b in bk if b["pnl"] is not None], day).items():
        near = [(t, b) for t in ga.get(k, []) for b in bs if abs(t["pnl"] - b["pnl"]) <= 0.05]
        for t, b in near:
            if sum(x is t for x, _ in near) == 1 and sum(y is b for _, y in near) == 1:
                link([t], b)
                drop([t], [b])
    # Posições mexidas por um split: a quantidade do livro não pode bater com a da conta.
    split = {t["simbolo"].upper() for t in acc if t.get("ajuste")}
    bk[:] = [b for b in bk if not (b["simbolo"] in split and _signature(b) and all(k[0] == "Stock" for k, _ in _signature(b)))]
    acc[:] = [t for t in acc if not (t["simbolo"].upper() in split and t["estrategia"] == "Stock")]
    # 4. O resto fica por casar; quase iguais vão numa só linha.
    acc[:] = [t for t in acc if recent(t) and not t.get("ajuste")]
    bk[:] = [b for b in bk if recent(b)]
    ga = group(acc, day)
    for k, bs in group(bk, day).items():
        ts = ga.get(k, [])
        if ts:
            nums = ", ".join(f"#{b['n']}" for b in bs)
            if len(ts) == len(bs) == 1:
                diffs.append(f"{nums} {k[0]} de {k[1]}: {legs_text(ts[0])} na conta, {legs_text(bs[0])} no livro")
            else:
                diffs.append(f"{k[0]} de {k[1]}: {len(ts)} trade(s) na conta e {len(bs)} no livro ({nums}); "
                             "não dá para casar com certeza")
            drop(ts, bs)
    same_legs = lambda t: (t["aberto"], _signature(t))  # noqa: E731
    ga = group(acc, same_legs)
    for k, bs in group(bk, same_legs).items():
        ts = ga.get(k, [])
        if len(ts) == len(bs) == 1:
            diffs.append(f"#{bs[0]['n']} de {k[0]}: {ts[0]['simbolo']} na conta, {bs[0]['simbolo']} no livro")
            drop(ts, bs)
    diffs += [f"{t['simbolo']} {t['estrategia']} de {t['aberto']} ({legs_text(t)}): na conta, falta no livro" for t in acc]
    diffs += [f"#{b['n']} {b['simbolo']} {b['estrategia']} de {b['aberto']} ({legs_text(b)}): no livro, não está na conta" for b in bk]
    return diffs


def _pos_key(symbol, tipo, strike):
    return (str(symbol).upper(), tipo, None if tipo == "Stock" else round(float(strike or 0), 4))


def _qtd(q, tipo):
    if abs(q) < EPS:
        return "nada"
    if tipo == "Stock":
        return f"{q:g}"
    return f"{abs(q):g} " + ("vendida(s)" if q < 0 else "comprada(s)")


def compare_open(positions, book):
    """Posições abertas na conta contra as abertas no livro (não precisa de histórico)."""
    acc, bk, nums = defaultdict(float), defaultdict(float), defaultdict(list)
    exp_acc, exp_bk = defaultdict(set), defaultdict(set)
    for p in positions:
        tipo = {"stock": "Stock", "put": "Put", "call": "Call"}[p["type"]]
        q = p["qty"] if tipo == "Stock" else (-p["qty"] if p["side"] == "short" else p["qty"])
        k = _pos_key(p["symbol"], tipo, p.get("strike"))
        acc[k] += q
        if p.get("expiration"):
            exp_acc[k].add(date.fromisoformat(p["expiration"]))
    for b in book:
        if b["fechado"]:
            continue
        for l in b["pernas"]:
            k = _pos_key(b["simbolo"], l["tipo"] if l["tipo"] in ("Put", "Call") else "Stock", l["strike"])
            bk[k] += l["qtd"]
            nums[k].append(f"#{b['n']}")
            if l["tipo"] != "Stock" and b["aberto"] and b.get("dte"):  # o livro só guarda abertura + DTE
                exp_bk[k].add(date.fromisoformat(b["aberto"]) + timedelta(days=int(b["dte"])))
    out = []
    for k in sorted(set(acc) | set(bk), key=str):
        nome = k[0] + (f" {k[1]} {k[2]:g}" if k[2] is not None else " ações")
        ref = f" ({', '.join(dict.fromkeys(nums[k]))})" if nums[k] else ""
        if k[0].startswith("/") and k[1] == "Stock" and acc[k] * bk[k] > 0:
            continue  # futuros: as unidades do livro variam, basta o sentido
        if abs(acc[k] - bk[k]) > 0.01:
            out.append(f"{nome}: {_qtd(acc[k], k[1])} na conta, {_qtd(bk[k], k[1])} no livro{ref}")
        elif len(exp_acc[k]) == len(exp_bk[k]) == 1:
            a, b = min(exp_acc[k]), min(exp_bk[k])
            if abs((a - b).days) > 5:  # tolera pequenos erros de contagem do DTE
                out.append(f"{nome}: vence a {a} na conta, a {b} segundo o livro{ref}; houve um roll?")
    return out


# ── Resumo para o dashboard, notas e CSV ────────────────────────────────────

def load_notes(con):
    notes = defaultdict(dict)
    for chave, tipo, texto in con.execute("SELECT chave, tipo, texto FROM notas"):
        notes[chave][tipo] = texto
    return notes


def _row(t, notes):
    days = None
    if t["fechado"] and t["aberto"]:
        days = (date.fromisoformat(t["fechado"]) - date.fromisoformat(t["aberto"])).days
        days = days if days >= 0 else None  # data trocada no livro: não entra na média
    n = {**notes.get(t["chave"], {}), **notes.get(t.get("chave_livro") or "", {})}
    return {"n": t.get("livro", t.get("n")), "s": t["simbolo"], "e": t["estrategia"],
            "a": t["aberto"], "f": t["fechado"], "d": days, "ivr": t.get("ivr"),
            "p": t["pnl"] if t["fechado"] else None, "l": legs_text(t), "entrada": n.get("entrada"), "saida": n.get("saida")}


def summary(con, account, positions, book_file=None, today=None):
    """Tudo o que o painel do diário precisa. Problemas viram avisos, não erros."""
    avisos, book = [], []
    book_file = Path(book_file) if book_file else BOOK_DEFAULT
    try:
        if book_file.exists():
            book = read_book(book_file)
        else:
            avisos.append(f"{book_file.name} não encontrado: sem dados do livro.")
    except Exception as e:  # um livro a meio de sincronizar não pode travar o dashboard
        avisos.append(f"Não consegui ler o {book_file.name}: {e}")
    avisos += [f"#{b['n']} de {b['ano']} {b['simbolo']}: no livro, fecha ({b['fechado']}) antes de abrir ({b['aberto']})"
               for b in book if b["fechado"] and b["aberto"] and b["fechado"] < b["aberto"]]
    trades, tx_avisos = load_trades(con, account)
    attach_ivr(con, trades)
    diffs = []
    if book:
        diffs = compare_open(positions, book)
        if trades:
            diffs += match_book(trades, book, today)
    notes = load_notes(con)
    year = str((today or date.today()).year)
    return {
        "conta": [_row(t, notes) for t in trades], "livro": [_row(b, notes) for b in book],
        "diferencas": diffs,
        "avisos": avisos + [a for a in tx_avisos if a[:4] >= year],
        "avisosAntigos": sum(a[:4] < year for a in tx_avisos),
        "execucoes": con.execute("SELECT COUNT(*) FROM execucoes WHERE conta=?", (account,)).fetchone()[0],
    }


def export_csv(resumo, path=CSV_EXPORT):
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["Fonte", "Nº livro", "Símbolo", "Estratégia", "Pernas", "Abertura", "Fecho", "Dias",
                    "IVR entrada", "P&L", "Motivo entrada", "Motivo saída"])
        for fonte, rows in (("tastytrade", resumo["conta"]), ("livro", resumo["livro"])):
            for r in rows:
                vals = [fonte, r["n"], r["s"], r["e"], r["l"], r["a"], r["f"], r["d"], r["ivr"], r["p"],
                        r["entrada"], r["saida"]]
                # Vírgula decimal, para abrir bem no Excel em português. Texto que comece
                # por = + - @ seria lido como fórmula.
                w.writerow(["" if v is None else str(v).replace(".", ",") if isinstance(v, float)
                            else "'" + v if isinstance(v, str) and v[:1] in "=+-@" else v for v in vals])


def add_note(con, book, numero, ano, entrada, saida):
    hits = [b for b in book if b["n"] == numero and (ano is None or b["ano"] == ano)]
    if ano is None and hits:
        top = max(b["ano"] for b in hits)
        hits = [b for b in hits if b["ano"] == top]
    if not hits:
        raise SystemExit(f"Trade #{numero} não encontrado no livro.")
    if len(hits) > 1:
        raise SystemExit(f"Há {len(hits)} trades com o número {numero} em {hits[0]['ano']}: "
                         + "; ".join(f"{b['simbolo']} de {b['aberto']}" for b in hits)
                         + ". Corrige a numeração no livro primeiro.")
    b = hits[0]
    now = datetime.now().isoformat(timespec="seconds")
    with con:
        for tipo, texto in (("entrada", entrada), ("saida", saida)):
            if texto:
                con.execute("INSERT OR REPLACE INTO notas VALUES (?,?,?,?)", (b["chave"], tipo, texto, now))
    return b


def last_account(con):
    row = con.execute("SELECT conta, posicoes FROM execucoes ORDER BY id DESC LIMIT 1").fetchone()
    return (row[0], json.loads(row[1])) if row else ("", [])


def main(argv=None):
    p = argparse.ArgumentParser(description="Diário de trades: notas e exportação.")
    p.add_argument("--livro", default=str(BOOK_DEFAULT), help="caminho do Trading_book.xlsx")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("listar", help="trades abertos no livro, com as notas")
    n = sub.add_parser("nota", help="regista o motivo de entrada ou de saída")
    n.add_argument("numero", type=int, help="número do trade no livro")
    n.add_argument("--ano", type=int, help="ano do trade (por omissão, o mais recente)")
    n.add_argument("--entrada", help="motivo de entrada")
    n.add_argument("--saida", help="motivo de saída")
    sub.add_parser("exportar", help="reescreve diario_trades.csv")
    a = p.parse_args(argv)
    if a.cmd == "nota" and not (a.entrada or a.saida):
        p.error("indica --entrada e/ou --saida")
    con = connect()
    try:
        if a.cmd == "exportar":
            conta, pos = last_account(con)
            export_csv(summary(con, conta, pos, a.livro))
            print(f"Escrito: {CSV_EXPORT}")
            return
        try:
            book = read_book(a.livro)
        except (OSError, KeyError, ValueError, zipfile.BadZipFile, ET.ParseError) as e:
            raise SystemExit(f"Não consegui ler o livro: {e}")
        if a.cmd == "nota":
            b = add_note(con, book, a.numero, a.ano, a.entrada, a.saida)
            print(f"Nota guardada: #{b['n']} {b['simbolo']} {b['estrategia']} de {b['aberto']}")
            print("Aparece no dashboard na próxima execução.")
        else:
            notes = load_notes(con)
            for b in (x for x in book if not x["fechado"]):
                nt = notes.get(b["chave"], {})
                extra = "".join(f"\n      {k}: {v}" for k, v in nt.items())
                print(f"#{b['n']:<4} {b['ano']} {b['simbolo']:<7} {b['estrategia']:<14} {b['aberto']}{extra}")
    finally:
        con.close()


if __name__ == "__main__":
    main()
