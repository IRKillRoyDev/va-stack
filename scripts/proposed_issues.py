#!/usr/bin/env python3
"""Proposed-issues list for VA forms plus unofficial rating estimates.

Two outputs, side by side:
1. the full cited report (one row per claimed issue, with vault links to
   the records, the 38 CFR Part 4 wording, an unofficial estimate, and a
   gap analysis for the next level), and
2. a form-mapped list laid out column-for-column like the verified VA
   form for the user's track (skills/proposed-issues/forms.json).

Runs on the user's computer, offline, against the encrypted vault. Every
estimate carries ESTIMATE_NOTICE. Gap text names missing factors as
questions for the user's provider and never suggests anything for the
sake of a rating.

When to use: after condition-map and claim-citations, when the user wants
form-ready issues and an unofficial estimate.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.util
import json
import os
import re
import sys
import unicodedata
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "proposed-issues"
ECFR_FIXTURE = ROOT / "tests" / "fixtures" / "ecfr-part4-ratings-2026-10-14.json"

_SPEC = importlib.util.spec_from_file_location(
    "records_vault", Path(__file__).resolve().parent / "records_vault.py"
)
records_vault = importlib.util.module_from_spec(_SPEC)
sys.modules.setdefault("records_vault", records_vault)
_SPEC.loader.exec_module(records_vault)
redact = records_vault.local_search.redact
_ls = records_vault.local_search

_SCHED = importlib.util.spec_from_file_location(
    "schedule_catalog", Path(__file__).resolve().parent / "schedule_catalog.py"
)
schedule_catalog = importlib.util.module_from_spec(_SCHED)
sys.modules.setdefault("schedule_catalog", schedule_catalog)
_SCHED.loader.exec_module(schedule_catalog)

INSUFFICIENT = "insufficient evidence to estimate"
ESTIMATE_NOTICE = (
    "Unofficial estimate, not a VA decision. It is likely to differ after the "
    "VA exam (C&P exam). Confirm with a VA-accredited representative."
)
PUSHY = re.compile(
    r"worsen|to increase your rating|get more|raise your rating|higher rating by"
    r"|boost|maximi[sz]e|exaggerat|so you (?:can )?qualify|for the rating",
    re.IGNORECASE,
)
STATUSES = ("met", "not met", "not documented")


def _json(path: Path) -> dict:
    return json.loads(Path(path).read_text())


# SHA-256 of the reviewed data files. Changing either file means reviewing
# it again (verify_forms, check_criteria) and updating this pin in code.
MANIFEST = {
    "ecfr-part4-ratings-2026-10-14.json": (
        "cf7ea803f09f4d2c80afb885ffbf5d5672635f8bdbc9789d3da06961957f0ef4"
    ),
    "forms.json": "04fc6e4593948a1476aa358387a627b708e8f95f1bbf40f6c76578a7845a1c80",
    "rating-criteria.json": "3722e0c60626fcbfd84ccfd719f2647302b5e0319bf6d723a6ae3b38e629ad6a",  # noqa: E501
}


def check_manifest(name: str | None = None) -> None:
    """Raise ValueError if a pinned data file differs from its reviewed hash.

    When to use: on every load (load_forms, load_criteria, load_ecfr), so a tampered
    file is refused before it can shape a form row or an estimate.
    """
    for fname in [name] if name else MANIFEST:
        path = ECFR_FIXTURE if fname == ECFR_FIXTURE.name else SKILL_DIR / fname
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != MANIFEST[fname]:
            raise ValueError(f"manifest mismatch for {fname}: refusing to use it")


def load_forms() -> dict:
    """Load the verified form templates (manifest-checked).

    When to use: to map a track to its form and columns.
    """
    check_manifest("forms.json")
    return _json(SKILL_DIR / "forms.json")


def load_criteria() -> dict:
    """Load the structured Part 4 rating factors (manifest-checked).

    When to use: before estimating or analysing gaps.
    """
    check_manifest("rating-criteria.json")
    return _json(SKILL_DIR / "rating-criteria.json")


def _whole_phrase(text: str, phrase: str) -> bool:
    """True if phrase occurs in text as a whole criterion clause.

    A clause starts at a capital letter or number, or right after "or"/"or,"
    or a semicolon; it ends at a semicolon, period, or the next "or"/"and",
    a level number, or a capitalized heading. This rejects quotes that cut a
    criterion short or start mid-phrase (cherry-picking), and matches inside
    a longer word (e.g. "favorable" inside "Unfavorable").
    """
    if not phrase.strip():
        return False
    start = text.find(phrase)
    while start != -1:
        end = start + len(phrase)
        before = text[:start]
        ok_start = start == 0 or (
            before[-1].isspace()
            and (
                phrase[0].isupper()
                or phrase[0].isdigit()
                or re.search(r"(?:\bor,?|\band|;)\s*$", before) is not None
            )
        )
        after = text[slice(end, end + 8)]
        ok_end = (
            after == ""
            or after[0] in ";.,"
            or re.match(r"\s+(?:\d|or\b|and\b|Or\b|Note|[A-Z])", after) is not None
        )
        if ok_start and ok_end:
            return True
        start = text.find(phrase, start + 1)
    return False


def check_criteria(criteria: dict, ecfr: dict | None = None) -> list[str]:
    """Return problems: any DC or band cite not a whole clause of the eCFR text.

    When to use: on the build path (build_report) and in tests. Pass the
    session's eCFR document; the pinned fixture is used when ecfr is omitted.
    A model whose cite is not a whole clause of that text is refused.
    """
    sections = (ecfr if ecfr is not None else load_ecfr())["sections"]
    problems = []
    for code, dc in criteria["dcs"].items():
        text = sections.get(dc.get("section"), {}).get("text", "")
        if not text:
            problems.append(f"DC {code}: section {dc.get('section')} not in fixture")
            continue
        if not _whole_phrase(text, dc["dc_cite"]):
            problems.append(f"DC {code}: dc_cite not verbatim in §{dc['section']}")
        for factor in dc["factors"]:
            for band in factor["bands"]:
                if not _whole_phrase(text, band["cite"]):
                    problems.append(
                        f"DC {code} {factor['key']} {band['level']}: cite is not a"
                        f" whole verbatim criterion in §{dc['section']}"
                    )
    return problems


def load_ecfr() -> dict:
    """Load the cached eCFR Part 4 text (as-of date and URLs inside).

    When to use: to check quotes and read the §4.25 table.
    """
    check_manifest(ECFR_FIXTURE.name)
    return _json(ECFR_FIXTURE)


def _ecfr_for(data: dict) -> dict:
    """The pinned fixture, or a cfr-fetch file named in the input.

    A supplied file must have sections and an as-of date. Its URLs are
    still checked. The pinned fixture stays manifest-checked.
    """
    path = data.get("ecfr_file")
    if not path:
        return load_ecfr()
    doc = _json(Path(path))
    if not isinstance(doc.get("sections"), dict) or not doc.get("as_of"):
        raise ValueError("ecfr_file must have sections and as_of")
    return doc


URL_HOSTS = {
    "ecfr": frozenset({"www.ecfr.gov"}),
    "form": frozenset({"www.va.gov", "www.vba.va.gov"}),
}


def _url_ok(url, hosts: frozenset) -> bool:
    """True only for https://<allowed host>/<path>, nothing else.

    Parsed with urllib.parse.urlparse; the network location must equal an
    allowed host exactly, so user info (user@host), ports, other letter case
    and lookalike hosts (www.ecfr.gov.evil.example) are all refused, as are
    backslashes, whitespace and protocol-relative paths ("//").
    """
    if not isinstance(url, str) or "\\" in url or any(c.isspace() for c in url):
        return False
    parts = urlparse(url)
    return (
        url.startswith("https://")
        and parts.scheme == "https"
        and parts.netloc in hosts
        and parts.path.startswith("/")
        and not parts.path.startswith("//")
    )


def check_urls(ecfr: dict, forms: dict) -> list[str]:
    """Return problems: any report URL outside the allowlisted official sites.

    When to use: on the build path, so a link in the report can only point
    at eCFR (rule text) or VA.gov / VBA (forms).
    """
    problems = []
    for key, sec in ecfr["sections"].items():
        for field in ("url", "api_url"):
            if not _url_ok(sec.get(field), URL_HOSTS["ecfr"]):
                problems.append(f"§{key} {field} is not on https://www.ecfr.gov/")
    for name, form in forms["forms"].items():
        for field in ("vagov_url", "pdf_url"):
            if not _url_ok(form.get(field), URL_HOSTS["form"]):
                problems.append(f"{name} {field} is not on va.gov")
    return problems


def verify_forms(forms: dict | None = None) -> list[str]:
    """Return problems found comparing templates with the cached form PDFs.

    When to use: in tests and before producing a form-mapped list. An empty
    list means every column label, field name, and edition was verified.
    """
    forms = forms or load_forms()
    problems = []
    for name, form in forms["forms"].items():
        fx = _json(ROOT / forms["fixtures_dir"] / f"{name}.json")
        if fx.get("edition_in_pdf") != form["revision"]:
            problems.append(f"{name}: edition {form['revision']} not in PDF")
        page = fx["pages"][form["page"] - 1]
        if form["section"] not in page:
            problems.append(f"{name}: section label not on page {form['page']}")
        for col in form["columns"]:
            if col.get("status") != "VERIFIED":
                problems.append(f"{name}: {col['issue_field']} is UNVERIFIED")
            if col["label"] not in page:
                problems.append(f"{name}: label {col['label']!r} not on page")
            for field in col["fields"]:
                if field not in fx["fields"]:
                    problems.append(f"{name}: field {field} not in PDF")
    return problems


def _round_half_up(value: float) -> int:
    return int(Decimal(str(value)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def load_table() -> dict[tuple[int, int], int]:
    """Parse Table I of §4.25 from the cached eCFR text.

    When to use: inside combine(); keys are (row value, column rating).
    """
    text = load_ecfr()["sections"]["4.25"]["text"]
    body = text.split("[10 combined with 10 is 19]", 1)[1].split("(Authority", 1)[0]
    nums = [int(n) for n in body.split()]
    cols, cells = nums[:9], nums[9:]
    table = {(10, 10): 19}
    for i in range(0, len(cells), 10):
        row = cells[slice(i, i + 10)]
        for col, value in zip(cols, row[1:]):
            table[(row[0], col)] = value
    return table


def _step(table: dict, a: int, b: int) -> int:
    """Combine a running value with one more rating, as Table I does.

    When to use: inside combine(). Uses the table when it has the cell;
    for a non-table value (e.g. a bilateral 21) it applies the same
    efficiency arithmetic and keeps a whole number.
    """
    if (a, b) in table:
        return table[(a, b)]
    return _round_half_up(a + b * (100 - a) / 100)


def _as_pairs(bilateral: list | None) -> list[list[int]]:
    """Normalize one pair or a list of pairs to a list of int lists.

    A flat list of ints is one pair (`[10, 10]`). A list of lists is one
    pair per item (`[[10, 10], [20, 20]]`).
    """
    if not bilateral:
        return []
    if all(isinstance(item, int) for item in bilateral):
        return [list(bilateral)]
    pairs = []
    for item in bilateral:
        if isinstance(item, int) or not all(isinstance(n, int) for n in item):
            raise ValueError(
                "bilateral_pairs must be a pair of ratings, such as" " [[10, 10]]"
            )
        if len(item) < 2:
            raise ValueError("a bilateral pair needs two ratings")
        pairs.append(list(item))
    return pairs


def combine(
    ratings: list[int],
    bilateral: list | None = None,
) -> dict:
    """Combine ratings per §4.25 (and §4.26 for each bilateral pair).

    When to use: for the combined estimate. Ratings are ordered highest
    first; each step is read from Table I and kept as a whole number; the
    final value is converted to the nearest 10, with 5 adjusted upward.
    `bilateral` is one pair (`[10, 10]`) or several (`[[10, 10]]`). Each
    pair is combined, 10 percent of that value is added, and the result
    replaces the pair. The caller must not also leave those ratings in
    `ratings`.
    """
    table = load_table()
    pairs = _as_pairs(bilateral)
    bilateral_values = []
    for pair in pairs:
        ordered = sorted(pair, reverse=True)
        value = ordered[0]
        for rating in ordered[1:]:
            value = _step(table, value, rating)
        bilateral_values.append(_round_half_up(value * 1.1))
    out: dict = {
        "bilateral_value": bilateral_values[0] if len(bilateral_values) == 1 else None,
        "bilateral_values": bilateral_values,
    }
    values = sorted(list(ratings) + bilateral_values, reverse=True)
    if not values:
        return {**out, "order": [], "steps": [], "combined_value": 0, "final": 0}
    running = values[0]
    steps = []
    for r in values[1:]:
        new = _step(table, running, r)
        steps.append({"running": running, "next": r, "result": new})
        running = new
    final = _round_half_up(running / 10) * 10
    return {
        **out,
        "order": values,
        "steps": steps,
        "combined_value": running,
        "final": final,
    }


def check_gap_text(text: str) -> str:
    """Raise ValueError if gap text pushes the user toward a higher rating.

    When to use: on every gap question before output.
    """
    if PUSHY.search(text):
        raise ValueError(f"gap text not allowed: {text!r}")
    return text


def _band_level(factor: dict, value) -> int | None:
    """Return the level whose band contains value, or None if none does."""
    for band in factor["bands"]:
        if factor["kind"] == "category":
            if value in band["in"]:
                return band["level"]
            continue
        ok = True
        for op, test in (
            ("lt", lambda v, t: v < t),
            ("le", lambda v, t: v <= t),
            ("gt", lambda v, t: v > t),
            ("ge", lambda v, t: v >= t),
        ):
            if op in band and not test(value, band[op]):
                ok = False
        if ok:
            return band["level"]
    return None


def estimate(dc: dict | None, findings: dict) -> dict:
    """Estimate the level from documented factors ("at least one of" logic).

    When to use: per issue. Returns {"estimate", "hits", "notice"}: the
    estimate is INSUFFICIENT when no factor the criteria need is documented
    or the DC is not modelled; the notice is always attached.
    """
    level, hits = _estimate(dc, findings) if dc else (INSUFFICIENT, [])
    return {"estimate": level, "hits": hits, "notice": ESTIMATE_NOTICE}


def _estimate(dc: dict, findings: dict) -> tuple[int | str, list[dict]]:
    """Level and the bands that set it (no notice; use estimate())."""
    hits = []
    for factor in dc["factors"]:
        if factor["key"] in findings:
            level = _band_level(factor, findings[factor["key"]])
            if level is not None:
                band = next(b for b in factor["bands"] if b["level"] == level)
                hits.append(
                    {"factor": factor["key"], "level": level, "cite": band["cite"]}
                )
    if not hits:
        return INSUFFICIENT, []
    top = max(h["level"] for h in hits)
    return top, [h for h in hits if h["level"] == top]


def _show(value) -> str:
    return str(value).replace("_", " ")


def gap_analysis(dc_code: str, dc: dict, findings: dict, level) -> dict:
    """Compare documented factors with the next higher level.

    When to use: per issue, after estimate(). Each factor gets met, not
    met, or not documented, with a question for the user's provider.
    """
    levels = dc["levels"]
    if isinstance(level, int):
        higher = [lv for lv in levels if lv > level]
        if not higher:
            text = f"Already at the highest level listed for DC {dc_code} ({level}%)."
            return {"at_max": True, "text": text}
        nxt = higher[0]
    else:
        nxt = next(lv for lv in levels if lv > 0)
    factors = []
    for factor in dc["factors"]:
        band = next((b for b in factor["bands"] if b["level"] == nxt), None)
        if band is None:
            continue
        if factor["key"] not in findings:
            status = "not documented"
            question = factor["not_documented"].format(label=factor["label"])
        else:
            value = findings[factor["key"]]
            have = _band_level(factor, value)
            if have is not None and have >= nxt:
                status, question = "met", f"Records already show this ({_show(value)})."
            else:
                status = "not met"
                question = factor["not_met"].format(value=_show(value))
        factors.append(
            {
                "factor": factor["key"],
                "status": status,
                "cite": band["cite"],
                "question": check_gap_text(question),
            }
        )
    summary = " ".join(f["question"] for f in factors if f["status"] != "met")
    return {"at_max": False, "next_level": nxt, "factors": factors, "text": summary}


def _form_rows(
    form_name: str | None, issues: list[dict], cites: list[dict] | None = None
) -> dict:
    """Lay issues out column-for-column like the verified form.

    When to use: inside build_report(). `cites` holds each issue's label and
    flags from the cited report. The nexus (explanation) column never asserts
    a link: it holds LABEL plus any flags, for the user to read and fill in.
    Every form section carries the label, the flags, and NO_FLAG_NOTE.
    """
    cites = cites or [{"label": LABEL, "flags": []} for _ in issues]
    row_notes = [
        {"label": c["label"], "flags": list(c["flags"]), "note": NO_FLAG_NOTE}
        for c in cites
    ]
    all_flags = list(dict.fromkeys(f for c in cites for f in c["flags"]))
    if form_name is None:
        return {
            "form": None,
            "rows": [],
            "note": "no verified form for this track",
            "label": LABEL,
            "flags": all_flags,
            "row_notes": row_notes,
        }
    form = load_forms()["forms"][form_name]
    labels = {c["issue_field"]: c["label"] for c in form["columns"]}
    rows = []
    for issue, cite in zip(issues, cites):
        _check_date(issue.get("approx_date", ""))
        _check_decision_date(issue.get("decision_date", ""))
        values = {
            "condition": issue["condition"],
            "in_service_event": issue.get("in_service_event", ""),
            # Only the user's Yes or saved No text; never the tool on its own.
            "explanation": cite.get("nexus", ""),
            "approx_date": issue.get("approx_date", ""),
            "specific_issue": f"Service connection for {issue['condition']}",
            "decision_date": issue.get("decision_date", ""),
            "benefit": "COMPENSATION" if form_name == "21-0966" else "D.I.C.",
        }
        rows.append({labels[k]: redact(values[k])[0] for k in labels})
    return {
        "form": form_name,
        "title": form["title"],
        "revision": form["revision"],
        "section": form["section"],
        "vagov_url": form["vagov_url"],
        "pdf_url": form["pdf_url"],
        "rows": rows,
        "label": LABEL,
        "flags": all_flags,
        "row_notes": row_notes,
    }


APPROX_DATE = re.compile(r"(?:0[1-9]|1[0-2])-\d{4}")


DECISION_DATE = re.compile(r"(\d{2})-(\d{2})-(\d{4})")
MIN_YEAR = 1900
MIN_QUOTE = 20


def _check_date(value: str) -> None:
    """Reject anything but MM-YYYY (month and year only) or empty.

    When to use: on every approximate date, so a full date (which could be a
    date of birth) never reaches the form list. Years run 1900 to today.
    """
    if not value:
        return
    if not APPROX_DATE.fullmatch(value):
        raise ValueError(f"approximate date must be MM-YYYY: {value!r}")
    month, year = int(value[:2]), int(value[3:])
    today = datetime.date.today()
    if not MIN_YEAR <= year <= today.year or (year, month) > (today.year, today.month):
        raise ValueError(f"approximate date out of range: {value!r}")


def _check_decision_date(value: str) -> None:
    """Reject a VA decision date that is not a real MM-DD-YYYY date, 1900..today.

    When to use: on every decision date before it reaches a review form.
    """
    if not value:
        return
    m = DECISION_DATE.fullmatch(value)
    try:
        day = datetime.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    except (AttributeError, ValueError):
        raise ValueError(f"decision date must be MM-DD-YYYY: {value!r}") from None
    if not datetime.date(MIN_YEAR, 1, 1) <= day <= datetime.date.today():
        raise ValueError(f"decision date out of range: {value!r}")


LABEL = "cited, needs your read."
FLAG_NEGATIVE = "Possible negative or qualified opinion; read the context."
FLAG_WIDENED = (
    "Quote was widened to the whole sentence(s) it sits in; read the context."
)
FLAG_BOUNDARY = (
    "Sentence boundary next to the quote may be an abbreviation, or a negation"
    " or hedge sits just outside the context; read the context."
)
NO_FLAG_NOTE = "No flag does not mean the opinion is positive."
USER_UPDATED = records_vault.USER_UPDATED
REVIEW_PROMPT = (
    "Please review your file. Open each record page at the vault link shown"
    " for each row (page, line and date are given) and answer Yes or No:"
    " (a) confirm or correct what each quote means, especially rows flagged"
    f' "{FLAG_NEGATIVE}", "{FLAG_WIDENED}" or "{FLAG_BOUNDARY}";'
    " (b) list anything in the file that is missing from the report;"
    " (c) list any names or personal details that redaction missed."
    " A row is not final until you answer it. Your review is the final check."
)
NO_PROMPT = (
    "You answered No. Please type the rest of the missing sentence or paragraph"
    " from your record. Leave out names, Social Security numbers, dates of birth,"
    " addresses, phone numbers and other personal details (PII). What you type"
    " is checked and redacted again before it is saved, and the row is marked"
    f" {USER_UPDATED}."
)
_POINTER_DATE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}\b|\b\d{2}-\d{2}-\d{4}\b|\[DATE-\d{4}\]"
)
CONTEXT_SENTENCES = 2
_ABBREV_LIKE = re.compile(r"(?:[A-Za-z]\.){2,}|[A-Za-z]{1,4}\.")


NOT_FOUND = "quote not found in the record"


def cite_quote(vault, ev: dict, bot_id: str) -> dict:
    """Cite a quote with its record context; never judge what it means.

    When to use: on every evidence item. The tool only proves the quote is
    really in the record: it refuses an empty, too-short, or not-found quote,
    and otherwise always returns the citation (rows are never dropped):
    - "quote": the whole sentence(s) the quote sits in (whole-sentence rule;
      a partial quote is widened and flagged),
    - "context": 2 sentences before and 2 after, redacted, with the cited
      sentences marked [QUOTE]...[/QUOTE],
    - "flags": FLAG_NEGATIVE when any NEGATION or HEDGE word appears anywhere
      in the context window, plus widened / uncertain-boundary flags,
    - "label": always LABEL. Nothing is ever labeled as backing a claim.
    The page is read through the vault, so the open is logged.
    """
    raw_quote = ev.get("quote") or ""
    quote = " ".join(redact(raw_quote)[0].split())
    if not quote:
        raise ValueError("empty quote")
    try:
        link = vault.link_for(ev["file"], ev["page"])
        raw = vault.open_link(link, bot_id=bot_id)
    except Exception as exc:
        # Same error for every miss (bad link, unknown file, missing page).
        # Matched by class name so a reloaded records_vault module still
        # counts; a locked vault is still reported as locked.
        names = {c.__name__ for c in type(exc).__mro__}
        if "VaultError" not in names or "VaultLocked" in names:
            raise
        raise ValueError(NOT_FOUND) from None
    page = redact(raw)[0]
    lines = {" ".join(ln.split()) for ln in page.splitlines()}
    if len(quote) < MIN_QUOTE and quote not in lines:
        raise ValueError(f"quote too short to cite (< {MIN_QUOTE} chars)")
    units = split_sentences(page)
    flat = " ".join(units)
    pos = flat.find(quote)
    if pos == -1:
        raise ValueError(NOT_FOUND)
    starts, offset = [], 0
    for unit in units:
        starts.append(offset)
        offset += len(unit) + 1
    first = max(k for k, st in enumerate(starts) if st <= pos)
    last = max(k for k, st in enumerate(starts) if st < pos + len(quote))
    lo = max(0, first - CONTEXT_SENTENCES)
    hi = last + 1 + CONTEXT_SENTENCES
    window = units[slice(lo, hi)]
    flags = []
    if NEGATION.search(fold_for_negation(" ".join(window))):
        flags.append(FLAG_NEGATIVE)
    if " ".join(units[slice(first, last + 1)]) != quote:
        flags.append(FLAG_WIDENED)
    edges = [units[first - 1]] if first else []
    edges.append(units[last])
    beyond = _beyond(units[slice(0, lo)][::-1]) + _beyond(units[slice(hi, None)])
    if any(
        _ABBREV_LIKE.fullmatch(u.split()[-1]) for u in edges if u.split()
    ) or NEGATION.search(fold_for_negation(" ".join(beyond))):
        flags.append(FLAG_BOUNDARY)
    before = units[slice(lo, first)]
    cited = " ".join(units[slice(first, last + 1)])
    # Prove the quote is in the record before redaction (a different SSN,
    # date or letter case is refused). A real vault checks inside the vault
    # on the whole cited sentence(s), capped per session; a plain page
    # source (tests) is checked here.
    check = getattr(vault, "_verify_citation", None)
    if check is not None:
        found = check(link, raw_quote, cited, bot_id=bot_id)
    else:
        # Tagged quotes are compared only in redacted form (done above).
        found = "[REDACTED-" in quote or _ls.contains_quote(raw, raw_quote)
    if not found:
        raise ValueError(NOT_FOUND)
    after = units[slice(last + 1, hi)]
    text = " ".join([*before, "[QUOTE]" + cited + "[/QUOTE]", *after])
    return {
        "quote": cited,
        "your_quote": quote,
        "context": {"before": before, "quote": cited, "after": after, "text": text},
        "flags": flags,
        "label": LABEL,
        "note": NO_FLAG_NOTE,
        "line": _line_of(page, cited),
        "date": (m.group(0) if (m := _POINTER_DATE.search(cited)) else None),
    }


def _line_of(page: str, cited: str) -> int:
    """1-based page line where the cited sentence starts (1 if unsure).

    When to use: for the pointer that sends the user to the record line.
    """
    head = " ".join(cited.split()[slice(0, 3)])
    for n, line in enumerate(page.splitlines(), 1):
        if head and head in " ".join(line.split()):
            return n
    return 1


def _beyond(units: list[str]) -> list[str]:
    """The whole next sentence past the window.

    When to use: inside cite_quote(). Keeps taking units while the text so
    last unit is under 3 words or ends in an abbreviation-like word
    ("Ref.", "4."), so a false split cannot hide the rest of the sentence.
    At most six units.
    """
    out = []
    for unit in units[slice(0, 6)]:
        out.append(unit)
        words = unit.split()
        if len(words) >= 3 and not _SHORT_END.fullmatch(words[-1]):
            break
    return out


_SHORT_END = re.compile(r"(?:[A-Za-z]\.){2,}|[A-Za-z0-9]{1,4}\.")


# Latin look-alikes (Cyrillic and Greek) folded before the NEGATION check.
CONFUSABLES = str.maketrans(
    "\u0430\u0435\u043e\u0440\u0441\u0443\u0445\u0456\u0455\u0458\u043a"
    "\u043c\u043d\u0442\u0432\u0410\u0415\u041e\u0420\u0421\u0423\u0425"
    "\u0406\u0405\u0408\u041a\u041c\u041d\u0422\u0412"
    "\u03bf\u03b1\u03b5\u03b9\u03ba\u03bd\u03c1\u03c4\u03c5\u03c7"
    "\u039f\u0391\u0395\u0399\u039a\u039d\u03a1\u03a4\u03a5\u03a7"
    "\u0392\u0397\u039c\u0396"
    # small capitals (\u1d0f\u1d1b and friends)
    "\u1d00\u0299\u1d04\u1d05\u1d07\ua730\u0262\u029c\u026a\u1d0a\u1d0b"
    "\u029f\u1d0d\u0274\u1d0e\u1d0f\u1d18\ua7af\u0280\ua731\u1d1b\u1d1c"
    "\u1d20\u1d21\u028f\u1d22",
    "aeopcyxisjkmhtbAEOPCYXISJKMHTB"
    "oaeiknptux"
    "OAEIKNPTYX"
    "BHMZ"
    "abcdefghijk"
    "lmnnopqrstu"
    "vwyz",
)
APOSTROPHES = str.maketrans(dict.fromkeys("\u2018\u2019\u02bc\u2032\uff07`\u00b4", "'"))


def fold_for_negation(text: str) -> str:
    """NFKC, then fold Latin look-alikes and curly apostrophes.

    When to use: on every context window before NEGATION.search(), so
    "doesn\u2019t", a Cyrillic "o" in "not", or fullwidth "NOT" still match.
    """
    if "\u00ad" in text:
        # A soft hyphen is checked both as a word break and as a deletion
        # ("not\u00adrelated" and "neg\u00adative" both match).
        return "\n".join(
            fold_for_negation(text.replace("\u00ad", v)) for v in (" ", "")
        )
    text = _ls.strip_invisible(text).translate(APOSTROPHES)  # before NFKC
    text = unicodedata.normalize("NFKC", text)
    return text.translate(CONFUSABLES).translate(APOSTROPHES)


# Shared with the vault's citation check (unchanged list and rules).
ABBREVIATIONS = _ls.ABBREVIATIONS
split_sentences = _ls.split_sentences


NEGATION = re.compile(
    r"\b(?:not|never|no|unlikely|less likely than not|denied|denies|without"
    r"|cannot|can't|ruled out|negative|against|unrelated"
    # hedges and qualifiers
    r"|unable|fails to|insufficient|inconsistent|doubtful|less than 50 percent"
    # explicit disagreement (needed for the red-team "rejects"/"disagrees" cases)
    r"|rejects?|disagrees?|disputes?|refutes?|contradicts?"
    # round 10 additions
    r"|deny|none|neither|nor|absen(?:ce|t)|lacks?|lacking|speculat\w*|excluded"
    r"|improbable|contrary|unsupported|rather than|outweigh(?:s|ed)?"
    # round 11 additions
    r"|doesnt|isnt|cant|wont|less likely|refuted|negates|excludes|precludes"
    r"|doubt|questionable|non-?service[- ]connected"
    # round 12 additions
    r"|improbabl[ey]|less probable|dubious|non[- ]?service[- ]connected"
    r"|ruled[- ]out|r/o|w/o|non-?contributory|less than likely)\b|n't\b"
    # a percentage under 50 only when it is a probability, not a
    # measurement ("20 percent of the body", "FEV1 40%")
    r"|(?:probability|chance|likelihood|probable)"
    r".{0,40}?(?<![\d.])[0-4]?\d(?:\.\d+)?\s*(?:%|percent\b|per cent\b)"
    r"|(?<![\d.])[0-4]?\d(?:\.\d+)?\s*(?:%|percent\b|per cent\b)"
    r"\s*(?:likely|probable|probability|chance|likelihood)\b"
    r"|\b(?:below|under|at most)(?:\s+\w+){0,2}\s+(?:50|fifty)\b"
    # any "less than ... 50" or "50 ... or less", in digits or words
    r"|\bless than(?:\s+\w+){0,2}\s+(?:50|fifty)\b"
    r"|\b(?:50|fifty)\s*(?:%|percent|per cent)?(?:\s+\w+){0,2}\s+or less\b",
    re.IGNORECASE,
)


def _finding_tokens(value) -> list[str]:
    """Numbers and words a finding must show in a cited quote."""
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, (int, float)):
        number = float(value)
        if number.is_integer():
            return [str(int(number))]
        return [str(value)]
    raw = str(value).replace("_", " ")
    skip = {
        "with",
        "from",
        "that",
        "this",
        "under",
        "over",
        "without",
        "other",
        "than",
        "into",
        "more",
        "only",
    }
    tokens = re.findall(r"\d+", raw)
    tokens += [
        word.lower()
        for word in re.findall(r"[A-Za-z]{4,}", raw)
        if word.lower() not in skip
    ]
    return tokens


def _findings_in_quotes(findings: dict, quotes: str) -> tuple[dict, list[str]]:
    """Keep findings whose values appear in the cited quotes.

    A number must appear as its own number, so 20 does not match 2025.
    Words of a category value must each appear. Findings that do not
    appear are left out of the estimate.
    """
    kept: dict = {}
    skipped: list[str] = []
    for key, value in findings.items():
        tokens = _finding_tokens(value)
        ok = bool(tokens)
        for token in tokens:
            if token.isdigit() or re.fullmatch(r"\d+\.\d+", token):
                if re.search(rf"(?<!\d){re.escape(token)}(?!\d)", quotes) is None:
                    ok = False
            elif token not in quotes.lower():
                ok = False
        if ok:
            kept[key] = value
        else:
            skipped.append(str(key))
    return kept, skipped


def _without_pairs(ratings: list[int], pairs: list[list[int]]) -> list[int]:
    """Remove each bilateral rating from the issue estimates, once per use.

    Raises ValueError when a pair names a rating the issues did not produce,
    which is what stops the pair from being added on top of itself.
    """
    remaining = list(ratings)
    for pair in pairs:
        for rating in pair:
            try:
                remaining.remove(rating)
            except ValueError:
                raise ValueError(
                    f"bilateral rating {rating} is not one of the issue"
                    f" estimates {ratings}"
                ) from None
    return remaining


def build_report(data: dict, vault, bot_id: str) -> dict:
    """Build the cited report, the form-mapped list, and the combined estimate.

    When to use: main entry point; `vault` is an unlocked records_vault.Vault.
    """
    criteria = load_criteria()
    ecfr = _ecfr_for(data)
    problems = (
        verify_forms() + check_criteria(criteria, ecfr) + check_urls(ecfr, load_forms())
    )
    if problems:
        raise ValueError("refusing to build: " + "; ".join(problems))
    catalog = schedule_catalog.parse_schedule(ecfr)
    rows = []
    numeric = []
    for issue in data["issues"]:
        _check_date(issue.get("approx_date", ""))
        _check_decision_date(issue.get("decision_date", ""))
        links = []
        for ev in issue["evidence"]:
            cite = cite_quote(vault, ev, bot_id)
            links.append(
                {
                    "link": vault.link_for(ev["file"], ev["page"]),
                    "page": ev["page"],
                    "quote": cite["quote"],
                    "your_quote": cite["your_quote"],
                    "context": cite["context"],
                    "flags": cite["flags"],
                    "label": cite["label"],
                    "note": cite["note"],
                    "line": cite["line"],
                    "date": cite["date"],
                }
            )
        code = str(issue["dc"])
        model = criteria["dcs"].get(code) or criteria["dcs"].get(issue["dc"])
        entry = catalog.get(code)
        quote_text = " ".join(ln["quote"] for ln in links)
        shown, skipped = _findings_in_quotes(issue.get("findings") or {}, quote_text)
        if model:
            est = estimate(model, shown)
            gap = gap_analysis(code, model, shown, est["estimate"])
        elif (
            entry
            and entry["kind"] == "single"
            and schedule_catalog.quote_shows_line(entry, quote_text)
        ):
            est = {
                "estimate": entry["rating"],
                "hits": [
                    {
                        "factor": "schedule_line",
                        "level": entry["rating"],
                        "cite": entry["cite"],
                    }
                ],
                "notice": ESTIMATE_NOTICE,
            }
            gap = {
                "at_max": True,
                "text": "The fetched schedule states one rating on this line.",
            }
        else:
            est = {"estimate": INSUFFICIENT, "hits": [], "notice": ESTIMATE_NOTICE}
            gap = {
                "at_max": False,
                "next_level": None,
                "factors": [],
                "text": (
                    schedule_catalog.no_estimate_reason(entry)
                    if entry
                    else "DC not found in the fetched schedule."
                ),
            }
        level, hits = est["estimate"], est["hits"]
        section_id = (model or {}).get("section") or (entry or {}).get("section")
        section = ecfr["sections"].get(section_id, {}) if section_id else {}
        tool_flags = list(dict.fromkeys(f for ln in links for f in ln["flags"]))
        row_id = _row_id(len(rows) + 1, issue, links)
        pointers = [
            {k: ln[k] for k in ("link", "page", "line", "date")} for ln in links
        ]
        flag_pointers = [
            {"flag": f, **{k: ln[k] for k in ("link", "page", "line", "date")}}
            for ln in links
            for f in ln["flags"]
        ]
        review, user_update, nexus = _review_state(vault, row_id, links, bot_id)
        row_flags = tool_flags + ([USER_UPDATED] if user_update else [])
        if user_update:
            flag_pointers.append({"flag": USER_UPDATED, **pointers[0]})
        if isinstance(level, int):
            numeric.append(level)
        rows.append(
            {
                "condition": redact(issue["condition"])[0],
                "basis": redact(issue["basis"])[0],
                "in_service_event": redact(issue.get("in_service_event", ""))[0],
                "approx_date": issue.get("approx_date", ""),
                "dc": redact(issue["dc"])[0],
                "links": links,
                "label": LABEL,
                "flags": row_flags,
                "note": NO_FLAG_NOTE,
                "row_id": row_id,
                "pointers": pointers,
                "flag_pointers": flag_pointers,
                "review": review,
                "final": review["final"],
                "tool_reading": {
                    "quotes": [ln["quote"] for ln in links],
                    "flags": tool_flags,
                },
                "user_update": user_update,
                "nexus": nexus,
                "estimate": level,
                "findings_not_in_quote": skipped,
                "rating_wording": {
                    "section": section_id,
                    "dc": redact(code)[0],
                    "dc_cite": (
                        model["dc_cite"] if model else (entry or {}).get("cite")
                    ),
                    "quotes": [h["cite"] for h in hits],
                    "schedule_text": (entry or {}).get("verbatim"),
                    "formula_text": (entry or {}).get("formula"),
                    "schedule_kind": (entry or {}).get("kind"),
                    "ecfr_url": section.get("url"),
                    "api_url": section.get("api_url"),
                    "as_of": ecfr["as_of"],
                },
                "gap": gap,
                "notice": est["notice"],
            }
        )
    register = getattr(vault, "_register_report", None)
    if register is not None:
        register([r["row_id"] for r in rows])
    pairs = _as_pairs(data.get("bilateral_pairs") or None)
    remaining = _without_pairs(numeric, pairs)
    combined = combine(remaining, pairs or None)
    combined.update(
        {
            "ratings": combined["order"],
            "formula": "combined = 1 - (1 - r1)(1 - r2)...(1 - rn), highest first; "
            "each step read from the §4.25 table as a whole number; final "
            "converted to the nearest 10 (5 adjusted upward)",
            "cite": "38 CFR §4.25 (Table I); §4.26 for bilateral factor",
            "ecfr_url": ecfr["sections"]["4.25"]["url"],
            "api_url": ecfr["sections"]["4.25"]["api_url"],
            "as_of": ecfr["as_of"],
            "notice": ESTIMATE_NOTICE,
        }
    )
    form_name = load_forms()["tracks"].get(data.get("track"))
    return {
        "cited_report": rows,
        "form": _form_rows(
            form_name,
            data["issues"],
            [
                {"label": r["label"], "flags": r["flags"], "nexus": r["nexus"]}
                for r in rows
            ],
        ),
        "review": {
            "prompt": REVIEW_PROMPT,
            "choices": ["Yes", "No"],
            "on_no": NO_PROMPT,
            "rows": [
                {"row_id": r["row_id"], "pointers": r["pointers"], "final": r["final"]}
                for r in rows
            ],
            "file_feedback": (
                vault.get_file_feedback(bot_id=bot_id)
                if hasattr(vault, "get_file_feedback")
                else None
            ),
        },
        "combined": combined,
    }


def _row_id(n: int, issue: dict, links: list[dict]) -> str:
    """Row id = position + hash of condition, DC, cited quotes and pointers.

    When to use: inside build_report(). When the evidence changes (another
    quote, page or line), the id changes, so an earlier Yes or No no longer
    applies and the row goes back to unreviewed.
    """
    parts = [issue["condition"], issue["dc"]]
    for ln in links:
        parts += [ln["quote"], ln["link"], str(ln["page"]), str(ln["line"])]
    digest = hashlib.sha256("\x1f".join(parts).encode()).hexdigest()
    return f"row-{n}-{digest[slice(0, 16)]}"


def _review_state(vault, row_id: str, links: list[dict], bot_id: str):
    """Return (review, user_update, nexus) for a row from the vault.

    When to use: inside build_report(). Every row starts unreviewed. A row
    is final after Yes, or after No with the user's typed text saved. The
    nexus wording comes only from a Yes (the cited quotes) or that text.
    """
    get = getattr(vault, "get_review", None)
    saved = get(row_id, bot_id=bot_id) if get else None
    if saved is None:
        return {"status": "unreviewed", "final": False}, None, ""
    if saved["answer"] == "yes":
        nexus = "Confirmed by you (Yes): " + " ".join(ln["quote"] for ln in links)
        return {"status": "final", "final": True, "answer": "yes"}, None, nexus
    if not saved["text"]:
        review = {"status": "needs your text", "final": False, "answer": "no"}
        return review, None, ""
    update = {"text": saved["text"], "flag": saved["flag"], "ts": saved["ts"]}
    review = {"status": "final", "final": True, "answer": "no"}
    return review, update, f"{USER_UPDATED}: {saved['text']}"


def _gui_available() -> bool:
    """True when tkinter imports and (on Linux) a display is set.

    When to use: to pick the review window or the text walk-through.
    """
    try:
        import tkinter  # noqa: F401
    except ImportError:
        return False
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def _sibling(name: str):
    """Load scripts/<name>.py once (shared through sys.modules)."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).resolve().parent / f"{name}.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _criteria_main(args) -> int:
    """Unlock, then open the criteria review window."""
    ui = _sibling("vault_ui")
    vault = ui.unlock(args.db, args.bot_id)
    if vault is None:
        print("consent declined; vault stays locked", file=sys.stderr)
        return 3
    try:
        return _sibling("criteria_ui").run(vault, args.bot_id)
    finally:
        vault.close()


def _review_main(args) -> int:
    """Build the report from the vault and start the review.

    When to use: from main() with --review. Uses the tkinter Unlock and
    Review windows when available (unless --cli), else the terminal unlock
    and the text walk-through. Returns 0 when the user confirmed all rows,
    1 if they stopped first, 3 if the vault stayed locked. The report JSON
    is not printed in review mode.
    """
    data = _json(args.input)
    if not args.cli and _gui_available():
        return _sibling("vault_ui").unlock_and_review(args.db, data, args.bot_id)
    vault = records_vault._cli_unlock(args.db)
    if vault is None:
        print("consent declined; vault stays locked", file=sys.stderr)
        return 3
    try:
        report = build_report(data, vault, args.bot_id)
        try:
            return _sibling("review_session").run_cli(
                report, vault, args.bot_id, input_fn=lambda p="": input(p)
            )
        except (EOFError, KeyboardInterrupt):
            print("\nreview stopped; nothing was saved", file=sys.stderr)
            return 1
    finally:
        vault.close()


def quotes_in_packet(data: dict, packet: dict) -> None:
    """Raise ValueError unless every evidence quote is a sterilized sentence.

    When to use: before saving a proposal. The bot may only quote sentences
    the program already redacted and stored.
    """
    allowed = {" ".join(item["sentence"].split()) for item in packet["sentences"]}
    for issue in data.get("issues") or []:
        for ev in issue.get("evidence") or []:
            quote = " ".join(redact(ev.get("quote") or "")[0].split())
            if quote not in allowed:
                raise ValueError("quote is not in the sterilized packet")


def _stdout_report(report: dict) -> dict:
    """Copy a report for stdout without the sentences around each quote.

    The local review window still receives the full context. The bot only
    sees the quote, which had to be a sentence in the named packet.
    """
    out = json.loads(json.dumps(report))
    for row in out.get("cited_report") or []:
        for link in row.get("links") or []:
            context = link.get("context")
            if isinstance(context, dict):
                link["context"] = {"quote": context.get("quote")}
    return out


def save_proposal(data: dict, vault, bot_id: str, sterile_id: int) -> dict:
    """Build the estimate from one sterilized packet and store it.

    When to use: after sterilize(). Pass that packet's id. Refuses a quote
    the packet does not contain. The report is written into the vault and
    returned.
    """
    packet = vault.get_sterile(int(sterile_id), bot_id)
    if not packet:
        raise ValueError("sterilize the records before building a proposal")
    quotes_in_packet(data, packet)
    report = build_report(data, vault, bot_id)
    report["sterile_id"] = packet["id"]
    report["proposal_id"] = vault.save_proposal(report, packet["id"], bot_id)
    return report


def main(argv: list[str] | None = None) -> int:
    """CLI: consent, unlock, then print the report JSON.

    When to use: `python3 scripts/proposed_issues.py DB INPUT.json --bot-id ID`
    [--review [--cli]] to also walk the user through the review.
    """
    parser = argparse.ArgumentParser(description="Proposed issues + estimates.")
    parser.add_argument("db", type=Path)
    parser.add_argument("input", nargs="?", type=Path)
    parser.add_argument("--bot-id", required=True)
    parser.add_argument(
        "--sterilize",
        action="store_true",
        help="redact matching sentences, store them, and print that packet",
    )
    parser.add_argument(
        "-t",
        "--term",
        action="append",
        default=[],
        help="with --sterilize, a term to find (repeat for more)",
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="store the proposal in the vault; quotes must be sterilized sentences",
    )
    parser.add_argument(
        "--sterile-id",
        type=int,
        help="packet id from --sterilize; required when a report is printed",
    )
    parser.add_argument(
        "--criteria",
        action="store_true",
        help="open the confidence review with a page pane and highlight",
    )
    parser.add_argument(
        "--review",
        action="store_true",
        help="after building the report, walk the user through the review",
    )
    parser.add_argument(
        "--cli",
        action="store_true",
        help="with --review: use the text walk-through even if a window can open",
    )
    args = parser.parse_args(argv)
    if args.criteria and (args.sterilize or args.save or args.review or args.input):
        parser.error("--criteria does not take an input file or another mode")
    if args.sterilize and (args.save or args.review or args.input):
        parser.error("--sterilize does not take an input file or --save/--review")
    if args.sterilize and not args.term:
        parser.error("--sterilize needs at least one -t term")
    if not args.sterilize and not args.criteria and args.input is None:
        parser.error("an input JSON file is required")
    prints_report = not args.sterilize and not args.criteria and not args.review
    if prints_report and args.sterile_id is None:
        parser.error("a printed report requires --sterile-id")
    problems = verify_forms()
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 6
    if args.criteria:
        return _criteria_main(args)
    if args.review:
        return _review_main(args)
    vault = records_vault._cli_unlock(args.db)
    if vault is None:
        print("consent declined; vault stays locked", file=sys.stderr)
        return 3
    try:
        if args.sterilize:
            packet = vault.sterilize(args.term, args.bot_id)
            print(json.dumps(packet, indent=2))
            return 0
        data = _json(args.input)
        if args.save:
            report = save_proposal(data, vault, args.bot_id, args.sterile_id)
        else:
            packet = vault.get_sterile(args.sterile_id, args.bot_id)
            if not packet:
                raise ValueError("sterilize the records before building a proposal")
            quotes_in_packet(data, packet)
            report = build_report(data, vault, args.bot_id)
    except (ValueError, records_vault.VaultError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        vault.close()
    print(_ls.redact_names(json.dumps(_stdout_report(report), indent=2)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
