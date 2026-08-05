#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
slurmsnap -- collect a Slurm GPU snapshot and publish it to a web space.

Runs on Rivanna (login node or, via scrontab, a compute node). Standard library
only, Python 3.6+ compatible (RHEL8 /usr/bin/python3).

  python3 slurmsnap.py                 # collect + publish (uses env config)
  python3 slurmsnap.py --print         # collect + dump JSON to stdout, no publish
  python3 slurmsnap.py --demo          # synthetic snapshot (no Slurm needed)
  python3 slurmsnap.py --selftest      # check slurm cmds + publish reachability

── what this publishes ─────────────────────────────────────────────────────
The output is a *public* page, so the snapshot is deliberately narrow. It
carries aggregate GPU availability over partitions UVA already documents on
rc.virginia.edu, and nothing that identifies a person or a machine:

  * node names are replaced by a keyed digest (SNAP_SALT) before they leave
    this process. Hostnames are short and structured, so a plain hash of one is
    brute-forced in seconds: the secret is what makes the alias one-way.
  * no usernames, real names, account names, job ids or reservation names.
    A reservation collapses to a boolean on the node it covers.
  * no SU balances and no storage quota.
  * only partitions on SNAP_PUBLIC_PARTITIONS survive. A node in none of them
    is dropped entirely rather than published under a lab-specific queue name.

See README.md for how that lines up with UVA IRM-003.

Config comes from the environment (see config.example.env).
"""

from __future__ import print_function

import argparse
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import time

SCHEMA_VERSION = 5
TIMEOUT = 60

# Partitions whose names may appear in the public snapshot. UVA documents these
# on rc.virginia.edu, so naming them publishes nothing new; a queue that belongs
# to one lab is a different matter, and anything not on this list is dropped
# rather than guessed about. Override with SNAP_PUBLIC_PARTITIONS.
DEFAULT_PUBLIC_PARTITIONS = (
    "standard", "parallel", "gpu", "gpu-mig", "interactive", "bii", "bii-gpu",
)

# The headroom a GPU needs before it counts as "free". Every published count
# means these two numbers, and the page states what they are; it also carries
# them in `headroom` so the browser can re-derive availability for a job that
# needs more, from the per-node CPU and RAM in the same snapshot.
DEFAULT_CPU_PER_GPU = 1
DEFAULT_MEM_GB_PER_GPU = 8

# 24 h of history for the sparklines, kept on disk between runs. At */10 that is
# 144 points; the cap is only a runaway guard.
HISTORY_WINDOW_S = 24 * 3600
MAX_HISTORY_POINTS = 400

# Pending reasons that are not waiting on hardware. A GPU coming free starts
# none of these, so counting them as queue pressure makes the queue read
# hundreds of jobs deeper than it is: a throttled array or a user already at
# their GRES cap sits in PENDING no matter how much of the fleet is idle.
#
# Matched by prefix, because Slurm names the specific limit it hit
# (AssocGrpGRESRunMinutes, QOSMaxGRESPerUser, ...) and the full set of strings
# is open-ended and site-specific. Anything unrecognised counts as waiting,
# which keeps this erring towards over-reporting contention.
HELD_REASON_PREFIXES = (
    "assoc",             # association CPU / GRES / job-count limits
    "qos",               # QoS limits, incl. QOSMaxGRESPerUser
    "dependency",
    "jobheld",           # JobHeldUser, JobHeldAdmin
    "jobarraytasklimit",
    "begintime",
    "partition",         # PartitionDown, PartitionTimeLimit, PartitionNodeLimit
    "account",
    "invalid",           # InvalidAccount, InvalidQOS
    "reservation",
    "reqnodenotavail",   # typically a maintenance reservation in the way
    "maxgres",
    "maxcpuper",
    "maxjobsper",
    "licenses",
    "systemfailure",
    "badconstraints",    # no node satisfies it; a freed GPU changes nothing
)

# Substrings rather than prefixes, for reasons Slurm phrases as a sentence.
# `requeued held` covers a whole family ("launch failed requeued held", "user
# env retrieval failed requeued held", ...) that a prefix list keeps missing:
# both were found on Rivanna after the prefix version looked complete.
HELD_REASON_SUBSTRINGS = ("requeued held",)

# Reasons that mean exactly "waiting for hardware or its turn", listed so the
# common cases never fall through the scan by accident.
WAITING_REASONS = ("", "none", "priority", "resources")


def reason_is_held(reason):
    """True when a pending job would not start even if a GPU freed right now."""
    r = (reason or "").strip().lower()
    if r in WAITING_REASONS:
        return False
    return (any(r.startswith(p) for p in HELD_REASON_PREFIXES)
            or any(sub in r for sub in HELD_REASON_SUBSTRINGS))


# Node states that can actually accept a job.
LIVE_STATES = ("IDLE", "MIXED", "ALLOCATED", "COMPLETING")
DEAD_FLAGS = ("DRAIN", "DRAINING", "DRAINED", "FAIL", "MAINT", "NOT_RESPONDING",
              "REBOOT_REQUESTED", "INVALID_REG", "POWERED_DOWN", "POWERING_DOWN",
              "PLANNED")


# --------------------------------------------------------------------------
# shell helpers
# --------------------------------------------------------------------------

def run(cmd, timeout=TIMEOUT, stdin=None):
    """Run a command, return (rc, stdout, stderr). Never raises."""
    p = None
    try:
        p = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE if stdin is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        out, err = p.communicate(input=stdin, timeout=timeout)
        return p.returncode, out or "", err or ""
    except subprocess.TimeoutExpired:
        if p:
            p.kill()
            p.communicate()
        return 124, "", "timeout after %ss" % timeout
    except OSError as exc:
        return 127, "", str(exc)


def sh(cmd, timeout=TIMEOUT):
    """Run a command, return stdout ('' on any failure)."""
    rc, out, err = run(cmd, timeout)
    if rc != 0:
        warn("command failed (rc=%s): %s :: %s" % (rc, " ".join(cmd), err.strip()[:200]))
        return ""
    return out


def warn(msg):
    sys.stderr.write("[slurmsnap] %s\n" % msg)


# --------------------------------------------------------------------------
# parsing helpers
# --------------------------------------------------------------------------

# scontrol --oneliner emits `Key=Value Key=Value`, and values may contain
# spaces (Reason=, OS=, ...). Split on the *next* key rather than on spaces.
_KV = re.compile(r"([A-Za-z][A-Za-z0-9_/\.\[\]:-]*)=(.*?)(?=\s+[A-Za-z][A-Za-z0-9_/\.\[\]:-]*=|$)")


def parse_kv_line(line):
    return dict((m.group(1), m.group(2).strip()) for m in _KV.finditer(line.strip()))


def parse_kv_records(text):
    return [parse_kv_line(ln) for ln in text.splitlines() if ln.strip()]


def expand_hostlist(spec):
    """`node-a[36-38,40]-1,node-x1` -> ['node-a36-1', ..., 'node-x1']."""
    if not spec or spec in ("(null)", "None", "N/A"):
        return []
    parts, depth, cur = [], 0, ""
    for ch in spec:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        parts.append(cur)

    out = []
    for part in parts:
        m = re.search(r"\[([^\]]+)\]", part)
        if not m:
            out.append(part)
            continue
        prefix, suffix = part[: m.start()], part[m.end():]
        for rng in m.group(1).split(","):
            if "-" in rng:
                lo, hi = rng.split("-", 1)
                width = len(lo)
                try:
                    for n in range(int(lo), int(hi) + 1):
                        out.extend(expand_hostlist(prefix + str(n).zfill(width) + suffix))
                except ValueError:
                    out.append(part)
            else:
                out.extend(expand_hostlist(prefix + rng + suffix))
    return out


def parse_slurm_time(value):
    """`2026-07-26T14:33:00` -> epoch seconds. Unknown/N/A -> None.

    Slurm prints wall-clock in the cluster's local timezone, and the collector
    runs on the cluster, so mktime (local -> epoch, DST-aware) is correct.
    """
    if not value or value in ("Unknown", "N/A", "None", "NONE", "(null)"):
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return int(time.mktime(time.strptime(value, fmt)))
        except ValueError:
            continue
    return None


def parse_duration(value):
    """`2-03:14:22`, `03:14:22`, `14:22`, `UNLIMITED` -> seconds or None."""
    if not value or value in ("UNLIMITED", "INVALID", "N/A", "NOT_SET"):
        return None
    days = 0
    v = value.strip()
    if "-" in v:
        d, v = v.split("-", 1)
        try:
            days = int(d)
        except ValueError:
            return None
    bits = v.split(":")
    try:
        bits = [int(b) for b in bits]
    except ValueError:
        return None
    if len(bits) == 3:
        h, m, s = bits
    elif len(bits) == 2:
        h, m, s = 0, bits[0], bits[1]
    elif len(bits) == 1:
        h, m, s = 0, bits[0], 0
    else:
        return None
    return days * 86400 + h * 3600 + m * 60 + s


def parse_mem_mb(value):
    """`64G`, `4000M`, `2T`, `500` (MB) -> int MB."""
    if not value or value in ("N/A", "0"):
        return 0
    m = re.match(r"^([\d\.]+)\s*([KMGTP]?)", str(value).strip().upper())
    if not m:
        return 0
    try:
        num = float(m.group(1))
    except ValueError:
        return 0
    unit = m.group(2) or "M"
    mult = {"K": 1.0 / 1024, "M": 1.0, "G": 1024.0, "T": 1024.0 * 1024, "P": 1024.0 ** 3}
    return int(num * mult.get(unit, 1.0))


# gres strings, in all the shapes Slurm emits them:
#   scontrol Gres=      `gpu:a100:8(S:0-1)`, `gpu:1g.10gb:56`, `gpu:8`
#   scontrol GresUsed=  `gpu:a6000:3(IDX:0-2)`
#   squeue %b           `gres/gpu:a100:4`, `gres/gpu:1`   <- note the prefix
_GRES = re.compile(r"(?:^|,)\s*(?:gres[/:])?gpu:(?:([A-Za-z0-9_][A-Za-z0-9_.\-]*):)?(\d+)(?:\([^)]*\))?")


def parse_gpu_gres(spec):
    """-> dict {type: count}. Untyped GPUs land under 'gpu'."""
    out = {}
    if not spec or spec in ("(null)", "N/A", "None"):
        return out
    for m in _GRES.finditer(spec):
        gtype = (m.group(1) or "gpu").lower()
        try:
            n = int(m.group(2))
        except ValueError:
            continue
        out[gtype] = out.get(gtype, 0) + n
    return out


MIG_RE = re.compile(r"^\d+g\.\d+gb$")


def is_mig(gtype):
    return bool(MIG_RE.match(gtype or ""))


# --------------------------------------------------------------------------
# node-name aliasing
# --------------------------------------------------------------------------

def node_alias(name, salt):
    """A stable, one-way alias for a hostname.

    Keyed with a secret, not plain SHA-256: `udc-an28-1` is a handful of bits of
    real entropy, so an unkeyed digest of it is reversed by enumerating the
    naming scheme. The alias is stable across pushes so the table does not
    reshuffle on every refresh, which is exactly why the key must not change.
    """
    digest = hmac.new(salt.encode("utf-8"), ("node:" + name).encode("utf-8"),
                      hashlib.sha256).hexdigest()
    return "n-" + digest[:6]


# --------------------------------------------------------------------------
# collection
# --------------------------------------------------------------------------

# Slurm bills `billing` TRES-hours; the site divides by 10 to get SUs. Checked
# against every GPU partition's TRESBillingWeights and the published rate card;
# override with SNAP_SU_FACTOR if your site scales them differently.
SU_PER_BILLING = float(os.environ.get("SNAP_SU_FACTOR", "0.1"))

# A100 nodes all advertise gres type `a100`; only ActiveFeatures says which
# memory config it is, and that changes both the price and whether your job fits.
VARIANT_FEATURES = ("a100_80gb", "a100_40gb", "v100_32gb", "v100_16gb")


def parse_billing_weights(spec):
    """`CPU=4.03,Mem=0.434G,GRES/gpu=508.89` -> SU rates per hour."""
    out = {"cpu": None, "mem_gb": None, "gpu": None}
    if not spec or spec in ("(null)", "N/A"):
        return out
    for field in spec.split(","):
        if "=" not in field:
            continue
        k, v = field.split("=", 1)
        try:
            num = float(re.sub(r"[^0-9.eE+-]", "", v) or 0)
        except ValueError:
            continue
        k = k.strip().lower()
        if k == "cpu":
            out["cpu"] = num * SU_PER_BILLING
        elif k == "mem":
            out["mem_gb"] = num * SU_PER_BILLING
        elif k in ("gres/gpu", "gres/gpu:gpu"):
            out["gpu"] = num * SU_PER_BILLING
    return out


def collect_gres_used():
    """Allocated GPU counts per node, read from sinfo.

    `scontrol show nodes` does not emit GresUsed= on every Slurm build (on 25.05
    it was absent from every GPU node), and without it every GPU looks idle.
    sinfo's gresused field still reports `gpu:a100:7(IDX:0-6)`, so that is the
    source of truth for utilisation. Wide fields because the values are long and
    sinfo truncates to the requested width; -a to include hidden partitions.
    """
    text = sh(["sinfo", "-a", "-h", "-N", "-O", "nodehost:60,gresused:200"])
    out = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        name, used = line[:60].strip(), line[60:].strip()
        if not name:
            continue
        gres = parse_gpu_gres(used)
        if gres:
            # -N repeats a node once per partition; the values are identical.
            out[name] = gres
    return out


def collect_nodes(used_map=None):
    # -a matters twice: it exposes hidden partitions (a `gpu` job is commonly
    # routed into a per-card partition) and any otherwise-hidden nodes.
    used_map = used_map or {}
    text = sh(["scontrol", "-a", "show", "nodes", "--oneliner"])
    nodes = {}
    for rec in parse_kv_records(text):
        name = rec.get("NodeName")
        if not name:
            continue
        state_raw = rec.get("State", "UNKNOWN")
        base = state_raw.split("+")[0].split("*")[0]
        flags = [f for f in state_raw.replace("*", "").split("+")[1:]]
        gres_total = parse_gpu_gres(rec.get("Gres", ""))
        # GresUsed= if this Slurm emits it, else the sinfo-derived map.
        gres_used = parse_gpu_gres(rec.get("GresUsed", "")) or used_map.get(name, {})
        cpu_tot = int(rec.get("CPUTot", 0) or 0)
        cpu_alloc = int(rec.get("CPUAlloc", 0) or 0)
        mem_tot = int(rec.get("RealMemory", 0) or 0)
        mem_alloc = int(rec.get("AllocMem", 0) or 0)

        features = [f for f in (rec.get("ActiveFeatures") or "").split(",") if f]
        variant = next((f for f in VARIANT_FEATURES if f in features), None)

        gpus = []
        for gtype, total in sorted(gres_total.items()):
            used = gres_used.get(gtype, 0)
            gpus.append({
                "type": gtype,
                # what to look the card up as, when the gres name is ambiguous
                "variant": variant if (variant and variant.startswith(gtype)) else None,
                "total": total,
                "used": min(used, total),
                "free": max(0, total - used),
                "mig": is_mig(gtype),
                "su": None,   # filled in once partition billing weights are known
            })

        nodes[name] = {
            "name": name,
            "state": base,
            "flags": flags,
            "partitions": [p for p in (rec.get("Partitions") or "").split(",") if p],
            "cpu_total": cpu_tot,
            "cpu_free": max(0, cpu_tot - cpu_alloc),
            "mem_total_mb": mem_tot,
            "mem_free_mb": max(0, mem_tot - mem_alloc),
            "gpus": gpus,
            "releases": [],   # filled from running jobs: [epoch, gpus_freed]
        }
    return nodes


def collect_partitions():
    text = sh(["scontrol", "-a", "show", "partitions", "--oneliner"])
    parts = []
    for rec in parse_kv_records(text):
        name = rec.get("PartitionName")
        if not name:
            continue
        allow_acct = rec.get("AllowAccounts")
        allow_grp = rec.get("AllowGroups")
        narrowed = lambda v: bool(v and v != "ALL")  # noqa: E731
        parts.append({
            "name": name,
            "state": rec.get("State"),
            "max_time": rec.get("MaxTime"),
            "max_time_s": parse_duration(rec.get("MaxTime", "")),
            "total_nodes": int(rec.get("TotalNodes", 0) or 0),
            # Kept for the selftest's cost report only, stripped before publish:
            # a site can zero-rate a partition through its QoS rather than
            # through TRESBillingWeights.
            "qos": rec.get("QoS"),
            # A boolean, never the roster: AllowAccounts and AllowGroups name
            # real allocations and Unix groups, which is to say real labs.
            "restricted": narrowed(allow_acct) or narrowed(allow_grp),
            "su_rates": parse_billing_weights(rec.get("TRESBillingWeights", "")),
        })
    return parts


def apply_su_rates(nodes, partitions):
    """Price every GPU from its partition's live billing weights.

    A node sits in both a visible partition (`gpu`, usually unpriced) and a
    hidden per-card one (priced), so prefer whichever actually carries a GPU
    weight. Partitions that bill zero are recorded as 0.0, not None, so the UI
    can say "free" instead of "unknown".
    """
    rate_by_part = {}
    for p in partitions:
        gpu_rate = p["su_rates"].get("gpu")
        if gpu_rate is not None:
            rate_by_part[p["name"]] = gpu_rate

    for node in nodes.values():
        candidates = [rate_by_part[p] for p in node["partitions"] if p in rate_by_part]
        for g in node["gpus"]:
            if candidates:
                g["su"] = max(candidates)


def collect_qos_usage():
    """QoS name -> UsageFactor. Selftest only, never published.

    A site that wants a partition to cost nothing can do it here (UsageFactor=0)
    instead of with TRESBillingWeights, so a cost check that reads only the
    weights can be confidently wrong in both directions.
    """
    out = sh(["sacctmgr", "-nP", "show", "qos", "format=Name,UsageFactor"], timeout=30)
    factors = {}
    for line in out.splitlines():
        bits = line.split("|")
        if len(bits) < 2 or not bits[0].strip():
            continue
        try:
            factors[bits[0].strip()] = float(bits[1])
        except ValueError:
            continue
    return factors


def collect_reserved_nodes(now):
    """Nodes an active reservation covers.

    Only the node set matters here. Reservation names are lab shorthand
    (`bi_fox_dgx`), and the accounts and users on one are exactly the kind of
    thing this page must not carry, so the whole record collapses to
    "something has this node held".
    """
    text = sh(["scontrol", "-a", "show", "reservations", "--oneliner"])
    held = set()
    for rec in parse_kv_records(text):
        if not rec.get("ReservationName"):
            continue
        start = parse_slurm_time(rec.get("StartTime", ""))
        end = parse_slurm_time(rec.get("EndTime", ""))
        state = (rec.get("State") or "").upper()
        active = state == "ACTIVE" or bool(start and start <= now and (not end or end > now))
        if active:
            held.update(expand_hostlist(rec.get("Nodes", "")))
    return held


RUNNING_FMT = "%i|%P|%N|%e|%D|%b"
PENDING_FMT = "%i|%P|%r|%S|%b|%D"


def _split(line, n):
    bits = line.split("|")
    if len(bits) < n:
        bits += [""] * (n - len(bits))
    return [b.strip() for b in bits]


def collect_running():
    """Running GPU jobs, reduced to what a release timeline needs.

    Deliberately no user, account or qos column: this feeds "when does a GPU
    come free", and nothing else here needs to know whose job it is.
    """
    text = sh(["squeue", "-a", "-h", "-t", "RUNNING", "--format=" + RUNNING_FMT])
    jobs = []
    for line in text.splitlines():
        if not line.strip():
            continue
        jid, part, nodelist, endt, nnodes, gres = _split(line, 6)
        per_node = parse_gpu_gres(gres)
        try:
            nn = int(nnodes or 1)
        except ValueError:
            nn = 1
        jobs.append({
            "id": jid,
            "partition": part,
            "nodes": expand_hostlist(nodelist),
            "end": parse_slurm_time(endt),
            "gpus_per_node": per_node,
            "gpus": sum(per_node.values()) * nn,
        })
    _enrich_with_tres(jobs)
    return jobs


def _enrich_with_tres(jobs):
    """squeue -O tres-alloc gives `...,gres/gpu=4,gres/gpu:a100=4` per job."""
    text = sh(["squeue", "-a", "-h", "-t", "RUNNING", "-O", "JobID:24,tres-alloc:300"])
    if not text:
        return
    by_id = dict((j["id"], j) for j in jobs)
    for line in text.splitlines():
        if not line.strip():
            continue
        jid, tres = line[:24].strip(), line[24:].strip()
        job = by_id.get(jid)
        if not job or not tres:
            continue
        typed, untyped = {}, 0
        for field in tres.split(","):
            m = re.match(r"^gres/gpu:([A-Za-z0-9_.\-]+)=(\d+)$", field.strip())
            if m:
                typed[m.group(1).lower()] = int(m.group(2))
                continue
            m = re.match(r"^gres/gpu=(\d+)$", field.strip())
            if m:
                untyped = int(m.group(1))
        if typed:
            job["gpus"] = sum(typed.values())
        elif untyped:
            job["gpus"] = untyped


def collect_pending():
    """Pending GPU jobs, reduced to queue pressure per (partition, gpu type)."""
    text = sh(["squeue", "-a", "-h", "-t", "PENDING", "--format=" + PENDING_FMT])
    jobs = []
    for line in text.splitlines():
        if not line.strip():
            continue
        jid, part, reason, startt, gres, nnodes = _split(line, 6)
        per_node = parse_gpu_gres(gres)
        try:
            nn = int(nnodes or 1)
        except ValueError:
            nn = 1
        gpus_by_type = dict((k, v * nn) for k, v in per_node.items())
        jobs.append({
            "partitions": [x for x in part.split(",") if x],
            "reason": reason,
            "held": reason_is_held(reason),
            "est_start": parse_slurm_time(startt),
            "gpus_by_type": gpus_by_type,
            "gpus": sum(gpus_by_type.values()),
        })
    return jobs


# --------------------------------------------------------------------------
# assembly + precomputation
# --------------------------------------------------------------------------

def public_partitions(names, allowed):
    """Filter a node's partition list down to publishable names, in order.

    Hidden per-card routing partitions (`gpu-a100`) are dropped along with
    lab-private queues: you never submit to the former, and the latter are not
    ours to name. Every node keeping at least one name is still counted under
    its visible parent, so no GPU disappears from the totals.
    """
    return [p for p in names if p in allowed]


def build_partition_parents(nodes, allowed):
    """Hidden partition -> the public partitions sharing its nodes.

    Needed because a *pending* job reports the partition it was routed into,
    not the one you typed: on Rivanna the queue is full of `gpu-a100-40` and
    `dedicated`, never `gpu`. Filtering those against the public allowlist the
    way node rows are filtered drops every queued job on the floor, and the page
    then says "nothing queued for it" while several hundred jobs wait.

    The mapping is derived from node membership rather than from a name pattern,
    so it needs no list of routing-partition names and stays correct when a site
    invents another one. A partition whose nodes are in no public partition maps
    to nothing and its demand is dropped, which is the right answer: that is
    hardware you cannot submit to.
    """
    parents = {}
    for node in nodes.values():
        pub = [p for p in node["partitions"] if p in allowed]
        if not pub:
            continue
        for p in node["partitions"]:
            if p not in allowed:
                parents.setdefault(p, set()).update(pub)
    return dict((k, sorted(v)) for k, v in parents.items())


def resolve_public(names, allowed, parents):
    """Public partition names for a job, expanding routing partitions to parents."""
    out = []
    for p in names:
        for name in ([p] if p in allowed else parents.get(p, ())):
            if name not in out:
                out.append(name)
    return out


def assemble(cfg, now, nodes, partitions, reserved, running, pending, history):
    allowed = cfg["public_partitions"]
    salt = cfg["salt"]
    cpu_per = max(0, cfg["cpu_per_gpu"])
    mem_per = max(0, cfg["mem_gb_per_gpu"]) * 1024

    # --- running jobs -> per-node release timeline
    for job in running:
        if not (job["end"] and job["gpus"] > 0 and job["nodes"]):
            continue
        per_node = sum(job["gpus_per_node"].values()) or max(
            1, job["gpus"] // max(1, len(job["nodes"])))
        for n in job["nodes"]:
            node = nodes.get(n)
            if node:
                node["releases"].append([job["end"], per_node])

    # --- node rows, with availability already resolved -------------------
    # `grantable` is the number the page shows: a GPU counts as free only if its
    # node can also hand over CPU and RAM alongside it. Resolving it here is what
    # lets the page render the default scope without summing anything; `regrant()`
    # in app.js mirrors this block for a headroom the visitor picked instead.
    node_rows = []
    for name in sorted(nodes):
        node = nodes[name]
        parts = public_partitions(node["partitions"], allowed)
        if not parts:
            continue
        if not any(g["total"] for g in node["gpus"]):
            continue

        node["releases"].sort(key=lambda x: x[0])
        merged = []
        for ts, n in node["releases"]:
            if merged and merged[-1][0] == ts:
                merged[-1][1] += n
            else:
                merged.append([ts, n])
        releases = merged[:12]

        healthy = (node["state"] in LIVE_STATES
                   and not any(f in DEAD_FLAGS for f in node["flags"]))
        held = name in reserved
        schedulable = healthy and not held

        by_cpu = (node["cpu_free"] // cpu_per) if cpu_per else 1 << 30
        by_mem = (node["mem_free_mb"] // mem_per) if mem_per else 1 << 30
        cap = min(by_cpu, by_mem)

        gpus = []
        for g in node["gpus"]:
            grantable = max(0, min(g["free"], cap)) if schedulable else 0
            blocked = None
            if not healthy:
                blocked = "offline"
            elif held:
                blocked = "reserved"
            elif g["free"] > 0 and grantable < g["free"]:
                blocked = "cpu" if by_cpu <= by_mem else "mem"
            gpus.append({
                "type": g["type"], "variant": g["variant"],
                "total": g["total"], "used": g["used"], "free": g["free"],
                "grantable": grantable, "blocked": blocked,
                "mig": g["mig"], "su": g["su"],
            })

        nxt = releases[0] if releases else None
        node_rows.append({
            "name": node_alias(name, salt),
            "state": node["state"],
            "flags": node["flags"],
            "partitions": parts,
            "healthy": healthy,
            "reserved": held,
            "cpu_free": node["cpu_free"], "cpu_total": node["cpu_total"],
            "mem_free_mb": node["mem_free_mb"], "mem_total_mb": node["mem_total_mb"],
            "gpus": gpus,
            # The whole release timeline is more than the page shows, but it is
            # what makes "frees in 40m, then 4 more in 2h" possible later.
            "releases": releases,
            "free_at": nxt[0] if nxt else None,
            "free_at_n": nxt[1] if nxt else 0,
        })

    # --- queue pressure, per (partition, gpu type) -----------------------
    demand = {}
    untyped = {"jobs": 0, "gpus": 0, "held_jobs": 0, "held_gpus": 0, "rows": []}
    parents = build_partition_parents(nodes, allowed)
    for job in pending:
        if job["gpus"] <= 0:
            continue
        # Not public_partitions(): a pending job names the routing partition it
        # landed in, so it has to be mapped back to the parent first.
        parts = resolve_public(job["partitions"], allowed, parents)
        if not parts:
            continue
        # Blocked on a limit rather than on hardware: kept, but in its own
        # column, so the page can say how deep the queue really is without
        # pretending the job does not exist.
        pre = "held_" if job["held"] else ""
        for gtype, n in job["gpus_by_type"].items():
            key = (",".join(parts), gtype)
            d = demand.setdefault(key, {
                "partitions": parts, "type": gtype,
                "jobs": 0, "gpus": 0, "held_jobs": 0, "held_gpus": 0,
                "est_start": None,
            })
            d[pre + "jobs"] += 1
            d[pre + "gpus"] += n
            if (not job["held"] and job["est_start"]
                    and (d["est_start"] is None or job["est_start"] < d["est_start"])):
                d["est_start"] = job["est_start"]

    # Jobs that asked for an untyped `--gres=gpu:N` can land on any card, so
    # they are held aside rather than smeared across every type: a card with no
    # pinned demand is still contested if untyped work sits in its partition.
    for d in list(demand.values()):
        if d["type"] == "gpu":
            for k in ("jobs", "gpus", "held_jobs", "held_gpus"):
                untyped[k] += d[k]
            untyped["rows"].append({
                "partitions": d["partitions"],
                "jobs": d["jobs"], "gpus": d["gpus"],
                "held_jobs": d["held_jobs"], "held_gpus": d["held_gpus"],
            })

    demand_rows = sorted((d for d in demand.values() if d["type"] != "gpu"),
                         key=lambda d: -d["gpus"])

    # --- the precomputed answer, over the default scope -------------------
    types = rollup(node_rows, demand_rows, untyped, cfg["default_partitions"], now)

    published = [p for p in partitions if p["name"] in allowed]
    for p in published:
        p.pop("su_rates", None)
        p.pop("qos", None)

    return {
        "schema": SCHEMA_VERSION,
        "generated_at": now,
        "cluster": cfg["cluster"],
        "interval_s": cfg["interval_s"],
        "collector": {
            "slurm": (sh(["sinfo", "--version"]) or "").strip() or None,
            "duration_s": None,
        },
        # What "free" means in this file, so the page can state it rather than
        # inventing its own definition.
        "headroom": {"cpu_per_gpu": cfg["cpu_per_gpu"], "mem_gb_per_gpu": cfg["mem_gb_per_gpu"]},
        "default_partitions": cfg["default_partitions"],
        "partitions": published,
        # Precomputed over `default_partitions`. The page re-derives these from
        # `nodes` only when you change a toggle; with defaults it renders these
        # straight through.
        "types": types,
        "next_up": [t for t in types if t["grantable"] == 0],
        "nodes": node_rows,
        "demand": demand_rows,
        "untyped": untyped,
        "history": history,
        "counts": {
            "gpu_nodes": len(node_rows),
            "running_jobs": len(running),
            # Split the same way the queue rows are: `pending_gpu_jobs` is what
            # a freed GPU could actually start, and the held count is the rest.
            "pending_gpu_jobs": sum(1 for j in pending
                                    if j["gpus"] > 0 and not j["held"]),
            "pending_gpu_jobs_held": sum(1 for j in pending
                                         if j["gpus"] > 0 and j["held"]),
        },
    }


def rollup(node_rows, demand_rows, untyped, scope, now):
    """Per-GPU-type totals over `scope` partitions. Shape matches what the page
    recomputes when a toggle changes, so one renderer serves both."""
    scope = set(scope)
    groups = {}
    for node in node_rows:
        if not any(p in scope for p in node["partitions"]):
            continue
        for g in node["gpus"]:
            key = g["variant"] or g["type"]
            grp = groups.get(key)
            if not grp:
                grp = {
                    "type": key, "gres": g["type"], "variant": g["variant"],
                    "mig": g["mig"], "su": g["su"],
                    "total": 0, "used": 0, "free": 0, "grantable": 0,
                    "nodes": 0, "partitions": [], "next": None,
                    "queued_gpus": 0, "queued_jobs": 0, "queued_start": None,
                    "untyped_gpus": 0,
                }
                groups[key] = grp
            grp["total"] += g["total"]
            grp["used"] += g["used"]
            grp["free"] += g["free"] if (node["healthy"] and not node["reserved"]) else 0
            grp["grantable"] += g["grantable"]
            grp["nodes"] += 1
            if g["su"] is not None:
                grp["su"] = g["su"]
            for p in node["partitions"]:
                if p in scope and p not in grp["partitions"]:
                    grp["partitions"].append(p)
            if (node["healthy"] and not node["reserved"] and node["free_at"]
                    and (not grp["next"] or node["free_at"] < grp["next"][0])):
                grp["next"] = [node["free_at"], node["free_at_n"]]

    # A queued job only presses on cards it could actually land on, so demand is
    # attributed by partition overlap, not just by gres name. Without that, work
    # queued in `bii-gpu` would inflate the contention shown for `gpu`.
    #
    # One gres name can still span variants (a100 -> 40 GB and 80 GB groups) and
    # nothing in the queue distinguishes them; both get the demand, because
    # over-reporting contention is the safe direction to err in.
    def overlaps(grp, parts):
        return any(p in grp["partitions"] for p in parts)

    for d in demand_rows:
        parts = [p for p in d["partitions"] if p in scope]
        if not parts:
            continue
        for grp in groups.values():
            if grp["gres"] != d["type"] or not overlaps(grp, parts):
                continue
            grp["queued_gpus"] += d["gpus"]
            grp["queued_jobs"] += d["jobs"]
            if d["est_start"] and (not grp["queued_start"] or d["est_start"] < grp["queued_start"]):
                grp["queued_start"] = d["est_start"]

    for row in untyped["rows"]:
        parts = [p for p in row["partitions"] if p in scope]
        if not parts:
            continue
        for grp in groups.values():
            if overlaps(grp, parts):
                grp["untyped_gpus"] += row["gpus"]

    # MIG last, then most free first: a slice is never the headline answer.
    return sorted(groups.values(),
                  key=lambda g: (g["mig"], -g["grantable"], -g["total"]))


# --------------------------------------------------------------------------
# history
# --------------------------------------------------------------------------

def load_history(path):
    if not path or not os.path.exists(path):
        return []
    try:
        with open(path) as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except (ValueError, OSError) as exc:
        warn("history unreadable (%s), starting a new series" % exc)
        return []


def push_history(history, snap, now):
    """Append one point and trim to the window.

    Kept on disk on the cluster rather than server-side: there is no server any
    more, and a static file has nowhere to accumulate. Trimmed by timestamp so
    the window means 24 hours whatever interval you push at.
    """
    free, used = {}, {}
    for node in snap["nodes"]:
        for g in node["gpus"]:
            key = g["variant"] or g["type"]
            used[key] = used.get(key, 0) + g["used"]
            free[key] = free.get(key, 0) + (g["grantable"] if node["healthy"] else 0)
    point = {"t": now, "f": free, "u": used,
             "q": sum(d["gpus"] for d in snap["demand"]) + snap["untyped"]["gpus"]}
    cutoff = now - HISTORY_WINDOW_S
    kept = [p for p in history if isinstance(p, dict) and (p.get("t") or 0) >= cutoff]
    kept.append(point)
    return kept[-MAX_HISTORY_POINTS:]


def save_history(path, history):
    if not path:
        return
    try:
        d = os.path.dirname(path)
        if d and not os.path.isdir(d):
            os.makedirs(d)
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(history, fh, separators=(",", ":"))
        os.rename(tmp, path)
    except OSError as exc:
        warn("could not write history %s: %s" % (path, exc))


# --------------------------------------------------------------------------
# publish
# --------------------------------------------------------------------------

def ssh_publish(cfg, request, data=None, timeout=120):
    """Send one request to the web host's publish receiver.

    The request is just a target filename (or `__check__`), never a shell
    snippet. The receiver is pinned as a forced command in authorized_keys, so
    whatever is sent here is handed to it as SSH_ORIGINAL_COMMAND and matched
    against its own fixed allow-list. That is the whole point: this key cannot
    run a command on the web host even if this file is rewritten to try.

    Everything the old inline snippet did (mkdir, chmod 755, write to a
    dot-prefixed temp, chmod 644, atomic rename) now lives in the receiver,
    where it is out of reach of the cluster side.
    """
    host = cfg["publish_host"]
    user = cfg["publish_user"]
    target = ("%s@%s" % (user, host)) if user else host
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20"]
    if cfg["publish_key"]:
        # IdentitiesOnly stops ssh offering every other key first, which on a
        # login node with a forwarded agent means it may never reach this one.
        cmd += ["-o", "IdentitiesOnly=yes", "-i", cfg["publish_key"]]
    cmd += [target, request]
    return run(cmd, timeout=timeout, stdin=data)


def publish_file(cfg, remote_name, data, label):
    rc, out, err = ssh_publish(cfg, remote_name, data)
    if rc != 0:
        warn("publish %s failed (rc=%s): %s" % (label, rc, (err or out).strip()[:300]))
        return False
    return True


def publish(cfg, snap_json):
    """Publish the JSON every run, and the page only when it has changed.

    The page is a build artefact that changes when the code does; rewriting it
    every ten minutes would be 144 pointless uploads a day, and each one is a
    window where a visitor could fetch a half-written file.
    """
    ok = publish_file(cfg, cfg["publish_json"], snap_json, "json")

    html_path = cfg["publish_html_src"]
    if not html_path:
        return ok
    if not os.path.exists(html_path):
        warn("page not found at %s - JSON published, page left alone" % html_path)
        return ok

    with open(html_path, "rb") as fh:
        html = fh.read()
    digest = hashlib.sha256(html).hexdigest()
    stamp = cfg["state_dir"] + "/published-html.sha256"
    try:
        with open(stamp) as fh:
            if fh.read().strip() == digest:
                return ok
    except (OSError, IOError):
        pass

    if publish_file(cfg, cfg["publish_page"], html.decode("utf-8"), "html"):
        try:
            with open(stamp, "w") as fh:
                fh.write(digest)
        except OSError as exc:
            warn("could not record page digest: %s" % exc)
        warn("page changed - republished %s" % cfg["publish_page"])
    else:
        ok = False
    return ok


# --------------------------------------------------------------------------
# demo data (lets the front-end be developed without cluster access)
# --------------------------------------------------------------------------

def demo_snapshot(cfg):
    import random
    rnd = random.Random(20260802)
    now = int(time.time())

    # A plausible but entirely invented fleet. Node names, partition names and
    # the mix of cards are deliberately generic: the demo ships in the public
    # repo, so it must not double as a map of anyone's real cluster.
    layout = [
        # (prefix, count, gpu type, gpus/node, cpus, mem GB, partitions)
        ("node-a1", 4, "b200", 8, 128, 2048, ["gpu"]),
        ("node-a2", 6, "rtx_pro_6000", 8, 96, 1024, ["gpu"]),
        ("node-a3", 4, "a100", 8, 64, 1024, ["bii-gpu"]),
        ("node-a4", 10, "a100", 8, 64, 512, ["gpu"]),
        ("node-b1", 13, "a6000", 8, 64, 512, ["gpu"]),
        ("node-b2", 8, "a40", 8, 64, 512, ["gpu"]),
        ("node-b3", 12, "v100", 4, 40, 384, ["bii-gpu", "gpu"]),
        ("node-c1", 4, "rtx3090", 4, 32, 256, ["interactive"]),
        ("node-c2", 2, "rtx2080", 8, 32, 192, ["interactive"]),
        ("node-c3", 1, "1g.24gb", 32, 96, 1024, ["gpu-mig"]),
        ("node-c4", 1, "1g.10gb", 56, 64, 512, ["gpu-mig"]),
    ]

    # SU/GPU-hr per card. Clusters usually express these as per-card hidden
    # partitions carrying TRESBillingWeights, so the demo does the same.
    demo_su = {
        "b200": 76.17, "rtx_pro_6000": 33.43, "h200": 0.0,
        "a100": 46.381, "a6000": 14.273, "a40": 18.669, "v100": 2.096,
        "rtx3090": 11.323, "rtx2080": 7.757, "1g.24gb": 0.0, "1g.10gb": 0.0,
    }
    demo_hidden = []

    nodes, running, pending = {}, [], []
    jid = 17400000
    for prefix, count, gtype, gper, cpus, memgb, parts in layout:
        sub = "%s-%s" % (parts[0], gtype.replace("_", "").replace(".", ""))
        parts = list(parts) + [sub]
        demo_hidden.append({
            "name": sub, "state": "UP", "max_time": "3-00:00:00", "max_time_s": 3 * 86400,
            "total_nodes": count, "restricted": False,
            "su_rates": parse_billing_weights(
                "CPU=3.5,Mem=0.3G,GRES/gpu=%.6f" % (demo_su.get(gtype, 20.0) * 10)),
        })
        for i in range(1, count + 1):
            name = "%s-%d" % (prefix, i)
            used = rnd.choice([0, 0, gper // 4, gper // 2, gper, gper, gper - 1])
            used = max(0, min(gper, used))
            drained = rnd.random() < 0.05
            cpu_alloc = min(cpus, int(cpus * (used / float(gper)) * rnd.uniform(0.6, 1.05)))
            mem_alloc = min(memgb * 1024, int(memgb * 1024 * (used / float(gper)) * rnd.uniform(0.5, 1.0)))
            nodes[name] = {
                "name": name,
                "state": "DOWN" if drained else ("IDLE" if used == 0 else ("ALLOCATED" if used == gper else "MIXED")),
                "flags": ["DRAIN"] if drained else [],
                "partitions": parts,
                "cpu_total": cpus, "cpu_free": cpus - cpu_alloc,
                "mem_total_mb": memgb * 1024, "mem_free_mb": memgb * 1024 - mem_alloc,
                "gpus": [{"type": gtype, "variant": None, "total": gper, "used": used,
                          "free": gper - used, "mig": is_mig(gtype), "su": None}],
                "releases": [],
            }
            if used and not drained:
                left = used
                while left > 0:
                    take = min(left, rnd.choice([1, 1, 2, 4, gper]))
                    left -= take
                    jid += 1
                    running.append({
                        "id": str(jid), "partition": parts[0], "nodes": [name],
                        "end": now + rnd.randint(600, 3 * 86400),
                        "gpus_per_node": {gtype: take}, "gpus": take,
                    })
    for _ in range(40):
        # A third of real pending jobs ask for --gres=gpu:N with no type at all;
        # the demo mirrors that so the "untyped queued" path is exercised too.
        gtype = rnd.choice(["a100", "a100", "a6000", "b200", "v100", "a40", "rtx_pro_6000",
                            "gpu", "gpu", "gpu"])
        n = rnd.choice([1, 1, 1, 2, 4, 8])
        # Real queues are full of jobs no idle GPU can start; the demo mixes
        # them in and classifies them the same way the collector does, so the
        # "of which held" path is exercised rather than assumed.
        reason = rnd.choice(["Resources", "Priority", "Priority", "QOSMaxGRESPerUser",
                             "JobArrayTaskLimit", "Dependency"])
        pending.append({
            "partitions": [rnd.choice(["gpu", "gpu", "bii-gpu", "interactive"])],
            "reason": reason,
            "held": reason_is_held(reason),
            "est_start": now + rnd.randint(120, 2 * 86400) if rnd.random() < 0.75 else None,
            "gpus_by_type": {gtype: n}, "gpus": n,
        })

    partitions = [
        {"name": "gpu", "state": "UP", "max_time": "3-00:00:00", "max_time_s": 3 * 86400,
         "total_nodes": 41, "restricted": False, "su_rates": parse_billing_weights("")},
        {"name": "bii-gpu", "state": "UP", "max_time": "3-00:00:00", "max_time_s": 3 * 86400,
         "total_nodes": 16, "restricted": True, "su_rates": parse_billing_weights("")},
        {"name": "bii", "state": "UP", "max_time": "7-00:00:00", "max_time_s": 7 * 86400,
         "total_nodes": 40, "restricted": True, "su_rates": parse_billing_weights("")},
        {"name": "interactive", "state": "UP", "max_time": "12:00:00", "max_time_s": 43200,
         "total_nodes": 6, "restricted": False, "su_rates": parse_billing_weights("")},
        {"name": "gpu-mig", "state": "UP", "max_time": "3-00:00:00", "max_time_s": 3 * 86400,
         "total_nodes": 2, "restricted": False, "su_rates": parse_billing_weights("CPU=0,Mem=0")},
        # CPU-only, so they contribute no GPUs: present so the settings drawer
        # shows the same partitions the live cluster offers.
        {"name": "standard", "state": "UP", "max_time": "7-00:00:00", "max_time_s": 7 * 86400,
         "total_nodes": 522, "restricted": False, "su_rates": parse_billing_weights("")},
        {"name": "parallel", "state": "UP", "max_time": "3-00:00:00", "max_time_s": 3 * 86400,
         "total_nodes": 200, "restricted": False, "su_rates": parse_billing_weights("")},
    ] + demo_hidden

    apply_su_rates(nodes, partitions)
    snap = assemble(cfg, now, nodes, partitions, set(), running, pending, [])
    snap["demo"] = True
    snap["collector"]["slurm"] = "slurm 24.05.4 (demo)"

    # A day of plausible history so the sparklines have something to draw.
    hist = []
    for k in range(144, 0, -1):
        t = now - k * cfg["interval_s"]
        hist.append({
            "t": t,
            "f": dict((g["type"], max(0, int(g["grantable"] * rnd.uniform(0, 2.2))))
                      for g in snap["types"]),
            "u": dict((g["type"], g["used"]) for g in snap["types"]),
            "q": rnd.randint(20, 180),
        })
    snap["history"] = hist
    return snap


# --------------------------------------------------------------------------

def csv_env(name, default=()):
    raw = os.environ.get(name)
    if raw is None:
        return list(default)
    return [x.strip() for x in raw.split(",") if x.strip()]


def load_config():
    home = os.path.expanduser("~")
    state = os.environ.get("SNAP_STATE_DIR") or (home + "/.rivanna_monitor/state")
    allowed = csv_env("SNAP_PUBLIC_PARTITIONS", DEFAULT_PUBLIC_PARTITIONS)
    # What the precomputed `types` block is scoped to: the partitions anyone can
    # submit to. `bii*` is deliberately not in here: it is listed in the UI but
    # off until you switch it on.
    default_parts = csv_env("SNAP_DEFAULT_PARTITIONS",
                            [p for p in allowed if not p.startswith("bii")])
    return {
        "cluster": os.environ.get("SNAP_CLUSTER", "rivanna"),
        "interval_s": int(os.environ.get("SNAP_INTERVAL_SEC", "600") or 600),
        "salt": os.environ.get("SNAP_SALT", ""),
        "public_partitions": allowed,
        "default_partitions": [p for p in default_parts if p in allowed],
        "cpu_per_gpu": int(os.environ.get("SNAP_CPU_PER_GPU", DEFAULT_CPU_PER_GPU)),
        "mem_gb_per_gpu": int(os.environ.get("SNAP_MEM_GB_PER_GPU", DEFAULT_MEM_GB_PER_GPU)),
        "publish_host": os.environ.get("SNAP_PUBLISH_HOST", "portal.cs.virginia.edu"),
        "publish_user": os.environ.get("SNAP_PUBLISH_USER", ""),
        # Dedicated key whose authorized_keys entry pins the publish receiver as
        # a forced command. Blank falls back to the default identities, which
        # works but means the key is an ordinary login key.
        "publish_key": os.environ.get("SNAP_PUBLISH_KEY", ""),
        "publish_json": os.environ.get("SNAP_PUBLISH_JSON", "rivanna.json"),
        "publish_page": os.environ.get("SNAP_PUBLISH_PAGE", "rivanna.html"),
        "publish_html_src": os.environ.get(
            "SNAP_PUBLISH_HTML", home + "/.rivanna_monitor/web/rivanna.html"),
        "state_dir": state,
        "history_path": os.environ.get("SNAP_HISTORY", state + "/history.json"),
        "out": os.environ.get("SNAP_OUT", ""),
    }


def build_snapshot(cfg):
    now = int(time.time())
    nodes = collect_nodes(collect_gres_used())
    partitions = collect_partitions()
    apply_su_rates(nodes, partitions)
    reserved = collect_reserved_nodes(now)
    running = collect_running()
    pending = collect_pending()

    snap = assemble(cfg, now, nodes, partitions, reserved, running, pending, [])
    history = push_history(load_history(cfg["history_path"]), snap, now)
    save_history(cfg["history_path"], history)
    snap["history"] = history
    return snap


def selftest(cfg):
    ok = True
    for cmd in (["sinfo", "--version"], ["scontrol", "--version"], ["squeue", "--version"]):
        rc, out, err = run(cmd, timeout=20)
        print("%-24s %s" % (" ".join(cmd), out.strip() if rc == 0 else "FAILED: %s" % err.strip()[:80]))
        ok = ok and rc == 0

    used = collect_gres_used()
    print("%-24s %d nodes report allocated GPUs via sinfo" % ("gpu utilisation", len(used)))
    if not used:
        print("   -> WARNING: no gresused data; every GPU would look free")

    if not cfg["salt"]:
        print("%-24s NOT SET -- node aliases would be trivially reversible" % "SNAP_SALT")
        ok = False
    else:
        print("%-24s set (%d chars)" % ("SNAP_SALT", len(cfg["salt"])))

    # What the cron job itself will cost. This collector is a monitoring job
    # that runs forever, so the partition it lands on is worth checking rather
    # than assuming: rates come from TRESBillingWeights and a site can change
    # one without announcing it. `bii` bills nothing today, which is why the
    # scrontab template targets it.
    # What the cron job itself will cost, checked in BOTH places a site can set
    # it. Reading only TRESBillingWeights reports the opposite of the truth on
    # Rivanna: `bii` and `standard` both carry no weights at all, which is not
    # "free" but "bill 1 per allocated CPU", Slurm's default. Verified against
    # real accounting records, which show billing=N,cpu=N on both.
    #
    # A partition is only actually free if its weights say CPU=0 *and* its QoS
    # UsageFactor is 0. On Rivanna only gpu-mig qualifies, and parking a
    # CPU-only monitoring job on GPU hardware to dodge a rounding error is not
    # a trade worth making.
    usage = collect_qos_usage()
    rates = []
    for p in collect_partitions():
        if p["name"] not in cfg["public_partitions"]:
            continue
        cpu = p["su_rates"].get("cpu")
        if cpu is None:
            bill = "1/cpu (Slurm default)"
        elif cpu == 0:
            bill = "CPU=0"
        else:
            bill = "%.3f SU/cpu-hr" % cpu
        factor = usage.get(p.get("qos") or "")
        if factor == 0:
            bill += ", QoS free"
        elif factor not in (None, 1.0):
            bill += ", QoS x%g" % factor
        rates.append("%s: %s" % (p["name"], bill))
    print("%-24s %s" % ("cpu billing", " | ".join(rates) if rates else "no partitions readable"))
    print("   -> free needs BOTH 'CPU=0' and 'QoS free'; anything else bills.")

    target = ("%s@%s" % (cfg["publish_user"], cfg["publish_host"])) if cfg["publish_user"] \
        else cfg["publish_host"]
    print("%-24s %s" % ("publish key", cfg["publish_key"] or "(default identities)"))
    rc, out, err = ssh_publish(cfg, "__check__", timeout=40)
    if rc == 0:
        print("%-24s %s" % ("publish target", out.strip().replace("\n", " | ")))
        if "receiver ok" not in out:
            print("   -> reachable, but the forced-command receiver did not answer.")
            print("      This key can run arbitrary commands on %s; see docs/DEPLOY.md" % target)
    else:
        print("%-24s UNREACHABLE (rc=%s): %s" % ("publish target", rc, (err or "").strip()[:160]))
        print("   -> a *compute node* needs a key %s accepts. A selftest on the login" % target)
        print("      node can pass on a forwarded agent while batch jobs still fail.")
        ok = False

    src = cfg["publish_html_src"]
    print("%-24s %s" % ("page source", src if os.path.exists(src) else "MISSING: " + src))
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description="Collect a Slurm GPU snapshot and publish it.")
    ap.add_argument("--print", dest="dump", action="store_true", help="print JSON to stdout, do not publish")
    ap.add_argument("--demo", action="store_true", help="generate a synthetic snapshot (no Slurm needed)")
    ap.add_argument("--selftest", action="store_true", help="check slurm commands and publish reachability")
    ap.add_argument("--pretty", action="store_true", help="indent JSON output")
    args = ap.parse_args()

    cfg = load_config()
    if args.selftest:
        return selftest(cfg)

    if not args.demo and not cfg["salt"]:
        warn("SNAP_SALT is empty - refusing to publish reversible node aliases")
        return 2

    t0 = time.time()
    snap = demo_snapshot(cfg) if args.demo else build_snapshot(cfg)
    snap["collector"]["duration_s"] = round(time.time() - t0, 2)

    body = json.dumps(snap, indent=2 if args.pretty else None,
                      separators=None if args.pretty else (",", ":"))

    if cfg["out"]:
        try:
            d = os.path.dirname(cfg["out"])
            if d and not os.path.isdir(d):
                os.makedirs(d)
            tmp = cfg["out"] + ".tmp"
            with open(tmp, "w") as fh:
                fh.write(body)
            os.rename(tmp, cfg["out"])
        except OSError as exc:
            warn("could not write %s: %s" % (cfg["out"], exc))

    if args.dump:
        sys.stdout.write(body + "\n")
        return 0

    ok = publish(cfg, body)
    warn("publish -> %s | %d gpu nodes, %d types, %.1f KB, %.1fs"
         % ("ok" if ok else "FAILED", len(snap["nodes"]), len(snap["types"]),
            len(body) / 1024.0, snap["collector"]["duration_s"]))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
