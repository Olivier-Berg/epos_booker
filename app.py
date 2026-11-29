"""Web UI + background worker that books EPOS meals as soon as the date opens."""
import hmac
import json
import os
import queue
import re
import smtplib
import sqlite3
import sys
import threading
import time
from datetime import date, datetime, time as dtime, timedelta
from email.message import EmailMessage
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from flask import Flask, Response, abort, jsonify, redirect, render_template_string, request, send_from_directory
from playwright.sync_api import sync_playwright
from waitress import serve

import epos

DATA = os.environ.get("DATA_DIR", "data")
DB = os.path.join(DATA, "epos.db")
SHOTS = os.path.join(DATA, "shots")
LONDON = ZoneInfo("Europe/London")

# Fallbacks, used when a date is not open yet and EPOS cannot be asked.
MEALS = [{"value": "1", "text": "*NON VEGETARIAN"}, {"value": "2", "text": "*VEGETARIAN"}]
DIETARY = [
    "Allergic to Celery", "Allergic to Crustaceans", "Allergic to Eggs", "Allergic to Fish", "Allergic to Gluten",
    "Allergic to Lupin", "Allergic to Milk", "Allergic to Molluscs", "Allergic to Mustard", "Allergic to Nuts",
    "Allergic to Peanuts", "Allergic to Sesame Seeds", "Allergic to Soya", "Fruit Alternative", "HALAL BEEF",
    "HALAL CHICKEN", "HALAL LAMB", "No Alcohol", "No Beef", "No Pork", "Pescatarian", "Vegan",
]

FAST_WINDOW = (dtime(8, 55), dtime(9, 30))  # London time: poll quickly while the college opens bookings
FAST_POLL, SLOW_POLL = 2, 300               # seconds
WARM = timedelta(minutes=5)                 # log in this long before a request's start time
WINDOW = timedelta(minutes=35)              # poll quickly from just before the start time until this long after
MAX_GUESTS = 5                              # hard cap; EPOS' own per-sitting limit is applied by EPOS
MAX_ERRORS = 5                              # consecutive unexpected errors before a request is failed
LOGIN_BACKOFF = 1800                        # seconds to wait after a failed login (avoid account lockout)

app = Flask(__name__)
wake = threading.Event()
jobs = queue.Queue()  # (fn, args, box): browser work for the worker thread
IDLE_CLOSE = 600       # seconds without work before the browser is closed


def q(sql, *args):
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    try:
        with con:
            return con.execute(sql, args).fetchall()
    finally:
        con.close()


def update(rid, **fields):
    cols = ", ".join(f"{k}=?" for k in fields)
    q(f"update requests set {cols}, updated=? where id=?", *fields.values(), now().strftime("%Y-%m-%d %H:%M:%S"), rid)


def now():
    return datetime.now(LONDON)


def start_of(r):
    return datetime.fromisoformat(r["start_at"]).replace(tzinfo=LONDON) if r["start_at"] else None


def poll_delay(rows):
    """Fast near a request's opening time (default window if it has none), slow otherwise."""
    n, delay = now(), SLOW_POLL
    for r in rows:
        start = start_of(r)
        if start is None:
            if FAST_WINDOW[0] <= n.time() < FAST_WINDOW[1]:
                return FAST_POLL
        elif start - WARM <= n < start + WINDOW:
            return FAST_POLL
        elif n < start - WARM:
            delay = min(delay, (start - WARM - n).total_seconds())
    return max(delay, 1)


def mail_cfg(name):
    """SMTP_USER and MAIL_TO default to the EPOS login address, SMTP_PASSWORD to the EPOS password."""
    fallback = {"SMTP_USER": "EPOS_USER", "MAIL_TO": "EPOS_USER", "SMTP_PASSWORD": "EPOS_PASSWORD"}
    return os.environ.get(name) or os.environ.get(fallback.get(name, ""), "")


def mail_on():
    return bool(os.environ.get("SMTP_HOST"))


def mail(subject, body):
    """Send an email. Returns None on success, else an error string (also printed)."""
    if not mail_on():
        print(f"[mail disabled] {subject}: {body}", flush=True)
        return "email is not configured"
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = f"EPOS: {subject}", mail_cfg("SMTP_USER"), mail_cfg("MAIL_TO")
    msg.set_content(body)
    try:
        with smtplib.SMTP(os.environ["SMTP_HOST"], int(os.environ.get("SMTP_PORT", 587)), timeout=20) as s:
            s.starttls()
            s.login(mail_cfg("SMTP_USER"), mail_cfg("SMTP_PASSWORD"))
            s.send_message(msg)
    except Exception as e:
        print(f"mail failed: {e}", flush=True)
        return str(e)[:200]


def describe(r):
    extras = ", ".join(p for p in (r["meal_label"], r["dietary"]) if p)
    guests = json.loads(r["guests"] or "[]")
    return f"{r['day']} {r['sitting']}" + (f" ({extras})" if extras else "") + (f" + {len(guests)} guest(s)" if guests else "")


# ---------------------------------------------------------------- worker

def finish(r, status, message, subject):
    update(r["id"], status=status, message=message)
    mail(subject, f"{describe(r)}\n\n{message}")


def handle(page, r):
    rid, day = r["id"], date.fromisoformat(r["day"])
    if day < now().date():
        return finish(r, "failed", "Date passed before it opened", "request expired")
    start = start_of(r)
    if start and now() < start:  # logged in early (warm), but never try before the opening time
        return
    try:
        outcome, text = epos.book(page, day, r["sitting"], r["meal_type"], [d for d in r["dietary"].split(",") if d],
                                  bool(r["dry"]), os.path.join(SHOTS, f"{rid}.png"))
    except (epos.NotOpen, epos.AlreadyBooked) as e:
        info = " | ".join(e.info)
        if epos.booked_from(e.info):
            return finish(r, "already-booked", info, "already booked, request dropped")
        if epos.closed_from(e.info):
            return finish(r, "closed", info, "sitting closed, request dropped")
        update(rid, message=f"{now():%H:%M:%S} {e} not open yet", errors=0)
        return
    except epos.SessionExpired:
        raise
    except Exception as e:
        errors = r["errors"] + 1
        msg = f"{now():%H:%M:%S} error: {str(e).splitlines()[0][:150]}"
        if errors >= MAX_ERRORS:
            update(rid, status="failed", message=msg, errors=errors)
            mail("booking FAILED", f"{describe(r)}\n{msg}")
        else:
            update(rid, message=msg, errors=errors)
        return
    guests = json.loads(r["guests"] or "[]")
    if guests and outcome == "tested":
        text = "Reached the final step. Guests are not tested in a dry run."
    elif guests and outcome == "booked":  # guests need your own booking to exist, so they come second; never retried
        results = []
        for i, g in enumerate(guests):
            for attempt in range(3):  # book_guest only raises before its final click, so a retry cannot double-book
                try:
                    o, t = epos.book_guest(page, day, r["sitting"], g["name"], g["meal_type"], g["dietary"],
                                           os.path.join(SHOTS, f"{rid}-guest{i}.png"))
                    break
                except epos.SessionExpired:
                    o, t = "NOT booked", "session expired"
                    break
                except Exception as e:
                    o, t = "NOT booked", str(e).splitlines()[0][:100]
                    time.sleep(2)
            results.append(f"{g['name']}: {o}" + (f" ({t})" if t else ""))
        text = f"You: booked | Guests: " + "; ".join(results)
        if not all(x.split(": ", 1)[1].startswith("booked") for x in results):
            outcome = "partial"
    if outcome in ("booked", "partial", "unclear") and not r["dry"]:  # final picture: your meal plus guests
        try:
            epos.snapshot(page, day, r["sitting"], os.path.join(SHOTS, f"{rid}.png"))
        except Exception as e:
            print(f"snapshot failed: {e}", flush=True)
    subjects = {"tested": "test run OK", "booked": "booked", "refused": "booking REFUSED",
                "unclear": "booking UNCLEAR, check EPOS", "partial": "booked, but a GUEST FAILED"}
    finish(r, outcome, text or "Reached the final step. Nothing booked.", subjects[outcome])


def call(fn, *args):
    """Run fn(page, *args) on the worker thread (the only thread that may touch the browser)."""
    box = {"done": threading.Event()}
    jobs.put((fn, args, box))
    wake.set()
    if not box["done"].wait(150):
        abort(504)
    if "error" in box:
        abort(Response(json.dumps({"error": box["error"]}), 502, mimetype="application/json"))
    return box["result"]


def worker():
    pw = sync_playwright().start()
    st = {"browser": None, "page": None, "used": 0.0, "blocked": 0.0}

    def close():
        if st["browser"]:
            st["browser"].close()
        st["browser"] = st["page"] = None

    def get_page():
        if time.time() < st["blocked"]:
            raise RuntimeError("login paused after a failure")
        if st["page"] is None:
            try:
                st["browser"] = pw.chromium.launch()
                st["page"] = st["browser"].new_page()
                st["page"].set_default_timeout(5000)
                st["page"].set_default_navigation_timeout(30000)  # a slow first load must not look like "not open"
                epos.login(st["page"])
            except Exception:
                close()
                st["blocked"] = time.time() + LOGIN_BACKOFF  # a bad password must not be retried in a loop
                raise
        st["used"] = time.time()
        return st["page"]

    def with_session(fn, *args):
        page = get_page()
        try:
            return fn(page, *args)
        except epos.SessionExpired:
            epos.login(page)
            return fn(page, *args)

    last_alert = 0
    while True:
        wake.clear()  # before working, so a job queued meanwhile wakes the next wait
        try:
            while not jobs.empty():
                fn, args, box = jobs.get()
                try:
                    box["result"] = with_session(fn, *args)
                except Exception as e:
                    print(f"job error: {e}", flush=True)
                    box["error"] = str(e).splitlines()[0][:150]
                box["done"].set()
            rows = q("select * from requests where status='waiting' order by day, id")
            n = now()  # no start time: only active in the default window, else it polls (and re-logs in) all night
            active = [r for r in rows if (FAST_WINDOW[0] <= n.time() < FAST_WINDOW[1] if not start_of(r) else n >= start_of(r) - WARM)]
            for r in active:
                with_session(handle, r)
            if not active and time.time() - st["used"] > IDLE_CLOSE:
                close()
        except Exception as e:
            print(f"worker error: {e}", flush=True)
            if time.time() - last_alert > 3600:
                last_alert = time.time()
                mail("worker problem (login?)", f"{e}\n\nPausing {LOGIN_BACKOFF // 60} min before retrying.")
        wake.wait(poll_delay(q("select * from requests where status='waiting'")))


# ---------------------------------------------------------------- web

@app.before_request
def guard():
    a = request.authorization
    ok = a and hmac.compare_digest((a.username or "").encode(), UI_USER.encode()) \
        and hmac.compare_digest((a.password or "").encode(), UI_PASSWORD.encode())
    if not ok:
        time.sleep(1)  # slow down password guessing
        return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="epos"'})
    if request.method == "POST":  # CSRF: browsers resend Basic credentials automatically
        origin = request.headers.get("Origin")
        if origin and urlparse(origin).netloc != request.host:
            abort(403)


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>EPOS Booker</title><style>
:root{color-scheme:light dark;font-family:system-ui,sans-serif}
body{max-width:46rem;margin:0 auto;padding:1rem 16px}
form.add{display:grid;gap:.6rem;padding:1rem;border:1px solid #8886;border-radius:8px}
label{display:grid;gap:.2rem}.chk{display:flex;gap:.4rem}
button,input,select{font:inherit;padding:.4rem}
table{width:100%;border-collapse:collapse;margin-top:1rem}td,th{text-align:left;padding:.4rem;border-bottom:1px solid #8884;vertical-align:top}
.s-waiting{color:#b80}.s-booked,.s-tested{color:#080}.s-failed,.s-unclear,.s-refused,.s-closed,.s-partial{color:#c00}.s-already-booked{color:#888}small{opacity:.7}progress{width:100%}fieldset{border:1px solid #8886;border-radius:8px}.guest{display:grid;gap:.4rem;padding:.5rem 0;border-bottom:1px solid #8884}.warn{padding:.6rem .8rem;border-left:4px solid #b80;background:#b801}
</style></head><body>
<h1>EPOS Booker</h1>
{% if not mail_on %}<p class="warn"><strong>Email is off.</strong> Set SMTP_HOST in .env and restart, or you will get no results by email.</p>
{% else %}<form method="post" action="/test-mail"><small>Emails go to {{ mail_to }}. <button>Send test email</button></small></form>{% endif %}
<p class="warn"><strong>Make sure you have enough money in your EPOS account.</strong> Bookings may fail if your balance is too low.</p>
<form class="add" id="f" method="post" action="/add">
<label>Date <input type="date" id="day" name="day" min="{{ today }}" required></label>
<label>Sitting <select id="sitting" name="sitting" required disabled><option value="">Pick a date first</option></select></label>
<label>Meal <select id="meal" name="meal"></select></label>
<input type="hidden" id="meal_label" name="meal_label">
<small id="info"></small>
<details><summary>Dietary requirements</summary><div id="dietary"></div></details>
<fieldset id="guestbox"><legend>Guests (booked right after your own meal)</legend><div id="guests"></div>
<button type="button" id="addGuest">+ Add guest</button> <small id="guestnote"></small></fieldset>
<label>Opens (London time, from EPOS but often wrong: edit it if needed) <input type="datetime-local" id="start_at" name="start_at"></label>
<label class="chk"><input type="checkbox" name="dry" value="1"> Test run (go through the steps, don't book)</label>
<progress id="bar" hidden></progress>
<small id="note"></small>
<button id="add" disabled>Add request</button></form>
<table><tr><th>Request</th><th>Status</th><th></th></tr>
{% for r in rows %}<tr><td>{{ r.day }} {{ r.sitting }}<br><small>{{ r.meal_label }}{% if r.dietary %}, {{ r.dietary }}{% endif %}{% if r.dry %} (test){% endif %}{% if r.start_at %}<br>opens {{ r.start_at.replace("T", " ") }}{% endif %}{% for g in (r.guests or "[]")|fromjson %}<br>+ guest: {{ g.name }}{% if g.dietary %} ({{ g.dietary|join(", ") }}){% endif %}{% endfor %}</small></td>
<td class="s-{{ r.status }}">{{ r.status.replace("-", " ") }}<br><small>{{ r.message }}{% if r.status != 'waiting' %} <a href="/shot/{{ r.id }}">screenshot</a>{% endif %}</small></td>
<td><form method="post" action="/delete/{{ r.id }}"><button>Delete</button></form></td></tr>
{% else %}<tr><td colspan="3"><small>No requests.</small></td></tr>{% endfor %}</table>
<p><small>Server time {{ clock }} (London). Polls every {{ fast }}s around a request's opening time (08:55 to 09:30 if none is set), otherwise every {{ slow // 60 }} min, only while a request is waiting.</small></p>
<script>
const TODAY = {{ today|tojson }};
const GENERIC_SITTINGS = ["Lunch", "Dinner"];  // used when a date is not open yet
const FALLBACK = {meals: {{ meals|tojson }}, dietary: {{ dietary|tojson }}};
const $ = id => document.getElementById(id);
const note = t => $("note").textContent = t;
const info = lines => $("info").replaceChildren(...(lines || []).flatMap(l => [l, document.createElement("br")]));
let busy = 0, blocked = false;  // blocked: sitting closed or already booked, so a request is pointless
let maxGuests = 2, mealOpts = FALLBACK.meals, dietOpts = FALLBACK.dietary, guestSeq = 0;
function ready() {
  const names = [...document.querySelectorAll(".gname")].every(i => i.value.trim());
  $("add").disabled = !($("day").value >= TODAY && $("sitting").value && $("meal").value && names && !busy && !blocked);
  $("addGuest").disabled = blocked || document.querySelectorAll(".guest").length >= maxGuests;
}
function checks(box, items, name, keep) {
  box.replaceChildren(...items.map(d => {
    const l = document.createElement("label"); l.className = "chk";
    const c = document.createElement("input"); c.type = "checkbox"; c.name = name; c.value = d; c.checked = keep.includes(d);
    l.append(c, " " + d); return l;
  }));
}
function fillGuest(row) {
  const sel = row.querySelector("select"), was = sel.value;
  sel.replaceChildren(...mealOpts.map(m => new Option(m.text, m.value))); if (was) sel.value = was;
  const box = row.querySelector(".gdiet");
  checks(box, dietOpts, row.dataset.id + "_dietary", [...box.querySelectorAll("input:checked")].map(c => c.value));
}
function addGuest() {
  const row = document.createElement("div"); row.className = "guest"; row.dataset.id = "g" + guestSeq++;
  const name = document.createElement("input"); name.className = "gname"; name.name = row.dataset.id + "_name";
  name.placeholder = "Guest full name"; name.maxLength = 60;
  const meal = document.createElement("select"); meal.name = row.dataset.id + "_meal";
  const det = document.createElement("details"), sum = document.createElement("summary"), diet = document.createElement("div");
  sum.textContent = "Guest dietary requirements"; diet.className = "gdiet"; det.append(sum, diet);
  const rm = document.createElement("button"); rm.type = "button"; rm.textContent = "Remove guest";
  rm.onclick = () => { row.remove(); ready(); };
  row.append(name, meal, det, rm); $("guests").append(row); fillGuest(row); ready();
}
function setMaxGuests(n, unsure) {
  maxGuests = n;
  document.querySelectorAll(".guest").forEach((r, i) => { if (i >= n) r.remove(); });
  $("guestnote").textContent = n === 0 ? "No guests allowed for this sitting."
    : unsure ? "Guest limit unknown until this sitting opens (assumed " + n + ")."
    : "Up to " + n + " guest" + (n == 1 ? "" : "s") + " per member.";
  $("guestbox").hidden = n === 0;
  ready();
}
function hideGuests() {  // no sitting chosen yet: no guest option
  document.querySelectorAll(".guest").forEach(r => r.remove());
  $("guestbox").hidden = true;
  ready();
}
$("addGuest").addEventListener("click", addGuest);
hideGuests();
function fill(meals, dietary) {
  mealOpts = meals; dietOpts = dietary;
  $("meal").replaceChildren(...meals.map(m => new Option(m.text, m.value)));
  checks($("dietary"), dietary, "dietary", []);
  document.querySelectorAll(".guest").forEach(fillGuest);
  ready();
}
async function get(params) {
  busy++; $("bar").hidden = false;
  try {
    const r = await fetch("/options?" + new URLSearchParams(params));
    if (!r.ok) {
      const t = await r.text();
      let msg = t.slice(0, 100);
      try { msg = JSON.parse(t).error; } catch (e) {}  // the server sends {"error": "..."} for EPOS problems
      throw new Error(msg);
    }
    return await r.json();
  } finally { if (!--busy) $("bar").hidden = true; ready(); }
}
function sittings(list) {
  $("sitting").replaceChildren(new Option("Select a sitting...", ""), ...list.map(s => new Option(s, s)));
  $("sitting").disabled = false;
  ready();
}
let seq = 0;
$("day").addEventListener("change", async () => {
  const me = ++seq; blocked = false; fill(FALLBACK.meals, FALLBACK.dietary); info([]); $("start_at").value = ""; hideGuests();
  $("sitting").replaceChildren(new Option("Pick a date first", "")); $("sitting").disabled = true;
  if (!$("day").value) return;
  note("Asking EPOS for sittings (can take 30 s)...");
  try {
    const d = await get({day: $("day").value}); if (me != seq) return;
    if (!d.open) { sittings(GENERIC_SITTINGS); return note("Date not open on EPOS yet. Generic sittings shown; meal options below are defaults."); }
    sittings(d.sittings); note("Pick a sitting.");
  } catch (e) { sittings(GENERIC_SITTINGS); note("Could not ask EPOS (" + e.message.slice(0, 80) + "). Generic sittings shown."); }
});
$("sitting").addEventListener("change", async () => {
  if (!$("sitting").value || !$("day").value) return hideGuests();
  const me = ++seq; blocked = false; ready(); note("Asking EPOS for meal options...");
  try {
    const d = await get({day: $("day").value, sitting: $("sitting").value}); if (me != seq) return;
    if (!d.open) { setMaxGuests(2, true); return note("Sitting not found on EPOS; using default options."); }
    info(d.info);
    // an open sitting that shows no guest limit allows none; one that is not open yet may not show it until it opens
    setMaxGuests(d.max_guests != null ? d.max_guests : (d.bookable ? 0 : 2), d.max_guests == null && !d.bookable);
    if (d.opens_at) $("start_at").value = d.opens_at;
    const text = (d.info || []).join(" ");
    if (/closed on/i.test(text)) { blocked = true; note("This sitting has already closed, so it cannot be booked."); }
    else if (/you have [0-9]+ meals? booked/i.test(text)) { blocked = true; note("You already have a meal booked here."); }
    else if (d.bookable) { fill(d.meals, d.dietary); note("Options loaded from EPOS."); }
    else note("Not bookable yet, so meal options below are defaults. The request waits until it opens.");
    ready();  // blocked may have just changed
  } catch (e) { setMaxGuests(2, true); note("Could not load options (" + e.message.slice(0, 80) + "); using defaults."); }
});
$("f").addEventListener("input", ready);
$("f").addEventListener("submit", () => $("meal_label").value = $("meal").selectedOptions[0]?.text || "");
fill(FALLBACK.meals, FALLBACK.dietary);
</script>
</body></html>"""


app.jinja_env.filters["fromjson"] = json.loads


@app.get("/")
def index():
    return render_template_string(
        PAGE, rows=q("select * from requests order by day desc, id desc"), today=now().date().isoformat(),
        meals=MEALS, dietary=DIETARY, mail_on=mail_on(), mail_to=mail_cfg("MAIL_TO"), clock=now().strftime("%H:%M:%S"), fast=FAST_POLL, slow=SLOW_POLL)


@app.post("/add")
def add():
    f = request.form
    try:
        day = date.fromisoformat(f.get("day", ""))
    except ValueError:
        abort(400, "Pick a valid date.")
    sitting, meal, diet = f.get("sitting", "").strip(), f.get("meal", ""), f.getlist("dietary")
    if day < now().date():
        abort(400, "That date is in the past.")
    if not 0 < len(sitting) <= 100:
        abort(400, "Pick a sitting.")
    if not meal.isdigit():
        abort(400, "Pick a meal.")
    if len(diet) > 30 or any(len(d) > 60 for d in diet):
        abort(400, "Too many dietary options.")
    start_at = f.get("start_at", "").strip()
    if start_at:
        try:
            start = datetime.fromisoformat(start_at)
        except ValueError:
            abort(400, "Bad opening time.")
        # an opening time after the meal itself is nonsense (e.g. a stale line on the page): ignore it
        start_at = start.strftime("%Y-%m-%dT%H:%M") if start.date() <= day else ""
    guests = []
    for key in sorted(k for k in f if re.fullmatch(r"g\d+_name", k)):
        i = key.split("_")[0]
        g = {"name": f[key].strip(), "meal_type": f.get(f"{i}_meal", ""), "dietary": f.getlist(f"{i}_dietary")}
        if not 0 < len(g["name"]) <= 60:
            abort(400, "Every guest needs a name.")
        if not g["meal_type"].isdigit():
            abort(400, "Pick a meal for every guest.")
        if len(g["dietary"]) > 30 or any(len(d) > 60 for d in g["dietary"]):
            abort(400, "Too many dietary options.")
        guests.append(g)
    if len(guests) > MAX_GUESTS:
        abort(400, f"At most {MAX_GUESTS} guests.")
    q("insert into requests (day, sitting, meal_type, meal_label, dietary, guests, dry, start_at, status, message, errors, created, updated) "
      "values (?,?,?,?,?,?,?,?, 'waiting', 'queued', 0, ?, ?)", day.isoformat(), sitting, meal, f.get("meal_label", "")[:60],
      ",".join(diet), json.dumps(guests), int(bool(f.get("dry"))), start_at, now().isoformat(), now().isoformat())
    wake.set()
    return redirect("/", 303)


@app.get("/options")
def options():
    try:
        day = date.fromisoformat(request.args["day"])
    except (KeyError, ValueError):
        abort(400)
    sitting = request.args.get("sitting", "").strip()
    if sitting:
        return jsonify(call(epos.list_form_options, day, sitting))
    return jsonify(call(epos.list_sittings, day))


@app.post("/test-mail")
def test_mail():
    err = mail("test email", "If you can read this, email notifications work.")
    return Response("Test email sent." if err is None else f"Test email failed: {err}", 200 if err is None else 502,
                    mimetype="text/plain")


@app.post("/delete/<int:rid>")
def delete(rid):
    q("delete from requests where id=?", rid)
    return redirect("/", 303)


@app.get("/shot/<int:rid>")
def shot(rid):
    return send_from_directory(os.path.abspath(SHOTS), f"{rid}.png")


if __name__ == "__main__":
    for var in ("EPOS_USER", "EPOS_PASSWORD", "TOTP_SECRET", "UI_PASSWORD"):
        if not os.environ.get(var):
            sys.exit(f"Missing env var {var}")
    UI_USER, UI_PASSWORD = os.environ.get("UI_USER", "admin"), os.environ["UI_PASSWORD"]
    if len(UI_PASSWORD) < 12:
        sys.exit("UI_PASSWORD must be at least 12 characters")
    os.makedirs(SHOTS, exist_ok=True)
    q("create table if not exists requests (id integer primary key, day text, sitting text, meal_type text, "
      "meal_label text, dietary text, guests text, dry integer, start_at text, status text, message text, errors integer, created text, updated text)")
    try:  # databases created before guests existed
        q("alter table requests add column guests text")
    except sqlite3.OperationalError:
        pass
    threading.Thread(target=worker, daemon=True).start()
    serve(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
