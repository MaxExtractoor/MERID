"""Watch tail-window settlement-lane activity: candidates, selections, wire, fills."""
import json, os, re, sqlite3, sys, time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG = os.path.join(ROOT, "logs", "full.log")
PAT = re.compile(
    r"settlement|SETTLEMENT|tail_reserve|deep_min_edge|conditioned|"
    r"SUBMIT-REVALIDATION|reprice_would_cross|submit_depth|state=filled|"
    r"filled_count|order_intent_contract|EXECUTION-STAGE|no_trade_reason|"
    r"cost_basis_override|no_edge_below|no_positive_executable|"
    r"ORDER-SUBMIT|ack|RESTING|TOXIC|FILLED|ENTRY-IDEMPOTENCY|"
    r"settlement_convergence|TTE|seconds_to_expiry",
    re.I,
)
SEEN = set()

def tail_new_lines(f, pos):
    f.seek(pos)
    data = f.read()
    return data, f.tell()

def interesting(msg):
    return bool(PAT.search(msg))

def db_fills():
    out = []
    for db, tbl, tscol in [
        ("data/kalshi_fills.db", "kalshi_fills", "created_at"),
        ("data/fills_ledger.db", "fills", "created_at"),
    ]:
        p = os.path.join(ROOT, db)
        if not os.path.exists(p):
            continue
        try:
            con = sqlite3.connect(p, timeout=2)
            cur = con.execute(f"SELECT * FROM {tbl} ORDER BY rowid DESC LIMIT 3")
            cols = [d[0] for d in cur.description]
            for row in cur.fetchall():
                out.append((db, dict(zip(cols, row))))
            con.close()
        except Exception as e:
            out.append((db, {"err": str(e)[:80]}))
    return out

def main():
    dur = float(sys.argv[1]) if len(sys.argv) > 1 else 600
    deadline = time.time() + dur
    pos = os.path.getsize(LOG) if os.path.exists(LOG) else 0
    print(f"[watch] start {datetime.now(timezone.utc):%H:%M:%S} pos={pos} dur={dur}s", flush=True)
    last_db = 0
    with open(LOG, "r", encoding="utf-8", errors="replace") as f:
        while time.time() < deadline:
            try:
                chunk, pos = tail_new_lines(f, pos)
            except Exception:
                time.sleep(1); continue
            for line in chunk.splitlines():
                if not interesting(line):
                    continue
                try:
                    rec = json.loads(line)
                    msg = rec.get("message", "")
                    key = (rec.get("ts","")[:19], msg[:80])
                    if key in SEEN:
                        continue
                    SEEN.add(key)
                    print(f"{rec.get('ts','')[11:19]} {rec.get('logger','')[-28:]:28s} {msg[:230]}", flush=True)
                except Exception:
                    pass
            if time.time() - last_db > 20:
                last_db = time.time()
                for db, row in db_fills():
                    s = json.dumps(row, default=str)[:200]
                    print(f"  DB[{db}] {s}", flush=True)
            time.sleep(0.4)
    print("[watch] done", flush=True)

if __name__ == "__main__":
    main()
