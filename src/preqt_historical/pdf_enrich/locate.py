"""Locate and cache any available PDF (RHP, DRHP, Prospectus, Addendum, or filing PDF) for an IPO."""
from __future__ import annotations

import hashlib
import io
import logging
import zipfile
from pathlib import Path
from typing import Optional

from ..http import RateLimitedClient

log = logging.getLogger(__name__)

_DOC_PRIORITY = {
    "RHP": 0,
    "PROSPECTUS": 1,
    "FINAL_PROSPECTUS": 1,
    "DRHP": 2,
    "OFFER_DOCUMENT": 3,
    "ADDENDUM": 4,
    "BASIS_OF_ALLOTMENT": 5,
    "PDF": 6,
}


def locate_pdf_urls(rec) -> list[tuple[str, str]]:
    """Return ordered ``(doc_type, url)`` pairs for any PDF attached to ``rec``.

    Prioritizes RHP -> Prospectus -> DRHP -> other SEBI/BSE PDFs, so enrichment
    works even when RHP/DRHP is unavailable and only an addendum, observation
    letter, or generic filing PDF exists.
    """
    candidates: list[tuple[int, str, str]] = []
    seen_urls: set[str] = set()

    def _add(doc_type: str, url: Optional[str]) -> None:
        if not url or not isinstance(url, str):
            return
        clean = url.strip()
        if not clean or clean in seen_urls:
            return
        seen_urls.add(clean)
        dt_upper = (doc_type or "PDF").upper()
        prio = _DOC_PRIORITY.get(dt_upper, 7)
        low_u = clean.lower()
        if prio >= 7 and any(t in low_u for t in ("price", "band", "corrigendum", "addendum", "advert")):
            prio = 9
        candidates.append((prio, dt_upper, clean))

    docs_slot = getattr(rec, "documents", None)
    docs = getattr(docs_slot, "value", None) or []
    for d in docs:
        url = getattr(d, "url", None)
        dt = getattr(d, "doc_type", None) or ""
        title = getattr(d, "title", None) or ""
        if url and (
            ".pdf" in url.lower()
            or ".zip" in url.lower()
            or "pdf" in dt.lower()
            or "rhp" in dt.lower()
            or "prospectus" in dt.lower()
        ):
            _add(dt or "PDF", url)

    extras = getattr(rec, "extras", None) or {}
    for key, dt in (("rhp_url", "RHP"), ("prospectus_url", "PROSPECTUS"), ("drhp_url", "DRHP"), ("pdf_url", "PDF")):
        _add(dt, extras.get(key))

    for ref in getattr(rec, "source_references", None) or []:
        s_url = getattr(ref, "source_url", None)
        if s_url and ".pdf" in s_url.lower():
            _add("PDF", s_url)

    candidates.sort(key=lambda item: item[0])
    return [(dt, url) for _, dt, url in candidates]


def find_cached_pdf(url: str, cache_dir: Path) -> Optional[Path]:
    """Return path to cached PDF under ``<cache_dir>/pdfs/<sha1>.pdf`` if present."""
    digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
    path = Path(cache_dir) / "pdfs" / f"{digest}.pdf"
    if path.exists() and path.stat().st_size > 0:
        return path
    return None


def _extract_pdf_from_zip(raw: bytes) -> Optional[bytes]:
    """Return RHP/Prospectus PDF bytes inside a ZIP archive (ignoring GID/GIP docs)."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            pdf_names = [
                n for n in zf.namelist()
                if n.lower().endswith(".pdf") and not n.startswith("__MACOSX")
            ]
            if not pdf_names:
                return None
            non_gid = [
                n for n in pdf_names
                if not any(tag in n.lower() for tag in ("gid", "gip", "general_information"))
            ]
            pool = non_gid or pdf_names
            pool.sort(
                key=lambda n: (
                    0 if "rhp" in n.lower() else (1 if "prospectus" in n.lower() else 2),
                    -zf.getinfo(n).file_size,
                )
            )
            return zf.read(pool[0])
    except Exception:  # noqa: BLE001
        return None


def download_pdf(
    url: str,
    cache_dir: Path,
    *,
    http: Optional[RateLimitedClient] = None,
) -> Optional[Path]:
    """Return cached PDF path, downloading (and unzipping if .zip) via ``http`` if needed."""
    cached = find_cached_pdf(url, cache_dir)
    if cached is not None:
        return cached
    if http is None:
        return None
    fetch_url = url.replace("https://nsearchives.nseindia.com/", "https://nsearchives.nseindia.in/")
    try:
        if "bseindia.com" in fetch_url.lower():
            hdrs = {
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                "Referer": "https://www.bseindia.com/",
            }
        elif "nseindia" in fetch_url.lower():
            hdrs = {
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
                "Referer": "https://www.nseindia.com/",
            }
        else:
            hdrs = {}
        resp = http.get(fetch_url, headers=hdrs)
        if resp.status_code >= 400 or not resp.content:
            log.debug("PDF download failed (%s) for %s", resp.status_code, url)
            return None
        pdf_bytes: Optional[bytes] = resp.content
        if pdf_bytes[:4] == b"PK\x03\x04" or url.lower().endswith(".zip"):
            pdf_bytes = _extract_pdf_from_zip(pdf_bytes)
        if not pdf_bytes or not pdf_bytes[:5].startswith(b"%PDF"):
            log.debug("URL did not return PDF/ZIP-with-PDF bytes: %s", url)
            return None
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        target = Path(cache_dir) / "pdfs" / f"{digest}.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(pdf_bytes)
        return target
    except Exception as exc:  # noqa: BLE001
        log.debug("PDF download error for %s: %s", url, exc)
        return None
