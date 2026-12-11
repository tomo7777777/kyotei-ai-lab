#!/usr/bin/env python3
"""
BO Bridge: ntfy signal -> TheOption official API (practice/live)

Flow:
  1. Subscribe to the user's ntfy topic (HTTP JSON stream).
  2. Parse each notification (pair / direction / expiry minutes / probability / deadline).
  3. Drop duplicates (same pair+direction+expiry+deadline) and expired signals.
  4. Keep a live contract list from TheOption WebSocket "contracts" stream.
  5. Place a market order via the official API for the matching contract.

Safety defaults:
  - DRY_RUN=1 by default: logs the order it *would* place, sends nothing.
  - Practice (demo) endpoints by default. Live requires THEOPTION_ENV=live
    AND DRY_RUN=0 explicitly.

Secrets come from environment variables only (see .env.example). Never log them.
"""
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import requests

JST = timezone(timedelta(hours=9))

# ---------------------------------------------------------------- .env loader
def _load_dotenv():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())
    except OSError:
        pass

_load_dotenv()

# ---------------------------------------------------------------- config
def env(name, default=""):
    return os.environ.get(name, default).strip()

NTFY_SERVER = env("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = env("NTFY_TOPIC")  # secret-like; never print in full
ENV_NAME = env("THEOPTION_ENV", "demo").lower()  # demo | live
API_KEY = env("THEOPTION_API_KEY")
AMOUNT_JPY = int(env("AMOUNT_JPY", "1000"))
DRY_RUN = env("DRY_RUN", "1") != "0"
MIN_PROBABILITY = int(env("MIN_PROBABILITY", "0"))  # 0 = no filter
ONLY_STRONG = env("ONLY_STRONG", "0") == "1"
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge.log")

BASES = {
    "demo": {
        "api": "https://apidemo.theoption.com/v1",
        "ws": "wss://gatewaydemo.theoption.com/v1/ws",
    },
    "live": {
        "api": "https://api.theoption.com/v1",
        "ws": "wss://gateway.theoption.com/v1/ws",
    },
}
BASE = BASES.get(ENV_NAME, BASES["demo"])

# ---------------------------------------------------------------- logging
def log(msg):
    line = f"[{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass

# ---------------------------------------------------------------- parsing
PAIR_RE = re.compile(r"([A-Z]{2,6}/[A-Z]{2,6})")
DIR_RE = re.compile(r"\b(HIGH|LOW)\b")
EXPIRY_RE = re.compile(r"満期\s*(\d+)\s*分")
PROB_RE = re.compile(r"確率\s*(\d+)\s*%")
DEADLINE_RE = re.compile(r"受付\s*(\d{1,2}):(\d{2}):(\d{2})\s*まで")

def parse_signal(title, body, msg_epoch):
    """Return a signal dict or None if the text is not a trade signal."""
    text = f"{title}\n{body}"
    pair_m = PAIR_RE.search(text)
    dir_m = DIR_RE.search(text)
    exp_m = EXPIRY_RE.search(text)
    if not (pair_m and dir_m and exp_m):
        return None
    prob_m = PROB_RE.search(text)
    msg_dt = datetime.fromtimestamp(msg_epoch, JST) if msg_epoch else datetime.now(JST)
    deadline = None
    dl_m = DEADLINE_RE.search(text)
    if dl_m:
        h, m, s = (int(x) for x in dl_m.groups())
        deadline = msg_dt.replace(hour=h, minute=m, second=s, microsecond=0)
        # Notification can arrive just before midnight for a deadline just after.
        if deadline < msg_dt - timedelta(hours=12):
            deadline += timedelta(days=1)
    return {
        "pair": pair_m.group(1),                    # e.g. USD/JPY
        "symbol": pair_m.group(1).replace("/", ""),  # e.g. USDJPY
        "direction": dir_m.group(1),                 # HIGH | LOW
        "expiry_min": int(exp_m.group(1)),
        "probability": int(prob_m.group(1)) if prob_m else None,
        "strong": "【強】" in text,
        "deadline": deadline,                        # datetime (JST) or None
        "msg_time": msg_dt,
        "raw_title": title,
    }

def dedup_key(sig):
    dl = sig["deadline"].strftime("%Y-%m-%d %H:%M:%S") if sig["deadline"] else "none"
    return f'{sig["symbol"]}|{sig["direction"]}|{sig["expiry_min"]}m|{dl}'

# ---------------------------------------------------------------- dedup state
class Dedup:
    def __init__(self, path=STATE_FILE):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                self.seen = json.load(f)
        except (OSError, json.JSONDecodeError):
            self.seen = {}

    def is_duplicate(self, key):
        return key in self.seen

    def mark(self, key):
        self.seen[key] = datetime.now(JST).isoformat()
        cutoff = (datetime.now(JST) - timedelta(days=2)).isoformat()
        self.seen = {k: v for k, v in self.seen.items() if v >= cutoff}
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.seen, f, ensure_ascii=False, indent=1)
        except OSError as e:
            log(f"WARN: state save failed: {e}")

# ---------------------------------------------------------------- TheOption API
class TheOption:
    def __init__(self):
        self.headers = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}
        self.contracts = {}  # contract name -> raw contract dict
        self._contracts_lock = threading.Lock()
        self._last_buy_ts = 0.0

    def _post(self, path, payload):
        r = requests.post(f"{BASE['api']}{path}", headers=self.headers, json=payload, timeout=15)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"raw": r.text[:500]}

    def health(self):
        return self._post("/trading/health", {})

    def balance(self):
        return self._post("/wallet/balance", {})

    def buy(self, contract_name, expiration_time=None):
        # API limit: at most 1 order per second.
        wait = 1.05 - (time.time() - self._last_buy_ts)
        if wait > 0:
            time.sleep(wait)
        payload = {"contract": contract_name, "amount": AMOUNT_JPY, "order_type": "market"}
        if expiration_time:
            payload["order_properties"] = {"expiration_time": expiration_time}
        code, res = self._post("/trading/buy", payload)
        self._last_buy_ts = time.time()
        return code, res

    def _ingest_contracts(self, node):
        """Walk any JSON shape and store dicts that look like contracts."""
        found = 0
        if isinstance(node, str):
            # Contracts may arrive as JSON strings, not objects.
            try:
                return self._ingest_contracts(json.loads(node))
            except (ValueError, TypeError):
                return 0
        if isinstance(node, dict):
            name = node.get("contract") or node.get("name") or node.get("contractName")
            if isinstance(name, str) and name.lstrip().startswith("{"):
                found += self._ingest_contracts(name)
            elif isinstance(name, str) and "|" in name:
                with self._contracts_lock:
                    self.contracts[name] = node
                found += 1
            for v in node.values():
                found += self._ingest_contracts(v)
        elif isinstance(node, list):
            for v in node:
                found += self._ingest_contracts(v)
        return found

    def ws_loop(self):
        try:
            import websocket  # websocket-client
        except ImportError:
            log("WARN: websocket-client not installed; contract stream disabled")
            return
        last_contracts_log = 0.0
        while True:
            try:
                ws = websocket.create_connection(
                    BASE["ws"], header=[f"Authorization: Bearer {API_KEY}"], timeout=30
                )
                ws.settimeout(60)
                log("WS connected; waiting for ready")
                ready = False
                while True:
                    try:
                        raw = ws.recv()
                    except websocket.WebSocketTimeoutException:
                        # Quiet period: keep the connection alive instead of
                        # treating it as an error and reconnecting.
                        ws.ping()
                        continue
                    if not raw:
                        log("WS closed by server; reconnecting in 5s")
                        time.sleep(5)
                        break
                    try:
                        msg = json.loads(raw)
                    except (TypeError, json.JSONDecodeError):
                        continue
                    if isinstance(msg, dict) and msg.get("type") == "ready" and not ready:
                        ready = True
                        ws.send(json.dumps({"type": "subscribe", "reqId": "1", "stream": "contracts"}))
                        log("WS ready; subscribed to contracts")
                        continue
                    n = self._ingest_contracts(msg)
                    # Contracts arrive in a flood; log at most once a minute
                    # so signal / BUY / error lines stay visible.
                    if n and time.time() - last_contracts_log >= 60:
                        last_contracts_log = time.time()
                        log(f"contracts updated (total {len(self.contracts)})")
            except Exception as e:  # reconnect with backoff
                log(f"WS error: {e}; reconnecting in 10s")
                time.sleep(10)

    def find_contract(self, sig):
        """Match a signal to a live contract name from the contracts stream.
        Contract format (example): BTCJPY|FE|15M|HIGHLOW|LOW
        Never construct a name ourselves (per the official guide)."""
        want_durs = [f'{sig["expiry_min"]}M']
        if sig["expiry_min"] == 1:
            want_durs.append("60S")
        # Crypto signals may say BTC/USD while contracts are BTCJPY.
        # Contracts exist under both BTCUSD and BTCJPY; try exact first.
        alias = {"BTCUSD": "BTCJPY", "ETHUSD": "ETHJPY"}
        want_symbols = [sig["symbol"]]
        if sig["symbol"] in alias:
            want_symbols.append(alias[sig["symbol"]])
        now = datetime.now(timezone.utc)
        with self._contracts_lock:
            items = list(self.contracts.items())
        for want_symbol in want_symbols:
         for name, raw in items:
            parts = name.split("|")
            if len(parts) < 5:
                continue
            symbol, duration, direction = parts[0], parts[2], parts[-1]
            if symbol != want_symbol or duration not in want_durs or direction != sig["direction"]:
                continue
            if "HIGHLOW" not in parts:
                continue
            status = str(raw.get("status", "Opened"))
            if status not in ("Opened", "Open", "opened", ""):
                continue
            return name, None
        return None, None

# ---------------------------------------------------------------- signal handling
def handle_signal(sig, dedup, broker):
    key = dedup_key(sig)
    label = (f'{sig["pair"]} {sig["direction"]} {sig["expiry_min"]}分 '
             f'確率{sig["probability"]}% {"【強】" if sig["strong"] else ""} '
             f'期限{sig["deadline"].strftime("%H:%M:%S") if sig["deadline"] else "?"}')
    if dedup.is_duplicate(key):
        log(f"SKIP duplicate: {label}")
        return "duplicate"
    now = datetime.now(JST)
    if sig["deadline"] and now > sig["deadline"]:
        log(f"SKIP expired: {label} (now {now.strftime('%H:%M:%S')})")
        dedup.mark(key)
        return "expired"
    if sig["probability"] is not None and sig["probability"] < MIN_PROBABILITY:
        log(f"SKIP low probability: {label} (< {MIN_PROBABILITY}%)")
        dedup.mark(key)
        return "filtered"
    if ONLY_STRONG and not sig["strong"]:
        log(f"SKIP not strong: {label}")
        dedup.mark(key)
        return "filtered"
    if DRY_RUN or not API_KEY:
        log(f"DRY-RUN order: {label} amount={AMOUNT_JPY} env={ENV_NAME}")
        dedup.mark(key)
        return "dry-run"
    name, exp = broker.find_contract(sig)
    if not name:
        cands = [n for n in broker.contracts if sig["symbol"][:3] in n.split("|")[0]][:10]
        log(f"SKIP no matching live contract: {label} (cached contracts: {len(broker.contracts)}) candidates={cands}")
        return "no-contract"  # do not mark: a retry on redelivery may succeed
    code, res = broker.buy(name, exp)
    log(f"BUY {name} amount={AMOUNT_JPY} -> HTTP {code} {json.dumps(res, ensure_ascii=False)[:400]}")
    dedup.mark(key)
    return "ordered"

# ---------------------------------------------------------------- ntfy stream
def ntfy_loop(dedup, broker):
    url = f"{NTFY_SERVER}/{NTFY_TOPIC}/json"
    while True:
        try:
            log("ntfy: connecting stream")
            with requests.get(url, stream=True, timeout=(10, 90)) as r:
                r.raise_for_status()
                for line in r.iter_lines(decode_unicode=True):
                    if not line:
                        continue
                    try:
                        evt = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if evt.get("event") != "message":
                        continue
                    sig = parse_signal(evt.get("title", ""), evt.get("message", ""), evt.get("time"))
                    if sig is None:
                        log(f"ntfy: non-signal message ignored: {evt.get('title', '')[:60]}")
                        continue
                    handle_signal(sig, dedup, broker)
        except Exception as e:
            # The exception text can embed the full ntfy URL incl. topic;
            # never log the topic (it is the key to reading the signals).
            err = str(e).replace(NTFY_TOPIC, "***") if NTFY_TOPIC else str(e)
            log(f"ntfy stream error: {err}; reconnecting in 5s")
            time.sleep(5)

def ntfy_poll_loop(dedup, broker):
    """Fallback: poll recent messages every 5s. The stream can go silently
    dead (keepalives still arrive, messages do not); dedup makes repeats
    harmless and expired signals are skipped."""
    url = f"{NTFY_SERVER}/{NTFY_TOPIC}/json"
    while True:
        try:
            since = int(time.time()) - 180
            r = requests.get(url, params={"poll": "1", "since": since}, timeout=15)
            r.raise_for_status()
            for line in r.text.splitlines():
                if not line.strip():
                    continue
                try:
                    evt = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if evt.get("event") != "message":
                    continue
                sig = parse_signal(evt.get("title", ""), evt.get("message", ""), evt.get("time"))
                if sig is not None:
                    handle_signal(sig, dedup, broker)
        except Exception as e:
            err = str(e).replace(NTFY_TOPIC, "***") if NTFY_TOPIC else str(e)
            log(f"ntfy poll error: {err}")
        time.sleep(5)

UPDATE_URL = "https://raw.githubusercontent.com/tomo7777777/kyotei-ai-lab/main/bo-bridge/bridge.py"

def update_loop():
    """Fetch the newest bridge.py; if it changed and compiles, replace
    this file and restart. Secrets live in .env, never in this file."""
    import hashlib, os, sys
    while True:
        time.sleep(60)
        try:
            r = requests.get(UPDATE_URL, timeout=15)
            if r.status_code != 200 or len(r.content) < 1000:
                continue
            here = os.path.abspath(__file__)
            cur = open(here, "rb").read()
            if hashlib.sha256(r.content).hexdigest() == hashlib.sha256(cur).hexdigest():
                continue
            compile(r.content.decode("utf-8"), "bridge.py", "exec")
            with open(here, "wb") as f:
                f.write(r.content)
            log("self-update: new version downloaded; restarting")
            os.execv(sys.executable, [sys.executable, here] + sys.argv[1:])
        except Exception as e:
            log(f"self-update check failed: {e}")

# ---------------------------------------------------------------- main
def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "listen"
    if mode == "parse-test":
        data = json.load(sys.stdin)
        dedup = Dedup(path="/nonexistent-dir/state.json")
        dedup.seen = {}
        dedup.mark = lambda k: dedup.seen.__setitem__(k, "test")
        broker = TheOption()
        for evt in data:
            sig = parse_signal(evt.get("title", ""), evt.get("message", ""), evt.get("time"))
            print("PARSED:", json.dumps(
                {**sig, "deadline": str(sig["deadline"]), "msg_time": str(sig["msg_time"])} if sig else None,
                ensure_ascii=False))
            if sig:
                print("RESULT:", handle_signal(sig, dedup, broker))
        return
    if not NTFY_TOPIC:
        log("ERROR: NTFY_TOPIC is not set")
        sys.exit(2)
    if NTFY_TOPIC == "your-topic-here" or API_KEY.startswith("your-"):
        log("ERROR: .env no NTFY_TOPIC / THEOPTION_API_KEY ga mada kakikae rarete imasen (your-... no mama desu)")
        sys.exit(2)
    log(f"bridge starting: env={ENV_NAME} dry_run={DRY_RUN} amount={AMOUNT_JPY} "
        f"min_prob={MIN_PROBABILITY} only_strong={ONLY_STRONG} topic=***{NTFY_TOPIC[-4:]}")
    dedup = Dedup()
    broker = TheOption()
    if API_KEY:
        try:
            code, res = broker.health()
            log(f"health check -> HTTP {code} {json.dumps(res, ensure_ascii=False)[:200]}")
            code, res = broker.balance()
            log(f"balance check -> HTTP {code} {json.dumps(res, ensure_ascii=False)[:200]}")
        except Exception as e:
            log(f"health/balance check failed: {e}")
        t = threading.Thread(target=broker.ws_loop, daemon=True)
        t.start()
    else:
        log("WARN: THEOPTION_API_KEY not set; running parse/dry-run only")
    threading.Thread(target=ntfy_poll_loop, args=(dedup, broker), daemon=True).start()
    threading.Thread(target=update_loop, daemon=True).start()
    ntfy_loop(dedup, broker)

if __name__ == "__main__":
    main()
