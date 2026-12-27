#!/usr/bin/env bash
# Install the released sesh here and on every other machine that has a checkout.
#
#   update_machines.sh X.Y.Z [--dry-run]
#
# The machines are the Host entries in ~/.ssh/config. On each, the checkout at
# ~/Documents/github/sesh must be on a clean main. It is fast-forwarded and
# installed with `uv tool install --reinstall`. Any other state is reported and
# left alone. Exit status 1 if a machine with a checkout was not updated, or
# if a machine could not be reached.
set -uo pipefail
version=${1:?usage: update_machines.sh X.Y.Z [--dry-run]}
dry=${2:-}

remote=$(cat <<'R'
version=$1 dry=$2
cd ~/Documents/github/sesh 2>/dev/null || { echo "no checkout, skipped"; exit 0; }
[ "$(git branch --show-current)" = main ] || { echo "NOT UPDATED: checkout is not on main"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "NOT UPDATED: checkout has uncommitted changes"; exit 1; }
# A non-login shell often lacks uv's folder.
uv=$(command -v uv || ls ~/.local/bin/uv /opt/homebrew/bin/uv 2>/dev/null | head -1)
[ -n "$uv" ] || uv=$(zsh -ic 'whence -p uv' 2>/dev/null </dev/null | tail -1)
[ -x "$uv" ] || { echo "NOT UPDATED: uv not found"; exit 1; }
installed() { "$uv" tool list 2>/dev/null | sed -n 's/^sesh v//p'; }
before=$(installed)
[ "$dry" = --dry-run ] && { echo "would update ${before:-nothing} to $version"; exit 0; }
git pull -q --ff-only --tags origin main || { echo "NOT UPDATED: main does not fast-forward"; exit 1; }
"$uv" tool install -q --reinstall "$HOME/Documents/github/sesh" 2>&1 | grep -v 'not on your PATH'
[ "$(installed)" = "$version" ] || { echo "NOT UPDATED: installed version is $(installed)"; exit 1; }
~/.local/bin/sesh sessions --help >/dev/null || { echo "BROKEN: sesh does not start"; exit 1; }
echo "${before:-nothing} -> $version"
R
)

tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
out=$(bash -c "$remote" _ "$version" "$dry" 2>&1 </dev/null) || touch "$tmp/failed"
echo "this machine: $out"
# By address, because two Macs can report the same hostname.
addresses=$(ifconfig 2>/dev/null | awk '$1 == "inet" { print $2 }')
hosts=$(awk 'tolower($1) == "host" { for (i = 2; i <= NF; i++) if ($i !~ /[*?!]/ && $i !~ /github/) print $i }' ~/.ssh/config 2>/dev/null | sort -u)
for host in $hosts; do
    (
        address=$(ssh -G "$host" 2>/dev/null | awk '$1 == "hostname" { print $2 }')
        grep -qxF -- "$address" <<<"$addresses" && { echo "$host: this machine"; exit; }
        out=$(ssh -T -o BatchMode=yes -o ConnectTimeout=15 "$host" bash -s -- "$version" "'$dry'" <<<"$remote" 2>&1)
        code=$?
        [ $code = 255 ] && out="NOT UPDATED: cannot connect"
        [ $code = 0 ] || touch "$tmp/failed"
        echo "$host: $out"
    ) &
done
wait
[ ! -e "$tmp/failed" ]
