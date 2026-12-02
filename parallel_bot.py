"""
parallel_bot.py  --  run booking_bot for several credentials at once, staggered
on the SSO login.

Each credential runs booking_bot in its own PROCESS (own browser, own cookie
jar). They start one after another:

  credential 1 starts right away. Once its SSO login PASSES (Duo approved),
  it gets a head start of --handoff-delay seconds (default 60) and then
  credential 2 starts, while credential 1 carries on booking. Once credential
  2's login passes, credential 3 starts a minute later, and so on. Only one
  Duo push is ever waiting on your phone, and the runs overlap instead of
  queueing one whole run behind another.

  If a login FAILS (wrong password, Duo denied or timed out), there is nothing
  to give a head start to, so the next credential starts straight away.

A credential never starts just because the one ahead is slow: it waits until
that login has passed (plus the head start) or failed, or that process has
died. --login-timeout puts a cap on the wait if you want one.

All credentials book the same room, so while they overlap they also take
turns per day: a credential only loads a date once every credential ahead of
it has finished booking that date. Otherwise two of them would see the same
green cells, both would select them, and the second would be refused at
"Submit my Booking" and lose that day. The head start means the one behind
rarely has to wait for this.

Every log line is prefixed with the credential's [name], and a per-date summary
prints per credential at the end.

    python parallel_bot.py                     # defaults
    python parallel_bot.py LL1-20              # pick the room
    python parallel_bot.py LL2-07 --sections 2
    python parallel_bot.py --handoff-delay 30  # shorter head start

booking_bot.py calls run_parallel() itself when credential.txt has more than
one credential, so `python booking_bot.py` is parallel too.
"""
import argparse
import multiprocessing as mp
import queue
import threading
import time

from booking_bot import (
    load_credentials, run_one_credential, print_summary,
    CRED_FILE, ROOM_TO_BOOK, SECTIONS, MAX_DAYS,
)

LOGIN_TIMEOUT = None    # seconds to wait on the login ahead; None = until it resolves
HANDOFF_DELAY = 60      # head start (s) a credential gets after its login passes
ALL_DAYS = 1 << 30      # progress value: this credential is done with every day
LOGIN_PASSED = ("ok", "no_login_page")  # login() statuses that mean "now booking"


def _worker(job, start_event, next_event, progress, login_timeout,
            handoff_delay, headless, results):
    """Wait for the credential ahead to release us, then book, releasing the
    next credential `handoff_delay` seconds after our own login passes (or
    straight away if it fails)."""
    idx, netid, password, names, room, sections, max_days = job
    me, name, total = idx - 1, names[idx - 1], len(names)

    if start_event is not None and not start_event.wait(timeout=login_timeout):
        print(f"[{name}] {names[me - 1]}'s login still hadn't resolved after "
              f"{login_timeout}s; starting anyway", flush=True)

    lock = threading.Lock()
    state = {"handed_off": False, "timer": None}

    def release_next():
        with lock:
            state["timer"] = None
        if next_event is not None:
            next_event.set()

    def hand_off(status=None):
        """Our Duo has resolved -- schedule the next credential's start."""
        with lock:
            if state["handed_off"]:
                return
            state["handed_off"] = True
            if next_event is None:
                print(f"[{name}] login finished ({status})", flush=True)
                return
            if status in LOGIN_PASSED and handoff_delay > 0:
                print(f"[{name}] login passed ({status}); starting the next "
                      f"credential in {handoff_delay}s", flush=True)
                timer = threading.Timer(handoff_delay, release_next)
                timer.daemon = True
                state["timer"] = timer
                timer.start()
                return
        print(f"[{name}] login finished ({status}); starting the next "
              f"credential now", flush=True)
        release_next()

    def release_now_if_waiting():
        """Our run is over: don't make the next credential sit out the rest
        of a head start nobody is using."""
        with lock:
            timer, state["timer"] = state["timer"], None
        if timer is not None:
            timer.cancel()
            print(f"[{name}] run ended; starting the next credential now",
                  flush=True)
            if next_event is not None:
                next_event.set()

    def before_day(offset):
        """Don't load a date until every credential ahead has booked it, so we
        see their bookings rather than racing them for the same cells. (All of
        them, not just the one in front: that one may have dropped out.)"""
        since, told = time.time(), False
        while True:
            unfinished = [j for j in range(me) if progress[j] < offset]
            if not unfinished:
                return
            if not told and time.time() - since > 2:
                print(f"[{name}] waiting for {names[unfinished[-1]]} to finish day "
                      f"{offset + 1} before loading it", flush=True)
                told = True
            time.sleep(0.25)

    def after_day(offset):
        progress[me] = max(progress[me], offset)

    result = {"idx": idx, "netid": netid, "name": name, "room": room,
              "days": [], "login_failed": False}
    try:
        result = run_one_credential(netid, password, name, idx, total,
                                    room=room, sections=sections,
                                    max_days=max_days, headless=headless,
                                    on_login_done=hand_off,
                                    before_day=before_day, after_day=after_day)
    except Exception as e:
        result["error"] = str(e)
        print(f"[{name}] ERROR: {e}", flush=True)
    finally:
        # Backstops: a run that ends (or crashes) before logging in, before
        # its head start is up, or before reaching every day, must not strand
        # the credentials behind it.
        hand_off("run ended")
        release_now_if_waiting()
        progress[me] = ALL_DAYS
        results.put(result)


def run_parallel(creds, room=ROOM_TO_BOOK, sections=SECTIONS, max_days=MAX_DAYS,
                 login_timeout=LOGIN_TIMEOUT, handoff_delay=HANDOFF_DELAY,
                 headless=False):
    """Book `room` for every (netid, password, name) in `creds`, staggered as
    described at the top of this file. Returns the per-credential results,
    in credential order."""
    total = len(creds)
    if total == 0:
        return []

    # spawn gives each worker a clean interpreter (and is the only option on
    # macOS/Windows); fork would copy this process's state into every browser.
    ctx = mp.get_context("spawn")

    # login_done[i] is set once credential i's head start is up (or its login
    # failed), and that is what starts credential i+1. progress[i] is the last
    # day offset credential i has finished (ALL_DAYS once its run is over).
    login_done = [ctx.Event() for _ in range(total)]
    progress = ctx.Array("i", [-1] * total)
    results = ctx.Queue()

    names = tuple(name for _, _, name in creds)
    procs = []
    for i, (netid, pw, name) in enumerate(creds):
        job = (i + 1, netid, pw, names, room, sections, max_days)
        procs.append(ctx.Process(
            target=_worker,
            args=(job, login_done[i - 1] if i > 0 else None,
                  login_done[i] if i + 1 < total else None,
                  progress, login_timeout, handoff_delay, headless, results),
            name=f"cred-{i + 1}-{name}",
        ))

    print(f"Running {total} credential(s) in room {room}, in parallel.\n"
          f"Approve each Duo push as it arrives -- {handoff_delay}s after a "
          f"login passes, the next credential starts while the earlier ones "
          f"keep booking.", flush=True)

    for p in procs:
        p.start()

    # Drain as they finish rather than after join(), so a full queue pipe can
    # never deadlock a worker that is trying to hand back its result.
    collected = []
    while len(collected) < total:
        try:
            collected.append(results.get(timeout=1))
            continue
        except queue.Empty:
            pass
        for i, p in enumerate(procs):
            # A worker killed outright never reaches its finally: release the
            # credentials queued behind it here instead.
            if p.exitcode is not None and progress[i] != ALL_DAYS:
                print(f"[{names[i]}] process died (exit {p.exitcode}); "
                      f"releasing the credentials behind it", flush=True)
                login_done[i].set()
                progress[i] = ALL_DAYS
                collected.append({"idx": i + 1, "netid": creds[i][0],
                                  "name": names[i], "room": room, "days": [],
                                  "error": f"process died (exit {p.exitcode})"})
        if not any(p.is_alive() for p in procs):
            break

    for p in procs:
        p.join(timeout=30)

    return sorted(collected, key=lambda r: r.get("idx", 0))


def build_parser():
    p = argparse.ArgumentParser(
        description="Book a Bobst room for several credentials in parallel, "
                    "one SSO login at a time.")
    p.add_argument("room", nargs="?", default=ROOM_TO_BOOK,
                   help=f"room number, e.g. LL2-07 or LL1-20 (default: {ROOM_TO_BOOK})")
    p.add_argument("--sections", type=int, default=SECTIONS,
                   help=f"click groups per day; each is ~1 hr (default: {SECTIONS})")
    p.add_argument("--max-days", type=int, default=MAX_DAYS,
                   help=f"safety cap on days to walk (default: {MAX_DAYS})")
    add_parallel_args(p)
    return p


def add_parallel_args(p):
    """The options that only matter when several credentials run at once
    (shared with booking_bot's parser)."""
    p.add_argument("--handoff-delay", type=int, default=HANDOFF_DELAY,
                   help="seconds to let a credential book on its own after its "
                        "SSO login passes before the next credential starts "
                        f"(default: {HANDOFF_DELAY}; 0 = start right away)")
    p.add_argument("--login-timeout", type=int, default=LOGIN_TIMEOUT,
                   help="start the next credential after N seconds even if the "
                        "previous one hasn't released it yet "
                        "(default: wait until it does)")


def main(argv=None):
    args = build_parser().parse_args(argv)
    creds = load_credentials(CRED_FILE)
    if not creds:
        print("No credentials found.")
        return
    print_summary(run_parallel(creds, room=args.room, sections=args.sections,
                               max_days=args.max_days,
                               login_timeout=args.login_timeout,
                               handoff_delay=args.handoff_delay))


if __name__ == "__main__":
    main()
