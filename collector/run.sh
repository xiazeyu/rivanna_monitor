#!/bin/bash
# scrontab entry point: load config, collect, publish, retry a couple of times.
#
# Retries are worth having because both failure modes here are transient: a
# busy login node timing out an ssh handshake, and the web host briefly
# refusing one. Neither is worth losing a ten-minute slot over.
set -uo pipefail

cd "$(dirname "$(readlink -f "$0")")" || exit 1
mkdir -p ../state ../logs ../web

if [ -f config.env ]; then
  set -a; . ./config.env; set +a
else
  echo "[run.sh] missing collector/config.env (copy config.example.env)" >&2
  exit 78
fi

PY=$(command -v python3 || echo /usr/bin/python3)

# A failing selftest is a diagnosis, not a blip: retrying it three times just
# prints the same problem three times and takes 30 s longer to say so.
case " $* " in
  *" --selftest "*|*" --print "*) exec "$PY" slurmsnap.py "$@" ;;
esac

for attempt in 1 2 3; do
  if "$PY" slurmsnap.py "$@"; then
    exit 0
  fi
  echo "[run.sh] attempt $attempt failed, retrying in $((attempt * 10))s" >&2
  sleep $((attempt * 10))
done

echo "[run.sh] giving up after 3 attempts at $(date -Is)" >&2
exit 1
