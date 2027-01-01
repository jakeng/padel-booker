# padel-booker

Books a court at Padel Powers Smíchov and pays from account credit. macOS, Python 3.12, no dependencies.
**Nothing is booked unless you add `--live`.**

Personal project, not connected to Padel Powers or PadelOS. It uses their undocumented API, which can change
without notice.

| File | What it is |
|---|---|
| `book.py` | The whole script |
| `test_book.py` | Tests: `python3 test_book.py`. They book nothing and need no network (macOS only: they use a temporary Keychain item) |
| `test_e2e.py` | End-to-end tests: `python3 test_e2e.py` (2-3 minutes; `-v` shows each scenario). They run the real script against a fake club on your Mac and can't reach the real one |
| `check_clock.py` | Live test of how accurately the club's clock is measured: `python3 check_clock.py`. Books nothing, needs no login |
| `com.padel-booker.example.plist` | Template for a background job |

## Setup

```bash
git clone git@github.com:jakeng/padel-booker.git && cd padel-booker
python3 book.py login    # asks for email + password; only the token is saved (macOS Keychain)
python3 book.py check    # token expiry, balance, upcoming bookings
```

The token lasts about 120 days. If `login` doesn't work for you, copy any `api.padelos.co` request
as cURL from the browser's Network tab and run `python3 book.py set-token`.

## See what's free

```bash
python3 book.py free --date 2027-01-25 --from 17:00 --to 20:00    # add --duration 60 or 120 if needed
```

It lists only slots the club accepts: a booking can't leave less than 60 free minutes before or after it
on the same court, so some free-looking times are left out. No login needed.

## Book

```bash
# Dry run: shows matching courts and prices
python3 book.py book --date 2027-01-13 --times 19:00,18:00,20:00 --max-price 1500

# For real: waits until booking opens, then books
caffeinate -i python3 book.py book --date 2027-01-13 --times 19:00,18:00,20:00 --max-price 1500 --live
```

| Option | Meaning |
|---|---|
| `--date` | Day you want to play |
| `--times` | Start times, best first (`HH:00` or `HH:30`) |
| `--slots` | Instead of `--times` and `--courts`: exact time/court pairs, best first, e.g. `18:30/7,17:00/7,18:30/6` |
| `--duration` | `60`, `90` (default) or `120` minutes |
| `--max-price` | Most you'll pay for the whole booking, in Kč |
| `--courts` | Preferred court numbers, best first; then the cheapest other court (court 5 last on a tie) |
| `--only-courts` | Never book a court that isn't in `--courts` |
| `--parallel` | At midnight, also try a backup slot at once (see below) |
| `--live` | Really book and pay |

Booking opens at 00:00, 14 days ahead: Wednesday 13 January opens at midnight as Tuesday 29 December
ends. The script connects 3 s early and first tries right at midnight. If the date is already open, `--live`
books straight away.

If a slot is "already in progress" (someone is booking it), it moves to your next option at once and comes
back later; a slot that's gone is dropped. It stops after 10 tries or about 90 s. Give it several times or
courts: popular slots can go within seconds.

### `--parallel`

About 40 s before midnight the script measures the club's clock with a few harmless requests and aims for the club's
midnight, not the Mac's (if that fails, it uses the Mac's). Requests are timed to arrive right then: your first choice, a backup and your first choice again, 0.05 s apart, without
waiting for replies. If more than one gets booked, it keeps the one highest on your list and cancels the rest,
which refunds them to your balance. If one court is slow to answer, it goes on with the next option meanwhile.

- The backup is the next option on another court, or on the same court if the times don't overlap (or leave a
  gap under 60 minutes).
- **You need enough balance for two bookings.** Otherwise there is no backup, and it waits for slow replies.
- If the log says `STILL 2 BOOKINGS`, cancel one in the app.
- Don't book the same slots by hand around midnight: the script could mistake yours for its own.

## Run it in the background

A background job keeps waiting after you close Terminal. Each one has a file named
`com.padel-booker.<date you play>.plist` holding the booking options. To make a new one, copy
`com.padel-booker.example.plist`, replace `YYYY-MM-DD` and both `/path/to/…` paths everywhere in it, and check the
times, courts and maximum price. Git ignores these files and their logs. Keep them out of
`~/Library/LaunchAgents`, or they would run at every login.

```bash
cd path/to/padel-booker
D=2027-01-13    # the day you play

launchctl bootstrap gui/$(id -u) "$PWD/com.padel-booker.$D.plist"   # start: this is a live booking
pgrep -fl "book.py book"                                            # still waiting?
cat $D.log                                                          # result: BOOKED or STOPPED
launchctl bootout gui/$(id -u)/com.padel-booker.$D                  # cancel the job
```

Cancelling the job doesn't cancel a court that's already booked; do that in the app.
A waiting job keeps the version of `book.py` it started with, so cancel and start it again after a change.

**At midnight the Mac must be plugged in, online, logged in and have its lid open.** The job stops it
going to sleep by itself, and lets it sleep again once finished. The screen can be off or locked. Closing
the lid earlier in the day only pauses the job; restarting or logging out ends it.

## Before a live run

- Have enough credit for the whole booking. The script never pays by card.
- Settle unpaid bookings: the club can block new ones while money is owed.
- The script won't book if you already have a Smíchov booking that day.

Cancel in the app at least 24 hours before the start for a full credit refund; later, you lose it all.

## If it warns about a club rule

`free` and `book` compare the club's booking settings with the ones this script was built for. A
`club rule changed` warning doesn't stop anything, but check the slot in the app before relying on it.

## If it stops

| Message | What to do |
|---|---|
| `No token in Keychain`, `Token expires…`, `HTTP 401` | Run `login` |
| `BALANCE TOO LOW`, `Top up your balance first` | Add credit in the app. A job waiting for midnight checks again at 23:59 |
| `does not show as paid` | Open the app now and pay or cancel |
| `STILL 2 BOOKINGS`, `a second booking may still appear` | Check the app and cancel the extra one |
| `no clear answer`, `may have booked` | Check the app before running it again |

## Remove the saved token

```bash
security delete-generic-password -s padel-booker -a token
```

This deletes it from the Mac only; it does not cancel it with Padel Powers.
