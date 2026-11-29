"""EPOS browser automation: Oxford SSO login and meal booking."""
import base64
import hmac
import datetime
import os
import re
import struct
import time

from playwright.sync_api import TimeoutError as PlaywrightTimeout

BASE = "https://epos.merton.ox.ac.uk/meals/"


class SessionExpired(Exception):
    pass


class NotOpen(Exception):
    """Requested date, sitting or booking is not available (yet). .info holds the page's opens/closes lines."""
    info = ()


_last_window = 0


def otp_code():
    # stdlib TOTP: pyotp rejects Microsoft's 80-bit secrets
    global _last_window
    key = base64.b32decode(os.environ["TOTP_SECRET"].replace(" ", "").upper())
    window = int(time.time()) // 30
    if 30 - time.time() % 30 < 3 or window == _last_window:  # a code about to expire, or already used (Microsoft rejects reuse)
        time.sleep(30 - time.time() % 30 + 0.5)
        window = int(time.time()) // 30
    _last_window = window
    digest = hmac.new(key, struct.pack(">Q", window), "sha1").digest()
    n = struct.unpack(">I", digest[digest[-1] & 15:][:4])[0] & 0x7FFFFFFF
    return f"{n % 10**6:06d}"


def visible(page, selector):
    loc = page.locator(selector)
    return loc.count() > 0 and loc.first.is_visible()


def login(page):
    """Drive the Microsoft login by element id (language independent), whatever order screens come in."""
    page.goto(BASE + "Default.aspx")
    page.locator("#ContentPlaceHolder1_btnProxyLoginButton").click()
    done = set()
    deadline = time.time() + 90
    while time.time() < deadline:
        if page.get_by_role("link", name="Booking").count():
            return
        if visible(page, "input[name=otc]") and "otc" not in done:
            page.fill("input[name=otc]", otp_code())
            page.press("input[name=otc]", "Enter")
            done.add("otc")  # once only: a wrong code must not trigger retries / lockout
        elif visible(page, "input[name=loginfmt]") and "user" not in done:
            page.fill("input[name=loginfmt]", os.environ["EPOS_USER"])
            page.press("input[name=loginfmt]", "Enter")
            done.add("user")
        elif visible(page, "input[name=passwd]") and "user" in done and "pw" not in done:
            page.locator("input[name=passwd]").press_sequentially(os.environ["EPOS_PASSWORD"], delay=30)
            page.locator("input[type=submit]:visible").click()
            done.add("pw")
        elif visible(page, "#tilesHolder") and "tile" not in done:  # "Pick an account": remembered session, click our tile
            tile = page.locator("#tilesHolder").get_by_text(re.compile(re.escape(os.environ["EPOS_USER"]), re.I))
            (tile.first if tile.count() else page.locator("#tilesHolder [role=button]").first).click()
            done.update(("tile", "user"))  # the tile replaces the username screen
        elif visible(page, "[data-value=PhoneAppOTP]"):
            page.locator("[data-value=PhoneAppOTP]").click()
        elif visible(page, "#signInAnotherWay") and "otc" not in done:
            page.locator("#signInAnotherWay").click()
        elif visible(page, "#KmsiDescription"):  # "Stay signed in?"
            page.locator("#idSIButton9").click()
        time.sleep(1.5)  # let each screen settle before acting on the next
    shot = os.path.join(os.environ.get("DATA_DIR", "."), "login_failed.png")
    page.screenshot(path=shot)  # what the login page looked like (docker cp it out to look)
    raise RuntimeError(f"login did not complete (stuck on {page.url.split('?')[0]}, screenshot: {shot})")


def pick(page, selector, pattern, what):
    """Select the first option whose text matches pattern; raise NotOpen if absent."""
    sel = page.locator(selector)
    try:
        sel.wait_for(timeout=15000)  # the page may still be loading: an empty list would look like "not offered"
    except PlaywrightTimeout:
        raise NotOpen(what)
    opts = sel.locator("option")
    for i in range(opts.count()):
        if re.search(pattern, opts.nth(i).inner_text(), re.I):
            sel.select_option(index=i)
            page.wait_for_load_state("networkidle")
            time.sleep(0.5)  # postback may start just after networkidle
            return
    raise NotOpen(what)


def open_day(page, day):
    """Go to the booking page and select the date. Raises NotOpen if the date is not offered."""
    page.goto(BASE + "Main.aspx")
    if page.locator("#ContentPlaceHolder1_divLogin").count() or "microsoftonline" in page.url:
        raise SessionExpired
    page.get_by_role("link", name="Booking").click()
    pick(page, "#lstAvailableDates", re.escape(day.strftime("%d %b %Y")), "date")


class AlreadyBooked(Exception):
    info = ()


def sitting_info(page):
    """Status lines of the selected sitting, e.g. 'booking opens on Mon, 30 Nov at 9am',
    'Booking closes on Tuesday 01 Dec 2026 @ 10:31', 'Closed on ...', 'You have 1 meal booked'."""
    lines = (l.strip() for l in page.inner_text("body").splitlines())
    return [l[:200] for l in lines
            if re.search(r"\b(opens|closes|closed) on\b|\byou have \d+ meals? booked|\bmax guests\b", l, re.I)][:5]


def max_guests_from(info):
    """Guests allowed per member: 0 for 'NO GUESTS', the number in '2 Max guests per member', else None (unknown)."""
    text = " ".join(info)
    if re.search(r"\bno guests\b", text, re.I):
        return 0
    m = re.search(r"(\d+)\s+max guests", text, re.I)
    return int(m.group(1)) if m else None


def closed_from(info):
    return any(re.search(r"\bclosed on\b", l, re.I) for l in info)


def booked_from(info):
    for line in info:
        m = re.search(r"you have (\d+) meals? booked", line, re.I)
        if m:
            return int(m.group(1))
    return 0


def parse_opens(info, today=None):
    """'... opens on Mon, 30 Nov at 9am ...' -> 'YYYY-MM-DDTHH:MM', or None if the text isn't in that shape.
    The year is not on the page: take the one that puts the date closest to today."""
    now = today or datetime.datetime.now()
    group = os.environ.get("EPOS_GROUP", "")  # e.g. JCR: the page lists opening times for several groups
    mine = [l for l in info if group and re.search(rf"\b{re.escape(group)}\b", l, re.I)]
    for line in mine or info:
        m = re.search(r"opens on\s+(?:[A-Za-z]+,?\s*)?(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)",
                      line, re.I)
        if not m:
            continue
        d, mon, h, minute, ampm = m.groups()
        h = int(h) % 12 + (12 if ampm.lower() == "pm" else 0)
        options = []
        for year in (now.year - 1, now.year, now.year + 1):
            try:
                options.append(datetime.datetime.strptime(f"{d} {mon} {year} {h}:{minute or '00'}", "%d %b %Y %H:%M"))
            except ValueError:
                pass
        if options:
            return min(options, key=lambda w: abs(w - now)).strftime("%Y-%m-%dT%H:%M")


def open_form(page, day, sitting, for_booking=False):
    """Select date and sitting, then open the meal form (MealToBook.aspx). Returns the status info lines.
    for_booking: raise AlreadyBooked instead of opening the form when you already have a meal there."""
    open_day(page, day)
    pick(page, "#lstSit", re.escape(sitting), "sitting")
    info = sitting_info(page)
    if not page.locator("#ContentPlaceHolder1_btnBook").count():  # listed, but no Book button until it opens
        e = NotOpen("booking")
        e.info = info
        raise e
    if for_booking and booked_from(info):
        e = AlreadyBooked()
        e.info = info
        raise e
    page.locator("#ContentPlaceHolder1_btnBook").click()  # by id: a booked sitting shows two "Book..." buttons
    page.locator("#lstMeals").wait_for()
    return info


def list_sittings(page, day):
    try:
        open_day(page, day)
    except NotOpen:
        return {"open": False}
    texts = page.locator("#lstSit option").evaluate_all(
        "els => els.filter(e => e.value && e.value != '0').map(e => e.text.trim())")
    return {"open": True, "sittings": texts}


def list_form_options(page, day, sitting):
    try:
        info = open_form(page, day, sitting)
    except NotOpen as e:
        if str(e) == "booking":
            return {"open": True, "bookable": False, "info": e.info, "opens_at": parse_opens(e.info),
                    "max_guests": max_guests_from(e.info)}
        return {"open": False}
    meals = page.locator("#lstMeals option").evaluate_all(
        "els => els.filter(e => e.value && e.value != '0').map(e => ({value: e.value, text: e.text.trim()}))")
    dietary = page.locator("input[type=checkbox]").evaluate_all(
        "els => els.map(e => (e.labels[0] ? e.labels[0].innerText : '').trim()).filter(Boolean)")
    return {"open": True, "bookable": True, "meals": meals, "dietary": dietary, "info": info, "opens_at": parse_opens(info),
            "max_guests": max_guests_from(info)}


def book(page, day, sitting, meal_type, dietary, dry, shot):
    """Book one meal. Returns (outcome, text), outcome one of tested (dry run, stops before the final click),
    booked, refused (EPOS said no, e.g. balance too low) or unclear. Raises AlreadyBooked if you already have a meal."""
    open_form(page, day, sitting, for_booking=True)
    page.locator("#lstMeals").select_option(meal_type)
    page.wait_for_load_state("networkidle")
    for name in dietary:
        page.get_by_role("checkbox", name=name, exact=True).check()
    if dry:
        page.screenshot(path=shot, full_page=True)
        return "tested", ""
    page.locator("#ContentPlaceHolder1_btnBook").click()
    # Clicked: never raise from here on, a retry could book twice.
    try:
        page.wait_for_load_state("networkidle")
        page.screenshot(path=shot, full_page=True)
        if page.locator("#lstMeals").count():  # still on the meal form (the main page has no #lstMeals): EPOS refused
            body = page.inner_text("body")
            return "refused", " ".join((body.split("Click Here To Book")[-1].strip() or body)[-200:].split())
        open_day(page, day)  # confirm: the sitting should now say "You have 1 meal booked"
        pick(page, "#lstSit", re.escape(sitting), "sitting")
        info = sitting_info(page)
        return ("booked" if booked_from(info) else "unclear"), " | ".join(info)
    except Exception as e:
        return "unclear", f"(could not verify: {e})"


def book_guest(page, day, sitting, name, meal_type, dietary, shot):
    """Book one guest onto a sitting you already have a meal in. Returns (outcome, text) like book().
    Raises only before the final click; after it, never (a retry could double-book)."""
    open_day(page, day)
    pick(page, "#lstSit", re.escape(sitting), "sitting")
    before = booked_from(sitting_info(page))  # "You have N meals booked" counts you plus your guests
    btn = page.locator("#ContentPlaceHolder1_btnBook")
    if "guest" not in (btn.get_attribute("value") or "").lower():  # plain "Book" would book ANOTHER meal for you
        raise RuntimeError("guests are not allowed for this sitting (no Book Guest button)")
    btn.click()
    page.locator("#lstMeals").wait_for()
    if not page.locator("#ContentPlaceHolder1_txtGuestName").count():
        raise RuntimeError("not a guest form")
    page.locator("#ContentPlaceHolder1_txtGuestName").fill(name)
    page.locator("#lstMeals").select_option(meal_type)
    page.wait_for_load_state("networkidle")
    for d in dietary:
        page.get_by_role("checkbox", name=d, exact=True).check()
    btn.click()
    try:
        page.wait_for_load_state("networkidle")
        page.screenshot(path=shot, full_page=True)
        if page.locator("#lstMeals").count():  # still on the form: EPOS refused
            body = page.inner_text("body")
            return "refused", " ".join((body.split("Click Here To Book")[-1].strip() or body)[-200:].split())
        open_day(page, day)
        pick(page, "#lstSit", re.escape(sitting), "sitting")
        return ("booked" if booked_from(sitting_info(page)) > before else "unclear"), ""
    except Exception as e:
        return "unclear", f"(could not verify: {e})"


def snapshot(page, day, sitting, shot):
    """Screenshot of the sitting's booking panel (your meals and guests). Only that panel: the page also lists
    everyone else's bookings next to it."""
    open_day(page, day)
    pick(page, "#lstSit", re.escape(sitting), "sitting")
    page.locator("#divSittingsContainer").screenshot(path=shot)
