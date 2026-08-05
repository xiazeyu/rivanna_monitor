#!/bin/bash
# Forced command for the rivanna_monitor publishing key.
#
# Installed on the WEB HOST (not the cluster) at ~/bin/publish-receiver.sh, and
# named in ~/.ssh/authorized_keys as:
#
#   restrict,command="/u/yxn7cj/bin/publish-receiver.sh" ssh-ed25519 AAAA... rivanna-monitor
#
# Without this, the publishing key is an ordinary login key: anything running on
# any cluster compute node could read, rewrite or delete the whole web space,
# including unrelated pages that happen to live in the same public_html. With
# it, the key can write exactly the two files below and do nothing else. The
# `restrict` prefix removes pty, agent, port and X11 forwarding on top.
#
# The client sends the target filename as the ssh command and the file body on
# stdin, so SSH_ORIGINAL_COMMAND is the only untrusted input here. It is matched
# against a fixed list rather than sanitised: a pattern like [A-Za-z0-9._-]+
# would block path traversal but still permit overwriting any other page in the
# directory, which is most of what this is meant to prevent.
set -euo pipefail

ALLOWED=("rivanna.html" "rivanna.json")
DEST="$HOME/public_html"
MAX_BYTES=$((20 * 1024 * 1024))

req="${SSH_ORIGINAL_COMMAND:-}"

if [ "$req" = "__check__" ]; then
  # Reachability probe for `slurmsnap --selftest`. Reports without writing.
  printf 'receiver ok | dest=%s | allowed=%s\n' "$DEST" "${ALLOWED[*]}"
  ls -ld "$DEST" 2>/dev/null || echo "note: $DEST does not exist yet"
  exit 0
fi

name=""
for a in "${ALLOWED[@]}"; do
  [ "$req" = "$a" ] && name="$a" && break
done
if [ -z "$name" ]; then
  printf 'refused: this key may only publish: %s (got %q)\n' "${ALLOWED[*]}" "$req" >&2
  exit 2
fi

mkdir -p "$DEST"
chmod 755 "$DEST"

# Dot-prefixed so a half-written file is never picked up by a directory listing,
# and in $DEST so the final mv is a same-filesystem rename, which is atomic. A
# reader therefore sees either the old file or the new one, never a torn one.
tmp="$DEST/.$name.tmp.$$"
cleanup() { rm -f "$tmp"; }
trap cleanup EXIT

# One byte over the cap is enough to detect truncation without buffering more.
head -c $((MAX_BYTES + 1)) > "$tmp"
size=$(wc -c < "$tmp")

if [ "$size" -gt "$MAX_BYTES" ]; then
  echo "refused: payload exceeds ${MAX_BYTES} bytes" >&2
  exit 3
fi
# An empty body means the collector failed midway. Publishing it would replace a
# working dashboard with a blank one, so the old file is left alone instead.
if [ "$size" -eq 0 ]; then
  echo "refused: empty payload, keeping the existing $name" >&2
  exit 4
fi

# public_html carries a default POSIX ACL that strips group and other bits, so
# anything created here lands at 600 and serves a bare 403. chmod every time,
# before the rename, never as a one-off at setup.
chmod 644 "$tmp"
mv -f "$tmp" "$DEST/$name"
trap - EXIT

printf 'published %s (%s bytes)\n' "$name" "$size"
