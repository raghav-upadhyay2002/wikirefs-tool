# wikirefs: every reference in every English Wikipedia article since 2017

`wikirefs.py` reads Wikipedia's complete edit history and records, for every
article, the version live on 1 January 2017 and every later version in which the
references changed, with the full list of references in each of those versions.

---

## 1. One-time setup on your Mac

Open **Terminal** and run:

```bash
# Homebrew (skip if you already have it: check with `brew --version`)
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"

# Python and the fast 7-Zip decompressor
brew install python sevenzip

# Python packages
pip3 install requests mwparserfromhell
```

Put `wikirefs.py` in a folder, e.g. `~/wikirefs-tool/`, and `cd` into it.

**Disk space:** keep about **50 GB free**. Downloads are deleted as soon as each
file is processed; the finished output for all of Wikipedia should be roughly 20–40 GB.

---

## 2. Trial run first (about 10–20 minutes)

```bash
python3 wikirefs.py run --out ~/wikirefs --limit-files 3
```

This downloads and processes the 3 smallest of the 989 history files. Then look at
an article from them:

```bash
python3 wikirefs.py status --out ~/wikirefs
python3 wikirefs.py check  --out ~/wikirefs --sample 10
```

`check` picks 10 processed articles and compares the references found with the
reference lists Wikipedia displays (expect around 99%).

---

## 3. The full run (about 15–24 hours)

```bash
python3 wikirefs.py run --out ~/wikirefs --workers 6 --downloads 2
```

- Keep the Mac **plugged in**. The script stops it from sleeping while it runs
  (via macOS `caffeinate`), but closing the lid on battery will still pause it.
- It prints one line per finished file with an estimate of the time left.
- **Stopping and resuming:** press `Ctrl+C` at any time. Run the same command again
  later and it continues from where it stopped; finished files are never redone.
- `--workers 6` = files processed at once. Each worker uses about 1.5 cores (Python
  plus 7-Zip), so 6 suits a 10- or 12-core M2 Pro. Going higher will not help.
- `--downloads 2` = parallel downloads. Wikimedia asks for no more than 2–3.
  If downloads are the bottleneck, use a mirror closer to you (list at
  https://dumps.wikimedia.org/mirrors.html) with
  `--mirror https://<mirror-host>/<path-that-contains-enwiki>`.
- Check progress from a second Terminal window: `python3 wikirefs.py status --out ~/wikirefs`

---

## 4. Getting an article's references

```bash
python3 wikirefs.py export "Albert Einstein" --out ~/wikirefs
python3 wikirefs.py export "Allah" "Apollo 11" "Bitumen" --out ~/wikirefs
python3 wikirefs.py export --titles-file my_titles.txt --out ~/wikirefs
```

CSV files appear in `~/wikirefs/exports/`. Add `--with-citation-text` to also get a
second file with each citation's exact original wiki text.

### Columns in an article's CSV

One row per reference per kept version.

| Column | Meaning |
|---|---|
| article | Article title |
| version_id | Wikipedia's ID for that version |
| date_utc | When the version was saved |
| editor | Who saved it |
| edit_summary | The editor's note |
| status | see below |
| citation_id | ID of this exact citation text |
| citation_lineage | ID of the citation across its whole life in the article, stays the same when it is edited |
| previous_citation_id | for `modified` rows: the citation text it replaced |
| type | `ref`, `short citation (sfn)`, `explanatory note`, or `template citation` |
| title, author, website_publisher, pub_date, url, doi_isbn | details of the cited source |

**status**

| Value | Meaning |
|---|---|
| at start | already in the article on the start date (1 Jan 2017) |
| added | new in this version |
| unchanged | same as in the previous kept version |
| modified | the same citation, edited (e.g. new access date, fixed typo) |
| removed | was in the previous kept version, gone in this one |
| re-added | was removed earlier and came back |

The first version of an older article is the one that was live on 1 Jan 2017, so
its date can be in 2016. Articles created later start at their first version.

To get an article's full reference list at any moment: filter to one `version_id`
and drop the `removed` rows.

---

## 4b. Verifying one article independently

`verify_article.py` re-checks an exported CSV against live Wikipedia, using a
different data source (the Wikipedia API) and a different parser:

```bash
pip3 install beautifulsoup4
python3 verify_article.py "Allah" "~/wikirefs/exports/Allah.csv"
```

It reports whether every version where references changed is in the CSV, whether
each version's reference list is identical, and how each version compares with the
reference list Wikipedia displays.

---

## 5. Where things are

```
~/wikirefs/
  index.sqlite     which file each article is in, plus progress
  parts/           the data: one .jsonl.gz per Wikipedia history file
  downloads/       temporary; files are deleted after processing
  exports/         CSVs you export
```

Each line in `parts/*.jsonl.gz` is one article as JSON:
`{page_id, title, revs_since_start, versions:[{rev_id, parent_id, ts, user, comment,
kind, cites:[[lineage, citation_id], ...]}], texts:{citation_id: {kind, name, group, raw}}}`.
Citation details (title, author, URL...) are worked out from `raw` when you export;
for bulk analysis call `citation_details(kind, raw)` from `wikirefs.py`.

Displayed vs. stored counts: if editors paste the same citation twice in full,
Wikipedia lists it twice; this tool stores it once.

---

## 6. What counts as a reference, and known limits

Captured:
- every `<ref>…</ref>` citation (including list-defined references)
- short citations `{{sfn}}`, `{{sfnp}}`, `{{sfnm}}`
- notes `{{efn}}`, `{{refn}}`, `{{NoteTag}}`, `{{#tag:ref}}`
- templates listed in `TEMPLATE_CITATIONS` at the top of the script
  (currently `{{UN_Population|ref}}`); add others there if you find them

Not captured:
- references inserted invisibly by other templates (infoboxes, climate tables,
  dictionary templates). In testing these were about 0.5% of displayed references.
- references inside `<!-- comments -->` (they are not shown to readers).

"Modified" matching: a citation is treated as the same, edited, when it keeps its
URL or shares most of its words with one that disappeared in the same edit.

Source data: Wikimedia's `pages-meta-history` dumps, https://dumps.wikimedia.org/enwiki/
(content licensed CC BY-SA 4.0).
