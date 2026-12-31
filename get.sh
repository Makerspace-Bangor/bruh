#!/bin/bash
: << 'annex0'
My main use for this script /  repo is getting videos
./get.sh list.txt # Download and fix videos
or
./get.sh          # just  fix the video encoding

No dummy file, and no need to carry the original URL list between computers.

annex0

if [[ $# -eq 0 ]]; then
    set -- /dev/null
elif [[ $# -ne 1 || ! -f "$1" ]]; then
    echo "Usage: $0 [url-list]"
    exit 1
fi

shopt -s nullglob nocaseglob

total=$(awk 'NF {n++} END {print n+0}' "$1")
fixed=$(mktemp -d ./fixed.XXXXXX) || exit 1
pid=""

trap 'rm -rf -- "$fixed"' EXIT

cleanup_parts() {
    echo "Removing incomplete downloads..."

    find . -maxdepth 1 -type f \
        \( -name '*.part' \
        -o -name '*.part-Frag*' \
        -o -name '*.ytdl' \) \
        -delete
}

fix_videos() {
    local files=( *.mp4 *.mkv *.webm )
    local total=${#files[@]}
    local count=0
    local failed=0
    local f out

    echo "Remuxing and validating $total videos..."

    for f in "${files[@]}"; do
        out="$fixed/$f"
        ((count++))

        printf "\r\033[KProcessing: %d / %d | Failed: %d" \
            "$count" "$total" "$failed"

        if ffmpeg -nostdin -v error -xerror \
            -i "./$f" -map 0 -c copy "$out" &&
           ffmpeg -nostdin -v error -xerror \
            -i "$out" -f null - &&
           mv -- "$out" "./$f"; then
            :
        else
            ((failed++))
            printf "\nFAILED: %s (original preserved)\n" "$f"
            rm -f -- "$out"
        fi
    done

    printf "\r\033[KProcessed: %d / %d | Failed: %d\n" \
        "$count" "$total" "$failed"

    ((failed == 0))
}

cancel() {
    trap 'echo; echo "Aborted."; exit 130' INT TERM

    echo
    echo "Stopping downloads..."

    if [[ -n "$pid" ]]; then
        kill -TERM -- "-$pid" 2>/dev/null
        sleep 1
        kill -KILL -- "-$pid" 2>/dev/null
        wait "$pid" 2>/dev/null
        pid=""
    fi

    cleanup_parts
    fix_videos

    echo "Finished."
    exit 130
}

trap cancel INT TERM

# Stage 1: Download
echo "Downloading $total videos..."

touch "$fixed/completed"

setsid xargs -r -d '\n' -n 1 -P 8 bash -c '
    yt-dlp -q --no-progress -S res -- "$2"
    rc=$?
    echo "$rc" >> "$1"
    exit "$rc"
' _ "$fixed/completed" \
    < <(sed 's/\r$//; /^[[:space:]]*$/d' "$1") \
    >"$fixed/download.log" 2>&1 &

pid=$!

while kill -0 "$pid" 2>/dev/null; do
    count=$(wc -l < "$fixed/completed")
    failed=$(grep -c -v '^0$' "$fixed/completed")

    printf "\r\033[KCompleted: %d / %d | Failed: %d" \
        "$count" "$total" "$failed"

    sleep 2
done

wait "$pid"
download_status=$?
pid=""

count=$(wc -l < "$fixed/completed")
failed=$(grep -c -v '^0$' "$fixed/completed")

printf "\r\033[KCompleted: %d / %d | Failed: %d\n" \
    "$count" "$total" "$failed"

# Stage 2: Cleanup
trap 'echo; echo "Aborted."; exit 130' INT TERM

cleanup_parts

# Stage 3: Fix and validate
fix_videos
fix_status=$?

echo "Finished."

if (( download_status != 0 || fix_status != 0 )); then
    exit 1
fi
