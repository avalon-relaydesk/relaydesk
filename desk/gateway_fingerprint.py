"""Owner-initiated diagnostics. Only synthetic cases enter the ordinary, metered gateway."""
import copy
from collections import Counter
from functools import lru_cache
import json
from pathlib import Path
import re
import secrets
import threading
import time

from . import fingerprint_cases as cases, gateway_bridge as bridge, gateway_profiles as profiles
from .fs_compat import atomic_write_text, ensure_private_dir
from .model_quality import Observation
from .store import Fault

_ROOT = "/api/gateway/fingerprint"
_LOCK = threading.RLock()
_JOBS = {}
_KEEP = 24
_KEYS = {"alias", "index", "protocol", "suite", "effort", "baseline", "revision", "epoch", "confirm"}
_BINDINGS = ("version", "model", "protocol", "effort", "suite")


def _file(state):
    folder = Path(state) / "model-profiles"
    profiles._check_path(folder, directory=True)
    return folder / "fingerprint-reports.json"


@lru_cache(maxsize=3)
def _shape(suite):
    items = list(cases.cases(suite, "AX12345678"))
    return Counter(c.kind for c in items), {c.kind: len(c.options) for c in items}


def _usable_baseline(row):
    """Check the saved evidence before any billable comparison starts."""
    try:
        counts, choices = _shape(row["suite"])
        if (row["sent"] != row["total"] or row["total"] != cases.LIMITS[row["suite"]]
                or counts.keys() != row["checks"].keys()):
            return False
        if row["suite"] == "deep" and counts.keys() != row["cells"].keys():
            return False
        for name, size in counts.items():
            check = row["checks"][name]
            if check["samples"] != size:
                return False
            if choices[name]:
                samples = row["cells"][name]
                if (not isinstance(samples, list) or not 10 <= len(samples) == check["valid"] <= size
                        or any(type(i) is not int or not 0 <= i < choices[name] for i in samples)):
                    return False
            elif check["valid"] != size or type(check["passed"]) is not int or not 0 <= check["passed"] <= size:
                return False
        return all(sum(c[k] for c in row["checks"].values()) == row[k] for k in ("passed", "valid"))
    except (KeyError, AttributeError, TypeError, ValueError):
        return False


def _history(state):
    raw = profiles._bytes(_file(state))
    if raw is None:
        return []
    try:
        history = json.loads(raw)
        if (not isinstance(history, list) or len(history) > _KEEP
                or any(not isinstance(row, dict) or not isinstance(row.get("id"), str)
                       or not re.fullmatch(r"[0-9a-f]{24}", row["id"])
                       or row.get("state") not in ("complete", "failed", "insufficient", "changed", "cancelled")
                       or not isinstance(row.get("version"), int) or not isinstance(row.get("checks"), dict)
                       or (row["state"] == "complete" and row["version"] == cases.VERSION and not _usable_baseline(row))
                       for row in history)):
            raise ValueError()
        return history
    except (ValueError, RecursionError):
        raise Fault(409, "检测记录损坏，已保留原文件，请检查本机报告") from None


def _public(report):
    fields = ("id", "alias", "index", "model", "name", "version", "protocol", "suite", "effort", "baseline",
              "started", "state", "total", "sent", "valid", "passed", "checks", "issues", "comparison", "error",
              "reported", "mismatched", "effort_mismatched")
    return {key: copy.deepcopy(report[key]) for key in fields if key in report}


def _runtime(server, environ):
    state = server.state
    revision = profiles.revision(state)
    host, port, key, _ = bridge.gateway_settings_full(state, environ=environ, server=server)
    result = {"ready": False, "nodes": [], "revision": revision, "epoch": "", "version": cases.VERSION}
    if not key or getattr(server, "gateway_pending_reload", False):
        return result, None
    try:
        config = bridge._read_gateway_json(state) or {}
        allow_private = config.get("allow_private_network", bridge._read_bridge_meta(state).get("allow_private_network"))
        host = bridge._validate_host(host, allow_private_network=allow_private is True)
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
        raw = bridge._gateway_request(port, key, "GET", "/v1/gateway/fingerprint", host=host, timeout=2)
    except (bridge._GatewayUnavailable, bridge._GatewayHTTPError, Fault):
        return result, None
    if (not isinstance(raw, dict) or not isinstance(raw.get("epoch"), str)
            or not re.fullmatch("[a-f0-9]{32}", raw["epoch"]) or not isinstance(raw.get("nodes"), list)):
        return result, None
    if revision != profiles.revision(state):
        raise Fault(409, "路由已变化，请刷新")
    credentials = [key, *bridge._upstream_keys(state, environ)]
    for n in raw["nodes"]:
        if (not isinstance(n, dict) or not isinstance(n.get("alias"), str) or not bridge.MODELS.fullmatch(n["alias"])
                or not isinstance(n.get("model"), str) or not bridge.MODELS.fullmatch(n["model"])
                or type(n.get("index")) is not int or not 0 <= n["index"] < 100000
                or not isinstance(n.get("protocols"), list) or not n["protocols"]
                or any(not isinstance(p, str) or p not in bridge.SUPPORTED_PROTOCOLS for p in n["protocols"])):
            continue
        node = bridge.sanitize_payload({k: n[k] for k in ("alias", "model", "index", "protocols")}, credentials)
        if node["alias"] != n["alias"] or node["model"] != n["model"]:
            continue
        node["name"] = bridge.sanitize_payload(str(n.get("name", ""))[:96], credentials)
        node["guard"] = "strict" if n.get("guard") == "strict" else "observe"
        node["estimates"] = {p: {s: cases.suite_info(s, n, p, "none" if s == "deep" else "high")
                                 for s in cases.LIMITS} for p in n["protocols"]}
        result["nodes"].append(node)
    result.update(ready=True, epoch=raw["epoch"])
    return result, (host, port, key)


def _status(state):
    with _LOCK:
        active = _JOBS.get(state)
        job = _public(active[0]) if active else None
        if job and job.get("error") != "save_failed":
            # Remain busy until the atomic write completes, including during statistical analysis.
            job.update(state="running", cancelling=active[1].is_set())
        return {"job": job, "history": [_public(report) for report in _history(state)]}


def _validate(data, runtime, history):
    if not isinstance(data, dict) or data.keys() != _KEYS or data.get("confirm") is not True:
        raise Fault(400, "请核对请求次数和费用后确认检测")
    if not runtime["ready"] or data["revision"] != runtime["revision"] or data["epoch"] != runtime["epoch"]:
        raise Fault(409, "网关或配置已更新，请刷新后重新确认")
    node = next((n for n in runtime["nodes"] if n["alias"] == data["alias"] and n["index"] == data["index"]), None)
    if (node is None or type(data["index"]) is not int or data["protocol"] not in node["protocols"]
            or not isinstance(data["suite"], str) or data["suite"] not in cases.LIMITS
            or not isinstance(data["baseline"], str) or data["effort"] not in cases.EFFORTS
            or (data["suite"] == "deep" and data["effort"] != "default")):
        raise Fault(400, "请选择已启用的原生节点、检测类型和推理档位")
    report = {k: data[k] for k in ("alias", "index", "protocol", "suite", "effort", "baseline")}
    if data["suite"] == "deep":
        report["effort"] = "none"
    report.update(id=secrets.token_hex(12), version=cases.VERSION, name=node["name"], model=node["model"],
                  started=int(time.time()), state="running", total=cases.LIMITS[data["suite"]],
                  sent=0, valid=0, passed=0, checks={}, issues=[], cells={}, reported=0, mismatched=0, effort_mismatched=0)
    baseline = None
    if data["baseline"]:
        baseline = next((r for r in history if r["id"] == data["baseline"]), None)
        if (not baseline or baseline.get("state") != "complete"
                or any(baseline.get(k) != report[k] for k in _BINDINGS) or not _usable_baseline(baseline)):
            raise Fault(409, "基线不可比，请选择题库、模型、协议和推理档位一致的完整报告")
    return report, baseline


def _sample(report, case, response):
    protocol = report["protocol"]
    observation = Observation({}, {}, protocol)
    result = cases.grade(case, protocol, response, observe=observation.observe)
    info = observation.data
    if info.get("reported"):
        report["reported"] += 1
        if info.get("inconsistent") or info["reported"] != report["model"]:
            report["mismatched"] += 1
    effort = info.get("reported_settings", {}).get("effort")
    if effort and report["effort"] != "default" and effort != report["effort"]:
        report["effort_mismatched"] += 1
    if case.options and isinstance(response, dict):
        if (info.get("reasoning_tokens") or effort not in (None, "none", "disabled")
                or any(isinstance(p, dict) and p.get("type") == "thinking" for p in response.get("content") or [])):
            report["issues"].append("reasoning_active")
            return False
    if info.get("finish") in ("length", "max_tokens", "MAX_TOKENS", "incomplete", "failed", "max_output_tokens"):
        result = None
    check = report["checks"].setdefault(case.kind, {"samples": 0, "valid": 0, "passed": 0})
    check["samples"] += 1
    if case.options and check["samples"] - check["valid"] > 5 and result is None:
        # Only 15 attempts per cell. Six unusable answers make the minimum of 10 impossible.
        report["issues"].append("invalid_samples")
        return False
    if result is not None:
        report["valid"] += 1
        check["valid"] += 1
        if case.options:
            report["cells"].setdefault(case.kind, []).append(result)
        elif result:
            report["passed"] += 1
            check["passed"] += 1
    return True


def _finish(report, baseline):
    if report["state"] != "running":
        return
    deep = report["suite"] == "deep"
    if deep and (len(report["cells"]) != 8 or any(len(x) < 10 for x in report["cells"].values())):
        report.update(state="insufficient", comparison={"verdict": "insufficient"})
        return
    if report["valid"] != report["total"] and not deep:
        report["state"] = "insufficient"
        return
    comparison = {"verdict": "unpaired"}
    if baseline:
        if deep:
            comparison = cases.compare(report["cells"], baseline["cells"])
            if comparison["verdict"] == "insufficient":
                report.update(state="insufficient", comparison=comparison)
                return
            for key, values in report["cells"].items():
                check = report["checks"][key]
                check["jsd"] = round(cases.divergence(values, baseline["cells"][key]), 5)
                check["reference_valid"] = len(baseline["cells"][key])
        else:
            comparison = {"verdict": "paired", "delta": report["passed"] - baseline["passed"],
                          "reference": baseline["passed"]}
            for key, check in report["checks"].items():
                check["reference_passed"] = baseline["checks"][key]["passed"]
    report.update(state="complete", comparison=comparison)


def _run(server, gateway, revision, epoch, report, cancel, baseline):
    host, port, key = gateway
    kind = report["suite"]
    state = Path(server.state)
    protocol = report["protocol"]
    headers = {"X-Avalon-Probe": f"{epoch}.{report['index']}", "X-Avalon-Agent": "Avalon-Quality"}
    try:
        for case in cases.cases(kind, "AX" + secrets.token_hex(4).upper()):
            if cancel.is_set():
                report["state"] = "cancelled"
                break
            if revision != profiles.revision(state) or getattr(server, "gateway_pending_reload", False):
                report["state"] = "changed"
                break
            path, body = cases.payload(case, report["alias"], protocol, report["effort"])
            with _LOCK:
                report["sent"] += 1
            try:
                _, _, response = bridge._gateway_request_raw(
                    port, key, "POST", path, payload=body, timeout=35, host=host,
                    extra_headers=headers, expect_sse=case.kind == "stream")
            except bridge._GatewayHTTPError as exc:
                with _LOCK:
                    report.update(state="changed" if exc.status == 409 else "failed", error=exc.status)
                    if exc.status in (400, 422) and kind == "deep":
                        report.update(state="insufficient", issues=["unsupported_sampling"])
                break
            except bridge._GatewayUnavailable:
                report.update(state="failed", error="unavailable")
                break
            with _LOCK:
                if not _sample(report, case, response):
                    report["state"] = "insufficient"
                    break
            if cancel.is_set():
                report["state"] = "cancelled"
                break
            if report["sent"] < report["total"]:
                cancel.wait(0.12)
        if revision != profiles.revision(state) or getattr(server, "gateway_pending_reload", False):
            report["state"] = "changed"
        _finish(report, baseline)
        if cancel.is_set() and report["state"] == "complete":
            report.update(state="cancelled")
            report.pop("comparison", None)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError, Fault, OSError, OverflowError):
        report.update(state="failed", error="invalid")
    finally:
        with _LOCK:
            try:
                rows = [report, *_history(state)[:_KEEP-1]]
                atomic_write_text(_file(state), json.dumps(rows, separators=(",", ":"), allow_nan=False),
                                  mode=0o600, create_parents=False)
            except (OSError, Fault, ValueError, TypeError):
                report.update(state="failed", error="save_failed")
            else:
                _JOBS.pop(state, None)


def handle(server, method, path, data, environ=None):
    """Called only after gateway_bridge's owner check."""
    state = Path(server.state)
    if path == _ROOT and method == "GET":
        runtime, _ = _runtime(server, environ)
        return {**runtime, **_status(state)}
    if path == _ROOT + "/progress" and method == "GET":
        return _status(state)
    if path == _ROOT + "/cancel" and method == "POST":
        with _LOCK:
            current = _JOBS.get(state)
            if not current or not isinstance(data, dict) or current[0]["id"] != data.get("id"):
                raise Fault(409, "这次检测已结束，请刷新")
            current[1].set()
            return {"cancelling": True}
    if path != _ROOT + "/start" or method != "POST":
        raise Fault(405, "检测操作不支持此请求")
    if not isinstance(data, dict) or data.get("confirm") is not True or data.keys() != _KEYS:
        raise Fault(400, "仅接受明确确认的内置检测")
    runtime, gateway = _runtime(server, environ)
    with _LOCK:
        if state in _JOBS and _JOBS[state][0].get("error") != "save_failed":
            raise Fault(409, "已有检测任务在运行")
        report, baseline = _validate(data, runtime, _history(state))
        try:
            ensure_private_dir(_file(state).parent)
        except OSError:
            raise Fault(409, "无法写入检测报告目录，请检查本机权限") from None
        cancel = threading.Event()
        _JOBS[state] = (report, cancel)
        try:
            threading.Thread(target=_run, args=(server, gateway, runtime["revision"], runtime["epoch"],
                                                report, cancel, baseline),
                             name="Avalon-Model-Check", daemon=True).start()
        except RuntimeError:
            _JOBS.pop(state, None)
            raise Fault(503, "暂时无法启动检测任务") from None
        return _public(report)
