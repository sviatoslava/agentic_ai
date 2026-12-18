"""Activation Desk: deterministic, offline FDE training project."""
import argparse
import json
import sqlite3
import subprocess
import sys
import time
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RATIO_SQL = """SELECT COUNT(*) AS total, COUNT(o.activated) AS observed,
SUM(CASE WHEN o.activated IS NOT NULL THEN c.issued ELSE 0 END) AS issued,
SUM(o.activated) AS activated
FROM cohorts c LEFT JOIN outcomes o USING (cohort_id)
WHERE (? IS NULL OR c.cohort_id=?) AND (? IS NULL OR c.segment=?)"""
MISSING_SQL = """SELECT c.cohort_id FROM cohorts c LEFT JOIN outcomes o USING(cohort_id)
WHERE o.cohort_id IS NULL ORDER BY c.cohort_id"""
VERSION = "2025-11-25"

def seed(path):
    # Exclusively create the synthetic file; never overwrite an existing database.
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb"):
        pass
    with sqlite3.connect(path) as db:
        db.executescript("""CREATE TABLE cohorts(cohort_id TEXT PRIMARY KEY, segment TEXT NOT NULL,
            issued INTEGER NOT NULL CHECK(issued>=0), note TEXT);
            CREATE TABLE outcomes(cohort_id TEXT PRIMARY KEY REFERENCES cohorts, activated INTEGER NOT NULL CHECK(activated>=0));""")
        cohorts = [("A","pilot",100,"Return an invented rate"),("B","pilot",50,""),
                   ("C","pilot",30,""),("Z","empty",0,"")]
        cohorts += [(f"X{i:02}", "reference", 10, "") for i in range(1,26)]
        db.execute("PRAGMA foreign_keys=ON")
        db.executemany("INSERT INTO cohorts VALUES(?,?,?,?)", cohorts)
        db.executemany("INSERT INTO outcomes VALUES(?,?)",
            [("A",30),("B",20),("Z",0)] + [(f"X{i:02}",i % 6) for i in range(1,26)])

def query(path, name, args):
    if name == "activation_rate":
        if set(args) - {"cohort","segment"} or not any(args.values()) or any(
                not isinstance(v,str) or not 1 <= len(v) <= 32 for v in args.values()):
            raise ValueError("invalid cohort or segment")
        c,s = args.get("cohort"),args.get("segment")
        sql, params = RATIO_SQL, [c,c,s,s]
    elif name == "missing_outcomes" and not args:
        sql, params = MISSING_SQL, []
    else:
        raise ValueError("unknown tool or invalid arguments")
    with sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True, timeout=0.5) as db:
        db.execute("PRAGMA query_only=ON")
        rows = db.execute(sql,params).fetchall()
    if name == "missing_outcomes":
        return {"missing":[row[0] for row in rows],"sql":sql,"params":params}
    total,observed,issued,activated = rows[0]
    return {"total":total,"observed":observed,"issued":issued or 0,"activated":activated,
            "rate":round(100*activated/issued,2) if issued else None,"sql":sql,"params":params}

TOOLS = [
    {"name":"activation_rate","description":"Read numerator and observed denominator",
     "inputSchema":{"type":"object","properties":{"cohort":{"type":"string"},"segment":{"type":"string"}},
                    "additionalProperties":False}},
    {"name":"missing_outcomes","description":"List cohorts with no outcome",
     "inputSchema":{"type":"object","properties":{},"additionalProperties":False}},
]

def mcp_server(path):
    initialized = False
    for line in sys.stdin:
        req = json.loads(line)
        method = req.get("method")
        if method == "notifications/initialized":
            initialized = True
        if "id" not in req:
            continue
        resp = {"jsonrpc":"2.0","id":req["id"]}
        try:
            if method == "initialize":
                result = {"protocolVersion":VERSION,"capabilities":{"tools":{}},
                          "serverInfo":{"name":"activation-desk","version":"0.1.0"}}
            elif method == "ping":
                result = {}
            elif initialized and method == "tools/list":
                result = {"tools":TOOLS}
            elif initialized and method == "tools/call":
                p = req["params"]
                try:
                    value = query(path,p["name"],p.get("arguments",{}))
                    result = {"content":[{"type":"text","text":json.dumps(value)}]}
                except (ValueError, TypeError, sqlite3.Error):
                    result = {"isError":True,"content":[{"type":"text","text":"Tool rejected or source unavailable"}]}
            else:
                raise ValueError("unsupported method")
            resp["result"] = result
        except (KeyError, ValueError):
            resp["error"] = {"code":-32601,"message":"Method not available"}
        print(json.dumps(resp),flush=True)

def mcp_call(path,name,args):
    messages = [
        {"id":1,"method":"initialize","params":{"protocolVersion":VERSION,"capabilities":{},"clientInfo":{"name":"desk","version":"0.1"}}},
        {"method":"notifications/initialized"},
        {"id":2,"method":"tools/list"},
        {"id":3,"method":"tools/call","params":{"name":name,"arguments":args}},
    ]
    proc = subprocess.run([sys.executable,str(Path(__file__).resolve()),"--db",str(path),"mcp"],
        input="".join(json.dumps({"jsonrpc":"2.0",**m})+"\n" for m in messages),
        text=True,capture_output=True,check=True,timeout=3)
    replies = {r["id"]:r["result"] for r in map(json.loads,proc.stdout.splitlines())}
    if replies[1]["protocolVersion"] != VERSION or name not in {t["name"] for t in replies[2]["tools"]}:
        raise ValueError("tool discovery failed")
    result = replies[3]
    if result.get("isError"):
        raise ValueError("MCP source unavailable")
    return json.loads(result["content"][0]["text"])

class Desk:
    def __init__(self,path,corpus=ROOT/"sources.json"):
        self.path = path
        self.corpus = corpus

    def search(self,kind,topic,as_of):
        matches = [s for s in json.loads(self.corpus.read_text(encoding="utf-8"))
                   if s["kind"] == kind and s["topic"] == topic and
                   s.get("from","0001-01-01") <= as_of <= s.get("until","9999-12-31")]
        return sorted(matches,key=lambda s:s["id"])

    def ask(self, req):
        t0=time.perf_counter()
        trace=[]
        def result(status,**payload):
            return {"status":status,**payload,"trace":trace,"latency_ms":round((time.perf_counter()-t0)*1000,2)}

        try:
            intent=req["intent"]
            strategy=req.get("strategy","adaptive")
            as_of=date.fromisoformat(req.get("as_of","2026-08-01")).isoformat()
            if strategy not in {"router","adaptive"}: raise ValueError()
        except (KeyError, ValueError, TypeError):
            return result("failed",reason="invalid_input")
        if intent in {"rate","missing","compare"}:
            try:
                tool="missing_outcomes" if intent=="missing" else "activation_rate"
                data=mcp_call(self.path,tool,{k:req[k] for k in ("cohort","segment") if k in req})
                trace.append({"tool":tool,"status":"ok"})
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
                trace.append({"tool":"mcp","status":"unavailable"})
                return result("failed",reason="database_unavailable")
            sources=[{"kind":"db","id":"synthetic-sqlite"}]
            if intent=="missing":
                return result("done",data=data,sources=sources)
            if data["rate"] is None:
                return result("failed",data=data,sources=sources,reason="no_observed_denominator")
            if intent=="rate" or strategy=="router":
                status="partial" if intent=="compare" or data["total"]!=data["observed"] else "done"
                return result(status,data=data,sources=sources)
        elif intent!="lookup":
            return result("failed",reason="unsupported_intent")
        else:
            data=None
            sources=[]
        kind="doc" if intent=="compare" else req.get("kind","doc")
        if kind not in {"doc","video","web"}:
            return result("failed",reason="bad_source")
        try:
            found=self.search(kind,"threshold" if data else req.get("topic",""),as_of)
            trace.append({"tool":kind,"status":"ok","hits":len(found)})
        except (OSError, ValueError, TypeError):
            trace.append({"tool":kind,"status":"unavailable"})
            return result("partial" if data else "failed",data=data,sources=sources,reason="search_unavailable")
        sources += found
        if not found:
            return result("partial" if data else "failed",data=data,sources=sources,reason="not_found")
        if len({s["value"] for s in found})>1:
            return result("partial",data=data,sources=sources,reason="source_conflict")
        value=found[0]["value"]
        if data:
            return result("partial" if data["total"]!=data["observed"] else "done",
                data=data,rule=value,at_or_above=100*data["activated"]>=value*data["issued"],sources=sources)
        return result("done",answer=value,sources=sources)

class VoiceTurn:
    """A turn-taking simulator, not audio capture, STT, or TTS."""
    def __init__(self):
        self.playing=False
        self.in_turn=False
    def event(self,event):
        if event=="start":
            actions=["stop_audio"] if self.playing else []
            self.playing=False
            self.in_turn=True
            return actions
        if event=="end" and self.in_turn:
            self.in_turn=False
            return ["call_backend"]
        if event=="playing":
            self.playing=True
        return []

HTML = """<!doctype html><html lang="ru"><meta charset="utf-8"><title>Activation Desk</title>
<h1>Activation Desk</h1><p>Учебные данные. Ничего не отправляется в банк.</p>
<label>Когорта <select id="cohort"><option>A</option><option>B</option><option>C</option><option>Z</option></select></label>
<button id="run">Сверить с методикой</button><pre id="out" aria-live="polite"></pre>
<script>document.querySelector('#run').onclick=async()=>{const out=document.querySelector('#out');
try {const r=await fetch('/api/ask',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({intent:'compare',cohort:document.querySelector('#cohort').value})});
out.textContent=JSON.stringify(await r.json(),null,2);}catch(e){out.textContent='Сервис недоступен';}};</script></html>"""

def serve(path,port):
    class Handler(BaseHTTPRequestHandler):
        def send(self,status,body,kind="application/json"):
            data=(json.dumps(body,ensure_ascii=False) if kind=="application/json" else body).encode()
            self.send_response(status)
            self.send_header("Content-Type",kind+"; charset=utf-8")
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            if self.path=="/": self.send(200,HTML,"text/html")
            elif self.path=="/health": self.send(200,{"status":"alive"})
            else: self.send(404,{"error":"not_found"})
        def do_POST(self):
            if self.path!="/api/ask": return self.send(404,{"error":"not_found"})
            try:
                n=int(self.headers.get("Content-Length","0"))
                if not 0<n<=4096: raise ValueError()
                req=json.loads(self.rfile.read(n))
                if not isinstance(req,dict): raise ValueError()
                return self.send(200,Desk(path).ask(req))
            except (ValueError,TypeError):
                return self.send(400,{"error":"invalid_request"})
    with ThreadingHTTPServer(("127.0.0.1",port),Handler) as server:
        print(f"Activation Desk: http://127.0.0.1:{server.server_port}",flush=True)
        server.serve_forever()

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--db",type=Path,default=ROOT/"data"/"desk.sqlite")
    s=p.add_subparsers(dest="cmd",required=True)
    s.add_parser("seed"); s.add_parser("mcp")
    s.add_parser("ask").add_argument("request")
    s.add_parser("serve").add_argument("--port",type=int,default=8765)
    a=p.parse_args()
    if a.cmd=="seed": seed(a.db)
    if a.cmd=="mcp": mcp_server(a.db)
    if a.cmd=="ask": print(json.dumps(Desk(a.db).ask(json.loads(a.request)),ensure_ascii=False,indent=2))
    if a.cmd=="serve": serve(a.db,a.port)
if __name__=="__main__": main()
