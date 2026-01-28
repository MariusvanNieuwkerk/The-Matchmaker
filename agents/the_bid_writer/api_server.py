from __future__ import annotations

import os

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse

from main import PipelineInput, run_pipeline
from utils import (
    IdempotencyCache,
    TaskyardAuthError,
    compute_payload_sha256,
    validate_timestamp_skew,
    verify_taskyard_signature,
)

TASKYARD_SECRET = os.environ.get("TASKYARD_SECRET", "")
MAX_SKEW_SECONDS = int(os.environ.get("MAX_SKEW_SECONDS", "300"))
IDEMPOTENCY_TTL_SECONDS = int(os.environ.get("IDEMPOTENCY_TTL_SECONDS", "3600"))

# Limits (MVP defaults; can be tightened/raised as needed)
MAX_PDF_BYTES = int(os.environ.get("MAX_PDF_BYTES", str(15 * 1024 * 1024)))  # 15MB

if not TASKYARD_SECRET:
    # Fail fast in logs, but still allow import for tests.
    pass

app = FastAPI(title="The Bid Writer (Taskyard v1)", version="1.0.0")
app.router.redirect_slashes = False  # enforce strict /run (no /run/)

idempotency_cache = IdempotencyCache(ttl_seconds=IDEMPOTENCY_TTL_SECONDS)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.post("/run")
async def run(
    # Required form fields
    job_id: str = Form(...),
    upload_url: str = Form(...),
    completion_mode: str = Form("review"),
    # Optional form fields
    tone: str = Form("professioneel, direct"),
    language: str = Form("nl"),
    max_length: str = Form("1 pagina"),
    # Required files
    job_pdf: UploadFile = File(...),
    cv_pdf: UploadFile = File(...),
    # Required Taskyard headers
    x_taskyard_timestamp: str = Header(..., alias="X-Taskyard-Timestamp"),
    x_taskyard_idempotency_key: str = Header(..., alias="X-Taskyard-Idempotency-Key"),
    x_taskyard_signature: str = Header(..., alias="X-Taskyard-Signature"),
):
    if not TASKYARD_SECRET:
        raise HTTPException(status_code=500, detail="TASKYARD_SECRET not configured")

    # Validate timestamp skew early.
    try:
        validate_timestamp_skew(x_taskyard_timestamp, max_skew_seconds=MAX_SKEW_SECONDS)
    except TaskyardAuthError as e:
        raise HTTPException(status_code=401, detail=str(e))

    # Enforce idempotency header alignment with job_id (prevents accidental mismatches).
    if x_taskyard_idempotency_key != job_id:
        raise HTTPException(status_code=400, detail="Idempotency key must equal job_id")

    # Read PDF bytes and validate type/size.
    job_bytes = await _read_and_validate_pdf(job_pdf, field_name="job_pdf")
    cv_bytes = await _read_and_validate_pdf(cv_pdf, field_name="cv_pdf")

    payload_sha256 = compute_payload_sha256(job_bytes, cv_bytes)

    # Verify signature with exact Taskyard v1 message.
    try:
        verify_taskyard_signature(
            secret=TASKYARD_SECRET,
            ts=x_taskyard_timestamp,
            method="POST",
            path="/run",
            job_id=job_id,
            payload_sha256=payload_sha256,
            signature_header=x_taskyard_signature,
        )
    except TaskyardAuthError as e:
        raise HTTPException(status_code=403, detail=str(e))

    # Idempotency replay (after auth): return exact same JSON for same key within TTL.
    cached = idempotency_cache.get(x_taskyard_idempotency_key)
    if cached is not None:
        return JSONResponse(
            content=cached,
            headers={"X-Taskyard-Idempotent-Replay": "true"},
        )

    # Run pipeline.
    try:
        result = run_pipeline(
            PipelineInput(
                job_id=job_id,
                upload_url=upload_url,
                completion_mode=completion_mode or "review",
                tone=tone,
                language=language,
                max_length=max_length,
                job_pdf_bytes=job_bytes,
                cv_pdf_bytes=cv_bytes,
            )
        )
    except Exception as e:
        # Keep errors JSON-ish for webhook callers.
        raise HTTPException(status_code=500, detail=f"Pipeline error: {e}")

    # Cache exact response for idempotency.
    idempotency_cache.set(x_taskyard_idempotency_key, result)
    return JSONResponse(content=result)


async def _read_and_validate_pdf(file: UploadFile, *, field_name: str) -> bytes:
    if not file:
        raise HTTPException(status_code=422, detail=f"Missing file: {field_name}")

    content_type = (file.content_type or "").lower()
    if content_type != "application/pdf":
        raise HTTPException(status_code=415, detail=f"{field_name} must be application/pdf")

    data = await file.read()
    if len(data) > MAX_PDF_BYTES:
        raise HTTPException(status_code=413, detail=f"{field_name} too large (max {MAX_PDF_BYTES} bytes)")
    if not data.startswith(b"%PDF"):
        # Best-effort sanity check
        raise HTTPException(status_code=415, detail=f"{field_name} is not a valid PDF")
    return data

