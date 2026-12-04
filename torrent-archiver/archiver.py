#!/usr/bin/env python3
"""torrent-archiver: keeps qBittorrent's SSD pool from filling up.

When the SSD pool is over its limit, its least recently active finished torrents move to the HDD
pool. When the HDD pool is over, its least recently active finished torrents older than min_days
are deleted, except those tagged keep: they move like any other, but are never deleted.
qBittorrent runs this on every torrent add, inside its container, so every path here is the one
qBittorrent reports. --unarchive brings the HDD torrents that keep waking the array back to the
SSD. Telegram only hears about what can't be fixed or fails. See SPEC.md.
"""

import argparse
import fcntl
import html
import json
import logging
import logging.handlers
import math
import os
import shutil
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

# --- constants ---

GiB = 2**30
HOUR = 3600
DAY = 24 * HOUR
POLL = 10                   # seconds between API polls
METADATA_TIMEOUT = 10 * 60  # how long the hook waits for a magnet's metadata
MOVE_TIMEOUT = 12 * HOUR    # how long to wait for moves, ours or manual ones
HOT_DAYS = 7                # --unarchive only considers HDD torrents active this recently
SEEDING = {"uploading", "stalledUP", "stoppedUP", "queuedUP", "forcedUP"}
NO_METADATA = {"metaDL", "forcedMetaDL"}
KEEP = "keep"               # the tag that protects a torrent from deletion; it still moves
NUMBER = (int, float)

log = logging.getLogger("archiver")

# --- config ---


def want(table, key, kind, where):
    """Return table[key] if it has the right type. TOML bools are ints to Python, so reject them."""
    value = table.get(key) if isinstance(table, dict) else None
    if not isinstance(value, kind) or isinstance(value, bool):
        name = {str: "string", dict: "table", list: "array"}.get(kind, "number")
        raise ValueError(f"config: {where}{key} is missing or not a {name}")
    return value


def load_config(path):
    """Read archiver.toml and fail loudly on anything off: a half-valid config must never run."""
    with open(path, "rb") as f:
        cfg = tomllib.load(f)
    if want(cfg, "min_days", NUMBER, "") < 0:
        raise ValueError("config: min_days must not be negative")
    for table, keys in (("qbittorrent", ("url", "api_key")), ("telegram", ("token", "chat_id"))):
        for key in keys:
            want(want(cfg, table, dict, ""), key, str, table + ".")
    pools = want(cfg, "pools", list, "")
    if len(pools) != 2:
        raise ValueError(f"config: need exactly 2 [[pools]] (SSD, then HDD), got {len(pools)}")
    for i, pool in enumerate(pools):
        want(pool, "name", str, f"pools[{i}].")
        want(pool, "dir", str, f"pools[{i}].")
        for key in ("buffer_gb", "size_gb"):
            if want(pool, key, NUMBER, f"pools[{i}].") <= 0:
                raise ValueError(f"config: pools[{i}].{key} must be positive")
    return cfg


# --- qBittorrent client ---


def api(cfg, path, data=None):
    """One WebUI API call with the API key as a Bearer token: no login, no cookie. HTTP errors raise."""
    qbt = cfg["qbittorrent"]
    body = None if data is None else urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(qbt["url"].rstrip("/") + "/api/v2/" + path, data=body,
                                 headers={"Authorization": "Bearer " + qbt["api_key"]})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read()


def api_get(cfg, path, **params):
    return json.loads(api(cfg, path + "?" + urllib.parse.urlencode(params)))


def api_post(cfg, path, **data):
    api(cfg, path, data)


# --- model ---


@dataclass
class Torrent:
    hash: str
    name: str
    size: int           # bytes of the wanted files once complete
    done: int           # bytes downloaded so far: about the bytes on disk, with preallocation off
    added_on: int       # unix time; only for the min_days age
    last_activity: int  # unix time of the last chunk up or down; what "coldest" means
    save_path: str
    state: str
    complete: bool      # nothing left to download and seeding: the only kind ever moved or deleted
    keep: bool = False  # tagged KEEP: moves between pools like any other, never deleted


@dataclass
class Pool:
    name: str
    dir: str
    buffer: int     # bytes to always keep free on the disk
    size: int       # bytes the pool's torrents may take, once fully downloaded
    free: int = 0   # bytes free on the disk at snapshot time
    torrents: list = field(default_factory=list)


def torrent(info):
    """A Torrent from one torrents/info entry. last_activity is added_on if it never transferred.
    `tags` is one string, joined with ", "."""
    return Torrent(info["hash"], info["name"], max(info["size"], 0), max(info["completed"], 0),
                   info["added_on"], info["last_activity"] or info["added_on"], info["save_path"],
                   info["state"], info["amount_left"] == 0 and info["state"] in SEEDING,
                   KEEP in (tag.strip() for tag in info["tags"].split(",")))


def placeholder(name, size, ssd, now):
    """A torrent that was just added and has nothing on disk yet: the --fake-add torrent and the
    --unarchive placeholder. The planner can't tell it from a real one, so it needs no special case."""
    return Torrent("-", name, int(size), 0, now, now, ssd.dir, "downloading", False)


def inside(path, root):
    """Whether path is root or below it. A torrent belongs to the pool whose dir holds its save_path."""
    path, root = os.path.normpath(path), os.path.normpath(root)
    return path == root or path.startswith(root.rstrip("/") + "/")


def snapshot(cfg):
    """Read every torrent and both pools' free space. Returns (ssd, hdd, every torrent)."""
    everything = [torrent(info) for info in api_get(cfg, "torrents/info")]
    pools = []
    for p in cfg["pools"]:
        pool = Pool(p["name"], p["dir"], int(p["buffer_gb"] * GiB), int(p["size_gb"] * GiB),
                    shutil.disk_usage(p["dir"]).free)
        pool.torrents = [t for t in everything if inside(t.save_path, pool.dir)]
        pools.append(pool)
    return pools[0], pools[1], everything


# --- planner: pure functions, no I/O ---


def coldest_first(torrents):
    """Least recently active first; added_on and hash break ties so the order is deterministic."""
    return sorted(torrents, key=lambda t: (t.last_activity, t.added_on, t.hash))


def total(torrents):
    return sum(t.size for t in torrents)


def limit(pool):
    """Largest total size the pool's torrents may reach once fully downloaded. Moving or deleting a
    torrent takes its `done` off on_disk and gives it back to `free`, so this never changes mid-plan."""
    on_disk = sum(t.done for t in pool.torrents)
    return min(pool.size, on_disk + pool.free - pool.buffer)


def demand(pool):
    """What the pool holds once everything finishes. Each eviction lowers it by exactly t.size."""
    return total(pool.torrents)


@dataclass
class Plan:
    moves: list     # SSD -> HDD
    deletes: list   # from the HDD
    skipped: list   # old HDD torrents in the way that aren't finished: report, never delete
    wanted: list    # the moves before the HDD restricted them, for the report
    ssd_over: int   # bytes the SSD stays over its limit; > 0 means report
    hdd_over: int   # same for the HDD


def pick_moves(ssd, excess, budget):
    """Coldest complete SSD torrents until `excess` is covered, each still fitting in `budget`.
    First-fit: a torrent too big for the budget doesn't stop smaller, warmer ones from going."""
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
    room = limit(hdd) - demand(hdd)  # negative when the HDD is already over
    deletes, skipped = [], []
    for t in coldest_first(hdd.torrents):
        if room >= need:
            break
        if t.keep or now - t.added_on < min_age:
            continue  # kept, or too young to delete however cold: it can reach the HDD young
        if t.complete:
            deletes.append(t)
            room += t.size
        else:
            skipped.append(t)  # never delete unfinished data, report it instead
    return deletes, skipped, room


def plan(ssd, hdd, now, min_age):
    """Moves that bring the SSD under its limit, and HDD deletes that make room for them. The HDD
    step runs even with nothing to move, so an HDD over its own limit gets cleaned up too."""
    excess = demand(ssd) - limit(ssd)
    wanted = moves = pick_moves(ssd, excess, budget=math.inf)
    deletes, skipped, room = make_room(hdd, total(moves), now, min_age)
    if room < total(moves):  # the HDD can't take everything: move only what fits
        moves = pick_moves(ssd, excess, budget=max(room, 0))
        deletes, _, room = make_room(hdd, total(moves), now, min_age)  # delete no more than needed
    return Plan(moves, deletes, skipped, wanted,
                ssd_over=excess - total(moves), hdd_over=total(moves) - room)


def score(t, now):
    """Idle time × size. With requests arriving at random, idle time estimates the gap between them,
    so 1/score ≈ HDD wake-ups saved per byte of SSD. The 1 h floor keeps "active right now" from
    scoring 0, so a huge torrent still ranks last."""
    return max(now - t.last_activity, HOUR) * t.size


def candidates(hdd, now):
    """Complete HDD torrents active within HOT_DAYS, lowest score first."""
    hot = [t for t in hdd.torrents if t.complete and now - t.last_activity <= HOT_DAYS * DAY]
    return sorted(hot, key=lambda t: (score(t, now), t.hash))


def promotion_budget(ssd, want_bytes, now):
    """Up to `want_bytes`, capped at the SSD room plus its complete torrents idle longer than
    HOT_DAYS. So the room comes from torrents colder than every promoted one: nothing warm leaves
    the SSD, and the next overflow run won't push the promotions straight back down."""
    cold = total(t for t in ssd.torrents if t.complete and now - t.last_activity > HOT_DAYS * DAY)
    return min(want_bytes, limit(ssd) - demand(ssd) + cold)


def pick_promotions(ranked, budget):
    """First-fit in score order, as in pick_moves: take each torrent that still fits."""
    picked = []
    for t in ranked:
        if t.size <= budget:
            picked.append(t)
            budget -= t.size
    return picked


def problems(p, ssd, hdd, min_days):
    """The Telegram lines for what the plan can't fix. Empty means the run stays silent."""
    lines = []
    nothing_old = f"nothing else on it is finished, older than {min_days:g} days and not tagged {KEEP}"
    if p.ssd_over > 0:
        lines.append(f"{ssd.name} still over by {gib(p.ssd_over)} GiB")
        moving = {t.hash for t in p.moves}
        kept = [t for t in p.wanted if t.hash not in moving]
        if kept:
            lines.append(f"{hdd.name} could only take {gib(total(p.moves))} of "
                         f"{gib(total(p.wanted))} GiB, {nothing_old}.")
            lines.append(f"Moved {plural(len(p.moves), 'torrent')} ({gib(total(p.moves))} GiB). "
                         f"Kept on {ssd.name}: {listing(kept)}")
        else:
            lines.append(f"Nothing else on {ssd.name} is finished, so nothing else can move.")
    if p.hdd_over > 0:
        lines.append(f"{hdd.name} still over by {gib(p.hdd_over)} GiB, {nothing_old}.")
    if p.skipped:
        lines.append(f"Old but unfinished, so not deleted from {hdd.name}: {listing(p.skipped)}")
    return lines


def gib(n):
    return f"{n / GiB:.1f}"


def day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


def plural(n, word):
    return f"{n} {word}{'s' * (n != 1)}"


def listing(torrents):
    return ", ".join(f"{t.name} ({gib(t.size)} GiB)" for t in torrents)


# --- executor ---


def poll(done, timeout):
    """Call done() every POLL seconds until it's true or `timeout` seconds pass.
    Returns whether it got there."""
    deadline = time.monotonic() + timeout
    while not done():
        if time.monotonic() > deadline:
            return False
        time.sleep(POLL)
    return True


def fail(message):
    """Log a failure and return it as a report line."""
    log.error("%s", message)
    return message


def wait_for_metadata(cfg, torrent_id):
    """A magnet fires the hook while its size is still 0; wait so the plan sees its real size.
    Returns (its torrents/info entry or None if it vanished, whether the wait succeeded)."""
    found = []

    def ready():
        found[:] = api_get(cfg, "torrents/info", hashes=torrent_id)
        return not found or (found[0]["size"] > 0 and found[0]["state"] not in NO_METADATA)

    ok = poll(ready, METADATA_TIMEOUT)
    return (found[0] if found else None), ok


def sanity(cfg):
    """What's wrong with the pool dirs, or None. If Master/Random isn't mounted, the HDD dir would
    silently be a plain directory on the SSD's filesystem."""
    ssd, hdd = cfg["pools"]
    for p in (ssd, hdd):
        if not os.path.isdir(p["dir"]):
            return f"{p['name']} pool dir {p['dir']} doesn't exist"
    if os.stat(ssd["dir"]).st_dev == os.stat(hdd["dir"]).st_dev:
        return f"{ssd['dir']} and {hdd['dir']} are on the same filesystem, is the {hdd['name']} pool mounted?"
    return None


def moving(cfg):
    """Names of torrents mid-move. Watches every torrent, not just pool ones: a torrent moving into
    a pool still reports its old save_path until the move ends."""
    return [info["name"] for info in api_get(cfg, "torrents/info") if info["state"] == "moving"]


def settle(cfg):
    """Wait out manual moves: a torrent mid-move has its bytes on both disks and sits in the wrong pool."""
    if moving(cfg):
        log.info("settle: waiting for moves in progress")
        if not poll(lambda: not moving(cfg), MOVE_TIMEOUT):
            log.warning("settle: still moving after %d h, planning anyway", MOVE_TIMEOUT // HOUR)


def delete(cfg, torrents, hdd, min_age):
    """Delete torrents and their files in one call. The only irreversible action, so it re-reads
    each torrent and checks the planner's guards again right before. Returns (deleted, failures)."""
    if not torrents:
        return 0, []
    fresh = {i["hash"]: torrent(i) for i in api_get(cfg, "torrents/info", hashes=join(torrents))}
    now, ok, failures = time.time(), [], []
    for t in torrents:
        f = fresh.get(t.hash)
        if f is None:
            log.info("gone: %s", t.name)
        elif inside(f.save_path, hdd.dir) and f.complete and not f.keep and now - f.added_on >= min_age:
            ok.append(f)
        else:
            failures.append(fail(f"refused to delete {f.name}: {f.state} in {f.save_path}, "
                                 f"added {day(f.added_on)}" + f", tagged {KEEP}" * f.keep))
    if ok:
        api_post(cfg, "torrents/delete", hashes=join(ok), deleteFiles="true")
        for t in ok:
            log.info("deleted: %s", t.name)
    return len(ok), failures


def move(cfg, torrents, src, dst):
    """setLocation each torrent to the same path relative to dst, so category folders survive
    (/downloads/radarr -> /hdd/download/radarr), then wait for qBittorrent to finish copying.
    setLocation also turns off automatic management, which would pull the torrent back to its
    category path. Returns (moved, failures)."""
    pending, failures = {}, []
    for t in torrents:
        target = os.path.normpath(os.path.join(dst.dir, os.path.relpath(t.save_path, src.dir)))
        try:
            api_post(cfg, "torrents/setLocation", hashes=t.hash, location=target)
            pending[t.hash] = (t, target)
        except urllib.error.HTTPError as e:
            failures.append(fail(f"move failed: {t.name} -> {target}: HTTP {e.code} {e.reason}"))
    moved, timeouts = wait_for(cfg, pending)
    return moved, failures + timeouts


def wait_for(cfg, pending):
    """Poll until none of the moves in `pending` ({hash: (torrent, target)}) is still `moving`.
    A move worked if the torrent ended up at the target and seeds. One that vanished meanwhile
    (say, Radarr removed it) is only logged. Returns (moved, failures)."""
    moved, failures = [], []

    def finished():
        now = {i["hash"]: i for i in api_get(cfg, "torrents/info", hashes="|".join(pending))}
        for h, (t, target) in list(pending.items()):
            info = now.get(h)
            if info and info["state"] == "moving":
                continue
            if info is None:
                log.info("gone: %s", t.name)
            elif os.path.normpath(info["save_path"]) == target and info["state"] in SEEDING:
                log.info("moved: %s", t.name)
                moved.append(t)
            else:
                failures.append(fail(f"move failed: {t.name} is {info['state']} in {info['save_path']}"))
            del pending[h]
        return not pending

    if pending:
        time.sleep(POLL)  # judge only after qBittorrent has had a moment to start the queued moves
        if not poll(finished, MOVE_TIMEOUT):
            failures += [fail(f"move timed out: {t.name}") for t, _ in pending.values()]
    return len(moved), failures


def promote(cfg, promotions):
    """§6.4 step 3: the evictions have landed, so re-read the pools and promote, first-fit in score
    order, what still sits complete on the HDD and fits the SSD room that exists now."""
    ssd, hdd, _ = snapshot(cfg)
    fresh = {t.hash: t for t in hdd.torrents if t.complete}
    picked = pick_promotions([fresh[t.hash] for t in promotions if t.hash in fresh], limit(ssd) - demand(ssd))
    going = {t.hash for t in picked}
    for t in promotions:
        if t.hash not in going:
            log.info("promote: dropped %s: gone, no longer on %s, or no room on %s",
                     t.name, hdd.name, ssd.name)
    return move(cfg, picked, hdd, ssd)


def join(torrents):
    return "|".join(t.hash for t in torrents)


# --- notify ---


def telegram(cfg, lines):
    """Report to Telegram (Bot API sendMessage, HTML) in the style of the other NAS scripts.
    A failed send is only logged: reporting must never break a run."""
    text = "<b>[torrent archiver]</b> " + "\n".join(html.escape(line) for line in lines)
    tg = cfg["telegram"]
    url = f"https://api.telegram.org/bot{tg['token']}/sendMessage"
    data = urllib.parse.urlencode({"chat_id": tg["chat_id"], "parse_mode": "HTML", "text": text}).encode()
    try:
        urllib.request.urlopen(url, data, timeout=30).close()
    except Exception as e:
        log.error("telegram: %s", e)


# --- main ---


def describe(pool):
    """One log line with the numbers behind the pool's verdict."""
    room = limit(pool) - demand(pool)
    verdict = f"room {gib(room)}" if room >= 0 else f"over by {gib(-room)}"
    return (f"{pool.name}: demand {gib(demand(pool))} / limit {gib(limit(pool))} GiB "
            f"(free {gib(pool.free)}, on disk {gib(sum(t.done for t in pool.torrents))}) -> {verdict}")


def log_plan(p, ssd, hdd):
    for t in p.deletes:
        log.info("plan: delete %s (%s GiB, idle since %s, added %s) from %s",
                 t.name, gib(t.size), day(t.last_activity), day(t.added_on), hdd.name)
    for t in p.moves:
        log.info("plan: move %s (%s GiB, idle since %s) %s -> %s",
                 t.name, gib(t.size), day(t.last_activity), ssd.name, hdd.name)
    for t in p.skipped:
        log.warning("plan: skip %s (%s GiB, added %s) on %s: old enough to delete, but %s",
                    t.name, gib(t.size), day(t.added_on), hdd.name, t.state)
    for pool, over in ((ssd, p.ssd_over), (hdd, p.hdd_over)):
        if over > 0:
            log.warning("plan: %s stays over by %s GiB", pool.name, gib(over))
    if not (p.moves or p.deletes):
        log.info("plan: nothing to move or delete")


def run(cfg, args):
    """The §6.1 lifecycle top to bottom, plus the --unarchive steps (§6.4). Returns the exit code."""
    dry, min_age = args.dry_run, cfg["min_days"] * DAY
    if args.torrent_id:
        trigger = f"trigger {args.torrent_id[:6]}…"
    elif args.unarchive:
        trigger = f"unarchive {args.unarchive:g} GiB"
    elif args.fake_add:
        trigger = f"fake add {args.fake_add:g} GiB"
    else:
        trigger = "manual"

    # 1. metadata, outside the lock: a magnet can take minutes and mustn't hold up other runs
    got_metadata = True
    if args.torrent_id and not dry:
        info, got_metadata = wait_for_metadata(cfg, args.torrent_id)
        trigger += " " + (info["name"] if info else "(gone)")

    # 2. lock: simultaneous adds queue up here, each re-reads state; released when the process exits
    if not dry:
        lock = open(os.path.join(os.path.dirname(args.config), "archiver.lock"), "a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        log.info("run: %s", trigger)
        if not got_metadata:
            log.warning("metadata: none after %d min, the torrent counts as 0 until a later run",
                        METADATA_TIMEOUT // 60)

    # 3. sanity
    problem = sanity(cfg)
    if problem:
        log.error("sanity: %s", problem)
        if not dry:
            telegram(cfg, [problem])
        return 1

    # 4. settle: real runs wait, dry runs answer right away and warn instead
    if not dry:
        settle(cfg)

    # 5. snapshot
    ssd, hdd, everything = snapshot(cfg)
    now = time.time()
    if dry:
        stale = [t.name for t in everything if t.state == "moving"] + [
            t.name for t in ssd.torrents + hdd.torrents if t.size == 0 or t.state in NO_METADATA]
        if stale:
            log.warning("warning: the plan may be stale, moving or without metadata: %s", ", ".join(stale))
        log.info("run: %s (dry run)", trigger)
    if args.fake_add:
        ssd.torrents.append(placeholder("(fake add)", args.fake_add * GiB, ssd, now))

    # unarchive, step 1: pick the promotions, then plan room for them as if they were a new add
    promotions = []
    if args.unarchive:
        ranked = candidates(hdd, now)
        budget = promotion_budget(ssd, args.unarchive * GiB, now)
        promotions = pick_promotions(ranked, budget)
        for t in ranked:
            log.info("candidate: %s (%s GiB, active %.1f h ago) score %.2f",
                     t.name, gib(t.size), (now - t.last_activity) / HOUR, score(t, now) / GiB / HOUR)
        log.info("unarchive: budget %s GiB, %s to promote (%s GiB)",
                 gib(max(budget, 0)), plural(len(promotions), "torrent"), gib(total(promotions)))
        for t in promotions:
            log.info("plan: promote %s (%s GiB) %s -> %s", t.name, gib(t.size), hdd.name, ssd.name)
        if promotions:
            ssd.torrents.append(placeholder("(unarchive placeholder)", total(promotions), ssd, now))

    # 6. plan, 7. log
    p = plan(ssd, hdd, now, min_age)
    log.info("%s", describe(ssd))
    log.info("%s", describe(hdd))
    log_plan(p, ssd, hdd)
    if dry:
        return 0

    # 8. execute: deletes first, so the HDD has room before the copies start
    deleted, failures = delete(cfg, p.deletes, hdd, min_age)
    moved, move_failures = move(cfg, p.moves, ssd, hdd)
    failures += move_failures
    promoted = 0
    if promotions:  # unarchive, steps 2-3
        promoted, promote_failures = promote(cfg, promotions)
        failures += promote_failures

    # 9. report: unarchive shortfalls only shrink the promotion, and the output is on screen
    log.info("done: %s%d moved, %d deleted%s", f"{promoted} promoted, " if args.unarchive else "",
             moved, deleted, f", {len(failures)} failed" if failures else "")
    lines = failures if args.unarchive else problems(p, ssd, hdd, cfg["min_days"]) + failures
    if lines:
        telegram(cfg, lines)
    return 1 if failures else 0


def positive_gib(text):
    value = float(text)
    if not value > 0:
        raise argparse.ArgumentTypeError(f"{text}: must be a positive number of GiB")
    return value


def parse_args(argv):
    p = argparse.ArgumentParser(description="Move idle torrents SSD -> HDD and delete the idlest "
                                            "from the HDD when the pools fill up. See SPEC.md.")
    what = p.add_mutually_exclusive_group()
    what.add_argument("torrent_id", nargs="?", help="the torrent just added (qBittorrent's %%K): "
                                                    "wait for its metadata first")
    what.add_argument("--fake-add", type=positive_gib, metavar="GIB",
                      help="dry run as if a torrent this big had just been added")
    what.add_argument("--unarchive", type=positive_gib, metavar="GIB",
                      help="move up to this much of the HDD torrents that keep waking the array "
                           "back to the SSD")
    p.add_argument("--dry-run", action="store_true", help="only print the pool numbers and the plan")
    here = os.path.dirname(os.path.abspath(__file__))
    p.add_argument("--config", default=os.path.join(here, "archiver.toml"),
                   help="config file; the log and lock go next to it (default: archiver.toml next to "
                        "this script)")
    args = p.parse_args(argv)
    args.config = os.path.abspath(args.config)
    args.dry_run = args.dry_run or args.fake_add is not None
    return args


def main(argv=None):
    """Logging and the crash net around run(): any exception is logged with its traceback and,
    on a real run, reported."""
    args = parse_args(argv)
    log.setLevel(logging.INFO)
    handlers = [logging.StreamHandler()]
    if not args.dry_run:  # dry runs only print
        handlers.append(logging.handlers.RotatingFileHandler(
            os.path.join(os.path.dirname(args.config), "archiver.log"),
            maxBytes=10_000_000, backupCount=2, encoding="utf-8"))
    for h in handlers:
        h.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        log.addHandler(h)
    cfg = None
    try:
        cfg = load_config(args.config)
        return run(cfg, args)
    except Exception as e:
        log.exception("crashed: %s", e)
        if cfg and not args.dry_run:
            telegram(cfg, [f"crashed ({type(e).__name__}: {e}), see archiver.log"])
        return 1


if __name__ == "__main__":
    sys.exit(main())
