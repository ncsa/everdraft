#!/usr/bin/env python3
"""EverDraft — web app that turns notes into written documents, with history + diffs.

    ./server.py                     # http://127.0.0.1:5099
    EVERDRAFT_HOST / EVERDRAFT_PORT # change the bind address

Each document is a folder under documents/<slug>/ with its own notes.txt, prompt.md,
document.md, and History/. Pick or create a document in the header, edit its notes and
prompt, click Generate, and the model writes a new document.md (the previous one is kept
in History/). View any version or diff it against the current document.

Auth is optional: drop a users.csv (username,password per line) beside this file to
require a login; with no users.csv the app is open (intended for local use).
"""
import csv
import hmac
import io
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from flask import Flask, Response, abort, jsonify, request, send_file, send_from_directory
from werkzeug.security import check_password_hash

import everdraft as E

HOST = os.environ.get("EVERDRAFT_HOST", "127.0.0.1")
PORT = int(os.environ.get("EVERDRAFT_PORT", "5099"))
WEB = os.path.join(HERE, "web")
USERS_FILE = os.environ.get("EVERDRAFT_USERS", os.path.join(HERE, "users.csv"))
CERT_FILE = os.environ.get("EVERDRAFT_CERT", os.path.join(HERE, "cert.pem"))
KEY_FILE = os.environ.get("EVERDRAFT_KEY", os.path.join(HERE, "key.pem"))

app = Flask(__name__)


# --- optional HTTP Basic Auth (open when there is no users.csv) ------------------
def load_users(path):
    users = {}
    if os.path.isfile(path):
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.reader(f):
                if len(row) >= 2 and row[0].strip():
                    users[row[0].strip()] = row[1].strip()
    return users


USERS = load_users(USERS_FILE)


def _password_ok(username, password):
    stored = USERS.get(username)
    if stored is None or password is None:
        return False
    if stored.startswith(("pbkdf2:", "scrypt:", "argon2")):
        return check_password_hash(stored, password)
    return hmac.compare_digest(stored, password)


@app.before_request
def _require_auth():
    if not USERS:                               # no users.csv -> open (local use)
        return None
    auth = request.authorization
    if not auth or not _password_ok(auth.username, auth.password):
        return Response("Authentication required.", 401,
                        {"WWW-Authenticate": 'Basic realm="EverDraft"'})
    return None


# --- rendering -------------------------------------------------------------------
def render_md(text):
    if not text.strip():
        return '<p class="muted">Nothing here yet.</p>'
    try:
        import markdown as _md
        return _md.markdown(text, extensions=["tables", "fenced_code", "sane_lists", "nl2br"])
    except ImportError:
        safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return f"<pre>{safe}</pre>"


def _active_or_400():
    """Resolve the active document slug, or abort 400 if there are no documents."""
    slug = E.read_active()
    if not slug:
        abort(Response(jsonify({"ok": False, "error": "no documents yet"}).data, 400,
                       mimetype="application/json"))
    return slug


def _require_slug(slug):
    if not E.valid_slug(slug):
        abort(404)
    return slug


# --- routes ----------------------------------------------------------------------
@app.route("/")
def index():
    return send_from_directory(WEB, "index.html")


# --- documents -------------------------------------------------------------------
@app.route("/api/documents")
def api_documents():
    return jsonify({"documents": E.list_documents(), "active": E.read_active()})


@app.route("/api/documents/new", methods=["POST"])
def api_doc_new():
    name = (request.get_json(force=True) or {}).get("name", "").strip()
    if not name:
        return jsonify({"ok": False, "error": "a name is required"}), 400
    slug = E.create_document(name)
    E.write_active(slug)
    return jsonify({"ok": True, "slug": slug, "title": E.title_of(slug)})


@app.route("/api/documents/select", methods=["POST"])
def api_doc_select():
    slug = (request.get_json(force=True) or {}).get("slug", "")
    if not E.valid_slug(slug):
        return jsonify({"ok": False, "error": "unknown document"}), 404
    E.write_active(slug)
    return jsonify({"ok": True, "slug": slug})


# --- the active document ---------------------------------------------------------
@app.route("/api/state")
def api_state():
    docs = E.list_documents()
    slug = E.read_active()
    if not slug:
        return jsonify({"documents": docs, "active": None, "model": E.MODEL, "empty": True})
    d = E.doc_dir(slug)
    current = E.read_current(slug)
    mode = E.notes_mode(d)
    resp = {
        "model": E.MODEL,
        "documents": docs,
        "active": {"slug": slug, "title": E.title_of(slug)},
        "notes_mode": mode,
        "tts": E.tts_available(),
        "personas": [p["name"] for p in E.personas()],
        "prompt": E._read(E.prompt_path(d)),
        "current": {"raw": current, "html": render_md(current), "exists": bool(current.strip())},
        "versions": E.history_versions(slug),
    }
    if mode == "folder":                            # notes/ folder: read-only, all included
        resp["notes"] = ""
        resp["notes_sources"] = E.notes_sources(d)
        resp["notes_chars"] = len(E.collect_notes(d))
    else:                                           # single editable notes.txt
        resp["notes"] = E._read(E.notes_path(d))
    return jsonify(resp)


@app.route("/api/notes", methods=["POST"])
def api_notes():
    slug = _active_or_400()
    if E.notes_mode(E.doc_dir(slug)) == "folder":   # notes is a folder — edit files on disk
        return jsonify({"ok": False,
                        "error": "notes is a folder; edit the files under notes/ on disk"}), 409
    E._write(E.notes_path(E.doc_dir(slug)), request.get_json(force=True).get("text", ""))
    return jsonify({"ok": True})


@app.route("/api/notes/file/<path:relpath>")
def api_notes_file(relpath):
    """View one file from the active document's notes/ folder (rendered)."""
    slug = _active_or_400()
    full = E.notes_source_path(slug, relpath)
    if not full:
        abort(404)
    raw = E.note_text(full)                         # extracted text for PDF/DOCX/XLSX
    if not raw.strip() and os.path.splitext(full)[1].lower() in E.EXTRACT_EXTS:
        raw = "_(no extractable text — the file may be image-only or empty)_"
    return jsonify({"path": relpath, "raw": raw, "html": render_md(raw)})


@app.route("/api/prompt", methods=["POST"])
def api_prompt():
    slug = _active_or_400()
    E._write(E.prompt_path(E.doc_dir(slug)), request.get_json(force=True).get("text", ""))
    return jsonify({"ok": True})


@app.route("/api/summaries/refresh", methods=["POST"])
def api_summaries_refresh():
    """Rebuild any missing or stale subfolder summaries for the active document."""
    slug = _active_or_400()
    try:
        rebuilt = E.ensure_summaries(slug)
    except Exception as e:                           # noqa: BLE001  (model / network errors)
        return jsonify({"ok": False, "error": f"summary refresh failed: {e}"}), 502
    return jsonify({"ok": True, "rebuilt": rebuilt})


@app.route("/api/generate", methods=["POST"])
def api_generate():
    slug = _active_or_400()
    body = request.get_json(silent=True) or {}
    try:
        res = E.generate(slug, conservative=bool(body.get("conservative")))
    except ValueError as e:                     # empty notes / bad slug
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:                       # noqa: BLE001  (model / network errors)
        return jsonify({"ok": False, "error": f"generation failed: {e}"}), 502
    return jsonify(res)


@app.route("/api/speak", methods=["POST"])
def api_speak():
    """Read the active document aloud: synthesize its text to MP3 via ElevenLabs."""
    slug = _active_or_400()
    if not E.tts_available():
        return jsonify({"ok": False, "error": "read-aloud needs an ElevenLabs key "
                        "(set ELEVENLABS_API_KEY or add elevenlabs_key.txt)"}), 503
    body = request.get_json(silent=True) or {}
    text = (body.get("text") or "").strip()          # a single paragraph, else whole doc
    if len(text) > 100_000:
        return jsonify({"ok": False, "error": "selection too long to read"}), 413
    voice = E.persona_voice(body.get("persona"))
    expressive = bool(body.get("expressive"))
    try:
        audio = (E.speak_text(slug, text, voice=voice, expressive=expressive) if text
                 else E.speak_document(slug, voice=voice, expressive=expressive))
    except Exception as e:                           # noqa: BLE001  (model / network errors)
        return jsonify({"ok": False, "error": f"read-aloud failed: {e}"}), 502
    if not audio:
        return Response(status=204)                  # nothing to read yet
    return send_file(io.BytesIO(audio), mimetype="audio/mpeg",
                     download_name=f"{slug}.mp3")


@app.route("/api/version/<name>")
def api_version(name):
    slug = _active_or_400()
    if not E._history_path(slug, name):
        abort(404)
    raw = E.read_version(slug, name)
    return jsonify({"name": name, "raw": raw, "html": render_md(raw)})


@app.route("/api/diff")
def api_diff():
    """Diff a history version (old) against the current document (new). Defaults to the
    most recent history version when none is given."""
    slug = _active_or_400()
    versions = E.history_versions(slug)
    name = request.args.get("version") or (versions[0]["name"] if versions else None)
    if not name:
        return jsonify({"version": None, "rows": [], "empty": True})
    old, new = E.read_version(slug, name), E.read_current(slug)
    rows = E.diff_rows(old, new)
    return jsonify({"version": name, "rows": rows,
                    "inline": E.inline_diff_html(old, new),
                    "added": sum(1 for r in rows if r["tag"] == "add"),
                    "removed": sum(1 for r in rows if r["tag"] == "del")})


@app.route("/api/download/current")
def api_dl_current():
    slug = _active_or_400()
    if not os.path.isfile(E.doc_path(E.doc_dir(slug))):
        abort(404)
    return send_from_directory(E.doc_dir(slug), "document.md", as_attachment=True,
                               download_name=f"{slug}.md")


@app.route("/api/download/version/<name>")
def api_dl_version(name):
    slug = _active_or_400()
    if not E._history_path(slug, name):
        abort(404)
    return send_from_directory(E.history_dir(E.doc_dir(slug)), name, as_attachment=True)


def ensure_cert():
    """Create a self-signed cert/key beside the app if they don't exist yet (openssl)."""
    if os.path.exists(CERT_FILE) and os.path.exists(KEY_FILE):
        return
    print("Generating a self-signed certificate for HTTPS…")
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048",
        "-keyout", KEY_FILE, "-out", CERT_FILE, "-days", "3650", "-nodes",
        "-subj", "/CN=localhost",
        "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
    ], check=True)


def main():
    # EVERDRAFT_TLS=0 serves plain HTTP — e.g. when a reverse proxy terminates TLS in
    # front, or for quick local use. Default is self-signed HTTPS.
    use_tls = os.environ.get("EVERDRAFT_TLS", "1") != "0"
    scheme = "https" if use_tls else "http"
    ssl_context = None
    if use_tls:
        try:
            ensure_cert()
            ssl_context = (CERT_FILE, KEY_FILE)
        except Exception as e:                      # openssl missing / cert failure: fall back to HTTP
            print(f"[tls] could not set up HTTPS ({e}); serving plain HTTP. "
                  f"Set EVERDRAFT_TLS=0 to silence this.")
            scheme = "http"
    print(f"EverDraft: {scheme}://{HOST}:{PORT}  (model={E.MODEL}"
          + (f", auth via {os.path.basename(USERS_FILE)}" if USERS else ", open — no users.csv")
          + (", self-signed TLS" if ssl_context else "") + ")")
    app.run(host=HOST, port=PORT, threaded=True, ssl_context=ssl_context)


if __name__ == "__main__":
    main()
