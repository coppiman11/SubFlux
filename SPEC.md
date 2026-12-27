# SubFlux: Specification

SubFlux finds, syncs, and verifies Greek subtitles for movies on an Unraid server. Container, image, and database names use `subflux`.

## 1. Context

- Runs as a Docker container on an **Unraid** server.
- Media arrives via **qbitpull** (github.com/coppiman11/qbitpull), the author's own app, which pulls completed torrents from a seedbox over SFTP.
- Downloads land in a folder called `/unforged`, keeping their **original release names** (e.g. `Marama 2025 1080p BluRay DD+5.1 x264-GROUP`).
- qbitpull uses `.part` files while a transfer is in progress.
- No Radarr or Sonarr. The tool must not depend on them, and must never rename or reorganize media beyond what this spec describes.
- The author keeps an **offline collection of Greek subtitles** with release-style filenames (title, year, resolution, source, audio, codec, group).
- Nearly every MKV contains a **correctly timed embedded English subtitle track**. This is the primary sync reference (other text tracks can stand in, see section 5, Step 4).
- Use qbitpull as the reference for project structure, Docker setup, GitHub Actions publishing (to both Docker Hub and ghcr.io; the Unraid template pulls from Docker Hub), pinned dependencies, Dependabot, the scheduled rebuild, file permissions (umask 0000), and dashboard style.
- Server-specific facts the build depends on are in section 19.

## 2. Goal

Every other day (or on demand), find a Greek subtitle for every new movie in `/unforged`, convert it to UTF-8, sync it to the video, verify the sync, and move the folder into a status folder so the author only has to review results.

## 3. Directories

### Unraid mappings

| Container path | Host path | Mode |
|---|---|---|
| `/unforged` | `/mnt/user/unforged` | read/write |
| `/subs` | `/mnt/user/subs` | read-only |
| `/subs-out` | `/mnt/user/subs/SubFlux` | read/write (only place SubFlux writes subtitles to the collection) |
| `/config` | `/mnt/user/appdata/subflux` | read/write |
| `/movies` | `/mnt/user/download/media/Movies` | read/write (copy queue only, see section 10) |

qbitpull writes into the same host folder (its `/data` maps to `/mnt/user/unforged`).

### Media (container path `/unforged`, read/write)

```
/unforged/
├── <release folder>/          new, or nothing found yet (retried every run)
├── !!!Ready/                  embedded Greek subs (non-animation, or animation with Greek dub); Greek movies; animation with Greek dub and no subs found; approved movies
├── !!!to review/              synced and passed verification (non-animation, or animation with Greek dub)
├── !!!needs attention/        failed verification or could not be verified
├── !!!needs dub/              animation with Greek subs but no Greek dub
├── !!!No Subs/, !!!READY Series/   the author's own folders (ignored: start with !!!)
├── .Recycle.Bin/              Unraid Recycle Bin plugin (ignored: starts with .)
├── cross-seed/                excluded by default
└── <other excluded folders>/  managed from the dashboard, ignored
```

- Only the **direct children** of `/unforged` are processing units. Look inside each unit folder for its MKV files.
- **Always ignored**: every folder whose name starts with `!!!` or with `.`. This covers SubFlux's four folders, the author's own `!!!No Subs` and `!!!READY Series`, and `.Recycle.Bin` (where the Recycle Bin plugin keeps files deleted over SMB).
- The four SubFlux folder names are configurable, with the defaults above (they match the folders that already exist on the server).
- **Excluded folders** are managed from the dashboard (Settings, section 10), stored in `/config`, and take effect at the next run with no container restart. Default list: `cross-seed`.
- Matching is on the folder name directly under `/unforged`, case-insensitive. Simple wildcards are allowed (e.g. `cross-seed*`).
- `EXCLUDE_DIRS` (environment variable) only seeds the list on first start; after that the dashboard list is the source of truth.
- Excluded folders are never scanned, moved, or shown on the dashboard.
- The `!!!` folders live inside `/unforged`, so moves are same-filesystem renames.
- `!!!Ready`, `!!!to review` and `!!!needs attention` already exist. On startup, create any missing `!!!` folder (today: `!!!needs dub`) and use existing ones as they are.
- **Pre-existing content**: movies already inside the `!!!` folders when SubFlux is installed are never shown or touched. SubFlux only tracks and acts on folders it moved itself.

### Subtitle collection (container path `/subs`, read-only)

The offline Greek collection. Mounted read-only; the tool only copies from it. Subtitles may sit at any depth, so it is **always searched recursively**, including all subfolders.

### Saved subtitles (container path `/subs-out`, read/write)

The `SubFlux` folder inside the collection (`/mnt/user/subs/SubFlux`), mapped separately so the rest of the collection stays read-only. SubFlux saves confirmed subtitles here (section 6). Because it sits inside `/mnt/user/subs`, these files are also indexed as local candidates through `/subs`. The host folder must exist before the container's first start (create it from Unraid or over SMB), so it is not created by Docker as root.

### App data (container path `/config`)

```
/config/
├── subflux.db      SQLite: results, history, attempt counts
├── logs/           per-run logs, rotated
└── work/           temporary files, emptied after each processing unit
```

No subtitle backups are kept here. Originals live in the movie folder (see section 6).

## 4. Processing unit rules

- **Skip incomplete downloads.** A unit is complete only when it contains no `.part` file anywhere inside it **and** nothing in it was modified in the last `SETTLE_MINUTES` (default 30). qbitpull writes straight into `/unforged` with no staging folder or completion marker, and there are short moments mid-transfer (folder just created, between files, during its permission fix) with no `.part` file present. An incomplete unit is picked up by the first later run that finds it complete. No retry timer.
- **Ignore sample and extras files**: MKVs named like `sample` or inside a `Sample` subfolder, and MKVs inside extras subfolders: `Extras`, `Featurettes`, `Behind The Scenes`, `Deleted Scenes`, `Bonus`, `Interviews`, `Trailers` (case-insensitive). The extras list lives in `/config/extras-folders.yaml` so it can be extended without a new release.
- **Skip** units marked "Retry in 30 days" until their retry date has passed (see section 10).
- **Loose MKV files** directly in `/unforged` (not inside a folder) are skipped.
- **Movies only.** TV shows and season packs are out of scope for this version. Skip a unit if guessit identifies it as an episode, or if it contains more than one non-sample, non-extras MKV, and show it on the dashboard as **"Skipped: not a single movie"** (see section 10). Do not move it.
- **No MKV.** A unit with no MKV at all (e.g. an `.mp4` or `.avi` release) is shown the same way, with the reason "no MKV file found". MP4 support may come in a later version.
- **First run**: every existing folder in `/unforged` (about 230 on 2026-12-12) is treated as new. The first real-library runs are dry runs (section 15).

## 5. Pipeline (per MKV)

### Step 0: Animation and Greek dub check

- **Animation**: look the movie up on TMDB (title and year parsed with guessit, alternate titles allowed, see section 7). The movie is animation if its TMDB genres include **Animation** (genre id 16). No extra rules (no Family filter): anime and adult animation count too.
- The TMDB API key is **required** (see section 9). If a movie has no confident TMDB match, record animation as **unknown** and treat the movie as non-animation. The dashboard shows "Animation: unknown".
- **Confident match**: the TMDB release year is within 1 of the folder's year, and the parsed title equals the TMDB title, original title or one of its alternate titles (case, accents and punctuation ignored). Searched with the year first, then without it.
- **Wrong year in the folder name**: if nothing matches within one year, a film of any year is accepted only when it is the one film with that exact title whose running time is within 5 minutes of the MKV's.
- **Several confident matches**: an exact year beats a year off by one; then the running time decides (exactly one candidate within about 10 minutes of the MKV's length wins). If still tied, the movie is **ambiguous**: animation is recorded as unknown for routing, the candidates are kept, and the search covers every candidate (OpenSubtitles by each one's ID, the collection by each one's titles). The sync check discards subtitles of the wrong film. The dashboard asks "Which movie is this?" (section 10).
- **The author's pick**: chosen on the dashboard for an ambiguous or wrong match. Remembered per release folder, permanently, it follows the folder when SubFlux moves it and overrides the lookup in every stage (routing, search, IMDb link, `/subs-out` year, rejected candidates).
- **Cache**: matches are cached for 6 months; unknown and ambiguous results are looked up again every run. If TMDB cannot be reached during a run, the folder is left untouched and retried next run.
- **Greek dub**: the MKV has an audio track that is Greek by the rules in Step 1.
- **Original language**: TMDB's `original_language` for the movie (used in Step 1).
- **Silent movie**: the TMDB keywords include "silent film". As a secondary signal, every audio track is tagged `zxx` (no linguistic content) or titled like Orchestra, Score, Music, or Soundtrack. The TMDB keyword is the reliable signal; track tags vary.
- Store all results; they are used in Steps 1, 4 and 7 and shown in the dashboard.

### Step 1: Greek movie and embedded Greek check

- **Greek movie**: no subs are needed if either:
  - TMDB's original language is Greek (`el`), animated or not. Audio track tags are not required, since Greek releases often leave them untagged; or
  - the movie is **not animation** (or animation is unknown) and the MKV has a **Greek audio track**.

  Move the unit to `!!!Ready` and skip all remaining steps.
- **Embedded Greek subs**: inspect streams with `ffprobe`. If the MKV has a **full Greek subtitle track** (not flagged `forced`, and with no `Commentary` in its track name), skip Steps 2 to 6 and go straight to Step 7: no search, sync or score. Nothing is added or changed. Any codec counts, including image-based tracks. (Source note from the author: embedded Greek subs from his sources are always correct.)

A track (subtitle or audio) is Greek if any of these holds:

- Legacy language tag is `gre` or `ell` (ISO 639-2). Tools display this as "Greek (modern, 1453-)", the most common case in the author's files.
- IETF language tag (`LanguageIETF`, newer MKVs) is `el` or starts with `el-` (e.g. `el-GR`).
- Language is `und` or missing, and the track title matches Greek (e.g. `Greek`, `Ελληνικά`, `GR`, `Gre`, case-insensitive).

Exclude Ancient Greek (`grc`). Read both the legacy and IETF tags, since some files set only one.

### Step 2: Gather and rank candidates

Sources:

1. **Existing Greek `.srt` already in the folder** (some releases include one). Left in place.
2. **Local collection** (`/subs`).
3. **OpenSubtitles.com**.
4. **Subs4Free** (ported scraper, see section 8).
5. **Podnapisi**.

Each candidate gets a **class** (see "Official subs" below):

- **Official**: marked as SubRip (ripped from an official source).
- **Unknown**: no signal (most fan translations).

**Machine-translated** subs are **excluded** entirely: never downloaded, synced, or used. A sub is machine-translated when the source flags it (OpenSubtitles.com exposes `ai_translated` and `machine_translated`).

Ranking, tried in this order:

1. Local Official (in-folder, then collection)
2. Online Official
3. Local Unknown (in-folder, then collection)
4. Online Unknown

Within each group: the match priority of section 7 (same release group first; in-folder subs come before collection ones), then the source order above, then the release type (UHD, BluRay, WEB, DVD, HDTV, other; section 7), then the download count where the source gives one (OpenSubtitles.com, Subs4Free), most downloaded first.

When online sources are searched:

- **No local Official candidate**: search online up front, so online Official candidates can be tried before local Unknown ones.
- **A local Official candidate exists**: try the local Official candidates first. Search online only if all of them fail; then continue with groups 2, 3 and 4.

Candidates are evaluated in rank order and **evaluation stops at the first candidate that passes**. Cap the number of candidates tried per source (configurable).

#### Official subs

A candidate is **Official** if **`subrip`** (case-insensitive, also as `sub rip`), **`(DVD)`** (with the brackets: ripped from the DVD; a plain "DVD" would match every DVDRip) or **`*OFFiCiAL*`** (with the asterisks), **`-OFFiCiAL-`** (with the dashes: an OpenSubtitles.com uploader with tens of thousands of official subs) or **`ΕΠΙΣΗΜΟΙ ΥΠΟΤΙΤΛΟΙ`** (what that uploader writes in the comments) appears in any of:

- the **description, comments, release name or uploader name** on the source page (e.g. a Subs4Free release ending in `[SubRip]` or `(DVD)`, or "subrip" in an OpenSubtitles description);
- the **file content**: the first 5 and last 10 subtitle events, after stripping formatting (ASS overrides such as `{\an8}`, HTML tags such as `<font ...>` and `<i>`). Real examples: `{\an8}<font face="Arno Pro Light Display">SubRip <font color="#ff0000">Antilop7</font></font>` and `<i>SUBRIP-ΔΙΟΡΘΩΣΕΙΣ-ΣΥΓΧΡΟΝΙΣΜΟΣ june</i>`.

No separate uploader or company lists: an uploader is matched by a keyword like any other listing text. The keyword list lives in `/config/official-signals.yaml` (defaults: `subrip`, `sub rip`, `(DVD)`, `*OFFiCiAL*`, `-OFFiCiAL-`, `ΕΠΙΣΗΜΟΙ ΥΠΟΤΙΤΛΟΙ`) so it can be extended later without a new release.

Order of checks:

1. **Listing metadata first** (free, no download): the OpenSubtitles.com API's description, comments, release name and uploader name; the Subs4Free release name (its pages have no description). If the signal is there, the candidate is Official without downloading it.
2. **File content** for local candidates (free) and for online candidates within the per-source cap whose listing has no signal: download them and check the content before ranking.
3. **Subs4Free**: only its top 3 are downloaded before ranking (each download is two slow requests); the 4th and 5th when their turn comes.
4. **Quota guard**: if OpenSubtitles.com reports fewer than 10 downloads left, skip step 2 for OpenSubtitles candidates; they are downloaded only when their turn comes.

OpenSubtitles.com is called through its REST API directly: `subliminal` (2.8) does not expose `ai_translated`, the comments, the remaining download count or the VIP state. Podnapisi uses `subliminal`'s provider.

The dashboard shows each candidate's class and which signal matched (e.g. "Official: content line `Υποτιτλισμός Videopress S.A.`").

Candidates are **deduplicated** by the same normalized-text hash before syncing: the same subtitle found in several places (e.g. in the collection and online, or twice online) is tried only once.

Candidates the author rejected earlier for this movie ("Retry in 30 days", section 10) are skipped. They are identified by content hash, so a renamed copy is still recognized.

Every candidate must be confirmed Greek before use (e.g. a minimum share of Greek-alphabet characters), since sources mislabel languages.

### Step 3: Normalize each candidate

In `/config/work`:

- Extract archives (zip, rar, 7z). Keep only the `.srt` files; delete the archive and everything else it contained (`.nfo`, `.txt`, images, etc.). Each `.srt` from an archive is a separate candidate.
- Archives in `/subs` are extracted the same way, but never deleted there (`/subs` is read-only).
- Detect encoding (Greek subs are often Windows-1253 or ISO-8859-7) and convert to **UTF-8**.
- Convert non-SRT formats to SRT (e.g. with `pysubs2`).

### Step 4: Pick the reference

The reference is only used as a clock (when lines appear), not for its words, so its language does not need to match the movie's. A French film's English subs are timed to the French dialogue.

Eligible tracks: embedded **text** subtitle tracks (subrip, ass, webvtt, mov_text), not flagged `forced`, and with no `Commentary` in the track name (real files carry English commentary subtitle tracks, which can have the most events but are not timed to the dialogue). Order of preference:

1. **Plain English** (`eng`; track name empty or like "American", "British", "English"; not SDH).
2. **English SDH** (track name contains `SDH`). SDH adds sound cues such as "[door creaks]" that inflate the overlap score, so it is used only when no plain English track exists.
3. **A full text track in any other language**, preferring the movie's original language (from TMDB).
4. **Image subtitle timings**: only when no eligible text track exists (e.g. only PGS image subs). Same eligibility rules (not `forced`, no `Commentary`) and the same order of preference as levels 1 to 3. The images are not read: their on-screen times (start and duration of each subtitle packet, empty "clear" packets skipped) are read with `ffprobe` and written as a timing-only `.srt` reference. From there it is treated exactly like a text reference (sync, cross-check, score, can pass). The dashboard labels these "timed against image subtitles".
5. **Audio** (fallback): only when no eligible subtitle track of any kind exists.

Within the same level, use the track with the most events (for image tracks, the most non-empty subtitle packets). Extract it to `/config/work` with `ffmpeg`. The MKV is never modified.

- **Silent movies without an eligible subtitle track (text or image):** do not sync at all (the audio has no speech, so audio sync is meaningless). Pick the best candidate by matching priority (section 7), convert it to UTF-8, and write it as the `.el.srt` unsynced.

### Step 5: Sync

With a text reference, simplest first:

1. **Simple sync**: one constant delay, plus a framerate stretch when the sub was made for another framerate (e.g. 25 → 23.976 fps). Both `alass` (with splitting turned off) and `ffsubsync` do this. Score both outputs and keep the better one.
   - Cross-check: if the two outputs disagree (median absolute difference of event start times above a configurable tolerance, default 0.2 s), the result cannot pass ("engines disagreed"). The gap is stored and shown for every candidate, so the tolerance can be tuned on real files (test lab round 3) along with the score threshold.
2. **Split sync**, only if the simple sync did not pass: `alass` with splitting allowed (a different cut, e.g. an extra scene). The result **can never pass**, whatever its score, because splitting can also make a sub for the wrong release fit: it goes to `!!!needs attention` with its segments shown, and the author decides.

Why: most subs need only one delay, and a sub that fits with one delay across every line is strong evidence. The two engines judge "best fit" differently (alass lines up lines with lines; ffsubsync matches a talking/silence pattern), so each checks the other against locking onto a wrong delay, often one line off.

- With audio only: sync with `ffsubsync` against the audio. The result cannot pass (no reliable verification exists), so every candidate is synced. Use ffsubsync's score only to rank candidates (it is not a percentage and only compares subs for the same movie). The speech is read from the audio once per movie and reused for the other candidates.

### Step 6: Score

Overlap score = percentage of Greek events whose time interval overlaps at least one English event (small tolerance allowed).

- Greek and English segment lines differently, so 100% is not expected. A good sync is typically well above 80%.
- Default pass threshold: **0.85**, configurable (0.80 until test lab round 3, where a subtitle for a different film scored 75% and correct ones 98 to 100%). It will be tuned on real files, so all scores must be stored and visible in the dashboard.

### Step 7: Outcome

| Result | Not animation (or unknown) | Animation with Greek dub | Animation without Greek dub |
|---|---|---|---|
| Greek movie (Step 1: Greek original language, or Greek audio track on a non-animation) | `!!!Ready`, no subs searched | `!!!Ready` only if the original language is Greek, otherwise see rows below | `!!!Ready` only if the original language is Greek, otherwise see rows below |
| Full embedded Greek subtitle track | `!!!Ready` | `!!!Ready` | `!!!needs dub` |
| A candidate passed | `!!!to review` | `!!!to review` | `!!!needs dub` |
| Best candidate below threshold, engines disagreed, only a split sync fitted, audio-only sync, or silent movie without a subtitle reference (unsynced) | `!!!needs attention` | `!!!needs attention` | `!!!needs attention` |
| No candidate found anywhere | stays in `/unforged`, retried every run | `!!!Ready` without subs (the dub is enough) | stays in `/unforged`, retried every run |

- Subtitle problems take priority over dub status: an animation whose subs fail verification goes to `!!!needs attention`, and the dashboard shows its dub status (e.g. "Animation, no dub") so the author knows it will also need a dub after fixing the subs. The author moves it onward by hand.
- Silent movies **with** an eligible text track are synced, scored and routed like any other movie.
- When no candidate passes, the `.el.srt` is the candidate with the highest score (ties: rank order), whatever the sync method; the dashboard shows the method, so a split sync is visible.
- Every unit in `!!!needs attention` has an `.el.srt` (synced, or unsynced for silent movies without a subtitle reference). The issue is confidence, not a missing sub.
- The only routes straight from `/unforged` to `!!!Ready` are: embedded Greek subs (non-animation, or animation with a Greek dub), Greek movies (Step 1), and animation with a Greek dub for which no Greek subs were found anywhere (no `.el.srt` is written; the dashboard shows "Ready with Greek dub, no subs found").
- For animation with a Greek dub, subs are still searched: if found and passed they go to `!!!to review`, if they fail verification to `!!!needs attention`, like any other movie. Missing subs never hold a dubbed animation back. A sub SubFlux synced or downloaded reaches `!!!Ready` only after the author approves it.

"Nothing found" units are retried every run indefinitely, until something passes or the author removes them. Track the date the search started, the attempt count and the last attempt date. They are not shown in the main list; they appear on the **Still searching** page (section 10). Their full history is kept with no time limit (section 10, History).

The search ends when:

- a run finds and syncs a sub (the unit is routed as in the table above); or
- the author drops a Greek `.srt` into the folder: the next run treats it as a sub that came with the release (Step 2, source 1), then syncs, scores and routes it; or
- the author moves the folder into a `!!!` folder or out of `/unforged` (see "Manual moves" below).

### Release `.el.srt`

A `.el.srt` in the folder that SubFlux did not write (the release shipped it, or the author dropped it in):

1. It goes through the usual checks (Greek, machine-translated). If it fails them, it is ignored and the search runs as usual.
2. Both engines sync it. It is **already in sync** only if it passes and neither engine changed anything (under 0.05 s). Then it is left untouched, nothing else is searched, and the movie is routed as a passed result. A plain score of the file as it is would miss a small constant offset (0.5 s off still overlaps most lines), so the engines decide.
3. Otherwise it is a normal in-folder candidate in the usual ranking. If it wins, it is renamed `WINNER_<name>` and the synced copy becomes the `.el.srt`. If it does not, it is renamed `<mkv basename>.release.srt`, so the folder never holds two `.el.srt` files.
4. With no subtitle track to check against (audio only, or a silent movie), it is a normal candidate.

### Manual moves

The author keeps moving folders by hand over SMB (e.g. dragging from `!!!to review` to `!!!Ready`, or emptying `!!!Ready` to cold storage). At the start of every run and on every dashboard load, SubFlux checks where each folder it tracks actually is and updates its records:

- **Now in `!!!Ready`, with a SubFlux-written `.el.srt` that was never approved**: treated as Approve, including saving to the collection (section 6).
- **Now in another `!!!` folder**: record the new location.
- **Gone** (not found anywhere under `/unforged`): marked "gone" and dropped from the dashboard. Its history follows the retention rules.
- **Moved back to `/unforged`** while still holding SubFlux's files (`.el.srt`, `WINNER_...`): SubFlux recognizes its own files and does not treat the `.el.srt` as a sub that came with the release. The author may have fixed it in Subtitle Edit, so it is not re-synced straight away:
  1. Check whether the `.el.srt` is already in sync, as for a release `.el.srt`: both engines sync it, and it counts only if it passes and neither engine changed anything. The engines' output is never written, so hand fixes are kept. If it is in sync, route it as a passed result (`!!!to review`).
  2. If it fails, sync it with both engines, score it, and route it like any other movie (so a sub that still fails returns to `!!!needs attention`). The author's file is renamed `<mkv basename>.el.edited.srt` and the re-synced one becomes the `.el.srt` (nothing is overwritten; re-syncing changes only timings, so text fixes carry over).
  3. No new candidates are searched. To search again, the author uses Retry in 30 days or Search again (section 10).
- **Moved back to `/unforged` without SubFlux's `.el.srt`** (the author deleted it): a fresh search, like Search again but nothing is recorded as rejected. The `WINNER_` file gets its original name back and takes part as an in-folder sub.

## 6. Files written into a unit folder

### Moving

The **whole unit folder** (the release folder with everything in it) is moved as one into `!!!Ready`, `!!!to review`, `!!!needs attention`, or `!!!needs dub`. Never create a new folder with the same name in the destination and copy files across; never leave a copy or an empty folder behind in `/unforged`. If a folder with the same name already exists in the destination, do not move or merge: leave the unit in place and flag it on the dashboard (no notification).

### Files

Whenever a candidate was synced, whatever the destination folder:

| File | Content |
|---|---|
| `<mkv basename>.el.srt` | The winning (or best) candidate, converted to UTF-8 and synced (unsynced for silent movies without a subtitle reference). Use `el` (ISO 639-1): both Plex and Jellyfin recognize it, while Plex does not recognize `ell` |
| `WINNER_<original filename>` | The winner's original file, unmodified |
| `<original filename>` | Every other candidate tried, unmodified |

- If the winner was the `.srt` already in the folder, rename it in place with the `WINNER_` prefix.
- Candidates from `/subs` or online are copied in under their original names.
- Name collisions get a numeric suffix. Never overwrite.
- The `WINNER_` prefix is configurable.
- Revert = delete the `.el.srt`. No backup folder needed.

### Saving to the collection

When a unit enters `!!!Ready` with an `.el.srt` that SubFlux wrote, copy that `.el.srt` (as it is at that moment, including any edits the author made) to the collection if either:

- SubFlux **changed its timings** (synced), or
- it came from an **online source** (Subs4Free, OpenSubtitles.com, Podnapisi), even if no timing change was needed, or
- it is a **release `.el.srt` that was already in sync** (section 5, "Release `.el.srt`").

Do not save it when it came from the collection unchanged, or when the Greek subs were embedded.

This happens at the moment the unit enters `!!!Ready`, which for a SubFlux-written sub is always through **Approve** or **Done, move to !!!Ready**. Subs in `!!!to review`, `!!!needs attention` or `!!!needs dub` are not saved yet, so rejected subs never reach the collection.

- Path: `/subs-out/<year SubFlux synced it>/<mkv basename>.el.srt`. The year is when SubFlux synced the sub (for online subs that needed no sync: when SubFlux downloaded it), recorded at that moment, not the movie's year and not the approval date. Example: `/mnt/user/subs/SubFlux/2026/Marama 2025 1080p BluRay DD+5.1 x264-GROUP.el.srt`. Naming it after the MKV release lets future matching find it as an exact release-group match.
- **No duplicates in the collection**: before saving, compare against **every** subtitle in `/subs` (including `/subs-out`), not just the SubFlux folder. File names never matter: the same sub under another name is a duplicate. Compare a hash of the *normalized file*, words and timings (decoded to Unicode, line endings and surrounding whitespace normalized), so the same subtitle in a different encoding still counts as identical. A re-timed sub is not a duplicate of the original it came from: it is saved under the synced release's name. If a match exists, skip saving. If a different file has the same name, add a numeric suffix. Never overwrite.
- Record the saved path in the movie's history.

When the Greek subs were embedded, or no candidate was found: the folder is left exactly as it was.

## 7. Local collection matching

- Parse release names with **guessit**, for both MKVs and subtitle files.
- Build an index of `/subs` (recursive, all subfolders) at the start of each run, cached in the database and refreshed by file modification time.
- Match on normalized title + year.
- **Alternate titles**: titles may differ by language (e.g. `Les enfants vont bien` vs an English title). Use the TMDB API to fetch alternate titles for the parsed title/year and match against any of them.
- The same TMDB lookup provides the genres for animation detection (Step 0) and the IMDb ID for the dashboard link. Do it once per movie and cache the result in the database.
- Priority among matches:
  1. Same title, year, and release group
  2. Same title and year, same release type. Types: **UHD** (UHD BluRay, UHDBD, 2160p BluRay), **BluRay** (BluRay, BDRip, BRRip, BDRemux), **WEB** (WEB-DL, WEBRip), **DVD**, **HDTV**. UHD is its own type, not the same as BluRay (UHD discs often but not always share the BluRay timing).
  3. Same title and year, anything else
  4. Same title, no year in the file name
  5. Almost the same title (a letter or two off, titles of 8+ letters), same year: catches misspelled names like `Vicky.Christina.Barcelona`

## 8. Online sources

### Subs4Free

- Port the `subs4free` provider from **github.com/LavX/bazarr-provider-catalog** (`providers/subs4free`). MIT licensed: keep the license and attribution. Kept unchanged in `subflux/vendor/subs4free` so a newer version can be copied over it.
- Wrap it in a small adapter so it runs without Bazarr. Greek only, searched by title and year (TMDB title and original title). Multi-CD subs (`2CDs` in the name) are skipped.
- No login or API key required.
- Be polite: configurable randomized delay before every request (`SUBS4FREE_DELAY_SEC`, default 10-30 s). Speed does not matter (runs every other day at night): a movie that needs Subs4Free takes about 4 minutes (one search, two requests per download).
- Subs4Free currently sits behind **Anubis** bot protection (plain requests get an access-denied page). The catalog's provider solves the challenge itself; keep that. (Its old "anti-block" calls only detected ISP blocking in Greece and were dropped upstream.) The subtitle page has no description: the Official signal comes from the release name (Step 2).
- **Flood penalty**: when the site refuses downloads for too many requests, Subs4Free is skipped for the rest of the run and the run counts as failed ("Subs4Free is refusing downloads because of too many requests. Try a longer SUBS4FREE_DELAY_SEC.").
- It is a scraper and may break when the site changes. Failures are logged and the source is skipped for that run; they never stop the pipeline.

### OpenSubtitles.com and Podnapisi

- Language Greek. Podnapisi through `subliminal`'s `podnapisi` provider; OpenSubtitles.com through its REST API (Step 2 note). Subtitles in more than one file (multi-CD) are skipped.
- OpenSubtitles.com needs username, password, and API key. The author has a paid **VIP** account, which raises the daily download limit (reported by users as about 1,000 a day; not officially documented). Free accounts get about 20 a day, no login about 5.
- **Never hardcode a limit.** Read the remaining download count that the API reports, stop downloading from OpenSubtitles when it reaches zero, and continue at the next run. No extra catch-up run.
- **Account check**: at startup (credentials change only with a container restart) and at the start of each run.
- **VIP check**: at the start of each run, ask the API whether the account is still VIP. If it was VIP and is not anymore (subscription expired), keep using it as a free account with its limits, show a dashboard banner ("OpenSubtitles.com VIP has expired": "SubFlux continues with the free-account limit of about 20 downloads a day.") and notify once (section 11). The banner has a Dismiss button and stays until dismissed or VIP is renewed.
- **Login rejected**: keep using OpenSubtitles.com without logging in (about 5 a day), show a dashboard banner and notify (section 11).
- OpenSubtitles.com is never skipped because of its account state; only an exhausted quota pauses it until the next run.
- Banners and notifications about OpenSubtitles are repeated at most once a day (VIP expired: once only).
- **Daily limit reached during a run**: a movie whose candidates all failed while OpenSubtitles.com still had candidates it could not download stays in `/unforged` and is retried at the next run; its row says why (e.g. "OpenSubtitles daily limit reached: 3 subs not tried yet"). The status line adds "OpenSubtitles daily limit reached; continues at the next run."
- **Credentials not set**: no API key means OpenSubtitles.com is not used; no username/password means it is used without logging in. Neither is a problem: no banner, only the state in Settings.

### All online sources

- A source that fails or doesn't answer is skipped for that run and logged; it never stops the pipeline. After **3 failed runs in a row** it shows an amber banner and is notified (section 11).

## 9. Scheduling and prerequisites

- Default: every other day at 03:00 (`0 3 */2 * *`), configurable (cron expression). "Every 2 days" restarts each month, so it runs on both the 31st and the 1st; that is harmless.
- Uses the container's timezone (`TZ`).
- **Run now** button in the dashboard triggers the same scan immediately.
- Only one run at a time (lock). While a run is active, the **Run now** button is disabled, and a status next to it shows what is happening right now (e.g. "Running: syncing Marama 2025, candidate 2 of 4"), so it is clear why the button cannot be clicked.
- While a run is active, every action button that moves or changes a folder (Approve, Retry in 30 days, Search again, Done, move to !!!Ready, Ignore this folder) is also disabled, with the same "Running: ..." explanation. **Copy to Movies** stays available, since it only reads from `!!!Ready`.
- **TMDB API key is a prerequisite.** Validate it at startup and before every run (scheduled or Run now). If it is missing or rejected (e.g. revoked): do not run, show a banner on the dashboard explaining why, and send a notification (section 11). Do not repeat the same notification more than once a day. If TMDB cannot be reached, the run still goes ahead: movies with a cached match are handled normally, and those that need a lookup are left untouched and retried next run (section 5). The dashboard says how many were skipped; a notification is sent only when this happens 2 runs in a row.

## 10. Dashboard

Local web page on its own port (default **8687**; qbitpull uses 8686), same structure as qbitpull's `dashboard.py` (one Python-served page, no build step, refresh every 5 s). Style: shadcn's dark theme in its warm "stone" palette with earthy status colors (its spacing and component anatomy), written as plain HTML and CSS, without React; IBM Plex Sans and Mono, bundled in the container. The author uses it from a **Windows laptop** browser at `http://crucible:8687`, at home and over Tailscale (Tailscale runs on the server itself, so the port is reachable from the tailnet with no extra setup). No login and no Tailscale serve, like qbitpull. Since there is no login, the dashboard protects itself from other websites (security audit 2026-12-27): it refuses POST requests without its own request header (or with another site's Origin), answers only to known host names (see `DASHBOARD_HOSTS`, section 14) with an explanation page otherwise, and shows subtitle page links only when they are `http(s)://` addresses. Online downloads over 5 MB are skipped, and archives that unpack to more than 50 MB are not used. If a Tailscale serve is ever added, it goes on a free port, **never 443** (section 19).

### Status area

Idle or running, what is happening right now, next scheduled run, **Run now** button (disabled while running), the banners when relevant (TMDB key, OpenSubtitles VIP expired, OpenSubtitles login rejected, and a permanent "Dry run: nothing is moved or written" banner while `DRY_RUN=1`), the copy queue progress (see below), and a **"Still searching (N)"** link (see below).

A link to download and install the **Windows Review helper** (section 12), with short instructions, is visible at all times (e.g. in the page header), not only on first use.

A **Documentation** button, also always visible in the header, opens the docs (section 13) in a new tab.

### Movie entries

Every shown movie has:

- Title and year, with a link that opens its **IMDb page** in a new tab (IMDb ID from TMDB). If there is no IMDb ID, link to the TMDB page instead.
- Current folder and outcome, with the reason for `!!!needs attention` (low score, engines disagreed, split sync, audio-only sync, silent movie without a subtitle reference (not synced)).
- Animation (yes / no / unknown), Greek dub (yes / no), and Silent (when detected), visibly flagged.
- **Which movie is this?** when the TMDB lookup was ambiguous: one entry per candidate (title, year, running time, original title, TMDB link) to pick from. Every matched movie also shows its TMDB match in a strip at the top of its details ("TMDB match: <title> (<year>) · <length> · TMDB page", with a **Change movie** button on the right). **Change movie** opens the same picker: it searches TMDB again for the folder name when opened, and has a search box for when the right movie is not listed. Picking a movie (in either picker) moves the folder back to `/unforged` with all its files, and the next run handles it under the "Moved back" rules (section 5): a sub that fits is kept, edits included, and routed with the corrected movie's data; one that does not fit is re-synced and returns to `!!!needs attention`. A folder already in `/unforged` stays there and is searched with the corrected movie. Exception: in `!!!Ready` only the match changes (title, IMDb link); the folder is not moved, since it was already approved.
- Source, sync method, score, every candidate tried with its score, and its event history.
- **Where the sub came from** (for the chosen sub and for every candidate tried):
  - Source: already in the folder, collection, Subs4Free, OpenSubtitles.com, or Podnapisi.
  - **Original file name.**
  - Collection: full path inside `/mnt/user/subs` (and its Windows network path).
  - Online: **link to the subtitle's page** on the site (opens in a new tab), plus the release name shown there.
  - Its class (Official/SubRip or Unknown) and which signal matched.
  - Its name now in the movie folder (`WINNER_...` or the original name).
- **What SubFlux changed** in the chosen sub, as a one-line summary with details on click. Computed by comparing the original and synced event times, so it works the same for both engines:
  - Constant shift: "Shifted +2.35 s".
  - Framerate stretch: "Shifted +0.8 s, stretched 4.3% (25 → 23.976 fps)".
  - Segmented (alass split the file): "3 segments: +1.2 s until 00:41:10, then +41.6 s, then +40.9 s from 01:22:05".
  - "No timing change needed" when the sub was already in sync.
  - Also: encoding conversion (e.g. "Converted from Windows-1253 to UTF-8"), and confirmation that the text itself was not changed (same number of lines, same text).
  - Unusually large shifts (e.g. over 30 s) are highlighted, since they often mean the wrong release.
- **Where it fits** (for the chosen sub and every candidate tried): a thin bar the length of the movie, split into stretches of a few minutes, green where the sub lines up with the reference, red where it does not, grey where there are no subtitle lines to check; split-sync cut points marked on it. Shown inline in the details, not in a modal. Each poor stretch gives its time range, its score, and the subtitle lines it covers in the `.el.srt` (line numbers plus the first and last line's text, so it can still be found after edits that renumber the file), e.g. "41:10 to 58:30, lines 512 to 744 ("Πού πας;" to "Θα τα πούμε αύριο."), 31%". Computed and stored when the sub is synced; the look is designed in chunk 13.
- The action buttons for its folder.

The `!!!Ready` group shows its 10 most recent entries with **Show more**, and starts collapsed once every entry in it is Copied. Each entry keeps its own details and buttons.

**Not in the main list**: units with no candidates found (they are on the Still searching page) and units waiting out a "Retry in 30 days" (kept in the database, so they can be exposed later). Units that need the author are shown:

- **"Skipped: not a single movie"**, with the explanation "This folder has several videos or looks like a TV show, so SubFlux left it alone." or, for a unit with no MKV, "No MKV file found in this folder, so SubFlux left it alone." Button: **Ignore this folder**, which adds the folder name to the Ignored folders list in Settings. This is how new non-movie folders (like `cross-seed`, which holds many MKVs) are caught: they show up here once, and one click ignores them for good. The row disappears at once; the folder is skipped from the next run.
- Name collisions ("A folder with this name already exists in <destination>").

### Still searching page

The author expects many movies here, so it is a separate page, not a section of the main list.

- Opened from the **"Still searching (N)"** link in the status area. Has a **Back to dashboard** button.
- A table of every movie with no subs found yet: title and year (linked to IMDb, as in the main list), searching since, attempts, last try.
- When subs were found but none was usable, the row says why, e.g. "Found 3, none usable: 2 rejected by you, 1 not Greek". Such a movie counts as "nothing found" (Step 7): it stays in `/unforged` and keeps being retried.
- Oldest first. Rows searching for more than 6 months are highlighted.
- A search box filters the table by title.
- Empty state: "Nothing to search for. Every movie has subs or is waiting in a folder."

### Settings

A settings page in the dashboard. In the UI, excluded folders are called **Ignored folders**.

- **Online sources**: a row for each source. Subs4Free and Podnapisi show their last run: Working, Failed last run (with the error in one sentence: can't be found, didn't answer in time, answered with an error (code), bot check blocked SubFlux, too many requests, or failed unexpectedly; the full error goes to the log), Not working (amber: 3 runs in a row, as the banner), Not used yet. OpenSubtitles.com shows the account state: VIP, Free account, Not logged in (about 5 downloads a day), or Not set up (add OPENSUBTITLES_API_KEY); briefly Checking while the startup check runs, and Couldn't check when OpenSubtitles.com didn't answer (tried again at the next run). No download count.
- **Ignored folders**: editable list (add, remove, edit). Changes apply from the next run.
- Below it, read-only: **"Always ignored"**, listing SubFlux's own folders (`!!!Ready`, `!!!to review`, `!!!needs attention`, `!!!needs dub`), with the note "SubFlux's own folders are always ignored and don't need to be added." 
- **Notifications**: whether they are on and how many addresses `NOTIFY_URLS` has (not the URLs: an ntfy topic is a secret), with **Send test notification** and its result inline. When `NOTIFY_URLS` is empty: "Notifications are off. Problems only show on the dashboard. To turn them on, set NOTIFY_URLS in the container settings." and no button.

### Actions

| Folder | Buttons |
|---|---|
| `!!!Ready` | **Copy to Movies** |
| `!!!to review` | **Review**, **Approve** (or **Search again** when there is no `.el.srt`), **Retry in 30 days** |
| `!!!needs attention` | **Review**, **Approve** (or **Search again** when there is no `.el.srt`), **Retry in 30 days** |
| `!!!needs dub` | **Done, move to !!!Ready** |

- **Review**: opens the movie's `.el.srt` on the Windows laptop with the default Windows app for `.srt` (Subtitle Edit), straight from the network share. See section 12.
- **Approve**: accepts whatever `.el.srt` is in the folder at that moment (the author may have edited it), then routes as a passed result: not animation or unknown → `!!!Ready`; animation with Greek dub → `!!!Ready`; animation without Greek dub → `!!!needs dub`.
- **Search again**: replaces Approve when the folder has no `.el.srt` (e.g. the author deleted it), with the note "No `.el.srt` in this folder". It works like Retry in 30 days without the wait: the candidates tried are recorded as rejected, SubFlux's files are removed as in Retry steps 1 and 2, and the folder goes back to `/unforged`, where the next run picks it up.
- **Retry in 30 days**: asks for confirmation first (as does **Search again**). If the author edited the `.el.srt` since SubFlux wrote it (SubFlux records what it wrote), the dialog warns that the edits will be deleted.
  1. Deletes the files SubFlux added: the `.el.srt` and the candidate copies.
  2. If the winner was a `.srt` that came with the release, removes the `WINNER_` prefix (the file stays).
  3. Records every candidate tried for this movie as rejected (by content hash). They are never tried again for this movie.
  4. Moves the folder back to `/unforged` and postpones its search by 30 days. After that it is processed normally.
- **Done, move to !!!Ready**: re-checks the MKV's audio tracks. If there is still no Greek audio track, warns and asks for confirmation. Then moves the folder to `!!!Ready`.
- **Copy to Movies**: adds the movie to the copy queue. Hidden once the movie is queued or copied.
- After an action succeeds, a short message (toast, bottom right) says what happened, e.g. "Nobody 2 approved: moved to !!!Ready, saved to the collection". In dry run it says what would have happened. Errors show under the row's buttons and the row stays where it is.

### Copy queue

- Copies from `!!!Ready` to `/movies` (`/mnt/user/download/media/Movies`). The whole movie folder is copied. The original in `!!!Ready` is **never deleted**.
- One movie at a time, its files one after another, using **rsync** (progress, resume of interrupted files, size check).
- The queue is stored in the database and survives container restarts; an interrupted copy resumes.
- **Copy to Movies** queues the movie at once (no confirmation); a toast gives its place in line. In dry run nothing is queued: the toast says what would be copied and its size.
- Shows two progress bars (current movie, whole queue), **Pause** / **Resume**, and **View queue**, which opens the full queue in a modal: copying now, waiting, problems, and the last 5 copied. A waiting movie can be removed from the queue; once its copy has started it cannot be cancelled. The row of a waiting movie shows "In copy queue · 2nd" and **Remove from queue**.
- **Pause** stops the whole queue at once, even mid-file; the part already copied is kept and **Resume** continues from there. A paused queue stays paused after a restart.
- If a folder with the same name already exists in `/movies` and SubFlux did not create it: do not copy, merge, or overwrite. Flag it on the dashboard (no notification), with **Try again** for after the author has dealt with it. SubFlux records the folders it created, so a Try again after a failure resumes into its own half-copied folder.
- When every file is copied and its size matches the original, tag the movie **Copied**. A Copied movie is not offered for copying again.
- A failed copy is flagged on the dashboard with its reason and **Try again**, and notified. Problems can also be removed from the queue in the queue view.

### History

- A movie's entry stays as long as its folder exists.
- Only its event history (searches, candidates tried, scores, moves) is trimmed to the last **6 months**.
- **Exception**: for a movie still searching (no sub found yet), the full history is kept with no time limit, until a sub is found (by SubFlux or by the author, section 5) or the folder leaves `/unforged`. "Searching since" and the attempt count are never trimmed.
- Nothing about hidden units is deleted earlier than for shown ones.
- Retention never touches files. SubFlux never deletes a movie from any folder.

## 11. Notifications

- Sent with **Apprise**, configured by one or more URLs in `NOTIFY_URLS`.
- Recommended default for the author: **ntfy** via the public `ntfy.sh` server (no server to install: install the ntfy app on the phone and subscribe to a long, random topic name). Gotify, Pushover, email, etc. work by changing the URL.
- Notify on problems only:
  - TMDB key missing or rejected (runs are blocked)
  - OpenSubtitles.com login rejected (SubFlux continues without logging in)
  - OpenSubtitles.com VIP expired (SubFlux continues with free-account limits)
  - Subs4Free failing 3 runs in a row
  - a copy failing
- No notification for results (e.g. "3 to review"). The author checks the dashboard.
- If `NOTIFY_URLS` is empty, problems are only shown on the dashboard.
- Each problem is notified when it starts, then at most once a day while it lasts; once fixed, a recurrence is notified at once. Each failed copy is notified once; failures less than a minute apart come as one message. TMDB unreachable is notified only after 2 runs in a row (section 9). If sending fails, the dashboard shows "Notifications could not be sent".

## 12. Windows Review helper

Browsers cannot open local or network files from a web page, so the **Review** button uses a custom link type that a small helper on the Windows laptop handles.

- SubFlux ships a one-time Windows setup (e.g. `windows/install-review-helper.ps1`, downloadable from the dashboard) that registers the `subflux://` link type for the current user. No admin rights should be needed.
- The Review button links to `subflux://open?path=<UNC path of the .el.srt>`, built from `SMB_ROOT` (e.g. `\\crucible\unforged`) plus the file's path inside `/unforged`.
- The helper opens the file with the default Windows app for `.srt` files.
- **Security**: the helper only opens paths that start with the configured share root and end in `.srt`. Anything else is ignored.
- The browser asks once whether to allow `subflux://` links; the author can tick "always allow".
- Subtitle Edit loads the matching video by itself when it opens `<mkv basename>.el.srt` (confirmed by the author), so the helper only opens the `.srt`.
- The installer is served by the dashboard at `/windows/install-review-helper.ps1` with `SMB_ROOT` filled in; after changing `SMB_ROOT` it must be downloaded and run again. Running it again offers **Update** or **Remove**. The handler runs through `conhost --headless`, so no console window flashes. If the file no longer exists, it shows a message saying to reload the dashboard.
- The **Review** button is a secondary button before **Approve**, shown only when the browser runs on Windows, and stays enabled during runs. Each click shows the toast "Opening <movie> in Subtitle Edit". When Review is clicked again on the same movie within 20 seconds and the browser window never lost focus in between (nothing opened), that movie's toast is replaced (never stacked) by a warning toast with the amber warning icon: "Subtitle Edit didn't open?" / "The Review helper may not be installed on this PC." and the link **Install the Review helper**, which opens the instructions.

## 13. Documentation

A documentation site in the style of qui's docs (getqui.com/docs/intro): left sidebar, "On this page" outline, search, dark mode, previous/next links.

- Built with **MkDocs Material** (Python, like the rest of the project; built-in search that works offline, dark mode, admonitions, tabs, Mermaid diagrams).
- Written in Markdown in `docs/` in the repo. One source, two outputs:
  - **Bundled in the container** and served by the dashboard at `/docs`, so it always matches the installed version and works without internet. The dashboard's Documentation button opens this.
  - **Published to GitHub Pages** by GitHub Actions on each release, for reading before installing.
- Sections:
  1. **Introduction**: what SubFlux does, in one page.
  2. **Getting started**: installing from the Unraid template, folder mappings, creating `/mnt/user/subs/SubFlux` first, TMDB key, ntfy setup, Windows Review helper install.
  3. **How it works**: the pipeline as a Mermaid diagram, the `!!!` folders, and the routing rules with **worked examples** (e.g. "a French film with English subs and a Greek sub in your collection", "an animated film with a Greek dub", "a silent film without English subs", "a Greek film").
  4. **Dashboard**: every button and what it does, with screenshots.
  5. **Configuration**: every environment variable, with defaults.
  6. **Troubleshooting / FAQ**: e.g. why a movie is in `!!!needs attention`, why a movie is not shown, Review link does nothing, TMDB banner.
  7. **Release notes**.
- Screenshots are generated automatically with Playwright against the dashboard running on **demo data** (fake movies), so they can be refreshed on every release and never show the author's library.
- Docs are updated in the same change as the behaviour they describe.

## 14. Configuration (environment variables)

| Variable | Default | Purpose |
|---|---|---|
| `MEDIA_DIR` | `/unforged` | Watched folder |
| `SUBS_DIR` | `/subs` | Offline collection |
| `SUBS_OUT_DIR` | `/subs-out` | Where confirmed subtitles are saved |
| `EXCLUDE_DIRS` | `cross-seed` | Initial excluded folders, comma-separated. Seeds the dashboard list on first start only |
| `READY_DIR` | `!!!Ready` | Embedded Greek destination |
| `REVIEW_DIR` | `!!!to review` | Passed destination |
| `ATTENTION_DIR` | `!!!needs attention` | Failed verification destination |
| `DUB_DIR` | `!!!needs dub` | Animation with subs but no Greek dub |
| `MOVIES_DIR` | `/movies` | Copy queue destination |
| `SMB_ROOT` | `\\crucible\unforged` | Windows network path of `/unforged`, for the Review button |
| `WINNER_PREFIX` | `WINNER_` | Prefix for the winner's original file |
| `SCHEDULE_CRON` | `0 3 */2 * *` | Run schedule (every other day, 03:00) |
| `SETTLE_MINUTES` | `30` | A unit counts as complete only if nothing in it changed for this long (section 4) |
| `TZ` | `Europe/Athens` | Timezone for the schedule |
| `SCORE_THRESHOLD` | `0.85` | Pass threshold |
| `DISAGREE_TOLERANCE_SEC` | `0.2` | Engine cross-check tolerance (simple sync), tuned in test lab round 3 |
| `MAX_CANDIDATES_PER_SOURCE` | `5` | Cap per source |
| `SUBS4FREE_DELAY_SEC` | e.g. `10-30` | Randomized delay range |
| `OPENSUBTITLES_USER` / `_PASS` / `_API_KEY` | none | OpenSubtitles.com credentials |
| `TMDB_API_KEY` | none, **required** | Animation detection, alternate titles, IMDb links. SubFlux does not run without a valid key |
| `NOTIFY_URLS` | empty | Apprise notification URLs, comma-separated |
| `RETRY_DAYS` | `30` | Postponement for "Retry in 30 days" |
| `HISTORY_MONTHS` | `6` | Event history retention |
| `DRY_RUN` | `0` | `1` = analyse and report only, write and move nothing |
| `DASHBOARD_PORT` | `8687` | Dashboard port |
| `DASHBOARD_HOSTS` | empty | Extra host names the dashboard answers to (comma-separated). Always accepted: IP addresses, names without a dot, `localhost`, `*.local`, `*.ts.net` |
| `PUID` / `PGID` | `99` / `100` | User and group for created files (Unraid nobody:users). `0` is refused (never runs as root) |
| `UMASK` | `0000` | Keeps files editable over SMB |

## 15. Safety rules

- Never modify MKV files.
- Never write to `/subs`, except to `/subs-out` (`/mnt/user/subs/SubFlux`) as described in section 6.
- Never delete media files, from any folder.
- The only subtitle files SubFlux deletes are files it added itself ("Retry in 30 days") and leftovers of extracted archives.
- Never write to `/movies` except through the copy queue, and never overwrite or merge there.
- Never overwrite an existing file.
- **Permissions**: every file and folder SubFlux creates or moves must stay editable and deletable over SMB. Follow Unraid conventions: run as `PUID=99` / `PGID=100` (nobody:users), umask `0000` (as in qbitpull), so files end up `rw-rw-rw-` and folders `rwxrwxrwx`. Configurable through `PUID`, `PGID`, and `UMASK` environment variables.
- `DRY_RUN` must be fully supported. The first real-library runs will be dry runs to tune the threshold.

## 16. Tech stack

- Python 3.12, single container, built by GitHub Actions and published to **Docker Hub and ghcr.io**, the same workflow as qbitpull: push to `main` publishes `:latest` plus a dated tag; push to `test` publishes `:test`; a Monday scheduled build publishes only if something inside the image changed (or `:latest` is 30+ days old); a manual run; pull requests (including Dependabot's) build and test only. Pinned `requirements.txt`; Dependabot monthly for Python packages, base image and build tools. The Unraid template pulls from Docker Hub; the author updates with Unraid's "update ready".
- `ffmpeg` / `ffprobe`, `alass`, `ffsubsync`, `pysubs2`, `guessit`, `subliminal`, `charset-normalizer`, archive tools (unrar or 7z), `rsync`, `apprise`.
- A PowerShell script for the Windows Review helper.
- MkDocs Material for the documentation; Playwright for screenshots.
- SQLite for state.
- An Unraid Community Applications template (XML) for installation. The four `!!!` folder names (`READY_DIR`, `REVIEW_DIR`, `ATTENTION_DIR`, `DUB_DIR`) are in the template under "Show more settings", each with a one-line description of what the folder is for and the warning: "Changing this later creates a new folder. Rename the existing one on disk yourself first." The template sets `DRY_RUN=1`, so a fresh install only analyses until the author turns it off (the app's own default stays `0`). `TZ` is not in the template (Unraid passes the server's time zone to every container), nor `DASHBOARD_PORT` (the template's port mapping changes the host port). The template file is `unraid/subflux.xml` in the repo, installed by hand.

## 17. Build order

1. Scanning, `.part` skip, exclusions, embedded Greek check, moves, database, `DRY_RUN`.
2. Local collection matching, UTF-8 normalization, English-track extraction, sync with both engines, scoring, outcomes, file naming.
3. TMDB lookup (animation, original language, silent film keyword, IMDb ID), Greek dub check, Greek movie rule, and the routing in Step 7.
4. Audio fallback.
5. Dashboard: status, Run now, movie entries, IMDb links, history.
6. Actions: Approve, Retry in 30 days (with rejected candidates), Done, move to !!!Ready, and saving confirmed subs to `/subs-out`.
7. Copy queue.
8. Notifications and the TMDB prerequisite check.
9. Windows Review helper.
10. OpenSubtitles.com and Podnapisi via subliminal.
11. Subs4Free port.
12. Unraid template, README.
13. Documentation site (section 13): content, demo data, screenshots, `/docs` in the container, GitHub Pages publishing. Start the `docs/` folder early and extend it with each step.

Unit tests for scoring, release-name matching, Greek detection (subtitle and audio tracks, including commentary exclusion), reference track selection (section 5, Step 4, using `samples/track-tags.txt`), the completeness check (`.part` and settle time), always-ignored folders, extras folders, manual-move reconciliation, silent movie detection, Official classification (using the author's SubRip examples as fixtures), machine-translated exclusion, candidate ranking, the Step 1 and Step 7 routing rules, and encoding conversion, using fixture files.

## 18. Notes for the build

- **Structure of `/subs`**: see `samples/subs-listing.txt` (a made-up stand-in with the same patterns; the real listing was checked in test lab round 2 and is not kept in the repo). Numbered folders (`1` to `38`, plus `NEW 1`); 10,040 `.srt` and 126 `.ass`, **no archives**; newer files use a `.ell.srt` suffix; some duplicates end in ` (1).srt`; TV episodes are mixed in (ignored: movies only); a few names are not release-style.
- **Real release names**: see `samples/unforged-listing.txt` (a made-up stand-in with the same patterns; the real listing was checked in test lab round 1 and is not kept in the repo). Dot and space separators both occur, and non-ASCII titles (e.g. `Ástin.sem.eftir.er`).
- **Track tagging**: see `samples/track-tags.txt` (mkvmerge output for 10 random MKVs, condensed, with findings at the top). Greek tracks appear as `gre`/`el` in both SubRip and PGS form; English commentary, SDH and forced tracks are common; a `zxx` "Isolated Score" audio track can sit next to normal audio.
- Ask the author before writing code if anything in this spec is unclear or contradicts the samples.

## 19. Runs on crucible

Facts about the author's server that the build depends on (checked 2026-12-12). The builder cannot see the server, so they are recorded here.

- **Unraid 7.4.1**, hostname `crucible`.
- SubFlux uses port **8687**. **Never bind anything to port 443**, including a Tailscale serve or funnel: it belongs to the Unraid WebGUI.
- **qbitpull** runs as root, but after every download it sets folders to `0777` and files to `0666`, so SubFlux (running as 99:100) can write into release folders and move them. It writes straight into `/unforged` with no staging folder (hence the settle check in section 4).
- **Shares**: `/mnt/user/unforged` and `/mnt/user/download` are separate shares, so the copy queue really copies (no hardlinks across them). `/mnt/user/subs` exists; `/mnt/user/subs/SubFlux` must be created before the first start.
- **Recycle Bin plugin** keeps files deleted over SMB in `/mnt/user/unforged/.Recycle.Bin` (ignored by the `.` rule).
