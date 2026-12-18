#!/usr/bin/env python3
"""One-time Google sign-in for the agent's dedicated TEST account (run on the laptop).

Usage:  python3 deploy/google_auth.py ~/a3-private/google_client.json ~/a3-private/google_token.json

Opens the browser, you sign in as the test account (Alex) and approve. Saves
{client_id, client_secret, refresh_token} to the output file (chmod 600); nothing is
printed except the signed-in address so you can confirm it is the TEST account.
Scopes: gmail.readonly (read), gmail.compose (drafts; also allows send — sending is
blocked in code unless a human approves in Telegram), calendar.readonly.
Standard library only.
"""
import http.server
import json
import os
import secrets
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly",
          "https://www.googleapis.com/auth/gmail.compose",
          "https://www.googleapis.com/auth/calendar.readonly"]


def main(client_path: str, out_path: str) -> None:
    c = json.load(open(os.path.expanduser(client_path)))
    c = c.get("installed") or c.get("web")
    state = secrets.token_urlsafe(16)
    result = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state and "code" in q:
                result["code"] = q["code"][0]
                msg = b"Signed in. You can close this tab and return to Terminal."
            else:
                result["error"] = q.get("error", ["unknown"])[0]
                msg = b"Sign-in failed. Return to Terminal."
            self.send_response(200); self.send_header("Content-Type", "text/plain"); self.end_headers()
            self.wfile.write(msg)

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_port}/"
    url = "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent", "state": state})
    t = threading.Thread(target=srv.handle_request); t.start()
    print("Opening the browser. Sign in as the TEST account (Alex) and click Continue/Allow.")
    print("If it doesn't open, paste this URL into the browser:\n" + url + "\n")
    webbrowser.open(url)
    t.join(timeout=300)
    if "code" not in result:
        sys.exit(f"Sign-in did not complete ({result.get('error', 'timeout')}).")
    tok = json.loads(urllib.request.urlopen(urllib.request.Request(
        "https://oauth2.googleapis.com/token", method="POST",
        data=urllib.parse.urlencode({"code": result["code"], "client_id": c["client_id"],
                                     "client_secret": c["client_secret"], "redirect_uri": redirect,
                                     "grant_type": "authorization_code"}).encode())).read())
    if "refresh_token" not in tok:
        sys.exit("No refresh token returned; remove the app at myaccount.google.com/permissions and retry.")
    prof = json.loads(urllib.request.urlopen(urllib.request.Request(
        "https://gmail.googleapis.com/gmail/v1/users/me/profile",
        headers={"Authorization": "Bearer " + tok["access_token"]})).read())
    out = os.path.expanduser(out_path)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"client_id": c["client_id"], "client_secret": c["client_secret"],
                   "refresh_token": tok["refresh_token"]}, f)
    print(f"OK: authorized {prof.get('emailAddress')} -> saved {out_path}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
