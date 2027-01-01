#!/usr/bin/env python3
"""End-to-end tests: the real book.py, as its own process, against a fake club on this Mac. Takes 2-3 minutes.

  python3 test_e2e.py                 # all scenarios
  python3 test_e2e.py -v Midnight     # one group, with the scenario texts

Nothing real can be booked: the process is ended at once if it connects to anything but 127.0.0.1, it uses a
made-up token in a temporary Keychain item, and the clipboard is a file. Only the clock, the address (http instead
of https), the Keychain item and the lock folder are replaced; arguments, waiting, threads and requests are real.

The fake club (Club) keeps courts, bookings and a balance, and applies the club's rules itself. After every
scenario finish() checks what must always hold, see there. What the real club answers to a request that is too early
is unknown; "too_early" is made up."""
import base64, contextlib, json, os, plistlib, pty, re, signal, socketserver, subprocess, sys, tempfile, threading, time, unittest
from datetime import date, datetime, timedelta
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent


def child():
    """Runs inside the started process: book.py with another address and clock."""
    def only_local(event, args):
        if event == "socket.connect" and args[1][0] != "127.0.0.1" or event == "socket.getaddrinfo" and args[0] != "127.0.0.1":
            print(f"E2E GUARD: tried to reach {args}", flush=True)
            os._exit(99)
    sys.addaudithook(only_local)
    shift, real = float(os.environ["E2E_SHIFT"]), time.time
    time.time = lambda: real() + shift         # before the import: book.py has it as a default argument
    import http.client
    http.client.HTTPSConnection = http.client.HTTPConnection
    import book

    class Shifted(datetime):
        @classmethod
        def now(cls, tz=None): return cls.fromtimestamp(time.time(), tz)
    book.datetime = Shifted
    book.API, book.KEYCHAIN, book.LOCK_DIR = os.environ["E2E_API"], os.environ["E2E_KEYCHAIN"], Path(os.environ["E2E_LOCKS"])
    sys.argv = ["book.py"] + sys.argv[2:]
    book.main()


if __name__ == "__main__" and sys.argv[1:2] == ["--child"]:
    child()
    sys.exit()

import book as b

DAY = date(2027, 1, 13)
MIDNIGHT = datetime(2026, 12, 30, tzinfo=b.TZ)             # DAY opens for booking
OPEN_DAY = datetime(2027, 1, 5, 12, tzinfo=b.TZ)           # DAY has been open for a while
KEYCHAIN = f"padel-booker-e2e-{os.getpid()}"
EMAIL, PASSWORD = "player@example.com", "s3cret-Passw0rd"
EARLY_OK_S = 0.005         # a request this little before the club's midnight is measuring noise


def make_token(days=100):
    part = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    user = dict(id="1", firstName="Test", lastName="Player", email=EMAIL)
    return ".".join([part({"alg": "none"}), part({"exp": int((OPEN_DAY + timedelta(days=days)).timestamp()), "userObj": user}), "sig"])


TOKEN = make_token()


# --- the fake club ---------------------------------------------------------
class Club:
    """Courts 1-8, free 16:00-22:00 at 430 Kč per half hour unless changed. script: what happens to the next create
    requests per court, in order; without an entry the club just applies its rules:
      busy / dues   refused, nothing booked
      stolen        someone else books that slot just before us
      lost          booked and paid, but the connection drops before the reply
      unpaid        booked, but never paid
      a number      takes that many seconds"""
    OPEN_FROM, OPEN_TO, PRICE = 16 * 60, 22 * 60, 430

    def __init__(self, balance=5000, skew=0.0, work=0.0):
        self.balance = self.start_balance = balance
        self.skew, self.work = skew, work      # skew: club clock minus the Mac's; work: seconds per booking
        self.shift, self.lock = 0.0, threading.Lock()
        self.taken = {n: set() for n in range(1, 9)}       # half hours booked by others
        self.script, self.holds, self.rows, self.next_id = {}, [], [], 100
        self.creates, self.cancels, self.paths, self.wrong = [], [], [], []
        self.on_wallet = self.policy_change = None
        self.valid = {TOKEN}
        club = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version, wbufsize = "HTTP/1.1", -1
            def log_message(self, *a): pass
            def date_time_string(self, timestamp=None): return formatdate(club.now(), usegmt=True)
            def do_OPTIONS(self): self.reply(204, None)
            def do_GET(self): self.answer(None)
            def do_POST(self): self.answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            def reply(self, status, body):
                raw = b"" if body is None else json.dumps(body).encode()
                self.send_response(status); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
            def answer(self, body):
                path = self.path.split("?")[0].strip("/")
                token = (self.headers["Authorization"] or "").removeprefix("Bearer ")
                club.paths.append((path, bool(token)))
                try:
                    self.reply(200, {"success": True, "data": club.handle(path, body, token)})
                except Refuse as e:
                    self.reply(e.args[0], {"success": False, "data": {"error": e.args[1]}})
                except Drop:
                    self.close_connection = True

        class Server(ThreadingHTTPServer):
            request_queue_size = 64            # warm_up() opens many connections at once
            def server_bind(self): socketserver.TCPServer.server_bind(self)     # skip a slow name lookup
            def handle_error(self, *a):
                if not isinstance(sys.exc_info()[1], ConnectionError): club.wrong.append(f"fake club failed: {sys.exc_info()[1]!r}")
        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self): self.server.shutdown(); self.server.server_close()
    def now(self): return time.time() + self.shift + self.skew

    def handle(self, path, body, token):
        if path == "customers/login":
            if (body["email"], body["password"]) != (EMAIL, PASSWORD): raise Refuse(400, "invalid_credentials")
            return {"accessToken": TOKEN}
        if path == f"clubs/policy/list/{b.CLUB}":
            return {"bookingDuration": "60", "bookingAheadSportLimit": {"padel": 14}, "unbookableGapCheck": True,
                    "unbookableGapCheckStartTime": "00:00:00", "unbookableGapCheckEndTime": "23:59:00", "durationGapCheck": False,
                    "fixDurations": [], "bookingCancellationTime": "24",
                    "club": {"clubTimeslotDurations": [{"duration": d} for d in (60, 90, 120)]}, **(self.policy_change or {})}
        if path == "customers/bookings/available-courts":
            with self.lock:
                return [{"id": str(700 + n), "name": f"{n}. Court", "availableSlots": [
                    {"startTime": b.hhmm(m), "price": self.PRICE} for m in sorted(self.free(n, body["date"]))]} for n in self.taken]
        if token not in self.valid: raise Refuse(401, "unauthorized")
        if path == "v2/customers/wallet/self":
            with self.lock: balance = self.balance
            if self.on_wallet: self.on_wallet()
            return {"wallets": [{"id": "w1", "companyId": b.COMPANY, "enable": True, "walletAmount": str(balance)}]}
        if path == "customers/my-activity/bookings":
            with self.lock: return {"rows": [dict(r) for r in self.rows]}
        if path == "v3/customers/bookings/create": return self.create(body)
        if m := re.fullmatch(r"customers/booking/cancel/(\d+)", path): return self.cancel(int(m[1]))
        self.wrong.append(f"unexpected request: {path}")
        raise Refuse(404, "not_found")

    def free(self, n, day):
        """Half hours nobody has. Others' bookings are only on DAY."""
        gone = set(self.taken[n]) if day == DAY.isoformat() else set()
        for r in self.rows:
            if r["courtName"] == f"{n}. Court" and r["date"] == day: gone |= set(range(b.mins(r["startTime"]), b.mins(r["endTime"]), 30))
        return set(range(self.OPEN_FROM, self.OPEN_TO, 30)) - gone

    def create(self, body):
        arrived, c = self.now(), body["courtBooking"]
        n, start, end = c["courtId"] - 700, b.mins(c["startTime"]), b.mins(c["endTime"])
        blocks = set(range(start, end, 30))
        opens = datetime.combine(date.fromisoformat(c["date"]) - timedelta(days=14), datetime.min.time(), b.TZ).timestamp()
        with self.lock:
            self.creates.append((n, c["startTime"], arrived - opens))
            if (c["wallet"], c["walletId"], body["user"][0]["userId"]) != (True, "w1", "1"): self.wrong.append(f"bad request: {body}")
            if arrived < opens - EARLY_OK_S: self.wrong.append(f"sent {opens - arrived:.3f} s before opening")
            if arrived < opens: raise Refuse(400, "too_early")
            act = self.script[n].pop(0) if self.script.get(n) else None
            if act == "busy": raise Refuse(400, "Booking already in progress for this payload")
            if act == "dues": raise Refuse(400, "error.pending_dues_block")
            if act == "stolen": self.taken[n] |= blocks
            if any(h[0] == n and h[1] & blocks for h in self.holds): raise Refuse(400, "Booking already in progress for this payload")
            free = self.free(n, c["date"])
            if not blocks <= free: raise Refuse(400, "court_booked")
            # the gap rule, written differently from book.py on purpose: no lone half hour next to the booking
            if any(x in free and y not in free for x, y in ((start - 30, start - 60), (end, end + 30))):
                self.wrong.append(f"asked for a slot that leaves a short gap: {n} {c['startTime']}")
                raise Refuse(400, "gap")
            price = self.PRICE * len(blocks)
            if price > self.balance: raise Refuse(400, "insufficient_balance")
            hold = (n, blocks); self.holds.append(hold)
        time.sleep(act if isinstance(act, (int, float)) else self.work)
        with self.lock:
            self.holds.remove(hold)
            self.next_id += 1
            self.add(n, c["startTime"], c["endTime"], "unpaid" if act == "unpaid" else "paid", c["date"], self.next_id)
            if act != "unpaid": self.balance -= price
        if act == "lost": raise Drop
        return {"data": {"isBookingConfirmed": act != "unpaid"}}       # nested once more, like the real one

    def add(self, n, start, end, status="paid", day=DAY.isoformat(), id=1):
        self.rows.append(dict(id=id, date=day, clubId=str(b.CLUB), startTime=start + ":00", endTime=end + ":00", courtName=f"{n}. Court", status=status))

    def cancel(self, id):
        with self.lock:
            self.cancels.append(id)
            row = next((r for r in self.rows if r["id"] == id), None)
            if not row or id <= 100: self.wrong.append(f"cancelled a booking that isn't from this run: {id}")
            if not row: raise Refuse(404, "not_found")
            self.rows.remove(row)
            if row["status"] == "paid": self.balance += self.cost(row)
        return None

    def cost(self, row): return (b.mins(row["endTime"]) - b.mins(row["startTime"])) // 30 * self.PRICE


class Refuse(Exception): pass
class Drop(Exception): pass


# --- running book.py -------------------------------------------------------
class Scenario(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(cls.forget_token)
        cls.save_token(TOKEN)

    @staticmethod
    def forget_token(): subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN, "-a", "token"], capture_output=True)
    @staticmethod
    def save_token(token):
        with mock.patch.object(b, "KEYCHAIN", KEYCHAIN): b.store_token(token)
    def saved_token(self):
        with mock.patch.object(b, "KEYCHAIN", KEYCHAIN), contextlib.suppress(b.Stop): return b.load_token()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup); self.tmp = Path(tmp.name)
        self.clip = self.tmp / "clipboard"; self.clip.write_text("")
        (self.tmp / "bin").mkdir()
        for name, line in (("pbpaste", 'cat "$E2E_CLIP"'), ("pbcopy", 'cat > "$E2E_CLIP"')):
            f = self.tmp / "bin" / name; f.write_text(f"#!/bin/sh\n{line}\n"); f.chmod(0o755)
        self.all_output = ""

    def club(self, **k):
        self.c = Club(**k); self.addCleanup(self.c.close); return self.c

    def start(self, *args, now=OPEN_DAY, stdin=subprocess.DEVNULL):
        """Start book.py at this time of its clock (and the club's, apart from its skew)."""
        self.c.shift = now.timestamp() - time.time()
        env = dict(os.environ, E2E_SHIFT=repr(self.c.shift), E2E_API=self.c.url, E2E_KEYCHAIN=KEYCHAIN, E2E_LOCKS=str(self.tmp / "locks"),
                   E2E_CLIP=str(self.clip), PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}", NO_PROXY="*", no_proxy="*")
        # own session: getpass then can't ask in the Terminal the tests run in
        p = subprocess.Popen([sys.executable, "-B", str(HERE / "test_e2e.py"), "--child", *args], cwd=HERE, env=env, stdin=stdin,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        def stop():
            if p.poll() is None: p.kill()
            p.wait(); p.stdout.close()
        self.addCleanup(stop)
        return p

    def read_until(self, p, text, limit=15):
        """Output up to and including text."""
        timer = threading.Timer(limit, p.kill); timer.start(); out = ""
        while text not in out and (ch := p.stdout.read(1)): out += ch
        timer.cancel(); self.all_output += out
        self.assertIn(text, out)
        return out

    def end(self, p, limit=90):
        timer = threading.Timer(limit, p.kill); timer.start()
        out = p.stdout.read(); p.wait(); timer.cancel(); self.all_output += out
        return p.returncode, out

    def go(self, *args, now=OPEN_DAY): return self.end(self.start(*args, now=now))

    def book(self, *args, now=OPEN_DAY, live=True, max_price="1500"):
        return self.go("book", "--date", str(DAY), "--max-price", max_price, *args, *["--live"] * live, now=now)

    def finish(self, got, code, *texts, booked=()):
        """Checks the result, and what must always hold: no rule broken, no wrong booking, the money adds up, no secrets shown.
        booked: (court, start) of the new bookings that should be left."""
        self.assertEqual(got[0], code, got[1])
        for t in texts: self.assertIn(t, got[1])
        self.assertNotIn("Traceback", got[1])
        self.assertEqual(self.c.wrong, [], got[1])
        mine = [r for r in self.c.rows if r["id"] > 100]
        self.assertEqual(sorted((int(r["courtName"][0]), r["startTime"][:5]) for r in mine), sorted(booked), got[1])
        self.assertEqual(self.c.balance, self.c.start_balance - sum(self.c.cost(r) for r in mine if r["status"] == "paid"))
        for secret in (TOKEN, TOKEN.split(".")[1], PASSWORD): self.assertNotIn(secret, self.all_output)

    def asked(self): return [(n, t) for n, t, _ in self.c.creates]


class Account(Scenario):
    def setUp(self): super().setUp(); self.forget_token()

    def log_in(self, password):
        ours, theirs = pty.openpty(); self.addCleanup(os.close, ours); shown = []
        def watch():                   # all the time: getpass waits until the terminal has shown what was typed
            with contextlib.suppress(OSError):
                while part := os.read(ours, 1000): shown.append(part)
        p = self.start("login", stdin=theirs); os.close(theirs)
        watcher = threading.Thread(target=watch, daemon=True); watcher.start()
        self.read_until(p, "email: "); os.write(ours, f"{EMAIL}\n".encode())
        self.read_until(p, "not saved): "); os.write(ours, f"{password}\n".encode())
        got = self.end(p)
        watcher.join(5); typed = b"".join(shown)
        self.assertIn(EMAIL.encode(), typed); self.assertNotIn(password.encode(), typed)
        return got

    def test_login_then_check(self):
        """Log in, then see the balance and bookings. The password isn't shown, the token only goes to the Keychain."""
        self.club(balance=2345).add(3, "19:00", "20:30")
        self.finish(self.log_in(PASSWORD), 0, "Token saved to Keychain, valid until 15 Apr 2027")
        self.assertEqual(self.saved_token(), TOKEN)
        self.finish(self.go("check"), 0, "Balance: 2345 Kč", "2027-01-13 19:00-20:30 3. Court (paid)")

    def test_wrong_password(self):
        """A wrong password stops with a message and saves nothing."""
        self.club()
        self.finish(self.log_in("wrong-one"), 1, "STOPPED: Login refused", "invalid_credentials")
        self.assertIsNone(self.saved_token())

    def test_token_from_clipboard(self):
        """set-token finds the token in a copied cURL command, saves it and clears the clipboard."""
        self.club(); self.clip.write_text(f"curl 'https://x' -H 'Authorization: Bearer {TOKEN}' --compressed")
        self.finish(self.go("set-token"), 0, "Token saved")
        self.assertEqual((self.saved_token(), self.clip.read_text()), (TOKEN, ""))
        self.finish(self.go("set-token"), 1, "STOPPED: No token on the clipboard")

    def test_unusable_tokens(self):
        """No token, one the club no longer accepts, or one that expires before opening: stops before any booking request."""
        self.club()
        self.finish(self.book("--times", "19:00"), 1, "STOPPED: No token in Keychain")
        self.save_token(TOKEN); self.c.valid = set()
        self.finish(self.book("--times", "19:00"), 1, "STOPPED: HTTP 401")
        self.save_token(make_token(days=-7))               # until 29 Dec 12:00, before DAY opens
        self.finish(self.book("--times", "19:00", now=MIDNIGHT - timedelta(hours=13)), 1, "STOPPED: Token expires before booking opens")
        self.assertEqual(self.c.creates, [])


class Free(Scenario):
    def test_only_acceptable_slots_without_login(self):
        """free leaves out slots that would leave a short gap, needs no login and never books."""
        club = self.club(); club.taken = {n: set(range(0, 1440, 30)) for n in club.taken}
        club.taken[7] -= set(range(b.mins("17:00"), b.mins("19:00"), 30))      # 2 h: 90 minutes never fit
        club.taken[2] -= set(range(b.mins("17:00"), b.mins("19:30"), 30))      # 2.5 h: only at either end
        got = self.go("free", "--date", str(DAY), "--from", "17:00", "--to", "18:30")
        self.finish(got, 0, "Open for booking now", "17:00  2 (1290 Kč)", "17:30  -", "18:00  2 (1290 Kč)", "18:30  -")
        self.assertNotIn("WARNING", got[1])
        self.assertFalse(any(token for _, token in club.paths)); self.assertEqual(club.creates, [])

    def test_not_open_yet_and_changed_rules(self):
        """A day beyond 14 days says when it opens; a changed club rule is named."""
        self.club().policy_change = {"bookingCancellationTime": "48"}
        self.finish(self.go("free", "--date", "2027-01-20"), 0, "NOT OPEN YET: opens Wed 06 Jan at 00:00", "cancel hours is now 48, expected 24")


class OpenDay(Scenario):
    """The date can already be booked."""
    def test_dry_run(self):
        """Without --live nothing is booked, only shown."""
        self.club()
        self.finish(self.book("--times", "19:00", "--courts", "7", live=False), 0, "DRY RUN: nothing booked", "19:00-20:30 7. Court 1290 Kč")
        self.assertEqual(self.c.creates, [])

    def test_books_once_even_if_run_twice(self):
        """--live books and pays the first choice with one request. Running it again refuses."""
        self.club()
        self.finish(self.book("--times", "19:00,18:00", "--courts", "7"), 0, "BOOKED: 2027-01-13 19:00-20:30 7. Court (paid)", booked=[(7, "19:00")])
        self.finish(self.book("--times", "19:00,18:00", "--courts", "7"), 1, "You already have a booking that day", booked=[(7, "19:00")])
        self.assertEqual(self.asked(), [(7, "19:00")])

    def test_first_choice_just_taken(self):
        """Someone takes the first choice a moment earlier: the next one in the --slots order is booked."""
        self.club().script = {7: ["stolen"]}
        self.finish(self.book("--slots", "19:00/7,17:00/6,19:00/5"), 0, "court_booked", "BOOKED", booked=[(6, "17:00")])
        self.assertEqual(self.asked(), [(7, "19:00"), (6, "17:00")])

    def test_only_courts(self):
        """With --only-courts it gives up rather than book another court."""
        self.club().script = {7: ["stolen"]}
        self.finish(self.book("--times", "19:00", "--courts", "7", "--only-courts"), 1, "STOPPED: No court booked")
        self.assertEqual(self.asked(), [(7, "19:00")])

    def test_reply_lost_after_booking(self):
        """The booking goes through but the reply is lost: it finds the booking instead of sending a second request."""
        self.club().script = {7: ["lost"]}
        self.finish(self.book("--times", "19:00", "--courts", "7"), 0, "No clear answer", "BOOKED", booked=[(7, "19:00")])
        self.assertEqual(len(self.c.creates), 1)

    def test_booked_but_not_paid(self):
        """A booking that doesn't show as paid: stops, warns, and books nothing else."""
        self.club().script = {7: ["unpaid"]}
        self.finish(self.book("--times", "19:00", "--courts", "7"), 1, "does not show as paid", booked=[(7, "19:00")])
        self.assertEqual(len(self.c.creates), 1)

    def test_money_problems(self):
        """Too little credit or a price above --max-price: no request. Money owed to the club: stops after one."""
        self.club(balance=1000)
        self.finish(self.book("--times", "19:00"), 1, "STOPPED: Top up your balance first")
        self.finish(self.book("--times", "19:00", max_price="1200"), 1, "STOPPED: No free court matches")
        self.assertEqual(self.c.creates, [])
        self.club().script = {n: ["dues"] for n in range(1, 9)}
        self.finish(self.book("--times", "19:00"), 1, "STOPPED: Cannot continue", "pending_dues_block")
        self.assertEqual(len(self.c.creates), 1)


class Midnight(Scenario):
    """Started just before booking opens. At least 12 s is needed to measure the club's clock; otherwise it uses the Mac's."""
    SOON = MIDNIGHT - timedelta(seconds=5)

    def first_arrival(self): return min(t for _, _, t in self.c.creates)

    def test_waits_for_opening(self):
        """Without --parallel: waits, then sends one request right after midnight."""
        self.club()
        self.finish(self.book("--times", "19:00", "--courts", "7", now=self.SOON), 0, "Waiting.", "BOOKED", booked=[(7, "19:00")])
        self.assertEqual(len(self.c.creates), 1)
        self.assertTrue(0 <= self.first_arrival() < 0.15, self.first_arrival())

    def test_background_job_with_club_clock_behind(self):
        """The command in the example plist, with the club's clock 0.2 s behind: measures that, isn't early, and
        ends with one booking although three requests go out (as on 2027-01-01: duplicate and backup refused)."""
        args = plistlib.loads((HERE / "com.padel-booker.example.plist").read_bytes())["ProgramArguments"]
        args = [a.replace("YYYY-MM-DD", str(DAY)) for a in args[args.index("book.py") + 1:]]
        self.assertIn("--live", args)
        club = self.club(skew=-0.2, work=0.12); club.script = {6: ["busy"], 1: ["busy"]}
        got = self.go(*args, now=MIDNIGHT - timedelta(seconds=16))
        self.finish(got, 0, "ms behind ours", "BOOKED: 2027-01-13 17:30-19:00 7. Court (paid)", booked=[(7, "17:30")])
        self.assertEqual([n for n, _ in self.asked()], [7, 1, 7])
        self.assertLess(self.first_arrival(), 0.06); self.assertEqual(club.cancels, [])

    def test_both_booked_with_club_clock_ahead(self):
        """First choice and backup are both booked: keeps the first, cancels the backup, money back. The club's clock is
        0.2 s ahead, and the requests still arrive on time."""
        club = self.club(skew=0.2)
        got = self.book("--slots", "19:00/7,19:00/6", "--parallel", now=MIDNIGHT - timedelta(seconds=16))
        self.finish(got, 0, "ms ahead of ours", "2 booked; keeping 2027-01-13 19:00-20:30 7. Court", "Balance now 3710 Kč", booked=[(7, "19:00")])
        self.assertEqual(len(club.cancels), 1); self.assertNotIn("STILL", got[1])
        self.assertLess(self.first_arrival(), 0.06)

    def test_first_choice_lost_backup_booked(self):
        """Someone else gets the first choice: the backup sent at the same time is kept."""
        self.club().script = {7: ["stolen"]}
        self.finish(self.book("--slots", "19:00/7,19:00/6,19:00/2", "--parallel", now=self.SOON), 0, "BOOKED", booked=[(6, "19:00")])
        self.assertEqual(self.c.cancels, [])

    def test_everything_first_refused(self):
        """First choice and backup are both held by others: goes on to the third option within seconds."""
        self.club().script = {7: ["busy"] * 9, 6: ["busy"] * 9}
        self.finish(self.book("--slots", "19:00/7,19:00/6,19:00/2", "--parallel", now=self.SOON), 0, "BOOKED", booked=[(2, "19:00")])
        self.assertLess([t for n, _, t in self.c.creates if n == 2][0], 2)

    def test_slow_first_choice_wins_late(self):
        """The club takes 6 s over the first choice: meanwhile the third option is booked. When the first turns out to be
        booked too, it is kept and the other one cancelled."""
        club = self.club(); club.script = {7: [6], 6: ["busy"]}
        got = self.book("--slots", "19:00/7,19:00/6,19:00/2", "--parallel", now=self.SOON)
        self.finish(got, 0, "One reply is slow", "2 booked; keeping", booked=[(7, "19:00")])
        self.assertIn((2, "19:00"), self.asked()); self.assertEqual(len(club.cancels), 1)

    def test_reply_lost(self):
        """The first choice is booked but its reply is lost, and the backup is refused: found, nothing extra is left."""
        self.club().script = {7: ["lost"], 6: ["busy"]}
        self.finish(self.book("--slots", "19:00/7,19:00/6", "--parallel", now=self.SOON), 0, "BOOKED", booked=[(7, "19:00")])

    def test_credit_for_one_only(self):
        """Credit for one booking: no backup is sent, so it can't pay twice."""
        self.club(balance=2000)
        self.finish(self.book("--slots", "19:00/7,19:00/6", "--parallel", now=self.SOON), 0, "WARNING: no backup", "BOOKED", booked=[(7, "19:00")])
        self.assertEqual({n for n, _ in self.asked()}, {7})

    def test_top_up_while_waiting(self):
        """Too little credit at the start: warns and waits; topped up before midnight, it books."""
        club = self.club(balance=100)
        def top_up():
            club.on_wallet = None; club.balance = club.start_balance = 2000
        club.on_wallet = top_up                            # right after the first look at the balance
        self.finish(self.book("--times", "19:00", "--courts", "7", now=self.SOON), 0, "BALANCE TOO LOW", "BOOKED", booked=[(7, "19:00")])

    def test_one_job_per_date(self):
        """While a job waits, a second one for the same date is refused, another date isn't. Ending the job frees the date,
        and nothing was booked."""
        self.club(); early = MIDNIGHT - timedelta(minutes=10)
        job = self.start("book", "--date", str(DAY), "--times", "19:00", "--max-price", "1500", "--live", now=early)
        self.read_until(job, "Waiting.")
        self.finish(self.book("--times", "18:00", now=early), 1, "Another run for that date is already active")
        other = self.go("book", "--date", "2027-01-12", "--times", "19:00", "--max-price", "1500", now=early)
        self.finish(other, 0, "DRY RUN")
        job.send_signal(signal.SIGTERM); job.wait(5)
        self.finish(self.book("--times", "18:00", now=early, live=False), 0, "DRY RUN")
        self.assertEqual(self.c.creates, [])


class Guard(Scenario):
    def test_real_club_is_out_of_reach(self):
        """These tests can't reach the real club: the process ends before it connects."""
        self.club(); self.c.url = "http://club.invalid/"
        code, out = self.go("free", "--date", str(DAY))
        self.assertEqual(code, 99); self.assertIn("E2E GUARD", out)


if __name__ == "__main__":
    unittest.main()
