"""python3 -m unittest discover tests       Dados fictícios e API simulada."""
import contextlib
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import diario  # noqa: E402
import tastytrade_portfolio as tp  # noqa: E402

try:
    import openpyxl
except ImportError:
    openpyxl = None

T = date(2027, 1, 4)


def tx(id, action, symbol, qty, price, value, when, order=None, inst="Equity Option", und="ABC",
       ttype="Trade", sub=None, comm="1.0", fee="0.13"):
    return {"id": id, "transaction-type": ttype, "transaction-sub-type": sub or action or "",
            "action": action, "symbol": symbol, "underlying-symbol": und, "instrument-type": inst,
            "quantity": str(qty), "price": None if price is None else str(price), "value": str(abs(value)),
            "value-effect": "Credit" if value > 0 else "Debit" if value < 0 else "None",
            "commission": comm, "commission-effect": "Debit", "regulatory-fees": fee,
            "regulatory-fees-effect": "Debit", "executed-at": when, "order-id": order}


P90, C110, P85 = "ABC   270219P00090000", "ABC   270219C00110000", "ABC   270219P00085000"


class Trades(unittest.TestCase):
    def one(self, txs):
        trades, avisos = diario.build_trades(txs)
        self.assertEqual(len(trades), 1, trades)
        return trades[0], avisos

    def test_strangle_fechado(self):
        t, avisos = self.one([
            tx(1, "Sell to Open", P90, 1, 1.67, 167, "2027-01-04T15:00:00Z", 10),
            tx(2, "Sell to Open", C110, 1, 1.06, 106, "2027-01-04T15:00:00Z", 10),
            tx(3, "Buy to Close", P90, 1, .87, -87, "2027-01-10T15:00:00Z", 11, comm="0"),
            tx(4, "Buy to Close", C110, 1, .49, -49, "2027-01-10T15:00:00Z", 11, comm="0")])
        self.assertEqual((t["estrategia"], t["fechado"], t["pnl"], avisos),
                         ("Strangle", "2027-01-10", round(273 - 136 - 2 - 4 * .13, 2), []))

    def test_fecho_parcial_e_ordem_trocada(self):
        t, _ = self.one([
            tx(3, "Buy to Close", P90, 1, .5, -50, "2027-01-05T15:00:00Z", 11, comm="0", fee="0"),
            tx(1, "Sell to Open", P90, 3, 1, 300, "2027-01-04T15:00:00Z", 10, comm="0", fee="0")])
        self.assertTrue(t["parcial"])
        self.assertIsNone(t["fechado"])
        self.assertEqual(t["pnl"], 50)

    def test_fifo_entre_ordens(self):
        trades, _ = diario.build_trades([
            tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 10, comm="0", fee="0"),
            tx(2, "Sell to Open", P90, 1, 2, 200, "2027-01-05T15:00:00Z", 11, comm="0", fee="0"),
            tx(3, "Buy to Close", P90, 2, .5, -100, "2027-01-06T15:00:00Z", 12, comm="0", fee="0")])
        self.assertEqual([t["pnl"] for t in trades], [50, 150])

    def test_expiracao_e_atribuicao(self):
        t, _ = self.one([tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 10, comm="0", fee="0"),
                         tx(2, None, P90, 1, None, 0, "2027-02-19T21:00:00Z", ttype="Receive Deliver", sub="Expiration", comm="0", fee="0")])
        self.assertEqual((t["pnl"], t["saida"]), (100, "Expiration"))
        trades, avisos = diario.build_trades([
            tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 10, comm="0", fee="0"),
            tx(2, None, P90, 1, None, 0, "2027-02-19T21:00:00Z", ttype="Receive Deliver", sub="Assignment", comm="0", fee="0"),
            tx(3, "Buy to Open", "ABC", 100, 90, -9000, "2027-02-19T21:00:00Z", inst="Equity", ttype="Receive Deliver", comm="0", fee="5"),
            tx(4, "Sell to Close", "ABC", 100, 95, 9500, "2027-03-01T15:00:00Z", 20, inst="Equity", comm="0", fee="0")])
        self.assertEqual(avisos, [])
        self.assertEqual([(t["estrategia"], t["pnl"]) for t in trades], [("Put", 100), ("Stock", 495)])

    def test_roll(self):
        trades, _ = diario.build_trades([
            tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 10),
            tx(2, "Sell to Open", P85, 1, 2, 200, "2027-01-20T15:00:00Z", 11),
            tx(3, "Buy to Close", P90, 1, 3, -300, "2027-01-20T15:00:00Z", 11)])
        self.assertEqual([t["roll"] for t in trades], [False, True])
        self.assertIsNotNone(trades[0]["fechado"])

    def test_futuro_usa_diferenca_de_preco(self):
        kw = dict(inst="Future", und="/MESH7", comm="1", fee="0")
        t, _ = self.one([tx(1, "Sell", "/MESH7", 2, 7000, 0, "2027-01-04T15:00:00Z", 10, **kw),
                         tx(2, "Buy", "/MESH7", 2, 6990, 0, "2027-01-05T15:00:00Z", 11, **kw)])
        self.assertEqual((t["pnl"], t["estrategia"]), (2 * 10 * 5 - 2, "Futuro"))
        # inverter a posição numa só ordem: fecha a antiga e abre o resto
        trades, _ = diario.build_trades([
            tx(1, "Buy", "/MESH7", 1, 7000, 0, "2027-01-04T15:00:00Z", 10, **kw),
            tx(2, "Sell", "/MESH7", 3, 7010, 0, "2027-01-05T15:00:00Z", 11, **kw)])
        self.assertEqual(len(trades), 2)
        self.assertAlmostEqual(trades[0]["pnl"], 50 - 1 - 1 / 3, 2)
        self.assertEqual(trades[1]["pernas"][0]["qtd"], -2)

    def test_opcao_de_futuro(self):
        t, _ = self.one([tx(1, "Sell to Open", "./MESH7EX1F7 270129P6300", 1, 51.5, 257.5, "2027-01-04T15:00:00Z", 10,
                            inst="Future Option", und="/MESH7")])
        self.assertEqual((t["pernas"][0]["strike"], t["pernas"][0]["preco"]), (6300, 2.575))

    def test_opcao_de_futuro_sem_espaco(self):  # formato real da API
        for s, k, v in (("./MESM7MS2EK7270514P5000", 5000, "2027-05-14"), ("./MNQM7MN3DK7270520C40000", 40000, "2027-05-20"),
                        ("./MCLQ6MCOQ6260716P70.5", 70.5, "2026-07-16")):
            self.assertEqual(diario.parse_option(s)[::2], (v, k))
            self.assertEqual((tp.parse_future_option(s)["expiration"], tp.parse_future_option(s)["strike"]), (v, k))
        kw = dict(inst="Future Option", und="/MESM7", comm="0", fee="0")
        t, avisos = self.one([
            tx(1, "Sell to Open", "./MESM7MS2EK7270514P5000", 1, 50, 250, "2027-04-01T15:00:00Z", 1, **kw),
            tx(2, "Sell to Open", "./MESM7MS2EK7270514C9000", 1, 20, 100, "2027-04-01T15:00:00Z", 1, **kw),
            tx(3, "Buy to Close", "./MESM7MS2EK7270514P5000", 1, 20, -100, "2027-04-08T15:00:00Z", 2, **kw),
            tx(4, "Buy to Close", "./MESM7MS2EK7270514C9000", 1, 10, -50, "2027-04-08T15:00:00Z", 2, **kw)])
        self.assertEqual((t["estrategia"], t["pnl"], avisos), ("Strangle", 200, []))

    def test_desconhecidos_viram_avisos(self):
        trades, avisos = diario.build_trades([
            tx(1, "Buy to Close", P90, 1, 1, -100, "2027-01-04T15:00:00Z", 10),
            tx(2, None, "ABC", 10, None, 0, "2027-01-05T15:00:00Z", inst="Equity", ttype="Receive Deliver", sub="Forward Split"),
            tx(3, "Buy", "/ZZZH7", 1, 5, 0, "2027-01-06T15:00:00Z", 12, inst="Future", und="/ZZZH7"),
            {"id": 9, "transaction-type": "Money Movement", "transaction-sub-type": "Dividend", "value": "5"}])
        self.assertEqual((len(trades), len(avisos)), (0, 3))

    def test_anuladas_nao_contam(self):
        a = tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 10)
        b = {**tx(2, "Buy to Close", P90, 1, 1, -100, "2027-01-04T16:00:00Z", 10), "reverses-id": 1}
        c = tx(3, "Sell to Open", P90, 1, 1.1, 110, "2027-01-04T17:00:00Z", 11)
        trades, avisos = diario.build_trades([a, b, c])
        self.assertEqual(([t["credito"] for t in trades], avisos), ([110], []))

    def test_split_nao_inventa_pnl(self):
        kw = dict(inst="Equity", comm="0", fee="0")
        o = tx(1, "Buy to Open", "ABC", 10, 1000, -10000, "2027-01-04T15:00:00Z", 10, **kw)
        s = tx(9, "Sell to Close", "ABC", 100, 100, 10000, "2027-01-20T15:00:00Z", 12, **kw)
        r = dict(ttype="Receive Deliver", sub="Forward Split", **kw)
        semacao = [o, tx(2, None, "ABC", 100, None, 0, "2027-01-10T15:00:00Z", **r), s]
        comacao = [o, tx(2, "Sell to Close", "ABC", 10, None, 0, "2027-01-10T15:00:00Z", **r),
                   tx(3, "Buy to Open", "ABC", 100, None, 0, "2027-01-10T15:00:00Z", **r), s]
        for txs in (semacao, comacao):
            trades, avisos = diario.build_trades(txs)
            self.assertTrue(all(t["pnl"] is None for t in trades), trades)
            self.assertTrue(avisos)

    def test_futuro_sem_preco_e_transacao_sem_data(self):
        kw = dict(inst="Future", und="/MESH7")
        t, _ = self.one([tx(1, "Buy", "/MESH7", 1, 7000, 0, "2027-01-04T15:00:00Z", 10, **kw),
                         tx(2, "Sell", "/MESH7", 1, None, 0, "2027-01-05T15:00:00Z", 11, **kw)])
        self.assertIsNone(t["pnl"])
        trades, avisos = diario.build_trades([tx(1, "Sell to Open", P90, 1, 1, 100, "", 10)])
        self.assertEqual((trades, len(avisos)), ([], 1))

    def test_abrir_e_fechar_no_mesmo_instante(self):
        t, avisos = self.one([tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 10, comm="0", fee="0"),
                              tx(2, "Buy to Close", P90, 1, .9, -90, "2027-01-04T15:00:00Z", 11, comm="0", fee="0")])
        self.assertEqual((t["pnl"], avisos), (10, []))

    def test_dia_local(self):
        for s in ("2027-01-04T15:00:00Z", "2027-01-04T15:00:00.000+00:00", "2027-01-04T15:00:00.123+0000", "2027-01-04"):
            self.assertEqual(diario.local_day(s), "2027-01-04")

    def test_estrategias(self):
        def s(*legs):
            return diario.infer_strategy([dict(tipo=t, strike=k, qtd=q, vencimento=v) for t, k, q, v in legs])
        v, w = "2027-02-19", "2027-03-19"
        self.assertEqual(s(("Put", 105, -2, v), ("Put", 110, 1, v)), "Ratio Spread")
        self.assertEqual(s(("Call", 680, 1, v), ("Call", 685, -2, v), ("Call", 695, 1, v)), "BWB")
        self.assertEqual(s(("Put", 120, -1, v), ("Call", 160, -1, v), ("Call", 165, 1, v)), "Jade Lizard")
        self.assertEqual(s(("Put", 90, -1, v), ("Put", 85, 1, v), ("Call", 110, -1, v), ("Call", 115, 1, v)), "Iron Condor")
        self.assertEqual(s(("Put", 90, -1, v), ("Put", 90, 1, w)), "Calendar")
        self.assertEqual(s(("Call", 80, 1, w), ("Call", 110, -1, v)), "Diagonal")
        self.assertEqual(s(("Put", 90, -1, v), ("Call", 90, -1, v)), "Straddle")
        self.assertEqual(s(("Put", 90, -1, v), ("Put", 90, -1, v)), "Put")
        self.assertEqual(s(("Stock", None, 100, None)), "Stock")
        self.assertEqual(s(("Stock", None, 100, None), ("Call", 110, -1, v)), "Covered Call")
        self.assertEqual(s(("Put", 90, -1, v), ("Call", 90, -1, w)), "Outro")


class Importar(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.executescript(diario.SCHEMA)

    def test_paginacao_e_sem_duplicados(self):
        rows = [tx(i, "Sell to Open", P90, 1, 1, 100, f"2026-05-{i % 28 + 1:02d}T15:00:00Z", i) for i in range(1, 2501)]
        calls = []

        def api(method, path, token=None):
            q = urllib.parse.parse_qs(path.split("?")[1])
            calls.append(path)
            y, off = q["start-date"][0][:4], int(q["page-offset"][0])
            mine = [r for r in rows if r["executed-at"][:4] == y]
            return {"data": {"items": mine[off * 1000:(off + 1) * 1000]}, "pagination": {"total-pages": -(-len(mine) // 1000)}}
        self.assertEqual(diario.import_transactions(self.con, api, "t", "A", T), 2500)
        n = len(calls)
        self.assertEqual(diario.import_transactions(self.con, api, "t", "A", T), 0)
        self.assertLessEqual(len(calls) - n, 4)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM transacoes").fetchone()[0], 2500)

    def test_transacao_substituida_pela_corretora(self):
        rows = [tx(5, "Sell to Open", P90, 1, 1, 100, "2027-01-03T15:00:00Z", 1)]

        def api(method, path, token=None):
            return {"data": {"items": rows if "start-date=2027" in path or "end-date=2027" in path else []}}
        diario.import_transactions(self.con, api, "t", "A", T)
        rows[0] = {**rows[0], "id": 6}
        diario.import_transactions(self.con, api, "t", "A", T)
        self.assertEqual(self.con.execute("SELECT id FROM transacoes").fetchall(), [(6,)])

    def test_falha_a_meio_guarda_o_que_ja_veio_e_retoma(self):
        fail = {"on": True}

        def api(method, path, token=None):
            y = re.search(r"start-date=(\d{4})", path).group(1)
            if y == "2020" and fail["on"]:
                raise RuntimeError("HTTP 503")
            return {"data": {"items": [tx(int(y), "Sell to Open", P90, 1, 1, 100, f"{y}-05-01T15:00:00Z", 1)]}}
        with self.assertRaises(RuntimeError):
            diario.import_transactions(self.con, api, "t", "A", T)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM transacoes").fetchone()[0], 2)
        fail["on"] = False
        diario.import_transactions(self.con, api, "t", "A", T)
        self.assertEqual(self.con.execute("SELECT COUNT(*) FROM transacoes").fetchone()[0], 10)


def make_book(path):
    """Livro mínimo, com o formato das linhas-resumo e pernas."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "2027"
    D = __import__("datetime").datetime

    def add(n, o, c, tk, st, legs, ivr="-"):
        r0 = ws.max_row + 1
        rng = [f"{x}{r0 + 1}:{x}{r0 + len(legs)}" for x in "TUVW"]
        ws.append([n, o, c, "Stock", tk, st, "Open", None, None, ivr] + [None] * 9
                  + [f"=SUM({rng[0]})"] + [f"=-SUM({x})" for x in rng[1:]] + [f'=IF(C{r0}<>0,SUM(T{r0}:W{r0}),"-")'])
        for i, (tp_, k, q, r, s) in enumerate(legs, r0 + 1):
            ws.append([n, o, c, 1 if tp_ == "Stock" else None, 1 if tp_ == "Stock" else None, None, None, None, None, None,
                       None, None, None, None, tp_, k, q, r, s,
                       f'=IF(O{i}="Stock",(S{i}-R{i})*Q{i}/D{i}*E{i},((ABS(Q{i})*R{i})+(ABS(Q{i})*S{i}))*100)', 1, .13, .12 if c else 0])
    ws.append(["Trade nº"])
    ws.append([2026])
    add(9, D(2026, 2, 12), None, "OLD", "Stock", [("Stock", 3.2, 100, 3.2, None)])
    ws.append([2027])
    add(1, D(2027, 1, 4), D(2027, 1, 10), "ABC", "Strangle", [("Put", 90, -1, 1.67, -.87), ("Call", 110, -1, 1.06, -.49)], .45)
    add(2, D(2027, 1, 5), None, "XYZ", "Put", [("Put", 50, -1, 1, None)])
    wb.save(path)


class FormulasDoLivro(unittest.TestCase):
    def calc(self, text, **cells):
        rows = [[None] * 26 for _ in range(9)]
        for ref, v in cells.items():
            rows[int(ref[1:]) - 1][ord(ref[0]) - 65] = v
        rows[8] = [None] * 26
        return diario.Formulas(rows, {(8, 0): text}).value(8, 0)

    def test_formula_das_pernas(self):
        t = ('IF(O2="Stock",IF(Q2>0,((((ABS(Q2)*R2)-(ABS(Q2)*S2))*(-1))/D2)*E2,((((ABS(Q2)*R2)-(ABS(Q2)*S2)))/D2)*E2),'
             'IF(LEFT(O2,1)="F",((ABS(Q2)*R2)+(ABS(Q2)*S2))*D2,((ABS(Q2)*R2)+(ABS(Q2)*S2))*100))')
        # D2 vazio nas opções: a divisão por zero está no ramo que não se usa
        self.assertAlmostEqual(self.calc(t, O2="Put", Q2=-2.0, R2=1.5, S2=-.5), 200)
        self.assertAlmostEqual(self.calc(t, O2="Stock", Q2=10.0, R2=5.0, S2=7.0, D2=1.0, E2=1.0), 20)
        self.assertAlmostEqual(self.calc(t, O2="Stock", Q2=-10.0, R2=5.0, S2=7.0, D2=1.0, E2=1.0), -20)
        self.assertIsNone(self.calc(t, O2="Stock", Q2=10.0, R2=5.0, S2=7.0))

    def test_outras(self):
        self.assertEqual(self.calc('IF(C2<>0,SUM(T2:W2),"-")', C2=46000.0, T2=100.0, U2=-2.0, W2=-1.0), 97)
        self.assertEqual(self.calc('IF(C2<>0,SUM(T2:W2),"-")', T2=100.0), "-")
        self.assertEqual(self.calc("-SUM(U2)", U2=3.0), -3)
        self.assertEqual(self.calc("(R2+S2)*1000", R2=.5, S2=-.25), 250)
        self.assertEqual(self.calc("L2-(C2-B2)", L2=45.0, C2=20.0, B2=10.0), 35)
        self.assertIsNone(self.calc("VLOOKUP(A2,B2:C3,2)"))


@unittest.skipUnless(openpyxl, "sem openpyxl")
class Livro(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "livro.xlsx"
        make_book(self.path)
        self.book = diario.read_book(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def test_leitura(self):
        self.assertEqual([(b["n"], b["ano"], b["pnl"]) for b in self.book],
                         [(9, 2026, None), (1, 2027, 137 - 2.5), (2, 2027, None)])
        self.assertEqual(self.book[1]["ivr"], 45)

    def test_casar_e_diferencas(self):
        trades, _ = diario.build_trades([
            tx(1, "Sell to Open", P90, 1, 1.67, 167, "2027-01-04T15:00:00Z", 10),
            tx(2, "Sell to Open", C110, 1, 1.06, 106, "2027-01-04T15:00:00Z", 10)])
        d = diario.match_book(trades, self.book, T)
        self.assertEqual((trades[0]["livro"], trades[0]["ivr"]), (1, 45))
        self.assertTrue(any("#1 ABC: fechado no livro" in x for x in d), d)
        self.assertTrue(any("#2 XYZ" in x for x in d))

    def casar(self, trades, *livro):
        base = {"n": 7, "ano": 2027, "aberto": "2027-01-04", "fechado": None, "pnl": None, "ivr": None, "estrategia": "Put"}
        bs = [{**base, "chave": str(i), **b} for i, b in enumerate(livro)]
        return diario.match_book(trades, bs, T)

    def test_quase_iguais_numa_so_linha(self):
        put = lambda k, q=-1.0: [{"tipo": "Put", "strike": float(k), "qtd": q}]  # noqa: E731
        novo = lambda: diario.build_trades([tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 1)])[0]  # noqa: E731
        t = novo()
        self.assertEqual(self.casar(t, {"simbolo": "ABC", "pernas": put(9)}),
                         ["#7 ABC de 2027-01-04: -1 Put 90 na conta, -1 Put 9 no livro"])
        self.assertNotIn("livro", t[0])
        self.assertEqual(self.casar(novo(), {"simbolo": "ACB", "pernas": put(90)}), ["#7 de 2027-01-04: ABC na conta, ACB no livro"])
        t = novo()
        self.assertEqual(self.casar(t, {"simbolo": "ABC", "aberto": "2027-01-05", "pernas": put(90)}),
                         ["#7 ABC: aberto a 2027-01-04 na conta, a 2027-01-05 no livro"])
        self.assertEqual(t[0]["livro"], 7)

    def test_duas_ordens_uma_linha_do_livro(self):
        t, _ = diario.build_trades([tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 1),
                                    tx(2, "Buy to Open", P85, 1, .5, -50, "2027-01-04T15:01:00Z", 2)])
        self.assertEqual(self.casar(t, {"simbolo": "ABC", "pernas": [{"tipo": "Put", "strike": 90.0, "qtd": -1.0},
                                                                     {"tipo": "Put", "strike": 85.0, "qtd": 1.0}]}), [])
        self.assertEqual([x["livro"] for x in t], [7, 7])

    def test_futuros_do_mesmo_dia_casam_pelo_pnl(self):
        kw = dict(inst="Future", und="/MES", comm="0", fee="0")
        t, _ = diario.build_trades([
            tx(1, "Buy", "/MESH7", 1, 7000, 0, "2027-01-04T15:00:00Z", 1, **kw), tx(2, "Sell", "/MESH7", 1, 7010, 0, "2027-01-04T15:10:00Z", 2, **kw),
            tx(3, "Buy", "/MESH7", 1, 7020, 0, "2027-01-04T16:00:00Z", 3, **kw), tx(4, "Sell", "/MESH7", 1, 7022, 0, "2027-01-04T16:10:00Z", 4, **kw)])
        p = [{"tipo": "Stock", "strike": None, "qtd": -50.0}]
        f = dict(simbolo="/MESH7", fechado="2027-01-04", pernas=p)
        self.assertEqual(self.casar(t, {**f, "n": 1, "pnl": 10.0}, {**f, "n": 2, "pnl": 50.0}), [])
        self.assertEqual([x["livro"] for x in t], [2, 1])

    def test_diferenca_de_pnl_mostra_os_precos(self):
        t, _ = diario.build_trades([tx(1, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", 1, comm="0", fee="0"),
                                    tx(2, "Buy to Close", P90, 1, .35, -35, "2027-01-05T15:00:00Z", 2, comm="0", fee="0")])
        d = self.casar(t, {"simbolo": "ABC", "fechado": "2027-01-05", "pnl": 20.0, "pernas": [{"tipo": "Put", "strike": 90.0, "qtd": -1.0}]})
        self.assertEqual(d, ["#7 ABC: P&L 65.00 na conta, 20.00 no livro. Na conta: "
                             "2027-01-04 Venda 1 Put 90 a 1; 2027-01-05 Fecho 1 Put 90 a 0.35"])

    def test_futuro_leva_o_contrato(self):
        t, _ = diario.build_trades([tx(1, "Sell", "/MESH7", 1, 7000, 0, "2027-01-04T15:00:00Z", 1, inst="Future", und="/MES")])
        self.assertEqual(t[0]["simbolo"], "/MESH7")

    def test_iguais_no_mesmo_dia_nao_sao_adivinhados(self):
        txs = [tx(i, "Sell to Open", P90, 1, 1, 100, "2027-01-04T15:00:00Z", i) for i in (1, 2)]
        trades, _ = diario.build_trades(txs)
        b = {"n": 5, "ano": 2027, "simbolo": "ABC", "aberto": "2027-01-04", "fechado": None, "pnl": None, "ivr": None,
             "estrategia": "Put", "chave": "L", "pernas": [{"tipo": "Put", "strike": 90.0, "qtd": -1.0}]}
        d = diario.match_book(trades, [b], T)
        self.assertNotIn("livro", trades[0])
        self.assertTrue(any("certeza" in x for x in d))

    def test_posicoes_abertas(self):
        pos = [{"symbol": "XYZ", "type": "put", "side": "short", "strike": 50.0, "qty": 1.0},
               {"symbol": "OLD", "type": "stock", "qty": 50.0}]
        self.assertEqual(diario.compare_open(pos, self.book), ["OLD ações: 50 na conta, 100 no livro (#9)"])

    def test_notas_e_csv(self):
        con = sqlite3.connect(":memory:")
        con.executescript(diario.SCHEMA)
        diario.add_note(con, self.book, 2, None, "=IVR; alto", None)
        diario.add_note(con, self.book, 2, None, None, "50%")
        with self.assertRaises(SystemExit):
            diario.add_note(con, self.book, 99, None, "x", None)
        s = diario.summary(con, "A", [], self.path, T)
        row = next(r for r in s["livro"] if r["n"] == 2)
        self.assertEqual((row["entrada"], row["saida"]), ("=IVR; alto", "50%"))
        out = Path(self.dir.name) / "d.csv"
        diario.export_csv(s, out)
        text = out.read_text(encoding="utf-8-sig")
        self.assertIn("134,5", text)
        self.assertIn("'=IVR", text)

    def test_notas_resistem_a_renumeracao(self):
        antes = next(b for b in self.book if b["n"] == 2)["chave"]
        wb = openpyxl.load_workbook(self.path)
        for row in wb["2027"].iter_rows():
            if row[0].value == 2:
                row[0].value = 3
        wb.save(self.path)
        self.assertEqual(next(b for b in diario.read_book(self.path) if b["n"] == 3)["chave"], antes)

    def test_futuro_casa_pelo_sentido(self):
        kw = dict(inst="Future", und="/MESH7")
        trades, _ = diario.build_trades([tx(1, "Sell", "/MESH7", 1, 7000, 0, "2027-01-04T15:00:00Z", 10, **kw)])
        b = {"n": 7, "ano": 2027, "simbolo": "/MESH7", "aberto": "2027-01-04", "fechado": None, "pnl": None, "ivr": None,
             "estrategia": "Stock", "chave": "L", "pernas": [{"tipo": "Stock", "strike": 7000.0, "qtd": -50.0}]}
        self.assertEqual(diario.match_book(trades, [b], T), [])
        self.assertEqual(trades[0]["livro"], 7)

    def test_livro_estragado_nao_trava(self):
        self.path.write_bytes(b"nada")
        con = sqlite3.connect(":memory:")
        con.executescript(diario.SCHEMA)
        self.assertIn("Não consegui ler", diario.summary(con, "A", [], self.path, T)["avisos"][0])


class Regras(unittest.TestCase):
    def test_f1_earnings(self):
        self.assertEqual(tp.next_earnings("2027-01-20", T), ("2027-01-20", False))
        self.assertEqual(tp.next_earnings("2026-12-15", T), ("2027-03-16", True))
        self.assertEqual(tp.next_earnings("2026-01-01", T), (None, False))
        self.assertEqual(tp.next_earnings(None, T), (None, False))

    def test_f1_ivr_convertido_uma_vez(self):
        items = [{"symbol": "A", "implied-volatility-index-rank": "0.007", "implied-volatility-index": "1.8"},
                 {"symbol": "B", "implied-volatility-index-rank": "-0.026"},
                 {"symbol": "C", "implied-volatility-index-rank": "0", "tos-implied-volatility-index-rank": "0.5"}, {"symbol": "D"}]
        with mock.patch.object(tp, "api", return_value={"data": {"items": items}}):
            m = tp.fetch_market_metrics("t", ["A", "B", "C", "D"])
        self.assertEqual([m[s]["ivr"] for s in "ABCD"], [0.7, 0, 0, None])
        self.assertEqual(m["A"]["iv"], 1.8)

    def test_vencimento(self):
        def e(d, t="Regular"):
            return {"expiration-date": d, "expiration-type": t, "strikes": [1]}
        exps = [e("2027-01-15"), e("2027-02-19"), e("2027-02-18", "Weekly"), e("2027-03-19"), {"expiration-date": None}]
        self.assertEqual(tp.pick_expiration(exps, T)[1]["expiration-date"], "2027-02-19")
        self.assertEqual(tp.pick_expiration(exps, T, "2027-02-19")[1]["expiration-date"], "2027-02-18")
        self.assertEqual(tp.pick_expiration(exps, T, "2027-01-20"), (None, None))
        self.assertEqual(tp.pick_expiration([], T), (None, None))

    def test_env_file(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write("# c\nexport OPM_T1='a=b'\nOPM_T2=\nlixo\n")
        with mock.patch.dict(os.environ, {}, clear=False):
            tp.load_env_file(f.name)
            self.assertEqual(os.environ.get("OPM_T1"), "a=b")
            self.assertNotIn("OPM_T2", os.environ)
            os.environ["OPM_T1"] = "antigo"  # um valor velho na shell não pode ganhar ao ficheiro
            tp.load_env_file(f.name)
            self.assertEqual(os.environ["OPM_T1"], "a=b")
        os.unlink(f.name)

    def test_data_do_token(self):
        import base64
        part = base64.urlsafe_b64encode(json.dumps({"iat": 1798627492}).encode()).decode().rstrip("=")
        self.assertRegex(tp.token_created(f"a.{part}.c"), r"/12/2026 ")
        self.assertIsNone(tp.token_created("nao-e-jwt"))


class FakeBroker:
    """A API vista ao nível do HTTP, com as formas da documentação."""

    def __init__(self, empty=False, flaky=False, no_vx=False, no_chain=False):
        self.__dict__.update(empty=empty, flaky=flaky, no_vx=no_vx, no_chain=no_chain)
        self.seen, self.methods = {}, set()
        self.exp = (date.today() + timedelta(days=45)).isoformat()

    def urlopen(self, req, data=None, timeout=None):
        url = urllib.parse.unquote(req.full_url)
        self.methods.add((req.get_method(), url.split("?")[0].replace(tp.BASE, "")))
        self.seen[url] = self.seen.get(url, 0) + 1
        if self.flaky and self.seen[url] == 1:
            raise urllib.error.HTTPError(url, 429, "slow down", {}, io.BytesIO(b"limite"))
        body = self.route(url.replace(tp.BASE, ""))
        if body is None:
            raise urllib.error.HTTPError(url, 404, "nada", {}, io.BytesIO(b"nao existe"))
        return contextlib.closing(io.BytesIO(json.dumps(body).encode()))

    def occ(self, cp, k):
        return f"ABC   {self.exp[2:4]}{self.exp[5:7]}{self.exp[8:]}{cp}{int(k * 1000):08d}"

    def route(self, p):
        def items(x):
            return {"data": {"items": x}}
        if p == "/oauth/token":
            return {"access_token": "x"}
        if p == "/customers/me/accounts":
            return items([{"account": {"account-number": "A1"}}])
        if "/positions" in p:
            return items([] if self.empty else [
                {"symbol": self.occ("P", 90), "instrument-type": "Equity Option", "underlying-symbol": "ABC", "quantity": "1",
                 "quantity-direction": "Short", "average-open-price": "2.0", "close-price": "1.5"},
                {"symbol": "./MESH7EX1F7270129P6300", "instrument-type": "Future Option", "underlying-symbol": "/MESH7",
                 "quantity": "1", "quantity-direction": "Short", "average-open-price": "51.5", "multiplier": "5"},
                {"symbol": "BTC/USD", "instrument-type": "Cryptocurrency", "quantity": "1"}])
        if "/balances" in p:
            return {"data": {} if self.empty else {"net-liquidating-value": "40000", "derivative-buying-power": "30000", "equity-buying-power": "60000"}}
        if p == "/watchlists":
            return items([] if self.empty else [{"name": "L1", "watchlist-entries": [
                {"symbol": "GOOD", "instrument-type": "Equity"}, {"symbol": "LOWIV", "instrument-type": "Equity"},
                {"symbol": "DEAD", "instrument-type": "Equity"}, {"symbol": "/ESH7"}]}, {"name": "vazia", "watchlist-entries": None}])
        if p.startswith("/market-metrics"):
            soon = (date.today() + timedelta(days=80)).isoformat()
            return items([{"symbol": "GOOD", "implied-volatility-index-rank": "0.55", "implied-volatility-index": "0.3", "liquidity-rating": 4,
                           "beta": "1.1", "earnings": {"expected-report-date": soon}},
                          {"symbol": "LOWIV", "implied-volatility-index-rank": "0.007", "implied-volatility-index": "0.2", "liquidity-rating": 4},
                          {"symbol": "ABC", "beta": "1.5", "implied-volatility-index-rank": "0.4"}])
        if p.startswith("/instruments/futures"):
            d = date.today()
            return None if self.no_vx else items([
                {"symbol": "/VXH9", "expiration-date": (d + timedelta(days=80)).isoformat()},
                {"symbol": "/VXG9", "expiration-date": (d + timedelta(days=20)).isoformat()},
                {"symbol": "/VX01F9", "expiration-date": (d + timedelta(days=3)).isoformat()}])
        if p.startswith("/option-chains"):
            strikes = [{"strike-price": f"{k}.0", "call": self.occ("C", k), "put": self.occ("P", k)} for k in range(60, 141)]
            return None if self.no_chain else items([{"expirations": [{"expiration-date": self.exp, "expiration-type": "Regular", "strikes": strikes}]}])
        if p.startswith("/market-data/by-type?"):
            q, out = urllib.parse.parse_qs(p.split("?")[1]), []
            px = {"ABC": 100, "GOOD": 100, "LOWIV": 50, "SPY": 600, "/MESH7": 7000, "/VXG9": 18.4, "/VXH9": 19.9, "VIX": 17.1}
            for k, v in q.items():
                for s in v[0].split(","):
                    if k == "future-option":  # devolvido com espaço, pedido sem ele
                        out.append({"symbol": s.replace("F7270129", "F7 270129"), "mark": "40"})
                    elif k == "equity-option":
                        strike = int(s[-8:]) / 1000
                        m = max(0.05, 4 * 2.718 ** (-abs(100 - strike) / 6))
                        out.append({"symbol": s, "bid": str(m - .02), "ask": str(m + .02), "mark": str(m)})
                    elif s in px:
                        out.append({"symbol": s, "mark": str(px[s]), "year-high-price": "130", "year-low-price": "70"})
            return items(out)
        if "/transactions" in p:
            y = date.today().year
            if self.empty or f"start-date={y}" not in p:
                return {"data": {"items": []}, "pagination": {"total-pages": 0}}
            return {**items([tx(1, "Sell to Open", self.occ("P", 90), 1, 2, 200, f"{y}-01-01T15:00:00Z", 7)]), "pagination": {"total-pages": 1}}
        return None


class PontaAPonta(unittest.TestCase):
    def run_main(self, broker, *args):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        out = io.StringIO()
        env = {"TASTYTRADE_CLIENT_SECRET": "s", "TASTYTRADE_REFRESH_TOKEN": "r"}
        with mock.patch.dict(os.environ, env), mock.patch("urllib.request.urlopen", broker.urlopen), \
                mock.patch.object(tp, "OUTPUT_HTML", d / "d.html"), mock.patch.object(tp, "OUTPUT_JSON", d / "p.json"), \
                mock.patch.object(tp, "SETTINGS_FILE", d / "s.json"), mock.patch.object(diario, "db_path", lambda: d / "x.sqlite3"), \
                mock.patch.object(diario, "CSV_EXPORT", d / "x.csv"), mock.patch.object(diario, "export_csv", lambda s: None), \
                mock.patch.object(tp.time, "sleep"), mock.patch.object(sys.stdin, "isatty", lambda: False, create=True), \
                contextlib.redirect_stdout(out):
            tp.main(["--no-open", "--book", str(d / "nao_ha.xlsx"), *args])
        self.log = out.getvalue()
        html = (d / "d.html").read_text(encoding="utf-8")
        self.assertNotIn("/*__DATA__*/", html)
        return json.loads((d / "p.json").read_text(encoding="utf-8"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_completo(self):
        b = FakeBroker()
        p = self.run_main(b)
        self.assertEqual((p["vix"], p["vixSource"]), (18.4, "/VXG9"))
        self.assertEqual(p["betas"], {"ABC": 1.5, "/MESH7": 1.0})
        self.assertEqual(list(p["chains"]), ["GOOD"])
        self.assertGreater(len(p["chains"]["GOOD"]["puts"]), 5)
        self.assertEqual(p["journal"]["execucoes"], 1)
        self.assertEqual(len(p["journal"]["conta"]), 1)
        self.assertEqual({w["symbol"]: w["ivr"] for w in p["data"]["watchlist"]}, {"GOOD": 55.0, "LOWIV": 0.7, "DEAD": None})
        self.assertIn("BTC/USD", self.log)
        fut = next(x for x in p["data"]["positions"] if x["symbol"] == "/MESH7")
        self.assertEqual((fut["strike"], fut["currentPrice"], fut["multiplier"]), (6300, 40, 5))
        # Só leitura: o único POST é a autenticação.
        self.assertEqual({path for m, path in b.methods if m != "GET"}, {"/oauth/token"})

    def test_429_e_recuperado(self):
        self.assertEqual(self.run_main(FakeBroker(flaky=True))["netLiq"], 40000)

    def test_conta_vazia(self):
        p = self.run_main(FakeBroker(empty=True))
        self.assertEqual((p["data"]["positions"], p["chains"], p["netLiq"]), ([], {}, None))

    def test_sem_futuros_vx_usa_o_indice(self):
        self.assertEqual(self.run_main(FakeBroker(no_vx=True))["vixSource"], "VIX (índice)")

    def test_sem_cadeias_continua(self):
        p = self.run_main(FakeBroker(no_chain=True))
        self.assertEqual(p["chains"], {})
        self.assertIn("No quotes for: GOOD", self.log)

    def test_opcoes_da_linha_de_comandos(self):
        p = self.run_main(FakeBroker(), "--vx", "21,5", "--no-chains", "--no-journal")
        self.assertEqual((p["vix"], p["chains"], "journal" in p), (21.5, {}, False))

    def test_ligacao_cortada_e_repetida(self):
        import http.client
        for err in (TimeoutError("x"), http.client.RemoteDisconnected("x"), http.client.IncompleteRead(b"")):
            b, calls = FakeBroker(), {}

            def urlopen(req, data=None, timeout=None):
                calls[req.full_url] = calls.get(req.full_url, 0) + 1
                if calls[req.full_url] == 1:
                    raise err
                return FakeBroker.urlopen(b, req, data, timeout)
            b.urlopen = urlopen
            self.assertEqual(self.run_main(b)["netLiq"], 40000)

    def test_respostas_estranhas(self):
        class Odd(FakeBroker):
            def route(self, p):
                if p.startswith("/market-metrics"):
                    return {"data": {"items": [None, {"symbol": "GOOD", "liquidity-rating": "NaN", "earnings": "?"}]}}
                if p.startswith("/market-data"):
                    return {"data": {"items": None}}
                if p == "/watchlists":
                    return {"data": {"items": [None, {"name": "x", "watchlist-entries": [None, {"symbol": "GOOD"}]}]}}
                if "/balances" in p:
                    return {"data": None}
                return super().route(p)
        p = self.run_main(Odd())
        self.assertEqual((len(p["data"]["watchlist"]), p["netLiq"], p["vix"]), (1, None, None))

    def test_diario_avariado_nao_trava_o_dashboard(self):
        with mock.patch.object(diario, "connect", side_effect=sqlite3.OperationalError("disco cheio")):
            self.assertIn("disco cheio", self.run_main(FakeBroker())["journal"]["erro"])


if __name__ == "__main__":
    unittest.main()
