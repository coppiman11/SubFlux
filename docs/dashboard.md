# Dashboard

Open `http://<server>:8687` (or the port set in `DASHBOARD_PORT`) in a browser. There is no login. The page refreshes by itself every 5 seconds, or every 2 seconds while a run is going.

## Header

- **Review helper**: how to install the Windows helper that makes the Review button open a sub in Subtitle Edit, with **Download installer** (see [Review helper](#review-helper)).
- **Documentation**: these pages, in a new tab.
- **Settings**: the OpenSubtitles.com account, the Ignored folders list and notifications.
- The badge next to the name shows **Idle**, **Running** or **Offline** (the page can't reach SubFlux).
- The logo changes colour each time the dashboard opens, cycling through sage, ochre, teal and terracotta (the browser tab icon follows). It's decoration only: the colour says nothing about SubFlux's state.

## Banners

Shown at the top only when something needs your attention:

- **Dry run**: always shown while `DRY_RUN=1`. Nothing is moved or written. The page shows what SubFlux would do.
- **SubFlux stopped: TMDB rejected the API key** (or **TMDB_API_KEY is not set**), in red: no new movies are checked until the key is fixed. Copy to Movies and the other buttons still work. SubFlux checks the key when it starts and before every run; after changing the key in the container settings, restart the container.
- **TMDB couldn't be reached during the last run**: the run went ahead with the movies SubFlux already knew, and says how many new ones were skipped. They're tried again at the next run.
- **OpenSubtitles.com rejected the login**: SubFlux keeps searching without logging in (about 5 downloads a day). Check `OPENSUBTITLES_USER` and `OPENSUBTITLES_PASS`.
- **OpenSubtitles.com VIP has expired**: SubFlux continues with the free-account limit of about 20 downloads a day. You're notified once; the banner stays until you dismiss it with the X or renew VIP.
- **OpenSubtitles.com isn't working** (or **Podnapisi**, **Subs4Free**): it failed 3 runs in a row, with the last error; the other sources are still searched.
- **Notifications could not be sent**: check `NOTIFY_URLS`. **Send test notification** in Settings shows the exact error.
- **Can't reach SubFlux**: the page keeps showing what it last loaded and keeps retrying.

## Status

- **Idle** with the next scheduled run and a summary of the last one, or the live **Running: …** line saying what SubFlux is doing right now. When the last run used up the OpenSubtitles.com downloads for the day, the summary adds "OpenSubtitles daily limit reached; continues at the next run."
- If the last run stopped before it finished (for example, the container restarted mid-run), a red line says so. The details are in the log in `/config/logs`.
- **Still searching (N)** opens the list of movies with no usable sub yet.
- **Run now** starts a run straight away. It is disabled while a run is going.
- **Copy queue**, while movies are waiting or copying: the movie being copied with its progress, a second bar for the whole queue (when it holds more than one movie), **Pause** / **Resume** and **View queue**. A red line says when a copy needs you.

## Movie list

Movies are grouped by what they need from you, most urgent first. Empty groups are hidden. Hover over (or click) a group's name, shown with a dotted underline, for a one-line explanation.

| Group | What's in it |
|---|---|
| Needs you | Folders SubFlux skipped, name collisions, errors, and movies TMDB was unsure about |
| Needs attention | Synced, but a check failed |
| To review | Synced and passed |
| Needs dub | Animation without a Greek dub |
| Ready | Approved |

**Ready** shows the 10 most recent movies, with **Show more** for the rest. Once every movie in it has been copied to Movies, the group is folded away.

Each movie shows its title and year (linked to IMDb, or to TMDB when there is no IMDb id), its flags (Animation, Greek dub, Silent), the release folder name and why it is where it is.

**Skipped: not a single movie** appears the first time SubFlux finds a folder with several videos or a TV-style name (such as `S01E03`), or with no MKV at all. It stays until you ignore the folder in Settings or the folder leaves `/unforged`.

**Name collision** means a folder with the same name already exists where SubFlux wanted to move this one. SubFlux leaves it in `/unforged` and moves nothing. Rename or remove one of the two in Explorer.

**TMDB unsure** lists the movies TMDB found for the folder, each with its running time, original title and TMDB page. Click **Use this movie** on the right one, or **Search TMDB** if it isn't listed. The movie's other buttons appear once it is picked.

### Details

Click the arrow next to a movie to open its details:

- **TMDB match**: the movie SubFlux matched, with its running time, in a strip at the top with **Change movie** to pick another (see below).
- **Chosen sub**: where it came from (collection path and its Windows path, or the subtitle's page online), its original file name, its class (Official/SubRip or Unknown) and what made it so, its name in the movie folder, the sync method and the score.
- **What SubFlux changed**: one line (for example "Shifted +2.35 s"), with **Details** for the rest: encoding conversion, and confirmation that the text itself was not changed. Shifts over 30 seconds are shown in amber, since they often mean the sub was made for another release.
- **Where it fits**: a bar the length of the movie. Green where the sub lines up with the movie, red where it doesn't, grey where there are no subtitle lines to check. White ticks mark where a split sync cut the file. Every red stretch is also listed with its time range, score and the `.el.srt` lines it covers (numbers plus the first and last line's text).
- **Candidates tried**: every sub tried in the latest search, with its source, class, score, a small fit bar and the result.
- **History**: what happened to the movie, newest first.

## Buttons

Each movie has the buttons for the folder it is in, on the right of its row (below it on a phone).

| Folder | Buttons |
|---|---|
| Needs attention, To review | **Review**, **Approve** and **Retry in 30 days**. With no `.el.srt` in the folder: **Search again** and **Retry in 30 days** |
| Needs dub | **Done, move to !!!Ready** |
| Ready | **Copy to Movies**. While waiting: **Remove from queue**. After a failure or name collision: **Try again** |
| Skipped | **Ignore this folder** |

- **Review** opens the movie's `.el.srt` in Subtitle Edit (your default app for `.srt` files) straight from the share, with the video. It needs the Review helper (below) and only shows on Windows. It works during runs too. Each click shows "Opening <movie> in Subtitle Edit". If you click Review on the same movie again within 20 seconds and nothing opened, the message turns into a warning, "Subtitle Edit didn't open?", with a link to install the helper.
- **Approve** accepts the `.el.srt` as it is now, edits included. The folder moves to `!!!Ready`, or to `!!!needs dub` for animation without a Greek dub. On entering `!!!Ready` the sub is saved to the collection when SubFlux re-timed it or downloaded it, unless the same sub is already there.
- **Retry in 30 days** asks first, listing what it will do: delete the files SubFlux added (the `.el.srt` and the candidate copies), give a sub that came with the release its name back, reject the subs tried for this movie so they are never tried again, and move the folder back to `/unforged`. The search starts again after 30 days (`RETRY_DAYS`). If you edited the `.el.srt`, the dialog warns that your edits will be deleted.
- **Search again** does the same without the wait: the next run searches.
- **Done, move to !!!Ready** checks the MKV's audio again. If there is still no Greek audio track, it asks before moving. The sub is saved to the collection as with Approve.
- **Ignore this folder** adds the folder to Ignored folders and removes the row. To undo, remove it in Settings.
- **Copy to Movies** adds the movie to the copy queue (see below).
- **Change movie** (at the top of a movie's details) opens a list of TMDB movies for the folder name, with a search box. Picking another movie moves the folder back to `/unforged` with all its files; the next run re-checks its sub with the right movie and sorts it again. A sub that still fits is kept, edits included. In `!!!Ready` only the title and links change.

After a button works, a short message at the bottom right says what happened. If it can't be done (for example, the folder was moved by hand, or a folder with the same name is already in the destination), the reason shows under the buttons and nothing moves. While a run is going, the buttons are disabled, except the copy queue's. With `DRY_RUN=1` nothing changes: the message says what would have happened.

## Copy queue

**Copy to Movies** on a Ready movie copies its whole folder to `/movies`, the Plex library. The original stays in `!!!Ready`. Movies are copied one at a time, in the order you added them, with rsync.

- The row shows **In copy queue · 2nd** while it waits, **Copying 42%** while it copies, then **Copied**. A copied movie isn't offered for copying again.
- **View queue** opens the whole queue: the movie copying now, the ones waiting (each with **Remove**), problems, and the last 5 copied.
- A waiting movie can be removed. A copy that has started can't be cancelled, since it would leave a half-copied folder in Movies; pause the queue instead.
- **Pause** stops copying at once, even in the middle of a file. What's copied so far is kept and **Resume** continues from there. The queue stays paused after a restart. You can still add movies while it is paused.
- If the container restarts during a copy, the copy resumes by itself.
- **Not copied: name taken**: Movies already has a folder with that name. SubFlux never copies over or into it. Rename or move that folder, then click **Try again**.
- **Copy failed**: the reason is shown (for example, not enough free space). **Try again** continues in the folder SubFlux already started; it isn't treated as a name collision. Failed copies are also notified.
- With `DRY_RUN=1` nothing is queued or copied: the message says what would be copied and its size.

## Still searching

Every movie with no usable sub yet, oldest first: title, when the search started, how many runs tried, and the last try. When subs were found but none could be used, the row says why (for example "Found 3, none usable: 2 rejected by you, 1 not Greek"). When the OpenSubtitles.com daily limit stopped the search, it says how many are still to try ("OpenSubtitles daily limit reached: 3 subs not tried yet"). Rows searching for more than 6 months are highlighted. Type in the box to filter by title.

## Settings

**Online sources** shows the OpenSubtitles.com account: **VIP**, **Free account**, **Not logged in** (about 5 downloads a day) or **Not set up** (no `OPENSUBTITLES_API_KEY`, so OpenSubtitles.com isn't searched). SubFlux checks the account when the container starts, so after changing the credentials (which restarts the container) it shows **Checking** for a few seconds. If OpenSubtitles.com doesn't answer, it says **Couldn't check**, and SubFlux tries again at the next run. The number of downloads left isn't shown.

Below it, **Subs4Free** and **Podnapisi** show how their last run went:

- **Working**: no problems.
- **Failed last run**, with what went wrong in one sentence, like "Podnapisi didn't answer: www.podnapisi.net can't be found." It's tried again at the next run. The full error is in the run log.
- **Not working** (amber): it failed 3 runs in a row, the same as the banner.
- **Not used yet**: no movie has needed an online search since SubFlux was installed.

**Ignored folders** are folders in `/unforged` that SubFlux never touches. Add, edit or remove names here; changes apply from the next run. `*` matches anything. SubFlux's own `!!!` folders are always ignored and listed below for reference.

**Notifications** says whether notifications are on and how many addresses `NOTIFY_URLS` has (the addresses themselves aren't shown, since an ntfy topic works like a password). **Send test notification** sends one right away and shows the result, or the error if it couldn't be sent. When `NOTIFY_URLS` is empty, notifications are off and problems only show on the dashboard.

## Manual moves

Every time you open the dashboard, SubFlux checks for folders you moved by hand (for example a drag to `!!!Ready` in Explorer) and updates the list. While a run is going, the run does that check itself.

## Review helper

Browsers can't open files on your network by themselves, so the Review button uses a `subflux://` link that a small helper on your Windows PC handles. Install it once per PC:

1. Click **Review helper** at the top of the dashboard, then **Download installer**.
2. In your Downloads folder, right-click `install-review-helper.ps1` and choose **Run with PowerShell**. If Windows warns about a file from the internet, choose **Run once**.
3. Click **Review** on a movie. The first time, your browser asks whether to open the SubFlux link: tick **Always allow**, then **Open**.

The helper installs for your Windows user only and needs no admin rights. It only opens `.srt` files under the share in `SMB_ROOT`; any other link is ignored. It runs without opening a window. If the file has moved since the page loaded, it tells you to reload the dashboard.

The installer has your `SMB_ROOT` built in. After changing `SMB_ROOT`, download it again and run it: it offers **Update**. Running it again also offers **Remove**.
