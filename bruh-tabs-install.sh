#!/bin/bash
set -eu -o pipefail
umask 077
base="$HOME/.local/share/bruh-tabs-brotab"
export PATH="$base/venv/bin:$HOME/.local/bin:$PATH"
notify(){ notify-send 'Firefox tabs' "$1" 2>/dev/null || :; }
case ${1:-} in
--install)
    if (( EUID == 0 )); then echo "Run as your desktop user without sudo." >&2; exit 1; fi
    mkdir -p "$HOME/bin" "$base"
    if ! /usr/bin/python3 -m venv "$base/venv"; then
        sudo apt-get install -y python3-venv
        /usr/bin/python3 -m venv "$base/venv"
    fi
    "$base/venv/bin/python" -m pip install brotab
    "$base/venv/bin/bt" install
    target="$HOME/bin/bruh-tabs"
    if ! [[ "$0" -ef "$target" ]]; then
        if [[ -e "$target" ]]; then cp -p "$target" "$(mktemp "$base/previous.XXXXXXXX")"; fi
        install -m700 "$0" "$target"
    fi
    url=https://addons.mozilla.org/en-US/firefox/addon/brotab/
    echo "Installed $target. Click Add to Firefox and allow private windows at $url"
    echo "Check a known private URL appears with $target before closing your windows."
    firefox "$url" || echo "Open $url in Firefox."
    exit ;;
--save|--urls|"") ;;
*) echo 'Usage: bruh-tabs [--install | --save | --urls]' >&2; exit 2 ;;
esac
get_urls(){
    "$base/venv/bin/bt" list | awk -F '\t' '
        NF>=3 && length($NF) {print $NF; n++; next}
        NF>1 {bad=1}
        END {if (!n || bad) exit 1}'
}
if [[ ${1:-} != --save ]]; then
    get_urls || { echo "Cannot get complete tab list. Check Firefox and BroTab." >&2; exit 1; }
    exit 0
fi
trap 'notify "Save failed. Check Firefox and BroTab."' ERR
mkdir -p "$HOME/Tabs"
tmp=$(mktemp "$HOME/Tabs/.tabs.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
get_urls > "$tmp"
out="$HOME/Tabs/$(date +%F_%H-%M-%S)_${tmp##*.}.txt"
ln "$tmp" "$out"
echo "$out"
notify "Saved $(wc -l < "$out") tabs in $out"
