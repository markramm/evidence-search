"""Local dynamic filtering: return the fields, not the page.

The Claude API's `web_search_20260209+` dynamic filtering runs code that filters
search results BEFORE they enter the context window. That is an API-level tool
parameter and is not exposed as a Claude Code setting -- so we cannot switch it
on for workers. But we can do the same job locally, and for the sources this
pipeline actually uses we can do it better, because we know the schemas.

Measured baseline (2026-08-19 session): 13 workers, 2,317,424 tokens, 1,168 tool
calls -- ~1,984 tokens per tool call. The heaviest workers were not
reasoning-heavy; they were fetch-and-scan loops. Preservation spent 269K across
140 calls; ownership 218K across 126. A worker fetched a page, most of it landed
in context, and it extracted three fields.

This module extracts the fields first. Same information, a fraction of the
tokens, and -- because extraction is deterministic -- no loss of fidelity on the
parts that matter.
"""
from __future__ import annotations

import re

from bs4 import BeautifulSoup

# Cheap, conservative estimate. Good enough to report savings honestly.
CHARS_PER_TOKEN = 4


def est_tokens(s: str) -> int:
    return max(1, len(s) // CHARS_PER_TOKEN)


def page_text(html: str, max_chars: int = 0) -> str:
    """Strip chrome and return readable text.

    Removes script/style/nav/header/footer/aside -- the parts that cost tokens
    and carry no information for an investigator.
    """
    soup = BeautifulSoup(html, "html.parser")
    # <header> is site chrome at the top of a page and the HEADLINE BLOCK inside
    # an article: <article><header><h1>..</h1><p>By ..</p></header>. Stripping
    # every <header> removed the headline and byline before grep ran, so a
    # search for either reported no match in a document that opens with them.
    # Keep a header that belongs to the content or carries the page's h1.
    for tag in soup.find_all("header"):
        if getattr(tag, "decomposed", False):
            continue
        if tag.find_parent(["article", "main"]) is None and tag.find("h1") is None:
            tag.decompose()
    for tag in soup(["script", "style", "nav", "footer", "aside", "noscript", "svg"]):
        tag.decompose()
    text = soup.get_text("\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return text[:max_chars] if max_chars else text


def grep(html_or_text: str, patterns: list[str], context_chars: int = 160,
         is_html: bool = True, max_hits: int = 40) -> list[dict]:
    """Return matching passages. `max_hits` is PER PATTERN, not global.

    Every pattern is always searched to completion, and a pattern that exceeds
    the cap reports its true total rather than silently showing a prefix.
    """
    """Return only the passages matching the caller's patterns.

    This is the highest-leverage primitive here: a worker asking 'does this page
    mention <person-h> or a manager roster?' should receive four matching
    lines, not a 90KB page.
    """
    text = page_text(html_or_text) if is_html else html_or_text
    out: list[dict] = []
    # Per-pattern accounting. The cap used to be global with an early `return`,
    # so a first pattern with 40 matches meant later patterns were NEVER
    # SEARCHED -- reported as zero matches at "100.0% reduction", exit 0. A
    # false absence produced by the search path itself, which is the failure
    # this package exists to prevent. Found by a worker whose terms were
    # provably present in the document.
    truncated: dict[str, int] = {}
    for pat in patterns:
        try:
            rx = re.compile(pat, re.I)
        except re.error:
            rx = re.compile(re.escape(pat), re.I)
        n = 0
        for m in rx.finditer(text):
            n += 1
            if n > max_hits:
                continue          # keep counting; stop collecting
            a = max(0, m.start() - context_chars)
            b = min(len(text), m.end() + context_chars)
            out.append({"pattern": pat, "match": m.group(0),
                        "context": re.sub(r"\s+", " ", text[a:b]).strip()})
        if n > max_hits:
            truncated[pat] = n
    if truncated:
        # Say so rather than letting a capped result read as a complete one.
        out.append({"pattern": "__truncated__", "match": "",
                    "context": "; ".join(
                        f"{p!r} matched {c} times, showing first {max_hits}"
                        for p, c in truncated.items())})
    return out


# Identifier patterns this beat uses constantly.
# Tightened 2026-08-19 after a first cut matched "BROADCASTING" as a UEI and
# "COURT" as a CAGE code. Government identifiers are alphanumeric MIXTURES; an
# all-letter token is a word. Every pattern below requires at least one digit,
# and the short ones (UEI/CAGE) require both a letter and a digit.
IDENTIFIERS = {
    # e.g. 15DDNE21P00000038, 70CDCR21P00000057, 47QSWA20D002K
    "federal_award":  r"\b\d{2}[A-Z]{2,6}\d{2}[A-Z][A-Z]?\d{5,8}[A-Z]?\b",
    # 1:16-cv-02237, 4:14-cv-00385, CF-2013-00038, CIV-15-188-M
    "docket":         r"\b\d{1,2}:\d{2}-[a-z]{2}-\d{4,6}\b"
                      r"|\bC[FVJMR]-\d{4}-\d{3,5}\b"
                      r"|\bCIV-\d{2}-\d{2,4}-[A-Z]\b",
    # 12 chars, must contain BOTH a letter and a digit (e.g. VG1HDQR1Y1P5)
    "uei":            r"\b(?=[A-Z0-9]{12}\b)(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{12}\b",
    # 5 chars, same mixture requirement (e.g. 4ZVJ2)
    "cage":           r"\b(?=[A-Z0-9]{5}\b)(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{5}\b",
    "ein":            r"\b\d{2}-\d{7}\b",
    # Three forms, because reporting writes money three ways and missing one
    # produces a confident-looking wrong answer. A worker ran --ids on an article
    # headlined "$313 Million Contract" and got back exactly one figure --
    # $70,035,000 -- at "100.0% reduction", because only the digit-grouped form
    # matched. The headline number was invisible.
    #   1. digit-grouped:  $313,769,023   $250,000.00
    #   2. scaled prose:   $313 million   $1.2 billion   $4.5bn
    #   3. trailing-unit:  70 million dollars
    # Bare "$1" stays excluded as noise: thousands, cents, or a scale word.
    "money":          r"\$\d{1,3}(?:,\d{3})+(?:\.\d{2})?\b"
                      r"|\$\d+\.\d{2}\b"
                      r"|\$\s?\d+(?:\.\d+)?\s*(?:million|billion|trillion|thousand|[mbk]n?\b)"
                      r"|\b\d+(?:\.\d+)?\s*(?:million|billion|trillion)\s+dollars\b",
    "date":           r"\b(?:19|20)\d{2}-\d{2}-\d{2}\b|\b\d{1,2}/\d{1,2}/(?:19|20)\d{2}\b",
    "usc_statute":    r"\b\d+\s+U\.?S\.?C\.?\s*§*\s*\d+[a-z]?\b|\b\d+\s+ILCS\s+[\d/.]+\b"
                      r"|\b\d+\s+O\.S\.\s*§*\s*\d+\b",
    "naics_psc":      r"\bNAICS\s*:?\s*\d{6}\b|\bPSC\s*:?\s*[A-Z]\d{3}\b",
    "cve":            r"\bCVE-\d{4}-\d{4,7}\b",
    "orcid":          r"\b\d{4}-\d{4}-\d{4}-\d{3}[\dX]\b",
}


def identifiers(html_or_text: str, kinds: list[str] | None = None,
                is_html: bool = True) -> dict[str, list[str]]:
    """Pull structured identifiers. Deterministic, and far cheaper than reading."""
    text = page_text(html_or_text) if is_html else html_or_text
    found: dict[str, list[str]] = {}
    for kind in (kinds or IDENTIFIERS):
        rx = IDENTIFIERS.get(kind)
        if not rx:
            continue
        hits = sorted(set(re.findall(rx, text)))
        if hits:
            found[kind] = hits[:60]
    return found


def tables(html: str, min_rows: int = 2) -> list[list[list[str]]]:
    """Extract tables as rows of cells.

    Registry and docket pages carry their payload in tables; a worker needs the
    cells, never the markup.
    """
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for t in soup.find_all("table"):
        rows = []
        for tr in t.find_all("tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            cells = [c for c in cells if c]
            if cells:
                rows.append(cells)
        if len(rows) >= min_rows:
            out.append(rows)
    return out


def savings(raw: str, extracted: str) -> dict:
    """Report honestly what the filtering saved -- including when it saved nothing.

    A negative "reduction" is not a saving and should never be printed as one.
    It happens legitimately: OCR output plus its provenance block can exceed a
    short scanned page's decoded text. Report that as expansion, plainly, rather
    than as a percentage with a minus sign that reads like a malfunction.
    """
    r, e = est_tokens(raw), est_tokens(extracted)
    pct = round(100 * (1 - e / r), 1) if r else 0.0
    return {"raw_tokens_est": r, "extracted_tokens_est": e,
            "saved_est": r - e,
            "reduction_pct": pct,
            "expanded": e > r}


def extract_target(
    target: str,
    *,
    store,
    limiter,
    grep_patterns: list[str] | None = None,
    want_ids: bool = False,
    want_tables: bool = False,
    want_text: bool = False,
    max_chars: int = 0,
    use_browser: bool = False,
    allow_ocr: bool = True,
    ocr_pages: int = 50,
    fetch_wait_s: float = 10.0,
    min_visible_chars: int = 200,
    http_fetch=None,
    read_pdf_fn=None,
) -> dict:
    """Fetch a URL or read a local file and extract fields/grep/tables/text.

    Shared by both `evidence-search extract` (CLI) and `evidence_extract` (MCP)
    so rate-limit accounting, CDP ungated-JS rendering fallback, PDF/OCR reads,
    and visibility checks behave identically.
    """
    import json
    import math
    import os
    from pathlib import Path
    import tempfile

    from . import browser as _browser
    from . import http as _http
    from .limits import bucket_for_url
    from .results import AccessBlocker, Blocker, Coverage, RateLimited

    fetch_fn = http_fetch or _http.fetch
    if read_pdf_fn is None:
        from ..cli import _read_pdf as read_pdf_fn

    def _reserve(url: str, *, via_browser: bool = False):
        bucket = bucket_for_url(url)
        ok, retry, why = limiter.reserve(
            bucket, wait_s=fetch_wait_s, honor_backoff=not via_browser
        )
        if ok:
            return bucket, None
        return bucket, RateLimited(
            query=url,
            coverage=Coverage(queried=[bucket], rate_limited=[bucket]),
            source=bucket,
            retry_after_s=math.ceil(retry) if retry else None,
            detail=f"{why}. Nothing was fetched; `evidence-search limits` shows the state.",
        )

    pdf_provenance = None
    render_backend = None
    is_url = target.startswith(("http://", "https://"))
    raw = ""

    if is_url:
        cdp_active = bool((os.environ.get(_browser.CDP_ENV) or "").strip())
        if use_browser:
            if _browser.host_allowed(target)[0] or cdp_active:
                _, refused = _reserve(target, via_browser=True)
                if refused is not None:
                    return {"outcome": refused}
            render_backend = _browser.current_backend(headless=True)
            raw, out = _browser.fetch(
                target,
                source="extract",
                query=target,
                store=store,
                allow_ungated_js=cdp_active,
            )
        else:
            bucket, refused = _reserve(target)
            if refused is not None:
                return {"outcome": refused}
            raw, out = fetch_fn(target, source=bucket, query=target)
            limiter.note_outcome(bucket, out, count_failure=False)

            needs_cdp = False
            if cdp_active:
                if out is not None and isinstance(out, AccessBlocker) and out.mechanism is Blocker.JS_ONLY:
                    needs_cdp = True
                elif out is None and raw and not raw.lstrip()[:5].startswith("%PDF"):
                    if len(page_text(raw)) < min_visible_chars:
                        needs_cdp = True
                    elif grep_patterns and "<script" in raw.lower():
                        pre = [m for m in grep(raw, list(grep_patterns), is_html=True)
                               if m["pattern"] != "__truncated__"]
                        if not pre:
                            needs_cdp = True
            if needs_cdp:
                _, refused = _reserve(target, via_browser=True)
                if refused is None:
                    b_raw, b_out = _browser.fetch(
                        target,
                        source="extract",
                        query=target,
                        store=store,
                        allow_ungated_js=True,
                    )
                    if b_raw and not b_out:
                        raw, out = b_raw, None
                        render_backend = _browser.current_backend(headless=True)
        if out is not None:
            return {"outcome": out}

        raw = raw or ""
        if raw.lstrip()[:5].startswith("%PDF"):
            bucket, refused = _reserve(target)
            if refused is not None:
                return {"outcome": refused}
            bin_bytes, berr = fetch_fn(target, source=bucket, query=target, binary=True)
            limiter.note_outcome(bucket, berr, count_failure=False)
            if berr is not None:
                return {"outcome": berr}
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
                tf.write(bin_bytes)
                tmp_pdf = Path(tf.name)
            try:
                raw, pdf_provenance, pdf_blk = read_pdf_fn(
                    tmp_pdf, target, allow_ocr, ocr_pages, "remote PDF"
                )
            finally:
                tmp_pdf.unlink(missing_ok=True)
            if pdf_blk is not None:
                return {"outcome": pdf_blk}
    else:
        p = Path(target).expanduser()
        if not p.exists():
            return {"file_not_found": target}
        head = b""
        try:
            with open(p, "rb") as fh:
                head = fh.read(5)
        except OSError:
            pass
        if head.startswith(b"%PDF"):
            raw, pdf_provenance, pdf_blk = read_pdf_fn(p, target, allow_ocr, ocr_pages)
            if pdf_blk is not None:
                return {"outcome": pdf_blk}
        else:
            raw = p.read_text(errors="replace")

    is_html = (is_url or target.endswith((".html", ".htm"))) and not pdf_provenance
    payload: dict = {}
    visible = len(page_text(raw)) if is_html else len(raw.strip())

    if grep_patterns:
        payload["matches"] = grep(raw, list(grep_patterns), is_html=is_html)
        found = [m for m in payload["matches"] if m["pattern"] != "__truncated__"]
        if not found and is_html and visible < min_visible_chars:
            return {
                "outcome": AccessBlocker(
                    query=target,
                    coverage=Coverage(queried=["extract"], errored={"extract": "no-visible-text"}),
                    mechanism=Blocker.SERVER_ERROR,
                    url=target,
                    detail=(
                        f"Only {visible} characters of visible text were served "
                        f"({len(raw):,} characters fetched). That is too little to "
                        "be the document: a stub, a script-rendered page or an "
                        "unrecognised wall. NO MATCHES here is NOT an absence. "
                        "Run with --text to see what was served."
                        + ("" if (not is_url or use_browser) else " Then retry with --browser.")
                    ),
                )
            }
    if want_ids:
        payload["identifiers"] = identifiers(raw, is_html=is_html)
    if want_tables:
        payload["tables"] = tables(raw) if is_html else []
    if want_text or not payload:
        payload["text"] = page_text(raw, max_chars) if is_html else raw[:max_chars or None]

    if pdf_provenance:
        payload["provenance"] = pdf_provenance
    if render_backend:
        payload["render_backend"] = render_backend

    stats = savings(raw, json.dumps(payload, default=str))
    return {
        "outcome": None,
        "payload": payload,
        "raw": raw,
        "is_html": is_html,
        "visible": visible,
        "pdf_provenance": pdf_provenance,
        "render_backend": render_backend,
        "stats": stats,
    }
