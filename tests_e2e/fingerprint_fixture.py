"""Temporary owner, model gateway and deterministic loopback provider for browser QA only."""
from contextlib import contextmanager, chdir
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading

HOST = "127.0.0.1"


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls += 1
        raw = json.dumps(body)
        prompt = body["messages"][-1]["content"]
        marker = re.search(r"AX[A-Z0-9]{8,9}", raw)
        value = marker.group() if marker else "ok"
        if "JSON object" in raw:
            value = json.dumps({"code":value})
        elif "box has" in raw:
            value = "7"
        elif "sum(i*i" in raw:
            value = "35"
        elif prompt.startswith("仅输出整数"):
            a, b, c, _ = map(int, re.findall(r"\d+", prompt))
            value = str((a + b) * c - a)
        elif prompt.startswith("小林"):
            difference, age, years = map(int, re.findall(r"\d+", prompt))
            value = str(age - difference + years)
        elif prompt.startswith("Python: sum(x"):
            start, end, divisor, rem = map(int, re.findall(r"\d+", prompt))
            # Intentionally miss two questions, so the browser checks partial results.
            value = "0" if rem == 0 else str(sum(x for x in range(start, end) if x % divisor == rem))
        elif prompt.startswith("Start facing"):
            right, left = map(int, re.findall(r"\d+", prompt))
            value = "NESW"[(right - left) % 4]
        elif prompt.startswith("按第三"):
            a, b, c = re.findall(r"\d+", prompt)
            value = ",".join([c, a, b])
        elif body.get("temperature") == 1:
            for start in ("1, 2,", "A, B,", "dog, cat,", "red, blue,"):
                if start in raw:
                    variant = self.path.startswith("/variant/")
                    # Two pairs diverge, the other two pairs remain identical.
                    value = start.split(",")[1 if variant and start.startswith(("dog", "A")) else 0].strip()
        echoed = "mock-small" if self.path.startswith("/variant/") else body["model"]
        result = {"model": echoed, "system_fingerprint":"provider-fixture",
                  "usage":{"prompt_tokens":12,"completion_tokens":5,"completion_tokens_details":{"reasoning_tokens":0}}}
        ctype = "application/json"
        if body.get("stream"):
            result["choices"] = [{"index":0, "delta":{"content":value}, "finish_reason":"stop"}]
            wire = ("data: " + json.dumps(result) + "\n\ndata: [DONE]\n\n").encode()
            ctype = "text/event-stream"
        else:
            msg = {"role":"assistant", "content":value}
            if body.get("tools"):
                msg["tool_calls"] = [{"type":"function","id":"demo","function":{"name":"report_code",
                                      "arguments":json.dumps({"code":value})}}]
            result["choices"] = [{"message":msg, "finish_reason":"tool_calls" if body.get("tools") else "stop"}]
            wire = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(wire)))
        self.end_headers()
        self.wfile.write(wire)


@contextmanager
def serve(server):
    with server:
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def run(root):
    system = {k: os.environ[k] for k in ("SYSTEMROOT","WINDIR","SYSTEMDRIVE","COMSPEC","PATHEXT","LANG")
              if k in os.environ}
    os.environ.clear()
    os.environ.update(system)
    os.environ.update({k:str(root) for k in ("HOME","USERPROFILE","APPDATA","LOCALAPPDATA","XDG_CONFIG_HOME",
                                             "XDG_CACHE_HOME","TEMP","TMP","TMPDIR")})
    if os.name == "nt":
        os.environ["PATH"] = str(Path(system["SYSTEMROOT"])/"System32")
    else:
        os.environ["PATH"] = os.defpath
    assert Path.home().resolve() == root.resolve()
    state = root / ".relay"
    os.environ.update(AVALON_STATE_DIR=str(state), RELAYDESK_STATE_DIR=str(state), AVALON_DISABLE_LAN_PEER="1")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from desk import admin, gateway_bridge as bridge
    from desk.model_gateway import Gateway, GatewayHTTPServer, Handler, _GatewayReloader
    from desk.server import Relay

    admin.init(state, seed_demo=True)
    master = secrets.token_urlsafe(30)
    folder = state / "model-profiles"
    folder.mkdir(mode=0o700, exist_ok=True)
    with serve(ThreadingHTTPServer((HOST,0),Provider)) as peer, GatewayHTTPServer((HOST,0),Handler) as http:
        peer.calls = 0
        base = f"http://{HOST}:{peer.server_port}"
        config = {
            "host":HOST, "port":http.server_port, "usage_db":str(state/"gateway-usage.sqlite"),
            "plugins":[{"type":"usage_metrics"},{"type":"privacy_guard","mode":"mask"}],
            "models":{name:{"upstreams":[{"name":title, "model":"studio-pro", "protocols":["chat"],
                "input_cost_per_mtok":1,"output_cost_per_mtok":4,"base_url":base+url}]}
                for name,title,url in (("studio","本机模拟 · 标准","/v1"), ("studio-alt","本机模拟 · 对照","/variant/v1"))}}
        path = folder / "gateway.json"
        path.write_text(json.dumps(config),encoding="utf-8")
        bridge._write_secrets_env(folder / "secrets.env", {"RELAYDESK_MODEL_KEY":master})
        def build():
            return Gateway(json.loads(path.read_bytes()), {}, profile_dir=folder)
        http.gateway = build()
        _GatewayReloader(http,build)
        with serve(http), serve(Relay((HOST,0), state, enable_peer_runtime=False, enable_udp_discovery=False)) as relay:
            relay.model_gateway_port = http.server_port
            for i in range(12):
                alias = "studio-alt" if i in (2,7,11) else "studio"
                bridge._gateway_request(http.server_port,master,"POST","/v1/chat/completions",
                    {"model":alias,"messages":[{"role":"user","content":"synthetic"}]})
            bridge._gateway_request(http.server_port,master,"POST","/v1/responses",{
                "model":"studio","input":"test","reasoning":{"effort":"high"},"previous_response_id":"demo"})
            print(json.dumps({"url":f"http://{HOST}:{relay.server_port}", "owner":str(state/"tokens"/"owner")}),flush=True)
            check = sys.stdin.buffer.readline()
            if not check:
                return
            count = json.loads(check)["count"]
            assert peer.calls == count, (peer.calls, count)
            protected = next(name for name, pool in http.gateway.pools.items()
                             if pool.quality_guard == "strict" and not pool.auto_synthesized)
            try:
                bridge._gateway_request(http.server_port, master, "POST", "/v1/responses", {
                    "model": protected, "input": "protected", "reasoning": {"effort": "high"}})
            except bridge._GatewayHTTPError as exc:
                assert exc.status == 422 and peer.calls == count
                print(json.dumps({"count": count, "guard": exc.status}), flush=True)
            else:
                raise AssertionError("strict route allowed a lossy request")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="avalon-fingerprint-") as temp, chdir(temp):
        run(Path(temp))
