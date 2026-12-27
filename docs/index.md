# SubFlux

SubFlux finds Greek subtitles for new movies on your Unraid server, syncs them to the video, checks the sync, and sorts each movie folder into a status folder. You only review the results.

## Install on Unraid

1. Create the folder `/mnt/user/subs/SubFlux` (from Unraid's Shares page or over SMB). SubFlux saves approved subtitles there. If it doesn't exist, Docker creates it as root and it won't be editable over SMB.
2. Get a free TMDB API key: themoviedb.org → Settings → API.
3. In the Unraid terminal, download the template:

    ```
    wget -O /boot/config/plugins/dockerMan/templates-user/my-subflux.xml https://raw.githubusercontent.com/coppiman11/SubFlux/main/unraid/subflux.xml
    ```

4. Docker tab → **Add Container** → Template: **subflux**. Check the folders, paste the TMDB key, and optionally add your OpenSubtitles.com account and a notification URL ([Configuration](configuration.md)).
5. Apply, then open the dashboard at `http://<server>:8687`.

SubFlux starts in **dry run**: it analyses everything and shows the results on the dashboard, but moves and writes nothing. Once the results look right, edit the container and set `DRY_RUN` to `0`.

Updates arrive through Unraid's "update ready" on the Docker tab.

!!! note "Work in progress"
    More pages are added as each part is finished.
