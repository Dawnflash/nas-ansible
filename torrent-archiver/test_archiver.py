"""Planner tests: the scenarios of SPEC.md §10. Run with `python3 -m unittest` in this directory."""

import unittest

from archiver import (DAY, HOT_DAYS, HOUR, GiB, Pool, Torrent, candidates, limit, demand,
                      pick_promotions, placeholder, plan, problems, promotion_budget, score)

NOW = 1_800_000_000
MIN_AGE = 30 * DAY


def t(name, size, done=None, idle=100 * DAY, age=365 * DAY, complete=True, keep=False):
    """A torrent of `size` GiB, `done` GiB downloaded, last active `idle` s ago, added `age` s ago."""
    done = size if done is None else done
    return Torrent(name, name, int(size * GiB), int(done * GiB), NOW - age, NOW - idle, "/x",
                   "stalledUP" if complete else "downloading", complete, keep)


def ssd(free, *torrents):
    return Pool("SSD", "/downloads", 100 * GiB, 1000 * GiB, free * GiB, list(torrents))


def hdd(free, *torrents, size=6144):
    return Pool("HDD", "/hdd/download", 1024 * GiB, size * GiB, free * GiB, list(torrents))


def names(torrents):
    return [t.name for t in torrents]


def room(pool):
    return (limit(pool) - demand(pool)) / GiB


NOTHING_DELETABLE = ("HDD still over by 50.0 GiB, "
                     "nothing else on it is finished, older than 30 days and not tagged keep.")
SSD_FINE = ssd(789, t("W", 650, idle=DAY), t("N", 50, done=0, idle=0, complete=False))
HDD_ROOMY = hdd(9000, t("H", 4000))  # limit 6144, room 2144


def ssd_quota_over():
    """#2: demand 1040 with a new 80 GiB torrent, on disk 960, free 789: limit 1000, over by 40."""
    return ssd(789, t("A", 25, idle=200 * DAY), t("B", 30, idle=150 * DAY), t("C", 10, idle=100 * DAY),
               t("W", 895, idle=DAY), t("NEW", 80, done=0, idle=0, age=0, complete=False))


class Plan(unittest.TestCase):
    def check(self, p, moves=(), deletes=(), skipped=(), report=False):
        self.assertEqual(names(p.moves), list(moves))
        self.assertEqual(names(p.deletes), list(deletes))
        self.assertEqual(names(p.skipped), list(skipped))
        lines = problems(p, SSD_FINE, HDD_ROOMY, 30)
        self.assertEqual(bool(lines), report, lines)
        return lines

    def test_01_nothing_to_do(self):
        self.assertEqual(room(SSD_FINE), 300)
        self.assertEqual(room(HDD_ROOMY), 2144)
        self.check(plan(SSD_FINE, HDD_ROOMY, NOW, MIN_AGE))

    def test_02_quota_overflow(self):
        s = ssd_quota_over()
        self.assertEqual(room(s), -40)
        self.check(plan(s, HDD_ROOMY, NOW, MIN_AGE), moves="AB")

    def test_03_disk_overflow(self):
        s = ssd(150, t("A", 25, idle=200 * DAY), t("B", 30, idle=150 * DAY), t("W", 445, idle=DAY),
                t("NEW", 100, done=0, idle=0, age=0, complete=False))
        self.assertEqual(limit(s) / GiB, 550)
        self.assertEqual(room(s), -50)
        self.check(plan(s, HDD_ROOMY, NOW, MIN_AGE), moves="AB")

    def test_04_hdd_deletes_to_make_room(self):
        h = hdd(9000, t("X", 20, idle=300 * DAY), t("Y", 30, idle=250 * DAY), t("W", 6080, idle=DAY))
        self.assertEqual(room(h), 14)
        self.check(plan(ssd_quota_over(), h, NOW, MIN_AGE), moves="AB", deletes="XY")

    def test_05_restricted_first_fit(self):
        h = hdd(9000, t("X", 6, idle=300 * DAY), t("W", 6134, idle=250 * DAY, age=10 * DAY))
        self.assertEqual(room(h), 4)
        p = plan(ssd_quota_over(), h, NOW, MIN_AGE)
        self.assertEqual(p.ssd_over, 30 * GiB)
        lines = self.check(p, moves="C", deletes="X", report=True)
        self.assertEqual(lines[0], "SSD still over by 30.0 GiB")
        self.assertIn("HDD could only take 10.0 of 55.0 GiB", lines[1])
        self.assertIn("Kept on SSD: A (25.0 GiB), B (30.0 GiB)", lines[2])

    def test_06_nothing_complete_to_move(self):
        s = ssd(789, t("A", 500, done=400, idle=100 * DAY, complete=False),
                t("B", 540, done=500, idle=50 * DAY, complete=False))
        self.assertEqual(room(s), -40)
        p = plan(s, HDD_ROOMY, NOW, MIN_AGE)
        self.assertEqual(p.ssd_over, 40 * GiB)
        self.check(p, report=True)

    def test_07_hdd_quota_shrunk(self):
        h = hdd(9000, *(t(f"H{i}", 500, idle=(100 - i) * DAY) for i in range(10)), size=4096)
        self.assertEqual(room(h), -904)
        self.check(plan(SSD_FINE, h, NOW, MIN_AGE), deletes=["H0", "H1"])

    def test_08_unfinished_old_hdd_torrent_is_skipped(self):
        h = hdd(9000, t("X", 20, done=10, idle=300 * DAY, complete=False), t("Y", 30, idle=250 * DAY),
                t("Z", 15, idle=200 * DAY), t("W", 6065, idle=DAY))
        self.assertEqual(room(h), 14)
        lines = self.check(plan(ssd_quota_over(), h, NOW, MIN_AGE), moves="AB", deletes="YZ",
                           skipped="X", report=True)
        self.assertEqual(lines, ["Old but unfinished, so not deleted from HDD: X (20.0 GiB)"])

    def test_09_min_days_boundary(self):
        for age, deletes in ((30 * DAY, ["E"]), (29.9 * DAY, [])):
            h = hdd(9000, t("E", 20, idle=200 * DAY, age=age), t("W", 6134, idle=DAY, age=age))
            self.assertEqual(room(h), -10)
            self.check(plan(SSD_FINE, h, NOW, MIN_AGE), deletes=deletes, report=not deletes)

    def test_10_hdd_over_everything_young(self):
        h = hdd(9000, t("X", 100, idle=200 * DAY, age=10 * DAY), t("Y", 6094, idle=DAY, age=20 * DAY))
        self.assertEqual(room(h), -50)
        p = plan(SSD_FINE, h, NOW, MIN_AGE)
        self.assertEqual(p.hdd_over, 50 * GiB)
        lines = self.check(p, report=True)
        self.assertEqual(lines, [NOTHING_DELETABLE])

    def test_11_active_beats_old(self):
        s = ssd(789, t("A", 25, idle=HOUR, age=300 * DAY), t("B", 30, idle=40 * DAY, age=20 * DAY),
                t("W", 965, idle=2 * HOUR))
        self.assertEqual(room(s), -20)
        self.check(plan(s, HDD_ROOMY, NOW, MIN_AGE), moves="B")

    def test_12_cold_but_young(self):
        h = hdd(9000, t("X", 30, idle=300 * DAY, age=25 * DAY), t("Y", 25, idle=200 * DAY),
                t("W", 6109, idle=DAY))
        self.assertEqual(room(h), -20)
        self.check(plan(SSD_FINE, h, NOW, MIN_AGE), deletes="Y")

    def test_15_keep_moves_but_is_never_deleted(self):
        s = ssd_quota_over()
        s.torrents[0].keep = True  # A, the coldest on the SSD
        h = hdd(9000, t("X", 20, idle=300 * DAY, keep=True), t("Y", 30, idle=250 * DAY),
                t("Z", 15, idle=200 * DAY), t("W", 6065, idle=DAY))
        self.assertEqual(room(h), 14)
        self.check(plan(s, h, NOW, MIN_AGE), moves="AB", deletes="YZ")

    def test_16_hdd_over_everything_kept(self):
        h = hdd(9000, t("X", 100, idle=200 * DAY, keep=True), t("Y", 6094, idle=DAY, keep=True))
        self.assertEqual(room(h), -50)
        p = plan(SSD_FINE, h, NOW, MIN_AGE)
        self.assertEqual(p.hdd_over, 50 * GiB)
        self.assertEqual(self.check(p, report=True), [NOTHING_DELETABLE])


class Unarchive(unittest.TestCase):
    def test_13_ranking(self):
        s = ssd(789, t("W", 950, idle=DAY))
        h = hdd(9000, t("P", 0.1, idle=2 * HOUR), t("Q", 0.5, idle=HOUR), t("R", 900, idle=600),
                t("S", 0.01, idle=8 * DAY), t("H", 4000))
        self.assertEqual(room(s), 50)
        ranked = candidates(h, NOW)
        self.assertEqual(names(ranked), list("PQR"))
        for torrent, expected in zip(ranked, (0.2, 0.5, 900)):
            self.assertAlmostEqual(score(torrent, NOW) / GiB / HOUR, expected, places=6)
        budget = promotion_budget(s, 1 * GiB, NOW)
        self.assertEqual(budget, 1 * GiB)
        self.assertEqual(names(pick_promotions(ranked, budget)), list("PQ"))

    def test_14_cap_keeps_warm_torrents_on_ssd(self):
        s = ssd(789, t("K1", 10, idle=20 * DAY), t("K2", 20, idle=10 * DAY), t("W", 970, idle=DAY))
        h = hdd(9000, t("C20", 20, idle=HOUR), t("C15", 15, idle=3 * HOUR), t("H", 4000))
        self.assertEqual(room(s), 0)
        ranked = candidates(h, NOW)
        self.assertEqual(names(ranked), ["C20", "C15"])
        budget = promotion_budget(s, 100 * GiB, NOW)
        self.assertEqual(budget, 30 * GiB)
        promotions = pick_promotions(ranked, budget)
        self.assertEqual(names(promotions), ["C20"])
        s.torrents.append(placeholder("(unarchive placeholder)", 20 * GiB, s, NOW))
        p = plan(s, h, NOW, MIN_AGE)
        self.assertEqual(names(p.moves), ["K1", "K2"])
        self.assertTrue(all(NOW - m.last_activity > HOT_DAYS * DAY for m in p.moves))
        self.assertEqual(problems(p, s, h, 30), [])


if __name__ == "__main__":
    unittest.main()
