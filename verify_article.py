"""verify_article.py - independent check of one exported article CSV against live Wikipedia.

Usage:  python3 verify_article.py "1975 Italian Army reforms" "~/wikirefs/exports/1975 Italian Army reforms.csv"
Needs:  pip3 install requests mwparserfromhell beautifulsoup4
Takes a few minutes per article (Wikipedia rate-limits its API). END below must match
the dump date you processed (dump 20261101 -> 2026-11-01).


1. Fetch every revision since START up to the dump date, with wikitext, from the API
   (a different source from the dump the CSV was built from).
2. Extract references with mwparserfromhell (a different parser from the scanner's regexes).
3. Compare: which versions changed references, and the exact reference set per version.
4. Compare every kept version with the reference list Wikipedia renders.
"""
import csv, collections, hashlib, json, re, sys, time
import requests, mwparserfromhell
from bs4 import BeautifulSoup

import os
TITLE, CSV_PATH = sys.argv[1], os.path.expanduser(sys.argv[2])
START, END = "2017-01-01T00:00:00Z", "2026-11-01T00:00:00Z"
API = "https://en.wikipedia.org/w/api.php"
S = requests.Session(); S.headers["User-Agent"] = "WikiRefHistoryCollector/1.0 (verification)"


def api(**p):
    p.update(format="json", formatversion="2"); wait = 10
    for _ in range(12):
        time.sleep(1.2)
        r = S.get(API, params=p, timeout=120)
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(wait); wait = min(wait * 2, 120); continue
        return r.json()
    raise RuntimeError("rate limited")


def tid(kind, key):  # same ID formula as the scanner, so sets can be compared exactly
    return hashlib.blake2b(f"{kind}\x00{key}".encode(), digest_size=8).hexdigest()


norm = lambda s: re.sub(r"\s+", " ", s).strip()


def refs_independent(text):
    code = mwparserfromhell.parse(text)
    for c in code.filter_comments():
        try: code.remove(c)
        except ValueError: pass
    out = set()
    for t in code.filter_tags(matches=lambda n: str(n.tag).strip().lower() == "ref"):
        if t.self_closing or t.contents is None: continue
        body = str(t.contents).strip()
        if body: out.add(tid("ref", norm(body)))
    for t in code.filter_templates():
        n = str(t.name).strip().lower()
        if re.fullmatch(r"sfnm?p?", n):
            out.add(tid("sfn", norm(str(t)[2:-2][len(str(t.name)):])))
        elif re.fullmatch(r"efn[\w-]*|refn|notetag", n):
            out.add(tid("note", norm(str(t)[2:-2][len(str(t.name)):])))
    return out


# --- CSV versions
rows = list(csv.DictReader(open(CSV_PATH, encoding="utf-8-sig")))
csv_sets = collections.OrderedDict()
for r in rows:
    s = csv_sets.setdefault(int(r["version_id"]), set())
    if r["status"] != "removed": s.add(r["citation_id"])

# --- all revisions since START from the API
CACHE = "verify_cache_" + re.sub(r"\W", "_", TITLE) + ".json"
revs, p = [], dict(action="query", prop="revisions", titles=TITLE, rvprop="ids|timestamp|content",
                   rvslots="main", rvlimit=50, rvstart=START, rvend=END, rvdir="newer")
if os.path.exists(CACHE):
    revs, base = json.load(open(CACHE))
else:
  while True:
    d = api(**p)
    revs += d["query"]["pages"][0].get("revisions", [])
    print(f"  fetched {len(revs)} revisions", flush=True)
    if "continue" not in d: break
    p.update(d["continue"])
if not os.path.exists(CACHE):
  base = api(action="query", prop="revisions", titles=TITLE, rvprop="ids|timestamp|content",
           rvslots="main", rvlimit=1, rvstart=START, rvdir="older")["query"]["pages"][0].get("revisions", [])
  json.dump([revs, base], open(CACHE, "w"))
print(f"API: {len(revs)} revisions since 2017 (+{len(base)} version live at start)")

changed, prev = [], None
for rv in base + revs:
    txt = rv["slots"]["main"].get("content")
    if txt is None: continue
    s = refs_independent(txt)
    if prev is None or s != prev:
        changed.append((rv["revid"], rv["timestamp"], s))
    prev = s
ind = collections.OrderedDict((r, s) for r, _, s in changed)

print(f"versions where references changed - independent: {len(ind)}, CSV: {len(csv_sets)}")
only_ind = [r for r in ind if r not in csv_sets]
only_csv = [r for r in csv_sets if r not in ind]
print("  in independent check but missing from CSV:", only_ind or "none")
print("  in CSV but not found by independent check:", only_csv or "none")
mism = 0
for r in csv_sets:
    if r in ind and ind[r] != csv_sets[r]:
        mism += 1
        print(f"  version {r}: refs differ: missing from CSV {len(ind[r] - csv_sets[r])}, "
              f"extra in CSV {len(csv_sets[r] - ind[r])}")
print(f"  versions with identical reference sets: {sum(1 for r in csv_sets if r in ind and ind[r] == csv_sets[r])} "
      f"of {len(csv_sets)}")

# --- rendered reference lists for every kept version
print("\nrendered reference list per kept version:")
by_id = collections.defaultdict(list)
for r in rows:
    if r["status"] != "removed": by_id[int(r["version_id"])].append(r)
tot_s = tot_f = 0
for vid, rs in by_id.items():
    d = api(action="parse", oldid=vid, prop="text", disableeditsection=1)
    soup = BeautifulSoup(d["parse"]["text"], "html.parser")
    items = [li for ol in soup.select("ol.references") for li in ol.find_all("li", recursive=False)]
    ours = [({re.sub(r"^https?://(www\.)?", "", r["url"].lower()).rstrip("/")} - {""},
             {w for w in re.findall(r"[^\W_]{3,}", (r["title"] + " " + r["author"] + " " +
                                                    r["website_publisher"]).lower())}) for r in rs]
    found = 0
    for li in items:
        txt = li.get_text(" ", strip=True).lower()
        urls = {re.sub(r"^https?://(www\.)?", "", a["href"].lower()).rstrip("/")
                for a in li.select("a.external[href]")}
        words = set(re.findall(r"[^\W_]{3,}", txt))
        if any((urls & u) or (w and len(w & words) / len(w) >= 0.6) for u, w in ours):
            found += 1
    tot_s += len(items); tot_f += found
    print(flush=True)
    print(f"  {vid}  {rs[0]['date_utc'][:10]}  CSV refs {len(rs):4}  shown {len(items):4}  matched {found:4}")
print(f"overall matched {tot_f} of {tot_s} shown ({tot_f / tot_s:.1%})")
