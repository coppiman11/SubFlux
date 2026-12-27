#!/bin/sh
# Test lab (BUILD_PLAN.md, "Local test lab"): run SubFlux in Docker on
# ~/subflux-lab, the same way it runs on Unraid.
#
#   ./scripts/lab.sh names   TMDB lookup for every name in ~/subflux-lab/unforged-list.txt
#   ./scripts/lab.sh subs    collection matches for every name (unforged-list.txt + subs-list.txt)
#   ./scripts/lab.sh run     one real run on ~/subflux-lab/unforged (moves folders)
#   ./scripts/lab.sh dry     one dry run (moves nothing)
#   ./scripts/lab.sh scores  every subtitle tried: score, engine gap, poor-fit parts
#   ./scripts/lab.sh reset   put every movie back into unforged/ and forget all runs
#   ./scripts/lab.sh dash    (re)start the lab dashboard container subflux-lab on port 8687,
#                            copy queue target ~/subflux-lab/movies
#
# The TMDB key is asked for each time (hidden) unless TMDB_API_KEY is set.
# run, dry and dash also ask for the OpenSubtitles.com API key, username and
# password (hidden; press Enter to skip) unless OPENSUBTITLES_API_KEY is set.
# They are passed to the container only, never written to a file.
set -e
cd "$(dirname "$0")/.."
LAB="${LAB:-$HOME/subflux-lab}"
mkdir -p "$LAB/unforged" "$LAB/config" "$LAB/subs" "$LAB/subs-out" "$LAB/movies"

ask_key() {
    if [ -z "$TMDB_API_KEY" ]; then
        printf "TMDB key (hidden): "
        stty -echo; read -r TMDB_API_KEY; stty echo; echo
    fi
    export TMDB_API_KEY
}

hidden() {      # hidden VAR "prompt"
    printf "%s" "$2"
    stty -echo; read -r value; stty echo; echo
    eval "$1=\$value"; export "$1"
}

ask_opensubtitles() {
    [ -n "$OPENSUBTITLES_API_KEY" ] && { export OPENSUBTITLES_API_KEY OPENSUBTITLES_USER OPENSUBTITLES_PASS; return; }
    hidden OPENSUBTITLES_API_KEY "OpenSubtitles.com API key (hidden, Enter to skip): "
    [ -z "$OPENSUBTITLES_API_KEY" ] && return
    hidden OPENSUBTITLES_USER "OpenSubtitles.com username (hidden, Enter to skip): "
    [ -z "$OPENSUBTITLES_USER" ] && return
    hidden OPENSUBTITLES_PASS "OpenSubtitles.com password (hidden): "
}

subflux() {
    docker run --rm -e TMDB_API_KEY -e OPENSUBTITLES_API_KEY -e OPENSUBTITLES_USER -e OPENSUBTITLES_PASS \
        -e SUBS4FREE_DELAY_SEC -e DRY_RUN="${DRY_RUN:-0}" \
        -e PUID="$(id -u)" -e PGID="$(id -g)" -e SETTLE_MINUTES="${SETTLE_MINUTES:-0}" \
        -v "$LAB/unforged:/unforged" -v "$LAB/config:/config" -v "$LAB/subs:/subs:ro" \
        -v "$LAB:/lab:ro" \
        subflux:local python -m subflux "$@"
}

case "$1" in
    names)
        [ -f "$LAB/unforged-list.txt" ] || { echo "Missing $LAB/unforged-list.txt"; exit 1; }
        docker build -q -t subflux:local . >/dev/null
        ask_key
        subflux tmdb-names /lab/unforged-list.txt | tee "$LAB/names-result.txt"
        echo "Saved to $LAB/names-result.txt"
        ;;
    subs)
        for f in unforged-list.txt subs-list.txt; do
            [ -f "$LAB/$f" ] || { echo "Missing $LAB/$f"; exit 1; }
        done
        docker build -q -t subflux:local . >/dev/null
        ask_key
        subflux collection-check /lab/unforged-list.txt /lab/subs-list.txt | tee "$LAB/subs-result.txt"
        echo "Saved to $LAB/subs-result.txt"
        ;;
    run|dry)
        docker build -q -t subflux:local . >/dev/null
        ask_key
        ask_opensubtitles
        [ "$1" = dry ] && DRY_RUN=1
        subflux run
        echo; echo "Folders now:"; ls -1 "$LAB/unforged" "$LAB/unforged/"'!!!'* 2>/dev/null | sed 's/^/  /'
        ;;
    scores)
        docker build -q -t subflux:local . >/dev/null
        subflux scores 2>/dev/null | tee "$LAB/scores-result.txt"
        echo "Saved to $LAB/scores-result.txt"
        ;;
    dash)
        docker build -q -t subflux:local . >/dev/null
        ask_key
        ask_opensubtitles
        docker rm -f subflux-lab >/dev/null 2>&1 || true
        # Review helper: the lab folder as Windows sees it, e.g. \\wsl$\Ubuntu\home\you\subflux-lab\unforged
        SMB_ROOT="\\\\wsl\$\\${WSL_DISTRO_NAME:-Ubuntu}$(printf '%s' "$LAB/unforged" | tr '/' '\\')"
        export SMB_ROOT
        docker run -d --name subflux-lab -p 8687:8687 -e TMDB_API_KEY -e DRY_RUN="${DRY_RUN:-0}" -e SMB_ROOT \
            -e OPENSUBTITLES_API_KEY -e OPENSUBTITLES_USER -e OPENSUBTITLES_PASS -e SUBS4FREE_DELAY_SEC \
            -e PUID="$(id -u)" -e PGID="$(id -g)" -e TZ="${TZ:-Europe/Athens}" \
            -v "$LAB/unforged:/unforged" -v "$LAB/config:/config" -v "$LAB/subs:/subs:ro" \
            -v "$LAB/subs-out:/subs-out" -v "$LAB/movies:/movies" \
            subflux:local >/dev/null
        echo "Dashboard: http://localhost:8687  (copies go to $LAB/movies)"
        printf "Review helper share: %s\n" "$SMB_ROOT"
        ;;
    reset)
        for d in "$LAB/unforged/"'!!!'*/; do
            [ -d "$d" ] || continue
            for m in "$d"*/; do
                [ -d "$m" ] && mv -n "$m" "$LAB/unforged/"
            done
        done
        rm -f "$LAB/config/subflux.db" "$LAB/config/subflux.db-wal" "$LAB/config/subflux.db-shm"
        echo "Movies are back in unforged/; run history cleared."
        ;;
    *)
        sed -n '2,14p' "$0"
        exit 1
        ;;
esac
