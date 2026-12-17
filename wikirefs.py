#!/usr/bin/env python3
"""
wikirefs.py - collect every reference (citation) from every version of every
English Wikipedia article since a start date (default 1 Jan 2017), keeping only
the versions in which the references changed.

Commands
  run      download the full-history dump files and process them (resumable)
  status   show progress
  export   write one or more articles to CSV (one row per reference per version)
  check    compare a sample of articles with the reference lists Wikipedia displays

Quick start (see README.md; on Windows type `py` instead of `python3`)
  python3 wikirefs.py run --out ~/wikirefs --limit-files 2      # small trial
  python3 wikirefs.py export "Allah" --out ~/wikirefs
  python3 wikirefs.py run --out ~/wikirefs --workers 6 --batch 50   # next 50 files, then stop
  python3 wikirefs.py run --out ~/wikirefs --workers 6           # everything that is left

How it works
  * Source: Wikimedia's pages-meta-history .7z dump files (every version of every
    page). Each file is downloaded, checked against its published MD5, streamed
    through 7-Zip without unpacking to disk, then deleted.
  * For each article: take the version live on the start date, then every later
    version. A fast fingerprint of the citation markup lets unchanged versions be
    skipped; when it changes, the citations are extracted in full.
  * A version is kept when its set of citations differs from the previous kept one.
  * A citation that is edited (typo fix, new access date...) is linked to its
    earlier form and reported as "modified", not as removed + added.
  * Output: one gzip'd JSON-lines file per dump file (parts/), plus index.sqlite
    so any article can be exported in seconds.

Requirements: Python 3.9+, `pip3 install requests mwparserfromhell`
              (Windows: `py -m pip install requests mwparserfromhell`).
Recommended:  7-Zip, the fast decompressor. Mac: `brew install sevenzip`; Windows: the
              installer from https://www.7-zip.org. Without it the much slower
              pure-Python `py7zr` package is used.
"""
import argparse
import concurrent.futures as cf
import csv
import gzip
import hashlib
import html
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

USER_AGENT = "wikirefs/1.0 (reference-history research; python-requests)"
DUMPS = "https://dumps.wikimedia.org"
API = "https://en.wikipedia.org/w/api.php"

# Templates that insert a citation by themselves, recorded as a citation when
# called. Key: template name (lower case, "_" for spaces). Value: None to count
# every call, or a parameter value that must be present (e.g. {{UN_Population|ref}}).
TEMPLATE_CITATIONS = {
    "un_population": "ref",
}

# ===================================================================== parsing
COMMENT = re.compile(r"<!--.*?(?:-->|$)", re.S)
NOWIKI = re.compile(r"<nowiki\s*>.*?</nowiki\s*>|<nowiki\s*/>|<pre\b[^>]*>.*?</pre\s*>", re.I | re.S)
REF = re.compile(r"<ref(?P<a>(?:\s[^>]*?)?)(?<!/)>(?P<b>.*?)</ref\s*>", re.I | re.S)
ATTR = {k: re.compile(k + r"""\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s/>]+))""", re.I) for k in ("name", "group")}
_extra = "|".join(re.escape(n).replace("_", "[ _]") for n in TEMPLATE_CITATIONS)
_TPL = r"\{\{\s*(#tag:\s*ref|sfnm?p?|efn[\w-]*|refn|notetag" + ("|" + _extra if _extra else "") + r")\s*(?=\||\}\})"
TPL_START = re.compile(_TPL, re.I)
TPL_START_B = re.compile(_TPL.encode(), re.I)
BRACES = re.compile(r"\{\{|\}\}")
BRACES_B = re.compile(rb"\{\{|\}\}")
# same <ref> pattern, on the XML-escaped bytes of the dump (for the fingerprint)
REF_B = re.compile(rb"&lt;ref(?:\s(?:(?!&gt;).)*?)?(?<!/)&gt;.*?&lt;/ref\s*&gt;", re.I | re.S)
WS = re.compile(r"\s+")
WORD = re.compile(r"[^\W_]{3,}", re.U)
URL = re.compile(r"https?://[^\s\]\|<>{}\"']+", re.I)
MAX_TPL = 50000  # longest template body we follow


def norm(s):
    return WS.sub(" ", s).strip()


def template_spans(s, start_re, braces_re):
    """Yield (name, inner) for every matching template, following nested {{ }}."""
    for m in start_re.finditer(s):
        depth, end = 0, None
        for b in braces_re.finditer(s, m.start(), min(len(s), m.start() + MAX_TPL)):
            depth += 1 if b.group(0) in ("{{", b"{{") else -1
            if depth == 0:
                end = b.end()
                break
        if end is not None:
            yield m.group(1), s[m.end():end - 2]


def split_params(inner):
    """Split template inner text on top-level '|'."""
    out, buf, depth, i = [], [], 0, 0
    while i < len(inner):
        two = inner[i:i + 2]
        if two in ("{{", "[["):
            depth += 1; buf.append(two); i += 2; continue
        if two in ("}}", "]]") and depth:
            depth -= 1; buf.append(two); i += 2; continue
        c = inner[i]
        if c == "|" and depth == 0:
            out.append("".join(buf)); buf = []
        else:
            buf.append(c)
        i += 1
    out.append("".join(buf))
    if out and out[0] == "":
        out = out[1:]
    return out


def _attr(k, attrs):
    m = ATTR[k].search(attrs or "")
    return next((g for g in m.groups() if g is not None), "").strip() if m else ""


def text_id(kind, key):
    return hashlib.blake2b(f"{kind}\x00{key}".encode("utf-8", "replace"), digest_size=8).hexdigest()


def extract_citations(wikitext):
    """Return {text_id: (kind, name, group, raw_text)} for one version.
    kind: ref | sfn | note | template"""
    t = COMMENT.sub("", wikitext) if "<!--" in wikitext else wikitext
    if "<nowiki" in t or "<pre" in t or "<NOWIKI" in t or "<PRE" in t:
        t = NOWIKI.sub("", t)
    out = {}
    for m in REF.finditer(t):
        body = m.group("b").strip()
        if body:
            out.setdefault(text_id("ref", norm(body)),
                           ("ref", _attr("name", m.group("a")), _attr("group", m.group("a")), body))
    for name, inner in template_spans(t, TPL_START, BRACES):
        n = name.lower().replace(" ", "_")
        raw = "{{%s%s}}" % (name, inner)
        if n.startswith("sfn"):
            kind, group = "sfn", ""
        elif n.startswith("#tag"):
            params = split_params(inner)
            if not params or not params[0].strip():
                continue
            kv = dict(p.split("=", 1) for p in params[1:] if "=" in p)
            group = kv.get("group", "").strip()
            kind = "note" if group else "ref"
        elif n in TEMPLATE_CITATIONS:
            need = TEMPLATE_CITATIONS[n]
            if need and need not in [p.strip() for p in split_params(inner)]:
                continue
            kind, group = "template", ""
        else:  # efn*, refn, notetag
            kind, group = "note", n
        out.setdefault(text_id(kind, norm(inner)), (kind, "", group, raw))
    return out


def fingerprint(raw_xml_text):
    """Cheap hash of everything that could hold a citation (on still-escaped bytes)."""
    h = hashlib.blake2b(b"\x00".join(REF_B.findall(raw_xml_text)), digest_size=12)
    if b"{{" in raw_xml_text:
        for name, inner in template_spans(raw_xml_text, TPL_START_B, BRACES_B):
            h.update(name); h.update(inner); h.update(b"\x01")
    return h.digest()


# ------------------------------------------------ citation details (title etc.)
try:
    import mwparserfromhell
except ImportError:
    mwparserfromhell = None

FIELDS = ("citation_template", "title", "author", "website_publisher", "pub_date",
          "access_date", "url", "archive_url", "doi", "isbn")


def readable(text):
    t = re.sub(r"<[^>]+>", " ", text)
    t = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]*)\]\]", r"\1", t)
    t = re.sub(r"\[https?://\S+\s([^\]]*)\]", r"\1", t)
    t = re.sub(r"\{\{\s*([^|}]+)\|", lambda m: m.group(1).strip() + ": ", t)
    t = re.sub(r"\|\s*(p|pp|page|pages|loc)\s*=\s*", ", p. ", t)
    t = t.replace("|", " ").replace("{", "").replace("}", "").replace("'''", "").replace("''", "")
    return norm(t)[:300]


def citation_details(kind, raw):
    d = dict.fromkeys(FIELDS, "")
    if kind == "sfn":
        params = split_params(raw[2:-2].split("|", 1)[1] if "|" in raw else "")
        pos = [p.strip() for p in params if "=" not in p]
        d["citation_template"] = "short citation (sfn)"
        d["author"] = " ".join(pos[:-1]) if len(pos) > 1 else (pos[0] if pos else "")
        d["pub_date"] = pos[-1] if len(pos) > 1 else ""
        d["title"] = readable(raw)
        return d
    if kind == "note":
        d["citation_template"] = "explanatory note"
        d["title"] = readable(raw)
        return d
    if mwparserfromhell is not None:
        try:
            tpls = mwparserfromhell.parse(raw).filter_templates(recursive=False)
            if tpls:
                tp = tpls[0]
                d["citation_template"] = norm(str(tp.name))

                def g(*names):
                    for n in names:
                        if tp.has(n):
                            v = norm(tp.get(n).value.strip_code())
                            if v:
                                return v
                    return ""
                d["title"] = g("title", "chapter", "script-title", "trans-title")
                d["url"] = g("url", "chapter-url")
                d["archive_url"] = g("archive-url", "archiveurl")
                d["website_publisher"] = g("work", "website", "journal", "newspaper", "magazine",
                                           "periodical", "publisher", "via")
                last, first = g("last", "last1", "author", "author1", "surname", "editor-last"), g("first", "first1")
                d["author"] = f"{last}, {first}".strip(", ")
                d["pub_date"] = g("date", "year", "publication-date")
                d["access_date"] = g("access-date", "accessdate")
                d["doi"] = g("doi")
                d["isbn"] = g("isbn", "ISBN")
        except Exception:
            pass
    if not d["url"]:
        m = URL.search(raw)
        d["url"] = m.group(0) if m else ""
    if not d["title"]:
        d["title"] = readable(raw)
    if kind == "template" and not d["citation_template"]:
        d["citation_template"] = "template citation"
    return d


# ======================================================= per-article history
TOKEN_STOP = frozenset("""cite web book news journal title url access date accessdate website publisher
last first work archive archiveurl archivedate isbn doi pages page year author authors language
volume issue location via dead status retrieved http https www com org net html htm php pdf
ref name group sfn sfnp efn refn harvnb harv editor edition series chapter quote trans script
deadurl live df mdy dmy publication place format type id issn oclc pmid jstor bibcode""".split())


def tokens(raw):
    return frozenset(w for w in WORD.findall(raw.lower()) if w not in TOKEN_STOP)


class Article:
    """Tracks one article's citation history and decides what to keep."""

    def __init__(self, page_id, title):
        self.page_id, self.title = page_id, title
        self.versions = []        # kept versions
        self.texts = {}           # text_id -> details
        self.lineage_of = {}      # text_id -> lineage number
        self.n_lineages = 0
        self.prev = None          # {text_id: lineage} of the last kept version
        self.tok = {}             # text_id -> word set (for pairing)
        self.urls = {}            # text_id -> url

    def _new_text(self, tid, c):
        kind, name, group, raw = c
        self.texts[tid] = {"kind": kind, "name": name, "group": group, "raw": raw}
        self.tok[tid] = tokens(raw)
        m = URL.search(raw)
        self.urls[tid] = m.group(0).lower().rstrip("/.,;)") if m else ""

    def add_version(self, rev, cits, first_kind):
        """rev: dict(id, parent, ts, user, comment). cits: {text_id: (...)}."""
        ids = set(cits)
        if self.prev is not None and ids == set(self.prev):
            return False
        order = sorted(ids)  # fixed order, so the same input always gives the same lineage numbers
        for tid in order:
            if tid not in self.texts:
                self._new_text(tid, cits[tid])
        prev = self.prev or {}
        cur, used = {}, set()
        fresh = []
        for tid in order:
            lin = self.lineage_of.get(tid)
            if lin is not None and lin not in used:
                cur[tid] = lin; used.add(lin)
            else:
                fresh.append(tid)
        # pair fresh texts with citations that disappeared -> "modified"
        gone = {lin: tid for tid, lin in prev.items() if lin not in used}
        if fresh and gone:
            pairs = []
            gone_items = list(gone.items())
            if len(fresh) * len(gone_items) <= 250000:
                for f in fresh:
                    tf, uf = self.tok[f], self.urls[f]
                    for lin, g in gone_items:
                        if uf and uf == self.urls[g]:
                            pairs.append((2.0, f, lin)); continue
                        tg = self.tok[g]
                        if not tf or not tg:
                            continue
                        inter = len(tf & tg)
                        if not inter:
                            continue
                        jac = inter / len(tf | tg)
                        sub = inter / min(len(tf), len(tg))
                        score = jac if jac >= 0.5 else (0.5 if sub >= 0.9 and min(len(tf), len(tg)) >= 4 else 0)
                        if score:
                            pairs.append((score, f, lin))
            else:  # very large rewrite: only match identical URLs
                by_url = {}
                for lin, g in gone_items:
                    if self.urls[g]:
                        by_url.setdefault(self.urls[g], lin)
                pairs = [(2.0, f, by_url[self.urls[f]]) for f in fresh if self.urls[f] in by_url]
            used_f, used_l = set(), set()
            for score, f, lin in sorted(pairs, key=lambda x: -x[0]):
                if f in used_f or lin in used_l:
                    continue
                cur[f] = lin; used_f.add(f); used_l.add(lin)
            fresh = [f for f in fresh if f not in used_f]
        for tid in fresh:
            self.n_lineages += 1
            cur[tid] = self.n_lineages
        for tid, lin in cur.items():
            self.lineage_of.setdefault(tid, lin)
        self.versions.append({**rev, "kind": first_kind if self.prev is None else "changed",
                              "cites": sorted([lin, tid] for tid, lin in cur.items())})
        self.prev = cur
        return True

    def record(self, revs_since):
        used = {tid for v in self.versions for _, tid in v["cites"]}
        return {"page_id": self.page_id, "title": self.title, "revs_since_start": revs_since,
                "versions": self.versions, "texts": {k: v for k, v in self.texts.items() if k in used}}


# ===================================================== dump file streaming
def unx(b):
    """Undo the dump's XML escaping only (wikitext entities like &nbsp; stay as written)."""
    return (b.replace(b"&lt;", b"<").replace(b"&gt;", b">").replace(b"&quot;", b'"')
             .replace(b"&#039;", b"'").replace(b"&amp;", b"&").decode("utf-8", "replace"))


class DumpScanner:
    """Line-based state machine over a pages-meta-history XML stream."""

    def __init__(self, start_ts, sink, include_redirects=False):
        self.start = start_ts.encode()
        self.sink = sink
        self.include_redirects = include_redirects
        self.buf = b""
        self.in_text = False
        self.parts = []
        self.stats = {"pages": 0, "articles": 0, "articles_written": 0, "revisions": 0,
                      "revisions_since_start": 0, "kept_versions": 0, "hidden_text": 0}
        self._page()

    def _page(self):
        self.title = b""; self.ns = None; self.pid = None; self.redirect = False
        self.in_rev = False; self.rev = {}; self.base = None; self.art = None
        self.prev_fp = None; self.n_since = 0

    def feed(self, chunk):
        data = self.buf + chunk if self.buf else chunk
        pos, n = 0, len(data)
        while pos < n:
            if self.in_text:
                end = data.find(b"</text>", pos)
                if end < 0:
                    cut = max(pos, n - 7)          # "</text>" may straddle chunks
                    self.parts.append(data[pos:cut])
                    pos = cut
                    break
                self.parts.append(data[pos:end + 7])
                pos = end + 7
                self.in_text = False
                self.revision(b"".join(self.parts))
                continue
            nl = data.find(b"\n", pos)
            if nl < 0:
                break
            ln = data[pos:nl]
            pos = nl + 1
            s = ln.lstrip()
            if s.startswith(b"<text") and not (s.endswith(b"/>") or s.endswith(b"</text>")):
                self.in_text = True
                self.parts = [s, b"\n"]
                if not self.in_rev:
                    self.in_text = False
                continue
            self.line(ln)
        self.buf = data[pos:]

    def close(self):
        if self.buf and not self.in_text:
            self.line(self.buf)
        self.buf = b""

    def line(self, ln):
        s = ln.strip()
        if not s.startswith(b"<"):
            return
        if s.startswith(b"<page>"):
            self._page(); self.stats["pages"] += 1
        elif s.startswith(b"</page>"):
            self.end_page()
        elif s.startswith(b"<title>"):
            self.title = s[7:-8]
        elif s.startswith(b"<ns>"):
            self.ns = s[4:-5]
            if self.ns == b"0":
                self.stats["articles"] += 1
        elif s.startswith(b"<redirect"):
            self.redirect = True
        elif s.startswith(b"<revision>"):
            self.in_rev = True; self.rev = {}
        elif s.startswith(b"<id>"):
            if self.in_rev:
                self.rev.setdefault("id", int(s[4:-5]))
            elif self.pid is None:
                self.pid = int(s[4:-5])
        elif not self.in_rev:
            return
        elif s.startswith(b"<parentid>"):
            self.rev["parent"] = int(s[10:-11])
        elif s.startswith(b"<timestamp>"):
            self.rev["ts"] = s[11:31]
        elif s.startswith(b"<username") or s.startswith(b"<ip"):
            self.rev["user"] = b"(hidden)" if s.endswith(b"/>") else re.sub(rb"^<[^>]*>|</[^>]*>$", b"", s)
        elif s.startswith(b"<contributor deleted"):
            self.rev["user"] = b"(hidden)"
        elif s.startswith(b"<comment"):
            self.rev["comment"] = b"" if s.endswith(b"/>") else re.sub(rb"^<[^>]*>|</[^>]*>$", b"", s)
        elif s.startswith(b"<text"):
            self.revision(s)        # single-line or empty text (multi-line handled in feed)

    def _want(self):
        return self.ns == b"0" and (self.include_redirects or not self.redirect)

    def revision(self, raw):
        self.in_rev = False
        self.stats["revisions"] += 1
        if self.ns != b"0":
            return
        if self.rev.get("ts", b"") < self.start:
            self.base = (self.rev, raw)        # remember the latest version before start
            return
        self.n_since += 1
        self.stats["revisions_since_start"] += 1
        if b'deleted="deleted"' in raw[:300] and raw.endswith(b"/>"):
            self.stats["hidden_text"] += 1
            return
        if self.art is None:
            self.art = Article(self.pid, unx(self.title))
            if self.base is not None:
                brev, braw = self.base
                self.base = None
                if not (b'deleted="deleted"' in braw[:300] and braw.endswith(b"/>")):
                    self.prev_fp = fingerprint(braw)
                    self.art.add_version(self._meta(brev), self._cits(braw), "at_start")
        fp = fingerprint(raw)
        if fp == self.prev_fp:
            return
        self.prev_fp = fp
        self.art.add_version(self._meta(self.rev), self._cits(raw), "created")

    @staticmethod
    def _cits(raw):
        i = raw.find(b">")
        body = raw[i + 1:] if i >= 0 and not raw.endswith(b"/>") else b""
        if body.endswith(b"</text>"):
            body = body[:-7]
        return extract_citations(unx(body))

    @staticmethod
    def _meta(r):
        return {"rev_id": r.get("id"), "parent_id": r.get("parent"),
                "ts": r.get("ts", b"").decode(), "user": unx(r.get("user", b"")),
                "comment": unx(r.get("comment", b""))[:500]}

    def end_page(self):
        if self._want():
            if self.art is None and self.base is not None:   # no edits since start
                brev, braw = self.base
                self.art = Article(self.pid, unx(self.title))
                self.art.add_version(self._meta(brev), self._cits(braw), "at_start")
            if self.art is not None and any(v["cites"] for v in self.art.versions):
                rec = self.art.record(self.n_since)
                self.stats["kept_versions"] += len(rec["versions"])
                self.stats["articles_written"] += 1
                self.sink(rec)
        self._page()


def find_7zip():
    for exe in ("7zz", "7z", "7za"):
        p = shutil.which(exe)
        if p:
            return p
    places = ["/opt/homebrew/bin/7zz", "/usr/local/bin/7zz"]
    if os.name == "nt":  # the Windows installer does not add 7-Zip to PATH
        for base in (os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles"),
                     os.environ.get("ProgramFiles(x86)"), r"C:\Program Files", r"C:\Program Files (x86)"):
            if base:
                places.append(os.path.join(base, "7-Zip", "7z.exe"))
    for p in places:
        if os.path.exists(p):
            return p
    return None


def install_7zip_hint():
    if sys.platform == "win32":
        return "install 7-Zip from https://www.7-zip.org (the 64-bit Windows installer)"
    if sys.platform == "darwin":
        return "brew install sevenzip"
    return "install 7-Zip (package 7zip or p7zip-full)"


def stream_7z(path, feed):
    exe = find_7zip()
    if exe:
        # buffered 1 MB reads: unbuffered pipe reads on Windows return only 32 KB at a time (6x slower)
        proc = subprocess.Popen([exe, "x", "-so", path], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, bufsize=1 << 20)
        while True:
            chunk = proc.stdout.read(1 << 20)
            if not chunk:
                break
            feed(chunk)
        if proc.wait() != 0:
            raise RuntimeError(f"7-Zip failed on {path} (exit {proc.returncode})")
        return
    import py7zr  # fallback
    from py7zr.io import Py7zIO, WriterFactory

    class W(Py7zIO):
        def write(self, b): feed(bytes(b)); return len(b)
        def read(self, size=None): return b""
        def seek(self, offset, whence=0): return 0
        def flush(self): pass
        def size(self): return 0

    class F(WriterFactory):
        def create(self, filename): return W()

    with py7zr.SevenZipFile(path, "r") as z:
        z.extractall(factory=F())


def process_part(path, out_dir, start_ts, include_redirects=False):
    """Worker: one dump file -> parts/<name>.jsonl.gz. Returns stats + page list."""
    name = os.path.basename(path).replace(".7z", "")
    final = os.path.join(out_dir, "parts", name + ".jsonl.gz")
    tmp = final + ".tmp"
    pages = []
    t0 = time.time()
    with gzip.open(tmp, "wt", encoding="utf-8", newline="\n", compresslevel=6) as out:
        def sink(rec):
            out.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
            last = rec["versions"][-1]
            pages.append((rec["page_id"], rec["title"], len(rec["versions"]),
                          len(last["cites"]), rec["revs_since_start"]))
        sc = DumpScanner(start_ts, sink, include_redirects)
        stream_7z(path, sc.feed)
        sc.close()
    os.replace(tmp, final)
    st = sc.stats
    st["seconds"] = round(time.time() - t0, 1)
    return name, st, pages


# ==================================================================== index
def db(out_dir):
    con = sqlite3.connect(os.path.join(out_dir, "index.sqlite"))
    con.executescript("""
      CREATE TABLE IF NOT EXISTS parts(name TEXT PRIMARY KEY, size INTEGER, seconds REAL,
          articles INTEGER, versions INTEGER, finished TEXT);
      CREATE TABLE IF NOT EXISTS pages(page_id INTEGER PRIMARY KEY, title TEXT, title_lc TEXT,
          part TEXT, versions INTEGER, refs_now INTEGER, revs_since_start INTEGER);
      CREATE INDEX IF NOT EXISTS pages_title ON pages(title_lc);
      CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);""")
    return con


def save_part(con, name, size, st, pages):
    con.executemany("INSERT OR REPLACE INTO pages VALUES(?,?,?,?,?,?,?)",
                    [(p, t, t.lower(), name, nv, nr, rs) for p, t, nv, nr, rs in pages])
    con.execute("INSERT OR REPLACE INTO parts VALUES(?,?,?,?,?,?)",
                (name, size, st["seconds"], st["articles_written"], st["kept_versions"],
                 datetime.now(timezone.utc).isoformat(timespec="seconds")))
    con.commit()


# ================================================================ downloads
def http():
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    return s


def dump_file_list(dump, wiki="enwiki", base=DUMPS):
    r = http().get(f"{base}/{wiki}/{dump}/dumpstatus.json", timeout=60)
    r.raise_for_status()
    job = r.json()["jobs"].get("metahistory7zdump", {})
    if job.get("status") != "done":
        raise SystemExit(f"The {dump} full-history 7z dump is not finished (status: {job.get('status')}). "
                         f"Pick a finished dump date from {base}/{wiki}/")
    return [{"name": k, **v} for k, v in job["files"].items()]


def md5sum(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 22), b""):
            h.update(b)
    return h.hexdigest()


STOP = threading.Event()  # set on Ctrl+C so running downloads end quickly


def download(item, dl_dir, base, retries=8):
    dest = os.path.join(dl_dir, item["name"])
    if os.path.exists(dest) and os.path.getsize(dest) == item["size"]:
        return dest
    part = dest + ".part"
    url = (base.rstrip("/") + item["url"]) if item["url"].startswith("/") else item["url"]
    s = http()
    wait = 15
    for attempt in range(retries):
        have = os.path.getsize(part) if os.path.exists(part) else 0
        if have > item["size"]:
            os.remove(part); have = 0
        try:
            hdr = {"Range": f"bytes={have}-"} if have else {}
            with s.get(url, headers=hdr, stream=True, timeout=120) as r:
                if r.status_code == 416:
                    have = item["size"]
                else:
                    if r.status_code in (429, 503):
                        raise IOError(f"server busy ({r.status_code})")
                    r.raise_for_status()
                    mode = "ab" if (have and r.status_code == 206) else "wb"
                    with open(part, mode) as f:
                        for chunk in r.iter_content(1 << 20):
                            if STOP.is_set():
                                raise RuntimeError("stopped")
                            f.write(chunk)
            if os.path.getsize(part) == item["size"]:
                if item.get("md5") and md5sum(part) != item["md5"]:
                    os.remove(part)
                    raise IOError("checksum mismatch, downloading again")
                os.replace(part, dest)
                return dest
        except Exception as e:
            if STOP.is_set():
                raise RuntimeError("stopped")
            print(f"  download {item['name']}: {e}; retry in {wait}s", flush=True)
            STOP.wait(wait); wait = min(wait * 2, 600)
    raise RuntimeError(f"could not download {item['name']}")


# ===================================================================== run
def keep_awake():
    """Stop the computer from sleeping while this process runs (ends by itself when it exits)."""
    if sys.platform == "darwin" and shutil.which("caffeinate"):
        subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    elif sys.platform == "win32":
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        try:
            import ctypes
            ok = ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        except Exception:
            ok = 0
        if not ok:
            print("Note: could not stop Windows from sleeping. Set sleep to 'Never' in the power settings.")


def fmt_h(sec):
    sec = int(sec)
    return f"{sec // 3600}h{(sec % 3600) // 60:02d}m"


def fmt_long(sec):
    return fmt_h(sec) + (f" (about {sec / 86400:.1f} days)" if sec >= 86400 else "")


def set_meta(con, **kv):
    con.executemany("INSERT OR REPLACE INTO meta VALUES(?, ?)", [(k, str(v)) for k, v in kv.items()])


def command_line(args):
    """How to type a command for this tool on this computer."""
    def q(x):
        return f'"{x}"' if (not x or re.search(r"""[\s"'&;|<>()$`]""", x)) else x
    exe = "py" if sys.platform == "win32" else "python3"
    return " ".join([exe, q(sys.argv[0])] + [q(x) for x in args])


def progress_report(con):
    """Lines describing overall progress and the time-left estimate (used by run and status)."""
    meta = dict(con.execute("SELECT k, v FROM meta"))
    n, size = con.execute("SELECT COUNT(*), COALESCE(SUM(size),0) FROM parts").fetchone()
    tot_files = int(meta.get("total_files", 0) or 0)
    tot_bytes = int(meta.get("total_bytes", 0) or 0)
    wall = float(meta.get("wall_seconds", 0) or 0)
    done_bytes = int(meta.get("bytes_processed", 0) or 0)
    lines = [f"files done: {n}" + (f" of {tot_files} ({size / tot_bytes:.1%} of the data)" if tot_bytes else "")]
    if wall:
        lines.append(f"batches run: {meta.get('batch', 0)}, wall-clock time across all of them: {fmt_h(wall)}")
    if wall and done_bytes and tot_bytes:
        left = max(0, tot_bytes - size)
        if left:
            lines.append(f"at this speed the rest of the dump needs about {fmt_long(wall / done_bytes * left)}")
    return lines


def cmd_run(a):
    out = os.path.expanduser(a.out)
    a.downloads = max(1, a.downloads)
    a.workers = max(1, a.workers)
    os.makedirs(os.path.join(out, "parts"), exist_ok=True)
    dl_dir = os.path.join(out, "downloads")
    os.makedirs(dl_dir, exist_ok=True)
    con = db(out)
    start_ts = a.start if "T" in a.start else a.start + "T00:00:00Z"
    con.execute("INSERT OR REPLACE INTO meta VALUES('start', ?)", (start_ts,))
    con.commit()
    done = {r[0] for r in con.execute("SELECT name FROM parts")}
    keep_awake()
    if not find_7zip():
        try:
            import py7zr  # noqa: F401
        except ImportError:
            raise SystemExit(f"7-Zip not found. To fix: {install_7zip_hint()}")
        print(f"Note: 7-Zip not found, using the much slower py7zr. To fix: {install_7zip_hint()}")

    if a.files:  # local files, no download
        items = [{"name": os.path.basename(p), "path": os.path.abspath(p), "size": os.path.getsize(p)}
                 for p in a.files]
    else:
        items = dump_file_list(a.dump, base=DUMPS)
        con.execute("INSERT OR REPLACE INTO meta VALUES('dump', ?)", (a.dump,))
        con.execute("INSERT OR REPLACE INTO meta VALUES('total_files', ?)", (len(items),))
        con.execute("INSERT OR REPLACE INTO meta VALUES('total_bytes', ?)", (sum(i["size"] for i in items),))
        con.commit()
        if a.limit_files:
            items = sorted(items, key=lambda i: i["size"])[:a.limit_files]
        else:
            items = sorted(items, key=lambda i: -i["size"])  # big files first, small ones fill the tail
    todo = [i for i in items if i["name"].replace(".7z", "") not in done]
    n_left = len(todo)
    if a.batch:
        todo = todo[:max(1, a.batch)]
    print(f"{len(items) - n_left} of {len(items)} files already done; {n_left} to go"
          + (f", {len(todo)} in this batch" if a.batch else "") +
          f". Workers: {a.workers}, parallel downloads: {0 if a.files else a.downloads}. Output: {out}", flush=True)
    if not todo:
        return
    # every run is one batch; its state lives in the meta table and is saved after each file
    meta = dict(con.execute("SELECT k, v FROM meta"))
    batch_no = int(meta.get("batch", 0) or 0) + 1
    wall0 = float(meta.get("wall_seconds", 0) or 0)
    bytes0 = int(meta.get("bytes_processed", 0) or 0)
    batch_files = []
    set_meta(con, batch=batch_no, batch_files="[]",
             batch_started=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    con.commit()
    print(f"Batch {batch_no}.", flush=True)
    t_start = time.time()
    bytes_done = 0
    bytes_total = sum(i["size"] for i in todo)
    queue = list(todo)
    dl_pool = cf.ThreadPoolExecutor(max(1, a.downloads))
    pr_pool = cf.ProcessPoolExecutor(a.workers)
    dls, procs = {}, {}
    ready = []  # downloaded, waiting for a worker
    limit_ahead = a.workers + a.downloads  # files on disk not yet processed
    failed = []
    stopped = False
    try:
        while queue or dls or procs or ready:
            while queue and len(dls) < a.downloads and len(dls) + len(ready) + len(procs) < limit_ahead:
                it = queue.pop(0)
                if "path" in it:
                    ready.append((it, it["path"]))
                else:
                    dls[dl_pool.submit(download, it, dl_dir, a.mirror or DUMPS)] = it
            while ready and len(procs) < a.workers:
                it, path = ready.pop(0)
                procs[pr_pool.submit(process_part, path, out, start_ts, a.include_redirects)] = (it, path)
            if not dls and not procs:
                continue
            # wake up every 2 s so Ctrl+C is noticed at once (Windows does not interrupt the wait)
            fin, _ = cf.wait(list(dls) + list(procs), timeout=2, return_when=cf.FIRST_COMPLETED)
            for f in fin:
                if f in dls:
                    it = dls.pop(f)
                    try:
                        ready.append((it, f.result()))
                    except Exception as e:
                        print(f"FAILED download {it['name']}: {e}", flush=True); failed.append(it["name"])
                else:
                    it, path = procs.pop(f)
                    try:
                        name, st, pages = f.result()
                    except Exception as e:
                        print(f"FAILED processing {it['name']}: {e}", flush=True); failed.append(it["name"])
                        continue
                    bytes_done += it["size"]
                    batch_files.append(name)
                    set_meta(con, batch_files=json.dumps(batch_files), bytes_processed=bytes0 + bytes_done,
                             wall_seconds=round(wall0 + time.time() - t_start, 1))
                    save_part(con, name, it["size"], st, pages)  # commits the meta values too
                    if "path" not in it and not a.keep_downloads:
                        os.remove(path)
                    el = time.time() - t_start
                    eta = el / bytes_done * (bytes_total - bytes_done) if bytes_done else 0
                    n_done = con.execute("SELECT COUNT(*) FROM parts").fetchone()[0]
                    print(f"[{n_done}/{len(items)}] {name}: {st['articles_written']} articles, "
                          f"{st['kept_versions']} versions kept of {st['revisions_since_start']} since start, "
                          f"{st['seconds']:.0f}s | elapsed {fmt_h(el)}, est. left {fmt_h(eta)}", flush=True)
    except KeyboardInterrupt:
        stopped = True
        STOP.set()
        print("\nStopping. Finished files are saved; run the same command again to continue.")
        pr_pool.shutdown(wait=False, cancel_futures=True)
        dl_pool.shutdown(wait=False, cancel_futures=True)
    finally:
        set_meta(con, wall_seconds=round(wall0 + time.time() - t_start, 1))
        con.commit()
    if stopped:
        raise SystemExit(1)
    pr_pool.shutdown(); dl_pool.shutdown()
    print(f"\nBatch {batch_no} finished: {len(batch_files)} file(s) in {fmt_h(time.time() - t_start)}.")
    if failed:
        print(f"{len(failed)} file(s) failed: {', '.join(failed)}. They will be retried by the next run.")
    for ln in progress_report(con):
        print(ln)
    done = {r[0] for r in con.execute("SELECT name FROM parts")}
    remaining = sum(1 for i in items if i["name"].replace(".7z", "") not in done)
    if a.batch and remaining > 0 and a.batch < 10:
        print("(Small batches start and end with idle workers, so this estimate is on the high side.)")
    print("Next:")
    if batch_files:
        print("  check this batch:  " + command_line(["check", "--out", a.out, "--last-batch", "--sample", "10"]))
    if remaining > 0:
        print(f"  {'next batch:' if a.batch else 'run again:'}        " + command_line(sys.argv[1:])
              + f"   ({remaining} file(s) left)")
    else:
        print(f"  All {len(items)} files of this run are done. Export articles with: "
              + command_line(["export", "Albert Einstein", "--out", a.out]))


def cmd_status(a):
    out = os.path.expanduser(a.out)
    con = db(out)
    meta = dict(con.execute("SELECT k, v FROM meta"))
    n, secs, arts, vers, size = con.execute(
        "SELECT COUNT(*), COALESCE(SUM(seconds),0), COALESCE(SUM(articles),0), COALESCE(SUM(versions),0), "
        "COALESCE(SUM(size),0) FROM parts").fetchone()
    tb = int(meta.get("total_bytes", 0) or 0)
    print(f"dump {meta.get('dump', '?')}, start {meta.get('start', '?')}")
    for ln in progress_report(con):
        print(ln)
    if meta.get("batch"):
        print(f"latest batch: {meta['batch']}, started {meta.get('batch_started', '?')}, "
              f"files finished in it: {len(json.loads(meta.get('batch_files') or '[]'))}")
    print(f"articles with references: {arts:,}   kept versions: {vers:,}")
    if n and tb:
        print(f"processing time so far: {fmt_h(secs)} of single-core time")
    used = sum(os.path.getsize(os.path.join(out, "parts", f)) for f in os.listdir(os.path.join(out, "parts")))
    print(f"output size: {used / 1e9:.2f} GB")


# =================================================================== export
EXPORT_HEADER = ["article", "version_id", "date_utc", "editor", "edit_summary", "status",
                 "citation_id", "citation_lineage", "previous_citation_id", "type", "citation_template",
                 "title", "author", "website_publisher", "pub_date", "url", "doi_isbn"]


def find_page(con, title):
    t = title.strip().replace("_", " ")
    row = con.execute("SELECT page_id, title, part FROM pages WHERE title = ?", (t,)).fetchone()
    if not row:
        row = con.execute("SELECT page_id, title, part FROM pages WHERE title_lc = ?", (t.lower(),)).fetchone()
    return row


def load_record(out, part, page_id):
    prefix = '{"page_id":%d,' % page_id
    with gzip.open(os.path.join(out, "parts", part + ".jsonl.gz"), "rt", encoding="utf-8") as f:
        for ln in f:
            if ln.startswith(prefix):
                return json.loads(ln)
    return None


# Notes editors put next to a source; they say nothing about what kind of source it is.
NOT_A_SOURCE_TYPE = frozenset("""dead link,deadlink,webarchive,wayback,archive.today,archive today,bare url,
bare url inline,bare url pdf,cbignore,subscription required,registration required,paywall,
better source needed,citation needed,full citation needed,failed verification,page needed,
verify source,clarify,when,who,cn,sps,unreliable source""".replace("\n", "").split(","))
CITE_NAME = re.compile(r"(?i)(cite|citation)(?![a-z])")


def declared_template(kind, raw, shown):
    """The template the editor used for this source, exactly as typed (e.g. 'cite news').
    The first 'cite ...' template if there is one, else the first template that is not just a note
    (like 'dead link'); blank when there is none (plain-text reference)."""
    if kind in ("sfn", "note"):
        m = re.match(r"\{\{\s*([^|}]+?)\s*[|}]", raw)
        return m.group(1) if m else ""
    try:
        names = [norm(str(tp.name)) for tp in mwparserfromhell.parse(raw).filter_templates(recursive=False)]
    except Exception:
        names = [norm(n) for n in re.findall(r"\{\{\s*([^|}{]+?)\s*[|}]", raw)]
    names = [n for n in names if n.lower().replace("_", " ") not in NOT_A_SOURCE_TYPE]
    for n in names:
        if CITE_NAME.match(n):
            return n
    return names[0] if names else ""


def export_rows(rec):
    """Yield CSV rows: every kept version with its full citation list."""
    texts = {tid: {**t, **citation_details(t["kind"], t["raw"])} for tid, t in rec["texts"].items()}
    prev = {}          # lineage -> text_id in previous kept version
    seen = set()       # lineages seen at any earlier point
    for i, v in enumerate(rec["versions"]):
        cur = {lin: tid for lin, tid in v["cites"]}
        ts = v["ts"].replace("T", " ").replace("Z", "")
        meta = [rec["title"], v["rev_id"], ts, v["user"], v["comment"]]
        rows = []
        for lin, tid in sorted(cur.items()):
            if i == 0:
                st, before = ("at start" if v["kind"] == "at_start" else "added"), ""
            elif lin not in prev:
                st, before = ("re-added" if lin in seen else "added"), ""
            elif prev[lin] != tid:
                st, before = "modified", prev[lin]
            else:
                st, before = "unchanged", ""
            rows.append((st, tid, lin, before))
        rows += [("removed", tid, lin, "") for lin, tid in sorted(prev.items()) if lin not in cur]
        for st, tid, lin, before in rows:
            d = texts[tid]
            yield meta + [st, tid, f'{rec["page_id"]}-{lin}', before,
                          {"ref": "ref", "sfn": "short citation (sfn)", "note": "explanatory note",
                           "template": "template citation"}[d["kind"]],
                          declared_template(d["kind"], d["raw"], d["citation_template"]),
                          d["title"], d["author"], d["website_publisher"], d["pub_date"], d["url"],
                          d["doi"] or d["isbn"]]
        seen |= set(cur)
        prev = cur


def safe_filename(t):
    return re.sub(r"[^\w .\-]", "", t, flags=re.U).strip()[:150] or "article"


def cmd_export(a):
    out = os.path.expanduser(a.out)
    con = db(out)
    titles = list(a.titles)
    if a.titles_file:
        titles += [ln.strip() for ln in open(a.titles_file, encoding="utf-8-sig") if ln.strip()]
    dest = os.path.expanduser(a.dest) if a.dest else os.path.join(out, "exports")
    os.makedirs(dest, exist_ok=True)
    for t in titles:
        row = find_page(con, t)
        if not row:
            print(f"not found (or no references, or its file is not processed yet): {t}")
            continue
        pid, title, part = row
        rec = load_record(out, part, pid)
        path = os.path.join(dest, safe_filename(title) + ".csv")
        n = 0
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(EXPORT_HEADER)
            for r in export_rows(rec):
                w.writerow(r); n += 1
        if a.with_citation_text:
            with open(path[:-4] + " - citations.csv", "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["citation_id", "type", "ref_name", "group", "citation_template", "title", "author",
                            "website_publisher", "pub_date", "access_date", "url", "archive_url", "doi", "isbn",
                            "original_citation_text"])
                for tid, t in rec["texts"].items():
                    d = {**t, **citation_details(t["kind"], t["raw"])}
                    w.writerow([tid, d["kind"], d["name"], d["group"], d["citation_template"], d["title"],
                                d["author"], d["website_publisher"], d["pub_date"], d["access_date"], d["url"],
                                d["archive_url"], d["doi"], d["isbn"], d["raw"]])
        print(f"{title}: {len(rec['versions'])} versions, {n:,} rows -> {path}")


# ==================================================================== check
def cmd_check(a):
    """Compare our citations for the latest version with what Wikipedia renders."""
    from html.parser import HTMLParser
    out = os.path.expanduser(a.out)
    con = db(out)
    rows = con.execute("SELECT page_id, title, part FROM pages WHERE refs_now > 0").fetchall()
    if not rows:
        raise SystemExit("nothing processed yet")
    if a.last_batch:
        meta = dict(con.execute("SELECT k, v FROM meta"))
        names = set(json.loads(meta.get("batch_files") or "[]"))
        rows = [r for r in rows if r[2] in names]
        if not rows:
            raise SystemExit("the latest batch has no finished files with references yet")
        print(f"Checking articles from batch {meta.get('batch')} ({len(names)} file(s)).")
    random.seed(a.seed)
    sample = random.sample(rows, min(a.sample, len(rows)))
    s = http()

    class RefList(HTMLParser):
        def __init__(self):
            super().__init__(); self.depth = 0; self.items = []; self.cur = None; self.li = 0

        def handle_starttag(self, tag, attrs):
            at = dict(attrs)
            if tag == "ol" and "references" in (at.get("class") or "").split():
                self.depth += 1
            elif self.depth and tag == "li" and self.cur is None:
                self.cur = {"text": [], "urls": set()}; self.li = 1
            elif self.cur is not None:
                if tag == "li":
                    self.li += 1
                if tag == "a" and "external" in (at.get("class") or "") and at.get("href"):
                    self.cur["urls"].add(re.sub(r"^https?://(www\.)?", "", at["href"].lower()).rstrip("/"))

        def handle_endtag(self, tag):
            if self.cur is not None and tag == "li":
                self.li -= 1
                if self.li == 0:
                    self.items.append(self.cur); self.cur = None
            elif tag == "ol" and self.depth:
                self.depth -= 1

        def handle_data(self, d):
            if self.cur is not None:
                self.cur["text"].append(d)

    tot_shown = tot_found = 0
    for pid, title, part in sample:
        rec = load_record(out, part, pid)
        v = rec["versions"][-1]
        ours = []
        for _, tid in v["cites"]:
            d = rec["texts"][tid]
            ours.append(({re.sub(r"^https?://(www\.)?", "", u.lower().rstrip(".,;)")).rstrip("/")
                          for u in URL.findall(d["raw"])},
                         {w.lower() for w in WORD.findall(d["raw"] + " " + readable(d["raw"]))}))
        wait, r = 10, None
        for _ in range(8):
            time.sleep(1.5)
            r = s.get(API, params={"action": "parse", "oldid": v["rev_id"], "prop": "text", "format": "json",
                                   "formatversion": 2, "disableeditsection": 1}, timeout=120)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(wait); wait = min(wait * 2, 120); continue
            break
        if r is None or r.status_code != 200 or "parse" not in r.json():
            print(f"  skip {title}: HTTP {r.status_code if r is not None else '?'}"); continue
        p = RefList(); p.feed(r.json()["parse"]["text"])
        found = 0
        for it in p.items:
            words = {w.lower() for w in WORD.findall(" ".join(it["text"]))}
            if any((it["urls"] & u) or (words and len(words & w) / len(words) >= 0.6) for u, w in ours):
                found += 1
        tot_shown += len(p.items); tot_found += found
        print(f"  {title[:50]:50} found {found:4} of {len(p.items):4} shown")
    if tot_shown:
        print(f"Overall: {tot_found:,} of {tot_shown:,} references Wikipedia displays were found "
              f"({tot_found / tot_shown:.1%}).")


# ===================================================================== main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="download and process the dump (resumable)")
    r.add_argument("--out", required=True, help="output folder, e.g. ~/wikirefs")
    r.add_argument("--dump", default="20261101", help="dump date (default 20261101)")
    r.add_argument("--start", default="2017-01-01", help="start date YYYY-MM-DD (default 2017-01-01)")
    r.add_argument("--workers", type=int, default=6, help="files processed at once (default 6)")
    r.add_argument("--downloads", type=int, default=2, help="parallel downloads (default 2)")
    r.add_argument("--mirror", help="mirror base URL that serves /enwiki/<date>/... (default dumps.wikimedia.org)")
    r.add_argument("--limit-files", type=int, help="only the N smallest files (for a trial run)")
    r.add_argument("--batch", type=int, metavar="N",
                   help="process the next N unfinished files (biggest first), then stop; "
                        "run the same command again for the next N")
    r.add_argument("--files", nargs="+", help="process these local .7z files instead of downloading")
    r.add_argument("--keep-downloads", action="store_true", help="do not delete .7z files after processing")
    r.add_argument("--include-redirects", action="store_true")
    r.set_defaults(fn=cmd_run)

    s = sub.add_parser("status", help="show progress")
    s.add_argument("--out", required=True)
    s.set_defaults(fn=cmd_status)

    e = sub.add_parser("export", help="write articles to CSV")
    e.add_argument("titles", nargs="*", help='article titles, e.g. "Albert Einstein"')
    e.add_argument("--titles-file", help="text file with one title per line")
    e.add_argument("--out", required=True, help="the folder used for run")
    e.add_argument("--dest", help="where to write CSVs (default <out>/exports)")
    e.add_argument("--with-citation-text", action="store_true",
                   help="also write a file with each citation's original wiki text")
    e.set_defaults(fn=cmd_export)

    c = sub.add_parser("check", help="compare a sample with what Wikipedia displays")
    c.add_argument("--out", required=True)
    c.add_argument("--sample", type=int, default=20)
    c.add_argument("--seed", type=int, default=1)
    c.add_argument("--last-batch", action="store_true", help="only sample articles from the latest batch")
    c.set_defaults(fn=cmd_check)

    for stream in (sys.stdout, sys.stderr):  # never crash on a title the console cannot show
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
