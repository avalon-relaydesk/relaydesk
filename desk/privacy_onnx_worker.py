"""Standalone ONNX INT8 PII worker process (stdin/stdout JSON-line protocol).

Runs inside an optional `.relay/privacy-venv` or any Python environment that has
`onnxruntime` + `tokenizers` (+ `numpy`) installed, keeping the main Avalon package
zero-bloat. When optional runtime dependencies are absent, outputs structured JSON
diagnostics rather than crashing with tracebacks.

Protocol (newline-delimited JSON on stdin/stdout):
  -> {"id": "1", "op": "health"}
  <- {"id": "1", "ok": true, "ready": false, "code": "missing_dependency", ...}
  -> {"id": "2", "op": "detect", "text": "...", "custom_labels": [...], "threshold": 0.5}
  <- {"id": "2", "ok": true, "spans": [{"start": 0, "end": 2, "entity_type": "PII_PERSON", "label": "PER", "score": 0.94}]}
  -> {"id": "3", "op": "shutdown"}
  <- {"id": "3", "ok": true, "bye": true}
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path
import sys
from typing import Any


_TRIM_LEADING_CHARS = frozenset(" \t\r\n\"'`,;:=|")
_TRIM_TRAILING_CHARS = frozenset(" \t\r\n\"'`,;:=|\\")
_BRACKET_PAIRS: tuple[tuple[str, str], ...] = (
    ("(", ")"),
    ("[", "]"),
    ("{", "}"),
    ("<", ">"),
    ("（", "）"),
    ("【", "】"),
    ("「", "」"),
    ("《", "》"),
)

_ENTITY_LABEL_MAP: dict[str, str] = {
    "PHONE": "PII_PHONE",
    "PHONE_NUMBER": "PII_PHONE",
    "TELEPHONE": "PII_PHONE",
    "TELEPHONENUM": "PII_PHONE",
    "MOBILE": "PII_PHONE",
    "TEL": "PII_PHONE",
    "ID": "PII_ID",
    "ID_CARD": "PII_ID",
    "IDCARD": "PII_ID",
    "IDCARDNUM": "PII_ID",
    "NATIONAL_ID": "PII_ID",
    "ID_NUM": "PII_ID",
    "SSN": "PII_ID",
    "SOCIALNUM": "PII_ID",
    "TAXNUM": "PII_ID",
    "PASSPORT": "PII_ID",
    "DRIVER_LICENSE": "PII_ID",
    "DRIVERLICENSENUM": "PII_ID",
    "CARD": "PII_CARD",
    "BANK_CARD": "PII_CARD",
    "CREDIT_CARD": "PII_CARD",
    "CREDIT_CARD_NUMBER": "PII_CARD",
    "CREDITCARDNUMBER": "PII_CARD",
    "BANK_ACCOUNT": "PII_CARD",
    "ACCOUNTNUM": "PII_CARD",
    "IBAN": "PII_CARD",
    "EMAIL": "PII_EMAIL",
    "EMAIL_ADDRESS": "PII_EMAIL",
    "PERSON": "PII_PERSON",
    "PER": "PII_PERSON",
    "NAME": "PII_PERSON",
    "FULL_NAME": "PII_PERSON",
    "GIVENNAME": "PII_PERSON",
    "SURNAME": "PII_PERSON",
    "FIRSTNAME": "PII_PERSON",
    "LASTNAME": "PII_PERSON",
    "USERNAME": "PII_PERSON",
    "ADDRESS": "PII_ADDRESS",
    "STREET": "PII_ADDRESS",
    "STREET_ADDRESS": "PII_ADDRESS",
    "LOCATION": "PII_ADDRESS",
    "LOC": "PII_ADDRESS",
    "GPE": "PII_ADDRESS",
    "CITY": "PII_ADDRESS",
    "BUILDINGNUM": "PII_ADDRESS",
    "ZIPCODE": "PII_ADDRESS",
    "SECRET": "SECRET",
    "API_KEY": "SECRET",
    "TOKEN": "SECRET",
    "PASSWORD": "SECRET",
    "PRIVATE_KEY": "SECRET",
    "IP": "SECRET",
    "IP_ADDRESS": "SECRET",
    "IPV4": "SECRET",
    "IPV6": "SECRET",
    "ORG": "PII_CUSTOM",
    "ORGANIZATION": "PII_CUSTOM",
    "COMPANY": "PII_CUSTOM",
    "CUSTOM": "PII_CUSTOM",
}

GLINER2_UNSUPPORTED_REASON = (
    "GLiNER2 span decoder 尚未集成，请先使用 CheezOne 中文 ONNX 模型或 Ollama 后端"
)


def map_label_to_entity_type(raw_label: str) -> str:
    """Normalize BIO/model entity label into canonical Avalon placeholder tag."""
    key = str(raw_label or "").strip().upper().replace("-", "_").replace(" ", "_")
    for prefix in ("B_", "I_", "E_", "S_"):
        if key.startswith(prefix):
            key = key[2:]
            break
    if key in {
        "SECRET", "PII_PHONE", "PII_ID", "PII_CARD",
        "PII_EMAIL", "PII_PERSON", "PII_ADDRESS", "PII_CUSTOM",
    }:
        return key
    return _ENTITY_LABEL_MAP.get(key, "PII_CUSTOM")


def trim_span_boundaries(text: str, start: int, end: int) -> tuple[int, int] | None:
    """Trim surrounding whitespace, quotes, newlines, and unmatched code delimiters from an NER span.

    Prevents ONNX/LLM entity detectors from eating JSON quotes, trailing commas, brackets,
    or line breaks when scanning code or tool arguments.
    """
    if not isinstance(text, str) or not text:
        return None
    n = len(text)
    s = max(0, min(int(start), n))
    e = max(0, min(int(end), n))
    if e <= s:
        return None

    changed = True
    while changed and s < e:
        changed = False
        while s < e and text[s] in _TRIM_LEADING_CHARS:
            s += 1
            changed = True
        while e > s and text[e - 1] in _TRIM_TRAILING_CHARS:
            e -= 1
            changed = True
        if s >= e:
            return None

        sub = text[s:e]
        for left, right in _BRACKET_PAIRS:
            if sub.startswith(left) and sub.endswith(right):
                s += 1
                e -= 1
                changed = True
                break
            if sub.startswith(left) and sub.count(left) > sub.count(right):
                s += 1
                changed = True
                break
            if sub.endswith(right) and sub.count(right) > sub.count(left):
                e -= 1
                changed = True
                break
            if sub.startswith(right):
                s += 1
                changed = True
                break
            if sub.endswith(left):
                e -= 1
                changed = True
                break

    if e <= s:
        return None
    final = text[s:e]
    # Drop degenerate 1-character spans or spans that contain raw newlines/quotes from corrupted boundaries.
    if len(final) < 2:
        return None
    if "\n" in final or "\r" in final:
        # Clamp to the first non-empty line if an NER span accidentally crossed a newline.
        first_nl = min(
            [idx for idx in (final.find("\n"), final.find("\r")) if idx != -1]
        )
        return trim_span_boundaries(text, s, s + first_nl)
    return s, e


def chunk_text_with_overlap(
    text: str,
    *,
    max_chars: int = 400,
    overlap: int = 48,
) -> list[tuple[int, str]]:
    """Split long text into overlapping sliding windows for fixed-context ONNX token classifiers."""
    if not text:
        return []
    max_c = max(64, int(max_chars))
    ov = max(0, min(int(overlap), max_c // 2))
    n = len(text)
    if n <= max_c:
        return [(0, text)]

    chunks: list[tuple[int, str]] = []
    pos = 0
    while pos < n:
        end = min(n, pos + max_c)
        if end < n:
            # Prefer splitting on a natural newline or sentence boundary within the trailing 25% window.
            search_from = pos + int(max_c * 0.75)
            split_at = -1
            for sep in ("\n", "。", "！", "？", ". ", "; ", " "):
                idx = text.rfind(sep, search_from, end)
                if idx != -1:
                    split_at = max(split_at, idx + len(sep))
            if split_at > pos:
                end = split_at
        chunks.append((pos, text[pos:end]))
        if end >= n:
            break
        next_pos = max(pos + 1, end - ov)
        pos = next_pos
    return chunks


def _softmax_probs(logits: list[float]) -> tuple[int, float]:
    if not logits:
        return 0, 0.0
    m = max(logits)
    exps = [math.exp(x - m) for x in logits]
    denom = sum(exps) or 1.0
    best_i = 0
    best_v = -1.0
    for i, val in enumerate(exps):
        p = val / denom
        if p > best_v:
            best_v = p
            best_i = i
    return best_i, best_v


def decode_bio_entities(
    text: str,
    offset_mapping: list[tuple[int, int]],
    label_ids: list[int],
    scores: list[float],
    id2label: dict[int, str],
    *,
    threshold: float = 0.5,
) -> list[dict[str, Any]]:
    """Decode BIO/IOB2 token predictions into trimmed character-offset spans."""
    spans: list[dict[str, Any]] = []
    cur_label: str | None = None
    cur_start = -1
    cur_end = -1
    cur_scores: list[float] = []

    def _flush() -> None:
        nonlocal cur_label, cur_start, cur_end, cur_scores
        if cur_label is not None and cur_start >= 0 and cur_end > cur_start:
            avg_score = sum(cur_scores) / max(1, len(cur_scores))
            if avg_score >= threshold:
                trimmed = trim_span_boundaries(text, cur_start, cur_end)
                if trimmed is not None:
                    ts, te = trimmed
                    spans.append({
                        "start": ts,
                        "end": te,
                        "entity_type": map_label_to_entity_type(cur_label),
                        "label": cur_label,
                        "score": round(float(avg_score), 4),
                    })
        cur_label = None
        cur_start = -1
        cur_end = -1
        cur_scores = []

    for offset, lid, score in zip(offset_mapping, label_ids, scores):
        if not offset or len(offset) != 2:
            _flush()
            continue
        tok_s, tok_e = int(offset[0]), int(offset[1])
        if tok_e <= tok_s:
            # Special token ([CLS], [SEP], <pad>)
            _flush()
            continue
        raw_lbl = str(id2label.get(int(lid), "O"))
        if raw_lbl == "O" or not raw_lbl:
            _flush()
            continue

        if raw_lbl.startswith(("B-", "B_")):
            _flush()
            cur_label = raw_lbl[2:]
            cur_start = tok_s
            cur_end = tok_e
            cur_scores = [float(score)]
        elif raw_lbl.startswith(("S-", "S_")):
            _flush()
            cur_label = raw_lbl[2:]
            cur_start = tok_s
            cur_end = tok_e
            cur_scores = [float(score)]
            _flush()
        elif raw_lbl.startswith(("E-", "E_")):
            base = raw_lbl[2:]
            if cur_label == base and cur_start >= 0:
                cur_end = max(cur_end, tok_e)
                cur_scores.append(float(score))
            else:
                _flush()
                cur_label = base
                cur_start = tok_s
                cur_end = tok_e
                cur_scores = [float(score)]
            _flush()
        elif raw_lbl.startswith(("I-", "I_")):
            base = raw_lbl[2:]
            if cur_label == base and cur_start >= 0:
                cur_end = max(cur_end, tok_e)
                cur_scores.append(float(score))
            else:
                _flush()
                cur_label = base
                cur_start = tok_s
                cur_end = tok_e
                cur_scores = [float(score)]
        else:
            if cur_label == raw_lbl and cur_start >= 0 and tok_s <= cur_end + 1:
                cur_end = max(cur_end, tok_e)
                cur_scores.append(float(score))
            else:
                _flush()
                cur_label = raw_lbl
                cur_start = tok_s
                cur_end = tok_e
                cur_scores = [float(score)]

    _flush()
    return spans


def probe_dependencies() -> dict[str, Any]:
    """Check whether optional ONNX inference dependencies are importable without raising."""
    mods = ("onnxruntime", "tokenizers", "numpy")
    status = {m: importlib.util.find_spec(m) is not None for m in mods}
    missing = [m for m, ok in status.items() if not ok]
    return {
        "available": len(missing) == 0,
        "modules": status,
        "missing": missing,
    }


class OnnxWorkerEngine:
    """Loads an ONNX INT8 token-classification model when dependencies and files exist."""

    def __init__(self, model_dir: Path | None, model_id: str = ""):
        self.model_dir = Path(model_dir) if model_dir else None
        self.model_id = model_id
        self.deps = probe_dependencies()
        self._session = None
        self._tokenizer = None
        self._id2label: dict[int, str] = {}
        self._input_names: set[str] = set()
        self._max_length = 512
        self._ready = False
        self._code = "uninitialized"
        self._error = ""
        self._init_runtime()

    def _find_onnx_file(self) -> Path | None:
        if self.model_dir is None or self.model_dir.is_symlink() or not self.model_dir.is_dir():
            return None
        for name in ("model_quantized.onnx", "model_int8.onnx", "model.onnx"):
            cand = self.model_dir / name
            if cand.is_file() and not cand.is_symlink():
                return cand
        for cand in sorted(self.model_dir.glob("*.onnx")):
            if cand.is_file() and not cand.is_symlink():
                return cand
        return None

    def _init_runtime(self) -> None:
        if "gliner" in str(self.model_id or "").strip().lower():
            self._ready = False
            self._code = "unsupported_model_architecture"
            self._error = GLINER2_UNSUPPORTED_REASON
            return

        if self.model_dir is not None and self.model_dir.is_symlink():
            self._ready = False
            self._code = "invalid_model_dir"
            self._error = "Model directory must not be a symlink."
            return

        if self.model_dir is not None and self.model_dir.is_dir():
            manifest_file = self.model_dir / "manifest.json"
            if manifest_file.is_file() and not manifest_file.is_symlink():
                try:
                    mdata = json.loads(manifest_file.read_text(encoding="utf-8"))
                    if isinstance(mdata, dict):
                        engine_name = str(mdata.get("engine") or "").strip().lower()
                        if mdata.get("supported") is False or engine_name == "onnx-gliner":
                            self._ready = False
                            self._code = "unsupported_model_architecture"
                            self._error = str(mdata.get("unsupported_reason") or GLINER2_UNSUPPORTED_REASON)
                            return
                except (OSError, ValueError):
                    pass

        if not self.deps["available"]:
            self._ready = False
            self._code = "missing_dependency"
            self._error = (
                "Missing optional ONNX runtime packages: "
                + ", ".join(self.deps["missing"])
                + ". Install into .relay/privacy-venv to enable L2 ONNX inference."
            )
            return

        if self.model_dir is None or not self.model_dir.is_dir():
            self._ready = False
            self._code = "model_not_installed"
            self._error = "Model directory does not exist; download the model first."
            return

        onnx_file = self._find_onnx_file()
        tok_file = self.model_dir / "tokenizer.json"
        cfg_file = self.model_dir / "config.json"
        if onnx_file is None or tok_file.is_symlink() or not tok_file.is_file():
            self._ready = False
            self._code = "model_files_incomplete"
            self._error = "Required ONNX model or tokenizer.json file is missing in model directory."
            return
        if cfg_file.is_symlink():
            self._ready = False
            self._code = "model_files_incomplete"
            self._error = "config.json must not be a symlink."
            return

        try:
            cfg: dict[str, Any] = {}
            if cfg_file.is_file():
                loaded_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(loaded_cfg, dict):
                    cfg = loaded_cfg
            if "gliner" in str(cfg.get("model_type") or "").strip().lower():
                self._ready = False
                self._code = "unsupported_model_architecture"
                self._error = GLINER2_UNSUPPORTED_REASON
                return

            raw_map = cfg.get("id2label")
            if isinstance(raw_map, dict) and raw_map:
                self._id2label = {int(k): str(v) for k, v in raw_map.items()}
            elif isinstance(cfg.get("label2id"), dict) and cfg["label2id"]:
                self._id2label = {int(v): str(k) for k, v in cfg["label2id"].items()}
            if not self._id2label:
                self._ready = False
                self._code = "missing_id2label"
                self._error = "Model config.json is missing id2label mapping required for BIO token classification."
                return

            max_pos = cfg.get("max_position_embeddings")
            if isinstance(max_pos, int) and 64 <= max_pos <= 4096:
                # DeBERTa/RoBERTa reserve 2 padding offset positions in max_position_embeddings.
                self._max_length = min(512, max_pos - 2) if max_pos > 66 else max_pos

            import onnxruntime as ort  # type: ignore
            from tokenizers import Tokenizer  # type: ignore

            sess_opts = ort.SessionOptions()
            sess_opts.intra_op_num_threads = 2
            sess_opts.inter_op_num_threads = 1
            self._session = ort.InferenceSession(
                str(onnx_file),
                sess_options=sess_opts,
                providers=["CPUExecutionProvider"],
            )
            self._input_names = {inp.name for inp in self._session.get_inputs()}
            if "input_ids" not in self._input_names:
                self._session = None
                self._ready = False
                self._code = "unsupported_model_architecture"
                self._error = "ONNX model does not expose token-classification input_ids tensor."
                return
            self._tokenizer = Tokenizer.from_file(str(tok_file))
            if hasattr(self._tokenizer, "enable_truncation"):
                self._tokenizer.enable_truncation(max_length=self._max_length)
            self._ready = True
            self._code = "ready"
            self._error = ""
        except Exception as exc:
            self._ready = False
            self._code = "load_failed"
            self._error = f"{type(exc).__name__}: {str(exc)[:200]}"

    def health(self) -> dict[str, Any]:
        return {
            "ok": self._ready,
            "ready": self._ready,
            "code": self._code,
            "error": self._error,
            "model_id": self.model_id,
            "dependencies": self.deps,
        }

    def detect(
        self,
        text: str,
        *,
        custom_labels: list[str] | None = None,
        threshold: float = 0.5,
    ) -> dict[str, Any]:
        if not self._ready or self._session is None or self._tokenizer is None:
            return {
                "ok": False,
                "code": self._code,
                "error": self._error or "ONNX worker is not ready",
                "spans": [],
            }
        if not isinstance(text, str) or not text:
            return {"ok": True, "spans": []}

        try:
            import numpy as np  # type: ignore

            all_spans: list[dict[str, Any]] = []
            for base_offset, chunk in chunk_text_with_overlap(text, max_chars=400, overlap=48):
                enc = self._tokenizer.encode(chunk)
                ids = list(enc.ids)[:self._max_length]
                if not ids:
                    continue
                mask = list(enc.attention_mask)[:self._max_length]
                type_ids = list(enc.type_ids)[:self._max_length]
                offsets = list(enc.offsets)[:self._max_length]
                input_ids = np.array([ids], dtype=np.int64)
                attention_mask = np.array([mask], dtype=np.int64)
                feeds: dict[str, Any] = {}
                if "input_ids" in self._input_names:
                    feeds["input_ids"] = input_ids
                if "attention_mask" in self._input_names:
                    feeds["attention_mask"] = attention_mask
                if "token_type_ids" in self._input_names:
                    feeds["token_type_ids"] = np.array([type_ids], dtype=np.int64)
                outputs = self._session.run(None, feeds)
                logits_seq = outputs[0][0]
                label_ids: list[int] = []
                scores: list[float] = []
                for row in logits_seq:
                    lid, prob = _softmax_probs(row.tolist())
                    label_ids.append(lid)
                    scores.append(prob)
                chunk_spans = decode_bio_entities(
                    chunk,
                    offsets,
                    label_ids,
                    scores,
                    self._id2label,
                    threshold=float(threshold),
                )
                for sp in chunk_spans:
                    all_spans.append({
                        "start": base_offset + int(sp["start"]),
                        "end": base_offset + int(sp["end"]),
                        "entity_type": sp["entity_type"],
                        "label": sp["label"],
                        "score": sp["score"],
                    })

            # Deduplicate overlapping spans from chunk overlap windows (prefer higher score, then longer).
            all_spans.sort(key=lambda s: (-float(s["score"]), -(s["end"] - s["start"]), s["start"]))
            deduped: list[dict[str, Any]] = []
            for sp in all_spans:
                if not any(not (sp["end"] <= e["start"] or sp["start"] >= e["end"]) for e in deduped):
                    deduped.append(sp)
            deduped.sort(key=lambda s: s["start"])
            return {"ok": True, "spans": deduped}
        except Exception as exc:
            return {
                "ok": False,
                "code": "inference_error",
                "error": f"{type(exc).__name__}: {str(exc)[:200]}",
                "spans": [],
            }


def _write_json_line(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Avalon local ONNX INT8 PII worker")
    parser.add_argument("--model-dir", type=Path, default=None)
    parser.add_argument("--model-id", type=str, default="")
    parser.add_argument("--self-check", action="store_true")
    args = parser.parse_args(argv)

    engine = OnnxWorkerEngine(args.model_dir, model_id=args.model_id)
    if args.self_check:
        _write_json_line(engine.health())
        return 0

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            if not isinstance(req, dict):
                raise ValueError("request must be a JSON object")
            req_id = req.get("id")
            op = str(req.get("op") or "detect")
        except Exception as exc:
            _write_json_line({
                "id": req_id,
                "ok": False,
                "code": "bad_request",
                "error": f"{type(exc).__name__}: {str(exc)[:160]}",
            })
            continue

        if op == "shutdown":
            _write_json_line({"id": req_id, "ok": True, "bye": True})
            return 0
        if op == "health":
            resp = engine.health()
            resp["id"] = req_id
            _write_json_line(resp)
            continue
        if op == "info":
            _write_json_line({
                "id": req_id,
                "ok": True,
                "model_id": args.model_id,
                "ready": engine.health()["ready"],
                "dependencies": engine.deps,
            })
            continue
        if op == "detect":
            res = engine.detect(
                req.get("text", ""),
                custom_labels=req.get("custom_labels"),
                threshold=float(req.get("threshold", 0.5)),
            )
            res["id"] = req_id
            _write_json_line(res)
            continue

        _write_json_line({
            "id": req_id,
            "ok": False,
            "code": "unknown_op",
            "error": f"unsupported worker op: {op}",
        })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
