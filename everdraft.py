#!/usr/bin/env python3
"""EverDraft engine — turn rough notes into a well-written document, with history.

Each document is a folder under `documents/<slug>/` holding its own `notes.txt` (the raw
material), `prompt.md` (how to write it up), the live `document.md`, and a `History/` of
every previous version. Generating sends notes + prompt to the Lumen model, archives the
old `document.md` into that document's `History/`, and writes the new one — so nothing is
lost and any two versions can be diffed.

    ./everdraft.py --list                 # list documents
    ./everdraft.py --doc <slug>           # generate that document from its notes + prompt
    ./everdraft.py --doc <slug> --diff    # unified diff: current vs most recent history
    ./everdraft.py --new "My Report"      # create a new (empty) document

The model call is isolated in `_complete` so the versioning/diff logic can be exercised
without spending a generation.
"""
import argparse
import datetime
import difflib
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
DOCS_ROOT = os.path.join(HERE, "documents")
ACTIVE_FILE = os.path.join(DOCS_ROOT, ".active")
TEMPLATE_PROMPT = os.path.join(HERE, "prompt.md")        # seed for a new document's prompt

MODEL = os.environ.get("EVERDRAFT_MODEL") or os.environ.get("DOCENT_CHAT_MODEL", "glm-5.3")
STAMP_FMT = "%Y%m%d-%H%M%S"

DEFAULT_PROMPT = (
    "You are a skilled writer and editor. Turn the user's rough NOTES into a single,\n"
    "well-written document in clean Markdown. Preserve every fact, name, number, and\n"
    "decision; don't invent specifics. Improve flow, order, and clarity. Output only the\n"
    "finished document — no preamble, no commentary.\n"
)


# --- small io helpers ------------------------------------------------------------
def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except (FileNotFoundError, IsADirectoryError):
        return ""


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


# --- a document is a folder under documents/ -------------------------------------
def doc_dir(slug):
    return os.path.join(DOCS_ROOT, slug)


def notes_path(d):   return os.path.join(d, "notes.txt")
def notes_dir(d):    return os.path.join(d, "notes")
def prompt_path(d):  return os.path.join(d, "prompt.md")
def doc_path(d):     return os.path.join(d, "document.md")
def history_dir(d):  return os.path.join(d, "History")


# A document's notes can be a single notes.txt OR a notes/ folder of text files
# (optionally nested in subfolders). When the folder exists, every text file under it
# is gathered — recursively — and all of it is fed to the model.
TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".mdown", ".mkd", ".rst", ".text", ".csv", ".tsv",
    ".json", ".yaml", ".yml", ".log", ".org", ".adoc", ".asc", ".tex", ".html",
    ".htm", ".xml", ".ini", ".cfg", ".conf", ".toml", ".properties", ".srt", ".vtt",
    "",  # extensionless files (READMEs, notes) are usually text
}
NOTES_MAX_FILE = 2_000_000          # skip any single plain-text note larger than ~2 MB
NOTES_MAX_DOC = 40_000_000          # extractable docs (PDF/DOCX/XLSX) may be larger

# Binary document types we extract plain text from (vs. read directly).
EXTRACT_EXTS = {".pdf", ".docx", ".xlsx", ".xlsm"}


def _extract_pdf(path):
    from pypdf import PdfReader
    reader = PdfReader(path)
    return "\n\n".join((pg.extract_text() or "") for pg in reader.pages)


def _extract_docx(path):
    import docx
    doc = docx.Document(path)
    parts = [p.text for p in doc.paragraphs]
    for tbl in doc.tables:                          # flatten tables to tab-separated rows
        for row in tbl.rows:
            parts.append("\t".join(c.text for c in row.cells))
    return "\n".join(parts)


def _extract_xlsx(path):
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        out = []
        for ws in wb.worksheets:
            out.append(f"## {ws.title}")
            for row in ws.iter_rows(values_only=True):
                cells = ["" if v is None else str(v) for v in row]
                if any(c.strip() for c in cells):   # skip wholly empty rows
                    out.append(",".join(cells))
        return "\n".join(out)
    finally:
        wb.close()


_EXTRACTORS = {".pdf": _extract_pdf, ".docx": _extract_docx,
               ".xlsx": _extract_xlsx, ".xlsm": _extract_xlsx}


def extract_text(path):
    """Plain text pulled from a binary document (PDF/DOCX/XLSX). Returns '' if the type
    isn't extractable, the library is missing, or the file can't be read (e.g. an
    image-only PDF or an encrypted file)."""
    fn = _EXTRACTORS.get(os.path.splitext(path)[1].lower())
    if not fn:
        return ""
    try:
        return fn(path).strip()
    except Exception:                               # noqa: BLE001  (best-effort extraction)
        return ""


def note_text(path):
    """Text contributed by one note file: extracted for binary docs, read as-is for text."""
    if os.path.splitext(path)[1].lower() in EXTRACT_EXTS:
        return extract_text(path)
    return _read(path)


def _looks_text(path):
    """A note file is included if its extension is a known text type, or its first
    few KB decode cleanly as UTF-8 with no NUL bytes (so images/PDFs are skipped)."""
    if os.path.splitext(path)[1].lower() in TEXT_EXTS:
        return True
    try:
        with open(path, "rb") as f:
            chunk = f.read(4096)
    except OSError:
        return False
    if b"\x00" in chunk:
        return False
    try:
        chunk.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


def notes_sources(d):
    """Text files under the document's notes/ folder that will be fed to the model,
    as sorted relative paths with sizes: [{path, size}] (empty if there is no folder)."""
    root = notes_dir(d)
    out = []
    if not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(n for n in dirnames if not n.startswith("."))
        for fn in sorted(filenames):
            if fn.startswith("."):
                continue
            full = os.path.join(dirpath, fn)
            if not os.path.isfile(full):
                continue
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            ext = os.path.splitext(fn)[1].lower()
            if ext in EXTRACT_EXTS:                  # PDF/DOCX/XLSX — extracted later
                if size > NOTES_MAX_DOC:
                    continue
            elif size > NOTES_MAX_FILE or not _looks_text(full):
                continue
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            out.append({"path": rel, "size": size, "kind": ext.lstrip(".") or "text"})
    out.sort(key=lambda s: s["path"])
    return out


def notes_mode(d):
    """'folder' if the document uses a notes/ folder, else 'file' (notes.txt)."""
    return "folder" if os.path.isdir(notes_dir(d)) else "file"


def notes_source_path(slug, relpath):
    """Absolute path of one file inside a document's notes/ folder, or None if the
    path escapes the folder or isn't a file."""
    root = os.path.realpath(notes_dir(doc_dir(slug)))
    full = os.path.realpath(os.path.join(root, relpath))
    if (full == root or full.startswith(root + os.sep)) and os.path.isfile(full):
        return full
    return None


def collect_notes(d):
    """The notes text handed to the model. If a notes/ folder exists, concatenate every
    text file under it (recursively), each preceded by a `===== relative/path =====`
    header so the model can tell the sources apart; otherwise read notes.txt."""
    if os.path.isdir(notes_dir(d)):
        root = notes_dir(d)
        parts = []
        for src in notes_sources(d):
            full = os.path.join(root, src["path"].replace("/", os.sep))
            text = note_text(full).rstrip()
            if not text:                            # empty or unextractable — contributes nothing
                continue
            parts.append(f"===== {src['path']} =====\n{text}\n")
        return "\n".join(parts)
    return _read(notes_path(d))


def _slug(name):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return s or "untitled"


def valid_slug(slug):
    """True if slug names a real document folder directly under documents/ (no escape)."""
    if not slug or slug in (".", "..") or "/" in slug or "\\" in slug or os.sep in slug:
        return False
    d = doc_dir(slug)
    return os.path.isdir(d) and \
        os.path.realpath(os.path.dirname(d)) == os.path.realpath(DOCS_ROOT)


def _meta(d):
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def title_of(slug):
    return _meta(doc_dir(slug)).get("title") or slug


def _doc_mtime(d):
    """Most recent change in a document (notes, document, or the folder)."""
    times = [os.path.getmtime(d)]
    for p in (notes_path(d), notes_dir(d), doc_path(d)):
        if os.path.exists(p):
            times.append(os.path.getmtime(p))
    return max(times)


def list_documents():
    """All documents, most recently changed first."""
    out = []
    if os.path.isdir(DOCS_ROOT):
        for e in os.scandir(DOCS_ROOT):
            if e.is_dir() and not e.name.startswith("."):
                d = e.path
                out.append({
                    "slug": e.name,
                    "title": _meta(d).get("title") or e.name,
                    "modified": _doc_mtime(d),
                    "versions": len(history_versions(e.name)),
                    "has_doc": os.path.isfile(doc_path(d)),
                })
    out.sort(key=lambda v: v["modified"], reverse=True)
    return out


def create_document(name):
    """Create documents/<slug>/ seeded with an empty notes.txt and a prompt.md copied
    from the template (root prompt.md, else a built-in default). Returns the slug."""
    base = _slug(name)
    slug, n = base, 2
    while os.path.exists(doc_dir(slug)):                 # keep slugs unique
        slug = f"{base}-{n}"
        n += 1
    d = doc_dir(slug)
    os.makedirs(history_dir(d), exist_ok=True)
    _write(os.path.join(d, "meta.json"),
           json.dumps({"title": (name or slug).strip(),
                       "created": datetime.datetime.now().isoformat(timespec="seconds")}, indent=2))
    template = _read(TEMPLATE_PROMPT).strip() or DEFAULT_PROMPT
    _write(prompt_path(d), template.rstrip() + "\n")
    _write(notes_path(d), "")
    return slug


# --- active document pointer -----------------------------------------------------
def read_active():
    """The active document slug: the saved pointer if still valid, else the most
    recently changed document, else None."""
    slug = _read(ACTIVE_FILE).strip()
    if slug and valid_slug(slug):
        return slug
    docs = list_documents()
    return docs[0]["slug"] if docs else None


def write_active(slug):
    os.makedirs(DOCS_ROOT, exist_ok=True)
    _write(ACTIVE_FILE, slug + "\n")


# --- model call + generation (per document) --------------------------------------
def _complete(prompt_text, notes_text, model=None):
    """Call the Lumen model: prompt_text is the system instruction, notes_text the raw
    notes. Returns the generated document. Isolated so tests can stub it."""
    import lumen
    from openai import OpenAI
    client = OpenAI(base_url=lumen.BASE_URL, api_key=lumen.api_key())
    messages = [
        {"role": "system", "content": prompt_text or DEFAULT_PROMPT},
        {"role": "user", "content": "NOTES:\n\n" + notes_text},
    ]
    resp = client.chat.completions.create(model=model or MODEL, messages=messages)
    return resp.choices[0].message.content.strip()


def _unwrap(text):
    """If the model wrapped the whole document in a single ```…``` fence, drop it."""
    m = re.match(r"^\s*```[a-zA-Z0-9_-]*\s*\n(.*)\n```\s*$", text, re.DOTALL)
    return m.group(1).strip() if m else text


def history_versions(slug):
    """Retained versions for a document, newest first: [{name, modified, size}]."""
    out = []
    hd = history_dir(doc_dir(slug))
    if os.path.isdir(hd):
        for e in os.scandir(hd):
            if e.is_file() and e.name.endswith(".md") and not e.name.startswith("."):
                st = e.stat()
                out.append({"name": e.name, "modified": st.st_mtime, "size": st.st_size})
    out.sort(key=lambda v: v["modified"], reverse=True)
    return out


def _history_path(slug, name):
    root = os.path.realpath(history_dir(doc_dir(slug)))
    full = os.path.realpath(os.path.join(root, name))
    if (full == root or full.startswith(root + os.sep)) and os.path.isfile(full):
        return full
    return None


def read_current(slug):
    return _read(doc_path(doc_dir(slug)))


def read_version(slug, name):
    p = _history_path(slug, name)
    return _read(p) if p else ""


def _rotate_current(slug):
    """Move a document's live document.md into its History/ (timestamped). Returns the
    new history filename, or None if there was no current document yet."""
    d = doc_dir(slug)
    cur = doc_path(d)
    if not os.path.isfile(cur):
        return None
    hd = history_dir(d)
    os.makedirs(hd, exist_ok=True)
    stamp = datetime.datetime.now().strftime(STAMP_FMT)
    name, nth = f"document-{stamp}.md", 1
    while os.path.exists(os.path.join(hd, name)):
        name = f"document-{stamp}-{nth}.md"
        nth += 1
    os.replace(cur, os.path.join(hd, name))
    return name


CONSERVATIVE_NOTE = (
    "\n\n--- REVISION MODE ---\n"
    "A PREVIOUS VERSION of this document is included at the end of the input, after the "
    "notes. Treat it as the baseline and change it as little as possible: keep its wording, "
    "structure, order, headings, and tone intact, and edit only what the notes actually "
    "require — additions, corrections, or removals. Do not rewrite, reorder, or restyle "
    "passages the notes do not touch. Return the complete updated document."
)


def generate(slug, model=None, complete=None, conservative=False):
    """Generate a new document.md for a document from its notes.txt + prompt.md,
    archiving the previous one into its History/. `complete` injects a text generator
    (prompt, notes)->str for tests. When `conservative` is set and a current document
    already exists, that document is handed to the model as a baseline to revise
    minimally. Returns a summary."""
    if not valid_slug(slug):
        raise ValueError(f"no such document: {slug!r}")
    d = doc_dir(slug)
    notes = collect_notes(d)
    if not notes.strip():
        raise ValueError("no notes yet — add text to notes.txt, or files under a notes/ "
                         "folder, before generating.")
    prompt_text = _read(prompt_path(d))
    previous = read_current(slug)                   # current doc (about to be archived)
    keep_close = bool(conservative and previous.strip())
    if keep_close:
        prompt_text = (prompt_text or DEFAULT_PROMPT).rstrip() + CONSERVATIVE_NOTE
        notes = (notes.rstrip()
                 + "\n\n===== PREVIOUS VERSION (baseline — preserve unless the notes "
                   "require a change) =====\n" + previous.strip() + "\n")
    gen = complete or (lambda p, n: _complete(p, n, model=model))
    text = _unwrap(gen(prompt_text, notes)).rstrip() + "\n"
    archived = _rotate_current(slug)
    _write(doc_path(d), text)
    return {"ok": True, "slug": slug, "archived": archived, "chars": len(text),
            "conservative": keep_close, "versions": len(history_versions(slug))}


# --- diffs (pure) ----------------------------------------------------------------
def unified_diff(old_text, new_text, old_label="previous", new_label="current"):
    return list(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=old_label, tofile=new_label, lineterm=""))


def diff_rows(old_text, new_text):
    """Structured line diff: [{tag, text}], tag in 'equal'|'add'|'del'."""
    old, new = old_text.splitlines(), new_text.splitlines()
    sm = difflib.SequenceMatcher(a=old, b=new, autojunk=False)
    rows = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            rows += [{"tag": "equal", "text": line} for line in old[i1:i2]]
        else:
            rows += [{"tag": "del", "text": line} for line in old[i1:i2]]
            rows += [{"tag": "add", "text": line} for line in new[j1:j2]]
    return rows


_TOKEN = re.compile(r"\s+|\w+|[^\w\s]")


def inline_diff_html(old_text, new_text):
    """Word-level 'tracked changes' redline: the text with inserted words wrapped in
    <ins> and removed words in <del>, so changes read inline like edits on the page.
    Whitespace (including newlines) is preserved; render in a white-space:pre-wrap box."""
    import html
    a, b = _TOKEN.findall(old_text), _TOKEN.findall(new_text)
    sm = difflib.SequenceMatcher(a=a, b=b, autojunk=False)
    out = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            out.append(html.escape("".join(a[i1:i2])))
        else:
            if i2 > i1:
                out.append(f'<del>{html.escape("".join(a[i1:i2]))}</del>')
            if j2 > j1:
                out.append(f'<ins>{html.escape("".join(b[j1:j2]))}</ins>')
    return "".join(out)


# --- CLI -------------------------------------------------------------------------
def _cli():
    ap = argparse.ArgumentParser(description="EverDraft — notes to a written document.")
    ap.add_argument("--doc", help="document slug to act on (default: the active one)")
    ap.add_argument("--list", action="store_true", help="list documents")
    ap.add_argument("--new", metavar="NAME", help="create a new document and exit")
    ap.add_argument("--diff", action="store_true",
                    help="unified diff: current document vs its most recent history")
    ap.add_argument("--close", action="store_true",
                    help="stay close to the current version (revise it minimally)")
    ap.add_argument("--model", help=f"model id (default {MODEL})")
    args = ap.parse_args()

    if args.new:
        slug = create_document(args.new)
        write_active(slug)
        print(f"Created document '{slug}' (documents/{slug}/). It is now active.")
        return
    if args.list:
        for v in list_documents():
            when = datetime.datetime.fromtimestamp(v["modified"]).strftime("%Y-%m-%d %H:%M")
            print(f"{when}  {v['slug']:24}  {v['versions']} version(s)  — {v['title']}")
        return

    slug = args.doc or read_active()
    if not slug:
        print("No documents yet. Create one:  ./everdraft.py --new \"My Document\"")
        return
    if args.diff:
        vs = history_versions(slug)
        if not vs:
            print(f"{slug}: no history yet.")
            return
        for line in unified_diff(read_version(slug, vs[0]["name"]), read_current(slug),
                                 vs[0]["name"], "document.md"):
            print(line)
        return

    res = generate(slug, model=args.model, conservative=args.close)
    print(f"{slug}: wrote document.md ({res['chars']} chars"
          + (", revised minimally from the previous version" if res.get("conservative") else "")
          + "). "
          + (f"Archived previous as History/{res['archived']}." if res["archived"]
             else "First version (nothing to archive)."))


if __name__ == "__main__":
    _cli()
