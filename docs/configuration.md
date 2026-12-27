# Configuration

SubFlux is configured with environment variables, set in the Unraid template. An empty value means the default. The less common ones are under **Show more settings**.

If a value can't be used (for example `SCORE_THRESHOLD` set to `85` instead of `0.85`), SubFlux stops at startup and the container log says which setting is wrong and why.

## Folders

| Variable | Default | What it does |
|---|---|---|
| `MEDIA_DIR` | `/unforged` | The folder SubFlux watches for new movies |
| `SUBS_DIR` | `/subs` | Your Greek subtitle collection (read-only) |
| `SUBS_OUT_DIR` | `/subs-out` | Where approved subtitles are saved into the collection |
| `MOVIES_DIR` | `/movies` | Where **Copy to Movies** copies to |
| `EXCLUDE_DIRS` | `cross-seed` | Folders to ignore, comma-separated. Only used on the very first start; after that, manage them in the dashboard's Settings |

## Status folders

These live inside `MEDIA_DIR`. Each name must start with `!!!`.

!!! warning
    Changing one of these later creates a new folder. Rename the existing one on disk yourself first.

| Variable | Default | What goes there |
|---|---|---|
| `READY_DIR` | `!!!Ready` | Movies that need nothing more |
| `REVIEW_DIR` | `!!!to review` | Subtitles synced and passed the check |
| `ATTENTION_DIR` | `!!!needs attention` | Subtitles that failed the check or couldn't be checked |
| `DUB_DIR` | `!!!needs dub` | Animation with Greek subtitles but no Greek dub |

## Processing

| Variable | Default | What it does |
|---|---|---|
| `SCHEDULE_CRON` | `0 3 */2 * *` | When runs happen (every other day at 03:00) |
| `TZ` | `Europe/Athens` | Timezone for the schedule. On Unraid it is set to the server's time zone automatically, so it isn't in the template |
| `SETTLE_MINUTES` | `30` | A download counts as finished only if nothing in it changed for this long |
| `SCORE_THRESHOLD` | `0.85` | Sync score needed to pass (0 to 1) |
| `DISAGREE_TOLERANCE_SEC` | `0.2` | How far the two sync engines may disagree, in seconds |
| `MAX_CANDIDATES_PER_SOURCE` | `5` | Most subtitles tried from each source |
| `SUBS4FREE_DELAY_SEC` | `10-30` | Random pause between Subs4Free requests, in seconds |
| `RETRY_DAYS` | `30` | Wait for **Retry in 30 days** |
| `HISTORY_MONTHS` | `6` | How long event history is kept |
| `WINNER_PREFIX` | `WINNER_` | Prefix for the chosen subtitle's original file |
| `DRY_RUN` | `0` | `1` = analyse and report only (see below). The Unraid template starts with `1` |

## Accounts and notifications

| Variable | Default | What it does |
|---|---|---|
| `TMDB_API_KEY` | none, **required** | Movie lookup. SubFlux doesn't run without a valid key. Get it on themoviedb.org under Settings, API: either the *API Key* or the *API Read Access Token* works |
| `OPENSUBTITLES_USER`, `OPENSUBTITLES_PASS`, `OPENSUBTITLES_API_KEY` | none | OpenSubtitles.com account. Without the API key OpenSubtitles.com isn't searched; without a username and password it's searched without logging in (about 5 downloads a day). Get the key on opensubtitles.com under your profile, API consumers |
| `NOTIFY_URLS` | empty | Where to send problem alerts, comma-separated (see below) |

## Notifications

SubFlux tells you only about problems, never about results:

- TMDB key missing or rejected (no new movies are checked until it's fixed)
- TMDB unreachable at 2 runs in a row (new movies wait until it's back)
- OpenSubtitles.com login rejected (SubFlux continues without logging in), or VIP expired (it continues with the free-account limit; sent once)
- OpenSubtitles.com, Podnapisi or Subs4Free failing 3 runs in a row
- a copy to Movies failing (copies that fail within a minute of each other come as one message)

Each problem is sent once, then at most once a day while it lasts. Once it's fixed, a new occurrence is sent right away.

The easiest setup is [ntfy](https://ntfy.sh): install the ntfy app on your phone, subscribe to a long random topic name (anyone who knows it can read your alerts), and set `NOTIFY_URLS` to `ntfy://your-topic-name`. Gotify, Pushover, email and many others work too: see the [Apprise list of services](https://github.com/caronc/apprise/wiki) for the address format. Then use **Send test notification** in Settings.

## Dashboard and Windows

| Variable | Default | What it does |
|---|---|---|
| `DASHBOARD_PORT` | `8687` | Port inside the container. On Unraid, change the template's **Dashboard port** instead |
| `SMB_ROOT` | `\\crucible\unforged` | Windows network path of `MEDIA_DIR`, used by the **Review** button |
| `DASHBOARD_HOSTS` | empty | Extra web addresses the dashboard answers to, comma-separated (see below) |

### Which addresses the dashboard answers to

To keep other websites from reading or controlling it, the dashboard only answers when you open it by the server's IP, its name (`crucible`), `localhost`, a `.local` name or a Tailscale `.ts.net` name. If you open it through your own web address (for example behind a reverse proxy at `subflux.example.com`), add that name to `DASHBOARD_HOSTS`. Otherwise the page says the address isn't recognised.

## Permissions

| Variable | Default | What it does |
|---|---|---|
| `PUID` | `99` | User that owns files SubFlux creates (Unraid's `nobody`). `0` (root) is refused |
| `PGID` | `100` | Group for files SubFlux creates (Unraid's `users`). `0` is refused |
| `UMASK` | `0000` | Keeps files and folders editable and deletable over SMB |

With the defaults, files come out `rw-rw-rw-` and folders `rwxrwxrwx`, so you can rename, edit or delete anything SubFlux writes from Windows. This includes its own app data folder.

## Dry run

With `DRY_RUN=1`, SubFlux does all of its analysis but changes nothing in your folders: no subtitles written, no folders moved, nothing deleted, nothing saved to the collection. Instead, each run's log lists what it *would* have done, with lines starting `DRY RUN, would`.

Results still appear on the dashboard, so you can judge the outcome before turning dry run off. SubFlux's own temporary files in the app data folder are still written, since syncing needs them.
