#!/usr/bin/env python3
"""Book a court at Padel Powers Smíchov from account credit. Dry run unless --live.

  python3 book.py login          # asks for email + password, stores only the token
  python3 book.py set-token      # alternative: take the token from the clipboard
  python3 book.py check          # token expiry, balance, upcoming bookings
  python3 book.py free --date 2027-01-13 --from 17:00 --to 20:00   # what can be booked
  python3 book.py book --date 2027-01-13 --times 19:00,18:30 --max-price 1500 [--live]
"""
import argparse, base64, fcntl, getpass, http.client, json, re, socket, subprocess, sys, threading, time
import urllib.error, urllib.request
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

API = "https://api.padelos.co/"
CLUB, COMPANY = 216927, 217
AHEAD_DAYS = 14            # club policy: bookingAheadSportLimit.padel
TZ = ZoneInfo("Europe/Prague")
KEYCHAIN = "padel-booker"
LOCK_DIR = Path.home() / "Library/Application Support/padel-booker"   # not the temp folder: macOS cleans that
MIN_BOOKING = 60           # club policy: bookingDuration, minutes
MAX_ATTEMPTS = 10
TIME_LIMIT_S = 90          # start no new booking request after this long
CREATE_TIMEOUT_S = 15      # then treat the answer as unknown and read the bookings
FIRST_TRY_S = 0            # seconds after midnight; never negative (the window must be open)
LEAD_MARGIN_S = 0          # --parallel: send early by the network delay minus this. 0: aim right at midnight, also if the club's clock
                           # can't be measured; if it can, book() allows for the uncertainty
MAX_LEAD_S = 0.04          # never send earlier than this, whatever was measured
SPIN_S = 0.2               # busy-wait this long before the first request: sleeping can wake up late
BURST_GAP_S = 0.05         # --parallel: first choice, backup court, first choice again, this far apart
WARM_UP_S = 3              # connect this long before opening, so requests go straight out
WARM_CONNS = 8             # one per request; each is used once
WARM_MAX_AGE_S = 20        # idle connections worked at this age on 2026-12-30
CLOCK_ROUNDS = 22         # --parallel: compare the club's clock with ours this often, once a second
CLOCK_STOP_S = 6          # and be done this long before opening
CLOCK_MAX_SPREAD_S = 0.03 # a less certain result isn't used
CLOCK_MAX_OFFSET_S = 0.5  # nor a larger difference: then something else is wrong
RETRY_WAITS = (0.5, 1.5, 3, 5) # at opening: waits after a refusal that may mean "too early"
TRIES_PER_COURT = 3        # for those refusals, if there is another option to move on to
QUICK_TRIES = 4            # first tries are close together, later ones spaced out (429)
QUICK_WAIT_S = 0.1         # after "in progress", before the next option (plus the bookings check)
BUSY_WAIT_S = 1            # the same, for later tries
HELD_WAIT_S = 4            # --parallel: when a slot is held for the second time; a hold may still lapse
HELD_AFTER = 3             # after burst(): try this many other options before a held one again
BUSY = "already in progress"   # someone (or an unanswered request of ours) is booking this slot
TAKEN = "court_booked"
AVOID_COURTS = (5,)       # used only if nothing else is as good
# Club settings this script relies on, as of 2026-12-28. A difference only causes a warning.
EXPECTED_RULES = {"minimum length": "60", "days ahead": "14", "lengths": [60, 90, 120], "gap rule": True,
                  "gap rule hours": "00:00:00-23:59:00", "fixed lengths": False, "cancel hours": "24"}
STOP_ERRORS = ("pending_dues_block", "user_same_time_booking_exists")


class Stop(Exception):
    """Do not continue; a human should look."""


class Rejected(Exception):
    """The server clearly refused the request (4xx)."""
    def __init__(self, code, msg):
        super().__init__(f"HTTP {code}: {msg}")
        self.code, self.msg = code, str(msg)


class Unknown(Exception):
    """Timeout / 5xx / unreadable reply: the request may have gone through."""


def want(value, kind):
    """A reply of the wrong shape counts as unreadable."""
    if not isinstance(value, kind):
        raise Unknown(f"unexpected reply: {str(value)[:200]}")
    return value


def log(msg):
    print(f"[{datetime.now(TZ):%H:%M:%S.%f}"[:-3] + f"] {msg}", flush=True)


# --- token ---------------------------------------------------------------
def save_token():
    clip = subprocess.run(["pbpaste"], capture_output=True, text=True).stdout
    m = re.search(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", clip)
    if not m:
        raise Stop("No token on the clipboard. Copy the request as cURL, then retry.")
    store_token(m[0])
    subprocess.run(["pbcopy"], input="", text=True)
    print("Token saved to Keychain; clipboard cleared.")


def login():
    email = input("Padel Powers email: ").strip()
    password = getpass.getpass("Password (not shown, not saved): ")
    try:
        data = Api(None).call("customers/login", {"email": email, "password": password, "type": "normal"})
    except Rejected as e:
        raise Stop(f"Login refused: {e}")
    token = data.get("accessToken") if isinstance(data, dict) else None
    if not token:
        raise Stop("Login worked but returned no token. Use set-token instead.")
    store_token(token)
    print(f"Token saved to Keychain, valid until {datetime.fromtimestamp(claims(token)['exp'], TZ):%d %b %Y}.")


def store_token(token):
    if not re.fullmatch(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", token):
        raise Stop("That does not look like a valid token.")
    claims(token)
    # via stdin, so the token never shows up in the process list
    r = subprocess.run(["security", "-i"], capture_output=True, text=True,
                       input=f"add-generic-password -U -s {KEYCHAIN} -a token -w {token}\n")
    if r.returncode or load_token() != token:
        raise Stop(f"Could not save to Keychain: {r.stderr.strip()}")


def load_token():
    r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN, "-a", "token", "-w"],
                       capture_output=True, text=True)
    if r.returncode:
        raise Stop("No token in Keychain. Run: python3 book.py login")
    return r.stdout.strip()


def claims(token):
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


# --- API -----------------------------------------------------------------
class Api:
    def __init__(self, token):
        self.token, self.conns, self.trips = token, [], []     # trips: measured network round trips, seconds

    def warm_up(self, limit=1.5):
        """Connect early; the next calls use these connections. Sends no request, never takes longer than limit."""
        def connect():
            conn = http.client.HTTPSConnection(API.split("/")[2], timeout=limit)
            try:
                conn.connect()
                self.conns.append((time.monotonic(), conn))
                began = time.monotonic()
                with socket.create_connection(conn.sock.getpeername()[:2], timeout=limit):
                    self.trips.append(time.monotonic() - began)
            except OSError:
                pass
        threads = [threading.Thread(target=connect, daemon=True) for _ in range(WARM_CONNS)]
        for t in threads:
            t.start()
        end = time.monotonic() + limit
        for t in threads:
            t.join(max(0, end - time.monotonic()))
        if not self.conns:
            log("Early connection failed; connecting at opening instead")

    def lead(self):
        """How long before midnight to send, so that the request arrives just after it."""
        return min(MAX_LEAD_S, max(0, min(self.trips, default=0) / 2 - LEAD_MARGIN_S))

    def send(self, path, data, headers, timeout):
        """Returns (status, body)."""
        while True:
            try:
                made, conn = self.conns.pop(0)
            except IndexError:         # none left (burst() calls this from several threads)
                break
            if time.monotonic() - made > WARM_MAX_AGE_S:
                conn.close()
                continue
            try:
                conn.sock.settimeout(timeout)
                conn.request("GET" if data is None else "POST", "/" + path, data, headers)
                r = conn.getresponse()
                return r.status, r.read()
            finally:
                conn.close()
        try:
            with urllib.request.urlopen(urllib.request.Request(API + path, data=data, headers=headers),
                                        timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def call(self, path, body=None, timeout=15):
        headers = {**({"Authorization": f"Bearer {self.token}"} if self.token else {}),
                   "Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": "padel-booker/1.0", "version": "2.4", "x-clubos-channel": "CLUBOS-WEB",
                   "x-clubos-domain": "PADELOSCO", "x-clubos-company": str(COMPANY)}
        try:
            status, raw = self.send(path, None if body is None else json.dumps(body).encode(), headers, timeout)
            if status >= 500 or 300 <= status < 400:
                raise Unknown(f"HTTP {status}")
            if status >= 400:
                try:
                    d = json.loads(raw).get("data")
                    msg = d.get("error", d) if isinstance(d, dict) else d
                except Exception:
                    msg = "unreadable error"
                raise Rejected(status, msg)
            out = json.loads(raw)
        except (OSError, ValueError, http.client.HTTPException) as e:   # network, timeout, bad JSON
            raise Unknown(repr(e)) from e
        if not isinstance(out, dict) or not out.get("success"):
            raise Unknown(f"unexpected reply: {str(out)[:200]}")
        return out.get("data")         # may be missing: a create or cancel still went through

    def wallet(self):
        data = want(self.call(f"v2/customers/wallet/self?clubId={CLUB}&walletId="), dict)
        for w in want(data.get("wallets"), list):
            if str(w.get("companyId")) == str(COMPANY) and not w.get("corporationId") and w.get("enable"):
                return w["id"], float(w["walletAmount"])
        raise Stop("No Padel Powers wallet on this account.")

    def bookings(self):
        data = want(self.call("customers/my-activity/bookings?additionalBookingTypes=bulk"
                              "&excludePast=true&limit=100"), dict)
        return [b for b in want(data.get("rows"), list) if "cancel" not in str(b.get("status")).lower()]

    def courts(self, day):
        return want(self.call("customers/bookings/available-courts", {
            "date": day.isoformat(), "startTime": "00:00", "endTime": "23:59", "clubId": CLUB}), list)

    def cancel(self, booking_id):
        self.call(f"customers/booking/cancel/{int(booking_id)}", {})

    def create(self, body):
        return self.call("v3/customers/bookings/create", body, timeout=CREATE_TIMEOUT_S)


# --- the club's clock --------------------------------------------------------
def clock_bounds(samples):
    """samples: (sent, received, whole second in the reply). Returns (lowest, highest) club clock minus ours.
    The reply was stamped after the trip there and before the trip back; the fastest reply shows how long those take."""
    trip = min(e - s for s, e, _ in samples) / 2
    return max(d - (e - trip) for s, e, d in samples), min(d + 1 - (s + trip) for s, e, d in samples)


def clock_offset(ask, rounds=CLOCK_ROUNDS, now=time.time, sleep=time.sleep, until=None):
    """Club clock minus ours: (offset, spread, fastest round trip) in seconds, or None if it can't be told well enough.
    The club only gives whole seconds, so each request aims for the moment its second changes: the reply
    tells whether it came before or after, which narrows the range. ask(): the second in one reply."""
    samples = []

    def sample():
        sent = now()
        second = ask()
        samples.append((sent, now(), second))

    try:
        sample()
        for _ in range(rounds):
            low, high = clock_bounds(samples)
            trip = min(e - s for s, e, _ in samples)
            shift = (low + high) / 2 + trip / 2
            tick = int(now() + shift + 2 * trip + 0.1) + 1 - shift        # when to send
            if until is not None and tick + 1 > until:
                break
            sleep(max(0, tick - 1.5 * trip - 0.02 - now()))
            sample()                   # a request just before keeps the connection (Wi-Fi) awake
            sleep(max(0, tick - now()))
            sample()
    except (OSError, ValueError, TypeError, http.client.HTTPException):
        if not samples:
            return None
    low, high = clock_bounds(samples)
    offset, spread = (low + high) / 2, abs(high - low) / 2
    if high < low - 0.01 or spread > CLOCK_MAX_SPREAD_S or abs(offset) > CLOCK_MAX_OFFSET_S:
        return None                    # contradictory (several servers?), too vague or implausible
    return offset, spread, min(e - s for s, e, _ in samples)


def asker(host, method="OPTIONS", path="/customers/bookings/available-courts"):
    """ask() for clock_offset(). The default is the harmless check browsers send first: no login, no data."""
    conn = http.client.HTTPSConnection(host, timeout=2)
    conn.connect()

    def ask():
        conn.request(method, path, headers={"User-Agent": "padel-booker/1.0", "Origin": "https://" + host,
                                            "Access-Control-Request-Method": "POST"})
        r = conn.getresponse()
        r.read()
        if r.status == 429:
            raise ValueError("429")
        return parsedate_to_datetime(r.getheader("Date")).timestamp()
    return ask


def club_clock(until=None):
    try:
        return clock_offset(asker(API.split("/")[2]), until=until)
    except (OSError, http.client.HTTPException):
        return None


# --- choosing a slot -------------------------------------------------------
def rule_changes(api):
    """Warnings for club settings that differ from EXPECTED_RULES."""
    try:
        p = api.call(f"clubs/policy/list/{CLUB}")
        ahead = (p.get("bookingAheadSportLimit") or {}).get("padel") or p.get("bookingAheadLimit")
        now = {"minimum length": str(p.get("bookingDuration")), "days ahead": str(ahead),
               "lengths": sorted(int(d["duration"]) for d in p["club"]["clubTimeslotDurations"]),
               "gap rule": p.get("unbookableGapCheck"),
               "gap rule hours": f"{p.get('unbookableGapCheckStartTime')}-{p.get('unbookableGapCheckEndTime')}",
               "fixed lengths": bool(p.get("durationGapCheck") or p.get("fixDurations")),
               "cancel hours": str(p.get("bookingCancellationTime"))}
    except (Unknown, Rejected, AttributeError, KeyError, TypeError, ValueError) as e:
        return [f"could not check the club's booking rules ({e!r})"]
    return [f"club rule changed: {k} is now {now[k]}, expected {v}" for k, v in EXPECTED_RULES.items() if now[k] != v]


def mins(t):
    h, m = t.split(":")[:2]
    return int(h) * 60 + int(m)


def hhmm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def upcoming(day, times, now=None):
    """Drop start times that have already passed today."""
    now = now or datetime.now(TZ)
    return [t for t in times if day != now.date() or mins(t) > now.hour * 60 + now.minute]


def leaves_gap(free, start, end):
    """Club rule unbookableGapCheck: a booking may not leave a free stretch shorter than
    MIN_BOOKING before or after it. Same rule as CourtNow's strandsShortGap."""
    a, z = start, end
    while a - 30 in free:
        a -= 30
    while z in free:
        z += 30
    return 0 < start - a < MIN_BOOKING or 0 < z - end < MIN_BOOKING


def candidates(courts, times, duration, prefer, max_price, only=False):
    """Only slots the club accepts, best first: your time order, preferred courts, cheapest, AVOID_COURTS last on a tie."""
    out = []
    for ti, t in enumerate(times):
        start, end = mins(t), mins(t) + duration
        for c in courts:
            free = {mins(s["startTime"]): s.get("price") for s in c.get("availableSlots") or []}
            need = [free.get(m) for m in range(start, end, 30)]
            if any(p is None for p in need) or sum(need) > max_price:
                continue
            if leaves_gap(free, start, end):
                continue
            num = court_number(c)
            if only and num not in prefer:
                continue
            rank = prefer.index(num) if num in prefer else len(prefer)
            out.append(((ti, rank, sum(need), num in AVOID_COURTS, num), {
                "start": hhmm(start), "end": hhmm(end), "court": int(c["id"]),
                "name": c["name"], "price": sum(need)}))
    return [c for _, c in sorted(out, key=lambda x: x[0])]


def court_number(c):
    return int((re.match(r"\s*(\d+)", c["name"]) or [0, 999])[1])


def in_slots(found, slots):
    """--slots: only these (time, court) pairs, in this order."""
    return sorted((c for c in found if (c["start"], court_number(c)) in slots),
                  key=lambda c: slots.index((c["start"], court_number(c))))


def payload(c, day, wallet_id, user):
    return {"courtBooking": {"wallet": True, "walletId": wallet_id, "courtId": c["court"],
                             "paymentType": "single", "date": day.isoformat(),
                             "startTime": c["start"], "endTime": c["end"], "title": "No Title"},
            "extras": [],
            "user": [{"clubId": str(CLUB), "userId": user["id"], "firstName": user["firstName"],
                      "lastName": user["lastName"], "email": user["email"],
                      "owner": True, "type": "player"}]}


def on_day(api, day):
    return [b for b in api.bookings() if b["date"] == day.isoformat() and str(b["clubId"]) == str(CLUB)]


def describe(b):
    return f"{b['date']} {b['startTime'][:5]}-{b['endTime'][:5]} {b['courtName']} ({b['status']})"


def still_free(api, day, c):
    """After a refusal: is the slot still open (too early?) or has someone taken it?"""
    try:
        courts = api.courts(day)
    except (Unknown, Rejected):
        return True
    free = {mins(s["startTime"]) for x in courts if int(x["id"]) == c["court"]
            for s in x.get("availableSlots") or []}
    return all(m in free for m in range(mins(c["start"]), mins(c["end"]), 30))


def wait_paid(api, day, sleep, start=None):
    """Our booking that day once it shows as paid; else the unpaid one, or None."""
    found = []
    for _ in range(3):
        sleep(1.5)
        try:
            found = [b for b in on_day(api, day) if start in (None, b["startTime"][:5])]
        except (Unknown, Rejected):
            continue
        found.sort(key=lambda b: b["status"] != "paid")     # a paid one counts, whatever else is there
        if found and found[0]["status"] == "paid":
            break
    return found[0] if found else None


def ours(api, day, sleep, unsure=True):
    """Did an earlier request book after all? Stops if none is paid, or if that can't be read while a
    request is unanswered. If all were clearly refused, an unreadable list is no reason to stop."""
    for last in (False, True):
        try:
            found = on_day(api, day)
            break
        except (Unknown, Rejected) as e:
            if last and not unsure:
                log(f"Bookings can't be read ({e}); every request was clearly refused, so carrying on")
                return None
            if last:
                raise Stop(f"Can't tell whether a request went through; bookings can't be read ({e}). Check the app.")
            sleep(1)
    found.sort(key=lambda b: b["status"] != "paid")
    if found and found[0]["status"] != "paid":
        found = [wait_paid(api, day, sleep) or found[0]]
        if found[0]["status"] != "paid":
            raise Stop(f"Booked but does not show as paid: {describe(found[0])}. Check the app now.")
    return found[0] if found else None


def backup_for(picks, balance):
    """Second slot for --parallel: the next option that can be booked next to the first, if the balance covers
    both. On the same court that means no overlap and no short gap between them (gap rule)."""
    first = picks[0]

    def fits(c):
        between = max(mins(c["start"]) - mins(first["end"]), mins(first["start"]) - mins(c["end"]))
        return c["court"] != first["court"] or between == 0 or between >= MIN_BOOKING

    return next((c for c in picks[1:] if fits(c) and first["price"] + c["price"] <= balance), None)


def still_unclear(picks, booked, unsure):
    """Unsure picks that may still add a booking. One is clear when the club accepted exactly one of its requests,
    refused the rest, and that booking is there. After any request by attempt(), all stay unclear."""
    if any(c.get("again") for c in picks):
        return list(unsure)
    there = {(b["startTime"][:5], b["courtName"]) for b in booked if b["status"] == "paid"}
    return [c for c in unsure if not (c.get("once") and (c["start"], c["name"]) in there)]


def settle(api, day, picks, booked, sleep=time.sleep):
    """More than one booked: keep the best paid one, cancel the others. Only touches slots this run tried."""
    rank = {(c["start"], c["name"]): i for i, c in reversed(list(enumerate(picks))) if c.get("tried")}
    key = lambda b: (b["startTime"][:5], b["courtName"])
    mine = sorted((b for b in booked if key(b) in rank and b.get("id")), key=lambda b: rank[key(b)])
    keep = next((b for b in mine if b["status"] == "paid"), None)
    extra = [b for b in mine if b is not keep]
    if not keep or not extra:
        return booked
    log(f"{len(mine)} booked; keeping {describe(keep)}")
    for b in extra:
        log(f"Cancelling {describe(b)}")
        try:
            api.cancel(b["id"])
        except (Unknown, Rejected) as e:
            log(f"Cancel: no clear success ({e}); checking")
    for _ in range(3):                 # the bookings list decides, not the reply
        sleep(1.5)
        try:
            booked = on_day(api, day)
        except (Unknown, Rejected):
            continue
        if not {b["id"] for b in extra} & {b.get("id") for b in booked}:
            break
    return booked


def wait_open(picks):
    """Wait until requests still under way for these picks are answered (they time out by themselves)."""
    end = time.monotonic() + CREATE_TIMEOUT_S + 2
    while any(c.get("open") for c in list(picks)) and time.monotonic() < end:
        time.sleep(0.05)


def wait_until(moment, spin):
    """Sleep, then busy-wait for the last bit. moment: time.monotonic()."""
    while (left := moment - time.monotonic()) > spin:
        time.sleep(left - spin)
    while time.monotonic() < moment:
        pass


def burst(api, day, picks, wallet_id, user, balance, sleep=time.sleep, start=None):
    """--parallel: first choice, backup court, first choice again, without waiting for replies. Can book
    and pay for more than one; see settle(). Sends nothing more itself. Doesn't wait for a slow reply if only
    one court is still in doubt and another can be tried: that court is then in the returned unsure list, and
    leaves it by itself once refused. c["open"]: requests under way; c["accepted"]: the club said yes.
    start: when to send the first one (time.monotonic()); default now.
    Returns (bookings, picks left, tries used, picks that may still turn out to be booked)."""
    first, backup = picks[0], backup_for(picks, balance)
    shots = [first, backup, first] if backup else [first, first]
    courts = [first, backup] if backup else [first]
    replies, unsure, changed = [None] * len(shots), [], threading.Condition()
    for c in courts:
        c.update(tried=True, accepted=False, open=sum(x is c for x in shots))

    def in_doubt(c):
        return any(x is c and not isinstance(e, Rejected) for x, e in zip(shots, replies))

    start = time.monotonic() if start is None else start
    late = [0.0] * len(shots)

    def fire(k, c):
        body, moment = payload(c, day, wallet_id, user), start + k * BURST_GAP_S
        wait_until(moment, SPIN_S if k == 0 else BURST_GAP_S / 2)       # one thread spins at a time
        late[k] = time.monotonic() - moment
        sent = time.monotonic()
        try:
            reply = api.create(body)
        except Exception as e:
            reply = e if isinstance(e, Rejected) else Unknown(repr(e))
        log(f"Request {k + 1} answered after {time.monotonic() - sent:.1f} s: " + (str(reply) if isinstance(reply, Exception) else "accepted"))
        with changed:
            replies[k] = reply
            c["accepted"] = c["accepted"] or not isinstance(reply, Exception)
            mine = [e for x, e in zip(shots, replies) if x is c]
            c["once"] = (not any(e is None or isinstance(e, Unknown) for e in mine)
                         and sum(not isinstance(e, Exception) for e in mine) == 1)
            if not in_doubt(c):        # refused after burst() returned
                unsure[:] = [x for x in unsure if x is not c]
            c["open"] -= 1
            changed.notify_all()

    def move_on():
        """One court unanswered, everything else plainly refused, and money for another option."""
        doubt = [c for c in courts if in_doubt(c)]
        refused = [e for e in replies if e is not None]
        if len(doubt) != 1 or not all(isinstance(e, Rejected) for e in refused):
            return False
        if any(e.code in (401, 403, 429) or any(x in e.msg for x in STOP_ERRORS) for e in refused):
            return False               # may mean that the unanswered one has booked
        return any(c not in courts and doubt[0]["price"] + c["price"] <= balance for c in picks)

    for k, c in enumerate(shots):      # started early; each waits for its own moment
        threading.Thread(target=fire, args=(k, c), daemon=True).start()
    wait_until(start + len(shots) * BURST_GAP_S, 0)
    for k, c in enumerate(shots):
        log(f"Request {k + 1}: {c['start']}-{c['end']} {c['name']} {c['price']:.0f} Kč"
            f" (sent {k * BURST_GAP_S:.2f} s after the first, {late[k] * 1000:.0f} ms late)")
    with changed:
        changed.wait_for(lambda: None not in replies or move_on(), CREATE_TIMEOUT_S + 2)
        early = None in replies and move_on()
        # a reply after this point only changes unsure, open and accepted
        results = [(c, Unknown("no reply in time") if e is None else e) for c, e in zip(shots, replies)]
        unsure += [c for c in courts if any(x is c and isinstance(e, Unknown) for x, e in results)]
    refused = [e for _, e in results if isinstance(e, Rejected)]
    accepted = [c for c, e in results if not isinstance(e, Exception)]     # the same court can be in here twice
    said = lambda c, text: any(x is c and isinstance(e, Rejected) and text in e.msg.lower() for x, e in results)
    held = [c for c in picks if (said(c, BUSY) or c.get("open")) and not said(c, TAKEN)]
    rest = [c for c in picks if not said(c, TAKEN) and not any(c is x for x in held)]
    left = rest[:HELD_AFTER] + held + rest[HELD_AFTER:]
    if early:                          # attempt() reads the bookings before it sends anything
        log("One reply is slow; going on with the next option meanwhile")
        return [], left, len(shots), unsure
    # A clear refusal books nothing, so then don't lose time reading the bookings: that took over 8 s on 2026-12-31.
    maybe = bool(accepted or unsure)
    hint = any(x in e.msg for e in refused for x in STOP_ERRORS)       # says there is a booking after all
    found, read = [], False
    for k in range(0 if not maybe and not hint else 2 if unsure and not accepted else 4):     # attempt() checks again before each request
        if maybe or k:
            sleep(1.5 if maybe else 0.5)
        try:
            found, read = on_day(api, day), True
        except (Unknown, Rejected):
            continue
        if not maybe or len(found) >= max(1, len(accepted)) and all(b["status"] == "paid" for b in found):
            break
    if found and not any(b["status"] == "paid" for b in found):
        raise Stop("Booked but not paid: " + "; ".join(map(describe, found)) + ". Check the app now.")
    if found:
        if len(found) < len(accepted):         # another accepted one may still show up
            unsure += [] if unsure else accepted[:1]
        return found, [], len(shots), unsure
    if accepted:
        raise Stop("A booking was accepted but can't be seen as paid. Check the app now.")
    if not read and unsure:
        raise Stop("Can't tell whether a request went through; bookings can't be read. Check the app.")
    for e in refused:                  # only now: these can also mean that our other request booked
        if e.code in (401, 403) or any(x in e.msg for x in STOP_ERRORS):
            raise Stop(f"Cannot continue: {e}")
    if len(refused) == len(shots) and all(e.code == 429 for e in refused):
        sleep(10)
    return [], left, len(shots), unsure


def still_offered(api, day, picks):
    """Which picks are still free and keep to the gap rule? Reads in the background; the returned function
    gives the list of picks that aren't, or None while it isn't known (yet)."""
    out = []

    def read():
        try:
            courts = api.courts(day)
            for c in picks:
                length = mins(c["end"]) - mins(c["start"])
                if any(x["court"] == c["court"] for x in candidates(courts, [c["start"]], length, [], float("inf"))):
                    out.append(c)
            out.append(None)           # finished
        except Exception as e:
            log(f"Could not refresh the courts ({e!r})")

    threading.Thread(target=read, daemon=True).start()
    return lambda: [c for c in picks if not any(c is x for x in out)] if out and out[-1] is None else None


def attempt(api, day, picks, wallet_id, user, opening=False, sleep=time.sleep, clock=time.monotonic,
            used=0, unsure=None, balance=None, gone=None):
    """Try picks until one is booked. One request at a time; bookings are read before the next
    request whenever an earlier one might have gone through.
    used: tries already made by burst(). unsure: picks whose request had no clear answer; added to here.
    balance: only with --parallel. Then an unanswered request doesn't tie us to its court: another one may
    be tried if the balance covers both, because settle() cancels the extra booking.
    gone: from still_offered(); options are dropped as soon as it knows."""
    pool, i, tries, n = list(picks), 0, {}, used - 1
    unsure = [] if unsure is None else unsure

    def allowed(c):
        others = [x for x in list(unsure) if x is not c]
        return not c.get("open") and len(others) <= 1 and sum(x["price"] for x in others) + c["price"] <= balance

    def drop(k):
        """Give up on a refused pick. Without --parallel nothing cancels an extra booking, so if an unanswered
        request may be what took the slot, never go on to another court."""
        if unsure and balance is None:
            found = wait_paid(api, day, sleep)      # a new booking takes about 2 s to show up
            if found and found["status"] == "paid":
                return found
            raise Stop("Refused, but an earlier request had no clear answer and may have booked. Check the app"
                       + (f": {describe(found)}." if found else "."))
        pool.pop(k)

    check_first, seen_held = False, set()
    began = clock()
    for n in range(used, MAX_ATTEMPTS):
        if gone and (lost := gone()) is not None:
            log(f"Court list refreshed: {len(lost)} options gone")
            at = pool[i % len(pool):] + pool[:i % len(pool)] if pool else []     # keep our place in the list
            pool, i, gone = [c for c in at if not any(c is x for x in lost)], 0, None
        if not pool or clock() - began > TIME_LIMIT_S:
            break
        if (unsure or check_first) and (found := ours(api, day, sleep, bool(unsure))):
            return found
        check_first = False
        i %= len(pool)
        if unsure and balance is not None:
            if not any(map(allowed, pool)):
                wait_open(unsure)      # nothing else may be sent before that reply
                if unsure and (found := ours(api, day, sleep)):
                    return found
            if any(x.get("accepted") for x in list(unsure)):
                if (found := wait_paid(api, day, sleep)) and found["status"] == "paid":
                    return found
                raise Stop("A booking was accepted but can't be seen as paid. Check the app now.")
            i = next((k % len(pool) for k in range(i, i + len(pool)) if allowed(pool[k % len(pool)])), None)
            if i is None:
                break
        c = pool[i]
        c["tried"] = c["again"] = True
        log(f"Attempt {n + 1}: {c['start']}-{c['end']} {c['name']} {c['price']:.0f} Kč")
        try:
            r = api.create(payload(c, day, wallet_id, user))
        except Unknown as e:
            log(f"No clear answer ({e}); checking your bookings before anything else")
            if not any(x is c for x in unsure):
                unsure.append(c)
            if balance is None:
                sleep(5)
            else:
                i += 1
                sleep(BUSY_WAIT_S)
            continue
        except Rejected as e:
            log(f"Refused: {e}")
            if e.code in (401, 403) or any(s in e.msg for s in STOP_ERRORS):
                wait_open(unsure)      # it can mean that an unanswered request has booked
                if unsure and balance is not None and (found := ours(api, day, sleep)):
                    return found
                raise Stop(f"Cannot continue: {e}")
            if e.code == 429:
                sleep(10)
            elif BUSY in e.msg.lower():
                check_first = balance is None      # with --parallel a clear refusal needs no check
                if unsure and balance is None:     # may be our own request: don't touch another court
                    sleep(3)
                else:                  # held by someone else: next option, come back to this one later
                    i += 1
                    again = balance is not None and id(c) in seen_held
                    seen_held.add(id(c))
                    sleep(HELD_WAIT_S if again else QUICK_WAIT_S if n - used < QUICK_TRIES else BUSY_WAIT_S)
            elif TAKEN in e.msg:
                if found := drop(i):
                    return found
            else:
                k = tries[id(c)] = tries.get(id(c), 0) + 1
                if opening and (len(pool) == 1 or k < TRIES_PER_COURT) and still_free(api, day, c):
                    wait = RETRY_WAITS[min(k, len(RETRY_WAITS)) - 1]
                    log(f"Slot still free, maybe too early; retrying in {wait} s")
                    sleep(wait)
                else:
                    if found := drop(i):
                        return found
                    sleep(BUSY_WAIT_S)
            continue
        # The first real booking (2026-12-28) was paid although isBookingConfirmed was not
        # true in the reply, so the bookings list decides. Never send another create here.
        r = r if isinstance(r, dict) else {}
        confirmed = r.get("isBookingConfirmed") is True
        found = wait_paid(api, day, sleep, c["start"])
        if found and found["status"] == "paid":
            return found
        if not confirmed:
            log(f"Reply fields: {sorted(r)}; isBookingConfirmed={r.get('isBookingConfirmed')!r}")
            raise Stop("Booking was created but does not show as paid. Check the app now.")
        return found or {"date": day.isoformat(), "startTime": c["start"], "endTime": c["end"],
                         "courtName": c["name"], "status": "confirmed by server"}
    wait_open(unsure)
    if unsure or check_first:
        sleep(3)
        if found := ours(api, day, sleep, bool(unsure)):
            return found
    if unsure:
        raise Stop("Nothing confirmed, but one request had no clear answer. Check the app.")
    raise Stop("No court booked: every option was refused." if not pool else
               f"No court booked after {min(n + 1, MAX_ATTEMPTS)} tries; giving up.")


# --- commands ----------------------------------------------------------------
def check(api, user):
    exp = datetime.fromtimestamp(claims(api.token)["exp"], TZ)
    _, balance = api.wallet()
    print(f"Token valid until {exp:%d %b %Y %H:%M}\nBalance: {balance:.0f} Kč\nUpcoming:")
    for b in api.bookings():
        print("  " + describe(b))


def show_free(a):
    if a.date < datetime.now(TZ).date():
        raise Stop(f"{a.date} is in the past. Check the year.")
    times = [hhmm(m) for m in range(mins(a.start), mins(a.end) + 1, 30)]
    api = Api(None)
    for w in rule_changes(api):
        print(f"WARNING: {w}")
    found = candidates(api.courts(a.date), upcoming(a.date, times), a.duration, [], float("inf"))
    opens = a.date - timedelta(days=AHEAD_DAYS)
    print(f"{a.date:%A %d %b %Y}, {a.duration} min, start times {a.start}-{a.end}")
    print("Open for booking now" if opens <= datetime.now(TZ).date() else f"NOT OPEN YET: opens {opens:%a %d %b} at 00:00")
    for t in times:
        row = [f"{c['name'].split('.')[0]} ({c['price']:.0f} Kč)" for c in found if c["start"] == t]
        print(f"  {t}  " + (", ".join(row) or "-"))


def book(api, user, a):
    opens = datetime.combine(a.date - timedelta(days=AHEAD_DAYS), datetime.min.time(), TZ)
    now = datetime.now(TZ)
    if a.date < now.date():
        raise Stop("That date is in the past.")
    if datetime.fromtimestamp(claims(api.token)["exp"], TZ) < max(opens, now) + timedelta(hours=1):
        raise Stop("Token expires before booking opens. Run: python3 book.py login")
    log(f"{a.date:%A %d %b %Y}; booking opens {opens:%a %d %b %H:%M}")

    def prepare():
        existing = on_day(api, a.date)
        if existing:
            raise Stop(f"You already have a booking that day: {describe(existing[0])}")
        wallet_id, balance = api.wallet()
        found = candidates(api.courts(a.date), upcoming(a.date, a.times), a.duration, a.courts, a.max_price, a.only_courts)
        if a.slots:
            found = in_slots(found, a.slots)
        picks = [c for c in found if c["price"] <= balance]
        log(f"Balance {balance:.0f} Kč; {len(found)} matching options, {len(picks)} affordable")
        for c in (picks or found)[:MAX_ATTEMPTS]:
            log(f"  {c['start']}-{c['end']} {c['name']} {c['price']:.0f} Kč")
        if a.parallel and picks:
            c = backup_for(picks, balance)
            log(f"Backup: {c['start']}-{c['end']} {c['name']} {c['price']:.0f} Kč; cancelled again if both are booked" if c
                else "WARNING: no backup: balance doesn't cover two, or no other option fits")
        return wallet_id, found, picks, balance

    for w in rule_changes(api):
        log(f"WARNING: {w}")
    for b in api.bookings():
        if b["status"] == "unpaid":
            log(f"WARNING: unpaid, may block new bookings: {describe(b)}")
    wallet_id, found, picks, balance = prepare()
    if not a.live:
        log("DRY RUN: nothing booked. Add --live to book.")
        return
    opening = now < opens
    if not picks and not (opening and found):
        raise Stop("Top up your balance first." if found else "No free court matches.")
    if not picks:
        log(f"WARNING: BALANCE TOO LOW. Top up to at least {min(c['price'] for c in found):.0f} Kč before "
            f"{opens - timedelta(minutes=1):%a %d %b %H:%M}, or nothing will be booked. Checked again then.")
    if opening:
        log("Waiting. Keep this window open and the Mac awake.")
        while (left := (opens - datetime.now(TZ)).total_seconds()) > 45:
            time.sleep(min(left - 45, 30))
        while True:
            try:
                wallet_id, found, picks, balance = prepare()  # refresh just before opening
                break
            except (Unknown, Rejected) as e:
                log(f"Could not refresh ({e})")
                if (opens - datetime.now(TZ)).total_seconds() < 25:
                    log("Using the options found earlier")
                    break
                time.sleep(2)
        if not picks:
            raise Stop("Balance too low; nothing booked." if found else "No matching court left.")
        offset = 0
        if a.parallel:
            if measured := club_clock(opens.timestamp() - CLOCK_STOP_S):
                offset = measured[0] - measured[1]     # the late edge: too early is refused, 5 ms late hardly matters
                api.trips.append(measured[2])      # if Wi-Fi stalls during warm_up(), all its trips are too long
                log(f"The club's clock is {abs(measured[0]) * 1000:.0f} ms {'ahead of' if measured[0] > 0 else 'behind'} ours"
                    f" (give or take {measured[1] * 1000:.0f} ms); aiming just after its midnight")
            else:
                log("The club's clock couldn't be measured well enough; using ours")
        while (left := (opens - datetime.now(TZ)).total_seconds()) > WARM_UP_S:
            time.sleep(min(left - WARM_UP_S, 0.5))
        api.warm_up()
        if a.parallel:                 # burst() waits for the exact moment itself
            lead = api.lead()
            start = time.monotonic() + (opens - datetime.now(TZ)).total_seconds() + FIRST_TRY_S - lead - offset
            log(f"{len(api.conns)} connections ready, round trip {min(api.trips, default=0) * 1000:.0f} ms; sending "
                f"{(lead + offset) * 1000:+.0f} ms before midnight on our clock, to arrive at opening time")
        while not a.parallel and (left := (opens - datetime.now(TZ)).total_seconds() + FIRST_TRY_S) > 0:
            time.sleep(min(left / 2, 0.5) if left > 0.005 else 0)   # halving avoids oversleeping
    if not (opening and a.parallel):
        log("BOOKED: " + describe(attempt(api, a.date, picks, wallet_id, user, opening)))
        return
    booked, left, used, unsure = burst(api, a.date, picks, wallet_id, user, balance, start=start)
    if not booked:
        booked = [attempt(api, a.date, left, wallet_id, user, opening, used=used, unsure=unsure, balance=balance,
                          gone=still_offered(api, a.date, left))]
    wait_open(unsure)
    unsure = still_unclear(picks, booked, unsure)
    if unsure:                         # another request may have booked a second court meanwhile
        for _ in range(4):
            time.sleep(3)
            try:
                booked = on_day(api, a.date) or booked
            except (Unknown, Rejected):
                continue
            if len(booked) > 1:
                break
        if len(booked) == 1:
            log("WARNING: a second booking may still appear (one request wasn't clearly answered). Check the app.")
    if len(booked) > 1:
        booked = settle(api, a.date, picks, booked)
        try:
            log(f"Balance now {api.wallet()[1]:.0f} Kč")
        except (Unknown, Rejected, Stop):
            pass
    for b in booked:
        log("BOOKED: " + describe(b))
    if len(booked) > 1:
        log(f"WARNING: STILL {len(booked)} BOOKINGS. Cancel the ones you don't want in the app, at least 24 h before.")


def time_list(s):
    out = [t.strip() for t in s.split(",")]
    if not all(re.fullmatch(r"([01]\d|2[0-3]):(00|30)", t) for t in out):
        raise argparse.ArgumentTypeError("use HH:00 or HH:30, e.g. 19:00,18:30")
    return out


def slot_list(s):
    out = []
    for part in s.split(","):
        t, _, n = part.strip().partition("/")
        if not n.isdigit():
            raise argparse.ArgumentTypeError("use time/court, e.g. 18:30/7,17:00/7,18:30/6")
        out.append((time_list(t)[0], int(n)))
    return out


def one_time(s):
    return time_list(s)[0]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    sub.add_parser("set-token")
    sub.add_parser("check")
    f = sub.add_parser("free")
    f.add_argument("--date", type=date.fromisoformat, required=True)
    f.add_argument("--from", dest="start", type=one_time, default="07:00", help="earliest start")
    f.add_argument("--to", dest="end", type=one_time, default="22:00", help="latest start")
    f.add_argument("--duration", type=int, choices=(60, 90, 120), default=90)
    b = sub.add_parser("book")
    b.add_argument("--date", type=date.fromisoformat, required=True)
    when = b.add_mutually_exclusive_group(required=True)
    when.add_argument("--times", type=time_list, help="start times, best first")
    when.add_argument("--slots", type=slot_list, help="exact time/court pairs, best first, e.g. 18:30/7,17:00/7,18:30/6")
    b.add_argument("--duration", type=int, choices=(60, 90, 120), default=90)
    b.add_argument("--courts", type=lambda s: [int(x) for x in s.split(",")], default=[],
                   help="preferred court numbers, best first; then the cheapest other court")
    b.add_argument("--only-courts", action="store_true", help="never book a court not in --courts")
    b.add_argument("--max-price", type=float, required=True, help="Kč for the whole booking")
    b.add_argument("--parallel", action="store_true",
                   help="at opening, also try a backup slot at once; if both are booked, cancel the backup")
    b.add_argument("--live", action="store_true", help="really book and pay")
    a = p.parse_args()
    if a.cmd == "book" and a.only_courts and not a.courts:
        p.error("--only-courts needs --courts")
    if a.cmd == "book" and a.slots:
        if a.courts:
            p.error("--slots already names the courts; leave out --courts")
        a.times = list(dict.fromkeys(t for t, _ in a.slots))
    try:
        if a.cmd == "login":
            return login()
        if a.cmd == "set-token":
            return save_token()
        if a.cmd == "free":
            return show_free(a)
        api = Api(load_token())
        user = claims(api.token)["userObj"]
        if a.cmd == "check":
            return check(api, user)
        LOCK_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOCK_DIR / f"{a.date}.lock", "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Stop("Another run for that date is already active.")
            book(api, user, a)
    except (Stop, Rejected, Unknown, EOFError) as e:
        log(f"STOPPED: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
