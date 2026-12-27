<p align="center"><img src="icon.png" alt="" width="128"></p>

<h1 align="center">SubFlux</h1>

SubFlux finds Greek subtitles for new movies on an Unraid server, syncs them to the video, checks the sync, and sorts each movie folder into a status folder. You only review the results.

## What it does

- **Watches a download folder.** Each movie folder that has finished downloading gets checked, every other day or when you press **Run now**.
- **Skips what needs nothing.** Greek movies, and movies that already carry full Greek subtitles, go straight to `!!!Ready`.
- **Looks for subtitles.** It checks your own collection first, then OpenSubtitles.com, Subs4Free and Podnapisi. Official subtitles (such as SubRip releases) are tried first.
- **Syncs and checks.** Each subtitle is timed against the movie's English subtitle track with two sync tools that must agree, then scored. Without a usable track it falls back to image subtitles, then audio.
- **Sorts the folder.** Passed subtitles go to `!!!to review`, failed ones to `!!!needs attention`, and animation without a Greek dub to `!!!needs dub`. Nothing is overwritten. The subtitle's original file is kept next to the synced `.el.srt`.
- **Dashboard.** Approve, retry or search again, copy finished movies to your library, and open a subtitle in Subtitle Edit on Windows with one click.

## Install on Unraid

1. Create the folder `/mnt/user/subs/SubFlux` (from Unraid's Shares page or over SMB). SubFlux saves approved subtitles there. If it doesn't exist, Docker creates it as root and it won't be editable over SMB.
2. Get a free TMDB API key: themoviedb.org → Settings → API.
3. In the Unraid terminal, download the template:

   ```
   wget -O /boot/config/plugins/dockerMan/templates-user/my-subflux.xml https://raw.githubusercontent.com/coppiman11/SubFlux/main/unraid/subflux.xml
   ```

4. Docker tab → **Add Container** → Template: **subflux**. Check the folders, paste the TMDB key, and optionally add your OpenSubtitles.com account and a notification URL.
5. Apply, then open the dashboard at `http://<server>:8687`.

SubFlux starts in **dry run** (`DRY_RUN=1`). It analyses everything and shows the results on the dashboard, but moves and writes nothing. Once the results look right, edit the container and set `DRY_RUN` to `0`.

Updates arrive through Unraid's "update ready" on the Docker tab.

## Folders

| Container path | Default host path | Access | Used for |
|---|---|---|---|
| `/unforged` | `/mnt/user/unforged` | read/write | New movie folders and the `!!!` status folders |
| `/subs` | `/mnt/user/subs` | read-only | Your Greek subtitle collection |
| `/subs-out` | `/mnt/user/subs/SubFlux` | read/write | Approved subtitles saved into the collection |
| `/movies` | `/mnt/user/download/media/Movies` | read/write | **Copy to Movies** |
| `/config` | `/mnt/user/appdata/subflux` | read/write | Database, logs, temporary files |

All settings are described in [Configuration](docs/configuration.md).

## Safety

SubFlux never changes MKV files, never deletes media, never overwrites a file, and never writes into your collection outside `/subs-out`. Every file and folder it creates stays editable over SMB.

## Credits

The Subs4Free search comes from [LavX/bazarr-provider-catalog](https://github.com/LavX/bazarr-provider-catalog) (MIT license, see `subflux/vendor/subs4free/LICENSE`). Movie data from [TMDB](https://www.themoviedb.org). This product uses the TMDB API but is not endorsed or certified by TMDB. Subtitle sync by [alass](https://github.com/kaegi/alass) and [ffsubsync](https://github.com/smacke/ffsubsync).
