# torrent-archiver — spec

Draft · 2026-12-04

## 1. Goal

qBittorrent on the NAS downloads into a fast **SSD pool**. When that pool gets
full, its least recently active *finished* torrents move to a large **HDD
pool**, so the torrents that still seed stay on the SSD and the HDDs can sleep.
When the HDD pool gets full, its least recently active finished torrents are
deleted, but never ones younger than `min_days` or tagged `keep`. The tool runs
every time a torrent is added. It plans, acts, and writes a log. It sends a
Telegram message only when something can't be fixed or an action fails. A
manual `--unarchive` brings the HDD torrents that keep waking the array back to
the SSD.

Simplicity is a hard requirement: one Python file, standard library only, code
you can read top to bottom.

## 2. Environment (checked on the NAS, 2026-12-03)

| | |
|---|---|
| qBittorrent | `linuxserver/qbittorrent` 5.3.1 (libtorrent 2.1.3), `network_mode: host` |
| WebUI | listens only on `172.20.0.1:58847` (`127.0.0.1` refuses connections). Auth is required: the subnet whitelist does not bypass it for calls from the host itself (they get `Forbidden`) |
| Python in container | 3.14, so `tomllib` and the rest of the stdlib are available |
| SSD pool | host `/ssd-data/downloads` = container `/downloads` (qBittorrent's default save path). It is the **btrfs root filesystem**, mounted with `compress-force=zstd:3`: 1.9 T total, ~789 G free |
| HDD pool | host `/Master/Random/torrent/download` = container `/hdd/download`. ZFS dataset `Master/Random`, ~15 T free, no snapshots |
| HDDs | the `Master` raidz2 disks spin down when idle (most show `Start_Stop_Count` ≈ 700 against ≈ 50 power cycles), so a read from any HDD-pool torrent can wake the array |
| Neighbours | `/hdd/{aither,mam,tl}` are on the same ZFS dataset but outside both pools. The tool never touches them; their growth shows up as less HDD free space and is accounted for automatically |
| Preallocation | off (the default). Keep it off, see §5.1 |
| Incomplete dir | `TempPath=/downloads/incomplete/` is set but disabled. It's inside the SSD pool either way |
| Telegram | `telegram-send` is nas-ansible's own `templates/bin/telegram-send`: a `curl` to the Bot API's `sendMessage`. It's installed on the host, not in the container. The bot token and chat ID are in the nas-ansible vault (`telegram.token`, `telegram.chat`) |

**Consequence:** the tool runs **inside the qBittorrent container**. Every path
in this spec and in the config is a container path, the same path qBittorrent
reports over its API. No path translation, no symlinks.

## 3. Deployment and invocation

Files live on the host in `/ssd-data/qbittorrent/archiver/`. The existing
`/config` mount shows them inside the container as `/config/archiver/`, so the
compose file doesn't change.

| file | |
|---|---|
| `archiver.py` | the program |
| `archiver.toml` | config, rendered by nas-ansible (contains the API key and the Telegram token) |
| `archiver.log` | persistent log, written by the tool |
| `archiver.lock` | run lock |

All of them are owned by `snekurr:users`, which is `abc` inside the container.

**qBittorrent hook:** Options → Downloads → Run external program → *Run on
torrent added*:

```
python3 /config/archiver/archiver.py "%K"
```

`%K` is the torrent ID. No `PATH` change is needed. qBittorrent starts the
program detached, so a long run doesn't block it.

### 3.1 CLI and manual runs

```
archiver.py [TORRENT_ID | --fake-add GIB | --unarchive GIB] [--dry-run] [--config PATH]
```

| invocation | what it does |
|---|---|
| `archiver.py "%K"` | the hook: waits for that torrent's metadata (needed for magnets), then does a real run |
| `archiver.py` | a real run against the current state: analysis and cleanup. Same as the hook, minus the metadata wait |
| `archiver.py --dry-run` | analysis only: prints the pool numbers and the plan, changes nothing |
| `archiver.py --fake-add 80` | a dry run as if an 80 GiB torrent had just been added |
| `archiver.py --unarchive 100` | moves up to 100 GiB of the HDD torrents that keep waking the array back to the SSD (§6.4). Add `--dry-run` to only see the pick |

`--config` defaults to `archiver.toml` next to the script. `TORRENT_ID`,
`--fake-add` and `--unarchive` can't be combined.

**A fake torrent** exists only in the planner's input. It looks exactly like a
fresh add: `size` = the given GiB, `done` = 0, `added_on` = `last_activity` =
now, incomplete, in the SSD pool. `--fake-add` always implies `--dry-run`.

**Dry runs are read-only diagnostics:**

- no API writes
- no Telegram message
- nothing appended to `archiver.log`
- no lock and no waiting, so they answer instantly even while a real run is in
  the middle of a 2-hour move

If any pool torrent is `moving` or has no metadata yet, the output starts with
a warning that the plan may be stale.

**Paths:** manual runs also execute inside the container, so every path is
still the one qBittorrent reports and nothing needs translating. nas-ansible
installs a small host wrapper so a manual run is one command on the NAS:

```sh
#!/bin/sh
# torrent-archiver: run the archiver inside the qbittorrent container, where its paths are valid
exec docker exec -u abc qbittorrent python3 /config/archiver/archiver.py "$@"
```

The wrapper goes in nas-ansible's `templates/bin/`. The existing "Install
global scripts" task already deploys that directory to `/usr/local/bin`. The
`-u abc` flag keeps the log and lock files owned by the qBittorrent user.

```
torrent-archiver --fake-add 300             # what would a 300 GiB add do?
torrent-archiver --dry-run                  # what would a run do right now?
torrent-archiver                            # do it for real
torrent-archiver --unarchive 100 --dry-run  # what's keeping the HDDs awake?
torrent-archiver --unarchive 100            # bring it back to the SSD
```

Every run also prints its log lines to stderr, so a manual run shows exactly
what the log would record. Under qBittorrent, stderr goes nowhere. A manual
real run is identical to the hook, including the log and Telegram.

### 3.2 qBittorrent API

The tool needs the API. qBittorrent moves the files itself (copying from btrfs
to ZFS, then deleting the source), keeps seeding, and updates its own state. No
linking tricks and no recheck are involved.

Authentication uses an **API key** (supported since qBittorrent 5.2; generate
one in WebUI → Options → Web UI → API Key). Each request sends it in the header
`Authorization: Bearer qbt_…`. There is no login call and no cookie.

The tool calls 3 endpoints:

| call | purpose |
|---|---|
| `GET /api/v2/torrents/info` (optionally `?hashes=…`) | read state: `hash`, `name`, `size`, `completed`, `amount_left`, `added_on`, `last_activity`, `save_path`, `state`, `tags`. Also used for polling |
| `POST /api/v2/torrents/delete` with `hashes=…&deleteFiles=true` | delete from the HDD pool |
| `POST /api/v2/torrents/setLocation` with `hashes=…&location=…` | move from the SSD pool to the HDD pool, and back for `--unarchive` |

## 4. Configuration

```toml
min_days = 30          # never delete torrents younger than this

[qbittorrent]
url = "http://172.20.0.1:58847"
api_key = "qbt_..."

[telegram]
token = "..."          # same bot that telegram-send and netdata use
chat_id = "..."

[[pools]]              # 1st pool: landing pool, qBittorrent's default save path
name = "SSD"
dir = "/downloads"     # host: /ssd-data/downloads
buffer_gb = 100        # always keep this much free on the disk
size_gb = 1000

[[pools]]              # 2nd pool: archive, the last stop, where deletion happens
name = "HDD"
dir = "/hdd/download"  # host: /Master/Random/torrent/download
buffer_gb = 1024
size_gb = 6144
```

- All sizes are GiB (2³⁰ bytes).
- The format is TOML rather than YAML because `tomllib` is in the stdlib. YAML
  would be the project's only third-party dependency. The structure is the same
  as your YAML.
- There are exactly two pools, and their order matters.
- Startup validation fails loudly on a missing key, a wrong type, a non-positive
  size, or a pool count other than 2.

## 5. Model

A torrent **belongs to a pool** when its `save_path` is inside the pool's
`dir`. Torrents outside both pools are ignored completely.

Per torrent, from the API:

| | meaning |
|---|---|
| `size` | bytes of the wanted files once complete (`size`) |
| `done` | bytes downloaded so far (`completed`). With preallocation off this is about the bytes on disk |
| `last_activity` | unix time of the last payload chunk uploaded or downloaded; `added_on` if it never transferred anything. Survives qBittorrent restarts. **Coldest first** means the smallest `last_activity`, ties broken by `added_on`, then hash, so the order is deterministic. Both pools use this order |
| `added_on` | unix time. Used only for the age in the `min_days` guard |
| `complete` | `amount_left == 0` and `state` is a seeding state: `uploading`, `stalledUP`, `stoppedUP`, `queuedUP` or `forcedUP`. Only complete torrents are ever moved or deleted |
| `keep` | `tags` (one string, joined with `, `) includes the tag `keep`, matched exactly. A kept torrent moves between the pools like any other, but is never deleted. Tag it in the WebUI |

**Why `last_activity` and not upload volume:** an idle HDD wakes up for a
2 MiB request just as it does for a 2 GiB one, so what matters is *whether* a
torrent touches the disk, not how much. Volume over a recent window isn't in
the API either (only lifetime and since-restart totals), so the tool would have
to keep history between runs, and it would rank trickle seeders as cold, even
though they are exactly the torrents that keep waking the disks. Checked
against the NAS on 2026-12-04: by `added_on`, the first 50 GiB to leave the SSD
included 17 torrents active within the last day and 11 of the 19 GiB uploaded
since the last restart. By `last_activity`, none of them had been active within
7 days.

Per pool:

```
free   = shutil.disk_usage(dir).free
demand = Σ size                                  # what the pool holds once everything finishes
limit  = min(size_gb, Σ done + free − buffer_gb)
```

A pool is **fine while `demand ≤ limit`**.

**Why `Σ done` is added back:** `free` has already had the downloaded bytes
taken out. So `demand ≤ limit` reads as two conditions: the pool stays under
its quota, and the disk can absorb every outstanding download while keeping
`buffer_gb` free. Your example: size 1000, empty pool, 500 free, buffer 50 gives
`min(1000, 0 + 500 − 50) = 450` ✓.

**What keeps the planner tiny:** moving or deleting a torrent removes its `done`
from `Σ done` and adds the same amount to `free`, so **`limit` does not change**.
Only `demand` drops, by the torrent's `size`. Every eviction therefore buys
exactly `t.size` of room, and the planner only has to add and subtract sizes.
It never re-measures the disk mid-plan.

This only holds if deleted data is really freed. That is true today: neither
`Master/Random` nor `@rootfs` has snapshots (only Docker's layer subvolumes),
and there are no hardlinks, because the media library is on other datasets. If
you ever snapshot these filesystems, the tool would over-delete.

btrfs `compress-force` can make the bytes on disk slightly fewer than `done`.
That makes the download check conservative and the freed-space estimate
slightly optimistic. For video the difference is negligible, and the buffer
absorbs it.

### 5.1 Preallocation

Keep it off. With it off, the API numbers are exact, and the tool has time to
make room before the bytes land. With it on, `done` would have to become `size`
(the disk already holds the full allocation). The hook would also race the
allocation. And on copy-on-write filesystems with compression (btrfs here, ZFS)
preallocation doesn't really reserve space anyway. Disk statistics alone can't
replace the API in any case: the tool still needs per-torrent sizes for the
`size_gb` quota, and the API to move and delete.

## 6. Algorithm

### 6.1 Run lifecycle

1. **Metadata.** If `TORRENT_ID` was given, poll every 10 s, for at most
   10 min, until the torrent has metadata (`size > 0` and its state is not
   `metaDL` or `forcedMetaDL`). This happens outside the lock. On timeout the
   run continues: the torrent counts as 0 until a later run, and that is logged.
2. **Lock.** Take an exclusive `flock` on `archiver.lock`. Invocations that
   arrive at the same time queue up here. Each one re-reads state, so the later
   ones usually find nothing to do.
3. **Sanity check.** Both pool directories must exist and must be on
   *different* filesystems (`st_dev` differs). This catches an unmounted
   `Master/Random`, where `/hdd` would silently land on the SSD root filesystem.
   On failure: abort and report.
4. **Settle.** Wait (polling every 10 s, at most 12 h) until no pool torrent is
   in state `moving`. This only catches manual moves, because the tool waits
   for its own moves itself (§6.3).
5. **Snapshot.** Read the torrents from the API and the free space of both
   pools, then add the `--fake-add` torrent (if any) to the SSD pool.
6. **Plan.** A pure function, §6.2.
7. **Log** the plan. A dry run prints it and exits here.
8. **Execute**, §6.3.
9. **Report** if needed (§7), then release the lock.

Dry runs skip step 2 (the lock). In step 4 they don't wait; they print the
stale-plan warning and carry on. `--unarchive` runs add their own steps
(§6.4).

### 6.2 Plan (pure, no I/O)

```python
def limit(pool):
    """Largest total size the pool's torrents may reach once fully downloaded."""
    on_disk = sum(t.done for t in pool.torrents)
    return min(pool.size, on_disk + pool.free - pool.buffer)

def demand(pool):
    return sum(t.size for t in pool.torrents)

def pick_moves(ssd, excess, budget):
    """Coldest complete SSD torrents until `excess` is covered, each still fitting in `budget`."""
    moves = []
    for t in coldest_first(ssd.torrents):
        if excess <= 0:
            break
        if t.complete and t.size <= budget:
            moves.append(t)
            excess -= t.size
            budget -= t.size
    return moves

def make_room(hdd, need, now, min_age):
    """Delete coldest complete HDD torrents past min_age and not tagged keep until `need` bytes fit.
    Returns (deletes, skipped, room); `skipped` are old torrents that aren't finished."""
    room = limit(hdd) - demand(hdd)            # negative when the HDD is already over
    deletes, skipped = [], []
    for t in coldest_first(hdd.torrents):
        if room >= need:
            break
        if t.keep or now - t.added_on < min_age:
            continue                           # kept, or too young to delete however cold
        if t.complete:
            deletes.append(t)
            room += t.size
        else:
            skipped.append(t)                  # never delete unfinished data, report it instead
    return deletes, skipped, room

def plan(ssd, hdd, now, min_age):
    excess = demand(ssd) - limit(ssd)
    moves = pick_moves(ssd, excess, budget=math.inf)
    deletes, skipped, room = make_room(hdd, total(moves), now, min_age)
    if room < total(moves):                    # the HDD can't take everything: move only what fits
        moves = pick_moves(ssd, excess, budget=max(room, 0))
        deletes, _, room = make_room(hdd, total(moves), now, min_age)
    return Plan(moves, deletes, skipped,          # skipped non-empty means report
                ssd_over=excess - total(moves),   # > 0 means report
                hdd_over=total(moves) - room)     # > 0 means report
```

In words:

1. **SSD.** `excess = demand − limit`. Walk the SSD torrents coldest first and
   pick **complete** ones until the excess is covered. Incomplete torrents are
   never moved. If the complete ones can't cover the excess, that is a
   shortfall.
2. **HDD.** `room = limit − demand`. Walk the HDD torrents coldest first and
   mark **complete** ones for deletion until `room ≥` the size of the wanted
   moves. Unfinished ones are skipped and reported, never deleted. Torrents
   tagged `keep` and torrents younger than `min_days` are passed over silently:
   a torrent that went quiet soon after it was added can reach the HDD young.
   The SSD side ignores `keep`: a kept torrent moves down like any other.
3. **Restrict.** If the HDD couldn't reach that room, repeat step 1 with
   `budget = room`, then repeat step 2 for the smaller move so the tool deletes
   no more than needed. The second pass only deletes a prefix of what the first
   pass would have.
4. **Result:** a delete list, a move list, the skipped list (taken from the
   first pass, which saw everything that got in the way), and two shortfall
   numbers.

The HDD step runs even when the SSD has no excess, with `need = 0`. So an HDD
that is over its own limit gets cleaned up too: `size_gb` shrunk in the config,
or the neighbours on the dataset grew.

**Restrict is first-fit:** walk coldest first and take each torrent that still
fits, rather than dropping from the warm end until the total fits. Take wanted moves
`[A 15 GiB, B 5 GiB]` and an HDD that can take 10: dropping from the warm end drops B
(15 > 10), then A, and moves nothing. First-fit skips A and moves B.

### 6.3 Execute (deletes first, then moves)

1. **Delete.** Send one `delete` call with all the hashes and
   `deleteFiles=true`. Before sending, re-read the torrents and check again that
   every one is in the HDD pool, complete, at least `min_days` old, and not
   tagged `keep`. This is the only irreversible action, so it gets its own
   guard, which also catches a tag added while the run was planning.
2. **Move.** For each torrent, call `setLocation` with
   `hdd.dir / relpath(save_path, ssd.dir)`. This keeps category subfolders, so
   `/downloads/radarr` becomes `/hdd/download/radarr`. qBittorrent queues the
   moves internally. `setLocation` also switches the torrent to manual torrent
   management. That's intended; otherwise automatic management would pull the
   torrent back to its category path.
3. **Wait.** Poll every 10 s, for at most 12 h, until no moved torrent is in
   state `moving`. A move succeeded if the torrent's `save_path` equals the
   target and its state is a seeding state. Anything else is a failure and is
   reported. A torrent that disappeared (for example, Radarr removed it) is
   logged, not counted as a failure.

The lock is held through the wait on purpose, so the next run starts from a
settled state. Deleting first means HDD room exists before the copies start.
SSD space only comes back as each move finishes; until then the buffer covers
the new download.

### 6.4 Unarchive (manual only)

`--unarchive GIB` moves up to `GIB` of the HDD torrents that keep waking the
array back to the SSD. Nothing runs it automatically. Run it now and then,
`--dry-run` first, to take load off the HDDs.

**Candidates** are complete HDD torrents active within the last 7 days
(`HOT_DAYS`, a constant). They are ranked lowest score first:

```
score = max(now − last_activity, 1 h) × size
```

If requests reach a torrent at random, the time since the last one estimates
the time between them, so `1 / score` approximates the HDD wake-ups that each
GiB of SSD saves. Small torrents that were just active come first. A huge
torrent comes last even if it was active a minute ago, because the 1 h floor
stops "active right now" from scoring 0. Without history, nothing better is
available (§5).

**Budget** = `min(GIB, SSD room + Σ size of complete SSD torrents idle longer
than HOT_DAYS)`. Walk the candidates in score order and take each one that
still fits (first-fit, as in §6.2). Because of the cap, the room comes only
from SSD torrents colder than every promoted one, unless the HDD itself is
restricted. So nothing warm leaves the SSD, and the next overflow run won't push
the promoted torrents straight back down.

**Run:**

1. Lock, sanity check, settle and snapshot as in §6.1, then pick the
   promotions.
2. Plan and execute a normal run with one placeholder added to the SSD pool,
   the size of all the promotions together and built like the `--fake-add`
   torrent. The planner makes room for it the usual way: HDD deletes, then
   SSD → HDD moves.
3. Snapshot again. Promote first-fit, in score order, within the SSD room that
   now exists (`limit − demand`), skipping any torrent that's gone or no longer
   in the HDD pool. Kept torrents are promoted like any other. Each promotion
   is a `setLocation` to `ssd.dir / relpath(save_path, hdd.dir)`; wait for them
   as in §6.3.

As in a normal run, room is made before data lands. If the HDD couldn't take
every eviction, step 3 finds less room and promotes less. The HDD side is
planned as if the evictions land before the promoted torrents leave, which is
the order they run in. So a nearly full HDD may delete a bit more than the net
change needs.

A dry run prints the candidates with their scores, the promotions, and the
step 2 plan, then stops.

## 7. Logging and reporting

**Log:** every real run appends to `archiver.log` (`RotatingFileHandler`,
10 MB × 3). Dry runs only print. A run records its trigger, the numbers for each pool, every planned
action, every result, and the outcome.

```
2026-12-03 14:02:11 run: trigger 7f3c9a… Some.Movie.2160p
2026-12-03 14:02:11 SSD: demand 1040.2 / limit 1000.0 GiB (free 412.0, on disk 960.2) -> over by 40.2
2026-12-03 14:02:11 HDD: demand 5987.3 / limit 6144.0 GiB (free 9120.5, on disk 5987.3) -> room 156.7
2026-12-03 14:02:11 plan: move Old.Movie.1080p (25.1 GiB, idle since 2026-08-05) SSD -> HDD
2026-12-03 14:02:11 plan: move Other.Show.S02 (30.4 GiB, idle since 2026-09-02) SSD -> HDD
2026-12-03 14:09:47 moved: Old.Movie.1080p
2026-12-03 14:17:30 moved: Other.Show.S02
2026-12-03 14:17:30 done: 2 moved, 0 deleted
```

**Telegram:** sent with the Bot API `sendMessage` in HTML mode, in the same
style as the other NAS scripts, and only when one of these happens:

- a pool is still over its limit after planning (`ssd_over > 0` or
  `hdd_over > 0`). This covers the case where the HDD can only take part of the
  move
- an old HDD torrent was skipped instead of deleted because it isn't finished
- the sanity check failed
- a move failed or timed out
- the tool crashed (any uncaught exception; the message says to see the log)

Normal runs send nothing. `--unarchive` runs don't report shortfalls, because
a shortfall there only shrinks the promotion and the output is on your screen.
Failures are still reported.

```
[torrent archiver] SSD still over by 20.4 GiB
HDD could only take 10.0 of 55.5 GiB, nothing else on it is finished, older than 30 days and not tagged keep.
Moved 1 torrent (10.0 GiB). Kept on SSD: Old.Movie.1080p (25.1 GiB), Other.Show.S02 (30.4 GiB)
```

The tool calls the Bot API directly (one `urllib` POST) instead of shelling out
to `telegram-send`. That way nothing extra has to be installed in the
container, and ansible renders the credentials from the vault, as it already
does for netdata. Torrent names are passed through `html.escape`. A failed
Telegram send is logged and never fatal.

**Exit codes:** `0` means the run completed, including runs with a shortfall.
`1` means an error.

## 8. Failure modes

| situation | behaviour | Telegram |
|---|---|---|
| HDD can't free enough because of `min_days` | moves only what fits (first-fit) | ✓ |
| SSD over with nothing complete to move (the new torrent alone is too big, or the old ones are still downloading) | moves nothing | ✓ |
| HDD over on its own, with nothing deletable (finished, old enough, not tagged `keep`) | deletes nothing | ✓ |
| Many torrents added at once | runs are serialized by the lock; the later ones are mostly no-ops | – |
| Magnet without metadata | waits up to 10 min for the triggering torrent; other torrents without metadata count as 0 until a later run | log |
| Manual move in progress | waits up to 12 h before planning | log |
| A move fails or times out | stops waiting for it and finishes the run | ✓ |
| `/Master/Random` not mounted | the sanity check (same filesystem) aborts the run | ✓ |
| An old HDD torrent is unfinished | skipped, never deleted; the planner moves on to the next one | ✓ |
| An HDD torrent is tagged `keep` | passed over, never deleted; the planner moves on to the next one | – |
| A torrent gets tagged `keep` after planning | the delete guard re-reads it and refuses | ✓ |
| qBittorrent unreachable, API error, or a bug | aborts, traceback goes to the log | ✓ |
| Telegram unreachable | logged | – |
| Other data fills a disk | `free` shrinks, so `limit` shrinks, so the next run evicts | only if it can't fix it |

## 9. Code shape

`archiver.py`: one file, roughly 280 lines, standard library only (`tomllib`,
`json`, `urllib.request`, `shutil`, `fcntl`, `logging`, `argparse`,
`dataclasses`, `html`, `os`, `time`).

Sections, top to bottom:

1. constants: `GiB`, poll interval, timeouts, seeding states
2. config: load and validate
3. qBittorrent client: `api_get(path, **params)` and `api_post(path, **data)`,
   about 15 lines of `urllib` plus the Bearer header
4. model: `Torrent` and `Pool` dataclasses, loaded from the API and
   `disk_usage`
5. planner: `limit`, `demand`, `pick_moves`, `make_room`, `plan`,
   `pick_promotions`. Pure functions with no I/O
6. executor: `delete`, `move`, `wait_for`
7. notify: `telegram(text)`
8. `main`: `argparse` and the §6.1 lifecycle as one straight-line function,
   plus the `--unarchive` steps (§6.4). The `--fake-add` torrent and the
   unarchive placeholder are ordinary `Torrent` objects added to the SSD pool,
   so the planner can't tell them apart from real ones and needs no special
   case

Deployment lives in nas-ansible's usual places, outside this directory:

| file | |
|---|---|
| `tasks/torrent-archiver.yml` | creates `/ssd-data/qbittorrent/archiver/` (owned by `snekurr:users`), copies `archiver.py`, renders the config |
| `templates/torrent-archiver/archiver.toml` | the config (§4), filled in from vault |
| `templates/bin/torrent-archiver` | the host wrapper (§3.1), installed by the existing "Install global scripts" task |

`test_archiver.py`: `unittest` cases for the planner only (§10). Run them
anywhere with `python3 -m unittest`.

Style: dataclasses are the only classes. No frameworks. No retries apart from
the polling loops. Functions stay short, with docstrings that explain why.

## 10. Test scenarios (planner)

Config as in §4: SSD 1000 GiB with a 100 GiB buffer, HDD 6144 GiB with a
1024 GiB buffer, `min_days` 30. All sizes are GiB. Every torrent is complete,
and every HDD torrent is older than 30 days, unless stated. "Coldest" lists
are in `last_activity` order.

| # | setup | expected |
|---|---|---|
| 1 | SSD demand 700, on disk 650, free 789 → limit 1000. HDD demand 4000, free 9000 | nothing, silent |
| 2 | **Quota overflow.** SSD demand 1040 (includes a new 80 GiB torrent, 0 done), on disk 960, free 789 → over by 40. Coldest SSD torrents: A 25, B 30, C 10. HDD room 2144 | move A and B, silent |
| 3 | **Disk overflow.** SSD demand 600, on disk 500, free 150 → limit 550, over by 50. Coldest: A 25, B 30 | move A and B, silent |
| 4 | As #2, but HDD room 14. Coldest HDD torrents: X 20, Y 30 | delete X and Y (room 64 ≥ 55), move A and B, silent |
| 5 | **Restricted.** As #2, but HDD room 4, only X 6 is ≥ 30 d old → max room 10 | first-fit skips A and B and picks C (10). Delete X, move C. SSD still over by 30, **report** |
| 6 | SSD over by 40, but every cold SSD torrent is incomplete | no moves, **report** |
| 7 | HDD `size_gb` shrunk to 4096 while HDD demand is 5000; SSD fine | delete the coldest torrents until demand ≤ 4096, silent |
| 8 | As #4, but X is incomplete, and the next coldest is Z 15 | skip X, delete Y and Z (room 59 ≥ 55), move A and B, **report** X |
| 9 | An HDD torrent is exactly 30 d old / 29.9 d old | deletable / not deletable |
| 10 | SSD fine, HDD over by 50, every HDD torrent < 30 d old | nothing deleted, **report** |
| 11 | **Active beats old.** SSD over by 20. A 25 (added 300 d ago, active 1 h ago), B 30 (added 20 d ago, idle for 40 d) | move B, leave A, silent |
| 12 | **Cold but young.** HDD over by 20. Coldest: X 30 (added 25 d ago), then Y 25 | pass over X, delete Y, silent |
| 13 | **Unarchive ranking.** `--unarchive 1`, SSD room 50. HDD: P 0.1 (active 2 h ago), Q 0.5 (1 h ago), R 900 (10 min ago), S 0.01 (8 d ago) | scores P 0.2, Q 0.5, R 900 (1 h floor); S isn't a candidate. Promote P and Q; R doesn't fit |
| 14 | **Unarchive cap.** `--unarchive 100`, SSD room 0, complete SSD torrents idle > 7 d total 30. Candidates in score order: 20, 15 | budget 30: promote the 20 only. The placeholder's plan evicts only torrents idle > 7 d |
| 15 | **Keep.** As #8, but X is complete and tagged `keep`, and so is A on the SSD | move A and B, pass over X, delete Y and Z, silent |
| 16 | SSD fine, HDD over by 50, every HDD torrent tagged `keep` | nothing deleted, **report** |

## 11. Setup checklist

1. Generate an API key in the WebUI (Options → Web UI → API Key).
2. Vault the key as `qbittorrent.api_key` in `group_vars/all.yml`, then run
   `make deploy`. That installs everything listed in §9.
3. Run `torrent-archiver --dry-run`, then try a few `--fake-add` sizes, and
   read the plans.
4. Enable *Run on torrent added*: `python3 /config/archiver/archiver.py "%K"`.
5. Watch `archiver.log` over the next few adds.
6. Run `torrent-archiver --unarchive 5 --dry-run` to see what keeps waking the
   HDDs, then run it for real. On 2026-12-04 that was 16 small private
   torrents, 1.9 GiB in all.

## 12. Out of scope for v1

- **Stopping downloads when the SSD can't be fixed.** It's tempting, because
  the SSD is the root filesystem. But a stopped incomplete torrent still counts
  in `demand`, so the next run would stop even more. It would need a separate
  rule for stopped torrents. For v1, `buffer_gb` is the protection.
- **Periodic runs (cron).** The tool is idempotent, so a host cron calling
  `docker exec … archiver.py` would work. It's left out because any standing
  alert would then repeat on every run.
- **Automatic promotion.** Normal runs only ever move torrents down;
  `--unarchive` is manual on purpose (§6.4).
- More than two pools, and a tag that pins a torrent to a pool. `keep` only
  protects from deletion.

## 13. Decisions

- Restricted moves use first-fit (§6.2).
- Order is least recently active first (`last_activity`) in both pools,
  including HDD deletes. Age, for `min_days`, means `added_on`.
- Promotion back to the SSD is manual only: `--unarchive GIB`, candidates
  active within 7 days, ranked by idle time × size (§6.4).
- Unfinished HDD torrents are reported, never deleted.
- Torrents tagged `keep` move between the pools as usual (down when cold,
  up via `--unarchive`) but are never deleted. That's silent, unless it leaves
  the HDD over its limit.
- The 100 GiB SSD buffer is enough.
- Manual runs go through a host wrapper around `docker exec`.
  `--fake-add` takes one size and always implies `--dry-run`.
- There is no per-run delete cap. Seed data is expendable, and the guards are
  the protection: only complete torrents, `min_days`, and the
  separate-filesystems check.
