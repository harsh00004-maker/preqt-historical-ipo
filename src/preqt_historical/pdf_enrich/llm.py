"""Optional Claude API prose extraction for long-form prospectus sections."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

from .parse import ParsedProspectus

log = logging.getLogger(__name__)


def extract_llm_sections(
    pp: ParsedProspectus,
    *,
    ipo_id: str,
    cache_dir: Path,
    api_key: str,
    model: str = "claude-sonnet-4-6",
) -> dict[str, str]:
    """Extract structured prose sections via Claude API if configured; cached on disk."""
    cache_file = Path(cache_dir) / "llm" / f"{ipo_id}.json"
    if cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            return {f"llm_{k}": json.dumps(v) if not isinstance(v, str) else v for k, v in data.items() if v}
        except Exception:  # noqa: BLE001
            pass

    if not api_key:
        return {}

    try:
        import anthropic  # type: ignore[import-not-found]
    except ImportError:
        log.debug("anthropic package not installed; skipping --llm extraction")
        return {}

    business_txt = pp.section_text("our_business", max_pages=6)[:12000]
    mgmt_txt = pp.section_text("our_management", max_pages=6)[:10000]
    ind_txt = pp.section_text("industry_overview", max_pages=5)[:10000]
    if not (business_txt or mgmt_txt or ind_txt):
        return {}

    prompt = (
        "Extract concise JSON from these Indian IPO prospectus excerpts with keys: "
        "`business` ({business_model, products, services, key_clients}), "
        "`board_of_directors` (list of {name, designation, bio}), "
        "`industry` ({overview, growth_drivers}). Return ONLY valid JSON.\n\n"
        f"BUSINESS:\n{business_txt}\n\nMANAGEMENT:\n{mgmt_txt}\n\nINDUSTRY:\n{ind_txt}"
    )
    try:
        client = anthropic.Anthropic(api_key=api_key)
        msg = client.messages.create(
            model=model,
            max_tokens=2000,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = "".join(getattr(b, "text", "") for b in msg.content).strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start == -1 or end == -1:
            return {}
        parsed: dict[str, Any] = json.loads(raw[start : end + 1])
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(parsed, indent=2), encoding="utf-8")
        return {f"llm_{k}": json.dumps(v) for k, v in parsed.items() if v}
    except Exception as exc:  # noqa: BLE001
        log.warning("LLM extraction failed for %s: %s", ipo_id, exc)
        return {}
