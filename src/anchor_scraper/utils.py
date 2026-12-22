"""Self-contained HTTP, date/number parsing, OCR, and Preqt-DB reader utilities."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import httpx
import pymupdf
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

log = logging.getLogger(__name__)

BSE_HOME = "https://www.bseindia.com/markets/PublicIssues/IPOIssues_new"
BSE_LANDING_NG_API = "https://api.bseindia.com/BseIndiaAPI/api/HomePage_Issues_BBS_Landing_ng/w"
BSE_ISSUE_DETAIL_API = "https://api.bseindia.com/BseIndiaAPI/api/GetMkt_ISSUE_BBS_IPO/w"
BSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bseindia.com/",
    "Origin": "https://www.bseindia.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DATE_MONTH_FIRST = re.compile(
    r"(?P<mon>[A-Za-z]{3,9})\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?\s*,?\s*(?P<year>\d{4})",
    re.I,
)
_DATE_DAY_FIRST = re.compile(
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?\s+(?P<mon>[A-Za-z]{3,9})\s*,?\s*(?P<year>\d{4})",
    re.I,
)
_DATE_NUMERIC = re.compile(r"\b(?P<day>\d{1,2})[./-](?P<mon>\d{1,2})[./-](?P<year>(?:19|20)\d{2})\b")


class RetryableHttpError(RuntimeError):
    def __init__(self, status_code: int, url: str):
        super().__init__(f"HTTP {status_code} from {url}")
        self.status_code = status_code


class RateLimitedClient:
    """httpx client with per-host throttling, session cookies, and automatic retries."""

    def __init__(
        self,
        user_agent: str = BSE_HEADERS["User-Agent"],
        timeout: int = 30,
        min_interval: float = 0.8,
        max_retries: int = 3,
    ):
        self._client = httpx.Client(
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=timeout,
            follow_redirects=True,
        )
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._last_call: dict[str, float] = {}

    def _throttle(self, url: str) -> None:
        host = httpx.URL(url).host
        last = self._last_call.get(host, 0.0)
        wait = self._min_interval - (time.monotonic() - last)
        if wait > 0:
            time.sleep(wait)
        self._last_call[host] = time.monotonic()

    def _request_with_retry(self, method: str, url: str, **kw) -> httpx.Response:
        @retry(
            retry=retry_if_exception_type((httpx.TransportError, httpx.TimeoutException, RetryableHttpError)),
            stop=stop_after_attempt(self._max_retries),
            wait=wait_exponential(multiplier=1.5, min=2.0, max=20.0),
            reraise=True,
        )
        def _do() -> httpx.Response:
            self._throttle(url)
            resp = self._client.request(method, url, **kw)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise RetryableHttpError(resp.status_code, url)
            return resp

        return _do()

    def get(self, url: str, **kw) -> httpx.Response:
        return self._request_with_retry("GET", url, **kw)

    def warm_session(self, url: str, headers: Optional[dict] = None) -> None:
        try:
            self._throttle(url)
            self._client.get(url, headers=headers or {})
        except Exception as exc:  # noqa: BLE001
            log.debug("Session warm-up failed for %s: %s", url, exc)

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def to_float(raw: str) -> Optional[float]:
    if not raw:
        return None
    # Strip trailing OCR slash/dash artifacts like "/-", "i-", "l-"
    normalized = re.sub(r"[il/|]?\-$", "", raw.strip(), flags=re.I)
    # Indian lakh-style OCR dot before 3 digits (e.g. "2,32.000" -> "2,32000")
    normalized = re.sub(r"(,\d{2})\.(\d{3})\b", r"\1\2", normalized)
    # A dot followed later by a comma (e.g. "11,99.95,200") is an OCR comma, not a decimal point
    normalized = re.sub(r"\.(?=[^.]*,)", "", normalized)
    cleaned = re.sub(r"[,`\s₹$]", "", normalized).strip()
    cleaned = re.sub(r"/-$", "", cleaned)
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    if cleaned.count(".") >= 2:
        parts = cleaned.split(".")
        if len(parts[-1]) == 2 and all(p.isdigit() for p in parts if p):
            cleaned = "".join(parts[:-1]) + "." + parts[-1]
        elif all(p.isdigit() for p in parts if p):
            cleaned = "".join(parts)
    try:
        return float(cleaned)
    except ValueError:
        return None


def to_iso(text: str) -> Optional[str]:
    if not text:
        return None
    for rx in (_DATE_MONTH_FIRST, _DATE_DAY_FIRST):
        for m in rx.finditer(text):
            mon = _MONTHS.get(m.group("mon").lower())
            if not mon:
                continue
            day, year = int(m.group("day")), int(m.group("year"))
            if 1 <= day <= 31 and 1990 <= year <= 2100:
                return f"{year:04d}-{mon:02d}-{day:02d}"
    m = _DATE_NUMERIC.search(text)
    if m:
        day, mon, year = int(m.group("day")), int(m.group("mon")), int(m.group("year"))
        if 1 <= mon <= 12 and 1 <= day <= 31:
            return f"{year:04d}-{mon:02d}-{day:02d}"
    return None


def parse_iso_date(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = str(raw).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    for fmt in ("%m/%d/%Y", "%d/%m/%Y", "%Y-%m-%dT%H:%M:%S", "%d-%m-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(s[:19], fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return to_iso(s)


def is_unreadable_text(text: str) -> bool:
    if not text or len(text.strip()) < 25:
        return True
    if "(cid:" in text:
        return True
    # Detect garbled pre-embedded OCR layers (e.g. TOI'/\L, ]\{utual, Managers,,)
    if "\\" in text or re.search(r"[/\\|{}\[\]]{2,}|,,", text):
        return True
    alpha = sum(1 for c in text if c.isalpha())
    return alpha < 15


_RAPID_OCR_ENGINE = None
_RAPID_OCR_LOCK = threading.Lock()


def _get_rapid_ocr():
    global _RAPID_OCR_ENGINE
    if _RAPID_OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _RAPID_OCR_ENGINE = RapidOCR()
    return _RAPID_OCR_ENGINE


def extract_page_with_ocr(pdf_path: Path, page_num_1based: int, tmp_dir: Path) -> tuple[str, list[dict[str, Any]]]:
    """Render a PDF page via PyMuPDF (200 DPI) and OCR with RapidOCR (tesseract fallback)."""
    png_path = tmp_dir / f"page_{page_num_1based}.png"
    try:
        doc = pymupdf.open(str(pdf_path))
        try:
            page = doc[page_num_1based - 1]
            pix = page.get_pixmap(dpi=200, colorspace=pymupdf.csRGB)
            img_bytes = pix.tobytes("png")
        finally:
            doc.close()

        try:
            with _RAPID_OCR_LOCK:
                engine = _get_rapid_ocr()
                result, _ = engine(img_bytes)
            words: list[dict[str, Any]] = []
            if result:
                for item in result:
                    box, txt, _score = item
                    txt_s = str(txt).strip()
                    if not txt_s:
                        continue
                    xs = [p[0] for p in box]
                    ys = [p[1] for p in box]
                    left = int(min(xs))
                    top = int(min(ys))
                    width = max(1, int(max(xs) - left))
                    height = max(1, int(max(ys) - top))
                    words.append(
                        {
                            "left": left,
                            "top": top,
                            "width": width,
                            "height": height,
                            "text": txt_s,
                        }
                    )
            # Reconstruct plain text grouped by visual y-line
            words_sorted = sorted(words, key=lambda w: (w["top"], w["left"]))
            lines_out: list[str] = []
            cur_line: list[dict[str, Any]] = []
            cur_y = -999
            for w in words_sorted:
                if not cur_line or abs(w["top"] - cur_y) <= 16:
                    cur_line.append(w)
                    if cur_y < 0:
                        cur_y = w["top"]
                else:
                    cur_line.sort(key=lambda x: x["left"])
                    lines_out.append(" ".join(x["text"] for x in cur_line))
                    cur_line = [w]
                    cur_y = w["top"]
            if cur_line:
                cur_line.sort(key=lambda x: x["left"])
                lines_out.append(" ".join(x["text"] for x in cur_line))
            return "\n".join(lines_out), words
        except ImportError:
            pass

        png_path.write_bytes(img_bytes)
        res = subprocess.run(
            ["tesseract", str(png_path), "stdout", "--psm", "6", "tsv"],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        words = []
        lines_map: dict[tuple[int, int, int], list[str]] = {}
        for line in (res.stdout or "").splitlines()[1:]:
            parts = line.split("\t")
            if len(parts) < 12:
                continue
            txt = parts[11].strip()
            if not txt:
                continue
            try:
                left = int(parts[6])
                top = int(parts[7])
                width = int(parts[8])
                height = int(parts[9])
                key = (int(parts[2]), int(parts[3]), int(parts[4]))
            except ValueError:
                continue
            words.append({"left": left, "top": top, "width": width, "height": height, "text": txt})
            lines_map.setdefault(key, []).append(txt)
        plain = "\n".join(" ".join(v) for v in lines_map.values())
        return plain, words
    except Exception as exc:  # noqa: BLE001
        log.debug("OCR failed for %s page %d: %s", pdf_path, page_num_1based, exc)
        return "", []


@dataclass
class IpoInputRecord:
    """Lightweight read-only view of an IPO record from Preqt's database."""

    ipo_id: str
    company_name: str
    issue_year: Optional[int] = None
    isin: Optional[str] = None
    exchange_symbol: Optional[str] = None
    open_date: Optional[str] = None
    close_date: Optional[str] = None
    listing_date: Optional[str] = None
    detail_url: Optional[str] = None
    source_references: list[dict[str, Any]] = field(default_factory=list)
    documents: list[dict[str, Any]] = field(default_factory=list)


def load_ipos_from_preqt_db(preqt_db_path: Path, year: int) -> list[IpoInputRecord]:
    """Read IPO records for ``year`` in natural DB order from Preqt's SQLite DB."""
    if not preqt_db_path.exists():
        raise FileNotFoundError(f"Preqt database not found: {preqt_db_path}")
    con = sqlite3.connect(f"file:{preqt_db_path}?mode=ro", uri=True)
    try:
        cur = con.cursor()
        cur.execute("SELECT data FROM ipo_records WHERE issue_year = ?", (year,))
        out: list[IpoInputRecord] = []
        for (raw_json,) in cur.fetchall():
            d = json.loads(raw_json)
            out.append(
                IpoInputRecord(
                    ipo_id=d["ipo_id"],
                    company_name=d["company_name"],
                    issue_year=d.get("issue_year"),
                    isin=d.get("isin"),
                    exchange_symbol=d.get("exchange_symbol"),
                    open_date=(d.get("open_date") or {}).get("value"),
                    close_date=(d.get("close_date") or {}).get("value"),
                    listing_date=(d.get("listing_date") or {}).get("value"),
                    detail_url=d.get("detail_url"),
                    source_references=d.get("source_references") or [],
                    documents=(d.get("documents") or {}).get("value") or [],
                )
            )
        return out
    finally:
        con.close()
