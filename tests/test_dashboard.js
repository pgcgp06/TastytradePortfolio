// node --test tests/test_dashboard.js   (Node 18+). Dados fictícios.
// OPM_TEMPLATE=caminho corre os mesmos testes contra outro template.
const test = require('node:test'), assert = require('node:assert'), fs = require('fs'), path = require('path'), vm = require('vm');
const FILE = process.env.OPM_TEMPLATE || path.join(__dirname, '..', 'dashboard-template.html');

function load(embedded) {
  let html = fs.readFileSync(FILE, 'utf8');
  if (embedded) html = html.replace('/*__DATA__*/null/*__END__*/', () => JSON.stringify(embedded).replace(/</g, '\\u003c'));
  const src = html.slice(html.lastIndexOf('<script>') + 8, html.lastIndexOf('</script>'));
  const els = {}, ready = [];
  const el = id => els[id] = els[id] || { id, dataset: {}, style: {}, value: '', innerHTML: '', textContent: '', selectedOptions: [{ text: '' }], addEventListener() {}, click() {} };
  Object.defineProperty(el('asOf'), 'valueAsDate', { get() { return this.value ? new Date(this.value + 'T00:00:00Z') : null; }, set(d) { this.value = d.toISOString().slice(0, 10); } });
  el('tgtStock').value = '40'; el('tgtPremium').value = '50'; el('tgtMoon').value = '10';
  const ctx = vm.createContext({ console, document: { getElementById: el, documentElement: el('root') }, window: { addEventListener: (e, f) => ready.push(f) }, localStorage: { getItem: () => null, setItem() {} } });
  vm.runInContext(src, ctx);
  return { ctx, els, start: () => ready.forEach(f => f()), run: c => vm.runInContext(c, ctx) };
}
const { ctx, run } = load();
const day = s => new Date(s + 'T00:00:00Z');
const NOW = day('2027-01-04');
const opt = (type, side, strike, px, now, o = {}) => ({ symbol: 'ABC', type, side, strike, expiration: '2027-02-19', qty: 1, [side === 'short' ? 'credit' : 'cost']: px, currentPrice: now, underlyingPrice: 100, ...o });
const groups = (ps, now = NOW) => ctx.buildGroups(ps, now);
const cls = (ps, now) => { const g = groups(ps, now)[0]; return { ...g, ...ctx.classifyGroup(g) }; };
const near = (a, b, tol, m) => assert.ok(Math.abs(a - b) <= tol, `${m || ''} ${a} != ${b}`);
const wl = (rows, units) => ctx.normalizeWatchlist ? ctx.normalizeWatchlist(rows, units, NOW) : rows;
const base = { symbol: 'ABC', price: 100, ivr: 45, iv: 0.3, liquidity: 4, earningsDays: 80, yearHigh: 130, yearLow: 70 };
const screen = (w, units, fit) => ctx.screenWatchlist(wl([w, { ...base, symbol: 'X1' }, { ...base, symbol: 'X2', ivr: 80 }], units), new Set(), { bp: 30000, vix: 19, ...fit })[0];

// ── Fase 1: um teste por erro. Têm de falhar no código antigo. ──
test('F1 21 DTE: strangle OTM a 17 DTE é assinalado', () => {
  const g = cls([opt('put', 'short', 90, 1.6, 0.9, { expiration: '2027-01-21' }), opt('call', 'short', 110, 1.1, 0.5, { expiration: '2027-01-21' })]);
  assert.equal(g.dte, 17); assert.equal(g.status, 'warning');
});
test('F1 alvo de 50% é uma ação e vence o aviso de DTE', () => {
  const g = cls([opt('put', 'short', 90, 2, 0.5, { expiration: '2027-01-21' })]);
  assert.equal(g.action, 'Fechar'); assert.match(g.note, /75%/);
});
test('F1 earnings passados: estima o próximo em vez de bloquear', () => {
  const c = screen({ ...base, earningsDays: -20 });           // próximo ~71 dias
  assert.equal(c.blocked, false);
  assert.ok(c.checks.some(k => k.k === 'Earnings' && /est/.test(k.txt)));
  assert.equal(screen({ ...base, earningsDays: -43 }).blocked, true);   // ~48 dias, dentro da margem
  assert.ok(screen({ ...base, earningsDays: -400 }).plan.some(p => /Earnings/.test(p.k)));
});
test('F1 IVR 0,7 não é lido como 70', () => {
  const c = screen({ ...base, ivr: 0.7 }, { ivr: 'percent', iv: 'fraction' });
  assert.equal(c.strategy, 'Aguardar');
});
test('F1 IV de 180% não é lida como 1,8%', () => {
  const w = wl([{ ...base, iv: 1.8 }], { ivr: 'percent', iv: 'fraction' })[0];
  const p = ctx.pickTastyStrategy({ price: 100, ivr: 60, iv: ctx.normIv ? ctx.normIv(w.iv) : w.iv, bp: null });
  const put = +p.plan.find(x => x.k === 'Estrutura').v.match(/(?:Sell|Vender) ([\d.]+) ?P/)[1];
  assert.ok(put < 60, 'put vendida em ' + put);
});
test('F1 margem do strangle: lado maior mais o prémio do outro', () => {
  const g = groups([opt('put', 'short', 90, 1.6, 1), opt('call', 'short', 110, 1.1, 0.5)])[0];
  near(g.bpUse, 1000 + 100, 1); // ambos 20%*100-10 = 1000; empate: soma o maior prémio
});

// ── Risco no vencimento ──
test('spread, condor, butterfly e rácio', () => {
  const bp = ps => groups(ps)[0];
  near(bp([opt('put', 'short', 90, 2, 1), opt('put', 'long', 85, 1, 0.5)]).maxLoss, 400, 0.01);
  const ic = bp([opt('put', 'short', 90, 2, 1), opt('put', 'long', 85, 1, .5), opt('call', 'short', 110, 2, 1), opt('call', 'long', 115, 1, .5)]);
  near(ic.maxLoss, 300, 0.01); assert.equal(ic.structure, 'Iron condor');
  const bwb = bp([opt('call', 'long', 105, 4, 4), opt('call', 'short', 110, 2.6, 2, { qty: 2 }), opt('call', 'long', 120, 0.7, .5)]);
  near(bwb.maxLoss, 450, 0.01); assert.equal(bwb.structure, 'Butterfly de calls');   // -500 de largura, +50 de crédito
  const rs = bp([opt('put', 'long', 95, 3, 3), opt('put', 'short', 90, 2, 1, { qty: 2 })]);
  assert.equal(rs.maxLoss, null); assert.equal(rs.structure, 'Ratio spread de puts'); assert.ok(rs.bpUse >= 900);
  const debit = bp([opt('call', 'long', 100, 4, 4), opt('call', 'short', 110, 1, 1)]);
  near(debit.maxLoss, 300, 0.01); assert.equal(debit.bucket, 'moon');
});
test('call coberta não usa BP; ITM pede decisão', () => {
  const st = { symbol: 'ABC', type: 'stock', qty: 100, costBasis: 90, underlyingPrice: 100 };
  const g = groups([st, opt('call', 'short', 110, 1, 0.8)]).find(x => x.kind === 'option');
  assert.equal(g.covered, true); assert.equal(g.bpUse, 0);
  const i = groups([st, opt('call', 'short', 95, 6, 7)]).find(x => x.kind === 'option');
  assert.equal(ctx.classifyGroup(i).action, 'Decidir');
  const semi = groups([st, opt('call', 'short', 110, 1, .8, { qty: 2 })]).find(x => x.kind === 'option');
  assert.equal(semi.maxLoss, null); assert.ok(semi.bpUse > 0);
});
test('diagonal, calendário e PMCC são uma só estratégia', () => {
  const far = { expiration: '2027-12-17' };
  let g = groups([opt('call', 'long', 80, 25, 25, far), opt('call', 'short', 110, 2, 1)]);
  assert.equal(g.length, 1); assert.equal(g[0].structure, 'PMCC'); near(g[0].maxLoss, 2300, 0.01);
  g = groups([opt('put', 'long', 95, 5, 5, { expiration: '2027-03-19' }), opt('put', 'short', 95, 3, 3)]);
  assert.equal(g[0].structure, 'Calendário'); near(g[0].bpUse, 200, 0.01);
  g = groups([opt('put', 'long', 85, 2, 2, { expiration: '2027-03-19' }), opt('put', 'short', 95, 3, 3)]);
  assert.equal(g[0].structure, 'Diagonal'); near(g[0].maxLoss, 900, 0.01);
  // quantidades diferentes: o excesso fica à parte, sem perder contratos
  g = groups([opt('call', 'long', 80, 25, 25, far), opt('call', 'short', 110, 2, 1, { qty: 3 })]);
  assert.equal(g.length, 2); assert.equal(g.find(x => x.structure === 'Call vendida').contracts, 2);
  // comprada que vence ANTES não cobre nada
  g = groups([opt('call', 'long', 80, 25, 25), opt('call', 'short', 110, 2, 1, far)]);
  assert.equal(g.length, 2);
});
test('strike testado vem antes de tudo; sem preço não inventa ITM', () => {
  assert.equal(cls([opt('put', 'short', 105, 2, 7, { expiration: '2027-01-15' })]).status, 'critical');
  const g = cls([opt('put', 'short', 90, 2, 1.5, { underlyingPrice: 0 })]);
  assert.equal(g.action, null); assert.match(g.note, /Sem preço/);
  assert.equal(cls([opt('put', 'short', 90, 2, null)]).pnl, null);
  assert.equal(cls([opt('put', 'short', 90, 2, 1, { expiration: '2027-01-02' })]).action, 'Confirmar');
});
test('49,9% não é arredondado para o alvo', () => {
  const g = cls([opt('put', 'short', 90, 10, 5.01)]);
  assert.equal(g.action, null); assert.match(g.note, /49%/);
});

// ── Gregas ──
test('Black-Scholes bate certo com valores de referência', () => {
  run('RULES.rate = 0.05');
  const c = ctx.bs('call', 100, 100, 1, 0.2, false), p = ctx.bs('put', 100, 100, 1, 0.2, false);
  near(c.price, 10.4506, 1e-3); near(p.price, 5.5735, 1e-3); near(c.delta, 0.6368, 1e-3); near(p.delta, -0.3632, 1e-3);
  near(ctx.impliedVol('put', 100, 100, 1, 5.5735, false), 0.2, 1e-4);
  run('RULES.rate = 0.04');
});
test('sinais: put vendida tem delta +, theta +, vega -', () => {
  const g = groups([opt('put', 'short', 95, 3, 2.5)])[0];
  const q = ctx.groupGreeks(g, '2027-01-04', { bySymbol: { ABC: 2 }, spy: 500 });
  assert.ok(q.delta > 0 && q.delta < 50 && q.theta > 0 && q.vega < 0);
  near(q.bwd, q.delta * 100 * 2 / 500, 1e-9);
  const st = groups([{ symbol: 'ABC', type: 'stock', qty: -10, costBasis: 90, underlyingPrice: 100 }])[0];
  near(ctx.groupGreeks(st, '2027-01-04', { bySymbol: { ABC: 1 }, spy: 500 }).bwd, -2, 1e-9);
  assert.equal(ctx.groupGreeks(st, '2027-01-04', { bySymbol: {}, spy: 500 }).bwd, null);
});

// ── Unidades ──
test('sem unidade declarada decide a coluna inteira', () => {
  let r = ctx.normalizeWatchlist([{ symbol: 'A', ivr: 0.7, iv: 0.3 }, { symbol: 'B', ivr: 45, iv: 0.5 }, { symbol: 'C', iv: 1.9 }], null, NOW);
  assert.deepEqual([r[0].ivr, r[2].iv], [0.7, 1.9]);
  r = ctx.normalizeWatchlist([{ symbol: 'A', ivr: 0.2, iv: 30 }, { symbol: 'B', ivr: 0.9, iv: 45 }], null, NOW);
  near(r[1].ivr, 90, 1e-9); near(r[0].iv, 0.3, 1e-9);
});
test('CSV: o sinal % decide a unidade', () => {
  const w = ctx.parseWatchlistCsv('Symbol,Mid,IV Rank,IV Idx,Liquidity,Earnings At\nABC,100,0.7,180.5%,★★★★,2027-04-01\n', NOW);
  const r = ctx.normalizeWatchlist(w.rows, w.units, NOW)[0];
  near(r.iv, 1.805, 1e-9); assert.equal(r.earningsDays, 87); assert.equal(r.liquidity, 4);
});

// ── Cadeia ──
function chain(iv, spread, dte = 46, step = 1) {
  const T = dte / 365, puts = [], calls = [];
  for (let k = 70; k <= 130; k += step) {
    const t = k <= 100 ? 'put' : 'call', m = ctx.bs(t, 100, k, T, iv, false).price;
    if (m > 0.02) (t === 'put' ? puts : calls).push([k, Math.max(0, m - spread / 2), m + spread / 2]);
  }
  return { expiration: '2027-02-19', dte, puts, calls };
}
test('condor real respeita 1/3 da largura e deltas 16-25', () => {
  const r = ctx.priceStrategy('Iron Condor', chain(0.3, 0.04), 100, 0.3);
  assert.equal(r.ok, true, r.why); assert.ok(r.ratio >= 1 / 3 && r.ratio < 0.6); assert.match(r.structure, /Vender .*P.*Vender .*C/);
  near(r.bpr, r.credit * 100 / r.ratio - r.credit * 100, 0.01);
  const ds = [...r.structure.matchAll(/\((\d+)Δ\)/g)].map(m => +m[1]);
  assert.ok(ds.every(d => d >= 14 && d <= 27), ds.join());
});
test('spreads verticais, strangle e short put', () => {
  const ch = chain(0.3, 0.04);
  for (const s of ['Put Credit Spread', 'Call Credit Spread']) { const r = ctx.priceStrategy(s, ch, 100, 0.3); assert.ok(r.ok && r.ratio >= 0.25, s + ' ' + r.why); }
  const st = ctx.priceStrategy('Short Strangle', ch, 100, 0.3);
  assert.ok(st.ok && st.pop > 0.6 && st.bpr > 500);
  assert.ok(ctx.priceStrategy('Short Put (cash-secured)', ch, 100, 0.3).ok);
});
test('bid/ask largo rejeita, e a rejeição é explicada', () => {
  assert.match(ctx.priceStrategy('Iron Condor', chain(0.3, 0.8), 100, 0.3).why, /bid\/ask/);
  const c = screen({ ...base }, null, { chains: { ABC: chain(0.3, 0.8) } });
  assert.equal(c.blocked, true); assert.match(c.rec, /bid\/ask/);
});
test('sem cadeia o cartão diz que é estimativa; com cadeia diz que é real', () => {
  const px = c => c.plan.find(p => p.k === 'Preços').v;
  assert.match(px(screen({ ...base, earningsDays: 60 }, null, { asOf: NOW, chains: { ABC: { ...chain(0.3, 0.04, 60), expiration: '2027-03-19' } } })), /depois dos earnings/);
  assert.match(px(screen({ ...base }, null, { closed: true, chains: { ABC: chain(0.3, 0.8) } })), /mercado fechado/);
  assert.match(px(screen({ ...base })), /Estimativa/);
  assert.match(px(screen({ ...base }, null, { chains: { ABC: chain(0.3, 0.04) } })), /real/);
});
test('cadeia que vence depois dos earnings não é usada', () => {
  assert.equal(ctx.usableChain({ dte: 50 }, 48, false), null);
  assert.equal(ctx.usableChain({ dte: 50 }, 55, true), null);
  assert.ok(ctx.usableChain({ dte: 50 }, 55, false));
});

// ── Página completa ──
test('render completo com dados embebidos, incluindo texto hostil', () => {
  const p = load({
    data: { positions: [opt('put', 'short', 90, 2, 0.4), { symbol: 'SPY', type: 'stock', qty: 5, costBasis: 480, underlyingPrice: 500 }],
      watchlist: [{ ...base, symbol: 'Z<b>', list: '<script>x</script>', etf: false, beta: 1 }, { symbol: 'MORTO', list: 'a', price: null, ivr: null, iv: null, liquidity: null, yearHigh: null, yearLow: null }],
      units: { ivr: 'percent', iv: 'fraction' } },
    netLiq: 40000, optionBp: 30000, stockBp: 60000, vix: 19, asOf: '2020-01-01', fetchedAt: '2020-01-01T10:30:00+00:00',
    ranges: {}, chains: {}, betas: { ABC: 1.2, SPY: 1 }, spyPrice: 500,
    journal: { conta: [], livro: [{ n: 1, s: 'ABC', e: 'Put', a: '2026-01-02', f: '2026-02-02', d: 31, ivr: 40, p: 50, entrada: '<i>', saida: null }], diferencas: ['a<b'], avisos: [], avisosAntigos: 0, execucoes: 1 },
  });
  // opção com vencimento relativo a hoje
  const exp = new Date(Date.now() + 40 * 864e5).toISOString().slice(0, 10);
  const d = JSON.parse(p.els.posInput.value); d.positions[0].expiration = exp; p.els.posInput.value = JSON.stringify(d);
  p.start();
  assert.match(p.els.todayList.innerHTML, /Fechar/);
  assert.equal(p.els.staleBanner.style.display, 'block');
  assert.match(p.els.cleanList.innerHTML, /MORTO/);
  assert.match(p.els.journalBody.innerHTML, /&lt;i&gt;/);
  for (const [id, e] of Object.entries(p.els)) if (id !== 'posInput') assert.ok(!/<script>x|Z<b>|undefined|NaN|\[object/.test(e.innerHTML + e.textContent), id + ': ' + (e.innerHTML.match(/.{40}(undefined|NaN|\[object).{20}/) || ''));
});
test('sem posições nem watchlist não rebenta', () => {
  const p = load({ data: { positions: [], watchlist: [] }, netLiq: null, optionBp: null, stockBp: null, vix: null, asOf: '2027-01-04', ranges: {} });
  p.start(); assert.match(p.els.todayList.innerHTML, /Nada a fazer/); assert.ok(!/NaN|Infinity/.test(p.els.tiles.innerHTML));
});
test('estatísticas do diário', () => {
  const r = (e, p, ivr) => ({ e, s: 'A', p, ivr, d: 10, f: '2026-01-01' });
  const st = ctx.journalStats([r('Put', 100, 20), r('Put', -50, 40), r('Call', 0, null), { e: 'Put', p: null, f: null }], 'e');
  assert.equal(st.all.n, 3); near(st.all.total, 50, 1e-9); near(st.groups[0].winRate, 0.5, 1e-9); assert.equal(st.groups[0].worst, -50);
  assert.equal(ctx.journalStats([], 'e').all, null);
});

// ── Encontrados na avaliação independente ──
test('CSV sem ano: Nov 4 visto em 29/12 é o último relatório', () => {
  const e = (t, now) => ctx.earnToDays(t, day(now));
  assert.equal(e('Nov 4', '2026-12-29'), -55); assert.equal(e('Jan 28', '2026-12-29'), 30);
  assert.equal(e('Dec 29', '2026-12-29'), 0); assert.equal(e('Dec 28', '2027-01-04'), -7); assert.equal(e('11/4', '2026-10-01'), 34);
});
test('lucro máximo de BWB e rácio não é o crédito', () => {
  const g = cls([opt('put', 'long', 95, 2, 2), opt('put', 'short', 90, 1.4, 1.2, { qty: 2 }), opt('put', 'long', 80, 0.5, 0.5)]);
  near(g.maxProfit, 530, 0.01); assert.equal(g.action, null);
  assert.equal(cls([opt('call', 'long', 100, 4, 6), opt('call', 'long', 120, 1, 1), opt('call', 'short', 110, 1, 1)]).captured, null);
});
test('PMCC reconhecido com outras vendidas no mesmo vencimento', () => {
  const far = { expiration: '2028-01-21' };
  let g = groups([opt('call', 'long', 75, 30, 30, far), opt('call', 'short', 110, 1, 1), opt('put', 'short', 90, 1, 1)]);
  assert.deepEqual([...g.map(x => x.structure)].sort(), ['PMCC', 'Put vendida']);
  g = groups([opt('call', 'long', 75, 30, 30, { ...far, qty: 2 }), opt('call', 'short', 110, 1, 1), opt('call', 'short', 115, 1, 1)]);
  assert.equal(g.length, 2); assert.ok(g.every(x => x.structure === 'PMCC'));
  // um spread vertical não é desfeito para cobrir outro vencimento
  g = groups([opt('put', 'short', 90, 2, 2, far), opt('put', 'long', 85, 1, 1, far), opt('put', 'short', 92, 1, 1)]);
  assert.deepEqual([...g.map(x => x.structure)].sort(), ['Put vendida', 'Spread de puts']);
});
test('mínimos da margem: $2,50 por ação e 10% do subjacente nas calls', () => {
  near(groups([opt('put', 'short', 8, 0.3, 0.3, { underlyingPrice: 10 })])[0].bpUse, 250, 0.01);
  near(groups([opt('call', 'short', 130, 0.3, 0.3)])[0].bpUse, 1000, 0.01);
});
test('collar e dois spreads têm o nome certo', () => {
  const st = { symbol: 'ABC', type: 'stock', qty: 100, costBasis: 90, underlyingPrice: 100 };
  assert.equal(groups([st, opt('call', 'short', 110, 1, 1), opt('put', 'long', 90, 1, 1)]).find(x => x.kind === 'option').structure, 'Collar');
  assert.equal(groups([opt('put', 'short', 95, 2, 2), opt('put', 'long', 90, 1, 1), opt('put', 'short', 85, .8, .8), opt('put', 'long', 80, .4, .4)])[0].structure, 'Spreads de puts');
});
test('mercado aberto ou fechado, em hora de Nova Iorque', () => {
  assert.equal(ctx.marketClosed('2026-12-29T10:30:00+00:00'), true); assert.equal(ctx.marketClosed('2026-12-29T15:00:00+00:00'), false);
  assert.equal(ctx.marketClosed('2026-07-07T14:00:00+01:00'), true); assert.equal(ctx.marketClosed('2026-12-26T16:00:00+00:00'), true);
});
test('estimativa sem cadeia cumpre o crédito mínimo (preços Black-Scholes)', () => {
  const v = screen({ ...base, price: 500, yearHigh: 650, yearLow: 350 }, null, { bp: 1000 }).plan.find(p => p.k === 'Estrutura').v;
  const k = [...v.matchAll(/([\d.]+)(P|C)/g)].map(m => +m[1]), T = 45 / 365, px = (t, x) => ctx.bs(t, 500, x, T, 0.3, false).price;
  const ratio = (px('put', k[0]) - px('put', k[1]) + px('call', k[2]) - px('call', k[3])) / (k[0] - k[1]);
  assert.ok(ratio > 0.32, String(ratio));
});

test('call só em parte coberta e ITM é crítica', () => {
  const st = { symbol: 'ABC', type: 'stock', qty: 100, costBasis: 90, underlyingPrice: 100 };
  const g = groups([st, opt('call', 'short', 95, 6, 7, { qty: 2, expiration: '2027-01-08' })]).find(x => x.kind === 'option');
  assert.equal(ctx.classifyGroup(g).status, 'critical');
});
test('dois calendários de puts: cada um com o seu strike', () => {
  const m = { expiration: '2027-03-19' };
  const g = groups([opt('put', 'short', 95, 3, 3), opt('put', 'short', 90, 2, 2), opt('put', 'long', 90, 3, 3, m), opt('put', 'long', 95, 4, 4, m)]);
  assert.deepEqual([...g.map(x => x.structure)], ['Calendário', 'Calendário']);
});
test('CSV de posições: datas por extenso, futuros e datas inválidas', () => {
  const h = 'Symbol,Type,Quantity,Exp Date,Strike Price,Call/Put,Underlying Last Price,Trade Price,Mark\n';
  const r = ctx.parseCsv(h + './MESH7EX1F7 270129P6300,FUTURES_OPTION,-1,"Jan 29, 2027",6300,PUT,7000,51.5,40\nABC   270219P00090000,OPTION,-1,,,,100,2,1\n/MCLQ7,FUTURE,1,,,,70,69,70\n');
  assert.deepEqual([r[0].symbol, r[0].expiration, r[0].multiplier, r[0].future, r[0].type], ['/MESH7', '2027-01-29', 5, true, 'put']);
  assert.deepEqual([r[1].symbol, r[1].expiration, r[1].multiplier], ['ABC', '2027-02-19', undefined]);
  assert.deepEqual([r[2].symbol, r[2].type, r[2].multiplier], ['/MCLQ7', 'stock', 100]);
  assert.throws(() => ctx.parseCsv(h + 'ABC,OPTION,-1,breve,90,PUT,100,2,1\n'), /Vencimento/);
});

test('símbolo sem cotação não é candidato', () => { assert.equal(screen({ ...base, price: null }).blocked, true); });

test('BP dos futuros não passa do que a corretora diz estar em uso', () => {
  const g = [{ isFuture: false, bpUse: 9000 }, { isFuture: true, bpUse: 6000 }, { isFuture: true, bpUse: 2000 }];
  ctx.capFutureBp(g, 10000); assert.deepEqual(g.map(x => x.bpUse), [9000, 750, 250]);
  assert.equal(g[1].exposure, 750);
  ctx.capFutureBp(g, 8000); assert.equal(g[1].bpUse, 0);
});
