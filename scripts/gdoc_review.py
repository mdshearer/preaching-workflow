#!/usr/bin/env python3
"""Read-only review brief for a reflection's Google Doc.

The Doc is the *collaboration* surface (Notion, if you use it, is the
composition surface — see CLAUDE.md § "Notion as collaboration surface" and
the note above it on why a second copy of the talk tends to end up in a Doc
once more than one person is giving feedback). This script is the
read-and-discuss pass that sits before any of that feedback is folded back
into the repo.

It writes NOTHING: not to the Doc, not to the repo, not to the manifest. You
read the brief, rule on each comment in conversation, then apply changes
deliberately.

WHY IT TALKS TO THE DRIVE API DIRECTLY, NOT A GOOGLE CLIENT LIBRARY
--------------------------------------------------------------------
A raw REST call keeps this dependency-light (just `requests`) and returns real
JSON in one call: full anchor text, replies inline, resolved flags. Auth is a
one-time setup — see `gdoc_auth_setup.py` and the CLAUDE.md section on it —
after which a refresh token lives in ~/.config/gdoc-review/credentials.json
and this script never needs a browser again.

ORDERING: DOCUMENT ORDER, NOT DATE ORDER
----------------------------------------
Comments come back newest-first, which is useless for review — you want them
in the order a listener meets them. Each comment is located by its anchor
text in the body and reported in document order, grouped under the nearest
preceding heading.

Crucially, nothing here stores a beat *number*. Beats get renumbered whenever
one is inserted mid-draft. Position is derived fresh on every run; identity
lives in the anchor text. So renumbering cannot invalidate a review brief.

ORPHANED ANCHORS
----------------
The one thing renumbering's cousin — rewriting — does break: if the sentence
a comment was anchored to has since been edited away, the anchor no longer
matches the body. Those are reported in an explicit ORPHANED section rather
than silently dropped or mis-placed, because a comment on text you have
already rewritten is usually either already handled or newly important, and
you cannot tell which without seeing it.

Usage:
    python3 scripts/gdoc_review.py [folder] [--doc <id|url>] [--against talk-script.md]
                                   [--out review-YYYY-MM-DD.md] [--include-resolved]
                                   [--author NAME] [--context N]
"""
from __future__ import annotations

import argparse
import datetime as _dt
import difflib
import html
import json
import os
import re
import sys
from pathlib import Path

try:
    import requests
except ImportError:  # pragma: no cover
    sys.exit("requests is required:  python3 -m pip install requests certifi")

MANIFEST_NAME = ".gdoc-sync.json"
DEFAULT_CREDENTIALS_PATH = Path.home() / ".config" / "gdoc-review" / "credentials.json"

DRIVE_COMMENTS = "https://www.googleapis.com/drive/v3/files/{doc}/comments"
DOCS_GET = "https://docs.googleapis.com/v1/documents/{doc}"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"

# Comment fields we need. "*" would work but is enormous; name them so a schema
# change surfaces as a missing key rather than a silent behaviour change.
COMMENT_FIELDS = (
    "nextPageToken,comments(id,author(displayName),content,createdTime,"
    "modifiedTime,resolved,deleted,quotedFileContent(value),"
    "replies(author(displayName),content,createdTime,deleted))"
)


# --------------------------------------------------------------------------
# auth
# --------------------------------------------------------------------------

def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        sys.exit(
            f"No Google credentials at {path}.\n"
            "Run the one-time setup first:\n"
            "  python3 scripts/gdoc_auth_setup.py --client-id <id> --client-secret <secret>\n"
            "(see CLAUDE.md for how to get a client id/secret from Google Cloud Console)"
        )
    except json.JSONDecodeError as e:
        sys.exit(f"Malformed JSON in {path}: {e}")


def get_access_token(credentials_path: Path | None = None) -> str:
    """Mint a short-lived access token from the stored refresh token.

    Credentials can come from three places, in order: explicit environment
    variables (handy for CI or a shared machine), then the credentials file
    written by gdoc_auth_setup.py. Nothing is printed or returned except the
    access token itself, which is never logged.
    """
    client_id = os.environ.get("GDOC_CLIENT_ID")
    client_secret = os.environ.get("GDOC_CLIENT_SECRET")
    refresh_token = os.environ.get("GDOC_REFRESH_TOKEN")

    if not (client_id and client_secret and refresh_token):
        path = credentials_path or DEFAULT_CREDENTIALS_PATH
        creds = _read_json(path)
        client_id = client_id or creds.get("client_id")
        client_secret = client_secret or creds.get("client_secret")
        refresh_token = refresh_token or creds.get("refresh_token")

    if not (client_id and client_secret and refresh_token):
        sys.exit(
            "Incomplete Google credentials. Re-run gdoc_auth_setup.py, or set "
            "GDOC_CLIENT_ID / GDOC_CLIENT_SECRET / GDOC_REFRESH_TOKEN."
        )

    r = requests.post(TOKEN_ENDPOINT, timeout=30, data={
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    })
    if r.status_code != 200:
        # Deliberately does not echo the response body — it can contain the
        # client_secret back in an error envelope.
        sys.exit(
            f"Token refresh failed (HTTP {r.status_code}). The stored Google "
            "credential is probably expired or revoked; rerun gdoc_auth_setup.py."
        )
    return r.json()["access_token"]


# --------------------------------------------------------------------------
# manifest — which Doc belongs to this reflection
# --------------------------------------------------------------------------

def resolve_doc(folder: Path, override: str | None) -> tuple[str, str]:
    """Return (document_id, where_it_came_from).

    Precedence: --doc, then the folder's own manifest. There is deliberately NO
    global default: a bare run in the wrong folder must fail loudly rather than
    guess which Doc you meant. A read-only script cannot clobber anything, but
    the habit of "the default won" is the thing worth not learning the hard way.
    """
    if override:
        return override, "--doc"
    manifest = folder / MANIFEST_NAME
    if manifest.exists():
        data = _read_json(manifest)
        doc = data.get("document_id")
        if doc:
            return doc, f"{MANIFEST_NAME}"
    sys.exit(
        f"No Google Doc known for {folder}.\n"
        f"Pass --doc <id> once; write it to {folder/MANIFEST_NAME} to make it stick:\n"
        f'  {{"document_id": "<id>"}}'
    )


def extract_doc_id(raw: str) -> str:
    """Accept a bare id or a full Docs URL."""
    m = re.search(r"/document/d/([A-Za-z0-9_-]+)", raw)
    return m.group(1) if m else raw


# --------------------------------------------------------------------------
# fetch
# --------------------------------------------------------------------------

def fetch_comments(token: str, doc: str) -> list[dict]:
    """All comments, oldest page first, following pagination."""
    out: list[dict] = []
    page = None
    while True:
        params = {"fields": COMMENT_FIELDS, "pageSize": 100, "includeDeleted": "false"}
        if page:
            params["pageToken"] = page
        r = requests.get(
            DRIVE_COMMENTS.format(doc=doc),
            headers={"Authorization": f"Bearer {token}"},
            params=params, timeout=60,
        )
        if r.status_code == 404:
            sys.exit(f"Doc {doc} not found, or this Google account cannot see it.")
        if r.status_code != 200:
            sys.exit(f"Drive comments API returned HTTP {r.status_code}: {r.text[:300]}")
        data = r.json()
        out.extend(data.get("comments") or [])
        page = data.get("nextPageToken")
        if not page:
            return out


def fetch_body(token: str, doc: str) -> tuple[str, list[tuple[int, str]]]:
    """Return (plain_text, headings) where headings is [(offset, text), ...].

    The plain text is assembled the same way for every run so anchor offsets are
    stable within a run. Headings let each comment be reported under the section
    it lands in without the script needing to know anything about beats.
    """
    r = requests.get(
        DOCS_GET.format(doc=doc),
        headers={"Authorization": f"Bearer {token}"},
        params={"fields": "body(content(paragraph(elements(textRun(content)),paragraphStyle(namedStyleType))))"},
        timeout=60,
    )
    if r.status_code != 200:
        sys.exit(f"Docs API returned HTTP {r.status_code}: {r.text[:300]}")
    doc_json = r.json()

    parts: list[str] = []
    headings: list[tuple[int, str]] = []
    offset = 0
    for el in (doc_json.get("body") or {}).get("content") or []:
        para = el.get("paragraph")
        if not para:
            continue
        text = "".join(
            (e.get("textRun") or {}).get("content", "")
            for e in para.get("elements") or []
        )
        style = (para.get("paragraphStyle") or {}).get("namedStyleType", "")
        if style.startswith("HEADING") or style == "TITLE":
            stripped = text.strip()
            if stripped:
                headings.append((offset, stripped))
        parts.append(text)
        offset += len(text)
    return "".join(parts), headings


# --------------------------------------------------------------------------
# locating comments in the body
# --------------------------------------------------------------------------

def normalise(s: str) -> str:
    """Anchors and body must be compared on the same footing.

    Google returns anchor text HTML-escaped (&#39;) while the Docs API returns
    real characters, and both are littered with non-breaking spaces and smart
    quotes that differ between the two surfaces. Without this, roughly a third of
    anchors fail to match and get wrongly reported as orphaned.
    """
    s = html.unescape(s)
    s = s.replace(" ", " ").replace("​", "")
    s = s.replace("‘", "'").replace("’", "'")
    s = s.replace("“", '"').replace("”", '"')
    s = s.replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", s).strip()


def locate(anchor: str, body_norm: str) -> int:
    """Offset of `anchor` in the normalised body, or -1.

    Falls back to the anchor's first line, then its opening words: Google stores
    the anchor as it was when the comment was made, so a later edit *inside* the
    anchored range breaks an exact match while the comment is still meaningfully
    attached to that spot.
    """
    a = normalise(anchor)
    if not a:
        return -1
    i = body_norm.find(a)
    if i >= 0:
        return i
    first_line = a.split("\n")[0].strip()
    if len(first_line) >= 12:
        i = body_norm.find(first_line)
        if i >= 0:
            return i
    words = a.split()
    for n in (12, 8, 5):
        if len(words) >= n:
            probe = " ".join(words[:n])
            i = body_norm.find(probe)
            if i >= 0:
                return i
    return -1


def heading_for(offset: int, headings: list[tuple[int, str]]) -> str:
    """Nearest heading at or before `offset`."""
    current = "(before the first heading)"
    for pos, text in headings:
        if pos <= offset:
            current = text
        else:
            break
    return current


def build_records(comments: list[dict], body: str,
                  headings: list[tuple[int, str]]) -> tuple[list[dict], list[dict]]:
    """Split comments into (placed, orphaned); placed are in document order."""
    body_norm = normalise(body)
    # Headings were collected against raw offsets; re-locate them in the
    # normalised body so they share a coordinate system with the anchors.
    norm_headings: list[tuple[int, str]] = []
    for _, text in headings:
        i = body_norm.find(normalise(text))
        if i >= 0:
            norm_headings.append((i, text))
    norm_headings.sort()

    placed, orphaned = [], []
    for c in comments:
        if c.get("deleted"):
            continue
        anchor = ((c.get("quotedFileContent") or {}).get("value") or "")
        pos = locate(anchor, body_norm) if anchor else -1
        rec = {
            "id": c.get("id", ""),
            "author": (c.get("author") or {}).get("displayName", "(unknown)"),
            "created": (c.get("createdTime") or "")[:10],
            "resolved": bool(c.get("resolved")),
            "anchor": normalise(anchor),
            "content": (c.get("content") or "").strip(),
            "replies": [
                {
                    "author": (r.get("author") or {}).get("displayName", "(unknown)"),
                    "created": (r.get("createdTime") or "")[:10],
                    "content": (r.get("content") or "").strip(),
                }
                for r in (c.get("replies") or []) if not r.get("deleted")
            ],
            "pos": pos,
            "section": heading_for(pos, norm_headings) if pos >= 0 else "",
        }
        (placed if pos >= 0 else orphaned).append(rec)

    placed.sort(key=lambda r: r["pos"])
    orphaned.sort(key=lambda r: r["created"])
    return placed, orphaned


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------

def _fmt_comment(r: dict, n: int) -> list[str]:
    flag = " **[RESOLVED]**" if r["resolved"] else ""
    out = [f"#### {n}. {r['author']} · {r['created']}{flag}"]
    if r["anchor"]:
        a = r["anchor"]
        if len(a) > 300:
            a = a[:300].rstrip() + " …"
        out += ["", f"> {a}"]
    out += ["", r["content"] or "*(empty comment)*"]
    for rep in r["replies"]:
        body = rep["content"] or "*(empty reply)*"
        out += ["", f"  ↳ **{rep['author']}** ({rep['created']}): {body}"]
    out += ["", f"`{r['id']}`", ""]
    return out


def render(doc_id: str, folder: Path, placed: list[dict], orphaned: list[dict],
           counts: dict, diff_lines: list[str] | None) -> str:
    today = _dt.date.today().isoformat()
    L: list[str] = [
        f"# Doc review — {folder.name}",
        "",
        f"*Generated {today} · read-only · nothing was written to the Doc, the repo, or the manifest.*",
        "",
        f"Doc: `{doc_id}`  ",
        f"https://docs.google.com/document/d/{doc_id}/edit",
        "",
        "| | |",
        "|---|---|",
        f"| Comments shown | {len(placed) + len(orphaned)} |",
        f"| Placed in the text | {len(placed)} |",
        f"| Orphaned (anchor no longer in the Doc) | {len(orphaned)} |",
        f"| Resolved (hidden unless --include-resolved) | {counts['resolved']} |",
        f"| Unresolved | {counts['unresolved']} |",
        f"| With replies | {counts['with_replies']} |",
        "",
        "Comments are in **document order** — the order a listener meets them — "
        "not the order they were written. No beat numbers are stored anywhere in "
        "this brief; position is derived fresh each run, so inserting or moving a "
        "beat cannot invalidate it.",
        "",
        "---",
        "",
        "## Comments, in document order",
        "",
    ]

    if not placed:
        L += ["*(none)*", ""]
    else:
        current = None
        n = 0
        for r in placed:
            if r["section"] != current:
                current = r["section"]
                L += [f"### § {current}", ""]
            n += 1
            L += _fmt_comment(r, n)

    if orphaned:
        L += [
            "---",
            "",
            "## Orphaned anchors",
            "",
            "The text these were attached to is no longer in the Doc — it has been "
            "rewritten or cut since the comment was made. That usually means either "
            "*already handled* or *newly important*, and the two are indistinguishable "
            "from here, so they are surfaced rather than dropped.",
            "",
        ]
        for i, r in enumerate(orphaned, 1):
            L += _fmt_comment(r, i)

    if diff_lines is not None:
        L += ["---", "", "## Doc vs repo", ""]
        if not diff_lines:
            L += ["The Doc body and the repo file match — nothing to fold back.", ""]
        else:
            L += [
                "Unified diff, repo as the *before*:",
                "",
                "- `-` present in the REPO, not in the Doc (edited away on the Doc)",
                "- `+` present in the DOC, not in the repo (an edit to fold back)",
                "",
                "```diff",
                *[l.rstrip("\n") for l in diff_lines],
                "```",
                "",
            ]

    L += [
        "---",
        "",
        "## Rulings",
        "",
        "*Fill in as you talk each one through. Anything ruled here graduates to "
        "wherever your project keeps a decision log — under a stable label, "
        "never a beat number.*",
        "",
        "| # | Ruling | Where it lands |",
        "|---|---|---|",
    ]
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser(description="Read-only Google Doc comment review brief.")
    ap.add_argument("folder", nargs="?", default=".",
                    help="reflection folder (default: current directory)")
    ap.add_argument("--doc", default=None,
                    help="Doc id or URL; overrides the folder's .gdoc-sync.json")
    ap.add_argument("--credentials", default=None,
                    help=f"path to credentials.json (default {DEFAULT_CREDENTIALS_PATH})")
    ap.add_argument("--against", default=None,
                    help="repo file to diff the Doc body against, e.g. talk-script.md")
    ap.add_argument("--out", default=None,
                    help="write the brief to this file (relative to the folder)")
    ap.add_argument("--include-resolved", action="store_true",
                    help="include comments already resolved on the Doc")
    ap.add_argument("--author", default=None,
                    help="only comments/replies from authors matching this substring")
    ap.add_argument("--context", type=int, default=3, help="diff context lines")
    args = ap.parse_args()

    folder = Path(args.folder)
    if not folder.is_dir():
        sys.exit(f"Not a directory: {folder}")

    raw_doc, src = resolve_doc(folder, args.doc)
    doc_id = extract_doc_id(raw_doc)
    print(f"Reflection: {folder}", file=sys.stderr)
    print(f"Doc: {doc_id}  (from {src})", file=sys.stderr)
    print("Read-only — nothing is written to the Doc, the repo, or the manifest.",
          file=sys.stderr)

    credentials_path = Path(args.credentials) if args.credentials else None
    token = get_access_token(credentials_path)
    comments = fetch_comments(token, doc_id)
    body, headings = fetch_body(token, doc_id)

    live = [c for c in comments if not c.get("deleted")]
    counts = {
        "resolved": sum(1 for c in live if c.get("resolved")),
        "unresolved": sum(1 for c in live if not c.get("resolved")),
        "with_replies": sum(1 for c in live if c.get("replies")),
    }

    selected = live
    if not args.include_resolved:
        selected = [c for c in selected if not c.get("resolved")]
    if args.author:
        needle = args.author.lower()

        def by(c: dict) -> bool:
            names = [(c.get("author") or {}).get("displayName", "")]
            names += [(r.get("author") or {}).get("displayName", "")
                      for r in c.get("replies") or []]
            return any(needle in n.lower() for n in names)

        selected = [c for c in selected if by(c)]

    placed, orphaned = build_records(selected, body, headings)

    diff_lines = None
    if args.against:
        target = folder / args.against
        if not target.exists():
            sys.exit(f"--against file not found: {target}")
        diff_lines = list(difflib.unified_diff(
            target.read_text().splitlines(keepends=True),
            body.splitlines(keepends=True),
            fromfile=f"{args.against} (repo)", tofile="Doc body",
            n=args.context,
        ))

    report = render(doc_id, folder, placed, orphaned, counts, diff_lines)

    if args.out:
        dest = folder / args.out
        dest.write_text(report)
        print(f"\nWrote {dest}", file=sys.stderr)
        print(f"  {len(placed)} placed, {len(orphaned)} orphaned, "
              f"{counts['resolved']} resolved{'' if args.include_resolved else ' (hidden)'}",
              file=sys.stderr)
    else:
        print(report)


if __name__ == "__main__":
    main()
