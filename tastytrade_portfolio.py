r"""Tastytrade portfolio fetcher.

Authenticates to the Tastytrade API with OAuth2, pulls positions and buying
power for your account, and generates dashboard.html (the Options Portfolio
Manager) with your live data embedded. Run it interactively:

    py tastytrade_portfolio.py        (Windows)
    python3 tastytrade_portfolio.py   (macOS / Linux)

Tastytrade discontinued username/password session tokens on Dec 1 2025;
personal API access now uses an OAuth2 refresh token. One-time setup: on
tastytrade.com, open Manage > My Profile > API, create a personal OAuth
application (copy its client secret, shown only once) and then create a grant
to get a refresh token. See https://developer.tastytrade.com/oauth/.

Credentials are read, in order, from the TASTYTRADE_CLIENT_SECRET /
TASTYTRADE_REFRESH_TOKEN environment variables, from a KEY=VALUE file given
with --env-file, or from oauth.json in the app folder (Windows:
%LOCALAPPDATA%\TastytradePortfolio, macOS: ~/Library/Application Support/
TastytradePortfolio, Linux: ~/.config/TastytradePortfolio). If none is found,
the first run asks for them and saves oauth.json so later runs are
non-interactive.

Options: --account NUMBER, --vx LEVEL, --no-open, --env-file PATH, --book PATH,
--no-chains, --no-journal (run with --help for details).
Read-only: this script never sends, changes or cancels orders.
The refresh token doesn't expire (revoke it on the site anytime); each run
exchanges it for a short-lived (~15 min) access token.

Standard library only - no packages to install.
"""

import argparse
import base64
import getpass
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path

import diario
from diario import FUTURE_MULT, future_root, num

BASE = "https://api.tastyworks.com"

APP_DIR = diario.app_dir()
CONFIG_FILE = APP_DIR / "oauth.json"
SETTINGS_FILE = APP_DIR / "settings.json"  # last account used, for unattended runs
SCRIPT_DIR = Path(__file__).resolve().parent
TEMPLATE = SCRIPT_DIR / "dashboard-template.html"
OUTPUT_HTML = SCRIPT_DIR / "dashboard.html"
OUTPUT_JSON = SCRIPT_DIR / "portfolio.json"

# Option chains: how many screened names get real quotes, and which expiration.
CHAIN_LIMIT = 60
CHAIN_DTE = (30, 45, 60)       # min, ideal, max
CHAIN_STRIKES_PER_SIDE = 40
EARNINGS_WINDOW = 45           # no premium trade may span an earnings date
EARNINGS_EST_BUFFER = 7        # extra days when the date is only an estimate

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "tastytrade-portfolio-dashboard/1.0",
}


RETRY_STATUSES = {429, 500, 502, 503, 504}


def api(method, path, body=None, token=None, retries=3):
    """Call the API; retries rate limits (429), 5xx and network errors with backoff."""
    for attempt in range(retries + 1):
        try:
            return _api_once(method, path, body, token)
        except _Retryable as e:
            if attempt == retries:
                raise RuntimeError(str(e)) from None
            time.sleep(2 ** attempt)


class _Retryable(Exception):
    pass


def _api_once(method, path, body=None, token=None):
    req = urllib.request.Request(BASE + path, method=method)
    for k, v in HEADERS.items():
        req.add_header(k, v)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(req, data=data, timeout=30) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")
        if e.code in RETRY_STATUSES:
            raise _Retryable(f"{method} {path} -> HTTP {e.code}: {detail}") from None
        raise RuntimeError(f"{method} {path} -> HTTP {e.code}: {detail}") from None
    except urllib.error.URLError as e:  # DNS/TLS/offline - HTTPError subclasses this, so it stays second
        if "CERTIFICATE_VERIFY_FAILED" in str(e.reason):
            raise RuntimeError(
                f"{method} {path} -> SSL certificate error: {e.reason}\n"
                "On macOS with the python.org installer, run 'Install Certificates.command'"
                " from the Python folder in Applications.") from None
        raise _Retryable(f"{method} {path} -> network error: {e.reason}") from None
    # Timeouts and drops while READING the reply come raw, not as URLError; a
    # non-JSON body (a gateway's HTML page) is a ValueError.
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise _Retryable(f"{method} {path} -> bad or interrupted reply: {type(e).__name__}") from None


def load_env_file(path):
    """Read KEY=VALUE lines (e.g. a .env file) into os.environ. The file was asked for
    explicitly, so it wins over an older value exported in the shell profile."""
    for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        value = value.strip().strip('"').strip("'")
        if key and value:
            if os.environ.get(key, value) != value and key.startswith("TASTYTRADE_"):
                print(f"Note: the shell already had another {key}; using the one in {Path(path).name}.")
            os.environ[key] = value


def token_created(token):
    """When a refresh token was issued (it is a JWT), or None. Never shows the token."""
    try:
        part = token.split(".")[1]
        iat = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["iat"]
        return datetime.fromtimestamp(iat).strftime("%d/%m/%Y %H:%M")
    except (IndexError, KeyError, TypeError, ValueError, OSError):
        return None


def login():
    """Exchange a stored OAuth2 refresh token for a short-lived access token.

    On first run, prompts for the client secret and refresh token from a personal
    OAuth application/grant (tastytrade.com > Manage > My Profile > API) and saves
    them so later runs are non-interactive.
    """
    env_secret = os.environ.get("TASTYTRADE_CLIENT_SECRET")
    env_refresh = os.environ.get("TASTYTRADE_REFRESH_TOKEN")
    cfg = {}
    if env_secret and env_refresh:
        cfg = {"client_secret": env_secret, "refresh_token": env_refresh}
        source = os.environ.get("OPM_ENV_FILE") or "the TASTYTRADE_* environment variables"
    elif CONFIG_FILE.exists():
        source = str(CONFIG_FILE)
        try:
            cfg = json.loads(CONFIG_FILE.read_text())
        except (OSError, ValueError):
            cfg = {}
    else:
        source = str(CONFIG_FILE)

    client_secret = cfg.get("client_secret")
    refresh_token = cfg.get("refresh_token")
    if not (client_secret and refresh_token):
        if not sys.stdin.isatty():
            raise RuntimeError(
                "No Tastytrade credentials found. Set TASTYTRADE_CLIENT_SECRET and "
                "TASTYTRADE_REFRESH_TOKEN, pass --env-file, or run once interactively.")
        print("First-time OAuth2 setup.")
        print("On tastytrade.com: Manage > My Profile > API > OAuth Applications,")
        print("create a personal application and a grant, then paste the values")
        print("below (docs: https://developer.tastytrade.com/oauth/).")
        client_secret = client_secret or getpass.getpass("  Client secret: ").strip()
        refresh_token = refresh_token or getpass.getpass("  Refresh token: ").strip()
        save_oauth(client_secret, refresh_token)

    created = token_created(refresh_token)
    print(f"Credentials: {source}" + (f" (refresh token created {created})" if created else ""))
    try:
        resp = api("POST", "/oauth/token", {
            "grant_type": "refresh_token",
            "client_secret": client_secret,
            "refresh_token": refresh_token,
        })
    except RuntimeError as e:
        if "secret mismatch" in str(e).lower():
            raise RuntimeError(
                f"{e}\n\nThe refresh token is fine, but TASTYTRADE_CLIENT_SECRET belongs to another\n"
                "OAuth application (or was regenerated). Both must come from the same one.\n"
                f"Fix it in {source}.") from None
        if "HTTP 400" in str(e) or "HTTP 401" in str(e):
            raise RuntimeError(
                f"{e}\n\nThe tastytrade grant was revoked or the credentials are wrong.\n"
                "On tastytrade.com (Manage > My Profile > API > OAuth Applications) create a new\n"
                "grant and copy its refresh token.\n"
                + (f"Then delete {CONFIG_FILE} and run again to enter it."
                   if source == str(CONFIG_FILE) else f"Then replace TASTYTRADE_REFRESH_TOKEN in {source}.")
            ) from None
        raise
    token = resp.get("access_token") if isinstance(resp, dict) else None
    if not token:
        raise RuntimeError("No access_token in the /oauth/token response.")
    print("Logged in via OAuth2 (access token valid ~15 min).")
    return token


def save_oauth(client_secret, refresh_token):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    data = json.dumps({"client_secret": client_secret, "refresh_token": refresh_token})
    # Create owner-only from the start (no window where the secret is world-readable).
    fd = os.open(CONFIG_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    try:
        CONFIG_FILE.chmod(0o600)  # also tighten a file left by an older version
    except OSError:
        pass


def pick_account(token, wanted=None):
    resp = api("GET", "/customers/me/accounts", token=token)
    accounts = [it["account"] for it in resp["data"]["items"]
                if not it["account"].get("closed-at")]
    if not accounts:
        sys.exit("No open accounts found.")
    if wanted:
        for a in accounts:
            if a["account-number"] == wanted:
                print(f"Account: {wanted}")
                return remember_account(wanted)
        raise RuntimeError(f"Account {wanted} not found among open accounts: "
                           + ", ".join(a["account-number"] for a in accounts))
    if len(accounts) == 1:
        acct = accounts[0]["account-number"]
        print(f"Account: {acct}")
        return acct
    print("Accounts:")
    for i, a in enumerate(accounts, 1):
        print(f"  {i}. {a['account-number']}  {a.get('nickname') or a.get('account-type-name', '')}")
    if not sys.stdin.isatty():
        last = last_account()
        if any(a["account-number"] == last for a in accounts):
            print(f"Account: {last} (last one used)")
            return last
        raise RuntimeError("Several accounts found - pass --account NUMBER.")
    while True:
        choice = input(f"Pick account [1-{len(accounts)}]: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(accounts):
            return remember_account(accounts[int(choice) - 1]["account-number"])


def last_account():
    try:
        return json.loads(SETTINGS_FILE.read_text()).get("last_account")
    except (OSError, ValueError, AttributeError):
        return None


def remember_account(acct):
    """Keep the choice so the scheduled run doesn't have to ask."""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        SETTINGS_FILE.write_text(json.dumps({"last_account": acct}))
    except OSError:
        pass
    return acct


def first_num(d, *keys, positive=False):
    """First field that holds a number. 0 counts (a worthless option is worth 0),
    unless positive=True: a stock quoted at 0 is a missing quote."""
    for k in keys:
        v = num(d.get(k))
        if v is not None and (v > 0 or not positive):
            return v
    return None


def parse_occ(symbol):
    """Decode an OCC option symbol like 'AAPL  260711P00180000'."""
    parts = symbol.split()
    if len(parts) < 2:
        return None
    tail = parts[-1]
    if len(tail) != 15:
        return None
    yymmdd, cp, strike8 = tail[:6], tail[6], tail[7:]
    if cp not in "CP" or not (yymmdd + strike8).isdigit():
        return None
    return {
        "symbol": parts[0],
        "expiration": f"20{yymmdd[0:2]}-{yymmdd[2:4]}-{yymmdd[4:6]}",
        "type": "call" if cp == "C" else "put",
        "strike": int(strike8) / 1000.0,
    }


def parse_future_option(symbol):
    """Decode a future-option symbol tail like './MCLQ6MCOQ6 260716P70'. The API also
    sends it without the space: './MESM7MS2EK7270514P5000'.

    Returns expiration/type/strike from the trailing '<YYMMDD><C|P><strike>'
    token; the underlying comes from the position's underlying-symbol field.
    """
    tail = symbol.split()[-1]
    m = re.search(r"(\d{6})([CP])(\d+(?:\.\d+)?)$", tail)
    if not m:
        return None
    yymmdd, cp, strike = m.group(1), m.group(2), m.group(3)
    return {
        "expiration": f"20{yymmdd[0:2]}-{yymmdd[2:4]}-{yymmdd[4:6]}",
        "type": "call" if cp == "C" else "put",
        "strike": float(strike),
    }


def fetch_marks(token, symbols):
    """Best-effort current prices for underlyings (equities and futures)."""
    if not symbols:
        return {}
    equities = sorted(s for s in symbols if not s.startswith("/"))
    futures = sorted(s for s in symbols if s.startswith("/"))
    params = []
    if equities:
        params.append("equity=" + urllib.parse.quote(",".join(equities), safe=','))
    if futures:
        params.append("future=" + urllib.parse.quote(",".join(futures), safe=','))
    if not params:
        return {}
    try:
        resp = api("GET", "/market-data/by-type?" + "&".join(params), token=token)
        marks = {}
        for it in items_of(resp):
            mark = first_num(it, "mark", "last", "close", positive=True)
            if mark:
                marks[it.get("symbol")] = mark
        return marks
    except (RuntimeError, KeyError) as e:
        print(f"  (couldn't fetch underlying quotes - fill prices in the dashboard: {e})")
        return {}


def fetch_option_marks(token, items):
    """Best-effort live marks for the option legs, keyed by option symbol.

    The position payload only carries `close-price` (the previous session's
    close). The dashboard derives "% of max profit captured" - and therefore the
    close-at-50% rule - from these, so a stale price mis-times the exit signal.
    Falls back silently to the close when the quote endpoint is unavailable.
    """
    by_type = {"equity-option": [], "future-option": []}
    for it in items:
        key = {"Equity Option": "equity-option", "Future Option": "future-option"}.get(
            it.get("instrument-type"))
        if key and it.get("symbol"):
            by_type[key].append(it["symbol"])

    marks = {}
    for key, syms in by_type.items():
        for batch in chunks(syms, 40):  # option symbols are long - keep the URL short
            try:
                q = urllib.parse.quote(",".join(batch), safe=',')
                resp = api("GET", f"/market-data/by-type?{key}={q}", token=token)
            except RuntimeError as e:
                print(f"  (couldn't fetch option marks - using previous close: {e})")
                continue
            for quote in items_of(resp):
                mark = first_num(quote, "mark", "last", "close")
                if mark is not None and quote.get("symbol"):
                    marks["".join(quote["symbol"].split())] = mark
    return marks


def build_positions(token, acct):
    resp = api("GET", f"/accounts/{acct}/positions", token=token)
    items = [it for it in items_of(resp) if it.get("symbol")]
    positions, skipped, underlyings = [], [], set()

    for it in items:
        underlyings.add(it["symbol"] if it.get("instrument-type") == "Future"
                        else it.get("underlying-symbol") or it["symbol"])
    marks = fetch_marks(token, underlyings)
    opt_marks = fetch_option_marks(token, items)

    for it in items:
        itype = it.get("instrument-type", "")
        qty = num(it.get("quantity")) or 0
        if it.get("quantity-direction") == "Short":
            qty = -abs(qty)
        avg_open = num(it.get("average-open-price"))
        close = num(it.get("close-price"))
        opt_mark = opt_marks.get("".join(it["symbol"].split()), close)  # live mark, else previous close
        # An outright future's underlying-symbol is only the root ('/MES').
        und_sym = it["symbol"] if itype == "Future" else it.get("underlying-symbol") or it["symbol"]
        und_price = marks.get(und_sym) or (close if itype == "Equity" else None) or 0

        if itype == "Equity":
            positions.append({
                "symbol": it["symbol"], "type": "stock", "qty": qty,
                "costBasis": avg_open or 0, "underlyingPrice": und_price,
            })
        elif itype == "Equity Option":
            occ = parse_occ(it["symbol"])
            if not occ:
                skipped.append(it["symbol"])
                continue
            side = "short" if qty < 0 else "long"
            pos = {
                "symbol": occ["symbol"], "type": occ["type"], "side": side,
                "strike": occ["strike"], "expiration": occ["expiration"],
                "qty": abs(qty), "currentPrice": opt_mark,
                "underlyingPrice": marks.get(und_sym) or 0,
            }
            pos["credit" if side == "short" else "cost"] = avg_open
            positions.append(pos)
        elif itype == "Future Option":
            fo = parse_future_option(it["symbol"])
            if not fo:
                skipped.append(it["symbol"])
                continue
            side = "short" if qty < 0 else "long"
            mult = num(it.get("multiplier")) or FUTURE_MULT.get(future_root(und_sym))
            pos = {
                "symbol": und_sym, "type": fo["type"], "side": side,
                "strike": fo["strike"], "expiration": fo["expiration"],
                "qty": abs(qty), "currentPrice": opt_mark,
                "underlyingPrice": marks.get(und_sym) or 0, "future": True,
            }
            if mult:
                pos["multiplier"] = mult
            pos["credit" if side == "short" else "cost"] = avg_open
            positions.append(pos)
        elif itype == "Future":
            pos = {
                "symbol": und_sym, "type": "stock", "qty": qty,
                "costBasis": avg_open or 0,
                "underlyingPrice": marks.get(und_sym) or close or 0, "future": True,
            }
            mult = num(it.get("multiplier")) or FUTURE_MULT.get(future_root(und_sym))
            if mult:
                pos["multiplier"] = mult
            positions.append(pos)
        else:
            skipped.append(f"{it['symbol']} ({itype})")

    if skipped:
        print("  Skipped (not supported by the analyzer): " + ", ".join(skipped))
    return positions


def fetch_balances(token, acct):
    """Return (net_liq, option_bp, stock_bp) from the account balances.

    option_bp = derivative buying power (available for options);
    stock_bp  = equity buying power (available for stock, ~2x net liq on Reg-T).
    Total capital deployed is net_liq - option_bp (the broker's BP usage).
    """
    resp = api("GET", f"/accounts/{acct}/balances", token=token)
    d = resp.get("data") or {}
    net_liq = num(d.get("net-liquidating-value"))
    option_bp = num(d.get("derivative-buying-power"))
    stock_bp = num(d.get("equity-buying-power"))
    print(f"  Net liq: {net_liq}   Option BP: {option_bp}   Stock BP: {stock_bp}")
    return net_liq, option_bp, stock_bp


def chunks(seq, n=90):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def next_earnings(raw, today=None):
    """(ISO date, is_estimate) of the next report.

    The API often still carries the LAST report. Reports come about every 91 days,
    so roll it forward and mark it as an estimate; a date more than 120 days old
    says the feed is stale, and unknown (None) is the honest answer.
    """
    try:
        d = date.fromisoformat(str(raw or "")[:10])
    except ValueError:
        return None, False
    today = today or date.today()
    if d >= today:
        return d.isoformat(), False
    if (today - d).days > 120:
        return None, False
    while d < today:
        d += timedelta(days=91)
    return d.isoformat(), True


def fetch_market_metrics(token, symbols):
    """Best-effort IVR / liquidity / beta / earnings per symbol (batched)."""
    metrics = {}
    for batch in chunks(list(symbols)):
        try:
            q = ",".join(sorted(batch))
            resp = api("GET", f"/market-metrics?symbols={urllib.parse.quote(q, safe=',')}", token=token)
        except RuntimeError as e:
            print(f"  (couldn't fetch market metrics - screen shows '?': {e})")
            continue
        for it in items_of(resp):
            sym = it.get("symbol")
            if not sym:
                continue
            ivr = first_num(it, "implied-volatility-index-rank", "tos-implied-volatility-index-rank")
            liq = first_num(it, "liquidity-rating", "liquidity-rank", "liquidity-value")
            earn, est = next_earnings(it["earnings"].get("expected-report-date")
                                      if isinstance(it.get("earnings"), dict) else None)
            metrics[sym] = {
                # The API always sends a fraction (0.012 = IVR 1.2). Converted here,
                # once: guessing the unit from the size reads IVR 0.7 as 70.
                "ivr": round(min(max(ivr, 0), 1) * 100, 1) if ivr is not None else None,
                # Raw IV as a fraction (1.8 = 180%).
                "iv": num(it.get("implied-volatility-index")),
                "liquidity": int(liq) if liq is not None else None,
                "beta": num(it.get("beta")),
                "earningsDate": earn, "earningsEst": est,
            }
    return metrics


def fetch_quotes(token, symbols):
    """Best-effort price + 52-week high/low per symbol (batched)."""
    quotes = {}
    for batch in chunks(list(symbols)):
        try:
            q = ",".join(sorted(batch))
            resp = api("GET", f"/market-data/by-type?equity={urllib.parse.quote(q, safe=',')}", token=token)
        except RuntimeError as e:
            print(f"  (couldn't fetch watchlist quotes: {e})")
            continue
        for it in items_of(resp):
            sym = it.get("symbol")
            if not sym:
                continue
            quotes[sym] = {
                "price": first_num(it, "mark", "last", "close", positive=True),
                "yearHigh": num(it.get("year-high-price")),
                "yearLow": num(it.get("year-low-price")),
            }
    return quotes


def build_watchlist(token):
    """Pull the user's Tastytrade watchlists and enrich each equity symbol with
    the metrics the dashboard screens on (price, IVR, liquidity, beta, earnings,
    52-week range). Returns a list of dicts ready for the dashboard."""
    try:
        resp = api("GET", "/watchlists", token=token)
    except RuntimeError as e:
        print(f"  (couldn't fetch watchlists: {e})")
        return []
    first_list, order = {}, []
    for wl in items_of(resp):
        name = wl.get("name") or "Watchlist"
        for entry in wl.get("watchlist-entries") or []:
            if not isinstance(entry, dict):
                continue
            sym = entry.get("symbol")
            itype = (entry.get("instrument-type") or "").lower()
            if not sym or sym.startswith("/") or " " in sym:
                continue  # skip futures and option symbols
            if itype and "equity" not in itype and "etf" not in itype:
                continue
            if sym not in first_list:
                first_list[sym] = name
                order.append(sym)
    if not order:
        print("  No equity symbols found in your watchlists.")
        return []
    print(f"  {len(order)} watchlist symbols - fetching metrics and quotes...")
    metrics = fetch_market_metrics(token, order)
    quotes = fetch_quotes(token, order)
    watchlist = []
    for sym in order:
        m = metrics.get(sym, {})
        qv = quotes.get(sym, {})
        watchlist.append({
            "symbol": sym, "list": first_list[sym],
            "price": qv.get("price"), "ivr": m.get("ivr"), "iv": m.get("iv"),
            "liquidity": m.get("liquidity"), "beta": m.get("beta"),
            "earningsDate": m.get("earningsDate"), "earningsEst": m.get("earningsEst", False),
            "yearHigh": qv.get("yearHigh"), "yearLow": qv.get("yearLow"),
        })
    return watchlist


def items_of(resp):
    """data.items as a list, whatever the endpoint wrapped it in."""
    data = resp.get("data") if isinstance(resp, dict) else None
    if isinstance(data, dict):
        data = data.get("items", data)
    if isinstance(data, dict):
        data = [data]
    return [x for x in data or [] if isinstance(x, dict)]


def chain_shortlist(watchlist, held, today=None):
    """Names that pass the entry filters - the only ones worth a chain request."""
    today = today or date.today()
    out = []
    for w in watchlist:
        if w["symbol"] in held or not w.get("price") or not w.get("iv"):
            continue
        if (w.get("ivr") or 0) <= 30 or (w.get("liquidity") or 0) < 3:
            continue
        if w.get("earningsDate"):
            days = (date.fromisoformat(w["earningsDate"]) - today).days
            if days <= EARNINGS_WINDOW + (EARNINGS_EST_BUFFER if w.get("earningsEst") else 0):
                continue
        out.append(w)
    out.sort(key=lambda w: -w["ivr"])
    return out[:CHAIN_LIMIT]


def pick_expiration(expirations, today=None, before=None):
    """Closest to 45 DTE inside 30-60, preferring the monthly cycle, and never on
    or after `before` (ISO date of the next earnings, already with its margin)."""
    today = today or date.today()
    lo, ideal, hi = CHAIN_DTE
    ok = []
    for e in expirations:
        try:
            dte = (date.fromisoformat(e["expiration-date"]) - today).days
        except (KeyError, TypeError, ValueError):
            continue
        if lo <= dte <= hi and e.get("strikes") and (not before or e["expiration-date"] < before):
            # Monthlies are more liquid: a weekly must be 10+ days closer to win.
            ok.append((abs(dte - ideal) + (0 if e.get("expiration-type") == "Regular" else 10), dte, e))
    return min(ok, key=lambda x: x[:2])[1:] if ok else (None, None)


def thin(seq, n):
    """At most n items, evenly spread, keeping both ends."""
    if len(seq) <= n:
        return seq
    return [seq[round(i * (len(seq) - 1) / (n - 1))] for i in range(n)]


def fetch_chain(token, w):
    """OTM quotes for one name: {expiration, dte, puts, calls} with rows
    [strike, bid, ask]. None when there is nothing usable."""
    resp = api("GET", f"/option-chains/{urllib.parse.quote(w['symbol'], safe='')}/nested", token=token)
    # Skip adjusted contracts (after a split or merger they don't deliver 100 shares).
    exps = [e for it in items_of(resp) if num(it.get("shares-per-contract") or 100) == 100
            and (it.get("root-symbol") or w["symbol"]) == w["symbol"]
            for e in (it.get("expirations") or [])]
    before = w.get("earningsDate")
    if before and w.get("earningsEst"):
        before = (date.fromisoformat(before) - timedelta(days=EARNINGS_EST_BUFFER)).isoformat()
    dte, exp = pick_expiration(exps, before=before)
    if not exp:
        return None
    price, reach = w["price"], 2.4 * w["price"] * w["iv"] * (dte / 365) ** 0.5
    puts, calls = [], []
    for st in exp["strikes"]:
        k = num(st.get("strike-price"))
        if k is None:
            continue
        if price - reach <= k <= price and st.get("put"):
            puts.append((k, st["put"]))
        if price <= k <= price + reach and st.get("call"):
            calls.append((k, st["call"]))
    puts = thin(sorted(puts), CHAIN_STRIKES_PER_SIDE)
    calls = thin(sorted(calls), CHAIN_STRIKES_PER_SIDE)
    quotes = {}
    for batch in chunks([s for _, s in puts + calls], 40):
        q = urllib.parse.quote(",".join(batch), safe=",")
        for it in items_of(api("GET", f"/market-data/by-type?equity-option={q}", token=token)):
            bid, ask = num(it.get("bid")), num(it.get("ask"))
            if it.get("symbol") and bid is not None and ask and ask >= bid:
                quotes[" ".join(it["symbol"].split())] = (bid, ask)

    def rows(side):
        return [[k, *quotes[" ".join(s.split())]] for k, s in side if " ".join(s.split()) in quotes]

    out = {"expiration": exp["expiration-date"], "dte": dte, "puts": rows(puts), "calls": rows(calls)}
    return out if out["puts"] or out["calls"] else None


def fetch_chains(token, watchlist, held):
    """Real chains for the shortlist. A failure on one name only loses that name:
    the dashboard falls back to its estimate and says so on the card."""
    short = chain_shortlist(watchlist, held)
    if not short:
        return {}
    print(f"Fetching option chains for {len(short)} screened names...")
    chains, failed, outage = {}, [], 0
    for w in short:
        if outage >= 3:  # the endpoint is down: don't spend minutes on retries
            failed.append(w["symbol"])
            continue
        try:
            c = fetch_chain(token, w)
            outage = 0
        except RuntimeError as e:
            c = None
            outage = 0 if "HTTP 404" in str(e) else outage + 1
        except (KeyError, TypeError, ValueError, AttributeError):
            c = None
        if c:
            chains[w["symbol"]] = c
        else:
            failed.append(w["symbol"])
    print(f"  {len(chains)} chains with quotes."
          + (f" No quotes for: {', '.join(failed)}" if failed else ""))
    return chains


def fetch_vx(token, today=None):
    """(level, source) - front monthly /VX future, else the VIX index, else None."""
    today = today or date.today()
    try:
        futs = []
        for f in items_of(api("GET", "/instruments/futures?product-code[]=VX", token=token)):
            sym, exp = f.get("symbol") or "", (f.get("expiration-date") or "")[:10]
            if re.match(r"^/VX[FGHJKMNQUVXZ]\d{1,2}$", sym) and exp > today.isoformat():
                futs.append((exp, sym))
        if futs:
            sym = min(futs)[1]
            level = fetch_marks(token, {sym}).get(sym)
            if level:
                return level, sym
    except (RuntimeError, AttributeError) as e:
        print(f"  (couldn't fetch /VX futures: {e})")
    try:
        for it in items_of(api("GET", "/market-data/by-type?index=VIX", token=token)):
            level = first_num(it, "mark", "last", "close", positive=True)
            if level:
                return level, "VIX (índice)"
    except (RuntimeError, AttributeError) as e:
        print(f"  (couldn't fetch the VIX index: {e})")
    return None, None


# Futures have no beta of their own: use the ETF on the same underlying.
FUTURE_PROXY = {
    "/ES": "SPY", "/MES": "SPY", "/NQ": "QQQ", "/MNQ": "QQQ", "/RTY": "IWM", "/M2K": "IWM",
    "/YM": "DIA", "/MYM": "DIA", "/CL": "USO", "/MCL": "USO", "/QM": "USO",
    "/NG": "UNG", "/MNG": "UNG", "/GC": "GLD", "/MGC": "GLD", "/SI": "SLV", "/SIL": "SLV",
    "/ZB": "TLT", "/UB": "TLT", "/ZN": "IEF",
    "/6E": "FXE", "/6J": "FXY", "/6B": "FXB", "/6A": "FXA", "/6C": "FXC", "/6S": "FXF",
}


def fetch_betas(token, positions):
    """({symbol: beta}, SPY price, metrics) for the beta-weighted delta."""
    syms = {p["symbol"] for p in positions}
    proxy = {s: FUTURE_PROXY.get(future_root(s)) if s.startswith("/") else s for s in syms}
    metrics = fetch_market_metrics(token, {v for v in proxy.values() if v} | {"SPY"})
    betas = {s: 1.0 if v == "SPY" else (metrics.get(v) or {}).get("beta") for s, v in proxy.items()}
    return ({s: b for s, b in betas.items() if b is not None},
            fetch_marks(token, {"SPY"}).get("SPY"), metrics)


def update_journal(token, acct, payload, metrics, book):
    """Save the run, import transactions, reconcile. Never raises: the journal
    must not cost you the dashboard."""
    try:
        con = diario.connect()
    except Exception as e:
        print(f"  (journal unavailable: {e})")
        return {"erro": f"Diário indisponível: {e}"}
    try:
        diario.save_run(con, acct, payload, metrics)
        aviso = None
        try:
            new = diario.import_transactions(con, api, token, acct)
            print(f"  {new} new transactions imported.")
        except Exception as e:
            aviso = f"Não consegui importar todas as transações: {e}".replace(acct, "(conta)")
            print(f"  ({aviso})")
        out = diario.summary(con, acct, payload["data"]["positions"], book)
        if aviso:
            out["avisos"].insert(0, aviso)
        try:
            diario.export_csv(out)
        except OSError as e:  # e.g. the CSV is open in Excel
            out["avisos"].append(f"Não consegui escrever {diario.CSV_EXPORT.name}: {e}")
        return out
    except Exception as e:
        print(f"  (journal failed: {e})")
        return {"erro": f"Diário indisponível: {e}"}
    finally:
        con.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Fetch Tastytrade positions and build dashboard.html.")
    p.add_argument("--account", help="account number to use (skips the prompt)")
    p.add_argument("--vx", type=lambda v: float(v.replace(",", ".")),
                   help="current /VX level (default: read from the API)")
    p.add_argument("--no-open", action="store_true", help="don't open the dashboard in a browser")
    p.add_argument("--book", help="path to Trading_book.xlsx (read-only; default: parent folder)")
    p.add_argument("--no-chains", action="store_true", help="skip option chains (faster, estimates only)")
    p.add_argument("--no-journal", action="store_true", help="don't record this run in the journal")
    p.add_argument("--env-file", help="KEY=VALUE file with TASTYTRADE_CLIENT_SECRET and "
                                      "TASTYTRADE_REFRESH_TOKEN")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.env_file:
        load_env_file(args.env_file)
        os.environ["OPM_ENV_FILE"] = str(Path(args.env_file).expanduser().resolve())
    print("Tastytrade Portfolio Dashboard")
    print("-" * 40)
    token = login()
    acct = pick_account(token, args.account)
    print("Fetching positions...")
    positions = build_positions(token, acct)
    print(f"  {len(positions)} positions mapped.")
    net_liq, option_bp, stock_bp = fetch_balances(token, acct)

    # Pull the account's own watchlists, enriched with everything the screen needs
    # (price, IVR, raw IV, liquidity, earnings, 52-week range), and embed them so
    # the dashboard has candidates on first open. The 52-week ranges are embedded
    # separately too, as a lookup that fills in a manually uploaded CSV - that raw
    # export has no 52-week columns (near-high / near-low rule).
    print("Fetching watchlist metrics and 52-week ranges...")
    api_wl = build_watchlist(token)
    ranges = {w["symbol"]: [w["yearLow"], w["yearHigh"]]
              for w in api_wl if w.get("yearLow") is not None and w.get("yearHigh") is not None}
    print(f"  {len(api_wl)} candidates embedded; 52-week ranges for {len(ranges)} symbols.")

    betas, spy_price, held_metrics = fetch_betas(token, positions)
    held = {p["symbol"] for p in positions}
    chains = {} if args.no_chains else fetch_chains(token, api_wl, held)

    vix, vix_source = args.vx, "--vx"
    if vix is None:
        vix, vix_source = fetch_vx(token)
        if vix is not None:
            print(f"  /VX: {vix} ({vix_source})")
    while vix is None and sys.stdin.isatty():
        raw = input("/VX level (Enter to set later in the dashboard): ").strip()
        if not raw:
            break
        try:
            vix, vix_source = float(raw.replace(",", ".")), "manual"
            break
        except ValueError:
            print("  Enter a number like 16.7, or just press Enter.")

    payload = {
        # Units are declared, never guessed: IVR 0-100, IV as a fraction.
        "data": {"positions": positions, "watchlist": api_wl,
                 "units": {"ivr": "percent", "iv": "fraction"}},
        "netLiq": net_liq,
        "optionBp": option_bp,
        "stockBp": stock_bp,
        "vix": vix,
        "vixSource": vix_source,
        "asOf": date.today().isoformat(),
        "fetchedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "ranges": ranges,
        "chains": chains,
        "betas": betas,
        "spyPrice": spy_price,
    }
    if not args.no_journal:
        print("Updating the journal...")
        ivrs = {w["symbol"]: w for w in api_wl}
        ivrs.update({s: m for s, m in held_metrics.items() if s not in ivrs})
        payload["journal"] = update_journal(token, acct, payload, ivrs, args.book)
    OUTPUT_JSON.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    html = TEMPLATE.read_text(encoding="utf-8")
    marker_start, marker_end = "/*__DATA__*/", "/*__END__*/"
    a = html.index(marker_start)
    b = html.index(marker_end) + len(marker_end)
    # The payload lands inside a <script> block, where "</script>" or "<!--" in any
    # string would break the page. \\u003c is the same character once parsed.
    embedded = json.dumps(payload).replace("<", "\\u003c")
    html = html[:a] + embedded + html[b:]
    OUTPUT_HTML.write_text(html, encoding="utf-8")

    print(f"\nDashboard written to {OUTPUT_HTML}")
    if api_wl:
        print("Your watchlists are already screened in it. To score a different list,")
        print("click 'Upload watchlist CSV' and drop the export.")
    else:
        print("Next: in the dashboard, click 'Upload watchlist CSV' and drop your")
        print("watchlist export to screen it for the top trade candidates.")
    if not args.no_open:
        webbrowser.open(OUTPUT_HTML.as_uri())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nCancelled.")
    except (RuntimeError, OSError) as e:
        sys.exit(f"\nError: {e}")
