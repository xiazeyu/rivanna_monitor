# Deploying

Two halves: the web space (once) and the Rivanna side (once, plus a scrontab
entry). Budget ~15 minutes.

There is no cloud account, no build server and nothing to keep running. The
whole system is a cron job that writes two files over ssh.

---

## 0. What has to be true first

The scrontab job runs on a **compute node** and publishes over ssh. So that node
needs a key the web host accepts, without a passphrase prompt.

```bash
ssh login.hpc.virginia.edu

# Only if you don't already have one on the cluster:
ssh-keygen -t ed25519 -N '' -f ~/.ssh/id_ed25519

ssh-copy-id yxn7cj@portal.cs.virginia.edu     # asks for your CS password once
ssh -o BatchMode=yes yxn7cj@portal.cs.virginia.edu 'echo reachable'
```

That last line must print `reachable` with no prompt. `BatchMode=yes` is the
point of the test: it fails rather than falling back to a password, which is
exactly how it will behave inside a batch job with no tty.

If the key works from the login node but not from a compute node, the compute
nodes cannot open outbound ssh, and `./run.sh --selftest` will say so.

---

## 1. The CS web space

### 1.1 The three traps

The first two produce a bare 403 with no useful error:

1. **`public_html` ships as mode 700.** Nothing serves until it is 755.
2. **`public_html` carries a default POSIX ACL** (`default:group::---`,
   `default:other::---`) that strips group and other bits from anything created
   inside it. Files therefore land at 600. This is **not** a one-time fix: it
   recurs on every new file, which is why the collector `chmod 644`s on every
   single publish rather than trusting setup.

The third is the expensive one:

3. **Do not put a `Header` directive in `.htaccess`.** This server's
   `AllowOverride` grants `AuthConfig` but not `FileInfo`, so `Header` is
   rejected at parse time and Apache returns **500 for every file in the
   directory**, not just the file the directive targeted. In a shared
   `public_html` that takes down every other page you have there.

```bash
ssh yxn7cj@portal.cs.virginia.edu 'chmod 755 ~/public_html'
```

### 1.2 There is no .htaccess, and that is deliberate

The plan was `Header set X-Robots-Tag "noindex"` so the JSON would stay out of
search indexes too: the page carries a `<meta name="robots">` tag, but the JSON
is a separate fetchable document with nowhere to put one.

Tested on 2026-08-02 against `portal.cs.virginia.edu` (Apache/2.4.52 Ubuntu).
It 500s the whole directory, per trap 3 above. Two details make it nastier than
it sounds, both observed directly:

- **The failure is delayed.** Every URL kept returning 200 for about a minute
  after the file landed, then started 500ing. "I pushed it and checked, it was
  fine" proves nothing. Re-check a minute later.
- **`<IfModule mod_headers.c>` does not save you.** The module is loaded; what
  rejects the directive is the `AllowOverride` policy, which `IfModule` cannot
  test.

So the page's `<meta name="robots">` is the whole protection, and it does work.
The JSON is never hyperlinked, only fetched by script, which makes it unlikely
to be indexed as a document. If that is not good enough, set
`SNAP_PUBLISH_JSON` to something unguessable rather than reaching for
`.htaccess` again.

Basic auth **does** work here, since that only needs `AuthConfig`. But this
server accepts only traditional `crypt()` password hashes; apr1/MD5 and `{SHA}`
are rejected silently and lock everyone out with a 401.

---

### 1.3 The publish key is restricted to two filenames

The collector runs on a shared cluster, so the key it uses to reach the web
space is worth constraining. `collector/publish-receiver.sh` is installed on the
web host and pinned as a **forced command** in `authorized_keys`. The client
sends only a target filename as the ssh command and the body on stdin; the
receiver matches that filename against a fixed list and does everything else
itself (mkdir, `chmod 755`, write to a dot-prefixed temp, `chmod 644`, atomic
rename).

Without it the key is an ordinary login key: anything on any compute node could
rewrite or delete the whole web space, including unrelated pages sharing the
same `public_html`. Verified refusals:

| Sent | Result |
|---|---|
| `rivanna.html`, `rivanna.json` | published |
| `__check__` | reports status, writes nothing |
| `kdd_2026.html` | refused, exit 2 |
| `../../.ssh/authorized_keys` | refused, exit 2 |
| allowed name, empty body | refused, exit 4, existing file kept |

That last one matters: a collector that dies midway would otherwise replace a
working dashboard with a blank file.

Set up, on the cluster:

```bash
ssh-keygen -t ed25519 -N '' -C 'rivanna_monitor publish-only' -f ~/.ssh/id_rivanna_monitor
cat ~/.ssh/id_rivanna_monitor.pub
```

then on the web host, append to `~/.ssh/authorized_keys`:

```
restrict,command="/u/yxn7cj/bin/publish-receiver.sh" ssh-ed25519 AAAA... rivanna_monitor publish-only
```

`restrict` removes pty, agent, port and X11 forwarding. Point `config.env` at it
with `SNAP_PUBLISH_KEY`, and confirm with `./run.sh --selftest`: the
`publish target` line must read `receiver ok`. If it connects but does not say
that, the forced command is not in place and the key still has shell access.

**The web host is a load-balanced pool** (`portal01`..`portal04`). `$HOME` is
shared over NFS, `/tmp` is not, so never stage a file in `/tmp` and expect a
second ssh to find it. Write over stdin instead.

---

## 2. Rivanna

Needs VPN or an on-campus network: `login.hpc.virginia.edu` blocks the public
internet on 22.

### 2.1 Build and copy

```bash
./deploy-collector.sh          # RIVANNA_USER=<computing id> if ssh config differs
```

That builds `dist/rivanna.html`, rsyncs the collector to
`~/.rivanna_monitor/collector/` and the page to `~/.rivanna_monitor/web/`.

### 2.2 Configure

```bash
ssh yxn7cj@login.hpc.virginia.edu
cd ~/.rivanna_monitor/collector
cp config.example.env config.env && chmod 600 config.env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # -> SNAP_SALT
vi config.env
```

`SNAP_SALT` is the only required value. It keys the digest that replaces every
hostname, and the collector refuses to publish without it: an unkeyed hash of a
short structured hostname is reversed by enumerating the naming scheme.

**Generate it once and never change it.** Changing it reshuffles every alias, so
the node table looks like a different cluster on the next refresh.

### 2.3 Verify before automating

```bash
./run.sh --selftest
```

Checks the Slurm commands, that `sinfo -O gresused` still reports allocated
GPUs, that `SNAP_SALT` is set, that the publish target answers over
`BatchMode=yes` ssh, and that the built page is where the collector expects it.

```bash
./run.sh                # one real collect + publish
```

A good run logs:

```
[slurmsnap] publish -> ok | 71 gpu nodes, 9 types, 92.4 KB, 4.1s
```

Then open <https://www.cs.virginia.edu/~yxn7cj/rivanna.html>. The header should
read `updated 0m ago`.

### 2.4 Install the recurring job

`scrontab -e` opens your whole recurring-job list, so keep any existing entries
and append the block from `~/.rivanna_monitor/collector/scrontab.template`:

```
#SCRON --account=my_allocation
#SCRON --partition=bii
#SCRON --time=00:05:00
#SCRON --cpus-per-task=1
#SCRON --mem=2G
#SCRON --job-name=slurmsnap
#SCRON --open-mode=append
#SCRON --output=/home/yxn7cj/.rivanna_monitor/logs/slurmsnap.log
*/10 * * * * /home/yxn7cj/.rivanna_monitor/collector/run.sh
```

Check it took:

```bash
scrontab -l
squeue -u $USER -n slurmsnap
tail -f ~/.rivanna_monitor/logs/slurmsnap.log
```

**Cost.** One core for ~15 s, 144×/day, roughly **1.8 SU/month**.

`bii` is *not* free, despite being an institute partition. Measured 2026-08-02:
`bii` and `standard` both carry no `TRESBillingWeights`, which means Slurm's
default of 1 billing unit per allocated CPU, and the `bii` QoS has
`UsageFactor=1`. Real accounting records on both show `billing=N,cpu=N`. The two
partitions therefore cost the same.

`bii` is still the better choice here, for scheduling latency rather than price:
it is less contended, so a ten-minute cron is less likely to start late. Access
is by Unix group `bii`, not by account, so check with `id -nG | grep bii`. If
you are not in it, use `standard` and nothing else changes.

The only genuinely free partition is `gpu-mig` (`CPU=0,Mem=0G,GRES/gpu=0`).
Do not use it for this. Parking a CPU-only monitoring job on GPU hardware to
save 1.8 SU is not a trade worth making.

`./run.sh --selftest` prints the live rate for every public partition, read from
**both** `TRESBillingWeights` and the QoS `UsageFactor`:

```
cpu billing   standard: 1/cpu (Slurm default) | parallel: 0.464 SU/cpu-hr | bii: 1/cpu (Slurm default) | gpu-mig: CPU=0
   -> free needs BOTH 'CPU=0' and 'QoS free'; anything else bills.
```

Reading only the weights is what makes this easy to get wrong: a partition with
no weights at all looks unpriced and is actually billed at the CPU default.

**Latency.** scrontab submits a normal batch job, so a busy queue can delay a
publish. It shows up as a rising snapshot age on the page rather than as wrong
data. `bii` is usually less contended than `standard`, which helps here.

---

## 3. Changing the page

The HTML is a build artefact. Edit the sources in `web/`, then:

```bash
python3 scripts/build.py
rsync -av dist/rivanna.html yxn7cj@login.hpc.virginia.edu:~/.rivanna_monitor/web/
```

The next scrontab run notices the SHA-256 changed and republishes it. You do not
have to touch the web space, and the collector will not re-upload an unchanged
page, so this costs nothing on the 143 runs a day where nothing changed.

---

## 4. Day-2

| Task | Command |
|------|---------|
| Watch the collector | `tail -f ~/.rivanna_monitor/logs/slurmsnap.log` |
| Inspect the last snapshot | `python3 -m json.tool ~/.rivanna_monitor/state/snapshot.json \| less` |
| See what is actually served | `curl -s https://www.cs.virginia.edu/~yxn7cj/rivanna.json \| python3 -m json.tool \| head -60` |
| Confirm no hostnames leaked | `curl -s .../rivanna.json \| grep -o '"name":"[^"]*"' \| sort -u \| head` |
| Refresh demo data | `python3 collector/slurmsnap.py --demo --print --pretty > web/snapshot.demo.json` |
| Change GPU specs / SU rates | edit `web/catalog.js`, then §3 above |
| Add a partition to the public set | `SNAP_PUBLIC_PARTITIONS` in `config.env` |
| Reset the sparkline history | `rm ~/.rivanna_monitor/state/history.json` |
| Stop publishing | `scrontab -e`, delete the block. The last snapshot stays up: delete `~/public_html/rivanna.{html,json}` to take it down. |

### If the compute nodes cannot ssh out

`./run.sh --selftest` will say `publish target UNREACHABLE`. The login node
does have egress, so the fallback is to run the same job from somewhere that
does. A laptop `cron` entry doing this works:

```bash
ssh login.hpc.virginia.edu '~/.rivanna_monitor/collector/run.sh'
```

Slower and only alive when you are on VPN, but it needs nothing from the
compute nodes.
