#!/usr/bin/env python3
"""Manage the per-finding audit store under docs/audit/findings/.

Ships inside the nitpicker skill: stdlib-only, Python 3.11+, no uv required.

Layout:
    docs/audit/findings/<auditor>/open/<id>.md   one open finding per file
    docs/audit/findings/resolved.jsonl           append-only ledger of resolved
                                                 findings (one JSON object/line)
    docs/audit/findings/INDEX.md                 generated; never hand-edited
    docs/audit/findings/.gitattributes           generated; marks the store
                                                 linguist-generated so audit runs
                                                 do not flood PR diffs

Open findings are files (few at a time, git-diffable, reviewable). Resolving a
finding appends a record to resolved.jsonl and deletes the open file, so the
tree never accumulates hundreds of resolved files. IDs are content-hashed
(`<auditor>-<8 hex>` of auditor+area+title) so parallel worktrees never race on
a counter; legacy `N-42`-style IDs from migrated v1 files stay valid.

Subcommands:
    new              create an open finding
    resolve          mark a finding fixed/invalid (moves it to the ledger)
    list             list findings (open files + resolved ledger)
    show             print one finding (open file or resolved ledger)
    export           render the store as SARIF, JSON or JUnit XML
    recheck          re-fingerprint every open finding's recorded location
    validate         structural validation (exit 1 on errors)
    index            regenerate INDEX.md
    baseline         snapshot open findings as the accepted release-gate baseline
    migrate          convert a v1 *-findings.md document into the store
    migrate-resolved (legacy 1.x store layout only) convert legacy
                     <auditor>/resolved/*.md files into the ledger

Exit codes: 0 = success, 1 = runtime or I/O error, 2 = usage error.
`validate` and `release-gate`-style checks use 1 to report findings, so a
non-zero 1 means "the operation ran and the answer is no", while 2 means "the
invocation was wrong" — retry with corrected arguments only on 2.
"""

import argparse
import contextlib
import datetime
import hashlib
import json
import os
import re
import secrets
import stat

# One fixed git invocation, list argv, no shell.
import subprocess  # nosec B404
import sys
import time
from collections.abc import Sequence
from itertools import pairwise
from pathlib import Path
from typing import IO, Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parent))
import md_fences

DEFAULT_ROOT = Path("docs/audit/findings")
LEDGER_NAME = "resolved.jsonl"
BASELINE_NAME = "baseline.json"
SEVERITIES = ("critical", "high", "medium", "low", "advisory")
CATEGORIES = (
    "correctness",
    "security",
    "reliability",
    "maintainability",
    "performance",
    "tests",
    "docs",
    "conventions",
)
STATUSES = ("open", "fixed", "invalid")
OPEN_SECTIONS = ("Problem", "Evidence", "Impact", "Fix")
# How far a finding's claim was checked against source. `verified` needs an
# anchor the tool fingerprinted: a `location_sha`, or a ref stored with `@sha`.
# A finding filed before this key existed carries neither, and stays valid.
VERIFICATION = ("verified", "unverified")

# `\Z`, not `$`: `$` also matches before a final newline, so `re.match` took
# `security\n` as an auditor key and `x-deadbeef\n` as an id — both become path
# components, and a newline-bearing store directory lists apart from its twin
# (audit-4a51ffd0). Anchoring the pattern fixes every `.match` caller at once.
_LEGACY_ID = re.compile(r"^[A-Z]+-\d+\Z")
_HASH_ID = re.compile(r"^[a-z0-9][a-z0-9-]*-[0-9a-f]{8}\Z")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
_AUDITOR = re.compile(r"^[a-z0-9][a-z0-9-]*\Z")

# Frontmatter keys with a dedicated column; anything else is preserved under
# the ledger record's "extra" object (e.g. cve:).
_KNOWN_FM = ("id", "auditor", "severity", "category", "area", "status", "found", "resolved")
# What filing decides, each time anew. Any other key of an open finding was added by hand.
_FILED_FM = (*_KNOWN_FM, "location", "location_sha", "verification", "refs")

# Redaction at the write choke point. _conventions.md binds every command to
# redact credentials and personal data from finding evidence, but a convention
# in a markdown file only binds a model that read it — the MCP tools, a manual
# `findings.py new`, and any subagent that skipped _conventions.md all reach
# this same writer. Resolution appends to an append-only ledger, so a secret
# written here is permanent, and the store's linguist-generated mark collapses
# these files in PR diffs, removing the review that would catch it.
#
# One vendor per line, and every vendor this repo tells a user to configure must
# be here: `cr.md` and both PR fetchers document GITHUB_TOKEN, GITLAB_TOKEN,
# BITBUCKET_TOKEN and BITBUCKET_APP_PASSWORD, so those shapes are not optional.
# `tests/test_findings.py::TestRedactVendorCoverage` is the register — add the
# vendor there and here together, or the gap is silent.
_SECRET_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{22,}"  # GitHub fine-grained PAT (now the default)
    r"|glpat-[A-Za-z0-9_-]{20,}"  # GitLab personal access token
    r"|glrt-[A-Za-z0-9_-]{20,}"  # GitLab runner token (modern)
    # GitLab's other token families — deploy, OAuth application secret, CI build,
    # pipeline trigger, SCIM, feed, incoming mail, agent (security-20a7426d).
    r"|gl(?:dt|oas|cbt|ptt|soat|ft|imt|agent)-[A-Za-z0-9_-]{20,}"
    r"|GR1348941[A-Za-z0-9_-]{20,}"  # GitLab runner token (legacy prefix)
    r"|ATBB[A-Za-z0-9]{24,}"  # Bitbucket app password (BITBUCKET_APP_PASSWORD)
    # Atlassian API and scoped tokens — what BITBUCKET_TOKEN actually holds.
    # ATBB above covers only app passwords, so the variable the docs tell users
    # to set was the one shape still passing through.
    r"|AT(?:ATT|CTT)[A-Za-z0-9_=.-]{20,}"
    # `_` belongs in the class: Anthropic and OpenAI project keys carry one, and a
    # class without it masked only up to the first (security-20a7426d).
    r"|sk-[A-Za-z0-9_-]{20,}"
    # Stripe secret and restricted keys, STS temporary key ids, and Hugging Face
    # tokens — shapes `security` quotes from gitleaks and trivy hits, which all
    # passed through unchanged (security-61c840da).
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|hf_[A-Za-z0-9]{30,}"
    r"|AIza[A-Za-z0-9_-]{35}"  # Google API key
    r"|npm_[A-Za-z0-9]{36}"  # npm automation token
    r"|xox[baprs]-[A-Za-z0-9-]{10,}"
    # The header segment is bounded: its class takes `-`, so unbounded it ran to
    # the end of a dotless `eyJ…-eyJ…-` run from every `eyJ` in it, quadratic in
    # the body. A real header is a short JSON object; 4096 leaves room for x5c.
    r"|eyJ[A-Za-z0-9_-]{10,4096}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    # Vendors gitleaks' default rules report and `security` then quotes as
    # evidence; each came back from redact() whole (security-1df0778e). Every
    # alternative opens on a fixed literal and has one bounded class, so the
    # scan stays linear. A webhook is masked from the host on, since the path
    # after it is the credential; the scheme before it is not secret.
    r"|xapp-\d-[A-Za-z0-9-]{10,}"  # Slack app-level token
    r"|hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9+/_-]{20,}"
    r"|SG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"  # SendGrid
    r"|pypi-AgE[A-Za-z0-9_-]{20,}"  # PyPI upload token (macaroon)
    r"|shp(?:at|ca|pa|ss)_[a-fA-F0-9]{32}"  # Shopify
    r"|do[por]_v1_[a-f0-9]{64}"  # DigitalOcean PAT, OAuth and refresh tokens
    r"|dapi[a-f0-9]{32}(?:-\d)?"  # Databricks
    r"|lin_api_[A-Za-z0-9]{40}"  # Linear
    # Azure connection strings: the storage account key and the Service Bus /
    # Event Hubs shared access key are the same base64 field under two names.
    r"|(?:Account|SharedAccess)Key=[A-Za-z0-9+/]{20,}={0,2})"
)

# PEM blocks need their own pattern: `_SECRET_RE` opens with `\b`, which cannot
# match before a leading `-`, so a private key can never match inside it. The
# whole block is consumed rather than just the header — masking `-----BEGIN ...`
# alone would leave the key body in the record and read as redacted.
#
# `(?: BLOCK)?` admits armoured PGP keys (`PRIVATE KEY BLOCK-----`), which the
# bare `PRIVATE KEY-----` never matched (security-61c840da). The closed form's
# body refuses to cross another `-----BEGIN`: `[\s\S]*?` alone scanned to the end
# of the text for every header lacking an END, so repeated headers made
# `redact()` quadratic — seconds per call on hostile evidence (security-6bfd9bed).
# The regex-dos rule flags the tempered body's nested quantifier by shape; the
# lookahead is what bounds each lazy scan to the next header, and
# test_repeated_unclosed_headers_redact_in_linear_time pins it.
# A line break inside key text: LF, CRLF, or the two characters `\n` a JSON
# string escapes it to. The three alternatives share no first character.
_PEM_SEP = r"(?:\r?\n|\\n)"
# nosemgrep: python.lang.security.audit.regex-dos.regex_dos
_PEM_RE = re.compile(
    r"-----BEGIN[A-Z ]*PRIVATE KEY(?: BLOCK)?-----(?:(?!-----BEGIN)[\s\S])*?"
    r"-----END[A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
    # Truncated evidence: no END marker. The body is consumed too — matching the
    # header alone replaces it with "[REDACTED ...]" and leaves the key material
    # on the next line, which reads as redacted and is not.
    #
    # Whole base64 LINES, with no minimum length. A length floor looks safer and
    # is not: a real PEM's final line is a short remainder (`CC==`), so a floor
    # of 16 left it behind — and a body wrapped narrowly would survive entirely.
    # Requiring the whole line to be base64 is what keeps ordinary prose out,
    # and it stops at the first line that is not. The `(?=\n|$)` is load-bearing:
    # without it the run matches a PREFIX of the next line, so evidence reading
    # "found at src/app.py:42" lost its first word to the redaction.
    #
    # An armoured PGP body opens with `Key: value` header lines and a blank line
    # before the base64, so a clipped PGP key has both consumed first — without
    # them the blank line ends the run and the whole key body survives.
    #
    # The line separator is `_PEM_SEP`, not `\n`: CRLF evidence failed the
    # lookahead on the first body line (audit-48d24c30), and a key inside a JSON
    # string — every GCP service-account file — is split by a literal backslash-n
    # (security-6d599c06). Both left the whole body under the marker. A `"` also
    # ends a body line, since that is where the JSON string closes.
    r"|-----BEGIN[A-Z ]*PRIVATE KEY(?: BLOCK)?-----"
    rf"(?:{_PEM_SEP}[A-Za-z-]+: (?:(?!\\n)[^\r\n])*)*(?:{_PEM_SEP}(?={_PEM_SEP}))?"
    rf"(?:{_PEM_SEP}[A-Za-z0-9+/=]+(?={_PEM_SEP}|$|\"))*"
)

# A bare AWS secret access key is 40 base64 characters with no prefix. Matching
# it by shape alone would redact ordinary hashes, base64 blobs and diff noise in
# evidence, so it is deliberately absent rather than accepted at that
# false-positive rate. Cite the file:line for those instead.

# audit-348cfdf9: the last domain label must be alphabetic, and an `@` followed by
# a version (`checkout@v4.1.1`, `lodash@4.17.21`) is a pin, not an address — the
# old pattern rewrote exactly the subjects `ci` and `deps` findings name. Ceiling:
# an address on an all-numeric or `v<digit>`-leading domain goes unredacted.
#
# security-6bfd9bed: the opener was `\b`, which restarts at every word boundary
# inside a long `[\w.+-]` run — `a.a.a.…` with no `@` rescanned the rest of the
# run from each one, 1.4 s for 16 KB. `_mask_emails` takes each run whole, so it
# is read once; a leading `.`, `+` or `-` glued to an address is replaced with it.
#
# An address is a run, one `@`, and a domain at the start of the next run. One
# pattern for all three nests a quantifier in a repeated group
# (`[\w-]+(?:\.[\w-]+)*`), which opengrep's regex-dos rule flags, or retries the
# local part from every position, which CodeQL's polynomial-redos rule flags.
_RUN_RE = re.compile(r"[\w.+-]+")
_DOMAIN_RE = re.compile(r"^(?![vV]?\d)[\w-][\w.-]*\.[A-Za-z]{2,}\b")


def _mask(token: str) -> str:
    # Cite the file:line in the finding; the location stays retrievable from the
    # source, so the record never needs to carry the value itself.
    return f"{token[:4]}***{token[-4:]}" if len(token) > 8 else "[REDACTED]"


def _mask_emails(text: str) -> str:
    kept: list[str] = []
    end = 0
    for local, after in pairwise(_RUN_RE.finditer(text)):
        # A run before `end` is the domain of the address just masked.
        if local.start() < end or text[local.end() : after.start()] != "@":
            continue
        # No label is empty, so the domain ends at the first `..`.
        domain = _DOMAIN_RE.match(after[0].partition("..")[0])
        if domain:
            kept += text[end : local.start()], "<email>"
            end = after.start() + domain.end()
    return "".join(kept) + text[end:]


def redact(text: str) -> str:
    """Strip credentials and email addresses from text bound for the store."""
    text = _PEM_RE.sub("[REDACTED PRIVATE KEY]", text)
    text = _SECRET_RE.sub(lambda m: _mask(m.group()), text)
    return _mask_emails(text)


# In-store .gitattributes: written by findings.py in its own domain so it never
# edits the repo-root .gitattributes. Patterns are relative to this dir.
_STORE_GITATTRIBUTES = ".gitattributes"
_GITATTR_MARK = "linguist-generated"
_STORE_GITATTRIBUTES_BODY = (
    "# Managed by findings.py (the nitpicker findings store). Patterns here are\n"
    "# relative to this directory, so this marks the whole findings store as a\n"
    '# generated artifact: GitHub collapses these files in PR diffs ("load diff" on\n'
    "# demand) so audit runs don't flood review. Kept inside the store so the skill\n"
    "# never edits the repo-root .gitattributes. Delete this file only if the store\n"
    "# is gitignored. `findings.py validate` warns if neither this mark nor a\n"
    "# gitignore of the folder is present.\n"
    "** linguist-generated=true\n"
)

# v1 (single-document) format patterns, inherited from check-audit-consistency.py
# Any bracketed id: one outside both id patterns (`N1`, `SEC_001`) is replaced by
# a content id in _build_v1, not dropped here for failing to match.
_V1_FINDING = re.compile(r"^####\s+\[([^\]]*)\]\s*(.*)$")
_V1_PASS = re.compile(r"^###\s+Pass\s+(\d+)\s+—\s+(\d{4}-\d{2}-\d{2})\s*$")
# The 1.x specialist skills specified plain `Field:` lines, but the 1.x nitpicker
# skill never specified its own document, and agents wrote bullets and bold labels
# (`- Category: x`, `- **Category:** x`). Group 1 is the list marker, if any.
_V1_LABEL = r"^(?:([-*+])\s+)?(?:\*\*)?({})(?::\*\*|\*\*:|:)\s*"
_V1_FIELD = re.compile(
    _V1_LABEL.format("Category|Area|Problem|Evidence|Impact|Fix|Fixed|Notes") + r"(.*)$"
)
_V1_GENERATED = re.compile(_V1_LABEL.format("Generated") + r"(\d{4}-\d{2}-\d{2})")


def _v1_group_heading(line: str, section: str) -> bool:
    """A `###` that opens a v1 group: a severity under Open, a pass elsewhere.

    Both come from a closed vocabulary, so one ends the finding before it in any
    field form. Every other `###` inside a plain-form finding stays field content.
    """
    if section == "open":
        return line[4:].strip().lower() in SEVERITIES
    return bool(_V1_PASS.match(line))


# old skill name -> command/auditor key (2.0 vocabulary)
V1_AUDITOR_MAP = {
    "nitpicker": "audit",
    "arch": "arch",
    "arch-auditor": "arch",
    "arch-detector": "arch",
    "doc": "docs",
    "doc-auditor": "docs",
    "security": "security",
    "security-auditor": "security",
    "claude-rules-auditor": "agent-rules",
    "rules": "agent-rules",
    "adversarial-reviewer": "review",
    "pr-reviewer": "pr",
    "cr-implementer": "cr",
    "test-auditor": "tests",
    "perf-auditor": "perf",
    "dep-auditor": "deps",
    "silent-failure-hunter": "errors",
    "ci-auditor": "ci",
    "commit-auditor": "commits",
    "migration-auditor": "migrations",
    "observability-auditor": "observability",
    "api-contract-auditor": "contract",
    "a11y-auditor": "a11y",
    "data-privacy-auditor": "privacy",
    "config-auditor": "config",
    "resource-leak-auditor": "leaks",
    "i18n-auditor": "i18n",
    "concurrency-auditor": "concurrency",
    "loophole-hunter": "agent-loopholes",
    "loopholes": "agent-loopholes",
    "hooks-enforcer": "agent-hooks",
    "hooks": "agent-hooks",
    "complexity-hunter": "complexity",
}


class FindingError(Exception):
    """A finding operation failed (unknown id, malformed file, ...)."""


# What reading a text as JSON can raise. A JSONDecodeError is one ValueError of it, and a
# number of more than 4300 digits is another; a RecursionError is text nested too deep.
NOT_JSON = (ValueError, RecursionError)


def parsed_line(line: str) -> Any:
    """What one line of a JSONL file holds; an error in `NOT_JSON` when that is no JSON.

    Nor is half of a surrogate pair, though JSON can spell one: no UTF-8 text holds it, so
    what was read could be neither printed nor stored again.
    """
    value = json.loads(line)
    json.dumps(value, ensure_ascii=False).encode("utf-8")
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse simple YAML frontmatter. Returns (dict, body); ({}, text) if absent.

    The single implementation: scripts/common.py re-exports this one, so the
    shipped tool and the internal validators cannot drift apart. The dependency
    points internal -> shipped, the only safe direction (shipped tools ship
    without scripts/).
    """
    text = text.replace("\r\n", "\n")
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end == -1:
        return {}, text
    fm: dict[str, str] = {}
    for line in text[4:end].splitlines():
        # Indented lines are nested values, not top-level keys. Without this,
        # an accidentally-indented `name:` parses as a real key here while
        # check-rules-anatomy's parser drops it — the two validators then
        # disagree about whether the same file has a name.
        if ": " in line and not line.startswith((" ", "\t")):
            k, _, v = line.partition(": ")
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            fm[k.strip()] = v
    return fm, text[end + 5 :]


def _today() -> str:
    # UTC, not local: the same resolve run on a developer's machine and on a CI
    # runner must record the same date, or the ledger is quietly non-monotonic.
    return datetime.datetime.now(datetime.UTC).date().isoformat()


def _check_auditor(auditor: str) -> None:
    """Reject auditor keys that are not plain kebab-case (they become path parts)."""
    if not _AUDITOR.match(auditor):
        raise FindingError(f"invalid auditor {auditor!r}: want lowercase kebab-case")


def _check_not_blank(**fields: str) -> None:
    """Refuse a title or area that is empty once stripped.

    audit-d9cb8593: `new_finding` hashed and wrote a blank pair, and `validate`
    then failed the store — one call left the pre-commit and CI gate red, with
    the blank pair's content-hashed id taken. Checked after redaction and strip,
    on the text that would actually be written.
    """
    for name, value in fields.items():
        if not value.strip():
            raise FindingError(f"{name} must not be blank")


def _is_date(value: str) -> bool:
    """Whether `value` is a real `YYYY-MM-DD` calendar date.

    audit-e351bd48: the shape regex alone accepted `2026-13-45`, which then sat
    in the append-only ledger with `validate` calling the store consistent.
    `fromisoformat` rejects the impossible month or day; the regex stays because
    `fromisoformat` also accepts shapes the store does not write (`20260101`).
    """
    if not _DATE.match(value):
        return False
    try:
        datetime.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _check_date(date: str) -> None:
    """Refuse a `--date` that is not `YYYY-MM-DD`; shared by the API and the CLI."""
    if not _is_date(date):
        raise FindingError(f"invalid --date {date!r}: want YYYY-MM-DD")


def _check_id(fid: str) -> None:
    if not (_LEGACY_ID.match(fid) or _HASH_ID.match(fid)):
        raise FindingError(f"malformed finding id {fid!r}")


def finding_id(auditor: str, area: str, title: str) -> str:
    # 32 bits per auditor namespace puts the birthday-collision ceiling around
    # 77k findings for one auditor — far past any real audit volume, and a
    # collision is rejected by `new_finding` rather than overwriting. Widening
    # the slice would rewrite every existing id, so the width is fixed.
    digest = hashlib.sha256(f"{auditor}\0{area}\0{title}".encode()).hexdigest()
    return f"{auditor}-{digest[:8]}"


def v1_auditor(filename: str) -> str:
    stem = filename.removesuffix(".md").removesuffix("-findings")
    return V1_AUDITOR_MAP.get(stem, stem)


def _normalize_body(body: str) -> str:
    """Make a body markdownlint-clean outside code fences: blank lines around
    headings, blank-line runs collapsed. Fenced content is preserved verbatim,
    and a fence only closes on the marker that opened it (``` vs ~~~), honoring
    the full delimiter length.

    A heading is one to six `#` followed by a space or the end of the line, as
    CommonMark defines it (audit-53e314fa): `#123` is paragraph text, and treating
    it as a heading split a body citing an issue number into broken paragraphs.
    """
    out: list[str] = []
    fence = ""  # opening marker while inside a fence, else ""
    for line in body.strip().splitlines():
        stripped = line.rstrip()
        if fence:
            out.append(line)
            if md_fences.closes(stripped, fence):
                fence = ""
            continue
        marker = md_fences.opener(stripped)
        if marker:
            fence = marker
            out.append(line)
        elif not stripped:
            if out and out[-1].strip():
                out.append("")
        elif re.match(r"#{1,6}(?:\s|$)", stripped):
            if out and out[-1].strip():
                out.append("")
            out.append(stripped)
            out.append("")
        else:
            out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return "\n".join(out)


def _strip_fenced(body: str) -> str:
    """Return the body with fenced code regions removed, so structural checks
    (e.g. required-section headings) never match a heading inside a ``` block.
    A fence closes only on the marker that opened it (``` vs ~~~)."""
    out: list[str] = []
    fence = ""
    for line in body.splitlines():
        stripped = line.rstrip()
        if fence:
            if md_fences.closes(stripped, fence):
                fence = ""
            continue
        marker = md_fences.opener(stripped)
        if marker:
            fence = marker
            continue
        out.append(line)
    return "\n".join(out)


def _drop_trailing_resolution(body: str) -> str:
    """Remove a trailing '## Resolution' section so a --force re-resolve replaces
    it instead of appending a duplicate. resolve_finding always appends the
    resolution as the last section, so truncating from the last '## Resolution'
    heading is exact.

    Only a heading outside every code fence counts (audit-85ca46a6). A finding
    that quotes markdown holding that line lost everything after the quote on
    resolve — its Impact and Fix, into an append-only ledger with the open file
    already deleted. Ceiling: a real, unfenced `## Resolution` section written by
    hand is still treated as the tool's own and replaced.
    """
    lines = body.splitlines()
    cut = None
    fence = ""
    for i, line in enumerate(lines):
        stripped = line.rstrip()
        if fence:
            if md_fences.closes(stripped, fence):
                fence = ""
            continue
        marker = md_fences.opener(stripped)
        if marker:
            fence = marker
        elif stripped == "## Resolution":
            cut = i
    return body if cut is None else "\n".join(lines[:cut]).rstrip()


def _render_table(headers: list[str], rows: list[list[str]]) -> list[str]:
    """Render a markdown table padded to per-column content width (the same
    shape prettier produces, so auto-formatters leave it untouched)."""
    widths = [
        max(3, len(h), *(len(r[i]) for r in rows)) if rows else max(3, len(h))
        for i, h in enumerate(headers)
    ]

    def fmt(cells: list[str]) -> str:
        return "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)) + " |"

    sep = "| " + " | ".join("-" * w for w in widths) + " |"
    return [fmt(headers), sep, *(fmt(r) for r in rows)]


def _multiline(value: str) -> bool:
    """Whether `value` spans more than one line by `str.splitlines`' definition.

    audit-fc9b0529: `parse_frontmatter` splits on `\\r`, form feed, `\\x85`, U+2028
    and the other `splitlines` boundaries, not only `\\n`, so a guard checking for
    `\\n` alone let `area="x\\u2028severity: critical"` inject a key on read-back.
    The sentinel catches a trailing separator, which `splitlines` otherwise drops.
    """
    return len(f"{value}x".splitlines()) > 1


def _fm_line(key: str, value: str) -> str:
    """`key: value` such that `parse_frontmatter`, which strips the value and one pair of
    quotes around it, gives back `value`.

    A key added by hand gets a pair of its own where it needs one. One that filing decides is
    refused in quotes instead: the stored `area` would differ from the one that produced the
    content-hashed id, and an identical re-file would be rejected as a phantom collision.
    """
    quoted = len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"')
    if key not in _FILED_FM:
        as_is = value and value == value.strip() and not quoted
        return f"{key}: {value}" if as_is else f"{key}: '{value}'"
    if quoted:
        raise FindingError(
            f"frontmatter field {key!r} must not be wrapped in quotes "
            "(the parser strips them, so the value would not round-trip)"
        )
    return f"{key}: {value}"


def render_finding(fm: dict[str, str], title: str, body: str) -> str:
    """Serialise a finding to the on-disk form, refusing anything that will not
    round-trip.

    `finding_id` hashes the auditor, area and title, so for those two fields a
    value that parses back differently than it was written breaks identity
    rather than formatting: re-filing the same finding would hash to something
    else and be rejected as a phantom collision. The rejections raise instead of
    normalising for that reason — quietly rewriting a value would change the id
    it produced. The remaining fields are guarded to keep the frontmatter block
    parseable, which is a smaller claim than identity.
    """
    if _multiline(title):
        raise FindingError("title must be single-line")
    lines = ["---"]
    # Known keys in canonical order, then any extra keys (e.g. cve:) preserved.
    for key in (*_KNOWN_FM, *(k for k in fm if k not in _KNOWN_FM)):
        value = fm.get(key, "")
        if _multiline(value):
            # Any line break would inject extra frontmatter lines (last-write-wins on parse).
            raise FindingError(f"frontmatter field {key!r} must be single-line")
        if value or key not in _FILED_FM:
            lines.append(_fm_line(key, value))
    lines.append("---")
    lines.append("")
    lines.append(f"# {title}")
    lines.append("")
    lines.append(_normalize_body(body))
    return "\n".join(lines) + "\n"


def parse_finding(text: str) -> tuple[dict[str, str], str, str]:
    """Return (frontmatter, title, body-after-title)."""
    fm, body = parse_frontmatter(text)
    title = ""
    rest: list[str] = []
    for line in body.splitlines():
        if not title and line.startswith("# "):
            title = line[2:].strip()
            continue
        rest.append(line)
    return fm, title, "\n".join(rest).strip() + "\n"


# ── resolved-findings ledger (docs/audit/findings/resolved.jsonl) ─────────────


def ledger_path(root: Path) -> Path:
    return root / LEDGER_NAME


# The store has three independent writers — the CLI, the MCP server, and the
# PostToolUse hook — so every read-modify-write below must be exclusive. Without
# it, two concurrent resolves each rewrite the ledger from the same snapshot and
# the second silently drops the first's record, while both delete their open file.
try:
    import fcntl
except ImportError:  # pragma: no cover — non-POSIX
    fcntl = None


@contextlib.contextmanager
def store_lock(root: Path, name: str = ".lock", folder: int | None = None):
    """Hold an exclusive lock on the store for the duration of the block.

    `name` is the lock file's, for a `root` that holds more than one store. `folder`
    is as in `_atomic_write`.

    ponytail: flock only, no Windows path. On a platform without fcntl this
    degrades to no locking — single-writer use stays correct, concurrent use
    reverts to the pre-lock races. Add msvcrt.locking if Windows ever matters.

    security-3fbe26a3: the lock file sits in the audited repository, and a
    committed `.lock` symlink made every index write truncate its target. The
    store is refused when any component up to the repository is a link, and the
    open adds O_NOFOLLOW so a link swapped in after that check still fails.
    Refusal raises `FindingError`, so every mutation inherits the check.
    """
    lock = root / name
    _refuse_symlink(root, lock)
    _refuse_project_root(root)
    if fcntl is None:  # pragma: no cover — non-POSIX
        yield
        return
    if folder is None:
        root.mkdir(parents=True, exist_ok=True)
    # 0o600, not 0o644: the lock holds no data, but nothing outside the owner
    # needs to open it, and CodeQL's py/overly-permissive-file flags the wider mode.
    # O_NONBLOCK: a pipe there would otherwise be waited on, past any deadline.
    flags = os.O_WRONLY | os.O_CREAT | _O_NOFOLLOW | _O_NONBLOCK
    try:
        fd = os.open(lock if folder is None else name, flags, 0o600, dir_fd=folder)
    except OSError as exc:
        raise FindingError(f"{lock}: cannot open the store lock ({exc.strerror})") from None
    with os.fdopen(fd, "w") as f:
        # A pipe that something reads does open, and can be locked like a file.
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise FindingError(f"{lock}: the store lock is not a regular file")
        _acquire_with_deadline(f, lock)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)  # absent on Windows, where links are rare
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)  # Windows only: no second newline translation

# Seconds a writer waits for the store lock before giving up, and the poll step.
_LOCK_TIMEOUT = 30.0
_LOCK_POLL = 0.05


def _acquire_with_deadline(f: IO[str], lock: Path) -> None:
    """Take the exclusive flock on `f`, or raise `FindingError` after `_LOCK_TIMEOUT`.

    reliability-244ecb0f: a blocking `LOCK_EX` waited forever on a holder that
    never released — a CLI mutation suspended with Ctrl-Z, or one blocked writing
    into a full pipe. The MCP server serves one frame at a time, so that one wait
    left every later tool call in the session unanswered with nothing naming the
    lock. Polling a non-blocking lock turns the hang into an error that says what
    is held and how to find the holder.
    """
    # store_lock returns before calling here when fcntl is absent; this narrows
    # the Optional module for the type checker and fails loudly, rather than
    # silently skipping the lock, should a future caller skip that check.
    if fcntl is None:  # pragma: no cover — non-POSIX
        raise FindingError(f"{lock}: cannot lock the findings store without fcntl")
    deadline = time.monotonic() + _LOCK_TIMEOUT
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise FindingError(
                    f"{lock}: findings store locked by another process for "
                    f"{_LOCK_TIMEOUT:g}s — retry, or find the holder (fuser {lock})"
                ) from None
            time.sleep(_LOCK_POLL)


# The line `build_index` writes into every INDEX.md. A store is recognised by
# this signature or by its ledger — never by the name `INDEX.md` alone, which a
# repository root can hold for its own reasons, and which `write_index` would
# then replace.
_INDEX_SIGNATURE = "Generated by `findings.py index` — do not edit by hand."
# A directory a person would call "the project", not "the store".
_PROJECT_MARKERS = (".git", "pyproject.toml", "package.json", "Makefile")


def _owns_store(root: Path) -> bool:
    """True when `root` holds this tool's ledger or an INDEX.md this tool wrote.

    Ceiling: the signature is text anyone can copy into a file, so this tells a
    store from a stray `INDEX.md`, not from a deliberate forgery. A linked INDEX.md
    is not read, as this tool never writes one.
    """
    if (root / "resolved.jsonl").exists():
        return True
    index = root / "INDEX.md"
    try:
        return not index.is_symlink() and _INDEX_SIGNATURE in index.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def _refuse_project_root(root: Path) -> None:
    """Refuse to build a findings store in what is plainly a repository root.

    `--root` is the store directory, and its name invites the other reading:
    three separate command runs passed a project root in one session, each
    scattering `<repo>/<auditor>/open/*` and an `INDEX.md` across the working
    tree and replacing the repository's own `.gitattributes` and `.gitignore`
    with the store's (audit-141e9b71). The damage outlived the run that caused
    it, because the run that repaired it was not the run that repeated it.

    An existing store is always allowed — it is recognised by its own files, so
    a store that legitimately sits beside a marker keeps working — and so is a
    store directory that does not exist yet, which is the first-finding case in
    a fresh repository.
    """
    if not root.is_dir():
        return
    if _owns_store(root):
        return
    found = [marker for marker in _PROJECT_MARKERS if (root / marker).exists()]
    if found:
        raise FindingError(
            f"refusing to create a findings store in {root}: it looks like a project "
            f"root ({', '.join(found)}). --root is the store directory, not the "
            f"repository — pass {DEFAULT_ROOT} or another dedicated path."
        )


def overlapping_open_findings(
    root: Path, auditor: str, area: str, filed: Path | None = None, location: str = ""
) -> list[str]:
    """Warning lines for open findings that overlap the one just filed.

    Two overlaps are reported. Another auditor's finding on the same `area`:
    commands filed on the same symbols in one session, and another dropped
    duplicates of its own by reading the store itself, because nothing surfaced
    the overlap at filing time. And any open finding, this auditor's included,
    whose `location` is an overlapping range of the same file — the same defect
    site, which is where a duplicate filed from a second entry point lands.

    Advisory, never blocking, and never deduplicating on the agent's behalf: one
    area legitimately carries findings from several lenses — a path traversal and
    a dead parameter in one file are two defects, not one filed twice. The reader
    decides; this only makes the overlap visible at the moment it is created.
    """
    try:
        rows = [(path, fm, title) for path, fm, title in iter_open(root) if path != filed]
    except OSError:
        # The store was readable enough to file into a moment ago; a race with a
        # concurrent run must not turn a successful filing into a failure.
        return []
    others = [
        (fm.get("id", path.stem), fm.get("auditor", "?"), title)
        for path, fm, title in rows
        if fm.get("auditor") != auditor and fm.get("area") == area
    ]
    repo = project_of(root)
    site = location_site(location, repo)
    same_site = [
        (fm.get("id", path.stem), fm.get("auditor", "?"), title)
        for path, fm, title in rows
        if site and sites_overlap(site, location_site(fm.get("location", ""), repo))
    ]
    lines: list[str] = []
    if others:
        lines.append(
            f"[note] {area} already has {len(others)} open finding(s) from another auditor:"
        )
        lines += [f"         {fid} ({who}) {title}" for fid, who, title in sorted(others)]
        lines.append("       Check whether this is the same defect before leaving both open.")
    if same_site:
        lines.append(
            f"[note] {location} overlaps {len(same_site)} open finding(s) at the same site:"
        )
        lines += [f"         {fid} ({who}) {title}" for fid, who, title in sorted(same_site)]
        lines.append(
            "       One finding per defect site: if this is the same defect, keep one and "
            "record the other entry point as a ref."
        )
    return lines


def location_site(location: str, repo: Path) -> tuple[str, int, int] | None:
    """`(path, start, end)` of a `path:START-END` location, or None.

    `path` is the file `location_fingerprint` reads, relative to `repo`, so every
    spelling of one file (`./a.py`, an absolute path, a link to it) is one site. A path
    that leads out of `repo`, or that no file can have, is left as it is given.
    """
    match = _LOCATION_SPEC.match(location.strip())
    if match is None:
        return None
    path, start = match["path"], int(match["start"])
    source = _source_file(repo, path)
    if source is not None:
        path = source.relative_to(repo.resolve()).as_posix()
    return path, start, int(match["end"] or start)


def sites_overlap(a: tuple[str, int, int], b: tuple[str, int, int] | None) -> bool:
    """Same file and intersecting line ranges; never true against None."""
    return b is not None and a[0] == b[0] and a[1] <= b[2] and b[1] <= a[2]


_SYMLINK_REFUSED = "refusing to follow a symlink in the findings store"


def _symlink_in_store(root: Path, path: Path | None = None) -> Path | None:
    """The first symlink on the way from `path` (or `root`) up to the repository.

    security-3fbe26a3: the store is a directory inside the repository under
    audit, and `git clone` preserves symlinks, so the store directory, `docs/`
    above it, an auditor directory, one open finding, the ledger or `.lock` can
    each be a committed link aimed outside the project. Following one turned a
    resolve into an append to `~/.bashrc` and a `show` into a read of a private
    key.

    Walks `path` and each parent up to `root`, then `root` and each ancestor
    until one holds `.git`. Each component is tested for being a link BEFORE its
    `.git` is consulted, so a `docs` link aimed at another repository cannot end
    the walk early. Nothing above the repository is inspected: a symlinked home
    or code directory is the user's own layout.

    Ceiling: with no `.git` above it the walk runs to `/`, so an absolute root
    spelled through a system-level link is refused — pass its real path. The
    check is check-then-use; O_NOFOLLOW and `_atomic_write`'s rename close the
    final component, not a parent directory swapped in between.
    """
    root = root.absolute()
    p = path.absolute() if path is not None else root
    while p != root and p.parent != p:
        if p.is_symlink():
            return p
        p = p.parent
    for q in (p, *p.parents):
        if q.is_symlink():
            return q
        if (q / ".git").exists():
            return None
    return None


def _refuse_symlink(root: Path, path: Path | None = None) -> None:
    """Raise `FindingError` naming the link `_symlink_in_store` finds, if any."""
    link = _symlink_in_store(root, path)
    if link is not None:
        raise FindingError(f"{link}: {_SYMLINK_REFUSED}")


def _atomic_write(path: Path, text: str, mode: int = 0o644, folder: int | None = None) -> None:
    """Replace `path` with `text` durably, or leave it exactly as it was.

    reliability-ce1b17bb: every store writer comes through here, because the
    hand-rolled `<name>.<pid>.tmp` + replace each of them used got three things
    wrong, each measured:

    - A predictable temp name is followed when it is a symlink, so anyone able
      to plant one had an arbitrary-file write. It is created with
      O_CREAT|O_EXCL, which refuses to follow a link, under a random name a
      recycled PID cannot collide with either.
    - A failed write left the temp file behind, hidden by the store's own
      `*.tmp` ignore rule. Any exception unlinks it.
    - Nothing was fsynced, so a crash could keep the rename and lose the data.
      The data is fsynced before the rename and the directory after it.

    A destination that is itself a symlink is refused (security-3fbe26a3).
    `os.replace` would swap the link for a regular file rather than write
    through it, so the refusal is not what stops the write; it reports the
    planted link instead of silently destroying the evidence of it.

    `mode` is set explicitly because the temp file is created 0o600; the ledger
    keeps that, and the git-tracked text files get the conventional 0o644.

    `folder` is an open descriptor of the directory `path` is in, for a caller that
    read what it now replaces there. Everything is then done in that directory, and
    `path` is only its name: gone through again, it can lead to another one by now.
    A link at `path` is the caller's to have refused.

    Ceiling: the directory fsync is best effort. Not every filesystem supports
    it, and the rename has already happened by then, so an error there is
    suppressed rather than raised out of a completed write.
    """
    if folder is not None:
        path = Path(path.name)
    elif path.is_symlink():
        raise FindingError(f"{path}: {_SYMLINK_REFUSED}")
    # Not `tempfile.mkstemp`, which takes no `dir_fd`. Without the name of `path`, which
    # can be as long as one may be.
    tmp = path.with_name(f"{secrets.token_hex(8)}.tmp")
    fd = os.open(
        tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY, 0o600, dir_fd=folder
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            os.fchmod(f.fileno(), mode)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path, src_dir_fd=folder, dst_dir_fd=folder)
        with contextlib.suppress(OSError):
            dir_fd = os.open(path.parent, os.O_RDONLY, dir_fd=folder)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=folder)
        raise


def read_ledger(root: Path, errors: list[str] | None = None) -> list[dict]:
    """Parse resolved.jsonl into a list of records; malformed lines go to
    `errors` (or stderr) instead of crashing.

    A ledger reached through a symlink is reported and read as empty
    (security-3fbe26a3), so a committed link cannot feed an outside file into a
    rendered finding.
    """
    p = ledger_path(root)
    link = _symlink_in_store(root, p)
    if link is not None:
        _note(errors, f"{link}: {_SYMLINK_REFUSED}")
        return []
    if not p.exists():
        return []
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as e:
        _note(errors, f"{p}: cannot read: {e}")
        return []
    recs: list[dict] = []
    for i, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s:
            continue
        try:
            rec = parsed_line(s)
        except NOT_JSON as e:
            _note(errors, f"{p}:{i}: invalid JSON: {e}")
            continue
        if not isinstance(rec, dict):
            _note(errors, f"{p}:{i}: ledger line is not a JSON object")
            continue
        recs.append(rec)
    return recs


def resolved_records(root: Path) -> dict[str, dict]:
    """Ledger records keyed by id; a re-resolved id keeps its last line."""
    by_id: dict[str, dict] = {}
    for rec in read_ledger(root):
        rid = rec.get("id")
        if rid:
            by_id[rid] = rec
    return by_id


def filed_id(auditor: str, area: str, title: str) -> str:
    """The id that `new_finding` is going to give: it is of the text as it is stored."""
    _check_auditor(auditor)
    return finding_id(auditor, redact(area).strip(), redact(title).strip())


def _ledger_summary(root: Path) -> dict[str, tuple[str, str]]:
    """id -> (auditor, status), streamed a line at a time.

    The index only needs these two fields, but every record embeds the finding's
    whole body. Reading the file by line and keeping two short strings per id
    caps peak memory at one record instead of the whole ledger.

    Refuses a symlinked ledger like `read_ledger` does (security-3fbe26a3).
    """
    p = ledger_path(root)
    link = _symlink_in_store(root, p)
    if link is not None:
        _note(None, f"{link}: {_SYMLINK_REFUSED}")
        return {}
    if not p.exists():
        return {}
    summary: dict[str, tuple[str, str]] = {}
    try:
        with p.open(encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    rec = parsed_line(s)
                except NOT_JSON:
                    continue  # `validate` reports these; the index just skips them
                if not isinstance(rec, dict):
                    continue
                rid = rec.get("id")
                if rid:
                    summary[rid] = (rec.get("auditor", "?"), rec.get("status", "fixed"))
    except (OSError, UnicodeError) as e:
        _note(None, f"{p}: cannot read: {e}")
    return summary


def _ledger_line(record: dict) -> str:
    # sort_keys keeps a record's serialization stable so git diffs stay minimal.
    return json.dumps(record, ensure_ascii=False, sort_keys=True)


def record_bytes(record: dict) -> bytes:
    """What `append_jsonl` adds to a file for `record`."""
    return (_ledger_line(record) + "\n").encode("utf-8")


def append_ledger(root: Path, record: dict) -> None:
    """Append one record to the store's resolved ledger; see `append_jsonl`."""
    append_jsonl(root, ledger_path(root), record)


def _write_whole(fd: int, data: bytes, p: Path) -> None:
    """Write and commit `data` at the end of `fd`, or leave the file as it was and raise.

    The caller still holds the record, so no evidence is lost with the bytes taken back,
    and what is left of a record would make every later append refuse the file.
    """
    end = os.lseek(fd, 0, os.SEEK_END)
    try:
        written = os.write(fd, data)
        if written != len(data):
            raise FindingError(
                f"{p}: short write ({written}/{len(data)} bytes); nothing was stored"
            )
        os.fsync(fd)
    except (OSError, FindingError) as e:
        try:
            os.ftruncate(fd, end)
        except OSError as kept:
            raise FindingError(
                f"{e}, but what was written could not be removed ({kept}): "
                f"repair the last line of {p} before retrying"
            ) from e
        raise


def _commit_names(folder: Path, top: Path) -> None:
    """Fsync `folder` and what is above it up to `top`, so that the names in them are on disk.

    Suppressed like write_ledger's: not every filesystem supports a directory fsync, and
    the write has already succeeded, so raising would unwind out of a completed one.
    """
    for held in (folder, *(d for d in folder.parents if d.is_relative_to(top))):
        with contextlib.suppress(OSError):
            dir_fd = os.open(held, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


def append_jsonl(root: Path, p: Path, record: dict) -> None:
    """Append one record to the JSONL file `p` under `root`, as one write(2) plus fsync.

    Shared by the resolved ledger and the run ledger (`ledger.py`), so both get
    every guarantee below from one definition. The caller holds `store_lock`.

    Buffered text I/O would split a record larger than io.DEFAULT_BUFFER_SIZE
    into several syscalls, letting a concurrent appender interleave mid-record —
    read_ledger then drops both mangled lines silently. One os.write keeps the
    append atomic up to the OS limit; `store_lock` is the real guarantee above
    that. The fsync makes the append the durable commit point, so `resolve` can
    delete the open file knowing the ledger record survived.

    That commit point only holds if the append lands whole, at a line start, and
    with the ledger's directory entry committed too. All three are handled:
    appending onto a newline-less last line would merge two records into one
    unparseable line, a short write would commit half a record, and fsyncing the
    file does not commit a name that did not exist before. Any of the three would
    leave `resolve` deleting an open file whose ledger record does not exist. Raise
    on the first — like write_ledger, the damaged bytes are the only surviving
    evidence — take the second back and raise (`_write_whole`), and fsync the
    directories down to it for the third (`_commit_names`).
    """
    # security-3fbe26a3: a committed `resolved.jsonl` symlink turned this append
    # into a write to `~/.bashrc` and the fchmod below into a chmod of it. Refuse
    # the link; O_NOFOLLOW on the open is the race-free backstop for the name.
    _refuse_symlink(root, p)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = record_bytes(record)
    # 0o600, not 0o644: the ledger carries evidence quoted out of the audited
    # repository, and redaction runs in this process rather than in the file
    # system. A stale `redact()` once wrote an unredacted credential here and a
    # commit hook was the only thing that caught it, so the window between the
    # write and the review is worth narrowing. Git records only the exec bit, so
    # this costs nothing downstream — it binds on the machine that wrote it.
    fd = os.open(p, os.O_RDWR | os.O_APPEND | os.O_CREAT | _O_NOFOLLOW, 0o600)
    try:
        # The mode above applies only when this call *creates* the file, which
        # is the same trap `write_ledger` documents for its temp file: a ledger
        # from a store created before that rule, or one a umask widened, keeps
        # its old mode and every later append lands in a world-readable file.
        # fchmod acts on the descriptor already open, so no other process can
        # slip a different path in between the check and the change.
        os.fchmod(fd, 0o600)
        if os.lseek(fd, 0, os.SEEK_END) > 0:
            os.lseek(fd, -1, os.SEEK_END)
            if os.read(fd, 1) != b"\n":
                raise FindingError(
                    f"{p}: last line is truncated (no trailing newline) — "
                    "repair the ledger before resolving"
                )
        _write_whole(fd, data, p)
    finally:
        os.close(fd)
    # A new name is a directory entry, and fsyncing the file does not commit
    # it — same reason write_ledger fsyncs the parent after its rename. On
    # the first resolve in a store, a crash here would leave no ledger at
    # all while the open finding's unlink stood, so the finding survives in
    # neither half. Every append does it, not only the one that creates the file:
    # that one can be taken back, or its process can die before it gets here, and
    # nothing on disk says that the name is still to be committed. The same goes for
    # the directories above it, which the first append to a store creates.
    _commit_names(p.parent.resolve(), project_of(root).resolve())


def write_ledger(root: Path, records: list[dict]) -> None:
    """Rewrite the whole ledger, refusing to run if that would lose data.

    read_ledger skips lines it cannot parse, so rewriting from its output would
    silently erase them — and a corrupt line is exactly the state where the raw
    bytes are the only surviving evidence. Fail loudly instead; the operator
    repairs or removes the line deliberately.
    """
    p = ledger_path(root)
    errors: list[str] = []
    read_ledger(root, errors)
    if errors:
        raise FindingError(
            f"refusing to rewrite {p}: {len(errors)} unparseable line(s) would be lost:\n"
            + "\n".join(errors)
        )
    p.parent.mkdir(parents=True, exist_ok=True)
    # `_atomic_write`, not a PID-named `os.open`: mkstemp's O_EXCL is what makes
    # the 0o600 always apply (a stale `resolved.jsonl.<pid>.tmp` once carried
    # 0o666 onto the ledger) and what refuses a planted temp-name symlink. Data
    # and directory are both fsynced because resolve deletes the open finding
    # once this returns, so a crash that kept only half would lose it from both
    # halves of the store. The serialisation runs before the temp file exists.
    _atomic_write(p, "".join(_ledger_line(r) + "\n" for r in records), mode=0o600)


def _record_from_finding(
    fm: dict[str, str], title: str, body: str, status: str, resolved: str, fid: str
) -> dict:
    """Build the ledger record for a finding being resolved or migrated.

    Redaction happens here rather than only in `new_finding` because the bodies
    arriving are not all ones this module wrote: a hand-edited open file or a
    legacy resolved document reaches the ledger through this path, and the
    ledger is append-only, so a credential written into it cannot be taken out.

    Not the only writer, despite that: force-re-resolving a finding already in
    the ledger updates its record in place and never reaches here. That path
    copies a body this function already redacted on the way in, so the guarantee
    holds — but it holds by history, not because this is the sole funnel.
    """
    extra = {k: v for k, v in fm.items() if k not in _KNOWN_FM}
    rec: dict[str, object] = {
        "id": fm.get("id", fid),
        "auditor": fm.get("auditor", ""),
        "severity": fm.get("severity", ""),
        "category": fm.get("category", ""),
        "area": fm.get("area", ""),
        "status": status,
        "found": fm.get("found", ""),
        "resolved": resolved,
        # Redacted here, not only in new_finding: this is the funnel for
        # resolve_finding and migrate_resolved, which COPY an existing body into
        # the ledger. Those bodies were never written by new_finding (a
        # hand-edited open file, a legacy resolved/*.md), so they never passed
        # its redaction. The ledger is append-only and resolve deletes the open
        # file, so an unredacted copy landing here is permanent and the
        # redactable original is gone.
        #
        # NOT the only such funnel: _build_v1 builds both its open and resolved
        # records directly and migrate_v1 appends them as-is, so it redacts at
        # its own two call sites. Any new path that writes a ledger record
        # without going through here must do the same.
        "title": redact(title),
        "body": redact(body),
    }
    if extra:
        rec["extra"] = extra
    return rec


def _note(errors: list[str] | None, msg: str) -> None:
    if errors is None:
        print(f"  WARNING  {msg}", file=sys.stderr)
    else:
        errors.append(msg)


# ── release-gate baseline (docs/audit/findings/baseline.json) ─────────────────
#
# A baseline is the set of finding IDs accepted at adoption time. `release-gate`
# fails only on open findings whose id is NOT in the baseline, so pre-existing
# debt is waived (but stays a real open finding) while any NEW finding blocks.
# IDs are content-hashed, so a genuinely new finding gets a new id and is caught.


def baseline_path(root: Path) -> Path:
    return root / BASELINE_NAME


def read_baseline(root: Path, errors: list[str] | None = None) -> set[str]:
    """The set of accepted finding IDs (empty if there is no baseline).

    A damaged baseline degrades to "no waivers", which is indistinguishable from
    an empty one unless it is reported: the operator sees every waived finding
    resurface as new, re-runs `baseline` to re-accept them, and overwrites the
    damaged file — erasing the record of what was originally waived. Report it.

    One reached through a symlink is reported and waives nothing either
    (security-3fbe26a3): every listing reads this file, and a committed link to a
    device that never ends would hang it.
    """
    p = baseline_path(root)
    link = _symlink_in_store(root, p)
    if link is not None:
        _note(errors, f"{link}: {_SYMLINK_REFUSED}")
        return set()
    if not p.exists():
        return set()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, *NOT_JSON) as e:
        _note(errors, f"{p}: unreadable baseline, treating as empty: {e}")
        return set()
    ids = data.get("ids") if isinstance(data, dict) else None
    if not isinstance(ids, list):
        _note(errors, f"{p}: baseline has no 'ids' list, treating as empty")
        return set()
    return {str(i) for i in ids}


def write_baseline(root: Path, ids: list[str], created: str) -> Path:
    p = baseline_path(root)
    payload = {"created": created, "ids": sorted(set(ids))}
    # Locked and atomic: a fixed tmp name is shared mutable state, so two
    # concurrent writers interleave into it and both then rename the spliced file
    # over the real baseline. `_atomic_write` states the rest (reliability-ce1b17bb).
    with store_lock(root):
        _atomic_write(p, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return p


def clear_baseline(root: Path) -> bool:
    """Delete the baseline, under the same guards as every other store mutation.

    A bare `unlink` followed a committed `docs/audit/findings` symlink and deleted
    `baseline.json` wherever it pointed (security-3fbe26a3's class). The symlink
    check runs first so an absent baseline behind a link is refused too, and the
    lock is taken only when there is something to delete, so a no-op clear does
    not create the store directory.
    """
    p = baseline_path(root)
    _refuse_symlink(root, p)
    if not p.exists():
        return False
    with store_lock(root):
        p.unlink(missing_ok=True)
    return True


def _drop_from_baseline(root: Path, fid: str) -> bool:
    """Take `fid` out of the baseline, or return False when it is not in there.

    The caller holds the store lock, which cannot be taken twice. A damaged baseline
    holds no id, so it stays as it is for whoever repairs it.
    """
    p = baseline_path(root)
    if fid not in read_baseline(root):
        return False
    data = json.loads(p.read_text(encoding="utf-8"))
    data["ids"] = [i for i in data["ids"] if str(i) != fid]
    _atomic_write(p, json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return True


def remove_from_baseline(root: Path, fid: str) -> bool:
    """Stop waiving one finding, or return False when the baseline does not have it.

    Like `clear_baseline`, it creates no store where there is nothing to remove.
    """
    if not baseline_path(root).exists():
        return False
    with store_lock(root):
        return _drop_from_baseline(root, fid)


# ── review-hygiene: keep the store out of PR review noise ─────────────────────


def find_repo_root(start: Path) -> Path | None:
    p = start.resolve()
    for cand in (p, *p.parents):
        if (cand / ".git").exists():
            return cand
    return None


def project_of(root: Path) -> Path:
    """What a location in the store at `root` is relative to: the project that holds it.

    A store in its usual place is `docs/audit/<name>` of its project, which need not be
    the top of the repository. The path says so by itself, so the CLI and the MCP server
    read one coordinate as the same file, and no file outside the project as evidence. A
    store in another place has only its repository to go by, else `root`.
    """
    store = root.resolve()
    if store.parts[-3:-1] == DEFAULT_ROOT.parent.parts:
        return store.parents[2]
    return find_repo_root(root) or root


def _anchor_base(root: Path, fm: dict[str, str]) -> Path:
    """What the location of one finding in the store at `root` was read from.

    A finding with no `verification` was filed before that was recorded, and then a path
    began at the top of the repository. Its fingerprint says something of that file only.
    """
    return project_of(root) if "verification" in fm else find_repo_root(root) or root


def _project_in_repository(root: Path) -> str:
    """The path from the top of the repository to the project of the store at `root`, or ""."""
    project = project_of(root)
    repo = find_repo_root(project)
    path = project.relative_to(repo).as_posix() if repo else "."
    return "" if path == "." else path


def _pattern_covers(pattern: str, rel: str) -> bool:
    """Crude prefix cover: does a gitignore/gitattributes `pattern` match `rel`
    (POSIX path) as itself or an ancestor directory? Enough for the store's one
    fixed path; not a full gitignore engine. A pattern naming a *descendant* of
    `rel` (e.g. one file inside the store) does not cover the store."""
    base = pattern.replace("**", "").rstrip("*").rstrip("/")
    if not base:
        return False
    return rel == base or rel.startswith(base + "/")


def _store_rel(root: Path) -> str:
    repo = find_repo_root(root)
    if repo is None:
        return "docs/audit/findings"
    try:
        return root.resolve().relative_to(repo).as_posix()
    except ValueError:
        return "docs/audit/findings"


def is_store_gitignored(root: Path) -> bool:
    """Whether the store sits under a .gitignore rule, which would hide every finding.

    An ignored store still accepts findings and still validates; they simply
    never reach a diff, so an audit reports work that no reviewer will see.
    Detected here so the CLI can warn rather than fail — the state is a
    misconfiguration, not a reason to refuse to record anything.

    git answers first (audit-8afd787c): the hand-rolled reading skipped every
    `!` negation, so `docs/audit/*` followed by `!docs/audit/findings/` read as
    ignored, and the store lost its managed hygiene files. `--no-index` asks
    about the rules rather than about what happens to be tracked, the trailing
    slash marks the store as a directory even before it exists, and `GIT_*`
    variables are dropped so a git hook's environment cannot point the query at
    another repository. The `-c` overrides keep the audited tree's own
    `.git/config` from naming a command to run (security-02c0e5c1), as in
    `context_pack._git`.

    The heuristic below runs only when git cannot answer — not installed, timed
    out, or not a repository it recognises. It is deliberately partial: it reads
    the repository's own .gitignore only and ignores negations, so a rule in a
    parent directory, a global excludes file, or `.git/info/exclude` is missed.
    A false "not ignored" costs a missing warning where a false positive would
    cost a wrong one on every run. A linked .gitignore is not read, as in git.
    """
    repo = find_repo_root(root)
    if repo is None:
        return False
    rel = _store_rel(root)
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        done = subprocess.run(  # nosec B603 B607
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-C",
                str(repo),
                "check-ignore",
                "-q",
                "--no-index",
                "--",
                rel + "/",
            ],
            capture_output=True,
            timeout=10,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        done = None
    if done is not None and done.returncode in (0, 1):
        return done.returncode == 0
    gi = repo / ".gitignore"
    if gi.is_symlink() or not gi.exists():
        return False
    try:
        lines = gi.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    for line in lines:
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("!"):
            continue
        if _pattern_covers(s.rstrip("/").lstrip("/"), rel):
            return True
    return False


def store_gitattributes_present(root: Path) -> bool:
    """True when the store has the .gitattributes this tool writes. A linked one does not
    count: git reads none through a link, and the link can lead anywhere."""
    ga = root / _STORE_GITATTRIBUTES
    if _symlink_in_store(root, ga) is not None:
        return False
    try:
        return ga.exists() and _GITATTR_MARK in ga.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False


def ensure_store_gitattributes(root: Path, body: str = _STORE_GITATTRIBUTES_BODY) -> None:
    """Write the in-store hygiene files, unless the store is gitignored. `body` is
    the .gitattributes text, so the run ledger's directory names its own owner. The
    .gitattributes marks findings linguist-generated; the .gitignore keeps the
    transient .lock/*.tmp files out of consumer working trees — the store is
    git-tracked and the skill ships no repo-root .gitignore, so without this every
    audit run stages a stray .lock. The skill manages both in its own domain; it
    never touches the repo-root files."""
    if not root.exists() or is_store_gitignored(root):
        return
    try:
        root.mkdir(parents=True, exist_ok=True)
        gitignore = root / ".gitignore"
        _refuse_symlink(root, gitignore)
        managed = (".lock", "*.tmp")
        existing = gitignore.read_text(encoding="utf-8").splitlines() if gitignore.exists() else []
        missing = [pat for pat in managed if pat not in existing]
        if missing:
            # Preserve any pre-existing rules and append only the managed patterns
            # that are absent, so an existing .gitignore still ends up covering the
            # transient .lock/*.tmp rather than being skipped and leaving them tracked.
            _atomic_write(gitignore, "\n".join(existing + missing) + "\n")
        gitattributes = root / _STORE_GITATTRIBUTES
        # Write only into a file this tool owns. A .gitattributes that exists
        # without the mark belongs to whoever put it there, and overwriting it is
        # exactly how a mis-rooted run replaced a repository's own copy
        # (audit-141e9b71). Leaving it costs the linguist-generated mark, which
        # check_review_hygiene already warns about — a warning beats a clobber.
        if not gitattributes.exists():
            _atomic_write(gitattributes, body)
    except (OSError, FindingError, UnicodeDecodeError):
        # Store hygiene is best effort and never the caller's operation. A
        # read-only checkout, a missing parent, or a race with another writer
        # must not fail the finding that was actually being filed — the
        # .gitignore and .gitattributes entries are a convenience for review,
        # not a correctness requirement of the store. FindingError is a
        # committed symlink refused before it is read or written through
        # (security-3fbe26a3); skipping leaves its target untouched. A .gitignore
        # that is not UTF-8 cannot be added to without changing what it holds.
        pass


def check_review_hygiene(root: Path) -> str | None:
    """Warn if the store is neither marked generated (its own .gitattributes)
    nor gitignored — either way audit runs would flood PR diffs."""
    if is_store_gitignored(root) or store_gitattributes_present(root):
        return None
    return (
        "PR-review hygiene: the findings store is neither marked "
        "'linguist-generated' (in its own .gitattributes) nor gitignored, so "
        "audit runs will flood PR diffs. Add "
        f"'{(root / _STORE_GITATTRIBUTES).as_posix()}' with '** linguist-generated=true' "
        "(findings.py writes it automatically on index) or gitignore the store."
    )


# ── open findings (docs/audit/findings/<auditor>/open/<id>.md) ────────────────


def iter_open(
    root: Path, errors: list[str] | None = None
) -> list[tuple[Path, dict[str, str], str]]:
    """Parse every open finding file; unreadable files go to `errors` (or
    stderr) instead of crashing.

    A store reached through a symlink, or an entry that is one or sits under
    one, is reported the same way and skipped (security-3fbe26a3): a committed
    `open/<id>.md` link to a private key otherwise reached the model's context.
    """
    link = _symlink_in_store(root)
    if link is not None:
        _note(errors, f"{link}: {_SYMLINK_REFUSED}")
        return []
    out = []
    for path in sorted(root.glob("*/open/*.md")):
        link = _symlink_in_store(root, path)
        if link is not None:
            _note(errors, f"{link}: {_SYMLINK_REFUSED}")
            continue
        try:
            fm, title, _ = parse_finding(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as e:
            _note(errors, f"{path}: cannot read: {e}")
            continue
        out.append((path, fm, title))
    return out


# Ten digits hold every line number, and `int()` refuses more than 4300.
_LOCATION_SPEC = re.compile(r"^(?P<path>.+?):(?P<start>\d{1,10})(?:-(?P<end>\d{1,10}))?$")


def _source_file(repo_root: Path, path: str) -> Path | None:
    """The file `path` leads to from `repo_root`, links followed, or None.

    None for a path out of the repository and for one no file can have, which holds a
    NUL or a lone surrogate. The file need not exist.
    """
    try:
        # Not `Path.resolve`, which raises RuntimeError on a symlink loop before 3.13.
        target = Path(os.path.realpath(repo_root / path))
    except ValueError:
        return None
    return target if target.is_relative_to(repo_root.resolve()) else None


def location_in_file(repo_root: Path, spec: str) -> tuple[str, str] | None:
    """The source at `spec` (`path:12` or `path:12-40`) and the whole file it is in, of one
    read, or None where it cannot be read."""
    match = _LOCATION_SPEC.match(spec.strip())
    if not match:
        return None
    target = _source_file(repo_root, match.group("path"))
    if target is None or not target.is_file():
        return None
    try:
        text = target.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    # `\n` only, after read_text's universal-newline translation: splitlines()
    # also breaks on form feeds, \x1c-\x1e and U+0085/U+2028, so `path:3` hashed
    # a different line than the one grep and the finding's quote call line 3
    # (audit-3837502b). The trailing empty element is what a final newline adds.
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    start = int(match.group("start"))
    end = int(match.group("end") or start)
    # A range that ends past the file is refused, not cut: the digest would be one of other
    # lines than the finding cites.
    if start < 1 or end < start or end > len(lines):
        return None
    return "\n".join(lines[start - 1 : end]), "\n".join(lines)


def location_text(repo_root: Path, spec: str) -> str | None:
    """The source at `spec`, as `location_in_file` reads it, or None."""
    found = location_in_file(repo_root, spec)
    return found[0] if found else None


def text_digest(text: str) -> str:
    """The fingerprint of source that `location_text` read."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def location_fingerprint(repo_root: Path, spec: str) -> str | None:
    """A short digest of the source at `spec` (`path:12` or `path:12-40`), or None.

    `reverify` costs a full model pass per open finding, and most of that spend
    is provably wasted: the code the finding cites usually has not moved. A
    fingerprint recorded at filing time lets that command answer "did the
    evidence change?" by reading a few lines instead of re-reasoning over the
    whole finding.

    Returns None rather than raising for every input it cannot fingerprint — an
    `area` naming a directory, a subsystem, or a file that is gone. Provenance
    is an optimization; refusing to file a finding because its location could
    not be hashed would trade a real defect for a missing cache key.

    ponytail: the digest is over the cited line range, so an unrelated edit
    *above* it shifts the lines and invalidates the fingerprint even though the
    evidence text is unchanged. That direction is the safe one — it costs a
    re-check, never a missed change. Anchoring to the enclosing symbol
    (`context_pack.symbols_of`) would survive line drift, if the wasted
    re-checks ever measure.
    """
    text = location_text(repo_root, spec)
    return None if text is None else text_digest(text)


# A stored ref: the coordinate, then `@` and its fingerprint when one was taken.
# Lazy, so a path containing `@` stays part of the coordinate.
_STORED_REF = re.compile(r"(?P<spec>.+?)(?:@(?P<sha>[0-9a-f]{16}))?")


def anchor_refs(repo: Path, refs: Sequence[str]) -> list[str]:
    """Each ref as stored: `path:START-END@sha`, or the bare coordinate.

    Each ref is redacted before it is fingerprinted, the same order `location`
    takes. One that cannot be fingerprinted — outside the repository, a binary,
    a range past the end — is stored without `@sha`: it still names a place, but
    it is not evidence `verified` can rest on. A finding's `refs` key holds these
    as a one-line JSON array, since a path may hold a space or a comma; the run
    ledger stores the same strings as its anchors.
    """
    stored: list[str] = []
    for ref in refs:
        spec = redact(ref).strip()
        if not _LOCATION_SPEC.match(spec):
            raise FindingError(f"ref must be path:LINE or path:START-END. Received: {spec!r}")
        digest = location_fingerprint(repo, spec)
        stored.append(f"{spec}@{digest}" if digest else spec)
    return stored


def parse_ref(ref: object) -> tuple[str, str]:
    """`(coordinate, sha)` of one stored ref, sha "" when none was taken.

    Raises ValueError when `ref` is not `path:START-END` with an optional `@sha`.
    """
    match = _STORED_REF.fullmatch(ref) if isinstance(ref, str) else None
    if match is None or not _LOCATION_SPEC.match(match["spec"]):
        raise ValueError(f"{ref!r} is not path:START-END with an optional @sha")
    return match["spec"], match["sha"] or ""


def parse_refs(value: str) -> list[tuple[str, str]]:
    """`parse_ref` over a finding's `refs` value.

    Raises ValueError when the value is not a JSON array of stored refs.
    """
    try:
        parsed: object = json.loads(value)
    except RecursionError as e:
        raise ValueError(f"nested too deep: {e}") from e
    if not isinstance(parsed, list):
        raise ValueError("refs must be a JSON array of strings")
    return [parse_ref(ref) for ref in cast("list[object]", parsed)]


def _location_anchor(fm: dict[str, str]) -> list[tuple[str, str]]:
    """A finding's location as one `(coordinate, sha)`, or none when it has no location.

    The sha is "" without a fingerprint, and where the key holds something else.
    """
    location = fm.get("location", "")
    try:
        return [parse_ref(f"{location}@{fm.get('location_sha', '')}")]
    except ValueError:
        return [(location, "")] if location else []


def has_fingerprinted_anchor(fm: dict[str, str]) -> bool:
    """True when `verified` has something to rest on: a location or ref sha."""
    if any(sha for _, sha in _location_anchor(fm)):
        return True
    try:
        return any(sha for _, sha in parse_refs(fm.get("refs", "[]")))
    except ValueError:
        return False


def _anchor_errors(fm: dict[str, str]) -> list[str]:
    """What is wrong with a finding's `verification` and `refs` keys."""
    errors: list[str] = []
    if "refs" in fm:
        try:
            parse_refs(fm["refs"])
        except ValueError as e:
            errors.append(f"malformed refs: {e}")
    verification = fm.get("verification")
    if verification is not None and verification not in VERIFICATION:
        errors.append(f"invalid verification {verification!r}")
    elif verification == "verified" and not has_fingerprinted_anchor(fm):
        errors.append("verification is 'verified' but no anchor is fingerprinted")
    return errors


def recheck_locations(root: Path) -> list[dict]:
    """Every open finding's provenance state, in one pass over the store.

    `reverify` costs a full model pass per open finding, and on a store with
    dozens of them most of that spend is provably wasted: the cited bytes have
    not moved. This answers "which ones can be skipped?" by reading a few lines
    per finding instead.

    Four states, and only `unchanged` licenses a skip:

        unchanged        every fingerprint still matches; the source is identical
        changed          a fingerprint differs; adjudicate it
        missing          a file or line range an anchor names is gone; adjudicate it
        unfingerprinted  an anchor, or all of them, was never read; adjudicate it

    The anchors are the location and every ref, so a finding whose claim rests on
    a guard elsewhere goes stale when that guard is edited, even with its own
    location untouched. `missing` outranks `changed`: a gone anchor cannot be
    compared at all. An anchor stored with no sha keeps the others from licensing
    a skip: nothing says what its source was.

    The three non-`unchanged` states are deliberately not distinguished by the
    caller's behaviour — all three mean "look at it". Reporting them apart is
    for the run summary, so a store full of `unfingerprinted` rows is visible as
    a gap in provenance rather than as a screen that mysteriously never fires.
    """
    out: list[dict] = []
    for path, fm, title in iter_open(root):
        row = {"id": fm.get("id", path.stem), "title": title, "location": fm.get("location", "")}
        out.append({**row, "state": _anchor_state(_anchor_base(root, fm), fm)})
    return sorted(out, key=lambda r: r["id"])


def _anchor_state(repo: Path, fm: dict[str, str]) -> str:
    """One open finding's `recheck_locations` state across all its anchors."""
    try:
        anchors = _location_anchor(fm) + parse_refs(fm.get("refs", "[]"))
    except ValueError:
        # `validate` names the malformed value. Here it only must not license a
        # skip: some anchor the finding recorded cannot be read back.
        return "unfingerprinted"
    return anchors_state(repo, anchors)


def anchors_state(repo: Path, anchors: Sequence[tuple[str, str]]) -> str:
    """`unchanged`, `changed`, `missing` or `unfingerprinted` for `(spec, sha)` pairs.

    Only `unchanged` says the cited bytes are the ones that were read, and it says so of
    every anchor: one with no sha, or no anchor at all, is `unfingerprinted`.
    """
    read = [(location_fingerprint(repo, spec), sha) for spec, sha in anchors if sha]
    if any(now is None for now, _ in read):
        return "missing"
    if any(now != sha for now, sha in read):
        return "changed"
    return "unchanged" if read and len(read) == len(anchors) else "unfingerprinted"


def _open_frontmatter(
    root: Path,
    fid: str,
    auditor: str,
    severity: str,
    category: str,
    area: str,
    found: str | None,
    location: str,
    verification: str = "unverified",
    refs: Sequence[str] = (),
) -> dict[str, str]:
    """The frontmatter block for a new open finding, provenance included when known.

    Split from `new_finding` so that function stays under the repo's cyclomatic
    ceiling; building the block and serializing it under the store lock are
    independent concerns.

    A supplied `found` is checked here, before anything is written: `validate`
    rejects a malformed date, so writing one left a store that failed its own check.
    `verified` is refused for the same reason when no anchor was fingerprinted.
    """
    if verification not in VERIFICATION:
        raise FindingError(
            f"verification must be one of {', '.join(VERIFICATION)}. Received: {verification!r}"
        )
    if found:
        _check_date(found)
    fm = {
        "id": fid,
        "auditor": auditor,
        "severity": severity,
        "category": category,
        "area": area,
        "status": "open",
        "found": found or _today(),
    }
    repo = project_of(root)
    if location:
        fm["location"] = redact(location).strip()
        if digest := location_fingerprint(repo, fm["location"]):
            fm["location_sha"] = digest
    fm["verification"] = verification
    if refs:
        fm["refs"] = json.dumps(anchor_refs(repo, refs))
    _refuse_unanchored(fm)
    return fm


def _refuse_unanchored(fm: dict[str, str]) -> None:
    """Refuse a `verified` that no source the tool read stands behind."""
    if fm["verification"] == "verified" and not has_fingerprinted_anchor(fm):
        raise FindingError(
            "verification 'verified' needs a fingerprinted anchor: a location or ref "
            "whose source the tool could read. File it 'unverified' instead."
        )


def _over_open(path: Path, fm: dict[str, str], found: str | None) -> dict[str, str]:
    """`fm` as it is written over the finding that is open at `path`; `fm` when none is.

    It is the same defect, so it keeps the date it was found on, unless `found` gives
    another, and every key that filing does not decide.
    """
    try:
        held, _, _ = parse_finding(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return fm
    kept = {key: value for key, value in held.items() if key not in _FILED_FM}
    if not found and _is_date(held.get("found", "")):
        kept["found"] = held["found"]
    return fm | kept


def _refuse_replaced(path: Path, filed: str) -> None:
    """Refuse the finding at `path` unless its file is the text `filed`: the id is of the
    title and the area, so another session's claim on them is at the same path."""
    if not path.exists() or path.read_text(encoding="utf-8") != filed:
        raise FindingError(
            f"finding {path.stem} is not what was filed: it was changed, replaced or resolved since"
        )


@contextlib.contextmanager
def unchanged(root: Path, path: Path, filed: str):
    """Hold the store while the finding at `path` is the text `filed`, for a caller that
    records elsewhere that it is there; refused where it is not."""
    with store_lock(root):
        _refuse_symlink(root, path)
        _refuse_replaced(path, filed)
        yield


def verify(root: Path, path: Path, filed: str) -> None:
    """Mark the finding at `path` verified, unless it is open no more: a file that a
    resolution could not remove after its record was written is not open either.

    For a filing that is only complete once something else is written: it files the
    finding unverified and calls this last, so one that stops part-way claims too little.
    `filed` is the text it wrote, and a file that holds another is refused.
    """
    with store_lock(root):
        _refuse_symlink(root, path)
        if path.exists() and path.stem not in resolved_records(root):
            _refuse_replaced(path, filed)
            fm, title, body = parse_finding(filed)
            fm = fm | {"verification": "verified"}
            _refuse_unanchored(fm)
            _atomic_write(path, render_finding(fm, title, body))


def _refuse_refiled(path: Path, title: str, area: str, ledger: dict[str, dict]) -> None:
    """Refuse a finding that is open at `path` already, or is in the ledger as resolved."""
    if path.exists():
        try:
            fm, held, _ = parse_finding(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            fm, held = {}, ""
        if (held, fm.get("area", "")) != (title, area):
            raise FindingError(f"id collision with different finding ({held!r}) at {path}")
        raise FindingError(
            f"finding {path.stem} already exists at {path}; use --force to overwrite"
        )
    if path.stem in ledger:
        raise FindingError(
            f"finding {path.stem} already exists (resolved) in the ledger; use --force to re-open"
        )


def _refuse_unread(path: Path, sha256: str) -> None:
    """Refuse the finding at `path` unless its file is the one that `sha256` was taken of."""
    if hashlib.sha256(path.read_bytes()).hexdigest() != sha256:
        raise FindingError(
            f"finding {path.stem} is not the one that was read: it was changed or replaced since"
        )


def new_finding(
    root: Path,
    auditor: str,
    severity: str,
    category: str,
    area: str,
    title: str,
    body: str = "",
    found: str | None = None,
    force: bool = False,
    location: str = "",
    verification: str = "unverified",
    refs: Sequence[str] = (),
    written: list[str] | None = None,
    if_sha256: str | None = None,
) -> Path:
    """File a new open finding and return the path written.

    The id is derived from the auditor, area and title rather than assigned, so
    a caller cannot choose or reuse one. Re-filing the same finding is refused,
    not absorbed: an id already open — or already in the ledger — raises and
    names `--force`, so a duplicate is reported rather than silently
    overwriting a body that may have been edited since.

    A title or area blank after redaction and strip is refused before anything
    is hashed or written, since `validate` rejects the file it would produce
    (audit-d9cb8593).

    `location` (`path:12-40`) is optional provenance — named for the coordinate,
    not for the `## Evidence` body section, which is prose. It is recorded
    alongside a fingerprint of the source there so `reverify` can skip a finding
    whose evidence has not moved. It is deliberately *not* part of the id: the
    id hashes auditor, area and title, and folding a line range into it would
    make the same defect hash differently after an unrelated edit above it.

    `refs` are further anchors in the same `path:START-END` form — another entry
    point to the same defect site, the guard a claim rests on — each stored with
    its own fingerprint. `verification` says whether the claim was checked
    against source; `verified` needs at least one fingerprinted anchor among the
    location and the refs, so a bare assertion cannot be filed as proven.

    `written` takes the text of the file, for a caller that calls `verify` later: read
    from the disk once the lock is released, it could be another session's.

    `if_sha256` replaces the open finding whose file has this SHA-256, and is refused for
    any other: `force` also takes one that another session has filed or resolved since. A
    blank `body` keeps the one that is there.
    """
    _check_auditor(auditor)
    # Redact and strip before hashing: the id is derived from title+area, so
    # normalizing first keeps the id stable for the text actually written to
    # disk — render writes `# {title}` and parse_finding reads it back stripped,
    # so hashing the unstripped form would reject an idempotent re-file of a
    # whitespace-padded title as a false collision.
    title = redact(title).strip()
    area = redact(area).strip()
    _check_not_blank(title=title, area=area)
    fid = finding_id(auditor, area, title)
    if not body.strip() and if_sha256 is None:
        body = "\n\n".join(f"## {s}\n" for s in OPEN_SECTIONS)
    body = redact(body)
    fm = _open_frontmatter(
        root, fid, auditor, severity, category, area, found, location, verification, refs
    )
    path = root / auditor / "open" / f"{fid}.md"
    with store_lock(root):
        # Before the collision check reads it: a symlink planted at the id's path
        # would otherwise put the first heading of its target into the error
        # (security-3fbe26a3).
        _refuse_symlink(root, path)
        # One parse, reused: read_ledger is the expensive call, and re-reading it
        # for the rewrite below both wastes the work and widens the race window.
        records = read_ledger(root)
        ledger = {r["id"]: r for r in records if r.get("id")}
        if if_sha256 is not None:
            if fid in ledger or not path.exists():
                raise FindingError(
                    f"finding {fid} is not open: it was resolved since, or never filed"
                )
            _refuse_unread(path, if_sha256)
            if not body.strip():
                body = redact(parse_finding(path.read_text(encoding="utf-8"))[2])
        elif not force:
            _refuse_refiled(path, title, area, ledger)
        if force and fid in ledger:
            # write_ledger below refuses to run if the ledger has an unparseable
            # line; check that BEFORE materializing the open file, so a corrupt
            # ledger fails the whole op cleanly instead of leaving the id both open
            # on disk and present in the ledger — the both-state validate flags.
            ledger_errors: list[str] = []
            read_ledger(root, ledger_errors)
            if ledger_errors:
                raise FindingError(
                    f"refusing to re-open {fid}: {len(ledger_errors)} unparseable "
                    "ledger line(s) would block the required ledger rewrite:\n"
                    + "\n".join(ledger_errors)
                )
            # The debt that was accepted is paid: what comes back is a regression, under
            # an id the gate would still waive. First, so a crash leaves the gate stricter.
            _drop_from_baseline(root, fid)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Durable before the ledger rewrite below drops the record, so a crash
        # cannot lose a re-opened finding from both halves (reliability-ce1b17bb).
        text = render_finding(_over_open(path, fm, found), title, body)
        _atomic_write(path, text)
        if written is not None:
            written.append(text)
        if force and fid in ledger:
            # Re-opening a resolved finding: drop its ledger record only AFTER the
            # open file exists, so a crash leaves it open+ledger (which validate
            # catches) rather than in neither half — mirrors resolve_finding's
            # append-before-delete ordering.
            write_ledger(root, [r for r in records if r.get("id") != fid])
    return path


def _with_resolution(body: str, notes: str) -> str:
    """`body` with its `## Resolution` section replaced by `notes`, or unchanged.

    Shared by both resolve paths so a re-resolve and a first resolve cannot
    diverge on how the section is written. Empty notes keep the body as it was.
    """
    if not notes.strip():
        return body
    return _drop_trailing_resolution(body).rstrip() + f"\n\n## Resolution\n{notes.strip()}\n"


def resolve_finding(
    root: Path,
    fid: str,
    status: str,
    notes: str,
    date: str | None = None,
    force: bool = False,
    if_sha256: str | None = None,
) -> Path:
    """Move an open finding into the append-only ledger and delete the open file.

    Not reversible through this module: the ledger only ever grows, and the open
    file is gone once the record lands. That asymmetry is the reason the whole
    read-modify-write below is one critical section rather than two steps —
    a half-completed resolve loses the finding from both halves of the store.

    An open file reached through a symlink is refused before it is read or
    deleted (security-3fbe26a3), and so is a symlinked ledger or store.

    `if_sha256` refuses a finding whose file has another SHA-256: whoever judged it has
    read that file, and another session can have put its own finding there since.
    """
    if status not in ("fixed", "invalid"):
        raise FindingError(f"resolve status must be fixed|invalid, got {status!r}")
    # Notes land in the append-only ledger, where a leaked secret is permanent.
    notes = redact(notes)
    _check_id(fid)
    if date is not None:
        _check_date(date)
    resolved_at = date or _today()
    # The whole read-modify-write plus the unlink is one critical section: split
    # apart, two concurrent resolves compute their rewrite from the same snapshot,
    # the second drops the first's record, and both delete their open file — so
    # the losing finding survives in neither half of the store.
    with store_lock(root):
        records = read_ledger(root)  # one parse, reused for every rewrite below
        ledger = {r["id"]: r for r in records if r.get("id")}
        matches = sorted(root.glob(f"*/open/{fid}.md"))
        for match in matches:
            _refuse_symlink(root, match)

        if fid in ledger and not force:
            raise FindingError(f"{fid} is already resolved; use --force to re-resolve")

        if not matches:
            if fid in ledger:  # force re-resolve of an already-resolved finding
                rec = dict(ledger[fid])
                rec["status"] = status
                rec["resolved"] = resolved_at
                rec["body"] = _with_resolution(rec.get("body", ""), notes)
                write_ledger(root, [r for r in records if r.get("id") != fid] + [rec])
                return ledger_path(root)
            raise FindingError(f"no open finding with id {fid} under {root}")

        path = matches[0]
        if if_sha256 is not None:
            _refuse_unread(path, if_sha256)
        fm, title, body = parse_finding(path.read_text(encoding="utf-8"))
        if "auditor" not in fm:
            fm["auditor"] = path.parent.parent.name
        _check_auditor(fm["auditor"])
        body = _with_resolution(body, notes)
        rec = _record_from_finding(fm, title, body, status, resolved_at, fid)
        if fid in ledger:
            write_ledger(root, [r for r in records if r.get("id") != fid] + [rec])
        else:
            append_ledger(root, rec)  # fsynced: this is the commit point
        # missing_ok: a concurrent/repeated resolve may have already removed the
        # open file between the glob above and here — treat that as an idempotent
        # no-op rather than crashing with an uncaught FileNotFoundError.
        path.unlink(missing_ok=True)
    return ledger_path(root)


def show_finding(root: Path, fid: str) -> str:
    """One finding as its on-disk text: the open file, else rendered from the ledger.

    Refuses a store, auditor directory or open file reached through a symlink
    (security-3fbe26a3). A committed `open/<id>.md` link to `~/.ssh/id_rsa`
    returned the key's text, and this result is what an MCP caller reads.
    """
    _check_id(fid)
    _refuse_symlink(root)
    matches = sorted(root.glob(f"*/open/{fid}.md"))
    for match in matches:
        _refuse_symlink(root, match)
    if matches:
        try:
            return matches[0].read_text(encoding="utf-8")
        except FileNotFoundError:
            # A concurrent resolve unlinked the open file between the glob and
            # here; fall through to the ledger, where it now lives as resolved.
            pass
    rec = resolved_records(root).get(fid)
    if rec:
        fm = {k: rec.get(k, "") for k in _KNOWN_FM}
        if isinstance(rec.get("extra"), dict):
            fm.update(rec["extra"])
        return render_finding(fm, rec.get("title", ""), rec.get("body", ""))
    raise FindingError(f"no finding with id {fid} under {root}")


# ── validation ────────────────────────────────────────────────────────────────


def validate_file(path: Path, text: str | None = None) -> list[str]:  # noqa: C901
    """Every structural problem with one finding file.

    `text`, when given, is validated as if it were the content at `path`, which
    need not exist: `migrate_v1` checks each file it plans before writing any
    (migrations-0078af5d), since a migration that writes what `validate` rejects
    blocks every later commit.
    """
    errors: list[str] = []

    def err(msg: str) -> None:
        errors.append(f"{path}: {msg}")

    try:
        fm, title, body = parse_finding(path.read_text(encoding="utf-8") if text is None else text)
    except (OSError, UnicodeDecodeError) as e:
        return [f"{path}: cannot read: {e}"]
    if not fm:
        return [f"{path}: missing frontmatter"]

    fid = fm.get("id", "")
    status = fm.get("status", "")
    if not fid:
        err("missing id")
    elif not (_LEGACY_ID.match(fid) or _HASH_ID.match(fid)):
        err(f"malformed id {fid!r}")
    if fid and path.stem != fid:
        err(f"id {fid!r} does not match filename {path.stem!r}")

    for key in ("auditor", "status", "found"):
        if not fm.get(key):
            err(f"missing {key}")
    if status and status not in STATUSES:
        err(f"invalid status {status!r}")
    if fm.get("found") and not _is_date(fm["found"]):
        err(f"invalid found date {fm['found']!r}")

    severity = fm.get("severity", "")
    category = fm.get("category", "")
    if severity and severity not in SEVERITIES:
        err(f"invalid severity {severity!r}")
    if category and category not in CATEGORIES:
        err(f"invalid category {category!r}")
    for problem in _anchor_errors(fm):
        err(problem)

    parent = path.parent.name
    if parent == "open" and status != "open":
        err(f"file in open/ but status is {status!r}")
    elif parent == "resolved" and status not in ("fixed", "invalid"):
        err(f"file in resolved/ but status is {status!r}")
    elif parent not in ("open", "resolved"):
        err(f"file not under open/ or resolved/ (found {parent!r})")

    auditor = fm.get("auditor", "")
    if auditor and path.parent.parent.name != auditor:
        err(f"auditor {auditor!r} does not match directory {path.parent.parent.name!r}")

    if status == "open":
        if not severity:
            err("missing severity")
        if not category:
            err("missing category")
        if not fm.get("area"):
            err("missing area")
        visible = _strip_fenced(body)
        for section in OPEN_SECTIONS:
            if not re.search(rf"^## {section}\s*$", visible, re.MULTILINE):
                err(f"missing '## {section}' section")
    else:
        resolved = fm.get("resolved", "")
        if not resolved:
            err("resolved finding missing resolved date")
        elif not _is_date(resolved):
            err(f"invalid resolved date {resolved!r}")

    if not title:
        err("missing '# <title>' heading")
    return errors


def _extra_errors(rec: dict, where: str) -> list[str]:
    """What is wrong with the keys a record keeps under `extra`, each prefixed `where: `.

    The anchors are held to their form, as an open finding's are, and not to the source:
    it has moved on where the finding is fixed.
    """
    extra = rec.get("extra") or {}
    if not isinstance(extra, dict) or not all(isinstance(v, str) for v in extra.values()):
        return [f"{where}: extra must map each key to a string"]
    return [f"{where}: {error}" for error in _anchor_errors(extra)]


def validate_ledger_record(  # noqa: C901
    rec: dict, path: Path, lineno: int | None = None
) -> list[str]:
    """Every problem with one ledger record, each prefixed `path:lineno:`.

    `lineno` is optional so the migrations can validate a record they have only
    planned (migrations-0078af5d); its message then names the source file alone.
    """
    errors: list[str] = []
    where = str(path) if lineno is None else f"{path}:{lineno}"

    def err(msg: str) -> None:
        errors.append(f"{where}: {msg}")

    rid = rec.get("id", "")
    if not rid:
        err("missing id")
    elif not (_LEGACY_ID.match(rid) or _HASH_ID.match(rid)):
        err(f"malformed id {rid!r}")
    if rec.get("status") not in ("fixed", "invalid"):
        err(f"resolved status must be fixed|invalid, got {rec.get('status')!r}")
    for key in ("auditor", "found", "resolved", "title"):
        if not rec.get(key):
            err(f"missing {key}")
    if rec.get("found") and not _is_date(str(rec["found"])):
        err(f"invalid found date {rec['found']!r}")
    if rec.get("resolved") and not _is_date(str(rec["resolved"])):
        err(f"invalid resolved date {rec['resolved']!r}")
    severity = rec.get("severity", "")
    category = rec.get("category", "")
    if severity and severity not in SEVERITIES:
        err(f"invalid severity {severity!r}")
    if category and category not in CATEGORIES:
        err(f"invalid category {category!r}")
    auditor = rec.get("auditor", "")
    if auditor and not _AUDITOR.match(auditor):
        err(f"invalid auditor {auditor!r}")
    return errors + _extra_errors(rec, where)


def validate_store(root: Path) -> list[str]:
    """Check the store as a whole, returning every problem rather than the first.

    Collects instead of raising because this backs a commit-time gate: a caller
    fixing the store wants the full list in one run, not one error per attempt.
    Covers what per-file validation cannot see — duplicate ids across auditors,
    and findings sitting somewhere no command reads from.

    Runs under `store_lock` (concurrency-b0349752). A resolve appends the ledger
    record and unlinks the open file inside the lock, and a validation that
    interleaved with it saw both halves of that one move — `cannot read` and
    `also open` — so a PostToolUse hook sent the agent to repair a valid store.
    The lock is not reentrant: no caller may already hold it. A missing store is
    answered without locking, because taking the lock creates the directory, and
    a symlinked one is reported rather than locked through (security-3fbe26a3).

    Ceiling: where the lock file cannot be created — a read-only checkout — this
    raises instead of validating unlocked.
    """
    link = _symlink_in_store(root)
    if link is not None:
        return [f"{link}: {_SYMLINK_REFUSED}"]
    if not root.exists():
        return []
    with store_lock(root):
        return _validate_store_locked(root)


def _validate_store_locked(root: Path) -> list[str]:  # noqa: C901
    """`validate_store`'s checks; the caller holds `store_lock`."""
    errors: list[str] = []
    seen: dict[str, Path] = {}
    # A leftover legacy tree is the state an aborted `migrate-resolved` leaves
    # behind; without this sweep the store validates clean while findings sit in
    # a directory no command reads from.
    for path in sorted(root.glob("*/resolved/*.md")):
        errors.append(
            f"{path}: legacy resolved file outside the ledger — run 'findings.py migrate-resolved'"
        )
    for path, fm, _title in iter_open(root, errors):
        errors.extend(validate_file(path))
        fid = fm.get("id", path.stem)
        if fid in seen:
            errors.append(f"{path}: duplicate id {fid} (also in {seen[fid]})")
        else:
            seen[fid] = path

    lpath = ledger_path(root)
    if lpath.is_symlink():
        errors.append(f"{lpath}: {_SYMLINK_REFUSED}")
    elif lpath.exists():
        try:
            raw = lpath.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as e:
            return [*errors, f"{lpath}: cannot read: {e}"]
        ledger_seen: dict[str, int] = {}
        for i, line in enumerate(raw.splitlines(), 1):
            s = line.strip()
            if not s:
                continue
            try:
                rec = parsed_line(s)
            except NOT_JSON as e:
                errors.append(f"{lpath}:{i}: invalid JSON: {e}")
                continue
            if not isinstance(rec, dict):
                errors.append(f"{lpath}:{i}: ledger line is not a JSON object")
                continue
            errors.extend(validate_ledger_record(rec, lpath, i))
            rid = rec.get("id", "")
            if rid and rid in seen:
                # A finding cannot be both open (a file) and resolved (the ledger).
                errors.append(f"{lpath}:{i}: id {rid} is also open at {seen[rid]}")
            if rid and rid in ledger_seen:
                # Two ledger records with the same id: reads key by id (last wins),
                # so the earlier record is silently shadowed.
                errors.append(
                    f"{lpath}:{i}: duplicate ledger id {rid} (also line {ledger_seen[rid]})"
                )
            elif rid:
                ledger_seen[rid] = i
    return errors


# ── index ─────────────────────────────────────────────────────────────────────


_MD_CODE_SPAN = re.compile(r"(`[^`]*`)")
_MD_INLINE_OPENER = re.compile(r"([\\*_<\[])")


def _md_text(text: str) -> str:
    """`text` as literal Markdown: escape what opens emphasis, HTML or a link.

    A finding title is data and INDEX.md is generated Markdown: `__file__`
    rendered bold, and markdownlint --fix then rewrote the index to `**file**`.
    Backtick code spans pass through untouched, since titles use them on purpose.
    """
    parts = _MD_CODE_SPAN.split(text)
    return "".join(p if i % 2 else _MD_INLINE_OPENER.sub(r"\\\1", p) for i, p in enumerate(parts))


def build_index(root: Path) -> str:
    """Render INDEX.md's content without writing it.

    Split from the write so a read-only caller can show the index without
    touching the tree — the MCP server's index tool is annotated read-only and
    must not mutate the working directory to answer a question.
    """
    rows: dict[str, dict[str, int]] = {}
    open_findings: list[tuple[int, str, dict[str, str], str, Path]] = []
    for path, fm, title in iter_open(root):
        auditor = fm.get("auditor", path.parent.parent.name)
        counts = rows.setdefault(auditor, {"open": 0, "fixed": 0, "invalid": 0})
        counts["open"] += 1
        rank = SEVERITIES.index(fm["severity"]) if fm.get("severity") in SEVERITIES else 99
        open_findings.append((rank, fm.get("id", path.stem), fm, title, path))

    # Streamed, not materialised: only `auditor` and `status` are used here, but
    # every record carries the finding's whole body. resolved_records() would
    # decode all of them into memory (~50 MB at 10k records) to count two ints.
    # Still keyed by id so a re-resolved finding counts once, last line winning.
    for rid, (auditor, status) in _ledger_summary(root).items():
        counts = rows.setdefault(auditor, {"open": 0, "fixed": 0, "invalid": 0})
        if status in ("fixed", "invalid"):
            counts[status] += 1
        else:
            # Out-of-vocab ledger status has no column; surface it instead of
            # silently dropping it while `validate` still flags it.
            print(
                f"  WARNING  ledger: out-of-vocab status {status!r} for {rid}",
                file=sys.stderr,
            )

    totals = {"open": 0, "fixed": 0, "invalid": 0}
    table_rows: list[list[str]] = []
    for auditor in sorted(rows):
        c = rows[auditor]
        table_rows.append([auditor, str(c["open"]), str(c["fixed"]), str(c["invalid"])])
        for key in totals:
            totals[key] += c[key]
    table_rows.append(
        ["**total**", str(totals["open"]), str(totals["fixed"]), str(totals["invalid"])]
    )
    lines = [
        "# Audit Findings Index",
        "",
        _INDEX_SIGNATURE,
        "",
        "## Summary",
        "",
        *_render_table(["Auditor", "Open", "Fixed", "Invalid"], table_rows),
        "",
        "## Open findings",
        "",
    ]
    if open_findings:
        # audit-5c6e99aa: relative to the repository, never as the root was
        # spelled. The MCP server passes an absolute root and the CLI a relative
        # one, so the same store rendered two indexes and the absolute one wrote
        # the account's home path into a committed file. Ceiling: outside any
        # repository `_store_rel` falls back to the default store path.
        store = _store_rel(root)
        accepted = read_baseline(root)
        for _rank, fid, fm, title, path in sorted(open_findings, key=lambda x: (x[0], x[1])):
            rel = f"{store}/{path.relative_to(root).as_posix()}"
            # `—` for a finding filed before verification was recorded.
            verification = fm.get("verification") or "—"
            lines.append(
                f"- **{fm.get('severity', '?')}** [{fid}] {_md_text(title)} — "
                f"`{fm.get('area', '?')}` ({rel}) · {_md_text(verification)}"
                f"{' · baselined' if fid in accepted else ''}"
            )
    else:
        lines.append("(none)")
    return "\n".join(lines) + "\n"


def write_index(root: Path) -> Path:
    """Regenerate INDEX.md in place, safely against concurrent writers.

    INDEX.md is derived, never hand-edited, so this is the only way it changes.
    It is also the one file in the store with several writers at once, which is
    what the lock and the atomic replace below are for.
    """
    path = root / "INDEX.md"
    # Atomic like every other writer here: INDEX.md has three concurrent writers
    # (CLI, MCP server, PostToolUse hook), and a bare write_text truncates then
    # streams, so two builds interleave into one spliced file.
    with store_lock(root):
        # Managing the store's own review-hygiene mark rides along with the index
        # refresh that every mutating command already runs. Inside the lock, so
        # the store's symlink check has run before the first write to it
        # (security-3fbe26a3).
        ensure_store_gitattributes(root)
        _atomic_write(path, build_index(root))
    return path


# ── migration ─────────────────────────────────────────────────────────────────


def migrate_resolved(root: Path, dry_run: bool = False) -> tuple[int, int]:  # noqa: C901
    """Convert legacy <auditor>/resolved/*.md files into resolved.jsonl and
    delete the ones that were recorded. Idempotent: a byte-identical record
    already in the ledger is skipped, and its file is still removed.

    Legacy v1 ids are hand-assigned (`_LEGACY_ID`), so the same id genuinely
    recurs across auditor directories. A file whose id is already in the ledger
    with DIFFERENT content is a conflict, not a duplicate: it aborts the run
    rather than being deleted unrecorded.

    Every planned record is validated before the first append
    (migrations-0078af5d). The ledger is append-only and this deletes its
    sources, so a record `validate` rejects — a legacy `sec_001` id — used to
    leave a store the pre-commit hook blocks, recoverable only by hand-editing
    the ledger. It aborts instead, naming every rejection. So does a symlink among
    them, whose target would go into the ledger (security-3fbe26a3).

    The dry-run plan is printed after the store lock is released, so a reader
    that stops draining stdout cannot hold every writer out (reliability-244ecb0f).
    """
    files = sorted(root.glob("*/resolved/*.md"))
    with store_lock(root):
        existing = resolved_records(root)
        planned: list[tuple[Path, dict]] = []
        conflicts: list[str] = []
        deletable: list[Path] = []

        for path in files:
            _refuse_symlink(root, path)
            try:
                fm, title, body = parse_finding(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError) as e:
                raise FindingError(f"{path}: cannot read: {e}") from e
            fid = fm.get("id", path.stem)
            status = fm.get("status", "fixed")
            if status not in ("fixed", "invalid"):
                raise FindingError(f"{path}: unrecognised status {status!r}; want fixed|invalid")
            if "auditor" not in fm:
                fm["auditor"] = path.parent.parent.name
            resolved = fm.get("resolved", "") or fm.get("found", "")
            rec = _record_from_finding(fm, title, body, status, resolved or "1970-01-01", fid)
            if not resolved:
                # Mark the synthesised date so a reader can tell it from a real
                # one, and so later date arithmetic cannot silently trust it.
                rec["date_synthesised"] = True
            if not rec["found"]:
                # Legacy resolved files routinely omit `found`, which `validate`
                # requires. Normalised to the resolution date rather than rejected
                # (migrations-0078af5d): the finding cannot postdate its fix, so
                # that is the latest date it can have been found. Ceiling: the
                # true discovery date is lost, as it already was in the source.
                rec["found"] = rec["resolved"]
            if fid not in existing:
                planned.append((path, rec))
                # Record it now so a second file with the same legacy id later in
                # this same run is compared against it — not appended again, which
                # would shadow one finding and delete both source files.
                existing[fid] = rec
            elif _comparable(existing[fid]) != _comparable(rec):
                conflicts.append(
                    f"{path}: id {fid} already recorded (ledger or earlier in this run) "
                    "with different content"
                )
            else:
                deletable.append(path)

        if conflicts:
            raise FindingError(
                "refusing to delete unrecorded findings — resolve these manually:\n"
                + "\n".join(conflicts)
            )
        invalid = [e for path, rec in planned for e in validate_ledger_record(rec, path)]
        if invalid:
            raise FindingError(
                "refusing to migrate records `validate` would reject — fix the sources:\n"
                + "\n".join(invalid)
            )
        plan: list[str] = []
        if dry_run:
            plan = [f"WOULD APPEND {rec['id']} from {path}" for path, rec in planned]
            plan += [f"WOULD DELETE {p}" for p in [*(p for p, _ in planned), *deletable]]
        else:
            for _path, rec in planned:
                append_ledger(root, rec)
                existing[rec["id"]] = rec
            # Only now, with every record durably appended, remove the sources.
            for path in [*(p for p, _ in planned), *deletable]:
                path.unlink()
            for d in sorted(root.glob("*/resolved")):
                with contextlib.suppress(OSError):  # only removes an already-empty dir
                    d.rmdir()
    # reliability-244ecb0f: the plan is printed only once the lock is released.
    # Printed under it, `migrate-resolved --dry-run | less` held the store lock
    # for as long as the pager sat on a full pipe, blocking every other writer.
    for line in plan:
        print(line)
    return len(planned), len(planned) + len(deletable)


def _comparable(rec: dict) -> tuple:
    """The fields that decide whether two ledger records are the same finding."""
    return (rec.get("title", ""), rec.get("body", ""), rec.get("status", ""))


def _build_v1(
    root: Path,
    auditor: str,
    entry: dict[str, str],
    fields: dict[str, str],
    generated: str,
    src_name: str,
) -> tuple | None:
    """Render one parsed v1 finding as a plan item: ('open', id, path, content)
    or ('resolved', id, record). Writing is deferred to migrate_v1 so a mid-run
    duplicate cannot leave a half-written store."""
    if not entry:
        return None
    _check_auditor(auditor)
    status = entry["status"]
    fid = entry["id"]
    # An id outside both patterns (`N1`, which 1.x's own checker rejected too)
    # takes the native content id, derived as new_finding derives it; the v1 id
    # stays in the provenance so a reference to it can still be traced.
    renamed = ""
    if not (_LEGACY_ID.match(fid) or _HASH_ID.match(fid)):
        area = fields.get("Area", "") if status == "open" else ""
        renamed = f" as `{fid}`"
        fid = finding_id(auditor, redact(area).strip(), redact(entry["title"]).strip())
    if status == "open":
        fm = {
            "id": fid,
            "auditor": auditor,
            "severity": entry.get("severity", ""),
            "category": fields.get("Category", ""),
            "area": fields.get("Area", ""),
            "status": "open",
            "found": generated or "1970-01-01",
        }
        body = "\n\n".join(f"## {s}\n{fields.get(s, '').strip()}" for s in OPEN_SECTIONS)
        if renamed:
            body += f"\n\nMigrated from v1 `{src_name}`{renamed}."
        path = root / auditor / "open" / f"{fid}.md"
        # Redacted like new_finding's: a migrated v1 document is untrusted text
        # this tool did not author, and its Evidence sections quote real code.
        return ("open", fid, path, render_finding(fm, redact(entry["title"]), redact(body)))

    # migrations-0078af5d: v1 `Fixed:` is prose as often as a date ("in commit
    # abc1234"), and storing it verbatim wrote a resolved date `validate` rejects.
    # Take the first ISO date in it, else fall back as a missing one does. Only a
    # real calendar date counts (audit-e351bd48): `2026-13-45` is skipped, not kept.
    fixed = next(
        (
            m.group()
            for m in re.finditer(r"\d{4}-\d{2}-\d{2}", fields.get("Fixed", ""))
            if _is_date(m.group())
        ),
        "",
    )
    resolved = fixed or entry.get("pass_date", "") or generated or "1970-01-01"
    notes = fields.get("Notes", "").strip()
    body = f"## Resolution\n{notes}" if notes else "## Resolution\n(none recorded)"
    pass_bits = ", ".join(
        bit
        for bit in (
            f"Pass {entry['pass_n']}" if entry.get("pass_n") else "",
            entry.get("pass_date", ""),
        )
        if bit
    )
    provenance = f"Migrated from v1 `{src_name}`{renamed}" + (
        f" ({pass_bits})" if pass_bits else ""
    )
    body += f"\n\n{provenance}."
    rec = {
        "id": fid,
        "auditor": auditor,
        "severity": "",
        "category": "",
        "area": "",
        "status": status,
        "found": generated or "1970-01-01",
        "resolved": resolved,
        # Redacted here, not by _record_from_finding: this branch builds its
        # ledger record directly and migrate_v1 appends it as-is. `body` carries
        # the v1 document's `Notes:` field and `title` its heading, both
        # untrusted text this tool did not author.
        "title": redact(entry["title"]),
        "body": redact(body),
    }
    return ("resolved", fid, rec)


def migrate_v1(src: Path, root: Path, dry_run: bool = False) -> int:  # noqa: C901
    """Convert one v1 `*-findings.md` document into the store; return the count.

    Nothing is written until the whole plan is known to be writable: an id
    already open under any auditor (audit-c29fa56c) or already resolved aborts,
    and so does any planned file or record `validate` would reject
    (migrations-0078af5d). A migration that reported success used to leave a
    store the pre-commit hook blocks, with an ambiguous `resolve` target.

    A resolved entry whose legacy id is already in the ledger is skipped only
    when the ledger holds this same finding; a different one sharing the id
    aborts (migrations-84744122). The dry-run plan is printed after the store
    lock is released (reliability-244ecb0f).
    """
    text = src.read_text(encoding="utf-8")
    auditor = v1_auditor(src.name)
    generated = ""
    section = ""  # open | fixed | invalid
    severity = ""
    # "pass" here is a v1 audit pass (`### Pass 3 — 2026-01-02`), not a credential.
    pass_date = ""  # nosec B105
    pass_n = ""  # nosec B105
    entry: dict[str, str] = {}
    fields: dict[str, str] = {}
    last_field = ""
    # Whether the current finding's fields are list items. An unindented heading
    # cannot sit inside a list item, so after bullet fields `##`/`###` is structure;
    # after plain fields it stays field content (test_migrate_preserves_heading_...).
    bulleted = False
    fence = ""
    buffered: list[tuple] = []
    skipped: list[str] = []  # unrecognized sections holding no finding
    absorbed = ""  # an unrecognized section read as plain-form prose, until the next known one
    known_sections = {
        "open findings": "open",
        "fixed": "fixed",
        "invalid": "invalid",
        "summary": "",
    }

    def flush() -> None:
        nonlocal entry, fields, last_field, bulleted
        built = _build_v1(root, auditor, entry, fields, generated, src.name)
        if built:
            buffered.append(built)
        entry, fields, last_field, bulleted = {}, {}, "", False

    for line in text.splitlines():
        stripped = line.rstrip()
        if fence:
            # A fence inside a field value is content, not structure.
            if entry and last_field:
                fields[last_field] += "\n" + line
            if md_fences.closes(stripped, fence):
                fence = ""
            continue
        marker = md_fences.opener(stripped)
        if marker:
            fence = marker
            if entry and last_field:
                fields[last_field] += "\n" + line
            continue
        m = _V1_GENERATED.match(line)
        if m and not generated:
            generated = m.group(3)
            continue
        if line.startswith("## "):
            name = line[3:].strip().lower()
            if name in known_sections:
                flush()
                section = known_sections[name]
                absorbed = ""
                continue
            # After a finding's closing field the heading is a section too: taken as
            # prose, an agent's notes migrated as the finding's Fix with nothing said.
            # ponytail: a prose heading inside Fix itself now reads as a section —
            # skipped and named on stderr rather than kept; the visible direction.
            if not entry or bulleted or last_field in ("Fix", "Fixed", "Notes"):
                # A section the v1 format never had: an agent's notes, most often.
                # Skipped out loud; a finding inside one refuses the migration
                # below, so no finding is dropped for sitting under the wrong name.
                flush()
                section = f"?{name}"
                skipped.append(name)
                continue
            # else: an unrecognized '## ' heading inside a plain-form finding is
            # field content — fall through to the field-continuation handling below.
            # Remembered: if a finding follows, the heading was a section after all.
            absorbed = name
        elif section.startswith("?"):
            # Any `####`, readable or not: an unreadable one is still a finding, and
            # skipping it had the notice below claim the section held none.
            if line.startswith("#### "):
                raise FindingError(
                    f"unrecognized v1 section {section[1:]!r} in {src.name} holds a finding"
                )
            continue
        elif (
            line.startswith("### ")
            and not line.startswith("####")
            and (bulleted or not entry or _v1_group_heading(line, section))
        ):
            flush()
            # A group opens here (a plain-form finding reaches this branch only on a
            # severity or pass heading): a prose `##` read into the finding before
            # it says nothing about the findings under this heading.
            absorbed = ""
            if section == "open":
                severity = line[4:].strip().lower()
            else:
                m = _V1_PASS.match(line)
                pass_n = m.group(1) if m else ""
                pass_date = m.group(2) if m else ""
            continue
        m = _V1_FINDING.match(line)
        if m and section:
            if absorbed:
                # Taken as the prose of the finding before it, the heading would
                # file this finding under the known section above it instead.
                raise FindingError(
                    f"unrecognized v1 section {absorbed!r} in {src.name} holds a finding"
                )
            flush()
            entry = {
                "id": m.group(1),
                "title": m.group(2).strip(),
                "status": section if section != "open" else "open",
                "severity": severity if section == "open" else "",
                "pass_date": pass_date,
                "pass_n": pass_n,
            }
            continue
        if line.startswith("#### ") and section and (bulleted or not entry):
            # Where a finding heading can stand, one the pattern cannot read is a
            # finding: skipping it dropped the finding with nothing said.
            raise FindingError(f"unreadable v1 finding heading {line.strip()!r} in {src.name}")
        if entry:
            m = _V1_FIELD.match(line)
            allowed = (
                ("Category", "Area", "Problem", "Evidence", "Impact", "Fix")
                if entry["status"] == "open"
                else ("Fixed", "Notes")
            )
            if m and m.group(2) in allowed and m.group(2) not in fields:
                last_field = m.group(2)
                fields[last_field] = m.group(3)
                bulleted = bulleted or bool(m.group(1))
            elif m and m.group(1) and m.group(2) in allowed:
                # A repeated list-item field is a second value for that field, not
                # prose for whichever field happened to come before it.
                last_field = m.group(2)
                fields[last_field] += "\n\n" + m.group(3)
                bulleted = True
            elif last_field:
                # Blank lines and prose (even "Field:"-shaped) continue the open field.
                fields[last_field] += "\n" + line
    flush()
    for name in skipped:
        print(
            f"  NOTE  {src.name}: skipped section {name!r}, which holds no finding", file=sys.stderr
        )

    # Dry-run first: an in-run duplicate id must abort BEFORE any write, so a bad
    # source can never leave a half-migrated store behind.
    planned: dict[str, tuple] = {}
    for item in buffered:
        fid = item[1]
        if fid in planned:
            raise FindingError(f"duplicate id {fid} while migrating {src.name}")
        planned[fid] = item

    # Locked like migrate_resolved: the duplicate-id guards below read the ledger
    # and the open tree, then write. Without the lock a concurrent `resolve` can
    # land between the check and the write, leaving a finding both in the ledger
    # and open — a state `validate` rejects and no single command created.
    with store_lock(root):
        existing_resolved = resolved_records(root)
        to_write_files: list[tuple[Path, str]] = []
        to_append: list[dict] = []
        for fid, item in planned.items():
            if item[0] == "open":
                path, content = item[2], item[3]
                if fid in existing_resolved:
                    raise FindingError(f"duplicate id {fid} while migrating {src.name}")
                _refuse_symlink(root, path)
                if path.exists():
                    if path.read_text(encoding="utf-8") == content:
                        continue  # already migrated identically — re-running is a no-op
                    raise FindingError(f"duplicate id {fid} while migrating {src.name}")
                if list(root.glob(f"*/open/{fid}.md")):
                    # Open under another auditor: legacy ids recur across v1
                    # documents, and `validate` rejects the pair (audit-c29fa56c).
                    raise FindingError(f"duplicate id {fid} while migrating {src.name}")
                to_write_files.append((path, content))
            else:  # resolved
                if fid in existing_resolved:
                    # migrations-84744122: legacy ids recur across v1 documents, so
                    # an id already in the ledger is only a re-run when the record
                    # there is this finding. Skipping unconditionally dropped a
                    # different finding with a success exit, before its source was
                    # offered for deletion — the same collision migrate_resolved
                    # and the open branch above refuse.
                    prior = existing_resolved[fid]
                    if _comparable(prior) != _comparable(item[2]) or prior.get("auditor") != item[
                        2
                    ].get("auditor"):
                        raise FindingError(
                            f"duplicate id {fid} while migrating {src.name}: "
                            "already resolved with different content"
                        )
                    continue  # already in the ledger — idempotent re-run
                if list(root.glob(f"*/open/{fid}.md")):
                    raise FindingError(f"duplicate id {fid} while migrating {src.name}")
                to_append.append(item[2])

        invalid = [e for path, content in to_write_files for e in validate_file(path, content)]
        invalid += [e for rec in to_append for e in validate_ledger_record(rec, src)]
        if invalid:
            raise FindingError(
                f"refusing to migrate {src.name}: `validate` would reject the result:\n"
                + "\n".join(invalid)
            )
        plan: list[str] = []
        if dry_run:
            plan = [f"WOULD WRITE {path}" for path, _content in to_write_files]
            plan += [f"WOULD APPEND {rec['id']}" for rec in to_append]
        else:
            for path, content in to_write_files:
                path.parent.mkdir(parents=True, exist_ok=True)
                # Atomic like every other writer here: a bare write_text truncates,
                # and an interrupted migration would leave a partial file that the
                # idempotence check above then reports as a misleading "duplicate id".
                _atomic_write(path, content)
            for rec in to_append:
                append_ledger(root, rec)
    # Outside the lock, like migrate_resolved's plan (reliability-244ecb0f).
    for line in plan:
        print(line)
    return len(to_write_files) + len(to_append)


def baselined_line(count: int, shown: bool, option: str) -> str:
    """What a listing says of its baselined findings; `option` is how its reader asks for them."""
    if shown:
        return f"{count} baselined finding(s); each one listed is marked"
    return f"{count} baselined finding(s) not shown ({option} lists them)"


def gather_findings(
    root: Path,
    *,
    auditor: str = "",
    status: str = "",
    severity: str = "",
    include_baseline: bool = False,
    limit: int | None = None,
    baselined: list[str] | None = None,
) -> list[dict]:
    """Open findings + resolved ledger as normalized rows, filtered.

    The single listing primitive behind both the CLI ``list`` command and the MCP
    ``np_list_findings`` tool, so the two cannot drift on which filters exist or
    how they behave.

    An open finding in the release-gate baseline is left out, or with
    `include_baseline` is a row with a true `baselined`, a key no other row has. A
    resolved one is history rather than waived debt, so it is listed whether or not
    its id is still in the baseline. `baselined` takes the ids of the baselined
    findings that match the filters, for a caller that says how many there are.

    Read paths take no store lock. During a concurrent ``resolve``'s brief
    append-then-unlink window a finding can appear as both an open file and a
    ledger record, so ``list`` may transiently show it twice; this is
    self-clearing (the unlink closes the window) and lossless — writers are
    serialized under the store lock.
    """
    rows: list[dict] = []
    if status in ("", "open"):
        accepted = read_baseline(root)
        for path, fm, title in iter_open(root):
            fid = fm.get("id", path.stem)
            rows.append(
                {
                    "id": fid,
                    "status": "open",
                    "auditor": fm.get("auditor", ""),
                    "severity": fm.get("severity", ""),
                    "area": fm.get("area", ""),
                    # Carried so `export` can place a SARIF result on the line
                    # the evidence was actually read at. `area` is free text by
                    # design — a file, a directory, a glob, a subsystem name —
                    # so a SARIF artifact URI derived from it often resolves to
                    # nothing in the repository, and a code-scanning consumer
                    # drops such a result rather than showing it imprecisely.
                    "location": fm.get("location", ""),
                    # "" for a finding filed before the key existed, never a guess.
                    "verification": fm.get("verification", ""),
                    "title": title,
                    **({"baselined": True} if fid in accepted else {}),
                }
            )
    if status in ("", "fixed", "invalid"):
        for rec in sorted(resolved_records(root).values(), key=lambda r: r.get("id", "")):
            if status and rec.get("status") != status:
                continue
            rows.append(
                {
                    "id": rec.get("id", ""),
                    "status": rec.get("status", ""),
                    "auditor": rec.get("auditor", ""),
                    "severity": rec.get("severity") or "",
                    "area": rec.get("area", ""),
                    # `extra` as the fallback, and in practice the only source:
                    # `location` is not in `_KNOWN_FM`, so `_record_from_finding`
                    # files it under `extra` — reading the top level alone
                    # exported an empty location for every resolved finding that
                    # recorded one. `show_finding` already restores it from
                    # there. Both spellings are read so a ledger written either
                    # way resolves.
                    "location": rec.get("location") or (rec.get("extra") or {}).get("location", ""),
                    "verification": (rec.get("extra") or {}).get("verification", ""),
                    "title": rec.get("title", ""),
                }
            )
    rows = [r for r in rows if auditor in ("", r["auditor"]) and severity in ("", r["severity"])]
    if baselined is not None:
        baselined.extend(r["id"] for r in rows if "baselined" in r)
    if not include_baseline:
        rows = [r for r in rows if "baselined" not in r]
    if limit is not None:
        rows = rows[: max(0, int(limit))]
    return rows


def _index_after(root: Path) -> int:
    """Write the index after a change to the store: the exit code of the command that made it.

    The change is on the disk by then. A traceback hides that, and a caller who repeats the
    command changes the store twice or is refused.
    """
    try:
        write_index(root)
    except (FindingError, OSError) as e:
        print(
            f"ERROR  {e}\n"
            "The change is stored, so do not repeat it. INDEX.md is out of date: repair the "
            f"cause above, then run `findings.py index --root {root}`.",
            file=sys.stderr,
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_root(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--root",
            type=Path,
            default=DEFAULT_ROOT,
            help=(
                f"the findings store directory, not the repository "
                f"(default: {DEFAULT_ROOT}); pointing this at a project root is "
                f"refused"
            ),
        )

    p_new = sub.add_parser("new", help="create an open finding")
    add_root(p_new)
    p_new.add_argument("--auditor", required=True, help="the filing command's own name")
    p_new.add_argument(
        "--severity", required=True, choices=SEVERITIES, help="risk level, not preference"
    )
    p_new.add_argument("--category", required=True, choices=CATEGORIES, help="finding category")
    p_new.add_argument("--area", required=True, help="the file, directory or subsystem")
    p_new.add_argument("--body", default="", help="markdown body; '-' reads stdin")
    p_new.add_argument(
        "--location",
        default="",
        help="provenance as path:LINE or path:START-END; a fingerprint of that "
        "source is recorded so reverify can skip the finding while it is unchanged",
    )
    p_new.add_argument(
        "--ref",
        action="append",
        default=[],
        help="a further anchor as path:LINE or path:START-END, fingerprinted like "
        "--location; repeat for each",
    )
    p_new.add_argument(
        "--verification",
        choices=VERIFICATION,
        default="unverified",
        help="'verified' needs a fingerprinted --location or --ref (default: unverified)",
    )
    # docs-318027e3: the one route that removes a ledger record said only "overwrite".
    over = p_new.add_mutually_exclusive_group()
    over.add_argument(
        "--force",
        action="store_true",
        help="overwrite an existing open finding, which keeps its date and any key added by "
        "hand, or re-open a resolved one (removes its resolved.jsonl record) and take it "
        "out of the baseline",
    )
    over.add_argument(
        "--if-sha256",
        metavar="SUM",
        help="as --force, and only over an open finding whose file has this SHA-256; "
        "without --body its text stays",
    )
    p_new.add_argument("title", help="one-line finding title; part of the content-hashed id")

    p_res = sub.add_parser("resolve", help="mark a finding fixed/invalid")
    add_root(p_res)
    p_res.add_argument("id", help="the finding id to resolve")
    p_res.add_argument(
        "--status",
        required=True,
        choices=("fixed", "invalid"),
        help="fixed: the defect is gone; invalid: the finding was wrong",
    )
    p_res.add_argument("--notes", required=True, help="what changed, or why it was invalid")
    p_res.add_argument("--date", default=None, help="ISO date to record instead of today")
    over = p_res.add_mutually_exclusive_group()
    over.add_argument("--force", action="store_true", help="re-resolve an already-resolved finding")
    over.add_argument(
        "--if-sha256",
        metavar="SUM",
        help="refuse a finding whose file has another SHA-256: it is not the one that was read",
    )

    p_list = sub.add_parser("list", help="list findings")
    add_root(p_list)
    p_list.add_argument("--auditor", default=None, help="only findings under this auditor key")
    p_list.add_argument(
        "--status", default=None, choices=STATUSES, help="only findings in this state"
    )
    # choices, like --status above and `new --severity`: gather_findings filters on
    # exact equality, so an unconstrained typo matches nothing and exits 0 printing
    # nothing — indistinguishable from a clean store to a gate that reads the output.
    p_list.add_argument(
        "--severity", default=None, choices=SEVERITIES, help="only findings of this severity"
    )
    p_list.add_argument(
        "--include-baseline",
        action="store_true",
        help="also give the open findings in the release-gate baseline, each marked "
        "(default: left out)",
    )

    p_exp = sub.add_parser("export", help="render the store as SARIF, JSON or JUnit XML")
    add_root(p_exp)
    # No `choices=`: it would have to read `findings_export.FORMATS` here, and
    # this parser is built on *every* invocation — so `findings.py validate`,
    # which the PostToolUse hook shells out to on every findings edit, would
    # import the renderer to populate a subcommand it is not running. The
    # accepted set is validated in the export branch instead, by
    # `findings_export.export`, whose error names it.
    p_exp.add_argument(
        "--format", required=True, metavar="{sarif,json,junit}", help="output format"
    )
    p_exp.add_argument("--auditor", default=None, help="only findings under this auditor key")
    p_exp.add_argument(
        "--severity", default=None, choices=SEVERITIES, help="only findings of this severity"
    )
    p_exp.add_argument(
        "--include-baseline",
        action="store_true",
        help="also give the open findings in the release-gate baseline, each marked "
        "(default: left out)",
    )

    p_rc = sub.add_parser("recheck", help="re-fingerprint every open finding's recorded location")
    add_root(p_rc)
    p_rc.add_argument("--json", action="store_true", help="emit rows as JSON")

    p_show = sub.add_parser("show", help="print one finding (open file or resolved ledger)")
    add_root(p_show)
    p_show.add_argument("id", help="the finding id to print")

    p_val = sub.add_parser("validate", help="validate the store or given files")
    add_root(p_val)
    p_val.add_argument(
        "paths", nargs="*", type=Path, help="finding files to check; default: the whole store"
    )

    p_idx = sub.add_parser("index", help="regenerate INDEX.md")
    add_root(p_idx)

    p_base = sub.add_parser(
        "baseline", help="snapshot open findings as an accepted release-gate baseline"
    )
    add_root(p_base)
    p_base.add_argument("--clear", action="store_true", help="remove the baseline")
    p_base.add_argument(
        "--force", action="store_true", help="overwrite an existing baseline (review the diff)"
    )
    p_base.add_argument(
        "--remove", metavar="ID", help="take one finding out of the baseline; the others stay"
    )

    # --dry-run on both: these are the only bulk store rewrites, and one of them
    # deletes its sources, so the first run must not also be the only run.
    p_mig = sub.add_parser("migrate", help="convert v1 *-findings.md files")
    add_root(p_mig)
    p_mig.add_argument(
        "sources", nargs="+", type=Path, help="v1 docs/audit/*-findings.md files to convert"
    )
    p_mig.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")

    p_mr = sub.add_parser(
        "migrate-resolved", help="convert legacy resolved/*.md files into resolved.jsonl"
    )
    add_root(p_mr)
    p_mr.add_argument("--dry-run", action="store_true", help="print the plan, change nothing")

    args = parser.parse_args(argv)

    if args.cmd == "baseline" and args.remove is not None and (args.clear or args.force):
        p_base.error("--remove cannot be combined with --clear or --force")

    given_id = args.id if args.cmd in ("show", "resolve") else getattr(args, "remove", None)
    if given_id is not None:
        # contract-c3333311: a malformed id is a wrong invocation, which the
        # docstring's exit contract answers with 2 — retrying with corrected
        # arguments is the right move, and exit 1 told the caller it was not.
        try:
            _check_id(given_id)
        except FindingError as e:
            print(f"ERROR  {e}", file=sys.stderr)
            return 2

    # audit-3652ec5c: an invalid --auditor, a malformed --date and a blank title
    # or area are the same class of wrong invocation as a malformed id, and they
    # exited 1 — telling the caller the store or environment failed rather than
    # that a corrected retry would succeed. The functions raise the same errors
    # for API callers; the CLI answers them here with 2, before any store access.
    # A multi-line title or area is the same class (audit-8effe9aa): the refusal
    # lived only in render_finding, whose FindingError the `new` branch maps to 1.
    try:
        if args.cmd == "new":
            _check_auditor(args.auditor)
            _check_not_blank(title=args.title, area=args.area)
            for name, value in (("title", args.title), ("area", args.area)):
                if _multiline(value):
                    raise FindingError(f"{name} must be single-line")
        if args.cmd == "resolve" and args.date is not None:
            _check_date(args.date)
    except FindingError as e:
        print(f"ERROR  {e}", file=sys.stderr)
        return 2

    if args.cmd == "new":
        body = sys.stdin.read() if args.body == "-" else args.body
        try:
            path = new_finding(
                args.root,
                args.auditor,
                args.severity,
                args.category,
                args.area,
                args.title,
                body,
                force=args.force,
                if_sha256=args.if_sha256,
                location=args.location,
                verification=args.verification,
                refs=args.ref,
            )
        except FindingError as e:
            print(f"ERROR  {e}", file=sys.stderr)
            return 1
        # INDEX.md is generated from the store, and `mise run check`/CI fail when the
        # two drift. mcp_server.py regenerates after every mutation; the CLI must
        # too, or the documented way to close a finding leaves a red build. After the
        # path: the finding is filed, whatever becomes of the index.
        print(path)
        code = _index_after(args.root)
        for line in overlapping_open_findings(
            args.root, args.auditor, args.area, path, args.location
        ):
            print(line, file=sys.stderr)
        return code

    if args.cmd == "resolve":
        try:
            path = resolve_finding(
                args.root,
                args.id,
                args.status,
                args.notes,
                args.date,
                force=args.force,
                if_sha256=args.if_sha256,
            )
        except FindingError as e:
            print(f"ERROR  {e}", file=sys.stderr)
            return 1
        print(path)
        return _index_after(args.root)

    if args.cmd == "recheck":
        rows = recheck_locations(args.root)
        if args.json:
            print(json.dumps(rows, separators=(",", ":")))
        else:
            for row in rows:
                print(f"{row['id']:<24} {row['state']:<16} {row['location'] or '-'}")
            counts: dict[str, int] = {}
            for row in rows:
                counts[row["state"]] = counts.get(row["state"], 0) + 1
            print(f"{len(rows)} open; " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
        return 0

    if args.cmd == "export":
        rows = gather_findings(
            args.root,
            auditor=args.auditor or "",
            severity=args.severity or "",
            include_baseline=args.include_baseline,
        )
        # Imported here, not at module scope and not at parser-build time. This
        # module is the store's read/write core — `mcp_server` imports it as a
        # library and the PostToolUse hook shells out to it — while
        # `findings_export` is an output renderer over its row shape. Pointing
        # the core at its own adapter made every one of those callers pay for
        # the renderer and fail without it. This branch is the only place that
        # renders anything.
        import findings_export

        # No store lock and no write: export is a pure read, so it is safe to run
        # at any point in a run, including from a CI step that must not mutate
        # the working tree it is reporting on.
        try:
            print(findings_export.export(rows, args.format, _project_in_repository(args.root)))
        except findings_export.ExportError as e:
            # Exit 2: an unsupported --format is a usage error, and `export`'s
            # own message names the accepted set — which is why dropping
            # argparse's `choices=` costs the caller nothing.
            print(f"ERROR  {e}", file=sys.stderr)
            return 2
        return 0

    if args.cmd == "list":
        baselined: list[str] = []
        rows = gather_findings(
            args.root,
            auditor=args.auditor or "",
            status=args.status or "",
            severity=args.severity or "",
            include_baseline=args.include_baseline,
            baselined=baselined,
        )

        def show(r: dict) -> None:
            # A column of its own, ahead of the title: a title could imitate a mark beside it.
            mark = f"{'baselined' if 'baselined' in r else '-':9} " if args.include_baseline else ""
            print(f"{r['id']:24} {r['status']:8} {r['severity'] or '-':9} {mark}{r['title']}")

        for r in rows:
            if r["status"] == "open":
                show(r)
        if baselined:
            print(baselined_line(len(baselined), args.include_baseline, "--include-baseline"))
        for r in rows:
            if r["status"] != "open":
                show(r)
        return 0

    if args.cmd == "show":
        try:
            print(show_finding(args.root, args.id), end="")
        except FindingError as e:
            print(f"ERROR  {e}", file=sys.stderr)
            return 1
        return 0

    if args.cmd == "validate":
        if args.paths:
            errors = [e for p in args.paths for e in validate_file(p)]
        elif args.root.exists():
            errors = validate_store(args.root)
        else:
            print(f"OK  {args.root} not found; nothing to check.")
            return 0
        if not args.paths:
            warn = check_review_hygiene(args.root)
            if warn:
                print(f"  WARNING  {warn}")
        for e in errors:
            print(f"  ERROR  {e}")
        if errors:
            print(f"\n{len(errors)} error(s) in findings store.")
            return 1
        print("OK  findings store consistent.")
        return 0

    if args.cmd == "index":
        try:
            print(write_index(args.root))
        except FindingError as e:
            # A store refused for a symlink (security-3fbe26a3) is a failed
            # operation, reported rather than raised as a traceback.
            print(f"ERROR  {e}", file=sys.stderr)
            return 1
        return 0

    if args.cmd == "baseline":
        if args.clear:
            try:
                cleared = clear_baseline(args.root)
            except FindingError as e:
                print(f"ERROR  {e}", file=sys.stderr)
                return 1
            print("baseline cleared" if cleared else "no baseline to clear")
            return _index_after(args.root) if cleared else 0
        if args.remove is not None:
            try:
                removed = remove_from_baseline(args.root, args.remove)
            except FindingError as e:
                print(f"ERROR  {e}", file=sys.stderr)
                return 1
            if not removed:
                print(
                    f"ERROR  {args.remove} is not in {baseline_path(args.root)}; nothing changed",
                    file=sys.stderr,
                )
                return 1
            print(f"{baseline_path(args.root)}: {args.remove} is no longer baselined")
            return _index_after(args.root)
        if baseline_path(args.root).exists() and not args.force:
            print(
                f"ERROR  {baseline_path(args.root)} already exists; re-baselining can absorb "
                "findings filed since. Use --clear first, or --force after reviewing the diff.",
                file=sys.stderr,
            )
            return 1
        open_ids = sorted(fm.get("id", path.stem) for path, fm, _ in iter_open(args.root))
        try:
            out = write_baseline(args.root, open_ids, _today())
        except FindingError as e:
            print(f"ERROR  {e}", file=sys.stderr)
            return 1
        print(f"{out}: baselined {len(open_ids)} open finding(s)")
        return _index_after(args.root)

    if args.cmd == "migrate":
        total = 0
        for src in args.sources:
            try:
                n = migrate_v1(src, args.root, dry_run=args.dry_run)
            except (FindingError, OSError, UnicodeDecodeError) as e:
                print(f"ERROR  {src}: {e}", file=sys.stderr)
                return 1
            print(f"{src}: {'would migrate' if args.dry_run else 'migrated'} {n} finding(s)")
            total += n
        if args.dry_run:
            print(f"dry run: would migrate {total} finding(s) in total")
            return 0
        print(f"total: {total}")
        return _index_after(args.root)

    if args.cmd == "migrate-resolved":
        try:
            appended, total = migrate_resolved(args.root, dry_run=args.dry_run)
        except (FindingError, OSError, UnicodeDecodeError) as e:
            print(f"ERROR  {e}", file=sys.stderr)
            return 1
        if args.dry_run:
            print(f"dry run: would migrate {appended} finding(s), remove {total} file(s)")
            return 0
        print(
            f"migrated {appended} resolved finding(s) into {ledger_path(args.root)} "
            f"({total} file(s) removed)"
        )
        return _index_after(args.root)

    return 2  # pragma: no cover


if __name__ == "__main__":
    sys.exit(main())
