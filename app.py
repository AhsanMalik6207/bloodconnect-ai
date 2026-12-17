"""BloodConnect AI: connect blood donors with patients (Streamlit + Supabase + Groq)."""
import hashlib
import json
import os
import re
from datetime import date, timedelta

import psycopg2
import streamlit as st
from groq import Groq
from psycopg2.extras import RealDictCursor

MODEL = "openai/gpt-oss-120b"  # open-weight model; "openai/gpt-oss-20b" is faster and cheaper
GROUPS = ["O-", "O+", "A-", "A+", "B-", "B+", "AB-", "AB+"]
CAN_RECEIVE = {  # red cell compatibility: patient group -> donor groups
    "O-": ["O-"], "O+": ["O+", "O-"], "A-": ["A-", "O-"], "A+": ["A+", "A-", "O+", "O-"],
    "B-": ["B-", "O-"], "B+": ["B+", "B-", "O+", "O-"], "AB-": ["AB-", "A-", "B-", "O-"],
    "AB+": GROUPS,
}
CITIES = sorted("""Abbottabad,Attock,Bahawalpur,Chiniot,Dera Ghazi Khan,Dera Ismail Khan,
Faisalabad,Gilgit,Gujranwala,Gujrat,Gwadar,Hafizabad,Hyderabad,Islamabad,Jhang,Jhelum,Karachi,
Kasur,Lahore,Larkana,Mandi Bahauddin,Mardan,Mirpur,Multan,Muzaffarabad,Nawabshah,Okara,Peshawar,
Quetta,Rahim Yar Khan,Rawalpindi,Sahiwal,Sargodha,Sheikhupura,Sialkot,Sukkur,
Swat,Wazirabad""".replace("\n", "").split(","))
URGENCY = ["Critical", "Urgent", "Planned"]
STATUS = ["Open", "Donor found", "Fulfilled", "Cancelled"]


# ---------- Database ----------
def secret(name):
    try:
        return st.secrets[name]
    except Exception:
        return os.environ[name]


def q(sql, args=()):
    con = psycopg2.connect(secret("DATABASE_URL"), cursor_factory=RealDictCursor,
                           connect_timeout=10)
    try:
        with con, con.cursor() as cur:
            cur.execute(sql.replace("?", "%s"), args)
            return cur.fetchall() if cur.description else None
    finally:
        con.close()


@st.cache_resource
def init_db():
    q("CREATE TABLE IF NOT EXISTS users(username TEXT PRIMARY KEY, salt BYTEA, pw BYTEA)")
    q("""CREATE TABLE IF NOT EXISTS donors(username TEXT PRIMARY KEY, name TEXT,
         blood TEXT, city TEXT, last_donation TEXT, available INTEGER, phone TEXT)""")
    q("""CREATE TABLE IF NOT EXISTS requests(id SERIAL PRIMARY KEY, owner TEXT, patient TEXT,
         blood TEXT, city TEXT, hospital TEXT, units INTEGER, urgency TEXT, note TEXT,
         status TEXT DEFAULT 'Open', created TIMESTAMPTZ DEFAULT now())""")
    q("""CREATE TABLE IF NOT EXISTS messages(id SERIAL PRIMARY KEY, request_id INTEGER,
         donor TEXT, sender TEXT, body TEXT, created TIMESTAMPTZ DEFAULT now())""")


    q("""CREATE TABLE IF NOT EXISTS contacts(requester TEXT, donor TEXT,
         status TEXT DEFAULT 'Pending', PRIMARY KEY(requester, donor))""")
    q("""CREATE TABLE IF NOT EXISTS reports(reporter TEXT, reported TEXT, reason TEXT,
         PRIMARY KEY(reporter, reported))""")
    # Block Supabase's public Data API; the app's own database login still works
    for table in ("users", "donors", "requests", "messages", "contacts", "reports"):
        q(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def hash_pw(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)


# ---------- AI ----------
def ask_ai(system, user, as_json=False):
    try:
        key = secret("GROQ_API_KEY")
        extra = {"response_format": {"type": "json_object"}} if as_json else {}
        res = Groq(api_key=key, timeout=30).chat.completions.create(
            model=MODEL, temperature=0.2, reasoning_effort="low",
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": user}], **extra)
        text = res.choices[0].message.content
        return json.loads(text) if as_json else text
    except Exception as e:
        st.warning(f"AI is unavailable ({type(e).__name__}). You can continue manually.")
        return None


# ---------- Helpers ----------
def find_donors(blood, city="", exclude=""):
    """Compatible, available, eligible donors. Exact blood group first."""
    groups = CAN_RECEIVE.get(blood, GROUPS)  # "Any" lists all groups
    marks = ",".join("?" * len(groups))
    cutoff = (date.today() - timedelta(days=90)).isoformat()
    rows = q(f"""SELECT * FROM donors WHERE available=1 AND blood IN ({marks})
                 AND username != ? AND (last_donation IS NULL OR last_donation <= ?)""",
             (*groups, exclude, cutoff))
    city = city.strip().lower()
    rows = [r for r in rows if city in r["city"].lower()]
    return sorted(rows, key=lambda r: (r["blood"] != blood, r["last_donation"] or ""))


def open_chat(request_id, donor):
    st.session_state.chat = (request_id, donor)
    st.session_state.go = "Messages"


def contact_statuses(user):
    rows = q("SELECT donor, status FROM contacts WHERE requester=?", (user,))
    return {r["donor"]: r["status"] for r in rows}


def ask_contact(user, donor):
    q("INSERT INTO contacts(requester,donor) VALUES(?,?) ON CONFLICT DO NOTHING", (user, donor))


def report_button(user, target, key):
    with st.popover("Report"):
        reason = st.selectbox("Reason", ["Fake profile", "Wrong number", "Asked for money",
                                         "Harassment"], key=f"why{key}")
        if st.button("Send report", key=f"rep{key}"):
            q("INSERT INTO reports VALUES(?,?,?) ON CONFLICT DO NOTHING", (user, target, reason))
            st.success("Report sent to the admin.")


def phone_access(user, d, statuses, key):
    """Show the number only if this donor accepted this user."""
    status = statuses.get(d["username"])
    if d["username"] == user:
        st.caption("This is your profile.")
    elif not d["available"]:
        st.caption("Not available right now.")
    elif status == "Accepted":
        st.code(d["phone"] or "No phone saved", language=None)
        if d["phone"]:
            number = re.sub(r"^0", "92", d["phone"].lstrip("+"))  # 03.. -> 923..
            st.link_button("Chat on WhatsApp", f"https://wa.me/{number}")
    elif status:
        st.caption(f"Contact request: {status.lower()}")
    else:
        st.button("Request phone number", key=key, on_click=ask_contact,
                  args=(user, d["username"]))
    if d["username"] != user:
        report_button(user, d["username"], key)


def set_contact(requester, donor, status):
    q("UPDATE contacts SET status=? WHERE requester=? AND donor=?", (status, requester, donor))


def contacts_page(user):
    st.subheader("People asking for your number")
    rows = q("SELECT * FROM contacts WHERE donor=? ORDER BY status DESC", (user,))
    if not rows:
        st.info("No contact requests yet.")
    for r in rows:
        with st.container(border=True):
            st.text(f"{r['requester']}  |  {r['status']}")
            c1, c2 = st.columns(2)
            c1.button("Accept", key=f"y{r['requester']}", on_click=set_contact,
                      args=(r["requester"], user, "Accepted"))
            c2.button("Decline or stop sharing", key=f"n{r['requester']}", on_click=set_contact,
                      args=(r["requester"], user, "Declined"))
            report_button(user, r["requester"], f"cr{r['requester']}")


# ---------- Pages ----------
def account_page():
    st.subheader("Sign in or create an account")
    with st.form("auth"):
        u = st.text_input("Username").strip().lower()
        p = st.text_input("Password (at least 8 characters)", type="password")
        mode = st.radio("Action", ["Sign in", "Create account"], horizontal=True)
        if st.form_submit_button("Continue"):
            row = q("SELECT * FROM users WHERE username=?", (u,))
            if mode == "Create account":
                if row or not u or len(p) < 8:
                    st.error("Choose an unused username and a password of 8+ characters.")
                    return
                salt = os.urandom(16)
                q("INSERT INTO users VALUES(?,?,?)", (u, salt, hash_pw(p, salt)))
            elif not row or hash_pw(p, bytes(row[0]["salt"])) != bytes(row[0]["pw"]):
                st.error("Wrong username or password.")
                return
            st.session_state.user = u
            st.rerun()


def donor_page(user):
    st.subheader("My donor profile")
    rows = q("SELECT * FROM donors WHERE username=?", (user,))
    d = dict(rows[0]) if rows else {}
    with st.form("donor"):
        name = st.text_input("Display name", d.get("name", ""))
        blood = st.selectbox("Blood group", GROUPS, GROUPS.index(d.get("blood", "O+")))
        saved = d.get("city", "").lower()
        city = st.selectbox("City", CITIES, placeholder="Select your city", index=next(
            (i for i, c in enumerate(CITIES) if c.lower() == saved), None))
        phone = st.text_input("Phone number", d.get("phone") or "",
                              placeholder="03001234567")
        donated = st.checkbox("I have donated before", bool(d.get("last_donation")))
        last = st.date_input("Last donation date (if any)", max_value=date.today(),
                             value=date.fromisoformat(d["last_donation"])
                             if d.get("last_donation") else date.today())
        available = st.checkbox("I am available to donate", bool(d.get("available", 1)))
        consent = st.checkbox("I am 18+ and agree to show my name, blood group and city, and my phone to the admin and people I accept")
        if st.form_submit_button("Save profile"):
            phone = re.sub(r"[\s()-]", "", phone)
            if not re.fullmatch(r"\+?[0-9]{10,15}", phone):
                st.error("Enter a valid phone number with 10 to 15 digits.")
            elif not (name.strip() and city and consent):
                st.error("Enter your name and city, and tick the consent box.")
            else:
                q("""INSERT INTO donors VALUES(?,?,?,?,?,?,?) ON CONFLICT(username) DO UPDATE SET
                     name=EXCLUDED.name, blood=EXCLUDED.blood, city=EXCLUDED.city,
                     last_donation=EXCLUDED.last_donation, available=EXCLUDED.available,
                     phone=EXCLUDED.phone""",
                  (user, name.strip(), blood, city,
                   last.isoformat() if donated else None, int(available), phone))
                st.success("Profile saved.")


def search_page():
    st.subheader("Find donors")
    c1, c2 = st.columns(2)
    blood = c1.selectbox("Donor blood group", [*GROUPS, "Any"], index=None,
                         placeholder="Select a blood group")
    city = c2.selectbox("City", CITIES, index=None, placeholder="All cities")
    if not blood:
        return  # show nothing until a blood group is selected
    user = st.session_state.user
    statuses = contact_statuses(user)
    donors = [d for d in q("SELECT * FROM donors ORDER BY city, name")
              if blood in ("Any", d["blood"])
              and (not city or d["city"].lower() == city.lower())]
    st.caption(f"{len(donors)} donor(s) found.")
    cutoff = (date.today() - timedelta(days=90)).isoformat()
    for d in donors:
        with st.container(border=True):
            recent = d["last_donation"] and d["last_donation"] > cutoff
            st.text(f"{d['name']}  |  {d['blood']}  |  {d['city']}"
                    + ("  |  Donated recently" if recent else ""))
            phone_access(user, d, statuses, f"f{d['username']}")


def request_page(user):
    st.subheader("Emergency blood request")
    s = st.session_state
    for k, v in {"patient": "", "blood": "O+", "city": None, "hospital": "",
                 "units": 1, "urgency": "Urgent", "note": ""}.items():
        s.setdefault(k, v)

    story = st.text_area("Describe the emergency in your own words (English or Urdu)",
                         placeholder="My father needs 2 bags of B+ at Civil Hospital, urgent")
    st.caption("This text is sent to Groq's AI service. Leave out ID numbers and phone numbers.")
    if st.button("Fill the form with AI") and story.strip():
        data = ask_ai(
            "Extract a blood request as JSON with keys patient, blood (one of "
            f"{GROUPS}), city, hospital, units (integer), urgency (one of {URGENCY}), "
            "note (short, clear English summary). Use null for anything not stated. "
            "Never guess the blood group.", story, as_json=True)
        if data:
            for k in ("patient", "hospital", "note"):
                s[k] = str(data.get(k) or "")
            found = str(data.get("city")).strip().lower()
            s.city = next((c for c in CITIES if c.lower() == found), None)
            if data.get("blood") in GROUPS:
                s.blood = data["blood"]
            else:
                st.warning("No blood group found. Select it yourself.")
            if data.get("urgency") in URGENCY:
                s.urgency = data["urgency"]
            if str(data.get("units")).isdigit():
                s.units = min(max(int(data["units"]), 1), 10)

    with st.form("request"):
        st.text_input("Patient name or initials", key="patient")
        st.selectbox("Blood group needed (confirm with the hospital)", GROUPS, key="blood")
        st.selectbox("City", CITIES, index=None, placeholder="Select a city", key="city")
        st.text_input("Hospital", key="hospital")
        st.number_input("Units", 1, 10, key="units")
        st.selectbox("Urgency", URGENCY, key="urgency")
        st.text_area("Details for donors", key="note")
        if st.form_submit_button("Submit request", type="primary"):
            if not (s.patient.strip() and s.city and s.hospital.strip()):
                st.error("Patient, city and hospital are required.")
            else:
                q("""INSERT INTO requests(owner,patient,blood,city,hospital,units,urgency,note)
                     VALUES(?,?,?,?,?,?,?,?)""",
                  (user, s.patient, s.blood, s.city, s.hospital, s.units,
                   s.urgency, s.note))
                st.success("Request submitted. Open 'Track requests' to see matching donors.")


def track_page(user):
    st.subheader("Track requests")
    mine = q("SELECT * FROM requests WHERE owner=? ORDER BY id DESC", (user,))
    if not mine:
        st.info("You have no requests yet.")
    for r in mine:
        with st.expander(f"#{r['id']}  {r['blood']} at {r['hospital']} ({r['status']})"):
            new = st.selectbox("Status", STATUS, STATUS.index(r["status"]), key=f"s{r['id']}")
            if new != r["status"]:
                q("UPDATE requests SET status=? WHERE id=?", (new, r["id"]))
                st.rerun()
            donors = find_donors(r["blood"], r["city"], exclude=user)
            st.write(f"**Smart matches: {len(donors)}**")
            for d in donors[:10]:
                st.button(f"Message {d['name']} ({d['blood']}, {d['city']})",
                          key=f"m{r['id']}-{d['username']}",
                          on_click=open_chat, args=(r["id"], d["username"]))
                phone_access(user, d, contact_statuses(user), f"c{r['id']}-{d['username']}")
            if st.button("Write an AI appeal to share", key=f"a{r['id']}"):
                text = ask_ai("Write a short, calm blood donation appeal in under 70 words. "
                              "Use only the facts given. Invent nothing.",
                              f"{r['blood']}, {r['units']} unit(s), {r['hospital']}, "
                              f"{r['city']}, urgency: {r['urgency']}")
                if text:
                    st.code(text, language=None, wrap_lines=True)

    st.subheader("Requests you can help with")
    me = q("SELECT * FROM donors WHERE username=? AND available=1", (user,))
    if not me:
        st.caption("Save an available donor profile to see matching requests.")
        return
    for r in q("""SELECT * FROM requests WHERE status='Open' AND owner!=?
                  AND lower(city)=lower(?) ORDER BY id DESC""", (user, me[0]["city"])):
        if me[0]["blood"] in CAN_RECEIVE[r["blood"]]:
            with st.container(border=True):
                st.text(f"{r['urgency']}: {r['blood']}, {r['units']} unit(s)\n"
                        f"{r['hospital']}, {r['city']}\n{r['note']}")
                st.button("I can help", key=f"h{r['id']}",
                          on_click=open_chat, args=(r["id"], user))


@st.fragment(run_every="5s")
def chat_box(user, request_id, donor):
    for m in q("SELECT * FROM messages WHERE request_id=? AND donor=? ORDER BY id",
               (request_id, donor)):
        with st.chat_message("user" if m["sender"] == user else "assistant"):
            st.text(f"{m['sender']}: {m['body']}")
    body = st.chat_input("Type a message", max_chars=500)
    if body:
        q("INSERT INTO messages(request_id,donor,sender,body) VALUES(?,?,?,?)",
          (request_id, donor, user, body))
        st.rerun(scope="fragment")


def messages_page(user):
    st.subheader("Messages")
    threads = [(t["request_id"], t["donor"]) for t in q(
        """SELECT DISTINCT m.request_id, m.donor FROM messages m
           JOIN requests r ON r.id=m.request_id WHERE m.donor=? OR r.owner=?""", (user, user))]
    current = st.session_state.get("chat")
    if current and current not in threads:
        threads.insert(0, current)
    if not threads:
        st.info("No conversations yet. Start one from 'Track requests'.")
        return
    pick = st.selectbox("Conversation", threads,
                        threads.index(current) if current in threads else 0,
                        format_func=lambda t: f"Request #{t[0]} with donor {t[1]}")
    st.session_state.chat = pick
    st.caption("Meet only at the hospital or blood bank. Never pay or ask money for blood.")
    chat_box(user, *pick)


def pending_count(user):
    return q("SELECT COUNT(*) AS n FROM contacts WHERE donor=? AND status='Pending'",
             (user,))[0]["n"]


def go(page):
    st.session_state.go = page


def home_page(user):
    st.subheader("Every donation can save a life")
    n = q("""SELECT (SELECT COUNT(*) FROM donors WHERE available=1) AS donors,
             (SELECT COUNT(*) FROM requests WHERE status='Open') AS open,
             (SELECT COUNT(*) FROM requests WHERE status='Fulfilled') AS done""")[0]
    c1, c2, c3 = st.columns(3)
    c1.metric("Available donors", n["donors"])
    c2.metric("Open requests", n["open"])
    c3.metric("Fulfilled requests", n["done"])
    b1, b2 = st.columns(2)
    b1.button("I need blood", type="primary", on_click=go, args=("Emergency request",))
    b2.button("I want to donate", on_click=go, args=("Donor profile",))
    waiting = pending_count(user)
    if waiting:
        st.warning(f"{waiting} contact request(s) are waiting for your reply.")
        st.button("Review them", on_click=go, args=("Contact requests",))


def remove_user(name):
    q("""DELETE FROM messages WHERE donor=? OR sender=? OR request_id IN
         (SELECT id FROM requests WHERE owner=?)""", (name, name, name))
    q("DELETE FROM contacts WHERE requester=? OR donor=?", (name, name))
    q("DELETE FROM reports WHERE reporter=? OR reported=?", (name, name))
    q("DELETE FROM requests WHERE owner=?", (name,))
    q("DELETE FROM donors WHERE username=?", (name,))
    q("DELETE FROM users WHERE username=?", (name,))


def account_settings(user):
    with st.expander("Change password"):
        old = st.text_input("Current password", type="password")
        new = st.text_input("New password (at least 8 characters)", type="password")
        if st.button("Change password"):
            row = q("SELECT * FROM users WHERE username=?", (user,))[0]
            if hash_pw(old, bytes(row["salt"])) != bytes(row["pw"]) or len(new) < 8:
                st.error("Check your current password and use 8+ characters for the new one.")
            else:
                salt = os.urandom(16)
                q("UPDATE users SET salt=?, pw=? WHERE username=?",
                  (salt, hash_pw(new, salt), user))
                st.success("Password changed.")
    with st.expander("Delete my account"):
        sure = st.checkbox("I understand this permanently removes my data")
        if st.button("Delete account", disabled=not sure):
            remove_user(user)
            st.session_state.clear()
            st.rerun()


def is_admin(user):
    try:
        return user == secret("ADMIN_USERNAME").strip().lower()
    except KeyError:
        return False


def admin_page(user):
    st.subheader("All donors")
    donors = q("SELECT * FROM donors ORDER BY city, name")
    st.caption(f"{len(donors)} donor(s) registered.")
    if donors:
        st.dataframe([{"Username": d["username"], "Name": d["name"], "Blood": d["blood"],
                       "City": d["city"], "Phone": d["phone"] or "Not saved",
                       "Last donation": d["last_donation"] or "None recorded",
                       "Available": "Yes" if d["available"] else "No"} for d in donors],
                     hide_index=True)
    st.subheader("Reported users")
    rows = q("SELECT * FROM reports ORDER BY reported")
    if not rows:
        st.info("No reports.")
    for r in rows:
        key = f"{r['reporter']}-{r['reported']}"
        with st.container(border=True):
            st.text(f"{r['reported']}: {r['reason']} (reported by {r['reporter']})")
            if st.button("Dismiss", key=f"d{key}"):
                q("DELETE FROM reports WHERE reporter=? AND reported=?",
                  (r["reporter"], r["reported"]))
                st.rerun()
            sure = st.checkbox("Confirm removal", key=f"s{key}")
            if r["reported"] != user and st.button("Remove user", key=f"x{key}",
                                                   disabled=not sure):
                remove_user(r["reported"])
                st.rerun()


# ---------- App ----------
st.set_page_config(page_title="BloodConnect AI", page_icon="🩸")
try:
    init_db()
except KeyError:
    st.error("DATABASE_URL is missing. Add it in Streamlit Settings > Secrets.")
    st.stop()
except psycopg2.OperationalError:
    if ".supabase.co:" in secret("DATABASE_URL"):
        st.error("DATABASE_URL is the direct connection. In Supabase, click Connect and "
                 "copy the Session pooler string (host ends in .pooler.supabase.com).")
    else:
        st.error("Cannot connect to the database. Check the password and pooler string, "
                 "and that your Supabase project is not paused.")
    st.stop()
st.title("🩸 BloodConnect AI")
st.caption("Find donors faster. Hospitals must test and crossmatch all blood before use.")

user = st.session_state.get("user")
if not user:
    account_page()
else:
    if "go" in st.session_state:
        st.session_state.page = st.session_state.pop("go")
    page = st.sidebar.radio("Menu", ["Home", "Donor profile", "Find donors", "Emergency request",
                                     "Track requests", "Messages",
                                     "Contact requests"]
                           + (["Admin"] if is_admin(user) else []), key="page")
    st.sidebar.caption(f"Signed in as {user}")
    waiting = pending_count(user)
    if waiting:
        st.sidebar.info(f"New contact requests: {waiting}")
    if st.sidebar.button("Sign out"):
        st.session_state.clear()
        st.rerun()
    if page == "Home":
        home_page(user)
    elif page == "Donor profile":
        donor_page(user)
        account_settings(user)
    elif page == "Find donors":
        search_page()
    elif page == "Emergency request":
        request_page(user)
    elif page == "Track requests":
        track_page(user)
    elif page == "Admin" and is_admin(user):
        admin_page(user)
    elif page == "Contact requests":
        contacts_page(user)
    else:
        messages_page(user)
