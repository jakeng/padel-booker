#!/usr/bin/env python3
"""Live test of the club clock measurement in book.py. Books nothing, needs no login. Takes about a minute.

1. Measures the club's clock twice; the results should agree.
2. Measures a server whose clock is known to be right, the same way; that should give about 0.
3. Aims requests at chosen moments around the club's next second, as book.py does for midnight, and looks
   at which second the club saw. Before it: old second. After it: new one."""
import http.client, threading, time
from email.utils import parsedate_to_datetime
import book as b

HOST = b.API.split("/")[2]
AIMS = (-40, -20, 5, 20, 40)           # ms after the club's second; book.py aims for 5
ROUNDS = 6


def show(name, got):
    print(f"{name:<22}" + (f"{got[0] * 1000:+6.1f} ms, give or take {got[1] * 1000:.1f} ms" if got else "  not clear enough"), flush=True)
    return got


def volley(offset):
    """One request per aim, each on its own connection that has been idle for a while, like at midnight."""
    api = b.Api(None)
    api.warm_up()
    conns, lead, seen = [c for _, c in api.conns], api.lead() + b.LEAD_MARGIN_S, {}
    second = int(time.time() + offset) + 3
    first = time.monotonic() + second - offset - lead - time.time()

    def fire(aim, conn):
        b.wait_until(first + aim / 1000, 0.008)
        conn.request("OPTIONS", "/customers/bookings/available-courts",
                     headers={"User-Agent": "padel-booker/1.0", "Origin": "https://" + HOST, "Access-Control-Request-Method": "POST"})
        r = conn.getresponse(); r.read(); conn.close()
        seen[aim] = parsedate_to_datetime(r.getheader("Date")).timestamp() >= second
    threads = [threading.Thread(target=fire, args=x) for x in zip(AIMS, conns)]
    for t in threads: t.start()
    for t in threads: t.join()
    for c in conns[len(AIMS):]: c.close()
    return seen


if __name__ == "__main__":
    print("Clock compared with this Mac:")
    club = show("  club, first", b.club_clock())
    again = show("  club, second", b.club_clock())
    show("  known good server", b.clock_offset(b.asker("www.google.com", "HEAD", "/generate_204")))
    best = again or club
    if not best:
        raise SystemExit("The club's clock couldn't be measured; book.py would use this Mac's clock.")
    rounds = [volley(best[0]) for _ in range(ROUNDS)]
    print("\nRequests aimed at the club's next second:")
    for aim in AIMS:
        got = [r[aim] for r in rounds if aim in r]
        print(f"  {aim:+3d} ms: {sum(got)} of {len(got)} arrived after it")
