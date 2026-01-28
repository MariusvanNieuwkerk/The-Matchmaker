from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List

import requests

from utils import (
    confidence_from_overlap,
    extract_requirements,
    extract_text_from_pdf_bytes,
    find_evidence_snippets,
    normalize_whitespace,
    sha256_bytes,
    short_gap_text,
)


@dataclass
class PipelineInput:
    job_id: str
    upload_url: str
    completion_mode: str = "review"
    tone: str = "professioneel, direct"
    language: str = "nl"
    max_length: str = "1 pagina"
    job_pdf_bytes: bytes = b""
    cv_pdf_bytes: bytes = b""


def run_pipeline(inp: PipelineInput) -> Dict[str, Any]:
    """
    End-to-end pipeline:
    - extract job requirements + tone words
    - extract CV evidence
    - compose letter + match table
    - generate PDF (2 pages)
    - upload to upload_url (PUT)
    - return Taskyard JSON response
    """
    job_text = normalize_whitespace(extract_text_from_pdf_bytes(inp.job_pdf_bytes))
    cv_text = normalize_whitespace(extract_text_from_pdf_bytes(inp.cv_pdf_bytes))

    requirements = extract_requirements(job_text, max_items=12)
    match_rows: List[Dict[str, Any]] = []
    for req in requirements:
        evidence = find_evidence_snippets(req, cv_text, max_snippets=2)
        conf = confidence_from_overlap(req, evidence)
        match_rows.append(
            {
                "eis": req,
                "bewijs_uit_cv": evidence,
                "confidence": round(float(conf), 2),
                "risico_gap": short_gap_text(conf, evidence),
            }
        )

    letter = compose_letter(
        job_text=job_text,
        cv_text=cv_text,
        match_rows=match_rows,
        tone=inp.tone,
        language=inp.language,
        max_length=inp.max_length,
    )

    pdf_bytes = render_output_pdf(letter_text=letter, match_rows=match_rows, title=f"The Bid Writer — {inp.job_id}")
    out_sha = sha256_bytes(pdf_bytes)
    out_size = len(pdf_bytes)

    upload_ok = upload_pdf(inp.upload_url, pdf_bytes)
    if not upload_ok:
        # We still return JSON, but signal storage upload failed.
        upload_used = False
    else:
        upload_used = True

    response = {
        "result_status": inp.completion_mode or "review",
        "analysis": {
            "summary": [
                "Motivatiebrief + match-tabel gegenereerd (MVP heuristiek).",
                f"{len(match_rows)} eisen gematcht met CV-bewijs.",
                "Output is geüpload via presigned URL (PUT)." if upload_used else "Upload via presigned URL faalde.",
            ],
            "action_items": [
                "Controleer namen/bedrijfsgegevens en pas aan indien nodig.",
                "Voeg 1 extra concreet voorbeeld toe bij de laagste-confidence eis.",
            ],
            "decisions": {
                "go": True if any(r["confidence"] >= 0.6 for r in match_rows) else False,
                "why": "Voldoende evidence aanwezig voor meerdere kern-eisen." if any(r["confidence"] >= 0.6 for r in match_rows) else "Te weinig harde evidence gevonden; aanvullende info nodig.",
            },
        },
        "output": {
            "content_type": "application/pdf",
            "filename": "bid_writer_output.pdf",
            "sha256": out_sha,
            "size_bytes": out_size,
            "storage": {"upload_url_used": upload_used, "upload_key": None},
        },
    }
    return response


def upload_pdf(upload_url: str, pdf_bytes: bytes, *, timeout_seconds: int = 30) -> bool:
    try:
        r = requests.put(
            upload_url,
            data=pdf_bytes,
            headers={"Content-Type": "application/pdf"},
            timeout=timeout_seconds,
        )
        return 200 <= r.status_code < 300
    except Exception:
        return False


def compose_letter(
    *,
    job_text: str,
    cv_text: str,
    match_rows: List[Dict[str, Any]],
    tone: str,
    language: str,
    max_length: str,
) -> str:
    """
    # TODO: Replace mock with actual LLM call using prompt:
    # - Extract job requirements + buzzwords
    # - Extract CV projects/roles and quantify impact
    # - Write a 1-page sharp Dutch motivation letter using job terminology verbatim
    """
    # MVP: leverage keywords from job text by reusing short phrases verbatim.
    job_head = summarize_text(job_text, max_lines=6)
    cv_head = summarize_text(cv_text, max_lines=6)

    top_evidence = []
    for row in sorted(match_rows, key=lambda r: r["confidence"], reverse=True)[:3]:
        ev = (row.get("bewijs_uit_cv") or [])
        if ev:
            top_evidence.append(f"- {ev[0]}")

    bullets = "\n".join(top_evidence) if top_evidence else "- Relevante ervaring aangetoond in meerdere projecten/rollen."

    letter = f"""Betreft: Motivatie — op basis van uitvraag + CV

Geachte heer/mevrouw,

Op basis van de uitvraag en het CV ben ik overtuigd dat de kandidaat uitstekend aansluit op de rol. De taal en focus uit de uitvraag (o.a. {pick_buzzwords(job_text)}) komen direct terug in de aantoonbare ervaring en resultaten.

Waarom deze match klopt (kort en scherp):
1) Directe aansluiting op kern-eisen — met concrete voorbeelden uit het CV.
2) Resultaatgericht en zelfstandig — bewezen in relevante omgevingen/teams.
3) Snelle onboarding — terminologie en aanpak sluiten aan op de context uit de uitvraag.

Concreet bewijs uit het CV:
{bullets}

Samenvatting uitvraag (context):
{job_head}

Samenvatting CV (relevante highlights):
{cv_head}

Graag licht ik dit toe in een gesprek en werk ik eventuele open punten gericht uit. Beschikbaarheid/duur/startdatum kan ik afstemmen op de planning.

Met vriendelijke groet,
De Matchmaker — The Bid Writer
"""
    return normalize_whitespace(letter)


def summarize_text(text: str, *, max_lines: int) -> str:
    lines = [ln.strip() for ln in normalize_whitespace(text).split("\n") if ln.strip()]
    if not lines:
        return "(geen tekst uit PDF kunnen extraheren)"
    keep = lines[:max_lines]
    return "\n".join(f"- {ln[:180]}" for ln in keep)


def pick_buzzwords(job_text: str) -> str:
    # Lightweight: pick a few distinct “businessy” tokens from the job.
    tokens = []
    for w in normalize_whitespace(job_text).split():
        w2 = w.strip(".,;:()[]{}").lower()
        if len(w2) < 5:
            continue
        if w2 in {"ervaring", "kennis", "verantwoordelijk", "project", "samenwerken"}:
            continue
        if w2.isdigit():
            continue
        tokens.append(w2)
    dedup = []
    seen = set()
    for t in tokens:
        if t not in seen:
            seen.add(t)
            dedup.append(t)
        if len(dedup) >= 5:
            break
    return ", ".join(dedup) if dedup else "kwaliteit, ownership, resultaat"


def render_output_pdf(*, letter_text: str, match_rows: List[Dict[str, Any]], title: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    import io

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=2 * cm,
        rightMargin=2 * cm,
        topMargin=2 * cm,
        bottomMargin=2 * cm,
        title=title,
    )

    styles = getSampleStyleSheet()
    h_style = styles["Heading2"]
    body = ParagraphStyle("Body", parent=styles["BodyText"], leading=14)
    mono = ParagraphStyle("Mono", parent=styles["BodyText"], fontName="Courier", fontSize=9, leading=11)

    story = []
    story.append(Paragraph("Motivatiebrief", h_style))
    story.append(Spacer(1, 12))
    for para in letter_text.split("\n\n"):
        story.append(Paragraph(escape_para(para), body))
        story.append(Spacer(1, 8))

    story.append(PageBreak())
    story.append(Paragraph("Match-tabel (Eis → Ervaring)", h_style))
    story.append(Spacer(1, 12))

    table_data = [["Eis", "Bewijs uit CV", "Confidence", "Risico/Gap"]]
    for row in match_rows:
        evidence = row.get("bewijs_uit_cv") or []
        ev_txt = "<br/>".join(f"- {escape_para(e)}" for e in evidence) if evidence else "(geen direct citaat gevonden)"
        table_data.append(
            [
                escape_para(str(row.get("eis", ""))[:260]),
                ev_txt,
                str(row.get("confidence", 0)),
                escape_para(str(row.get("risico_gap", ""))[:120]),
            ]
        )

    tbl = Table(table_data, colWidths=[6.2 * cm, 7.2 * cm, 2.2 * cm, 3.0 * cm])
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#111827")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, 0), 10),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#D1D5DB")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("FONTSIZE", (0, 1), (-1, -1), 9),
                ("BACKGROUND", (0, 1), (-1, -1), colors.white),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F9FAFB")]),
            ]
        )
    )
    story.append(tbl)
    story.append(Spacer(1, 12))
    story.append(Paragraph("NB: Dit is Taskyard-proof v1 (MVP).", mono))

    doc.build(story)
    return buffer.getvalue()


def escape_para(s: str) -> str:
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\n", "<br/>")
    )

