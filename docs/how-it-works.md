# How it works

## Which folders SubFlux looks at

SubFlux treats each folder directly inside your media folder (`/unforged`) as one movie. It looks inside that folder for the movie's MKV file.

### Folders it never touches

- **Any folder starting with `!!!`**: SubFlux's own status folders and yours (like `!!!No Subs` or `!!!READY Series`).
- **Any folder starting with `.`**, such as `.Recycle.Bin`.
- **Ignored folders**: the list in the dashboard's Settings. It starts with `cross-seed` (or whatever `EXCLUDE_DIRS` held on the first start). Names match regardless of case, and `*` works as a wildcard: `cross-seed*` also covers `cross-seed-old`.
- **Loose files** sitting directly in `/unforged`, outside any folder.

Ignored folders don't appear on the dashboard at all.

### Downloads still in progress

A folder is left for a later run if either of these is true:

- it contains a `.part` file anywhere inside it
- anything in it changed in the last `SETTLE_MINUTES` (30 by default)

The second check covers the short moments mid-download when no `.part` file exists yet. The next run that finds the folder settled picks it up.

### Samples and extras

These MKVs don't count as the movie:

- files with `sample` as a separate word in the name (`movie-sample.mkv`, `sample.mkv`), or inside a `Sample` folder
- files inside an extras folder: `Extras`, `Featurettes`, `Behind The Scenes`, `Deleted Scenes`, `Bonus`, `Interviews`, `Trailers`

The extras list is the file `extras-folders.yaml` in SubFlux's app data folder. Add a line like `- Making Of` to extend it. Changes apply from the next run.

### Folders SubFlux leaves alone

Some folders are shown on the dashboard as **Skipped** and never moved:

- **Not a single movie**: more than one movie MKV, or the name looks like a TV episode or season (`Show.S01E03`, `Show.Season.2`).
- **No MKV file found**: for example an `.mp4` or `.avi` release, or a folder that only has a sample.

Use **Ignore this folder** on the dashboard to stop seeing one for good.

### Status folders

At startup SubFlux creates any of its four `!!!` folders that are missing and uses the ones that already exist. Movies already inside them when you install SubFlux are never touched. With dry run on, missing folders are only reported in the log.

## Reading the movie's tracks

SubFlux reads the tracks inside the MKV (with `mkvmerge`) without ever changing the file. It uses them to answer three questions.

### Does it already have Greek?

A subtitle or audio track counts as Greek when any of these is true:

- its language is Greek (`gre`, `ell`, `el`, or a regional form like `el-GR`)
- its language is missing or "undetermined" and its name looks Greek (`Greek`, `Ελληνικά`, `GR`, `Gre`)

Ancient Greek (`grc`) never counts.

- **Greek subtitles**: a Greek subtitle track counts only if it's a full track: not marked *forced*, and without "Commentary" in its name. Image subtitles (PGS) count too.
- **Greek dub**: a Greek audio track, again excluding commentary tracks.

### Which track keeps time?

To check a subtitle's sync, SubFlux compares it against a subtitle track that's already in the movie. Only the timing matters, so the track's language doesn't need to match the movie's: a French film's English subtitles are timed to the French dialogue. It picks, in this order:

1. Plain English text subtitles (no name, or named like *English*, *American*, *British*)
2. Other English text subtitles that aren't SDH (for example *Alternate*)
3. English SDH (used later because sound cues like "[door creaks]" make the check less strict)
4. Text subtitles in any other language, preferring the movie's original language
5. Image subtitles (PGS or VobSub), only when there are no text subtitles, in the same order as above
6. The audio, only when there are no usable subtitle tracks at all

Forced and commentary tracks are never used. Between tracks at the same level, the one with the most lines wins.

Image subtitles are pictures of text, but the movie file records when each picture appears and disappears. SubFlux reads only those times, never the pictures, and uses them as the clock. The check is the same as with a text track, and a subtitle timed this way can pass. The dashboard marks it "timed against image subtitles".

### Is it a silent film?

The main signal comes from the movie database (TMDB). As a backup, SubFlux treats a movie as possibly silent when every audio track is marked "no linguistic content" (`zxx`) or is named like *Score*, *Orchestra*, *Music* or *Soundtrack*. Commentary tracks are left out of this check. A movie with an *Isolated Score* track next to normal dialogue audio is not silent.

## Identifying the movie

SubFlux looks each movie up on TMDB, the movie database, using the title and year in the folder name. The match tells it whether the movie is animated, its original language, whether it's a silent film, its IMDb page, and the other titles it's known by. Those titles help find subtitles filed under another name, like `Beautiful.Beings.2022` for a folder called `Berdreymi.2022`.

### When it counts as a match

A TMDB movie matches only when both of these are true:

- **The year is within one year** of the folder's year. A film shown at festivals in 2021 and released in 2022 still matches.
- **The title is the same** as the TMDB title, the original title, or one of its alternate titles. Capital letters, accents and punctuation don't matter: `Costa.Brava.Lebanon` matches *Costa Brava, Lebanon*, and `Astin` matches *Ástin*.

When several movies fit, SubFlux narrows them down:

1. A movie from the exact year beats one from a year earlier or later.
2. The running time decides: if exactly one candidate is within about 10 minutes of the file's length, it wins. This separates a feature film from a short film with the same name.

Release names sometimes carry the wrong year (`The.Taste.of.Tea.2014` is a 2004 film). When nothing matches within a year, SubFlux accepts a film from any year only if it's the one film with that exact title whose running time is within 5 minutes of the file's.

Titles are compared the way release names write them: dropped apostrophes (`Carlitos.Way` for *Carlito's Way*) and names with two titles (`Sterben.AKA.Dying`) both work.

If that still leaves more than one, SubFlux doesn't guess. A wrong match does more damage than no match: a film wrongly taken for a Greek one would go straight to `!!!Ready` without subtitles.

### When it isn't sure

- **No match**: the movie is treated as not animated, and the dashboard shows "Animation: unknown". The subtitle search runs as usual.
- **Several possible movies**: SubFlux searches for subtitles for all of them. Subtitles for the wrong film don't line up with your file, so the sync check throws them out. The dashboard asks you which movie it is. Until you choose, the movie is treated as not animated.

You can also correct a wrong match from the dashboard. Your choice is remembered for that release folder for good, even after SubFlux moves it, and it's used everywhere from then on.

### How often it asks TMDB

A match is remembered for 6 months, then looked up again, in case TMDB corrected its details. Movies with no clear match are looked up again on every run, in case TMDB has added them since.

If TMDB can't be reached, the run still goes ahead: movies already matched are handled as usual, and new ones are left untouched and tried again at the next run. A missing or rejected TMDB key is different: then nothing is checked until the key is fixed.

## Where movies go without a search

Some movies need no subtitle search at all. SubFlux moves them straight on:

| The movie | Goes to |
|---|---|
| Greek film (TMDB's original language is Greek), animated or not | `!!!Ready` |
| Not animated, and has a Greek audio track | `!!!Ready` |
| Has a full Greek subtitle track, and isn't an animation lacking a Greek dub | `!!!Ready` |
| Animation with a full Greek subtitle track but no Greek dub | `!!!needs dub` |

A Greek film counts even when its audio tracks carry no language label, since Greek releases often leave them blank. A Greek audio track on a foreign animation means a dub, not a Greek film, so that movie still gets a subtitle search. Movies TMDB couldn't place count as not animated.

Everything else gets a subtitle search (see "After the timing check" below).

### How moving works

SubFlux moves the whole movie folder in one step, with everything inside it. It never copies files across or leaves an empty folder behind.

If a folder with the same name already exists in the destination, SubFlux leaves the movie where it is and flags it on the dashboard ("A folder with this name already exists in !!!Ready"). It never merges two folders.

Once SubFlux has moved a folder, later runs don't process it again.

With dry run on, nothing moves. The dashboard and the log show where each movie *would* go, and the first run with dry run off moves it.

## Preparing subtitle files

Before SubFlux checks a subtitle's timing, it cleans the file up. Your original files are never changed: the work happens on copies in SubFlux's app data folder.

- **Archives**: `.zip`, `.rar` and `.7z` files are unpacked. Each subtitle inside becomes its own candidate, so an archive with `CD1` and `CD2` files gives two. Everything else in it (`.nfo` files, images) is ignored. Archives in your collection are read in place and never deleted.
- **Old Greek encodings**: many Greek subtitles are saved as Windows-1253 or ISO-8859-7, which show up as gibberish in some players. SubFlux converts them to UTF-8, which every player reads. It tells the two apart by how the text reads, since they differ mainly in accented capitals like Ά.
- **Other formats**: `.ass`, `.ssa`, `.vtt` and `.sub` files are converted to `.srt`. Styling such as fonts and screen positions is dropped; italics are kept.
- **Is it really Greek?** Sources sometimes label the language wrongly. A file counts as Greek only if at least half of the letters in its dialogue are Greek and it has more than a few lines. Greek subtitles with English song lyrics still pass. SubFlux also catches Russian files that only *look* Greek because of their encoding.
- **Same subtitle, different file**: SubFlux recognizes a subtitle by its text alone, ignoring timing, line numbers, formatting and encoding. A copy found in two places is tried only once, and a subtitle you rejected stays rejected even if it turns up re-timed or renamed.

## Finding subtitles in your collection

SubFlux keeps an index of every subtitle file in your collection (`/subs`, all subfolders). The first run reads all the names, which takes about a minute for 10,000 files. After that, only new or changed files are read.

### Which files count as a match

A collection file is a candidate when its name gives:

- **the same title**: any title TMDB knows the movie by, or the one in the folder name. A folder called `Kwaidan.1964` finds `Kaidan 1964`, and `El.secreto.de.sus.ojos.2009` finds `The.Secret.in.Their.Eyes.2009`.
- **the same year**: the folder's year or TMDB's.

Files with no year in the name (`Amelie.srt`) still count, but come last.

Newer `.ell.srt` names and duplicates ending in ` (1).srt` are handled. TV episodes in the collection are never matched.

### Which match is tried first

1. Same release group as your copy (both `-GrpA`): most likely timed for exactly your file
2. Same release type (both BluRay, or both WEB). See "Release types" below
3. Anything else with the same title and year
4. Same title, no year in the file name
5. Almost the same title, same year: a letter or two off, for misspelled names like `Vicky.Christina.Barcelona`. Only for titles of 8 or more letters, since one letter turns a short title into another (*Drive*, *Driven*). If such a file belongs to a different film, the timing check rejects it.

### Release types

SubFlux reads the release type from the name, and these count as the same type:

- **UHD**: UHD BluRay, UHDBD, 2160p BluRay
- **BluRay**: BluRay, BDRip, BRRip, BDRemux
- **WEB**: WEB-DL, WEBRip
- **DVD**: DVDRip
- **HDTV**

UHD is its own type: for a UHD movie, a UHD subtitle is the same type and a BluRay one isn't. UHD discs often share the BluRay timing, but not always.

### Subtitles already in the movie folder

A subtitle that came with the release, or one you dropped into the folder yourself, is tried before the collection. SubFlux never takes its own files for one of these: the `.el.srt` it writes, the `WINNER_` copy, and the candidate copies it adds.

### A release that already has an `.el.srt`

Some releases ship their own Greek `.el.srt`. SubFlux first checks that it really is Greek and not machine-translated. Then both sync tools try it. If it passes and neither tool needed to move anything, it is already in sync: SubFlux leaves it exactly as it is, searches nothing else, and moves the movie to `!!!to review`.

Otherwise it is tried like any other subtitle in the folder. If it wins after syncing, it is renamed `WINNER_<name>` and the synced copy becomes the `.el.srt`. If another subtitle wins, it is renamed `<movie>.release.srt`, so the folder never has two `.el.srt` files for Plex to choose from.

Why both tools and not just the score: a subtitle that is half a second late everywhere still scores above 85%, because most lines stay on screen for two or three seconds and still overlap. Only the tools notice the offset.

## Which subtitle is tried first

### Official subtitles

Some Greek subtitles were ripped from an official release (a Blu-ray or a TV broadcast) rather than translated by fans. They're usually the most accurate, so SubFlux tries them first. It calls a subtitle **Official** when one of these appears: `subrip` (or `sub rip`), `(DVD)` (with the brackets: names ending in `(DVD)` were ripped from the DVD), `*OFFiCiAL*` (with the asterisks), `-OFFiCiAL-` (with the dashes) or `ΕΠΙΣΗΜΟΙ ΥΠΟΤΙΤΛΟΙ`. It looks in:

- the release name, description, comments or uploader on the site it came from, such as a Subs4Free release ending in `[SubRip]` or `(DVD)`, or a subtitle uploaded by the `-OFFiCiAL-` account on OpenSubtitles.com (tens of thousands of official subtitles)
- the first 5 or the last 10 lines of the file itself, where rippers put their credit, like `SubRip Antilop7` or `SUBRIP-ΔΙΟΡΘΩΣΕΙΣ-ΣΥΓΧΡΟΝΙΣΜΟΣ june`

Formatting such as fonts and colors is ignored, and so are capital letters and Greek accents. Everything else is **Unknown**. The dashboard shows which line or listing made a subtitle Official.

The list of words is the file `official-signals.yaml` in SubFlux's app data folder. Add a line like `- Υποτιτλισμός Videopress` to extend it. A space in a word also matches a dot, dash or underscore. Changes apply from the next run.

When the same subtitle turns up in two places and only one of them says it's Official (for example, the site's description does but the file doesn't), both copies count as Official, since the text is the same.

### Subtitles that are never used

- **Machine-translated**: when the site flags a subtitle as machine or AI translated, SubFlux never downloads or tries it.
- **Not Greek**: see "Is it really Greek?" above.
- **Rejected by you**: subtitles you turned down with **Retry in 30 days** or **Search again** are never tried again for that movie, even renamed or re-timed.
- **Duplicates**: the same subtitle found in several places is tried once, from the best place.

### The order

1. Official, from your own files (the movie folder first, then the collection)
2. Official, from the subtitle sites
3. Unknown, from your own files (the movie folder first, then the collection)
4. Unknown, from the subtitle sites

Within each group, each of these decides in turn:

1. How close the release is to your copy: the match order above (same release group first). A subtitle in the movie folder always comes before the collection.
2. Where it came from: the movie folder, the collection, then OpenSubtitles.com, Subs4Free and Podnapisi
3. Release type: UHD, BluRay, WEB, DVD, HDTV, then anything else
4. Downloads: the most downloaded first (OpenSubtitles.com and Subs4Free show a count)

So a subtitle timed for a release like yours is tried first, whichever site it's on.

At most `MAX_CANDIDATES_PER_SOURCE` subtitles (5 by default) are tried from each source. SubFlux stops at the first one that passes the timing check.

### When the subtitle sites are searched

- **No Official subtitle in your own files**: SubFlux searches the sites right away, so an Official subtitle from a site is tried before your Unknown ones.
- **An Official subtitle in your own files**: SubFlux tries it first and searches the sites only if it fails.

When the sites are searched, the first `MAX_CANDIDATES_PER_SOURCE` subtitles from each one (from Subs4Free, the first 3) are downloaded straight away, so SubFlux can check their first and last lines for the Official signal before deciding the order. Searching costs nothing; only downloads count against a site's daily limit.

### Subs4Free

Subs4Free is a Greek site, searched by title and year, with no account. SubFlux uses the Subs4Free provider from the [Bazarr provider catalog](https://github.com/LavX/bazarr-provider-catalog) (MIT licence), which gets past the site's bot check by itself.

To be polite to the site, SubFlux waits a random 10 to 30 seconds before every request (`SUBS4FREE_DELAY_SEC`). A download takes two requests (the subtitle's page, then the file), so a movie that needs Subs4Free takes about 4 minutes. That's why only the first 3 are downloaded straight away; the 4th and 5th are downloaded only if their turn comes. Subtitles in more than one file (2CDs) are skipped.

If Subs4Free refuses downloads for too many requests, SubFlux stops using it for the rest of the run and counts it as a failed run (see below). If that keeps happening, try a longer `SUBS4FREE_DELAY_SEC`.

### OpenSubtitles.com and Podnapisi

Both are searched in Greek, by the movie's TMDB entry on OpenSubtitles.com and by title and year on Podnapisi. Podnapisi needs no account.

OpenSubtitles.com needs an API key (`OPENSUBTITLES_API_KEY`). Without one it isn't used. With a key but no username and password it's used without logging in, which allows about 5 downloads a day; a free account allows about 20, a VIP account many more. Settings shows which of these applies.

When the container starts, and again at the start of every run, SubFlux logs in and reads the account:

- **Login rejected**: it keeps searching without logging in, shows a banner and notifies you.
- **VIP expired**: it keeps going with the free-account limit, shows a banner and notifies you once.

SubFlux never assumes a limit: it reads how many downloads are left. Below 10, it stops downloading OpenSubtitles.com subtitles early and only downloads each one when its turn comes. When none are left, it stops downloading from OpenSubtitles.com until the next run. A movie that still had OpenSubtitles.com subtitles to try stays in `/unforged` and is tried again at the next run; the Still searching page says how many are waiting ("OpenSubtitles daily limit reached: 3 subs not tried yet"), and the status line says the limit was reached.

### When a site isn't working

A site that doesn't answer or returns an error is skipped for the rest of the run, and the other sources are still searched. Only after it has failed 3 runs in a row does the dashboard show a banner and SubFlux notify you. The banner says what went wrong in one sentence (the site can't be found, didn't answer in time, answered with an error, or its bot check blocked SubFlux); the full error is in the run log. Runs that didn't need to search online don't count either way.

## Checking the timing

Each subtitle is lined up against a subtitle track already inside the movie (see "Which track keeps time?" above). That track is only used as a clock: what matters is when its lines appear, not what they say.

### Lining it up

SubFlux tries the simplest fix first:

1. **One delay for the whole file**, plus a framerate correction when the subtitle was made for another version of the movie (for example 25 fps instead of 23.976). Two tools do this independently, alass and ffsubsync, and SubFlux keeps whichever fits better. They must also agree with each other: if their results are more than `DISAGREE_TOLERANCE_SEC` apart (0.2 seconds by default), one of them has probably locked onto the wrong spot, often one line off, and the subtitle can't pass.
2. **Several delays**, only if the first step didn't pass. alass may split the file into parts with different delays, which fixes a cut with an extra or missing scene. This result never passes on its own, however well it fits: splitting can also force a subtitle for a different release to fit. The movie goes to `!!!needs attention` and the dashboard shows each part.

### The score

The score is the share of Greek lines that are on screen at the same time as at least one line of the reference track (with a tenth of a second of leeway). Greek and English subtitles split sentences differently, so 100% is rare; a good match is usually above 95%. A subtitle passes when it scores at least `SCORE_THRESHOLD` (0.85 by default) and both tools agree. The bar sits well above chance: in testing, a subtitle for a completely different film still scored 75%, because in a talky movie some dialogue is on screen almost all the time.

### What SubFlux changed

The dashboard sums up what happened to the chosen subtitle's timing:

- "No timing change needed"
- "Shifted +2.35 s"
- "Shifted +0.80 s, stretched 4.3% (25 → 23.976 fps)"
- "3 segments: +1.20 s until 00:41:10, then +41.6 s, then +40.9 s from 01:22:05"

Delays over 30 seconds are flagged, since they often mean the subtitle belongs to a different release. The details also say whether the file's encoding was converted (for example from Windows-1253 to UTF-8) and confirm that the text itself wasn't changed.

### Where it fits

For every subtitle tried, SubFlux also records how well each 5-minute stretch of the movie lines up, so the dashboard can show a bar the length of the movie: green where the subtitle fits, red where it doesn't. Each red part names its time range, its score and the lines it covers in the `.el.srt`, for example "41:10 to 58:30, lines 512 to 744, 31%", plus the text of its first and last line. The line numbers match the row numbers in Subtitle Edit; the text helps you find the spot again after edits that renumber the file. A red part starts and ends at the first and last line that doesn't fit.

## After the timing check

### Where the movie goes

| Result | Not animated (or unknown) | Animation with a Greek dub | Animation without a Greek dub |
|---|---|---|---|
| A subtitle passed | `!!!to review` | `!!!to review` | `!!!needs dub` |
| None passed (low score, the tools disagreed, only a split fitted, timed against the audio) | `!!!needs attention` | `!!!needs attention` | `!!!needs attention` |
| Silent film with no subtitle track to time against | `!!!needs attention` | `!!!needs attention` | `!!!needs attention` |
| Nothing found | stays in `/unforged` | `!!!Ready`, no subtitle (the dub is enough) | stays in `/unforged` |

When none passed, the `.el.srt` is the subtitle with the highest score, so you start from the best fit. The dashboard says how it was lined up; be careful with one that only fitted after splitting.

A silent film with no usable subtitle track is not synced at all (its audio has no speech to time against): the best-ranked subtitle is written as it is.

A movie with no usable subtitle track is timed against its audio, by ffsubsync alone. Nothing can confirm that result, so it never passes: every subtitle found is tried, the one ffsubsync rates best becomes the `.el.srt`, and the movie goes to `!!!needs attention`. ffsubsync's rating only compares subtitles for the same movie; it isn't a percentage. The first subtitle takes about 20 seconds (SubFlux listens to the whole soundtrack once); the rest take a second or two each.

### Files written into the movie folder

Next to the MKV:

| File | What it is |
|---|---|
| `<movie>.el.srt` | The chosen subtitle, in UTF-8 and synced. Plex and Jellyfin both read `el` as Greek |
| `WINNER_<original name>` | The chosen subtitle's original file, unchanged |
| `<original name>` | Every other subtitle tried, unchanged |

- A subtitle that was already in the folder is renamed with the `WINNER_` prefix in place when it wins, and left alone when it doesn't.
- Subtitles from the collection are copied in under their original names. The collection itself is never changed.
- If a name is taken, a number is added (`Movie.1.el.srt`, `Other (1).srt`). Nothing is ever overwritten.
- To undo, delete the `.el.srt`.
- A movie that came with an `.el.srt` that was already in sync gets no new files at all.
- If the destination already has a folder with the same name, nothing is written and the movie stays where it is, flagged on the dashboard.
- With dry run on, nothing is written or moved, but every score is recorded so you can see what would happen.

### Still searching

A movie with nothing found stays in `/unforged` and is searched again at every run. SubFlux records when the search started, how many runs have tried, and the last try, for the Still searching page. When subtitles were found but none could be used, it says why, for example "Found 3, none usable: 2 rejected by you, 1 not Greek". When the OpenSubtitles.com daily limit stopped the search, it says how many subtitles are still to try.

The search ends when a subtitle passes, when you move the folder yourself, or when you drop a Greek `.srt` into the folder: the next run tries it like a subtitle that came with the release.

## When you move folders yourself

You can move movie folders over the network share whenever you like. At the start of every run (and, once the dashboard exists, every time you open it), SubFlux checks where each movie it knows about actually is:

| You moved it | What SubFlux does |
|---|---|
| Into `!!!Ready`, with an `.el.srt` you haven't approved yet | Counts it as approved, and saves the `.el.srt` to your collection when it should (see below) |
| Into another `!!!` folder | Notes the new place |
| Out of `/unforged` altogether | Marks it gone and drops it from the dashboard |
| Back into `/unforged` | Re-checks its `.el.srt` at the next run (see below) |

### Moved back into `/unforged`

You might have fixed the `.el.srt` in Subtitle Edit and want SubFlux to check it again. It doesn't search for new subtitles; it checks the one that's there:

- **Already in sync** (both tools find nothing to move): left exactly as it is, and the movie goes to `!!!to review`.
- **Not in sync**: your file is kept as `<movie>.el.edited.srt` and the re-synced copy becomes the `.el.srt`. Re-syncing only changes timings, so your text fixes are in both. The movie then goes where the result says, `!!!to review` or `!!!needs attention`.
- **No `.el.srt` left** (you deleted it): a fresh search. The `WINNER_` file gets its original name back and is tried again along with everything else. Nothing is marked as rejected; use Retry in 30 days for that.

## Saving to your collection

When you approve a movie (or drag it into `!!!Ready`), SubFlux copies its `.el.srt`, as it is at that moment with your edits, to `/subs-out/<year>/<movie>.el.srt`. The year is when SubFlux synced it. It's saved when:

- SubFlux changed its timings,
- it came from a subtitle site, or
- it came with the release and was already in sync.

A subtitle from your own collection that needed no change isn't saved: you already have it.

Nothing is saved twice. SubFlux compares the words and the timings with every subtitle in your collection, whatever its name. A copy that's only been renamed or re-encoded counts as the same subtitle. A copy with new timings (synced to a different release) is new, and is saved under that release's name. The first time, SubFlux reads every file in the collection, which can take a few minutes; after that it reads only new or changed files. If the name is taken by a different subtitle, a number is added (`Movie.1.el.srt`).

With dry run on, SubFlux only says what it would approve and save. The approval counts once dry run is off.

## When SubFlux runs

SubFlux runs on the schedule in `SCHEDULE_CRON`, every other day at 03:00 by default, in the container's time zone (`TZ`). Only one run happens at a time. While a run is going, SubFlux keeps a line saying what it's doing, for example "Running: syncing Marama 2025, candidate 2 of 4"; the dashboard will show it.

### How long history is kept

Each movie's entry stays for as long as its folder exists. Its history (searches, subtitles tried, scores, moves) is trimmed after `HISTORY_MONTHS` months, 6 by default, except:

- a movie still searching keeps its full history until a subtitle is found or the folder leaves `/unforged`
- the subtitle chosen for each movie is always kept

A folder that's gone disappears from the records once its history has aged out. Trimming never touches files.
