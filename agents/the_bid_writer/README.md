## The Bid Writer (De Matchmaker) — Taskyard-proof v1 (API/Webhook)

Autonome agent service (API mode) die **2 PDF’s** ontvangt (uitvraag + CV) en binnen ~30s een **motivatiebrief + match-tabel** teruggeeft (en uploadt) volgens **Taskyard Webhook Spec v1**.

### Deliverables (map-inhoud)
- `api_server.py`: FastAPI server met `POST /run` (strikt `/run`, geen `/run/`)
- `main.py`: core flow (extract → compose → PDF → upload → JSON)
- `utils.py`: PDF parsing, hashing, signing, idempotency cache helpers
- `agent.json`: spec/contract (headers, signing template, limits)
- `requirements.txt`
- `Dockerfile`
- `templates/` (optioneel) prompt/brief templates

### Env vars
- **Required**
  - `TASKYARD_SECRET`: Webhook Secret uit Taskyard
- **Optional**
  - `MAX_SKEW_SECONDS` (default `300`)
  - `IDEMPOTENCY_TTL_SECONDS` (default `3600`)
  - `MAX_PDF_BYTES` (default `15728640` = 15MB per PDF)

### Run lokaal (Python)

```bash
cd "agents/the_bid_writer"
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export TASKYARD_SECRET="replace_me"
uvicorn api_server:app --host 0.0.0.0 --port 8080
```

### Run lokaal (Docker)

```bash
cd "agents/the_bid_writer"
docker build -t the-bid-writer:local .
docker run --rm -p 8080:8080 -e TASKYARD_SECRET="replace_me" the-bid-writer:local
```

### Local “upload sink” (PUT endpoint) voor happy-path tests
Taskyard geeft een presigned `upload_url` waar je een **PUT** op doet. Voor lokaal testen kun je dit mini-servertje draaien (schrijft `out.pdf` weg).

```bash
python - <<'PY'
from http.server import BaseHTTPRequestHandler, HTTPServer

class H(BaseHTTPRequestHandler):
    def do_PUT(self):
        length = int(self.headers.get("Content-Length","0"))
        body = self.rfile.read(length)
        with open("out.pdf","wb") as f:
            f.write(body)
        self.send_response(200); self.end_headers()
        self.wfile.write(b"ok")

HTTPServer(("0.0.0.0", 9009), H).serve_forever()
PY
```

Dan is je `upload_url`: `http://localhost:9009/out.pdf`

### Signing (Taskyard Spec v1) — exact

Headers:
- `X-Taskyard-Timestamp`: unix seconds (string)
- `X-Taskyard-Idempotency-Key`: **job_id**
- `X-Taskyard-Signature`: `v1=<hex>`

Hashing:
- `hex_job = sha256(job_pdf_raw_bytes)`
- `hex_cv  = sha256(cv_pdf_raw_bytes)`
- `payload_sha256 = sha256( hex_job + "." + hex_cv )`

Message:
- `msg = "{ts}.POST./run.{job_id}.{payload_sha256}"`

Signature:
- `hex(hmac_sha256(TASKYARD_SECRET, msg))`

### Test curl (happy path)

```bash
cd "agents/the_bid_writer"
ts="$(date +%s)"
job_id="demo-001"
upload_url="http://localhost:9009/out.pdf"

payload_sha256="$(
python - <<'PY'
import hashlib
def sha(b): return hashlib.sha256(b).hexdigest()
job=open("job.pdf","rb").read()
cv=open("cv.pdf","rb").read()
hex_job=sha(job); hex_cv=sha(cv)
print(sha((hex_job+"."+hex_cv).encode()))
PY
)"

sig="$(
TS="$ts" JOB_ID="$job_id" PAYLOAD_SHA256="$payload_sha256" python - <<'PY'
import hmac, hashlib, os
secret=os.environ["TASKYARD_SECRET"].encode()
ts=os.environ["TS"]
job_id=os.environ["JOB_ID"]
payload=os.environ["PAYLOAD_SHA256"]
msg=f"{ts}.POST./run.{job_id}.{payload}".encode()
print("v1="+hmac.new(secret,msg,hashlib.sha256).hexdigest())
PY
)"

curl -sS -X POST "http://localhost:8080/run" \
  -H "X-Taskyard-Timestamp: $ts" \
  -H "X-Taskyard-Idempotency-Key: $job_id" \
  -H "X-Taskyard-Signature: $sig" \
  -F "job_id=$job_id" \
  -F "upload_url=$upload_url" \
  -F "completion_mode=review" \
  -F "job_pdf=@job.pdf;type=application/pdf" \
  -F "cv_pdf=@cv.pdf;type=application/pdf"
```

### Replay test (idempotency)
Stuur exact dezelfde request (zelfde `job_id` / idempotency key) binnen 1 uur opnieuw: je krijgt **exact dezelfde JSON** terug + header `X-Taskyard-Idempotent-Replay: true`.

### Minimal testplan
- **Happy path**: 2 PDFs → output PDF upload (PUT) → JSON ok
- **Replay**: zelfde idempotency key → replay header true
- **Bad signature**: 403
- **Missing one PDF**: 422
- **Too large**: 413
- **Wrong content-type**: 415

### Wat je in Taskyard invult
- **Webhook URL**: `https://<deployed-service>/run`
- **Webhook Secret**: Taskyard toont secret → zet exact dezelfde waarde als `TASKYARD_SECRET` op de host

