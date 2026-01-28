from __future__ import annotations

import hashlib
import hmac
import re
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from pypdf import PdfReader


class TaskyardAuthError(Exception):
    pass


class TaskyardBadRequest(Exception):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_payload_sha256(job_pdf_bytes: bytes, cv_pdf_bytes: bytes) -> str:
    """
    Taskyard Spec v1 hashing choice (explicit):
    - hash each PDF raw bytes separately (hex1, hex2)
    - combine deterministically with a dot separator
    - payload_sha256 = sha256( hex_job + "." + hex_cv )
    """
    hex_job = sha256_bytes(job_pdf_bytes)
    hex_cv = sha256_bytes(cv_pdf_bytes)
    combined = (hex_job + "." + hex_cv).encode("utf-8")
    return sha256_bytes(combined)


def hmac_sha256_hex(secret: str, msg: str) -> str:
    mac = hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256)
    return mac.hexdigest()


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def build_taskyard_message(ts: str, method: str, path: str, job_id: str, payload_sha256: str) -> str:
    # Exact format required by Taskyard Spec v1:
    # msg = "{ts}.POST./run.{job_id}.{payload_sha256}"
    return f"{ts}.{method}.{path}.{job_id}.{payload_sha256}"


def parse_signature_header(sig_header: str) -> Tuple[str, str]:
    """
    Expects: "v1=<hex>"
    Returns: ("v1", "<hex>")
    """
    if not sig_header or "=" not in sig_header:
        raise TaskyardAuthError("Missing/invalid signature header")
    version, hex_sig = sig_header.split("=", 1)
    version = version.strip()
    hex_sig = hex_sig.strip()
    if version != "v1" or not re.fullmatch(r"[0-9a-fA-F]{64}", hex_sig or ""):
        raise TaskyardAuthError("Unsupported signature format")
    return version, hex_sig.lower()


def verify_taskyard_signature(
    *,
    secret: str,
    ts: str,
    method: str,
    path: str,
    job_id: str,
    payload_sha256: str,
    signature_header: str,
) -> None:
    _, provided = parse_signature_header(signature_header)
    msg = build_taskyard_message(ts=ts, method=method, path=path, job_id=job_id, payload_sha256=payload_sha256)
    expected = hmac_sha256_hex(secret, msg)
    if not constant_time_equal(provided, expected):
        raise TaskyardAuthError("Signature mismatch")


def validate_timestamp_skew(ts: str, max_skew_seconds: int) -> None:
    try:
        ts_int = int(ts)
    except Exception as e:
        raise TaskyardAuthError("Invalid timestamp") from e
    now = int(time.time())
    if abs(now - ts_int) > max_skew_seconds:
        raise TaskyardAuthError("Timestamp skew too large")


def extract_text_from_pdf_bytes(pdf_bytes: bytes, *, max_pages: int = 50) -> str:
    reader = PdfReader(io_bytes_to_stream(pdf_bytes))
    texts: List[str] = []
    for i, page in enumerate(reader.pages):
        if i >= max_pages:
            break
        try:
            t = page.extract_text() or ""
        except Exception:
            t = ""
        if t.strip():
            texts.append(t)
    return "\n".join(texts).strip()


def io_bytes_to_stream(data: bytes):
    # Local import keeps module lightweight for server startup.
    import io

    return io.BytesIO(data)


def normalize_whitespace(s: str) -> str:
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def extract_requirements(job_text: str, *, max_items: int = 12) -> List[str]:
    """
    Heuristic requirements extractor (MVP).
    # TODO: Replace mock with actual LLM call using prompt: "Extract hard requirements, nice-to-haves, knock-outs..."
    """
    t = normalize_whitespace(job_text).lower()
    lines = [ln.strip() for ln in t.split("\n") if ln.strip()]
    picks: List[str] = []
    patterns = (
        r"^[-•]\s+",
        r"^(eis|vereist|must|knock[- ]?out)\b",
        r"^(wij vragen|je hebt|jij hebt|requirements)\b",
    )
    for ln in lines:
        if any(re.search(p, ln) for p in patterns):
            cleaned = re.sub(r"^[-•]\s+", "", ln).strip()
            if 6 <= len(cleaned) <= 240:
                picks.append(cleaned)
    # Deduplicate while preserving order
    seen = set()
    out: List[str] = []
    for p in picks:
        if p not in seen:
            seen.add(p)
            out.append(p)
        if len(out) >= max_items:
            break
    if not out and lines:
        out = lines[: min(max_items, len(lines))]
    return out


def keywords_from_text(text: str, *, max_keywords: int = 40) -> List[str]:
    words = re.findall(r"[a-zA-ZÀ-ÿ0-9]{3,}", normalize_whitespace(text).lower())
    stop = {
        "the",
        "and",
        "van",
        "voor",
        "met",
        "een",
        "het",
        "de",
        "die",
        "dat",
        "bij",
        "tot",
        "naar",
        "zijn",
        "hebben",
        "jij",
        "wij",
        "ons",
        "onze",
        "als",
        "ook",
        "maar",
        "of",
        "op",
        "in",
        "aan",
        "je",
        "u",
    }
    freq: Dict[str, int] = {}
    for w in words:
        if w in stop or w.isdigit():
            continue
        freq[w] = freq.get(w, 0) + 1
    ranked = sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))
    return [w for w, _ in ranked[:max_keywords]]


def find_evidence_snippets(requirement: str, cv_text: str, *, max_snippets: int = 2) -> List[str]:
    """
    Naive evidence matcher by keyword overlap.
    # TODO: Replace mock with actual LLM call using prompt: "Map requirement to concrete CV evidence with quotes."
    """
    req_kw = set(keywords_from_text(requirement, max_keywords=10))
    if not req_kw:
        return []
    cv_lines = [ln.strip() for ln in normalize_whitespace(cv_text).split("\n") if ln.strip()]
    scored: List[Tuple[int, str]] = []
    for ln in cv_lines:
        ln_kw = set(keywords_from_text(ln, max_keywords=12))
        overlap = len(req_kw & ln_kw)
        if overlap >= 2:
            scored.append((overlap, ln))
    scored.sort(key=lambda t: (-t[0], len(t[1])))
    return [s for _, s in scored[:max_snippets]]


def confidence_from_overlap(requirement: str, evidence: List[str]) -> float:
    req_kw = set(keywords_from_text(requirement, max_keywords=12))
    if not req_kw:
        return 0.2
    ev_kw = set()
    for e in evidence:
        ev_kw |= set(keywords_from_text(e, max_keywords=20))
    overlap = len(req_kw & ev_kw)
    denom = max(4, min(10, len(req_kw)))
    return max(0.05, min(0.98, overlap / denom))


def short_gap_text(confidence: float, evidence: List[str]) -> str:
    if evidence and confidence >= 0.65:
        return "Laag risico"
    if evidence and confidence >= 0.4:
        return "Let op: expliciteer dit sterker in gesprek"
    return "Potentiële gap: aanvullend bewijs/voorbeeld nodig"


@dataclass
class CachedResponse:
    expires_at: float
    json_body: Dict[str, Any]


class IdempotencyCache:
    def __init__(self, ttl_seconds: int):
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._store: Dict[str, CachedResponse] = {}

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            item = self._store.get(key)
            if not item:
                return None
            if item.expires_at < now:
                self._store.pop(key, None)
                return None
            return item.json_body

    def set(self, key: str, json_body: Dict[str, Any]) -> None:
        with self._lock:
            self._store[key] = CachedResponse(expires_at=time.time() + self._ttl, json_body=json_body)

