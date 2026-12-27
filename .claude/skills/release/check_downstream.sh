#!/usr/bin/env bash
# Try this checkout's sesh with the programs that depend on it, before release.
#
#   check_downstream.sh [--from TAG]     (TAG defaults to the newest vX.Y.Z)
#
# - pi-pulse calls sesh's private functions and accepts one exact version
#   (BATCH_VERSION in sources/collect_sesh.py).
# - sesh-panel runs sesh commands. Its own tests replace sesh with a stand-in,
#   so its real lookup code is run here instead.
#
# Each is read from a sibling checkout and skipped, with a notice, if there is
# none. Nothing installed or checked out is changed: sesh goes in a temporary
# folder. That folder is kept only when there is something to look into, and
# then holds private session text, so delete it afterwards.
#
# Exit status: 0 nothing to do, 1 something broke, 3 needs a decision or edit.
set -uo pipefail

repo=$(cd "$(dirname "$0")/../../.." && pwd)
siblings=${SESH_DOWNSTREAM_DIR:-$(dirname "$(cd "$(git -C "$repo" rev-parse --git-common-dir)" && pwd)")/..}
pulse=$siblings/pi-pulse
panel=$siblings/sesh-panel
from=$(git -C "$repo" tag --sort=-v:refname | head -1)
[ "${1:-}" = --from ] && from=$2

# Without symlinks: pi-pulse recognizes a sesh virtualenv by its resolved path.
tmp=$(cd "$(mktemp -d)" && pwd -P)
status=0
broke() { echo "BROKEN: $*"; status=1; }
decide() { echo "TO DO: $*"; [ $status = 1 ] || status=3; }
finish() {
    if [ $status = 0 ]; then rm -rf "$tmp"
    else echo "Details, including private session text, are in $tmp. Delete it when done."; fi
    exit $status
}

install() { # SOURCE NAME: a separate copy of sesh, in its own virtualenv
    UV_TOOL_DIR=$tmp/$2/tools UV_TOOL_BIN_DIR=$tmp/$2/bin \
        uv tool install -q --reinstall "$1" 2>"$tmp/$2.install" || { cat "$tmp/$2.install"; return 1; }
    "$tmp/$2/tools/sesh/bin/python" -c 'import sesh; print(sesh.__version__)' >"$tmp/$2.version"
}
mkdir -p "$tmp/src" "$tmp/old" "$tmp/new"
git -C "$repo" archive "$from" | tar -x -C "$tmp/src" || { broke "cannot read $from"; finish; }
install "$tmp/src" old || { broke "$from does not install"; finish; }
install "$repo" new || { broke "this checkout does not install"; finish; }
old=$(cat "$tmp/old.version") new=$(cat "$tmp/new.version")
echo "Comparing sesh $old ($from) with $new (this checkout)"

# --- Start every check, then read the results in order ---

if [ -d "$pulse" ]; then
    for side in old new; do
        mkdir "$tmp/$side/pulse"
        git -C "$pulse" archive HEAD | tar -x -C "$tmp/$side/pulse"
        python3 - "$tmp/$side/pulse/sources/collect_sesh.py" "$(cat "$tmp/$side.version")" <<'PY' || { broke "pi-pulse has no BATCH_VERSION line"; finish; }
import re, sys
from pathlib import Path
path = Path(sys.argv[1])
text, count = re.subn(r"(?m)^BATCH_VERSION = .*", f'BATCH_VERSION = "{sys.argv[2]}"', path.read_text())
path.write_text(text)
sys.exit(count != 1)
PY
    done
    (cd "$tmp/new/pulse" && PATH=$tmp/new/bin:$PATH \
        uv run --no-project python -m unittest tests.test_collect_sesh) >"$tmp/pulse-tests" 2>&1 &
    tests=$!

    # The archive that pi-pulse itself reads. Only these lines of .env are used.
    eval "$(grep -E '^(export )?PI_PULSE_SESH_(ARCHIVE_ROOT|AGGREGATION_ROOT|HOSTS)=' "$pulse/.env" 2>/dev/null)"
    archive=()
    if [ -n "${PI_PULSE_SESH_AGGREGATION_ROOT:-}" ]; then archive=(--aggregation-root "$PI_PULSE_SESH_AGGREGATION_ROOT")
    elif [ -n "${PI_PULSE_SESH_ARCHIVE_ROOT:-}" ]; then archive=(--archive-root "$PI_PULSE_SESH_ARCHIVE_ROOT"); fi
    if [ ${#archive[@]} -gt 0 ]; then
        for host in $(echo "${PI_PULSE_SESH_HOSTS:-}" | tr , ' '); do archive+=(--host "$host"); done
        for side in old new; do
            (cd "$tmp/$side/pulse" && uv run --no-project sources/collect_sesh.py --since 7 --max-bytes 0 \
                --sesh "$tmp/$side/bin/sesh" "${archive[@]}") >"$tmp/$side.md" 2>"$tmp/$side.err" &
            [ $side = old ] && run_old=$! || run_new=$!
        done
    fi
fi

if [ -d "$panel" ]; then
    (cd "$panel" && PATH=$tmp/new/bin:$PATH XDG_CACHE_HOME=$tmp/cache \
        uv run --frozen python - "$tmp/new/bin/sesh" <<'PY'
import json, shutil, sys
from types import SimpleNamespace
from sesh_panel import history

assert shutil.which("sesh") == sys.argv[1], "not the sesh under test"
gate = SimpleNamespace(server=SimpleNamespace(ids=lambda: ["no-such-panel"]))

def ask(**request):
    return json.loads(history.Handler.look_up(gate, request))["result"]

rows = ask(action="sessions", limit=50, since="2000-01-01", until="2999-01-01")
assert rows, "no sessions listed"
found = False
for row in rows:
    assert ask(action="sessions", limit=1, provider=row["provider"], project=row["project_path"])
    messages = ask(action="messages", id=row["id"], limit=2, offset=0, tools=True, thinking=True)["messages"]
    ask(action="messages", id=row["id"], limit=1, summary=True)
    if messages:
        assert {"role", "content"} <= messages[0].keys(), "message fields changed"
        found = True
        break
assert found, "no messages read"
assert ask(action="search", query="the", limit=5), "search found nothing"
print("sessions, messages and search answered")
PY
    ) >"$tmp/panel" 2>&1 &
    lookups=$!
fi

# --- Results ---

if [ -d "$pulse" ]; then
    wait $tests
    if [ $? != 0 ]; then broke "pi-pulse's collector tests:"; tail -30 "$tmp/pulse-tests"
    elif grep -q skipped "$tmp/pulse-tests"; then broke "pi-pulse skipped its collector tests, so nothing was tested"
    else echo "ok: pi-pulse's collector tests"; fi

    if [ ${#archive[@]} -gt 0 ]; then
        ran=1
        wait $run_old || ran=0
        wait $run_new || ran=0
        grep -q "sesh $old batch" "$tmp/old.err" && grep -q "sesh $new batch" "$tmp/new.err" || ran=0
        if [ $ran = 0 ]; then
            broke "pi-pulse on its real archive:"; tail -n 5 "$tmp/old.err" "$tmp/new.err"
        else
            python3 - "$tmp/old.md" "$tmp/new.md" <<'PY'
import re, sys
from collections import Counter

def load(path):
    parts = re.split(r"(?m)^(?=### )", open(path, encoding="utf-8").read())[1:]
    sessions = {}
    for part in parts:
        header, _, body = part.partition("\n")
        header = header.replace(" | active in last 24h", "")
        sessions[header] = sessions.get(header, "") + body
    return sessions

def names(headers):
    found = (re.search(r"\b(claude|codex|cursor|copilot|pi|gemini|opencode|cline|agy)\b \|", h) for h in headers)
    return ", ".join(f"{n} {k}" for k, n in sorted(Counter(m[1] if m else "panel" for m in found).items())) or "none"

old, new = map(load, sys.argv[1:])
print(f"pi-pulse on its real archive: {len(old)} sessions before, {len(new)} after")
print("  only before:", names(old.keys() - new.keys()))
print("  only after: ", names(new.keys() - old.keys()))
print("  content differs:", names(h for h in old.keys() & new.keys() if old[h] != new[h]))
sys.exit(1 if not old else 0 if old == new else 3)
PY
            case $? in
                0) echo "ok: pi-pulse reads the same content" ;;
                3) decide "explain each difference from this release's changes (diff old.md new.md)" ;;
                *) broke "the comparison did not work" ;;
            esac
        fi
    else
        decide "pi-pulse has no archive configured here, so real sessions were not compared"
    fi
    pin=$(sed -n 's/^BATCH_VERSION = "\(.*\)"/\1/p' "$pulse/sources/collect_sesh.py")
    [ "$pin" = "$new" ] || decide "pi-pulse accepts sesh $pin; change BATCH_VERSION to $new"
else
    echo "skipped: no pi-pulse checkout in $siblings"
fi

if [ -d "$panel" ]; then
    wait $lookups
    if [ $? = 0 ]; then echo "ok: sesh-panel: $(tail -1 "$tmp/panel")"
    else broke "sesh-panel's lookups:"; tail -15 "$tmp/panel"; fi
else
    echo "skipped: no sesh-panel checkout in $siblings"
fi
finish
