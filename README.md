# wikirefs: every reference in every English Wikipedia article since 2017

`wikirefs.py` reads Wikipedia's complete edit history and records, for every
article, the version live on 1 January 2017 and every later version in which the
references changed, with the full list of references in each of those versions.

---

## 1. One-time setup

### 1a. On a Mac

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

### 1b. On Windows

1. **Python:** download it from https://www.python.org/downloads/ and run the installer.
   On the first screen tick **"Add python.exe to PATH"**, then click *Install Now*.
2. **7-Zip:** install the 64-bit version from https://www.7-zip.org. The tool finds it in
   `C:\Program Files\7-Zip` by itself. Without it, the run falls back to a pure-Python
   decompressor that is several times slower, and it prints a note saying so.
3. Open **PowerShell** (Start menu, type "PowerShell") and install the Python packages:

   ```powershell
   py -m pip install requests mwparserfromhell
   ```
4. Get the code, e.g. `git clone https://github.com/<your-account>/wikirefs` (or download
   the ZIP from GitHub and unpack it), then `cd wikirefs`.

**All commands in this README work in PowerShell if you type `py` instead of `python3`**, e.g.
`py wikirefs.py status --out ~/wikirefs`. `~/wikirefs` means the folder `wikirefs` in your
user folder (`C:\Users\<you>\wikirefs`); to use another drive, give a full path such as
`--out D:\wikirefs`.

**Power settings for a long run** (Settings → System → Power & battery):
- *Screen, sleep and hibernate timeouts*: set "when plugged in, put my device to sleep after" to **Never**.
- *Lid and power button controls*: set "when I close the lid" (plugged in) to **Do nothing**.
- Pause Windows Update for a week (Settings → Windows Update → Pause updates), so an automatic
  restart does not stop the run. (A stopped run resumes fine, but you lose the time until you notice.)
- Keep the laptop plugged in, on a hard surface: laptops slow down when they get hot.

While it runs, the script itself also asks Windows not to sleep, but it cannot stop sleep
caused by closing the lid, so the settings above still matter.

**Disk space:** keep about **50 GB free** on the drive of the output folder. Downloads
are deleted as soon as each file is processed (at most about 6 GB of them are on disk at
once); the finished output for all of Wikipedia is about 21 GB (measured). Back it up
when the run is finished.

---

## 2. Trial run first (about 10–20 minutes)

```bash
python3 wikirefs.py run --out ~/wikirefs --limit-files 3
```

This downloads and processes the 3 smallest of the 989 history files. (A trial picks
the smallest files; the real run does the biggest first.) Then look at an article from them:

```bash
python3 wikirefs.py status --out ~/wikirefs
python3 wikirefs.py check  --out ~/wikirefs --sample 10
```

`check` picks 10 processed articles and compares the references found with the
reference lists Wikipedia displays (expect about 95–99% overall; a sample of
10 is noisy, so use `--sample 40` when a figure looks low).

---

## 3. The full run (about 15–24 hours on a 10–12 core Mac; about 28 hours measured on a Windows laptop)

The run works in **batches**. Each command does the next batch of files (biggest first),
then stops and tells you how long the rest will take.

**Step 1. Start with a batch of 50 files.** It is also the best speed test.

```bash
python3 wikirefs.py run --out ~/wikirefs --workers 6 --downloads 2 --batch 50
```

**Step 2. Read the summary** it prints at the end:

```
Batch 1 finished: 50 file(s) in 3h05m.
files done: 50 of 989 (14.2% of the data)
at this speed the rest of the dump needs about 18h40m
Next:
  check this batch:  python3 wikirefs.py check --out ~/wikirefs --last-batch --sample 10
  next batch:        python3 wikirefs.py run --out ~/wikirefs --workers 6 --downloads 2 --batch 50   (939 file(s) left)
```

The time left is a guess from the speed so far. Very small batches (under about 10 files)
make it look too high. `status` shows it again at any time.

**Step 3. Check the batch.**

```bash
python3 wikirefs.py check --out ~/wikirefs --last-batch --sample 10
```

It compares the references found with the lists Wikipedia displays. Around 95% overall is
normal. A sample of 10 is noisy, so use `--sample 40` if the figure looks low.

**Step 4. Do the rest.** Run the Step 1 command again for each next batch, or do everything
that is left in one go by using `--batch 10000`. It is finished when it prints
"All N files of this run are done".

**Step 5. Finish.** Run `status`, then `check --last-batch --sample 40`, then **back up the
whole output folder** (about 21 GB).

### If it stops

Press `Ctrl+C`, or the laptop crashes or restarts: run the same command again. Finished
files are never redone, and a half-downloaded file carries on where it stopped.

### Rules

- Always use the **same `--out` folder**. Never delete `index.sqlite` or `parts/` in it,
  and never run two copies on the same folder at once.
- Keep the laptop **plugged in**. The Mac is kept awake by `caffeinate`; on Windows the
  script asks Windows not to sleep (see 1b for the lid and power settings).
- Progress, from a second window: `python3 wikirefs.py status --out ~/wikirefs`

### Settings

- `--workers 6`: files processed at once. Use physical cores ÷ 1.5 (a 10–12 core Mac: 6;
  a 16-core laptop: up to 10). More does not help; fewer (for example 4) is fine if the
  laptop struggles. It only takes longer.
- `--downloads 2`: downloads at once. Wikimedia asks for no more than 2–3. If downloads
  are slow, use a nearer mirror (list: https://dumps.wikimedia.org/mirrors.html) with
  `--mirror https://<mirror-host>/<path-that-contains-enwiki>`.

### How long it takes

- **Measured:** on a Windows laptop with 10 workers the whole run took about 28 hours
  (6.4 million articles with references, 21 GB of output). The 50 biggest files alone took
  about 1.5 hours; the later files with long histories took longer than the first estimate.
- **Processor:** a laptop with fewer cores (4–8) may need 1.5–3 times as long.
- **Internet:** the run downloads **242 GB**. Downloads happen while other files are
  processed, so they only slow the run when the connection is slow:

  | Internet speed | Download time alone |
  |---|---|
  | 100 Mbps | ~5.5 hours |
  | 50 Mbps | ~11 hours |
  | 20 Mbps | ~27 hours |
  | 10 Mbps | ~54 hours |

  Make sure your plan has no data cap below ~250 GB.

Wikimedia removes old dumps after a few months, so finish within a few weeks of starting
(do not mix two dump dates in one output folder).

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
| citation_template | the template the editor used, exactly as typed (e.g. `cite news`, `Cite web`, `cite journal`, `sfn`); blank for a plain-text reference. If a reference holds several templates, the first `cite ...` one; notes such as `dead link`, `webarchive` or `bare url` are ignored |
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
pip3 install beautifulsoup4          # Windows: py -m pip install beautifulsoup4
python3 verify_article.py "Allah" "~/wikirefs/exports/Allah.csv"
```

It reports whether every version where references changed is in the CSV, whether
each version's reference list is identical, and how each version compares with the
reference list Wikipedia displays.

**What we found when checking the finished run** (against the Wikipedia API):

- Four example articles of different kinds (news, scientific journals, books and
  magazines, agency reports) were checked version by version: every version where the
  references changed was in the CSV, none were missing and none were extra.
- 60 random articles from our output (about 600 versions): no version was lost. The
  only differences were versions with zero references (they have no CSV rows) and a few
  versions with unusual markup (for example a `<nowiki/>` tag or broken nested `<ref>`).
- 100 random live articles: 90 were in our output, and the other 10 never had a
  reference. None were missed.

---

## 5. Where things are

```
~/wikirefs/
  index.sqlite     which file each article is in, plus progress and batch history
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
- plain bulleted lists of sources (for example under "Further reading") that are not
  inside `<ref>` tags or a citation template.

Other things to know:
- A version where an article has zero references is stored but has no CSV rows.
- The finished run has 6,409,912 articles with references, about 88% of the 7.28 million
  English articles. The rest have no footnote-style references, or were created after
  the dump.
- The `editor` column shows IP addresses for editors who were not logged in. This is
  public Wikipedia history, but keep it in mind before sharing CSVs.

"Modified" matching: a citation is treated as the same, edited, when it keeps its
URL or shares most of its words with one that disappeared in the same edit.

Source data: Wikimedia's `pages-meta-history` dumps, https://dumps.wikimedia.org/enwiki/
(content licensed CC BY-SA 4.0).
