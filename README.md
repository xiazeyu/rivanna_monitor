# rivanna_monitor

A GPU availability page for UVA Rivanna, served as two static files from a
personal web space. Nothing queries Slurm when you open it: a `scrontab` job on
the cluster collects a snapshot every ten minutes, precomputes the answer, and
**publishes** it over ssh.

```
Rivanna                              CS web space                Browser
┌──────────────────────┐   ssh      ┌──────────────────┐        ┌──────────────┐
│ scrontab */10        │  (stdin)   │ ~/public_html/   │  GET   │ one HTML file│
│ collector/           │ ─────────► │   rivanna.json   │ ─────► │  + one fetch │
│  slurmsnap.py        │  chmod     │   rivanna.html   │        │              │
│  sinfo/scontrol/     │  + rename  │                  │        │              │
│  squeue  → aggregate │            └──────────────────┘        └──────────────┘
└──────────────────────┘
                                    https://www.cs.virginia.edu/~yxn7cj/rivanna.html
```

Why push: Rivanna's login node is unreachable from the public internet, so a
browser can never talk to Slurm directly. The cluster is the only side that can
open the connection. And because the collector does the aggregation, the page is
a renderer: there is no server, no database and no API to keep alive.

![dashboard](docs/screenshot.png)

## What it shows

| # | Section | Notes |
|---|---------|-------|
| 1 | **Free now** | GPUs instantly grantable, grouped by card type, with free CPUs/RAM on each node, a composite perf index (V100 = 100), and the SU/GPU-hr rate |
| 2 | **Next up** | For types with nothing free: projected release time from running-job end times, plus how many GPUs are already queued ahead of you |
| 3 | **Nodes** | Every GPU node: type, GPU/CPU/RAM availability, state, and expected free time; sortable and filterable. Hostnames are keyed digests |

Plus: four recommendations, each with a copy-ready `srun` fragment; partition
on/off toggles; a per-type GPU filter (hide the B200 you cannot afford, the V100
you would never wait for); and MIG support: slices are always labelled
`fractional`, because a `1g.24gb` slice cannot be merged into a real GPU.

**How it recommends.** Not perf-per-SU. That metric crowns whatever card has the
biggest FLOPS number, and the biggest number is usually attached to a handful of
cards that are permanently busy and bill enough per hour to empty an allocation
in days. What decides a real pick is, in order: *can I get one*, *what does an
hour cost*, and *is it fast enough to bother*.

So speed is a **ceiling, not a race**: past roughly an A100-40GB the extra FLOPS
earn nothing, and below it they are punished. Availability is a strong tiebreak
rather than the whole story, and a MIG slice is discounted because it cannot be
merged. The first three picks are all things you could be running on inside ten
minutes, free now, or freeing that soon:

| Pick | Means |
|------|-------|
| **best pick** | the composite above: get it, afford it, fast enough |
| **cheapest** | lowest SU/GPU-hr among whole cards |
| **fastest to get** | most idle right now, so least likely to be raced for |
| **most powerful** | the biggest chip on the cluster, availability be damned |

That last one is deliberately quarantined. It answers "what is the largest thing
here" for the rare job that needs it, and keeping it out of the other three stops
it hijacking advice it has no business giving.

Performance is a deliberately rough **composite index with V100 = 100**: the
geometric mean of dense BF16 tensor, FP32, and memory bandwidth relative to a
V100, rounded to the nearest 5. One peak figure alone misleads in both
directions: BF16 peaks flatter big tensor-core chips (a B200 reads as 18× a
V100 on paper; nobody experiences that), FP32 flatters workstation cards, and
bandwidth is what actually bounds half of real workloads. VRAM is displayed but
never scored: you pick a card for its memory size yourself.

**"Free" is stricter than `sinfo`.** A GPU only counts as free if its node can
also give you **1 CPU and 8 GB** alongside it. Nodes with idle GPUs but no
schedulable cores are reported as `cpu`-bound rather than counted: those GPUs
are advertised but not obtainable at that ask. The node table still prints how
many are idle there, greyed and marked `cpu` or `mem` rather than shown as `0`,
because "none for this job" is not "none": a request that wants fewer cores or
less RAM can still land on one, and the row says how much the node has left.
The collector sets those two numbers
(`SNAP_CPU_PER_GPU`, `SNAP_MEM_GB_PER_GPU`) and every published count means
exactly them; the page states which, in the footer and under the node table.

Settings has the same two boxes, seeded from whatever the collector used, for a
job whose real ask is wider: 16 cores and 128 GB per GPU is a different question
about the same fleet, and the answer is usually a much smaller number. Moving
either box recomputes availability in the browser from the per-node CPU and RAM
already in the snapshot, and says so. Clearing a box restores the collector's
rule, and with it the precomputed counts.

## Precomputed, but still filterable

`slurmsnap.py` ships a `types` array holding the finished answer, per card
type: total, in use, free, grantable, next release, and queue pressure, scoped
to the partitions anyone can submit to. With untouched settings the page renders
that straight through and computes nothing.

Change a partition or GPU-type toggle and the scope no longer matches, so
`rollup()` in `app.js` reproduces the same shape from the node rows. It is a
deliberate duplication of `rollup()` in `slurmsnap.py`, about forty lines, and
it buys toggles that work with no round-trip against a static file. Both paths
produce identical numbers for identical scopes; that is the invariant to check
if you touch either.

Changing the headroom does the same one level down: `regrant()` in `app.js`
mirrors the per-node `grantable` / `blocked` block in `slurmsnap.py`, and at the
collector's own headroom it reproduces every published node figure exactly.
Check that too, the same way: it is what makes clearing the boxes land back on
the numbers the collector shipped.

## What is published, and why that is the line

The page is world-readable, so the snapshot is deliberately narrow.

UVA classifies data under
[IRM-003](https://uvapolicy.virginia.edu/policy/IRM-003). Live cluster
utilisation is best read as **internal use data**: "typically a public record
available to anyone by [FOIA] but is also not intentionally made public": RC
keeps the live view behind NetBadge at `ood.hpc.virginia.edu`, and the
[Data Protection Standards](https://security.virginia.edu/university-data-protection-standards)
say internal-use access goes to "the least number of people possible". No policy
lets an individual user reclassify it.

What is unambiguously public is the *inventory*:
[rc.virginia.edu](https://rc.virginia.edu/services/compute-and-storage/aftonrivanna)
publishes GPU models and counts, node hardware classes, partition names and
limits, and the SU rate card. So the published file carries aggregate counts over
a fleet UVA has already described, and nothing else:

| Not in the file | Why |
|---|---|
| Hostnames | Replaced by `HMAC(SNAP_SALT, hostname)` before they leave the process. A plain hash of `udc-an28-1` is reversed by enumerating the naming scheme; the key is what makes it one-way. Stable across pushes so the table does not reshuffle. |
| Usernames, real names, job ids | Never collected. There is no leaderboard and no `my_jobs`, so no `getent passwd` and no `sacctmgr` lookup happens at all. |
| Account names, SU balances, quota | Never collected. `allocations` and `hdquota` are no longer run. |
| Reservation names, accounts, users | A reservation collapses to a boolean on the node it covers. The names are lab shorthand. |
| Partition ACLs | `AllowAccounts`/`AllowGroups` name real allocations and Unix groups. Only a `restricted` boolean survives. |
| Lab-private queues | Only names on `SNAP_PUBLIC_PARTITIONS` may appear. A node in none of them is dropped entirely rather than published under a queue named after somebody's lab. |

The page carries `<meta name="robots" content="noindex, nofollow, noarchive">`,
which is the difference between "reachable if you have the link" and "broadly
available".

There is deliberately no `.htaccess`. The intent was an `X-Robots-Tag` header so
the JSON was covered too, but the CS web server's `AllowOverride` grants
`AuthConfig` and not `FileInfo`, so a `Header` directive 500s **every file in
the directory**, including unrelated pages in the same `public_html`. Tested
2026-08-02; the failure is also delayed by about a minute, so an immediate
check after pushing one looks fine. The JSON is never hyperlinked, only fetched
by script; if that is not good enough, set `SNAP_PUBLISH_JSON` to something
unguessable.

**This is not an official Research Computing service.** If you intend to leave
it up long-term, it is worth a note to `hpc-support@virginia.edu`: the
classification call above is a defensible reading, not an approval.

## Layout

```
collector/    slurmsnap.py    stdlib-only Python 3.6 (Rivanna's /usr/bin/python3)
              run.sh          scrontab entry point (loads config.env, retries)
              publish-receiver.sh  forced command on the WEB HOST: the publish
                                   key may write two filenames and nothing else
              scrontab.template
              config.example.env
scripts/      build.py        inlines web/ into one dist/rivanna.html
web/          index.html app.js styles.css catalog.js   the dashboard sources
              fonts.css fonts/  self-hosted IBM Plex (OFL-1.1), subset
              snapshot.demo.json    bundled fallback so the UI works offline
samples/      a synthetic snapshot for development
docs/DEPLOY.md

dist/         gitignored build output: rivanna.html
deploy/       gitignored: everything naming THIS deployment (cluster login,
              computing id, web space). Ships nothing to the repo.
```

Nothing tracked here names a real hostname, account, partition or person. The
bundled demo fleet is invented, and the deployment's own identity, including
`SNAP_SALT`, lives in gitignored `collector/config.env` and `deploy/`.

## Quick start

```bash
# 1. look at the UI with synthetic data, no cluster needed
python3 collector/slurmsnap.py --demo --print --pretty > web/snapshot.demo.json
python3 scripts/build.py
python3 -m http.server 8765 --directory dist    # http://localhost:8765/rivanna.html

# 2. install on Rivanna (needs VPN or an on-campus network)
./deploy-collector.sh          # builds, syncs, selftests, does one real publish
```

Full walkthrough, including the two permission traps on the CS web server:
[docs/DEPLOY.md](docs/DEPLOY.md).

## Caveats

- **Snapshot freshness is visible, not assumed.** The header shows both how old
  the snapshot is and when the next update is due, and turns amber once a whole
  interval has been missed: a stalled scrontab job is obvious, not silent.
- **Release times are estimates.** They come from each running job's `EndTime`
  (i.e. its time limit), and most jobs finish early. Treat "frees in 4h" as an
  upper bound, and the queued-GPU count as the competition for it.
- **Queue depth counts jobs a free GPU could actually start.** Most of
  `PENDING` is not waiting on hardware: unmet dependencies, throttled job
  arrays, and users already at a GRES cap sit there no matter how much of the
  fleet is idle. On Rivanna that is not a rounding error. A representative
  sample: 539 pending GPU jobs, of which **37 were waiting and 502 were held**,
  447 of them on `Dependency` alone. Counting all 539 as pressure is what makes
  an idle A40 look contested by five hundred jobs when six could take it.
  Reasons are classified by prefix, plus a substring rule for the `requeued
  held` family, since Slurm phrases some of them as sentences. Unrecognised
  reasons count as waiting, so the error direction stays over-reporting
  contention. Check the classifier against reality after a Slurm upgrade with
  `squeue -a -h -t PENDING -O Reason:120 | sort -u`: it is a short list, and two
  of its entries were only found by running it.
- **A queued job is only counted against partitions you are looking at.** The
  untyped total under the queue list follows the partition toggles, because
  untyped work in `gpu` is no competition at all for an idle card that only
  lives in `interactive`.
- **The publish is atomic, the permissions are not one-time.** `public_html`
  carries a default POSIX ACL that strips group/other bits, so every file lands
  at 600 and serves a bare 403. The collector writes to a dot-prefixed temp
  file, `chmod 644`s it, then renames it over the live one, so a visitor
  fetching mid-push never sees a truncated document or a half-permissioned file.
- **The page is uploaded only when it changes.** Rewriting it every ten minutes
  would be 144 pointless uploads a day. The collector keeps a SHA-256 of what it
  last published; rebuild with `scripts/build.py` and the next run notices.
- **History lives on the cluster.** There is no server to accumulate it, so the
  rolling 24 h sparkline series is kept in `SNAP_STATE_DIR/history.json` and
  embedded into each published snapshot. Delete that file and the sparklines
  start over.
- **SU rates are read live from Slurm**, not from a table: each partition's
  `TRESBillingWeights` divided by 10 is the SU rate. This matters: a published
  rate card can lag what the scheduler actually charges, and the number that
  empties your allocation is the one Slurm is using. `web/catalog.js` supplies
  the hardware facts (VRAM, bandwidth, TFLOPS, perf index) and is only a
  fallback for partitions that carry no weights.
- **Utilisation comes from `sinfo`, not `scontrol`.** Slurm 25.05 does not emit
  `GresUsed=` in `scontrol show nodes` for any GPU node, so `sinfo -O gresused`
  is the source of truth. Without it every GPU looks idle;
  `slurmsnap.py --selftest` fails loudly if that data ever disappears.
- **Hidden partitions matter.** `--partition=gpu` jobs get routed into hidden
  per-card partitions that plain `scontrol` omits, so every query uses `-a`.
  Those partitions are what carry the billing weights, and they are what pending
  jobs report as their partition. They are stripped from the published file
  because you never submit to them by name.
- **No third-party requests.** IBM Plex used to come from Google Fonts, which
  handed every visitor's IP to Google from a University web space. The fonts are
  now self-hosted: the Google `latin` subsets, subset again with fontTools to
  the 183 codepoints this page can emit (83 KB down to 63 KB), then inlined as
  data URIs by the build. A loaded page makes exactly two requests, both to
  `cs.virginia.edu`.
- **The publish key can write two filenames.** `collector/publish-receiver.sh`
  is pinned as a forced command in the web host's `authorized_keys`, so the
  collector sends a filename and a body, never a shell command. It refuses
  anything else, including path traversal and an empty body (which would
  otherwise blank the dashboard when a collect dies midway).
- **`bii` and `bii-gpu` are listed but off.** They are restricted, so counting
  them by default would advertise availability most visitors cannot use. Switch
  them on in settings if you have an allocation there.
