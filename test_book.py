import base64, contextlib, io, json, pathlib, random, subprocess, tempfile, unittest
from unittest import mock
from datetime import date
import book as b

DAY = date(2027, 1, 13)
USER = dict(id="1", firstName="A", lastName="B", email="a@example.com")
ROW = dict(date="2027-01-13", clubId="216927", startTime="19:00:00", endTime="20:30:00", courtName="1", status="paid")
OK = {"isBookingConfirmed": True}
PICKS = [dict(start="19:00", end="20:30", court=n, name=str(n), price=1290) for n in (1, 2, 3)]


class Fake:
    def __init__(self, replies, rows=()):
        self.replies, self.rows, self.sent = list(replies), list(rows), []
    def create(self, body):
        self.sent.append(body["courtBooking"]["courtId"])
        r = self.replies.pop(0)
        if isinstance(r, Exception): raise r
        return r
    free = True
    def courts(self, day):
        return [court(n, ["19:00", "19:30", "20:00"]) for n in (1, 2, 3)] if self.free else []
    def bookings(self):
        r = self.rows.pop(0) if self.rows else []
        if isinstance(r, Exception): raise r
        return r


def run(f, opening=False, picks=PICKS, waits=None):
    return b.attempt(f, DAY, picks, "w", USER, opening, sleep=(waits if waits is not None else []).append)
def court(n, starts): return dict(id=str(n), name=f"{n}. Court", availableSlots=[dict(startTime=s, price=430) for s in starts])


class Attempt(unittest.TestCase):
    def test_success(self):
        f = Fake([OK], [[ROW]]); self.assertEqual(run(f), ROW); self.assertEqual(f.sent, [1])
    def test_already_open_refusal_moves_on(self):
        f = Fake([b.Rejected(400, "x"), OK], [[ROW]]); run(f); self.assertEqual(f.sent, [1, 2])
    def test_opening_single_court_keeps_retrying_with_waits(self):
        f, w = Fake([b.Rejected(400, "early")] * 3 + [OK], [[ROW]]), []
        self.assertEqual(run(f, True, PICKS[:1], w), ROW)
        self.assertEqual(f.sent, [1] * 4); self.assertEqual(w[:3], list(b.RETRY_WAITS[:3]))
    def test_opening_moves_on_after_three_tries(self):
        f = Fake([b.Rejected(400, "x")] * 3 + [OK], [[ROW]]); run(f, True); self.assertEqual(f.sent, [1, 1, 1, 2])
    def test_opening_taken_slot_is_not_retried(self):
        f = Fake([b.Rejected(400, "taken")]); f.free = False
        with self.assertRaises(b.Stop): run(f, True, PICKS[:1])
        self.assertEqual(f.sent, [1])
    def test_opening_single_court_is_capped(self):
        f = Fake([b.Rejected(400, "x")] * 20)
        with self.assertRaises(b.Stop): run(f, True, PICKS[:1])
        self.assertEqual(len(f.sent), b.MAX_ATTEMPTS)
    def test_timeout_that_booked_is_not_repeated(self):
        f = Fake([b.Unknown("t")], [[ROW]]); self.assertEqual(run(f), ROW); self.assertEqual(f.sent, [1])
    def test_late_booking_after_timeout_found_before_next_court(self):
        f = Fake([b.Unknown("t"), b.Rejected(400, "taken")], [[], [ROW]])
        self.assertEqual(run(f), ROW); self.assertEqual(f.sent, [1, 1])
    def test_timeout_and_unreadable_bookings_stops(self):
        f = Fake([b.Unknown("t")], [b.Unknown("t")] * 2)
        with self.assertRaises(b.Stop): run(f)
        self.assertEqual(f.sent, [1])
    def test_stops(self):
        for r in ({"isBookingConfirmed": False}, b.Rejected(401, "x"), b.Rejected(400, "error.pending_dues_block")):
            f = Fake([r])
            with self.assertRaises(b.Stop): run(f)
            self.assertEqual(f.sent, [1])
    def test_unconfirmed_reply_but_paid_is_success(self):
        f = Fake([{}], [[], [ROW]]); self.assertEqual(run(f), ROW); self.assertEqual(f.sent, [1])
    def test_unconfirmed_and_unpaid_stops_without_retry(self):
        f = Fake([{}], [[dict(ROW, status="unpaid")]] * 3)
        with self.assertRaises(b.Stop): run(f)
        self.assertEqual(f.sent, [1])
    def test_attempts_are_capped(self):
        f = Fake([b.Rejected(429, "slow")] * 20)
        with self.assertRaises(b.Stop): run(f)
        self.assertEqual(len(f.sent), b.MAX_ATTEMPTS)


    BUSY = b.Rejected(400, "Booking already in progress for this payload")
    GONE = b.Rejected(400, "court_booked")
    def test_busy_goes_to_next_court_then_comes_back(self):
        f, w = Fake([self.BUSY, self.BUSY, OK], [[], [], [ROW]]), []
        self.assertEqual(run(f, True, PICKS[:2], w), ROW)
        self.assertEqual(f.sent, [1, 2, 1]); self.assertEqual(w[:2], [b.QUICK_WAIT_S] * 2)
    def test_taken_court_is_dropped_at_once(self):
        f = Fake([self.BUSY, self.GONE, self.BUSY, self.GONE])
        with self.assertRaises(b.Stop): run(f, True, PICKS[:2])
        self.assertEqual(f.sent, [1, 2, 1, 1])
    def test_busy_but_actually_ours_is_found_before_next_court(self):
        f = Fake([self.BUSY], [[ROW]]); self.assertEqual(run(f, True), ROW); self.assertEqual(f.sent, [1])
    def test_busy_after_timeout_never_tries_another_court(self):
        f = Fake([b.Unknown("t"), self.BUSY, self.BUSY], [[], [], [ROW]])
        self.assertEqual(run(f, True), ROW); self.assertEqual(set(f.sent), {1})
    def test_refusal_after_timeout_never_books_another_court(self):
        for refusal in (self.GONE, b.Rejected(400, "x")):
            f = Fake([b.Unknown("t"), refusal, OK], [[], [], [ROW]])          # shows up late
            self.assertEqual(run(f, picks=PICKS[:2]), ROW); self.assertEqual(f.sent, [1, 1])
            for rows in ([], [[]] + [[dict(ROW, status="unpaid")]] * 3, [[]] + [b.Unknown("t")] * 3):
                f = Fake([b.Unknown("t"), refusal, OK], rows)
                with self.assertRaises(b.Stop): run(f, picks=PICKS[:2])
                self.assertEqual(f.sent, [1, 1])
    def test_empty_create_reply_still_checks_the_bookings(self):
        f = Fake([None], [[], [ROW]]); self.assertEqual(run(f), ROW); self.assertEqual(f.sent, [1])
    def test_bookings_unreadable_once_is_retried(self):
        f = Fake([self.BUSY, OK], [b.Unknown("t"), [], [ROW]])
        self.assertEqual(run(f, True), ROW); self.assertEqual(f.sent, [1, 2])
    def test_found_but_never_paid_stops(self):
        f = Fake([b.Unknown("t")], [[dict(ROW, status="unpaid")]] * 5)
        with self.assertRaises(b.Stop): run(f)
        self.assertEqual(f.sent, [1])
    def test_endless_busy_is_capped_by_tries_and_time(self):
        f = Fake([self.BUSY] * 50)
        with self.assertRaises(b.Stop): run(f, True)
        self.assertEqual(len(f.sent), b.MAX_ATTEMPTS)
        now, f = [0], Fake([self.BUSY] * 50)
        def clock(): now[0] += 40; return now[0]
        with self.assertRaises(b.Stop): b.attempt(f, DAY, PICKS, "w", USER, True, sleep=lambda s: None, clock=clock)
        self.assertEqual(len(f.sent), 2)


class Burst(unittest.TestCase):
    """Replies are per court, because the requests run in threads."""
    def setUp(self):
        p = mock.patch.object(b, "BURST_GAP_S", 0.002); p.start(); self.addCleanup(p.stop)
        for p in PICKS:                # burst() marks the picks
            for k in ("tried", "open", "accepted"): p.pop(k, None)
    BUSY, GONE = Attempt.BUSY, Attempt.GONE
    TWO = dict(ROW, courtName="2")
    def go(self, one, two, rows=(), balance=3000, picks=PICKS):
        f, lock, replies = Fake([], rows), b.threading.Lock(), {1: list(one), 2: list(two)}
        def create(body):
            n = body["courtBooking"]["courtId"]
            with lock: f.sent.append(n); r = replies[n].pop(0)
            if isinstance(r, Exception): raise r
            return r
        f.create = create; self.f = f
        return b.burst(f, DAY, picks, "w", USER, balance, sleep=lambda s: None)
    def test_first_too_early_second_books_and_backup_taken(self):
        got = self.go([b.Rejected(400, "early"), OK], [self.GONE], [[ROW]])
        self.assertEqual(got[0], [ROW]); self.assertEqual(sorted(self.f.sent), [1, 1, 2])
    def test_both_booked_are_both_reported(self):
        got = self.go([OK, self.BUSY], [OK], [[ROW], [ROW, self.TWO]]); self.assertEqual(got[0], [ROW, self.TWO])
    def test_backup_refused_because_first_booked_is_success(self):
        got = self.go([OK, self.BUSY], [b.Rejected(400, "user_same_time_booking_exists")], [[ROW]]); self.assertEqual(got[0], [ROW])
    def test_nothing_booked_drops_only_taken_courts(self):
        got = self.go([self.BUSY] * 2, [self.GONE]); self.assertEqual(([], [PICKS[2], PICKS[0]], 3, []), got)
    def test_no_answer_is_passed_on_as_unsure(self):
        self.assertEqual(self.go([b.Unknown("t"), self.BUSY], [self.GONE])[3], [PICKS[0]])
    def test_backup_only_if_both_are_affordable_and_on_another_court(self):
        self.go([self.BUSY] * 2, [], balance=2000); self.assertEqual(self.f.sent, [1, 1])
        self.go([self.BUSY] * 2, [], picks=[PICKS[0], dict(PICKS[0], start="19:30")]); self.assertEqual(self.f.sent, [1, 1])
    def test_stops(self):
        bad = [b.Unknown("t")] * 4
        for one, two, rows in (([OK, self.BUSY], [self.GONE], []), ([OK, self.BUSY], [self.GONE], [[dict(ROW, status="unpaid")]] * 4),
                               ([b.Unknown("t"), self.BUSY], [self.BUSY], bad), ([b.Rejected(401, "x")] * 2, [b.Rejected(401, "x")], [])):
            with self.assertRaises(b.Stop): self.go(one, two, rows)
            self.assertEqual(len(self.f.sent), 3)
    def many(self, replies, rows=(), **k):
        self.w, f = [], Fake(replies, rows); picks = [dict(PICKS[0], court=n, name=str(n)) for n in range(1, 9)]
        k["unsure"] = [picks[n - 1] for n in k.get("unsure", ())]; self.u = k["unsure"]
        try: self.got = b.attempt(f, DAY, picks, "w", USER, True, sleep=self.w.append, used=3, **k)
        except b.Stop as e: self.got = str(e)
        return f.sent
    def test_order_is_first_backup_first(self):
        f, sent = Fake([]), []; real = b.threading.Thread
        with mock.patch.object(b.threading, "Thread", lambda target, args, daemon: sent.append(args[1]["court"]) or real(target=target, args=args)):
            f.create = mock.Mock(side_effect=self.BUSY); b.burst(f, DAY, PICKS, "w", USER, 3000, sleep=lambda s: None)
        self.assertEqual(sent, [1, 2, 1])
    def test_clear_refusals_survive_unreadable_bookings(self):
        for bad in (1, 4): self.assertEqual(self.go([self.BUSY] * 2, [self.GONE], [b.Unknown("503")] * bad)[1], [PICKS[2], PICKS[0]])
        self.assertEqual(len(self.many([self.BUSY] * 9, [b.Unknown("503")] * 50)), 7)
    def test_same_court_accepted_twice_waits_for_both(self):
        one, dup = dict(ROW, id="1"), dict(ROW, id="2")
        self.assertEqual(self.go([OK, OK], [self.GONE], [[one], [one, dup]])[0], [one, dup])
        got = self.go([OK, OK], [self.GONE], [[one]] * 4); self.assertEqual((got[0], got[3]), ([one], [PICKS[0]]))
    def test_held_courts_come_back_after_three_others(self):
        picks = [dict(PICKS[0], court=n, name=str(n)) for n in range(1, 8)]
        self.assertEqual([c["court"] for c in self.go([self.BUSY] * 2, [self.BUSY], picks=picks)[1]], [3, 4, 5, 1, 2, 6, 7])
    def test_fallback_is_quick_and_not_pinned(self):
        self.assertEqual(self.many([self.BUSY] * 9), list(range(1, 8))); self.assertEqual(self.w[:4], [b.QUICK_WAIT_S] * 4)
        self.assertEqual(self.many([self.BUSY] * 9, unsure=[1], balance=3000), list(range(1, 8)))
    def test_repeat_tries_on_held_slots_are_spread_out(self):
        picks = [dict(PICKS[0], court=n, name=str(n)) for n in (1, 2, 3)]; w, f = [], Fake([self.BUSY] * 9)
        with self.assertRaises(b.Stop): b.attempt(f, DAY, picks, "w", USER, True, sleep=w.append, used=2, balance=2000)
        self.assertEqual((f.sent, w), ([1, 2, 3, 1, 2, 3, 1, 2], [b.QUICK_WAIT_S] * 3 + [b.HELD_WAIT_S] * 5))
    def test_unsure_stays_put_without_money_for_two(self):
        self.assertEqual(set(self.many([self.BUSY] * 9, unsure=[1], balance=2000)), {1})
    def test_never_more_than_two_unanswered_courts(self):
        self.assertEqual(set(self.many([b.Unknown("t")] * 9, balance=99999)), {1, 2}); self.assertEqual(len(self.u), 2)
    def test_paid_booking_wins_over_unpaid_one(self):
        self.many([], [[dict(ROW, status="unpaid"), self.TWO]], unsure=[1], balance=3000); self.assertEqual(self.got, self.TWO)
    def test_pause_only_if_everything_is_rate_limited(self):
        slow = b.Rejected(429, "slow")
        for one, two, want in (([self.BUSY, slow], [self.BUSY], False), ([slow] * 2, [slow], True)):
            w, q = [], {1: list(one), 2: list(two)}; f = Fake([])
            def create(body): raise q[body["courtBooking"]["courtId"]].pop(0)
            f.create = create; b.burst(f, DAY, PICKS, "w", USER, 3000, sleep=w.append); self.assertEqual(10 in w, want)
    def test_refresh_drops_gone_and_gap_slots(self):
        f = Fake([]); full = ["19:00", "19:30", "20:00"]
        def gone(reply):
            f.courts = reply; g = b.still_offered(f, DAY, PICKS); b.time.sleep(0.03); return g()
        self.assertEqual(gone(lambda d: [court(1, full), court(2, full[:2]), court(3, ["18:30"] + full)]), PICKS[1:])
        self.assertEqual(gone(lambda d: []), PICKS)
        self.assertIsNone(gone(mock.Mock(side_effect=b.Unknown("t")))); self.assertIsNone(gone(lambda d: b.threading.Event().wait(1)))
    def test_refresh_is_applied_when_it_arrives_without_losing_our_place(self):
        picks = [dict(PICKS[0], court=n, name=str(n)) for n in range(1, 7)]; f = Fake([self.BUSY] * 9); n = [0]
        def gone(): n[0] += 1; return [picks[0], picks[2]] if n[0] == 3 else None
        with self.assertRaises(b.Stop): b.attempt(f, DAY, picks, "w", USER, True, sleep=lambda s: None, used=3, balance=3000, gone=gone)
        self.assertEqual(f.sent, [1, 2, 4, 5, 6, 2, 4])
    def test_clear_refusals_do_not_wait_for_the_bookings(self):
        with mock.patch.object(b, "on_day", side_effect=AssertionError("read")):
            self.assertEqual(self.go([self.BUSY] * 2, [self.GONE])[0], [])
            self.assertEqual(len(self.many([self.BUSY] * 2 + [self.GONE] * 9, balance=3000)), 7)
    def test_requests_leave_on_time_and_never_early(self):
        t, f = [], Fake([]); start = b.time.monotonic() + 0.1
        def create(body): t.append(b.time.monotonic() - start); raise self.BUSY
        f.create = create
        with mock.patch.object(b, "BURST_GAP_S", 0.05): b.burst(f, DAY, PICKS, "w", USER, 3000, start=start)
        for got, want in zip(t, (0, 0.05, 0.1)): self.assertTrue(want <= got < want + 0.03, t)
    def test_lead_is_half_the_round_trip_and_capped(self):
        api = b.Api("t"); self.assertEqual(api.lead(), 0)
        for trips, want in (([0.05, 0.03], 0.015), ([0.112, 0.121, 0.036], 0.018), ([2.0], b.MAX_LEAD_S)): api.trips = trips; self.assertAlmostEqual(api.lead(), want)
    def late(self, first, backup, rest, rows, balance=3000):
        """Court 1 = first choice (list of (gate or None, reply)), court 2 = backup, others answer from rest."""
        picks = [dict(PICKS[0], court=n, name=str(n)) for n in range(1, 7)]; f = Fake(rest, rows); lock = b.threading.Lock()
        q = {1: list(first), 2: list(backup)}
        def create(body):
            n = body["courtBooking"]["courtId"]
            with lock:
                f.sent.append(n); gate, r = q[n].pop(0) if q.get(n) else (None, f.replies.pop(0))
            if gate: gate.wait(3)
            if isinstance(r, Exception): raise r
            return r
        f.create = create; return f, picks, b.burst(f, DAY, picks, "w", USER, balance, sleep=lambda s: None)
    def test_slow_reply_does_not_hold_up_the_next_court(self):
        gate, s = b.threading.Event(), b.time.monotonic()
        f, picks, (booked, left, used, unsure) = self.late([(gate, self.BUSY), (None, self.BUSY)], [(None, self.GONE)], [self.BUSY, OK], [[], [], [self.TWO]])
        self.assertLess(b.time.monotonic() - s, 1); self.assertEqual((booked, [c["court"] for c in left], unsure), ([], [3, 4, 5, 1, 6], [picks[0]]))
        got = b.attempt(f, DAY, left, "w", USER, True, sleep=lambda s: None, used=used, unsure=unsure, balance=3000)
        self.assertEqual((got, f.sent[3:]), (self.TWO, [3, 4]))
        gate.set(); b.wait_open(unsure); self.assertEqual(unsure, [])      # refused in the end: no longer in doubt
    def test_late_acceptance_stops_new_requests(self):
        gate = b.threading.Event()
        f, picks, (_, left, used, unsure) = self.late([(gate, OK), (None, self.BUSY)], [(None, self.GONE)], [], [[], [ROW]])
        gate.set(); b.wait_open(unsure); self.assertTrue(unsure[0]["accepted"])
        self.assertEqual(b.attempt(f, DAY, left, "w", USER, True, sleep=lambda s: None, used=used, unsure=unsure, balance=3000), ROW); self.assertEqual(len(f.sent), 3)
    def test_same_time_error_while_first_is_unanswered_waits_for_it(self):
        gate = b.threading.Event(); b.threading.Timer(0.2, gate.set).start()
        _, _, got = self.late([(gate, OK), (None, self.BUSY)], [(None, b.Rejected(400, "user_same_time_booking_exists"))], [], [[ROW]])
        self.assertEqual(got[0], [ROW])
    def test_waits_for_slow_reply_without_money_for_another(self):
        gate = b.threading.Event(); b.threading.Timer(0.2, gate.set).start()
        _, _, got = self.late([(gate, self.BUSY), (None, self.BUSY)], [], [], [[]], balance=2000); self.assertEqual((got[0], got[3]), ([], []))
    def test_unanswered_court_is_not_asked_again(self):
        picks = [dict(PICKS[0], court=n, name=str(n)) for n in (1, 2)]; picks[0]["open"] = 1; f = Fake([self.GONE])
        with mock.patch.object(b, "wait_open", lambda u: None), self.assertRaises(b.Stop):
            b.attempt(f, DAY, [picks[1], picks[0]], "w", USER, True, sleep=lambda s: None, used=3, unsure=[picks[0]], balance=3000)
        self.assertEqual(f.sent, [2])
    def test_late_acceptance_is_clear_once_its_booking_is_there(self):      # as at midnight, 2027-01-01
        def unclear(first, backup, booked, **extra):
            gate = b.threading.Event(); b.threading.Timer(0.3, gate.set).start()
            f, picks, (_, _, _, unsure) = self.late([(gate, first[0]), (None, first[1])], [(None, backup)], [], [[ROW]] * 4)
            b.wait_open(unsure); [c.update(again=False) for c in picks]; picks[0].update(extra)
            return [c["court"] for c in b.still_unclear(picks, booked, unsure)]
        self.assertEqual(unclear([OK, self.BUSY], self.BUSY, [ROW]), [])
        self.assertEqual(unclear([OK, self.BUSY], self.BUSY, [self.TWO]), [1])              # its booking isn't there
        self.assertEqual(unclear([OK, self.BUSY], self.BUSY, [dict(ROW, status="unpaid")]), [1])
        self.assertEqual(unclear([OK, OK], self.BUSY, [ROW]), [1])                          # may be booked twice
        self.assertEqual(unclear([OK, b.Unknown("t")], self.BUSY, [ROW]), [1])
        self.assertEqual(unclear([OK, self.BUSY], b.Unknown("t"), [ROW]), [2])              # the backup may still appear
        self.assertEqual(unclear([OK, self.BUSY], self.BUSY, [ROW], again=True), [1])       # attempt() sent more
    def settle(self, booked, after, error=None, tried=(1, 2)):
        picks = [dict(p, tried=p["court"] in tried) for p in PICKS]; f = Fake([], after); f.cancel = mock.Mock(side_effect=error)
        got = b.settle(f, DAY, picks, booked, sleep=lambda s: None); return got, [c[0][0] for c in f.cancel.call_args_list]
    def test_settle_keeps_first_choice_and_cancels_the_rest(self):
        one, dup, two = dict(ROW, id="11"), dict(ROW, id="12"), dict(self.TWO, id="22")
        self.assertEqual(self.settle([two, one], [[one]]), ([one], ["22"]))
        self.assertEqual(self.settle([one, dup, two], [[one]]), ([one], ["12", "22"]))
        self.assertEqual(self.settle([dict(one, status="unpaid"), two], [[two]]), ([two], ["11"]))
        self.assertEqual(self.settle([one, two], [[one]], b.Unknown("t")), ([one], ["22"]))
        self.assertEqual(len(self.settle([one, two], [[one, two]] * 3, b.Rejected(400, "x"))[0]), 2)
    def test_settle_never_touches_other_bookings_or_the_only_paid_one(self):
        one, two = dict(ROW, id="11"), dict(self.TWO, id="22")
        self.assertEqual(self.settle([one, two], [], tried=(1,))[1], [])
        self.assertEqual(self.settle([one], [])[1], [])
        self.assertEqual(self.settle([dict(one, status="unpaid"), dict(two, status="unpaid")], [])[1], [])
    def test_cancel_is_a_post_to_that_booking(self):
        api, conn = b.Api("t"), mock.Mock(); api.conns = [(b.time.monotonic(), conn)]
        conn.getresponse.return_value = mock.Mock(status=200, read=lambda: b'{"success":true,"data":{}}'); api.cancel("22")
        self.assertEqual(conn.request.call_args[0][:2], ("POST", "/customers/booking/cancel/22"))
    def test_attempt_continues_with_remaining_tries(self):
        f = Fake([self.BUSY] * 20)
        with self.assertRaises(b.Stop): b.attempt(f, DAY, PICKS, "w", USER, True, sleep=lambda s: None, used=3)
        self.assertEqual(len(f.sent), b.MAX_ATTEMPTS - 3)
        f = Fake([], [[ROW]])
        self.assertEqual(b.attempt(f, DAY, PICKS, "w", USER, True, sleep=lambda s: None, used=3, unsure=[PICKS[0]]), ROW); self.assertEqual(f.sent, [])


class Opening(unittest.TestCase):
    """Runs book() against a fake clock around midnight."""
    def go(self, refresh_error=None, burst=None, wallets=None, clock=None):
        opens = b.datetime(2026, 12, 30, tzinfo=b.TZ); now = [opens - b.timedelta(seconds=60)]; ev = []
        class Clock(b.datetime):
            @classmethod
            def now(cls, tz=None): return now[0]
        def sleep(s): now[0] += b.timedelta(seconds=max(s, 0.0005))
        api = mock.Mock(token="t"); api.bookings.return_value = []; api.wallet.return_value = ("w", 5000.0)
        good = [court(1, ["19:00", "19:30", "20:00"])]
        api.courts.side_effect = [good] + ([refresh_error] * 50 if refresh_error else [good])
        if wallets: api.wallet.side_effect = [("w", float(x)) for x in wallets]
        api.lead.return_value = 0.02; api.conns = []; api.trips = [0.036]; api.warm_up.side_effect = lambda: ev.append(("warm", (now[0] - opens).total_seconds()))
        def att(*a, **k): ev.append(("try", (now[0] - opens).total_seconds(), len(a[2]))); return ROW
        a = mock.Mock(date=DAY, times=["19:00"], duration=90, courts=[], only_courts=False, max_price=1500, live=True, parallel=bool(burst), slots=None)
        with mock.patch.object(b, "datetime", Clock), mock.patch.object(b.time, "sleep", sleep), \
             mock.patch.object(b, "claims", return_value={"exp": 1808828903}), \
             mock.patch.object(b, "rule_changes", return_value=[]), mock.patch.object(b, "attempt", att), \
             mock.patch.object(b, "burst", burst), mock.patch.object(b, "club_clock", return_value=clock):
            b.book(api, USER, a)
        return ev
    def test_first_request_follows_the_clubs_clock(self):
        def start(clock):
            got = []; self.go(burst=lambda *a, start, **k: got.append(start - b.time.monotonic()) or ([ROW], [], 3, []), clock=clock); return got[0]
        none = start(None)
        for offset in (0.04, -0.04): self.assertAlmostEqual(none - start((offset, 0.01, 0.036)), offset - 0.01, delta=0.008)
    def test_connects_early_and_tries_just_after_midnight(self):
        (_, w), (_, t, n) = self.go()
        self.assertTrue(-b.WARM_UP_S - 0.1 <= w < 0); self.assertTrue(0 <= t < 0.03, t); self.assertEqual(n, 1)
    def test_parallel_uses_burst_then_falls_back(self):
        self.assertEqual([e[0] for e in self.go(burst=lambda *a, **k: ([ROW, ROW], [], 3, []))], ["warm"])
        self.assertEqual([e[0] for e in self.go(burst=lambda *a, **k: ([], a[2], 3, [a[2][0]]))], ["warm", "try"])
    def test_low_balance_waits_for_a_top_up(self):
        self.assertEqual([e[0] for e in self.go(wallets=[100, 5000])], ["warm", "try"])
        with self.assertRaisesRegex(b.Stop, "Balance too low"): self.go(wallets=[100, 100])
    def test_failed_refresh_does_not_end_the_job(self):
        self.assertEqual(self.go(b.Unknown("t"))[-1][2], 1)


class ClubClock(unittest.TestCase):
    """A simulated club whose clock is off by a known amount, with uneven delays like the real ones."""
    def measure(self, offset, rnd, other=None, until=None, fail=None):
        t, n = [1_800_000_000 + rnd.random()], [0]
        def sleep(s): t[0] += s + rnd.uniform(0, 0.001)
        def ask():
            n[0] += 1
            if n[0] == fail: raise OSError("gone")
            t[0] += 0.018 + rnd.expovariate(1 / 0.002) + rnd.uniform(0.001, 0.004)
            second = int(t[0] + (other if other is not None and n[0] // 2 % 2 else offset))
            t[0] += 0.018 + rnd.expovariate(1 / 0.002) + (0.08 if rnd.random() < 0.4 else 0)
            return second
        got = b.clock_offset(ask, now=lambda: t[0], sleep=sleep, until=until); self.t, self.n = t[0], n[0]; return got
    def test_finds_a_known_difference(self):
        rnd, errors, used = random.Random(1), [], 0
        for _ in range(500):
            true = rnd.uniform(-0.3, 0.3)
            if got := self.measure(true, rnd):
                used += 1; errors.append(abs(got[0] - true)); self.assertLessEqual(errors[-1], got[1] + 0.004); self.assertLess(got[0] - got[1], true + 0.003)     # never early
        errors.sort(); print(f"\nclub clock, simulated: {used}/500 measured, error median {errors[used // 2] * 1000:.1f} ms, 95% {errors[used * 95 // 100] * 1000:.1f} ms, worst {errors[-1] * 1000:.1f} ms")
        self.assertGreater(used, 490); self.assertLess(errors[used * 95 // 100], 0.01)
    def test_gives_up_when_it_cannot_tell(self):
        rnd = random.Random(2)
        self.assertIsNone(self.measure(0, rnd, other=0.2)); self.assertIsNone(self.measure(3, rnd))
        self.assertIsNone(self.measure(0, rnd, fail=1)); self.assertIsNone(self.measure(0, rnd, fail=4))
    def test_stops_in_time(self):
        self.measure(0, random.Random(3), until=1_800_000_006); self.assertLess(self.t, 1_800_000_006); self.assertLessEqual(self.n, 13)


class Send(unittest.TestCase):
    def test_warm_connection_used_once_and_errors_mapped(self):
        for status, raw, want in ((400, b'{"data":{"error":"court_booked"}}', b.Rejected), (502, b"", b.Unknown), (200, b"<html>", b.Unknown)):
            api = b.Api("t"); conn = mock.Mock(); api.conns = [(b.time.monotonic(), conn)]
            conn.getresponse.return_value = mock.Mock(status=status, read=lambda raw=raw: raw)
            with self.assertRaises(want): api.create({})
            self.assertEqual(api.conns, []); self.assertEqual(conn.request.call_args[0][:2], ("POST", "/v3/customers/bookings/create"))
        api = b.Api("t"); conn = mock.Mock(); api.conns = [(b.time.monotonic(), conn)]; conn.getresponse.side_effect = b.http.client.IncompleteRead(b"")
        with self.assertRaises(b.Unknown): api.create({})

    def test_success_without_data(self):
        for raw in (b'{"success":true}', b'{"success":true,"data":null}'):
            api = b.Api("t")
            with mock.patch.object(api, "send", return_value=(200, raw)):
                self.assertIsNone(api.create({})); api.cancel(5)
                for read in (api.wallet, api.bookings, lambda: api.courts(DAY)):
                    with self.assertRaises(b.Unknown): read()

    def test_old_connection_is_not_used(self):
        api, old = b.Api("t"), mock.Mock(); api.conns = [(b.time.monotonic() - b.WARM_MAX_AGE_S - 1, old)]
        with mock.patch.object(b.urllib.request, "urlopen", side_effect=OSError("x")) as u, self.assertRaises(b.Unknown): api.create({})
        old.request.assert_not_called(); u.assert_called_once()
    def test_hanging_warm_up_gives_up_in_time(self):
        api, s = b.Api("t"), b.time.monotonic()
        with mock.patch.object(b.http.client, "HTTPSConnection", return_value=mock.Mock(connect=lambda: b.threading.Event().wait(1))), \
             contextlib.redirect_stdout(io.StringIO()): api.warm_up(limit=0.1)
        self.assertLess(b.time.monotonic() - s, 0.5); self.assertEqual(api.conns, [])


class Free(unittest.TestCase):
    def test_past_date_is_refused(self):
        with self.assertRaises(b.Stop): b.show_free(mock.Mock(date=date(2026, 1, 14)))


class Login(unittest.TestCase):
    TOKEN = "eyJh." + base64.urlsafe_b64encode(json.dumps({"exp": 1808828903, "p": "x" * 300}).encode()).decode().rstrip("=") + ".sig"
    def login(self, reply):
        out = io.StringIO()
        with mock.patch("builtins.input", return_value="a@example.com"), \
             mock.patch("getpass.getpass", return_value="s3cret"), \
             mock.patch.object(b.Api, "call", side_effect=[reply]) as call, \
             mock.patch.object(b, "KEYCHAIN", "padel-booker-selftest"), contextlib.redirect_stdout(out):
            try:
                b.login()
                self.assertEqual(b.load_token(), self.TOKEN)
            finally:
                subprocess.run(["security", "delete-generic-password", "-s", "padel-booker-selftest"], capture_output=True)
        self.assertEqual(call.call_args[0][0], "customers/login")
        self.assertNotIn("s3cret", out.getvalue()); self.assertNotIn(self.TOKEN, out.getvalue())
    def test_saves_token_without_printing_secrets(self): self.login({"accessToken": self.TOKEN})
    def test_bad_password_and_missing_token_stop(self):
        for reply in (b.Rejected(400, "wrong"), {}):
            with self.assertRaises(b.Stop): self.login(reply)


class Lock(unittest.TestCase):
    def test_second_run_for_the_same_date_is_refused(self):
        def main(day):
            with mock.patch("sys.argv", ["book.py", "book", "--date", day, "--times", "19:00", "--max-price", "1"]): b.main()
        def inside(api, user, a):
            seen.append(a.date.isoformat())
            if len(seen) == 1:
                with self.assertRaises(SystemExit): main("2027-01-13")
                main("2027-01-14")
        seen = []
        with tempfile.TemporaryDirectory() as d, mock.patch.object(b, "LOCK_DIR", pathlib.Path(d) / "new" / "dir"), \
             mock.patch.object(b, "load_token", return_value="t"), mock.patch.object(b, "claims", return_value={"userObj": USER}), \
             mock.patch.object(b, "book", inside), contextlib.redirect_stdout(io.StringIO()) as out:
            main("2027-01-13")
        self.assertEqual(seen, ["2027-01-13", "2027-01-14"]); self.assertIn("already active", out.getvalue())


class Upcoming(unittest.TestCase):
    def test_past_starts_dropped_today_only(self):
        now = b.datetime(2027, 1, 13, 18, 30, tzinfo=b.TZ)
        self.assertEqual(b.upcoming(DAY, ["18:00", "18:30", "19:00"], now), ["19:00"])
        self.assertEqual(b.upcoming(date(2027, 1, 14), ["18:00"], now), ["18:00"])


class Rules(unittest.TestCase):
    OK = {"bookingDuration": "60", "bookingAheadSportLimit": {"padel": 14}, "unbookableGapCheck": True,
          "unbookableGapCheckStartTime": "00:00:00", "unbookableGapCheckEndTime": "23:59:00",
          "durationGapCheck": False, "fixDurations": [], "bookingCancellationTime": "24",
          "club": {"clubTimeslotDurations": [{"duration": 60}, {"duration": 90}, {"duration": 120}]}}
    def check(self, reply):
        return b.rule_changes(mock.Mock(call=mock.Mock(side_effect=[reply])))
    def test_unchanged_is_silent(self): self.assertEqual(self.check(self.OK), [])
    def test_changes_are_named(self):
        r = self.check(dict(self.OK, fixDurations=[{"duration": 90}], bookingAheadSportLimit={"padel": 21}))
        self.assertEqual(len(r), 2); self.assertIn("days ahead is now 21", r[0]); self.assertIn("fixed lengths", r[1])
    def test_failure_warns_instead_of_crashing(self):
        for reply in (b.Unknown("t"), None, {}, {"club": None}, {"bookingAheadSportLimit": 14}): self.assertEqual(len(self.check(reply)), 1)


class Slots(unittest.TestCase):
    def test_exact_pairs_in_the_given_order(self):
        free = ["17:00", "17:30", "18:00", "18:30", "19:00", "19:30"]
        found = b.candidates([court(n, free) for n in (6, 7, 8)], ["18:30", "17:00"], 90, [], 1500)
        want = [("18:30", 7), ("17:00", 7), ("18:30", 6)]
        got = b.in_slots(found, b.slot_list("18:30/7, 17:00/7,18:30/6"))
        self.assertEqual([(c["start"], c["court"]) for c in got], want)
        self.assertEqual((b.backup_for(got, 2580), b.backup_for(got, 2579)), (got[1], None))
    def test_bad_input_is_refused(self):
        for s in ("18:30", "18:30/x", "18:15/7", "/7", ""):
            with self.assertRaises(b.argparse.ArgumentTypeError): b.slot_list(s)
        for extra in ([], ["--times", "19:00", "--slots", "19:00/7"], ["--slots", "19:00/7", "--courts", "7"]):
            with mock.patch("sys.argv", ["book.py", "book", "--date", "2027-01-13", "--max-price", "1"] + extra), \
                 contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit): b.main()
    def test_same_court_backup_must_not_overlap_or_leave_a_short_gap(self):
        def backup(start, end, n=1):
            c = dict(PICKS[0], start=start, end=end, court=n); return b.backup_for([PICKS[0], c], 9999) is c
        self.assertTrue(backup("17:30", "19:00")); self.assertTrue(backup("20:30", "22:00")); self.assertTrue(backup("16:30", "18:00"))
        self.assertFalse(backup("18:00", "19:30")); self.assertFalse(backup("19:00", "20:30")); self.assertFalse(backup("17:00", "18:30"))
        self.assertTrue(backup("19:00", "20:30", 2))


class Pick(unittest.TestCase):
    EVE = ["18:00", "18:30", "19:00", "19:30", "20:00", "20:30", "21:00"]
    def test_order_price_and_partial(self):
        cs = [court(1, self.EVE), court(2, self.EVE), court(3, ["19:00", "19:30"])]
        r = b.candidates(cs, ["19:00"], 90, [2], 1500)
        self.assertEqual([(c["court"], c["price"]) for c in r], [(2, 1290), (1, 1290)])
        self.assertEqual(b.candidates(cs, ["19:00"], 90, [], 1000), [])
    def test_preferred_then_cheapest_then_avoid_5(self):
        cs = [court(n, self.EVE) for n in (1, 5, 6, 7)]
        for s in cs[0]["availableSlots"]: s["price"] = 480
        self.assertEqual([c["court"] for c in b.candidates(cs, ["19:00"], 90, [], 1500)], [6, 7, 5, 1])
        self.assertEqual([c["court"] for c in b.candidates(cs, ["19:00"], 90, [7], 1500)], [7, 6, 5, 1])
    def test_only_courts(self):
        cs = [court(1, self.EVE), court(2, self.EVE)]
        self.assertEqual([c["court"] for c in b.candidates(cs, ["19:00"], 90, [2], 1500, True)], [2])
        self.assertEqual(b.candidates(cs, ["19:00"], 90, [7], 1500, True), [])
    def starts(self, free, times, duration=90):
        return [c["start"] for c in b.candidates([court(1, free)], times, duration, [], 9999)]
    def test_gap_before_or_after_is_never_offered(self):
        self.assertEqual(self.starts(self.EVE, ["18:00", "18:30", "19:00", "19:30", "20:00"]), ["18:00", "19:00", "20:00"])
        self.assertEqual(self.starts(["17:00", "17:30", "18:00", "18:30"], ["17:00", "17:30"]), [])   # court 7, 25 Jan
    def test_exact_fit_and_60_min_remainder_are_fine(self):
        self.assertEqual(self.starts(["19:00", "19:30", "20:00"], ["19:00"]), ["19:00"])
        self.assertEqual(self.starts(["17:00", "17:30", "18:00", "18:30"], ["17:00", "17:30", "18:00"], 60), ["17:00", "18:00"])


if __name__ == "__main__":
    unittest.main()
