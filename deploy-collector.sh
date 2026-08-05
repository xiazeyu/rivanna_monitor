#!/usr/bin/env bash
# Build the page, copy it and the collector to Rivanna, and check it there.
# Non-destructive: it never edits your scrontab: it prints the block to paste.
set -euo pipefail

HOST="${RIVANNA_HOST:-login.hpc.virginia.edu}"
DEST="${RIVANNA_DEST:-.rivanna_monitor}"
WEB_HOST="${SNAP_PUBLISH_HOST:-portal.cs.virginia.edu}"
WEB_USER="${SNAP_PUBLISH_USER:-yxn7cj}"
ROOT="$(cd "$(dirname "$0")" && pwd)"

# Your computing id is almost never your laptop username, so defaulting to
# $USER just produces a confusing auth failure. Prefer RIVANNA_USER, else let
# ssh resolve it from ~/.ssh/config, which is where it usually already lives.
TARGET="${RIVANNA_USER:+${RIVANNA_USER}@}$HOST"

echo "→ building the single-file page"
python3 "$ROOT/scripts/build.py"

echo "→ syncing → $TARGET:~/$DEST"
ssh "$TARGET" "mkdir -p ~/$DEST/collector ~/$DEST/web ~/$DEST/logs ~/$DEST/state"
rsync -av --exclude 'config.env' \
  "$ROOT/collector/slurmsnap.py" "$ROOT/collector/run.sh" \
  "$ROOT/collector/config.example.env" "$ROOT/collector/scrontab.template" \
  "$TARGET:~/$DEST/collector/"
# The page rides along so the cluster job can publish it; the collector uploads
# it only when its contents change, not on every run.
rsync -av "$ROOT/dist/rivanna.html" "$TARGET:~/$DEST/web/"

# There is deliberately no .htaccess step. `Header` is not permitted on the CS
# web server and 500s every file in the directory; see scripts/build.py.
#
# The receiver is what makes the publish key harmless: it is pinned as a forced
# command in authorized_keys, so the key can write exactly two filenames and run
# nothing else. Pushed over stdin rather than scp because the web host is a
# load-balanced pool: /tmp is per-machine, only $HOME is shared.
echo "→ installing the publish receiver on $WEB_HOST"
ssh "$WEB_USER@$WEB_HOST" \
  'mkdir -p ~/bin && cat > ~/bin/publish-receiver.sh && chmod 700 ~/bin/publish-receiver.sh' \
  < "$ROOT/collector/publish-receiver.sh"

cat <<MSG

→ one-time, if you have not done it already:

    ssh $WEB_USER@$WEB_HOST 'chmod 755 ~/public_html'

  and authorise the publish-only key (generate it on the cluster first with
  ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_rivanna_monitor):

    restrict,command="/u/$WEB_USER/bin/publish-receiver.sh" <contents of id_rivanna_monitor.pub>

  appended to ~/.ssh/authorized_keys on $WEB_HOST. Verify with:
    ./run.sh --selftest      # the 'publish target' line must say 'receiver ok'

MSG

if ! ssh "$TARGET" "test -f ~/$DEST/collector/config.env"; then
  cat <<MSG
⚠  config.env does not exist on the cluster yet. Create it there:

    ssh $TARGET
    cd ~/$DEST/collector
    cp config.example.env config.env && chmod 600 config.env
    \$EDITOR config.env        # SNAP_SALT at minimum

MSG
  exit 0
fi

echo "→ running selftest on the login node"
ssh "$TARGET" "cd ~/$DEST/collector && ./run.sh --selftest" || true

echo "→ one real publish from the login node"
ssh "$TARGET" "cd ~/$DEST/collector && ./run.sh" || true

cat <<MSG

Next: install the recurring job (this does NOT touch your scrontab for you).

    ssh $TARGET
    scrontab -l                 # keep whatever is already there
    scrontab -e                 # paste ~/$DEST/collector/scrontab.template

MSG
