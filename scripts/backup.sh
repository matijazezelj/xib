#!/usr/bin/env bash
# Backup and restore of the shared Grafana: make backup, make restore BACKUP=backups/...
# Another Grafana than the one of this folder: GRAFANA_CONTAINER=name
set -euo pipefail

NAME=grafana
# Stopped in this order and started in the opposite one
CONTAINERS=("${GRAFANA_CONTAINER:-xib-grafana}")
# container:path of each volume to keep
DATA=("${GRAFANA_CONTAINER:-xib-grafana}:/var/lib/grafana")
# Settings that the data needs
FILES=(.env iab.yaml iab.lock secrets)
# Toolbox's record of what it created in this Grafana. It goes with the data: yours is kept under another name
STATE=.iab
SECRETS="It contains Grafana's accounts, Toolbox's access tokens from secrets/, and the passwords from .env."

IMAGE=alpine:3.22
cd "$(dirname "$0")/.."
umask 077
fail() { echo "$*" >&2; exit 1; }

if command -v sha256sum >/dev/null; then SUM=(sha256sum); else SUM=(shasum -a 256); fi
STOPPED=()
TMP=

finish() {
    local code=$? i
    if [ -n "$TMP" ]; then rm -rf "$TMP"; fi
    for ((i = ${#STOPPED[@]} - 1; i >= 0; i--)); do
        docker start "${STOPPED[i]}" >/dev/null || { echo "Could not start ${STOPPED[i]}" >&2; code=1; }
    done
    exit "$code"
}
trap finish EXIT
trap 'exit 130' INT TERM

exists() { docker container inspect -f '{{.Id}}' "$1" >/dev/null 2>&1; }

# The volume that a container has at a path. Empty if it's a folder of the host.
volume() {
    docker container inspect -f '{{range .Mounts}}{{if eq .Type "volume"}}{{.Destination}} {{.Name}}{{println}}{{end}}{{end}}' "$1" |
        while read -r at name; do if [ "$at" = "$2" ]; then echo "$name"; fi; done
}

stop_all() {
    local c
    for c in "${CONTAINERS[@]}"; do
        if [ "$(docker container inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = true ]; then
            docker stop "$c" >/dev/null
            STOPPED+=("$c")
        fi
    done
}

backup() {
    local entry c path v f files=() dir
    dir="${BACKUP_DIR:-backups}/$NAME-$(date +%Y%m%d-%H%M%S)"
    for entry in "${DATA[@]}"; do
        exists "${entry%%:*}" || fail "The container ${entry%%:*} doesn't exist. Nothing was backed up."
    done
    [ ! -e "$dir" ] || fail "$dir already exists"
    mkdir -p "$(dirname "$dir")"
    TMP="$dir.part"
    mkdir "$TMP"
    echo "Stopping $NAME for the copy, so that it is consistent"
    stop_all
    for entry in "${DATA[@]}"; do
        c=${entry%%:*} path=${entry#*:}
        v=$(volume "$c" "$path")
        if [ -z "$v" ]; then
            echo "Skipped: $path of $c is a folder of this machine, not a volume. Back it up yourself." >&2
            continue
        fi
        docker run --rm --network none -v "$v:/data:ro" "$IMAGE" tar --numeric-owner -czf - -C /data . >"$TMP/$c.tar.gz"
    done
    for f in "${FILES[@]}"; do if [ -e "$f" ]; then files+=("$f"); fi; done
    if [ -d "$STATE" ]; then files+=("$STATE"); fi
    if [ ${#files[@]} -gt 0 ]; then tar -czf "$TMP/settings.tar.gz" "${files[@]}"; fi
    (cd "$TMP" && "${SUM[@]}" ./*.tar.gz >SHA256SUMS)
    mv "$TMP" "$dir"
    TMP=
    echo "Saved $dir"
    echo "$SECRETS Only you can read this folder. Encrypt it before you copy it elsewhere."
}

restore() {
    local dir=${1%/} entry c path v f archive old
    [ -n "$dir" ] || fail "Usage: make restore BACKUP=${BACKUP_DIR:-backups}/$NAME-<time>"
    [ -f "$dir/SHA256SUMS" ] || fail "$dir isn't a complete backup"
    (cd "$dir" && "${SUM[@]}" -c SHA256SUMS >/dev/null 2>&1) || fail "$dir is damaged. Nothing was changed."
    for entry in "${DATA[@]}"; do
        [ -f "$dir/${entry%%:*}.tar.gz" ] || echo "Not in this backup: ${entry#*:} of ${entry%%:*}" >&2
    done

    # The data belongs to the settings it was made with, such as passwords. Yours are never overwritten.
    if [ -f "$dir/settings.tar.gz" ]; then
        TMP=$(mktemp -d)
        tar -xpzf "$dir/settings.tar.gz" -C "$TMP"
        for f in "${FILES[@]}"; do
            [ -e "$TMP/$f" ] || continue
            if [ -e "$f" ] && [ "${KEEP_SETTINGS:-}" != 1 ] && ! diff -r "$TMP/$f" "$f" >/dev/null; then
                fail "$f differs from the one in the backup. Nothing was changed. Move yours away to get the old one back, or keep yours with KEEP_SETTINGS=1. The data may not work with other passwords or keys."
            fi
        done
    fi
    if [ "${YES:-}" != 1 ]; then
        old=
        read -r -p "Replace the data of $NAME with $dir? [y/N] " old || true
        case "$old" in y | Y | yes) ;; *) fail "Cancelled. Nothing was changed." ;; esac
    fi
    if [ -n "$TMP" ]; then
        for f in "${FILES[@]}"; do
            if [ -e "$TMP/$f" ] && [ ! -e "$f" ]; then
                mkdir -p "$(dirname "$f")"
                cp -Rp "$TMP/$f" "$f"
                echo "Restored $f"
            fi
        done
    fi
    if [ -d "$TMP/$STATE" ]; then
        if [ -e "$STATE" ]; then mv "$STATE" "$STATE.before-$(date +%Y%m%d-%H%M%S)"; fi
        cp -Rp "$TMP/$STATE" "$STATE"
    fi
    local created=0
    for entry in "${DATA[@]}"; do exists "${entry%%:*}" || created=1; done
    if [ "$created" = 1 ]; then docker compose up --no-start; fi
    stop_all

    # Unpack everything next to the old data first. A full disk then changes nothing.
    for entry in "${DATA[@]}"; do
        c=${entry%%:*} path=${entry#*:} archive="$dir/${entry%%:*}.tar.gz"
        [ -f "$archive" ] || continue
        v=$(volume "$c" "$path")
        [ -n "$v" ] || fail "$path of $c is a folder of this machine, not a volume"
        docker run --rm -i --network none -v "$v:/data" "$IMAGE" sh -c \
            'rm -rf /data/.restore && mkdir /data/.restore && tar --numeric-owner -xzf - -C /data/.restore || { rm -rf /data/.restore; exit 1; }' <"$archive" ||
            fail "Could not unpack $archive. The old data is unchanged."
    done
    for entry in "${DATA[@]}"; do
        c=${entry%%:*} path=${entry#*:}
        [ -f "$dir/$c.tar.gz" ] || continue
        v=$(volume "$c" "$path")
        docker run --rm --network none -v "$v:/data" "$IMAGE" sh -ec '
            find /data -mindepth 1 -maxdepth 1 ! -name .restore -exec rm -rf -- {} +
            find /data/.restore -mindepth 1 -maxdepth 1 -exec mv -- {} /data/ \;
            chown "$(stat -c %u:%g /data/.restore)" /data
            chmod "$(stat -c %a /data/.restore)" /data
            rmdir /data/.restore' ||
            { STOPPED=(); fail "Restoring $c failed halfway. It stays stopped. Run the restore again."; }
    done
    if [ "$created" = 1 ]; then docker compose up -d; fi
    echo "Restored $dir"
}

case "${1:-}" in
backup) backup ;;
restore) restore "${2:-}" ;;
*) fail "Usage: $0 backup | restore FOLDER" ;;
esac
