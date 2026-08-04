#!/usr/bin/env python3
"""One-time OAuth setup for gdoc_review.py — stdlib only, no Google client library.

gdoc_review.py needs read-only access to Drive (for comments) and Docs (for the
body). This script runs the desktop OAuth flow once and saves a refresh token
so later runs never need a browser.

Before running this you need your OWN Google Cloud OAuth client (this repo
ships with none — that would mean sharing a credential across every user):

1. https://console.cloud.google.com/ → create or pick a project.
2. APIs & Services → Library → enable "Google Drive API" and "Google Docs API".
3. APIs & Services → OAuth consent screen → External, add yourself as a test
   user (a personal, unpublished app never needs Google review for this).
4. APIs & Services → Credentials → Create credentials → OAuth client ID →
   Application type **Desktop app**. Download the client_id and client_secret.

Then:
    python3 scripts/gdoc_auth_setup.py --client-id <id> --client-secret <secret>

This opens a browser, you approve read-only access, and the resulting refresh
token is written to ~/.config/gdoc-review/credentials.json (private to your
user — the script chmods it 600). gdoc_review.py reads from there afterwards.
Nothing here is committed to the repo; the credentials file lives outside it.
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import secrets
import sys
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

SCOPES = (
    "https://www.googleapis.com/auth/drive.readonly "
    "https://www.googleapis.com/auth/documents.readonly"
)
AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
REDIRECT_HOST = "localhost"
DEFAULT_CREDENTIALS_PATH = Path.home() / ".config" / "gdoc-review" / "credentials.json"


def _run_local_callback_server(expected_state: str, port: int) -> str:
    """Block until Google redirects back with ?code=..., return the code."""
    result: dict = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 (stdlib method name)
            qs = urllib.parse.urlparse(self.path).query
            params = urllib.parse.parse_qs(qs)
            state = params.get("state", [""])[0]
            code = params.get("code", [None])[0]
            error = params.get("error", [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            if error:
                result["error"] = error
                self.wfile.write(f"<h1>Authorization failed</h1><p>{error}</p>".encode())
            elif state != expected_state:
                result["error"] = "state mismatch"
                self.wfile.write(b"<h1>State mismatch</h1><p>Close this tab and retry.</p>")
            else:
                result["code"] = code
                self.wfile.write(b"<h1>Authorized</h1><p>You can close this tab.</p>")

        def log_message(self, *a):  # silence default request logging
            pass

    server = http.server.HTTPServer((REDIRECT_HOST, port), Handler)
    server.handle_request()  # one request is all we need
    server.server_close()

    if "error" in result:
        sys.exit(f"Authorization did not complete: {result['error']}")
    if "code" not in result:
        sys.exit("No authorization code received.")
    return result["code"]


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--client-id", required=True)
    ap.add_argument("--client-secret", required=True)
    ap.add_argument("--port", type=int, default=8765,
                     help="local port for the OAuth redirect (default 8765)")
    ap.add_argument("--out", default=None,
                     help=f"where to write credentials (default {DEFAULT_CREDENTIALS_PATH})")
    args = ap.parse_args()

    redirect_uri = f"http://{REDIRECT_HOST}:{args.port}/"
    state = secrets.token_urlsafe(16)
    auth_url = AUTH_ENDPOINT + "?" + urllib.parse.urlencode({
        "client_id": args.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "access_type": "offline",
        "prompt": "consent",  # force a refresh_token even on repeat runs
        "state": state,
    })

    print("Opening a browser to authorize read-only Drive + Docs access.")
    print(f"If it doesn't open automatically, visit:\n  {auth_url}\n", file=sys.stderr)
    webbrowser.open(auth_url)

    code = _run_local_callback_server(state, args.port)

    resp = urllib.request.urlopen(
        urllib.request.Request(
            TOKEN_ENDPOINT,
            data=urllib.parse.urlencode({
                "code": code,
                "client_id": args.client_id,
                "client_secret": args.client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            }).encode(),
            method="POST",
        ),
        timeout=30,
    )
    tokens = json.loads(resp.read())
    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        sys.exit(
            "Google did not return a refresh_token. This usually means you've "
            "already authorized this app before without revoking it — remove "
            "this app's access at https://myaccount.google.com/permissions "
            "and rerun."
        )

    out_path = Path(args.out) if args.out else DEFAULT_CREDENTIALS_PATH
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps({
        "client_id": args.client_id,
        "client_secret": args.client_secret,
        "refresh_token": refresh_token,
    }, indent=2))
    os.chmod(out_path, 0o600)

    print(f"\nSaved credentials to {out_path}")
    print("gdoc_review.py will use these automatically.")


if __name__ == "__main__":
    main()
