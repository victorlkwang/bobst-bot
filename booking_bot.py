"""
Bobst room booking bot -- ONE DAY AT A TIME.

Because booking all 14 days in one cart trips the "180 min per day" limit and
loses the whole batch, this books each date independently:

  search availability -> Go To Date (pic2) -> book the room's green cells ->
  Begin Booking Request -> (login once, Duo) -> Submit my Booking
    * confirmed (pic1): screenshot -> confirmations/<room>/<date>/  -> Make Another Booking
    * error e.g. "exceeds 180 min" (pic5): click Remove
  ... repeat for the next date until the 14-day window ends.

Each date is reached by opening "Go To Date" and clicking the day in its
calendar, so day 14 costs the same two clicks as day 2 (it used to take one
next-arrow click per day, every day). If that calendar can't be used, it falls
back to the arrows.

"Leave site?" browser popups (pic3) are auto-accepted. A per-date summary
prints at the end.

With more than one credential in credential.txt the runs overlap, exactly as
parallel_bot.py does: once a credential's SSO login passes it gets a 60s head
start (--handoff-delay), then the next credential starts while it keeps
booking. --sequential goes back to one whole run after another.

Usage:
    python booking_bot.py                 # default room (see ROOM_TO_BOOK)
    python booking_bot.py LL1-20          # pick the room
    python booking_bot.py LL2-07 --sections 2 --max-days 7
    python booking_bot.py --sequential    # one credential after another
    python booking_bot.py --help          # all options

The constants below are the defaults; command-line arguments override them.
"""
import argparse
import os
import re
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse
from playwright.sync_api import sync_playwright

URL = "https://nyu.libcal.com/r/new"
CRED_FILE = "credential.txt"

ROOM_TO_BOOK = "LL2-07"   # default room, e.g. "LL1-20" or "LL2-07" (CLI overrides)
SECTIONS = 3              # clicks/day: up to 3 * 4 cells = 12 cells = 3 hrs
MAX_DAYS = 20             # safety cap (window is ~14 days)
DUO_WAIT_SECONDS = 60    # Duo push times out ~60s
CONFIRM_DIR = "confirmations"


# ---------- per-run logging ----------
_LOG_TAG = ""


def log(msg):
    print(f"{_LOG_TAG}{msg}", flush=True)


# ---------- small helpers ----------
def _safe(name):
    return re.sub(r"[/\\\x00-\x1f]", "-", str(name)).strip()


def _date_iso(text):
    cleaned = re.sub(r"^[A-Za-z]+,\s*", "", (text or "").strip())
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return (re.sub(r"[^0-9A-Za-z_-]", "_", (text or "unknown"))[:40]) or "unknown"


def load_credentials(path):
    """Each line: NetID (no @nyu.edu), password, then name.
    Name may contain spaces; it's used for console/summary labels."""
    creds = []
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 2)
            if len(parts) < 2:
                continue
            netid, password = parts[0], parts[1]
            name = parts[2] if len(parts) >= 3 else parts[0]
            if "@" not in netid:
                netid += "@nyu.edu"
            creds.append((netid, password, name))
    return creds


# ---------- navigation-safe probing ----------
def settle(page, timeout=15000):
    """Wait for an in-flight navigation to finish.

    "Begin Booking Request" and "Submit my Booking" both navigate, and any
    locator call made while that is in flight dies with "Execution context was
    destroyed". Settling first is what makes the probes below safe.
    """
    for state in ("domcontentloaded", "load"):
        try:
            page.wait_for_load_state(state, timeout=timeout)
        except Exception:
            pass


def count_safe(locator):
    """locator.count() that reports 0 instead of raising mid-navigation."""
    try:
        return locator.count()
    except Exception:
        return 0


# ---------- locators ----------
def get_scroller(page):
    return page.locator(".fc-scroller").filter(
        has=page.locator(".fc-timeline-body")
    ).first


def resolve_room_row(page, room):
    info = page.evaluate("""
        (room) => {
            const norm = s => (s || '').replace(/[\\u2010-\\u2015]/g, '-');
            const want = norm(room);
            for (const el of document.querySelectorAll('[data-resource-id]')) {
                if (norm(el.textContent).includes(want)) {
                    return { rid: el.getAttribute('data-resource-id') };
                }
            }
            const rows = Array.from(document.querySelectorAll('.fc-datagrid-body tr'));
            for (let i = 0; i < rows.length; i++) {
                if (norm(rows[i].textContent).includes(want)) return { index: i };
            }
            return null;
        }
    """, room)
    if not info:
        return None
    if info.get("rid") is not None:
        rid = info["rid"]
        loc = page.locator(f'.fc-timeline-lane.fc-resource[data-resource-id="{rid}"]')
        if count_safe(loc) > 0:
            return loc.first
        loc = page.locator(f'.fc-timeline-body [data-resource-id="{rid}"]')
        if count_safe(loc) > 0:
            return loc.first
    if info.get("index") is not None:
        return page.locator(".fc-timeline-lane.fc-resource").nth(info["index"])
    return None


# ---------- state checks ----------
def grid_at_end(page):
    scroller = get_scroller(page)
    return scroller.evaluate(
        "(el) => el.scrollLeft >= el.scrollWidth - el.clientWidth - 2"
    )


def end_notice_visible(page):
    notice = page.get_by_text("reached the end of the bookable window", exact=False)
    try:
        return notice.count() > 0 and notice.first.is_visible()
    except Exception:
        return False


# The grid's own time-slot headers carry the day they belong to, e.g.
# data-date="2026-12-02T09:00:00" (FullCalendar's timeline). Scoped to the
# grid because the Go To Date popup's day cells have data-date attributes too.
GRID_DATE_JS = r"""() => {
  const el = document.querySelector(
    '.fc-view-harness .fc-timeline-slot[data-date], .fc-view-container .fc-timeline-slot[data-date], '
    + '.fc-view-harness th[data-date], .fc-view-container th[data-date]');
  const m = el && /^(\d{4}-\d{2}-\d{2})/.exec(el.getAttribute('data-date') || '');
  return m ? m[1] : null;
}"""


def read_current_date(page):
    """Return (human, iso) for the date on the grid.

    The title above it (pic2) comes first. If its wording can't be turned into
    a date, the grid's slot headers say which day is loaded. Without either,
    go_to_date can't confirm where it landed and the run falls back to
    clicking the next arrow once per day ahead, every day.
    """
    title = None
    for sel in [".fc-toolbar-title", ".fc-toolbar h2", "h2.fc-toolbar-title"]:
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                t = loc.first.inner_text().strip()
                if t:
                    title = t
                    break
        except Exception:
            pass
    if title and re.fullmatch(r"\d{4}-\d{2}-\d{2}", _date_iso(title)):
        return title, _date_iso(title)
    try:
        iso = page.evaluate(GRID_DATE_JS)
        if iso:
            d = datetime.strptime(iso, "%Y-%m-%d").date()
            return f"{d:%A, %B} {d.day}, {d.year}", iso
    except Exception:
        pass
    if title:
        return title, _date_iso(title)
    try:
        body = page.inner_text("body")
        m = re.search(r"[A-Z][a-z]+day,\s+[A-Z][a-z]+\s+\d{1,2},\s+\d{4}", body)
        if m:
            return m.group(0), _date_iso(m.group(0))
    except Exception:
        pass
    return "unknown-date", "unknown-date"


def leftmost_visible_slot_is_green(page, row):
    return row.evaluate("""
        (row) => {
            const scroller = row.closest(".fc-scroller");
            const scrollerBox = scroller.getBoundingClientRect();
            const events = Array.from(row.querySelectorAll("a.fc-timeline-event"));
            let leftmost = null, bestLeft = Infinity;
            for (const event of events) {
                const box = event.getBoundingClientRect();
                if (box.right > scrollerBox.left && box.left < scrollerBox.right) {
                    if (box.left < bestLeft) { bestLeft = box.left; leftmost = event; }
                }
            }
            if (!leftmost) return false;
            return leftmost.classList.contains("s-lc-eq-avail");
        }
    """)


# ---------- scrolling ----------
def reset_scroll(page):
    scroller = get_scroller(page)
    scroller.wait_for(timeout=10000)
    scroller.scroll_into_view_if_needed()
    scroller.evaluate("el => el.scrollLeft = 0")
    page.wait_for_timeout(400)


def scroll_until_leftmost_green(page, row):
    scroller = get_scroller(page)
    scroller.wait_for(timeout=10000)
    scroller.scroll_into_view_if_needed()
    page.wait_for_timeout(500)
    while True:
        if leftmost_visible_slot_is_green(page, row):
            return True
        if grid_at_end(page):
            return False
        scroller.evaluate("el => el.scrollLeft += 60")
        page.wait_for_timeout(200)


# ---------- booking cells ----------
def click_leftmost_green(page, row):
    return row.evaluate("""
        (row) => {
            const scroller = row.closest(".fc-scroller");
            const scrollerBox = scroller.getBoundingClientRect();
            const greens = Array.from(row.querySelectorAll("a.s-lc-eq-avail"));
            let leftmostGreen = null, bestLeft = Infinity;
            for (const green of greens) {
                const box = green.getBoundingClientRect();
                if (box.right > scrollerBox.left && box.left < scrollerBox.right) {
                    if (box.left < bestLeft) { bestLeft = box.left; leftmostGreen = green; }
                }
            }
            if (!leftmostGreen) return false;
            leftmostGreen.click();
            return true;
        }
    """)


def wait_for_cells(page, row):
    """Give timeline events time to render before scanning (avoids misreading
    still-loading green cells as unavailable)."""
    try:
        row.locator("a.fc-timeline-event").first.wait_for(timeout=5000)
    except Exception:
        pass
    page.wait_for_timeout(1200)


def book_sections_for_day(page, room, sections=SECTIONS):
    reset_scroll(page)
    row = resolve_room_row(page, room)
    if row is None:
        log("  room row not found on this day")
        return 0

    wait_for_cells(page, row)
    scroll_until_leftmost_green(page, row)
    clicked = 0
    attempts = 0
    while clicked < sections and attempts < 100:
        if click_leftmost_green(page, row):
            clicked += 1
            page.wait_for_timeout(800)
        else:
            if grid_at_end(page):
                break
            get_scroller(page).evaluate("el => el.scrollLeft += 60")
            page.wait_for_timeout(250)
        attempts += 1
    return clicked


# ---------- generic button clicker ----------
def click_named_wait(page, name, timeout=20000):
    deadline = time.time() + timeout / 1000.0
    while time.time() < deadline:
        for loc in [
            page.get_by_role("button", name=name),
            page.locator(f"input[type=submit][value='{name}']"),
            page.get_by_text(name, exact=False),
        ]:
            try:
                if loc.count() > 0 and loc.first.is_visible():
                    loc.first.scroll_into_view_if_needed()
                    loc.first.click()
                    return True
            except Exception:
                continue
        page.wait_for_timeout(300)
    return False


# ---------- navigation ----------
def ensure_search_form(page):
    btn = page.get_by_role("button", name="Show Availability")
    try:
        btn.wait_for(timeout=5000)
        return
    except Exception:
        page.goto(URL, wait_until="domcontentloaded")
        page.get_by_role("button", name="Show Availability").wait_for(timeout=15000)


def show_availability(page):
    page.get_by_label("Location").select_option(label="Bobst Library")
    page.get_by_label("I need a space for").select_option(label="Collaborative Work")
    page.get_by_label("Space Type").select_option(label="Bobst Group Study Rooms")
    page.get_by_label("Capacity").select_option(label="9-12 people")
    page.get_by_role("button", name="Show Availability").click()
    page.get_by_text("Go To Date").wait_for(timeout=15000)
    page.wait_for_timeout(1500)


def wait_for_grid(page):
    """After changing day, wait for the room rows (or LibCal's end-of-window
    notice) to render, then give the availability a moment to land."""
    page.wait_for_function(
        """() => document.querySelector('.fc-timeline-lane.fc-resource')
              || document.body.innerText.includes('reached the end of the bookable window')""",
        timeout=15000,
    )
    page.wait_for_timeout(900)


def advance_to_offset(page, offset):
    """Blind stepping: only used when the toolbar date can't be read."""
    for _ in range(offset):
        if end_notice_visible(page):
            return
        page.locator("button.fc-next-button").click()
        wait_for_grid(page)


def shown_date(page):
    """The date in the toolbar title (pic2) as a date, or None if unreadable."""
    try:
        return datetime.strptime(read_current_date(page)[1], "%Y-%m-%d").date()
    except ValueError:
        return None


def _day(d):
    return f"{d:%a %b} {d.day}"


def wait_for_shown_date(page, target, timeout=6000):
    deadline = time.time() + timeout / 1000.0
    while time.time() < deadline:
        if shown_date(page) == target:
            return True
        page.wait_for_timeout(200)
    return shown_date(page) == target


# ---------- Go To Date ----------
# The popup that "Go To Date" opens is expected to be bootstrap-datepicker,
# whose day cells carry data-date = UTC-midnight ms. The other conventions
# (jQuery UI, flatpickr, Pikaday, a plain date <input>, or failing all of
# those, the "September 2026" header plus the day number) are there in case
# LibCal ever swaps the widget. The chosen element is tagged data-bobst-pick
# so Playwright can give it a real mouse click.
PICK = "[data-bobst-pick]"

_PICK_PRELUDE = r"""
  for (const el of document.querySelectorAll('[data-bobst-pick]')) el.removeAttribute('data-bobst-pick');
  const shown = el => {
    const s = getComputedStyle(el), r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && s.opacity !== '0'
        && r.width > 0 && r.height > 0;
  };
  // Never the timeline itself: its slots carry data-date attributes too.
  const usable = el => !el.closest('.fc-view-harness') && shown(el);
  const ROOTS = '.datepicker-dropdown, .ui-datepicker, .flatpickr-calendar.open, .pika-single, [role="dialog"]';
  const roots = [...document.querySelectorAll(ROOTS)].filter(usable);
"""

# Returns "found" / "input" (tagged a day cell / a date input), "disabled"
# (the day is greyed out, e.g. past the bookable window), "elsewhere" (a
# calendar is open on another month), or "none" (no calendar open).
FIND_DAY_JS = "([y, m, d]) => {" + _PICK_PRELUDE + r"""
  const disabled = el => {
    for (let n = el; n && n !== document.body; n = n.parentElement) {
      if (n.matches('[disabled], [aria-disabled="true"], .disabled, .ui-state-disabled, '
                    + '.ui-datepicker-unselectable, .flatpickr-disabled, .is-disabled')) return true;
      if (n.matches('td, [role="gridcell"]')) break;
    }
    return false;
  };
  const pad = n => String(n).padStart(2, '0');
  const iso = `${y}-${pad(m)}-${pad(d)}`;
  const stamps = [String(Date.UTC(y, m - 1, d)), String(new Date(y, m - 1, d).getTime()), iso];
  const MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
                  'August', 'September', 'October', 'November', 'December'];
  const norm = s => (s || '').replace(/\s+/g, ' ').trim();

  let hits = [];
  for (const el of document.querySelectorAll('[data-date]'))
    if (stamps.includes(el.getAttribute('data-date'))) hits.push(el);
  hits.push(...document.querySelectorAll(
    `[data-pika-year="${y}"][data-pika-month="${m - 1}"][data-pika-day="${d}"]`));
  for (const td of document.querySelectorAll(`td[data-year="${y}"][data-month="${m - 1}"]`))
    if (norm(td.textContent) === String(d)) hits.push(td.querySelector('a') || td);
  const label = `${MONTHS[m - 1]} ${d}, ${y}`;
  for (const el of document.querySelectorAll('[aria-label]'))
    if (norm(el.getAttribute('aria-label')).includes(label)) hits.push(el);
  hits = hits.filter(usable);

  if (!hits.length) {
    for (const root of roots) {
      if (!norm(root.textContent).includes(`${MONTHS[m - 1]} ${y}`)) continue;
      const cells = [...root.querySelectorAll('td, button, a, span, div')].filter(el =>
        el.children.length === 0 && norm(el.textContent) === String(d) && usable(el)
        && !/\b(old|new|other-month|outside|prevMonthDay|nextMonthDay)\b/.test(
             el.className + ' ' + (el.parentElement ? el.parentElement.className : '')));
      if (cells.length === 1) hits.push(cells[0]);
    }
  }
  const open = hits.find(el => !disabled(el));
  if (open) { open.setAttribute('data-bobst-pick', '1'); return 'found'; }
  if (hits.length) return 'disabled';
  const input = [...document.querySelectorAll('input[type="date"]')].find(usable);
  if (input) { input.setAttribute('data-bobst-pick', '1'); return 'input'; }
  return roots.length ? 'elsewhere' : 'none';
}"""

NEXT_MONTH_JS = "() => {" + _PICK_PRELUDE + r"""
  const SEL = '.datepicker-days th.next, .ui-datepicker-next, .flatpickr-next-month, .pika-next, '
            + '[aria-label*="next month" i], [title*="next month" i]';
  const btn = [...document.querySelectorAll(SEL)].find(el => usable(el)
    && !el.matches('.disabled, .ui-state-disabled, .flatpickr-disabled, .is-disabled, [disabled]'));
  if (!btn) return false;
  btn.setAttribute('data-bobst-pick', '1');
  return true;
}"""

PICKER_OPEN_JS = "() => {" + _PICK_PRELUDE + "  return roots.length > 0;\n}"

_picker_misses = 0  # Go To Date opened nothing we recognise; after 2, stop trying


def open_go_to_date(page):
    for loc in (page.locator("button.fc-goToDate-button"),
                page.get_by_role("button", name="Go To Date")):
        try:
            if loc.count() > 0 and loc.first.is_visible():
                loc.first.click(timeout=5000)
                return True
        except Exception:
            continue
    return False


def find_day(page, target, timeout=2500):
    """Run FIND_DAY_JS, polling briefly while the popup renders/animates in."""
    deadline = time.time() + timeout / 1000.0
    while True:
        try:
            status = page.evaluate(FIND_DAY_JS, [target.year, target.month, target.day])
        except Exception:
            status = "none"
        if status != "none" or time.time() >= deadline:
            return status
        page.wait_for_timeout(200)


def click_tagged(page):
    el = page.locator(PICK).first
    try:
        el.click(timeout=3000)
    except Exception:
        # Something (a sticky header, a banner) sits over the popup and
        # swallows real clicks: fire the events on the element itself.
        for event in ("mousedown", "mouseup", "click"):
            el.dispatch_event(event)


def close_picker(page):
    """Dismiss the popup if picking didn't already, so it can't sit over the
    buttons clicked later. An outside mousedown/click closes every widget
    FIND_DAY_JS knows; Escape is the backup."""
    try:
        if not page.evaluate(PICKER_OPEN_JS):
            return
        page.evaluate("""() => ['mousedown', 'mouseup', 'click'].forEach(t =>
            document.body.dispatchEvent(new MouseEvent(t, {bubbles: true})))""")
        if page.evaluate(PICKER_OPEN_JS):
            page.keyboard.press("Escape")
    except Exception:
        pass


def pick_date(page, target):
    """Open Go To Date and click `target` in its calendar. Returns "picked",
    or why not: "disabled", "elsewhere", "none", "no button", "error: ..."."""
    global _picker_misses
    if not open_go_to_date(page):
        return "no button"
    try:
        status = "none"
        for _ in range(3):  # the month it opens on, then up to two "next month" pages
            status = find_day(page, target)
            if status == "found":
                click_tagged(page)
                return "picked"
            if status == "input":
                page.locator(PICK).first.fill(target.isoformat(), timeout=5000)
                return "picked"
            if status != "elsewhere" or not page.evaluate(NEXT_MONTH_JS):
                break
            click_tagged(page)
        if status == "none":
            _picker_misses += 1
        return status
    except Exception as e:
        return f"error: {e}"
    finally:
        close_picker(page)


def step_to_date(page, target):
    """One arrow click per day until the title reads `target`, or LibCal says
    the bookable window has ended. The old way; now only a fallback."""
    shown = shown_date(page)
    for _ in range(abs((target - shown).days) + 2 if shown else 0):
        shown = shown_date(page)
        if shown is None or shown == target or end_notice_visible(page):
            break
        arrow = page.locator("button.fc-next-button" if shown < target
                             else "button.fc-prev-button")
        if count_safe(arrow) == 0 or not arrow.first.is_enabled():
            break
        arrow.first.click()
        wait_for_grid(page)
    return shown_date(page) == target


def go_to_date(page, target):
    """Put `target` on the grid with Go To Date (pic2) rather than one
    next-arrow click per day. True once the title shows `target`."""
    if shown_date(page) == target:
        return True
    status = pick_date(page, target) if _picker_misses < 2 else "skipped"
    if status == "picked":
        if wait_for_shown_date(page, target):
            wait_for_grid(page)
            log(f"  Go To Date -> {_day(target)}")
            return True
        status = "clicked, but the grid didn't move"
    if status == "disabled":
        # Greyed out in the calendar: almost always the first day past the
        # bookable window. Jump to the day before; the one arrow click below
        # then brings up LibCal's end-of-window notice, as stepping always did.
        before = target - timedelta(days=1)
        if before != shown_date(page) and pick_date(page, before) == "picked":
            if wait_for_shown_date(page, before):
                wait_for_grid(page)
    else:
        log(f"  Go To Date didn't reach {_day(target)} ({status}); using the arrows")
    return step_to_date(page, target)


# ---------- login ----------
def login_error_visible(page):
    for loc in [
        page.locator("#passwordError"),
        page.locator("#usernameError"),
        page.get_by_text("incorrect", exact=False),
        page.get_by_text("isn't correct", exact=False),
        page.get_by_text("couldn't find an account", exact=False),
        page.get_by_text("account or password", exact=False),
    ]:
        try:
            if loc.count() > 0 and loc.first.is_visible():
                return True
        except Exception:
            continue
    return False


def fill_and_verify(page, selector, value, attempts=4):
    """Fill an input and confirm the value actually stuck.

    Microsoft's login swaps the email/password field in via JS mid-transition,
    so a fill() can land on a node that gets replaced a moment later, silently
    dropping the value (this is why the password sometimes never gets entered).
    Re-locate and refill until input_value() matches, or we run out of tries.
    """
    for _ in range(attempts):
        field = page.locator(selector).first
        try:
            field.wait_for(state="visible", timeout=8000)
            field.scroll_into_view_if_needed()
            field.click()
            field.fill("")
            field.fill(value)
            page.wait_for_timeout(200)
            if field.input_value() == value:
                return True
        except Exception:
            pass
        page.wait_for_timeout(300)
    return False


PW_SEL = "input[type=password], input[name=passwd]"
EMAIL_SEL = "input[type=email], input[name=loginfmt]"


def on_booking_site(page):
    """True once the browser is back on LibCal itself. Compares hosts, since
    an SSO page's query string can carry the LibCal address it returns to."""
    try:
        return urlparse(page.url).hostname == urlparse(URL).hostname
    except Exception:
        return False


def login(page, netid, password):
    """Returns 'ok', 'no_login_page', 'bad_credentials', 'duo_no_prompt', 'duo_timeout'.

    'ok' also covers an SSO session that was still valid, where Begin Booking
    Request goes straight back to LibCal without asking for anything.
    'no_login_page' means neither happened -- the sign-in page never showed
    up (e.g. it failed to load) -- and counts as a failed login: carrying on
    as if logged in only fails every remaining day at "Submit my Booking".
    """
    deadline = time.time() + 15
    while time.time() < deadline:
        settle(page, timeout=3000)
        if count_safe(page.locator(EMAIL_SEL)) > 0:
            break
        if on_booking_site(page) and (
                count_safe(page.get_by_role("button", name="Submit my Booking")) > 0
                or count_safe(page.get_by_role("button", name="Continue")) > 0):
            log("  already signed in")
            return "ok"
        page.wait_for_timeout(500)
    else:
        log(f"  no sign-in page appeared (browser is at {urlparse(page.url).hostname})")
        return "no_login_page"

    log("  entering NetID / password...")
    fill_and_verify(page, EMAIL_SEL, netid)
    if not click_named_wait(page, "Next", timeout=8000):
        page.locator(EMAIL_SEL).first.press("Enter")

    try:
        pw_field = page.locator(PW_SEL).first
        pw_field.wait_for(state="visible", timeout=15000)
    except Exception:
        return "bad_credentials" if login_error_visible(page) else "duo_no_prompt"

    if not fill_and_verify(page, PW_SEL, password):
        log("  WARNING: password field would not accept input after retries")

    if not click_named_wait(page, "Sign in", timeout=10000):
        page.locator(PW_SEL).first.press("Enter")

    deadline = time.time() + 25
    duo_clicked = False
    while time.time() < deadline:
        if on_booking_site(page):
            log("  login complete (no Duo prompt)")
            return "ok"
        if login_error_visible(page):
            return "bad_credentials"
        if click_named_wait(page, "Approve with MFA (Duo)", timeout=800):
            log("  clicked 'Approve with MFA (Duo)'")
            duo_clicked = True
            break
        page.wait_for_timeout(300)
    if not duo_clicked:
        return "bad_credentials" if login_error_visible(page) else "duo_no_prompt"

    log(f"  >>> Approve the Duo push on your phone ({DUO_WAIT_SECONDS}s) <<<")
    deadline = time.time() + DUO_WAIT_SECONDS
    while time.time() < deadline:
        if on_booking_site(page):
            log("  login complete")
            return "ok"
        for yes in [
            page.get_by_role("button", name="Yes"),
            page.locator("#idSIButton9"),
            page.locator("input[value=Yes]"),
        ]:
            try:
                if yes.count() > 0 and yes.first.is_visible():
                    yes.first.click()
                    break
            except Exception:
                continue
        page.wait_for_timeout(1000)
    return "duo_timeout"


# ---------- submit / classify ----------
def advance_to_submit(page, timeout=30000):
    """Get from the cart to the page carrying "Submit my Booking".

    Clicking "Begin Booking Request" navigates, so probing immediately (as this
    used to) raised "Execution context was destroyed" and the whole day was
    abandoned with its slots still selected on screen. Settle for the
    navigation, then poll -- clicking any intermediate "Continue" -- until
    Submit shows up or we run out of time.
    """
    deadline = time.time() + timeout / 1000.0
    while time.time() < deadline:
        settle(page)
        if count_safe(page.get_by_role("button", name="Submit my Booking")) > 0:
            return True
        if click_named_wait(page, "Continue", timeout=3000):
            page.wait_for_timeout(1500)
            continue
        page.wait_for_timeout(500)
    return count_safe(page.get_by_role("button", name="Submit my Booking")) > 0


def find_error_text(page):
    for loc in [
        page.get_by_text("exceeds the 180", exact=False),
        page.get_by_text("Sorry, this exceeds", exact=False),
        page.locator(".alert-danger"),
        page.locator("[role=alert]"),
    ]:
        try:
            if loc.count() > 0 and loc.first.is_visible():
                t = loc.first.inner_text().strip()
                if t:
                    return " ".join(t.split())[:140]
        except Exception:
            continue
    return None


def submit_and_classify(page):
    click_named_wait(page, "Submit my Booking", timeout=8000)
    settle(page)  # the submit navigates; probing before it lands raises
    deadline = time.time() + 20
    while time.time() < deadline:
        if count_safe(page.get_by_text("Booking Confirmed", exact=False)) > 0:
            return "confirmed", None
        err = find_error_text(page)
        if err:
            return "error", err
        page.wait_for_timeout(500)
    if count_safe(page.get_by_text("Booking Confirmed", exact=False)) > 0:
        return "confirmed", None
    return "error", find_error_text(page) or "unknown error"


def clear_cart(page, max_items=16):
    """Empty the cart after a rejected request.

    The error page shows one "Remove" per selected slot. Clicking it once left
    the rest in the cart, and those leftovers were carried into the next day's
    request -- pushing it over the 180-minute limit as well.
    """
    removed = 0
    while removed < max_items and click_named_wait(page, "Remove", timeout=3000):
        removed += 1
        page.wait_for_timeout(600)
        settle(page)
    if removed:
        log(f"  cleared {removed} slot(s) from the cart")
    return removed


def read_booked_time(page):
    """Read the booked time range off the confirmation page, e.g. '12:00am-3:00am'.
    Uses the earliest start and latest end if the booking spans several cards."""
    try:
        body = page.inner_text("body")
    except Exception:
        return ""
    matches = re.findall(
        r"Time:\s*(\d{1,2}:\d{2}\s*[ap]m)\s*[-\u2013\u2014]\s*(\d{1,2}:\d{2}\s*[ap]m)",
        body, re.I)
    if not matches:
        return ""
    start = re.sub(r"\s+", "", matches[0][0])
    end = re.sub(r"\s+", "", matches[-1][1])
    return f"{start}-{end}"


def save_confirmation(page, room, date_iso):
    folder = os.path.join(CONFIRM_DIR, _safe(room), _safe(date_iso))
    os.makedirs(folder, exist_ok=True)  # may or may not already exist
    trange = read_booked_time(page)
    if trange:
        fname = f"{_safe(room)} {_safe(date_iso)} {_safe(trange)}.png"
    else:
        fname = f"{_safe(room)} {_safe(date_iso)}.png"
    path = os.path.join(folder, fname)
    try:
        page.screenshot(path=path, full_page=True)
        log(f"  saved {path}")
    except Exception as e:
        log(f"  confirmation screenshot failed: {e}")


# ---------- per-credential (per-day) run ----------
def run_for_credential(page, netid, password, name, idx, room=ROOM_TO_BOOK,
                       sections=SECTIONS, max_days=MAX_DAYS, result=None,
                       on_login_done=None, before_day=None, after_day=None):
    """Book `room` one day at a time for up to `max_days` days.

    before_day(offset) runs before a day is looked at and may block;
    after_day(offset) runs once that day's booking is settled. parallel_bot
    uses them so credentials booking the same room take turns per day.
    """
    page.on("dialog", lambda d: d.accept())  # auto-accept "Leave site?" (pic3)

    # result is filled in place so partial progress survives even if a later
    # day raises (e.g. Playwright "execution context destroyed" mid-navigation).
    if result is None:
        result = {"idx": idx, "netid": netid, "name": name, "room": room,
                  "days": [], "login_failed": False}

    first_login_done = False
    start_date = None  # the day the grid opens on, i.e. offset 0
    offset = 0
    while offset < max_days:
        try:
            if before_day:
                before_day(offset)
            # Start every day from a freshly loaded search page. After
            # "Make Another Booking"/"Remove" the previous day leaves residual
            # cart and filter state behind, and ensure_search_form only reloads
            # when it can't find the button -- so day 2+ would re-search that
            # dirty state and come back empty. Cookies keep us logged in, so a
            # reload costs nothing but guarantees a clean slate.
            page.goto(URL, wait_until="domcontentloaded")
            ensure_search_form(page)
            show_availability(page)
            if start_date is None:
                start_date = shown_date(page)
            if start_date is None:
                # Neither the title nor the grid says which day this is, so
                # Go To Date can't be checked: step blind, one click per day.
                log(f"  can't read the grid's date; clicking next {offset} time(s)")
                advance_to_offset(page, offset)
            else:
                target = start_date + timedelta(days=offset)
                if not go_to_date(page, target) and not end_notice_visible(page):
                    human = f"{target:%A, %B} {target.day}, {target.year}"
                    log(f"{human}: could not get to this date")
                    result["days"].append((human, "error (could not reach date)"))
                    continue
            page.wait_for_timeout(1000)  # extra load buffer for green cells

            if end_notice_visible(page):
                log("reached end of bookable window")
                break

            date_human, date_iso = read_current_date(page)
            booked = book_sections_for_day(page, room, sections)

            if booked == 0:
                log(f"{date_human}: no available slot")
                result["days"].append((date_human, "no available slot"))
                continue

            if not click_begin_booking_request(page):
                log(f"{date_human}: could not start booking")
                result["days"].append((date_human, "error (no Begin button)"))
                continue

            if not first_login_done:
                status = login(page, netid, password)
                # Duo has resolved one way or the other. A driver running
                # several credentials (parallel_bot) uses this to know the
                # phone is free, so the next credential can push while this
                # one gets on with booking.
                if on_login_done:
                    on_login_done(status)
                if status == "ok":
                    first_login_done = True
                else:
                    log(f"{date_human}: login failed ({status})")
                    result["days"].append((date_human, f"login failed ({status})"))
                    result["login_failed"] = True
                    break

            if not advance_to_submit(page):
                log(f"{date_human}: booking details not reached")
                result["days"].append((date_human, "error (no Submit)"))
                continue

            outcome, errtext = submit_and_classify(page)
            if after_day:
                after_day(offset)  # settled either way; don't wait on the screenshot
            if outcome == "confirmed":
                save_confirmation(page, room, date_iso)
                log(f"{date_human}: booked")
                result["days"].append((date_human, "booked"))
                click_named_wait(page, "Make Another Booking", timeout=8000)
            else:
                log(f"{date_human}: error -- {errtext}")
                result["days"].append((date_human, f"error: {errtext}"))
                clear_cart(page)

            page.wait_for_timeout(1500)
        except Exception as e:
            # One bad day (usually a mid-navigation race) shouldn't abort the
            # whole window or discard already-booked days. Log it, record it,
            # and move on to the next date.
            log(f"day offset {offset}: recovered from error -- {e}")
            result["days"].append((f"offset {offset}", f"error: {e}"))
        finally:
            if after_day:
                after_day(offset)
            offset += 1

    return result


def click_begin_booking_request(page):
    if not click_named_wait(page, "Begin Booking Request", timeout=15000):
        return False
    settle(page)
    page.wait_for_timeout(1200)
    return True


# ---------- runner ----------
def run_one_credential(netid, password, name, idx=1, total=None, room=ROOM_TO_BOOK,
                       sections=SECTIONS, max_days=MAX_DAYS, headless=False,
                       on_login_done=None, before_day=None, after_day=None):
    global _LOG_TAG
    _LOG_TAG = f"[{name}] "
    print(f"\n===== {name}: booking {room} for {netid}, one day at a time =====", flush=True)

    result = {"idx": idx, "netid": netid, "name": name, "room": room,
              "days": [], "login_failed": False}
    # Fire on_login_done at most once, and never let a caller's callback break
    # the run. The finally below is the backstop: a run that never reaches the
    # login (no free slots on any day, browser died early) must still report,
    # or a driver waiting on this credential would wait forever.
    fired = {"done": False}

    def fire_login_done(status):
        if fired["done"] or on_login_done is None:
            return
        fired["done"] = True
        try:
            on_login_done(status)
        except Exception as e:
            log(f"  on_login_done callback failed: {e}")

    def guarded(hook):
        if hook is None:
            return None

        def call(offset):
            try:
                hook(offset)
            except Exception as e:
                log(f"  {hook.__name__} callback failed: {e}")
        return call

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, slow_mo=150)
        context = browser.new_context(viewport={"width": 1400, "height": 900})
        page = context.new_page()
        try:
            # Pass result in so run_for_credential fills it in place; any days
            # already recorded are kept even if it raises before returning.
            run_for_credential(page, netid, password, name, idx, room,
                               sections, max_days, result=result,
                               on_login_done=fire_login_done,
                               before_day=guarded(before_day),
                               after_day=guarded(after_day))
        except Exception as e:
            log(f"ERROR: {e}")
            result["error"] = str(e)
        finally:
            fire_login_done("run ended without logging in")
            page.wait_for_timeout(1500)
            browser.close()
            log("browser closed.")
    return result


# ---------- summary ----------
def print_summary(results):
    for r in results:
        print("\n" + "=" * 52, flush=True)
        print(f"SUMMARY -- {r.get('name', r.get('netid'))} ({r.get('netid')}) -- room {r.get('room')}", flush=True)
        print("=" * 52, flush=True)
        for date_human, status in r.get("days", []):
            print(f"{date_human}: {status}", flush=True)
        if r.get("login_failed"):
            print("(stopped early: login failed)", flush=True)
        if r.get("error"):
            print(f"(stopped early: {r['error']})", flush=True)
        if not r.get("days"):
            print("(no dates processed)", flush=True)


def build_parser():
    p = argparse.ArgumentParser(
        description="Book a Bobst group study room, one day at a time.")
    p.add_argument("room", nargs="?", default=ROOM_TO_BOOK,
                   help=f"room number, e.g. LL2-07 or LL1-20 (default: {ROOM_TO_BOOK})")
    p.add_argument("--sections", type=int, default=SECTIONS,
                   help=f"click groups per day; each is ~1 hr (default: {SECTIONS})")
    p.add_argument("--max-days", type=int, default=MAX_DAYS,
                   help=f"safety cap on days to walk (default: {MAX_DAYS})")
    p.add_argument("--headless", action="store_true",
                   help="run without a visible browser window "
                        "(only works with a saved session; Duo needs a window)")
    p.add_argument("--sequential", action="store_true",
                   help="with several credentials, run them one after another "
                        "instead of in parallel")
    from parallel_bot import add_parallel_args
    add_parallel_args(p)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    creds = load_credentials(CRED_FILE)
    if not creds:
        print("No credentials found in credential.txt")
        return
    if len(creds) > 1 and not args.sequential:
        # Several credentials: overlap them (see parallel_bot.py) instead of
        # waiting 3-5 minutes for each run to finish before starting the next.
        from parallel_bot import run_parallel
        results = run_parallel(creds, room=args.room, sections=args.sections,
                               max_days=args.max_days,
                               login_timeout=args.login_timeout,
                               handoff_delay=args.handoff_delay,
                               headless=args.headless)
    else:
        results = [run_one_credential(netid, password, name, i, len(creds),
                                      room=args.room, sections=args.sections,
                                      max_days=args.max_days,
                                      headless=args.headless)
                   for i, (netid, password, name) in enumerate(creds, start=1)]
    print_summary(results)


if __name__ == "__main__":
    main()
