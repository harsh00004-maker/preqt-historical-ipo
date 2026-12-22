"""Cached PDF downloader for BSE Anchor Investor documents."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import zipfile
from pathlib import Path
from typing import Optional

from .models import AnchorDocumentCandidate
from .utils import BSE_HEADERS, RateLimitedClient

log = logging.getLogger(__name__)


def _extract_pdf_from_zip(raw: bytes) -> Optional[bytes]:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            pdf_names = [n for n in zf.namelist() if n.lower().endswith(".pdf")]
            if not pdf_names:
                return None
            # Prefer anchor-named PDF if multiple exist
            pdf_names.sort(key=lambda n: (0 if "anchor" in n.lower() else 1, len(n)))
            return zf.read(pdf_names[0])
    except Exception:  # noqa: BLE001
        return None


def _write_cache_meta(pdf_path: Path, cand: AnchorDocumentCandidate, actual_url: str) -> None:
    meta_path = pdf_path.with_suffix(".meta.json")
    if meta_path.exists():
        return
    meta = {
        "url": actual_url,
        "source": cand.source,
        "priority": cand.priority,
        "title": cand.title,
        "notice_no": cand.notice_no,
        "document_date": cand.document_date,
        "page_url": cand.page_url,
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def download_anchor_pdf(
    http: RateLimitedClient,
    cand: AnchorDocumentCandidate,
    cache_dir: Path,
    year: int,
) -> Optional[Path]:
    """Download and cache the PDF for ``cand``; returns local PDF path or None."""
    target_dir = Path(cache_dir) / "anchor" / str(year)
    target_dir.mkdir(parents=True, exist_ok=True)
    url_hash = hashlib.sha256(cand.url.encode("utf-8")).hexdigest()[:10]
    pdf_path = target_dir / f"{cand.ipo_id}_{url_hash}.pdf"

    if pdf_path.exists() and pdf_path.stat().st_size > 100:
        if pdf_path.read_bytes()[:5] == b"%PDF-":
            _write_cache_meta(pdf_path, cand, cand.url)
            return pdf_path

    default_ref = "https://www.nseindia.in/" if "nseindia." in cand.url.lower() else "https://www.bseindia.com/"
    headers = {
        "User-Agent": BSE_HEADERS["User-Agent"],
        "Referer": cand.page_url or default_ref,
        "Accept": "application/pdf,application/zip,application/octet-stream,*/*;q=0.8",
    }

    urls_to_try = [cand.url]
    if "/AttachLive/" in cand.url:
        urls_to_try.append(cand.url.replace("/AttachLive/", "/AttachHis/"))
    if "nsearchives.nseindia.com/" in cand.url:
        urls_to_try.append(cand.url.replace("nsearchives.nseindia.com/", "nsearchives.nseindia.in/"))
    elif "nsearchives.nseindia.in/" in cand.url:
        urls_to_try.append(cand.url.replace("nsearchives.nseindia.in/", "nsearchives.nseindia.com/"))

    for url in urls_to_try:
        try:
            resp = http.get(url, headers=headers)
            if resp.status_code >= 400 or not resp.content:
                continue
            raw = resp.content
            if raw[:2] == b"PK":
                extracted = _extract_pdf_from_zip(raw)
                if not extracted:
                    continue
                raw = extracted
            if raw[:5] != b"%PDF-":
                log.debug("Non-PDF response from %s (first bytes: %r)", url, raw[:20])
                continue
            pdf_path.write_bytes(raw)
            _write_cache_meta(pdf_path, cand, url)
            return pdf_path
        except Exception as exc:  # noqa: BLE001
            log.debug("Download failed for %s: %s", url, exc)

    return None
