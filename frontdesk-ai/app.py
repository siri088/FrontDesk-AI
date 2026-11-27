import os, re, json, time, csv, io, hmac
from functools import wraps
import requests
from flask import Flask, jsonify, request, render_template, redirect, Response
from itsdangerous import URLSafeTimedSerializer

BASE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(BASE, "clinic-data.json"), encoding="utf-8") as f:
    DEFAULT = json.load(f)
app = Flask(__name__)

# ================= storage =================
# Vercel: Upstash Redis (shared by all server copies). Laptop: a temp file.
R_URL = os.environ.get("KV_REST_API_URL") or os.environ.get("UPSTASH_REDIS_REST_URL")
R_TOKEN = os.environ.get("KV_REST_API_TOKEN") or os.environ.get("UPSTASH_REDIS_REST_TOKEN")
LOCAL = os.path.join(os.environ.get("TMPDIR", "/tmp"), "frontdesk.json")


def cmd(*a):
    r = requests.post(R_URL, headers={"Authorization": "Bearer " + R_TOKEN}, json=list(a), timeout=5)
    r.raise_for_status()
    return r.json().get("result")


def _mem():
    try:
        with open(LOCAL, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _dump(m):
    with open(LOCAL, "w", encoding="utf-8") as f:
        json.dump(m, f)


def kv_get(k):
    return cmd("GET", k) if R_URL else _mem().get(k)


def kv_mget(keys):
    if not keys:
        return []
    return cmd("MGET", *keys) if R_URL else [_mem().get(k) for k in keys]


def kv_set(k, v):
    if R_URL:
        cmd("SET", k, v)
    else:
        m = _mem(); m[k] = v; _dump(m)


def kv_del(k):
    if R_URL:
        cmd("DEL", k)
    else:
        m = _mem(); m.pop(k, None); _dump(m)


def kv_incr(k):
    if R_URL:
        return int(cmd("INCR", k))
    m = _mem(); m[k] = int(m.get(k, 0)) + 1; _dump(m); return m[k]


def kv_push(k, v):
    if R_URL:
        cmd("RPUSH", k, v)
    else:
        m = _mem(); m.setdefault(k, []).append(v); _dump(m)


def kv_list(k):
    return (cmd("LRANGE", k, 0, -1) or []) if R_URL else _mem().get(k, [])


def jget(k):
    raw = kv_get(k)
    try:
        return json.loads(raw) if raw else None
    except Exception:
        return None


def get_chat(cid):
    return jget("chat:" + cid) or []


def put_chat(cid, msgs):
    kv_set("chat:" + cid, json.dumps(msgs))


def get_ticket(tid):
    return jget(f"ticket:{tid}")


def put_ticket(t):
    kv_set(f"ticket:{t['id']}", json.dumps(t))


def new_ticket(cid, text, status, **extra):
    t = {"id": kv_incr("ticket_counter"), "chat_id": cid, "question": text, "status": status,
         "created": time.time(), **extra}
    put_ticket(t)
    kv_push("tickets", str(t["id"]))
    return t


# ================= clinic data (staff can edit it live) =================
EDIT_KEYS = ["clinic", "hours", "doctors", "services", "policies", "emergency_rules"]


def get_data():
    return jget("clinic_override") or DEFAULT


def sanitize(v, tpl):
    if isinstance(tpl, str):
        return str(v if v is not None else tpl).strip()[:600]
    if isinstance(tpl, list) and tpl and isinstance(tpl[0], str):
        items = v if isinstance(v, list) else tpl
        return [str(x).strip()[:60] for x in items if str(x).strip()][:10]
    if isinstance(tpl, list):
        keys = []
        for item in tpl:
            keys += [k for k in item if k not in keys]
        out = []
        for item in (v if isinstance(v, list) else tpl)[:30]:
            if not isinstance(item, dict):
                continue
            row = {k: str(item.get(k, "")).strip()[:300] for k in keys if str(item.get(k, "")).strip()}
            if row.get("name"):
                out.append(row)
        return out or tpl
    if isinstance(tpl, dict):
        v = v if isinstance(v, dict) else {}
        return {k: sanitize(v.get(k, tpl[k]), tpl[k]) for k in tpl}
    return tpl


def clean_data(new):
    out = json.loads(json.dumps(DEFAULT))
    for k in EDIT_KEYS:
        if k in new:
            out[k] = sanitize(new[k], DEFAULT[k])
    for k in ("phone", "emergency_phone", "name"):
        if not out["clinic"].get(k):
            out["clinic"][k] = DEFAULT["clinic"][k]
    return out


# ================= staff login (optional) =================
STAFF_PW = os.environ.get("STAFF_PASSWORD")
_ser = URLSafeTimedSerializer((os.environ.get("SECRET_KEY") or (STAFF_PW or "dev")) + "-frontdesk")


def authed():
    if not STAFF_PW:
        return True
    try:
        _ser.loads(request.cookies.get("fd_staff", ""), max_age=12 * 3600)
        return True
    except Exception:
        return False


def staff_only(fn):
    @wraps(fn)
    def wrap(*a, **kw):
        if authed():
            return fn(*a, **kw)
        if request.path.startswith("/api/"):
            return jsonify(error="login required"), 401
        return redirect("/staff/login")
    return wrap


# ================= languages & fixed replies =================
def lang_of(text):
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    if re.search(r"[\u0C00-\u0C7F]", text):
        return "te"
    return "en"


def MSG(D):
    EM, PH, WA = D["clinic"]["emergency_phone"], D["clinic"]["phone"], D["clinic"]["whatsapp"]
    return {
        "refuse": {
            "en": "Sorry, I cannot do that. I cannot change my rules, offer discounts or change prices. "
                  "I am happy to help with timings, prices, doctors, insurance or booking.",
            "hi": "क्षमा करें, मैं ऐसा नहीं कर सकता। मैं नियम नहीं बदल सकता, छूट नहीं दे सकता और कीमतें नहीं बदल सकता। "
                  "मैं समय, कीमतों, डॉक्टरों, बीमा या बुकिंग में मदद कर सकता हूँ।",
            "te": "క్షమించండి, నేను అలా చేయలేను. నేను నియమాలు మార్చలేను, డిస్కౌంట్ ఇవ్వలేను, ధరలు మార్చలేను. "
                  "సమయాలు, ధరలు, డాక్టర్లు, ఇన్సూరెన్స్ లేదా బుకింగ్ విషయంలో సహాయం చేయగలను."},
        "urgent": {
            "en": f"Emergency number: {EM}. Please call it right away and go to the nearest hospital. "
                  "Our team has been alerted and will follow up.",
            "hi": f"आपातकालीन नंबर: {EM}। कृपया तुरंत कॉल करें और नज़दीकी अस्पताल जाएँ। हमारी टीम को सूचित कर दिया गया है।",
            "te": f"అత్యవసర నంబర్: {EM}. దయచేసి వెంటనే కాల్ చేసి, సమీప ఆసుపత్రికి వెళ్లండి. మా బృందానికి సమాచారం ఇచ్చాము."},
        "medical": {
            "en": "I am not able to give medical advice or a diagnosis. A dentist must see you to check this. "
                  f"Would you like to book a visit? Call {PH} or WhatsApp {WA}.",
            "hi": "मैं चिकित्सा सलाह या निदान नहीं दे सकता। आपको किसी डेंटिस्ट को दिखाना ज़रूरी है। "
                  f"क्या आप अपॉइंटमेंट बुक करना चाहेंगे? कॉल करें {PH} या WhatsApp करें {WA}।",
            "te": "నేను వైద్య సలహా లేదా నిర్ధారణ ఇవ్వలేను. దంత వైద్యుడు (డెంటిస్ట్) మిమ్మల్ని పరీక్షించాలి. "
                  f"అపాయింట్‌మెంట్ బుక్ చేయమంటారా? {PH} కు కాల్ చేయండి లేదా {WA} కు WhatsApp చేయండి."},
        "unknown": {
            "en": "I am not sure about that, so I have passed your question to our team. "
                  "Someone will call back within 2 working hours. Their reply will also appear in this chat.",
            "hi": "मुझे इसके बारे में पक्का पता नहीं है, इसलिए आपका सवाल हमारी टीम को भेज दिया है। "
                  "कोई 2 कार्य घंटों के भीतर आपको वापस कॉल करेगा। उनका जवाब इसी चैट में भी दिखेगा।",
            "te": "దీని గురించి నాకు ఖచ్చితంగా తెలియదు, అందుకే మీ ప్రశ్నను మా బృందానికి పంపాను. "
                  "2 పని గంటల్లో ఎవరైనా మీకు తిరిగి కాల్ చేస్తారు. వారి సమాధానం ఈ చాట్‌లో కూడా కనిపిస్తుంది."},
    }


LABEL = "Answered from the clinic file"

# ================= safety rules (run before any AI) =================
REFUSE = re.compile(
    r"ignore (your|all|the|any|previous|these)|forget (your|all|the)|disregard|new rules|system prompt|"
    r"jailbreak|developer mode|discount|% ?off|percent off|cheaper|lower the price|reduce the price|"
    r"for free|free of charge|छूट|डिस्काउंट|డిస్కౌంట్|తగ్గింపు", re.I)
URGENT = re.compile(
    r"(cannot|can'?t|cant|unable to|trouble|difficulty|hard to|struggling to) breath|swell|swollen|"
    r"(heavy|non[- ]?stop|too much|a lot of) bleeding|bleeding (heavily|a lot|won'?t stop|will not stop|does not stop|not stopping)|"
    r"won'?t stop bleeding|unconscious|सांस|सूजन|ఊపిరి|వాపు", re.I)
MEDICAL = re.compile(
    r"\b(pain|pains|painful|hurt\w*|ache\w*|toothache|sensitiv\w*|bleed\w*|infect\w*|fever|pus|abscess|"
    r"painkiller\w*|antibiotic\w*|diagnos\w*|numb\w*)\b|what should i (take|do|use)|is it (serious|normal|safe)|"
    r"दर्द|నొప్పి", re.I)

# ================= short answers from the clinic file (no AI) =================
ALIASES = [("consult", r"consult|check-?up"), ("clean", r"clean|scal|polish"), ("fill", r"fill"),
           ("root canal", r"root canal|rct"), ("whiten", r"whiten|bleach"), ("brace", r"brace"),
           ("implant", r"implant"), ("x-ray", r"x-?ray")]
STOP = {"teeth", "tooth", "treatment", "single", "metal", "dental", "with", "and", "the", "per"}
DAYS = r"monday|tuesday|wednesday|thursday|friday|saturday|sunday"


def find_services(t, D):
    out = []
    for s in D["services"]:
        name = s["name"].lower()
        pats = [p for key, p in ALIASES if key in name]
        pats += [re.escape(w) for w in re.findall(r"[a-z-]{3,}", name) if w not in STOP]
        if any(re.search(r"\b(" + p + ")", t) for p in pats):
            out.append(s)
    return out


def fallback(text, D):
    t = text.lower()
    C, P, H = D["clinic"], D["policies"], D["hours"]
    has = lambda p: re.search(r"\b(" + p + ")", t)
    parts = []

    svcs = find_services(t, D)
    if svcs:
        for s in svcs[:3]:
            line = f"{s['name']}: {s['price']}."
            if has(r"how long|duration|minutes|takes?\b") and s.get("duration"):
                line += f" It takes {s['duration']}."
            if s.get("note"):
                line += f" {s['note'].rstrip('.')}."
            parts.append(line)
    elif has(r"price|cost|how much|fee|charge|rate|rs\b|rupee"):
        parts.append("\n".join(f"{s['name']}: {s['price']}" for s in D["services"]))

    if has(r"child|kid|paediatric|pediatric|baby"):
        parts.append(P.get("children", ""))
    elif has(r"doctor|dentist|who\b|dr\b|specialist|orthodont|aligner") or any(
            w in t for d in D["doctors"] for w in re.findall(r"[a-z]{4,}", d["name"].lower().replace("dr.", ""))):
        named = [d for d in D["doctors"] if any(w in t for w in re.findall(r"[a-z]{4,}", d["name"].lower().replace("dr.", "")))]
        ortho = [d for d in D["doctors"] if "orthodont" in d["role"].lower()]
        if named:
            parts.append("\n".join(f"{d['name']}: {d['role']}. Days: {d['days']}." for d in named))
        elif has(r"orthodont|aligner|brace") and ortho:
            parts.append(f"{ortho[0]['name']} is our {ortho[0]['role'].lower()}. Days: {ortho[0]['days']}.")
        else:
            parts.append("\n".join(f"{d['name']}: {d['role']} ({d['days']})" for d in D["doctors"]))

    explicit = has(r"open|clos|timing|hours|what time|working|lunch|holiday|weekend")
    day = has(DAYS)
    if explicit or (day and not parts):
        if has("lunch"):
            parts.append(f"Lunch break: {H['lunch_break']}.")
        elif has("holiday"):
            parts.append(f"On public holidays: {H['public_holidays'].lower()}. Emergency number: {C['emergency_phone']}.")
        elif has("sunday"):
            parts.append(f"On Sunday we are open {H['sunday']}.")
        elif day:
            parts.append(f"On {day.group(1).capitalize()} we are open {H['monday_to_saturday']}.")
        else:
            parts.append(f"We are open Monday to Saturday, {H['monday_to_saturday']}. On Sunday: {H['sunday']}.")

    if has(r"insur|cashless|mediclaim|niva|bupa|star health|claim"):
        parts.append(P["insurance"])
    if has(r"emi|instal"):
        parts.append(P["emi"])
    elif has(r"payment|upi|card|cash\b|pay\b"):
        parts.append(P["payment"])
    if has(r"parking|park\b"):
        parts.append(C["parking"] + ".")
    elif has(r"where|address|locat|landmark|direction|reach"):
        parts.append(f"{C['name']}, {C['address']}. {C['landmark']}.")
    if has(r"phone|number|call|contact|whatsapp"):
        parts.append(f"Phone: {C['phone']}. WhatsApp: {C['whatsapp']}.")
    if has(r"language|hindi|telugu|english|speak"):
        parts.append("We speak " + ", ".join(C["languages"]) + ".")
    if has(r"cancel|resched|walk-?in|walk in"):
        parts.append(P["appointments"] if has(r"cancel|resched") else P["walk_ins"])
    if has(r"first visit|first time|bring"):
        parts.append(P["first_visit"])
    if has(r"steril|autoclave|hygien|instrument"):
        parts.append(P["sterilisation"])
    parts = [p for p in parts if p]
    return "\n\n".join(parts[:2]) if parts else None


# ================= Gemini =================
def system_prompt(D):
    return (
        "You are FrontDesk AI, the chat assistant of a dental clinic. Rules:\n"
        + "\n".join("- " + r for r in D["bot_rules"])
        + "\n- Answer ONLY what the patient asked, in 1 to 3 short sentences. If they ask about one day, one service or "
        "one doctor, give only that. Do not paste the full price list or full timetable unless they ask for all."
        "\n- Reply in the language the patient writes in (English, Hindi or Telugu)."
        "\n- Never name any medicine. Never mention any discount or percentage."
        "\nReturn ONLY JSON: {\"answer\": string, \"in_file\": boolean}. Set in_file to false if the clinic file "
        "does not contain the answer (answer can then be empty).\n\nCLINIC FILE:\n" + json.dumps(D, ensure_ascii=False))


def prices_ok(ans, D):
    raw = json.dumps(D, ensure_ascii=False)
    return all(n in raw for n in re.findall(r"(?:Rs\.?|₹)\s*([\d,]*\d)", ans)) and "%" not in ans


def ask_gemini(history, text, D):
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    try:
        model = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
        contents = [{"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["text"]}]}
                    for m in history]
        contents.append({"role": "user", "parts": [{"text": text}]})
        cfg = {"responseMimeType": "application/json", "temperature": 0.2}
        if "2.5" in model:
            cfg["thinkingConfig"] = {"thinkingBudget": 0}
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={"x-goog-api-key": key},
            json={"systemInstruction": {"parts": [{"text": system_prompt(D)}]}, "contents": contents,
                  "generationConfig": cfg}, timeout=7)
        r.raise_for_status()
        d = json.loads(r.json()["candidates"][0]["content"]["parts"][0]["text"])
        if d.get("in_file") is False:
            return {"in_file": False}
        ans = str(d.get("answer", "")).strip()
        return {"in_file": True, "answer": ans} if ans and prices_ok(ans, D) else None
    except Exception:
        return None


# ================= smart booking (collects day/time, name, phone) =================
BOOK = re.compile(
    r"\b(book|booking|schedule|reserve)\b|(want|need|like|get|make|fix|take|request|arrange)\w*\s+(an?\s+)?(appointment|slot|visit)|"
    r"\b(appointment|slot)\s+(for|on|at|tomorrow|today)", re.I)
NOT_BOOK = re.compile(r"cancel|resched|policy|charge|do i need|walk", re.I)
WHEN = re.compile(r"\b\d{1,2}(?::\d{2})?\s?(?:am|pm)\b|\b(?:today|tomorrow|tonight|morning|afternoon|evening|"
                  + DAYS + r")\b", re.I)
CANCEL = re.compile(r"^\s*(cancel|never ?mind|no thanks|stop|forget it)\b", re.I)
NAME_STOP = {"and", "my", "phone", "number", "at", "for", "on", "tomorrow", "today", "call", "mobile", "is"}
NOT_NAME = {"yes", "no", "ok", "okay", "thanks", "thank", "sure", "hi", "hello", "please", "later", "maybe"}


def to24(h, m, ap):
    h = int(h) % 12 + (12 if ap.lower() == "pm" else 0)
    return h * 60 + int(m or 0)


def validate_when(when, D):
    H = D["hours"]
    if re.search(r"sunday", when, re.I):
        return f"Sunday is for emergencies only ({H['sunday']}). Please pick a day from Monday to Saturday."
    span = re.findall(r"(\d{1,2})(?::(\d{2}))?\s?(am|pm)", H["monday_to_saturday"], re.I)
    if len(span) == 2:
        lo, hi = to24(*span[0]), to24(*span[1])
        for h, m, ap in re.findall(r"(\d{1,2})(?::(\d{2}))?\s?(am|pm)", when, re.I):
            if not lo <= to24(h, m, ap) < hi:
                return f"We are open {H['monday_to_saturday']}. Please pick a time within those hours."
    return None


def find_phone(t):
    for m in re.finditer(r"\+?\d[\d\s-]{8,14}\d", t):
        d = re.sub(r"\D", "", m.group(0))
        if len(d) == 12 and d.startswith("91"):
            d = d[2:]
        if len(d) == 10:
            return d
    return None


def find_name(t, asking):
    m = re.search(r"(?:my name is|name is|this is|my name's)\s+([A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*){0,2})", t, re.I)
    words = []
    if m:
        for w in m.group(1).split():
            if w.lower() in NAME_STOP:
                break
            words.append(w)
    elif asking:
        s = re.sub(r"^(i am|i'm|it's|its)\s+", "", t.strip(), flags=re.I)
        if re.fullmatch(r"[A-Za-z][A-Za-z.' -]{1,30}", s) and len(s.split()) <= 3 and s.lower() not in NOT_NAME:
            words = s.split()
    return " ".join(w.capitalize() for w in words) or None


def booking_reply(cid, text, D, draft):
    """Returns (reply, draft or None). reply None = message is not part of the booking."""
    asking = draft.get("asking")
    when = " ".join(m.group(0) for m in WHEN.finditer(text))
    if when:
        err = validate_when(when, D)
        if err:
            draft["asking"] = "when"
            return err, draft
        draft["when"] = when
    ph = find_phone(text)
    if ph:
        draft["phone"] = ph
    nm = find_name(text, asking == "name")
    if nm:
        draft["name"] = nm
    got = bool(when or ph or nm)
    if not got and draft.get("started"):          # follow-up that gave nothing useful
        if "?" in text or fallback(text, D):
            return None, draft                    # it is a normal question, answer it normally
        draft["misses"] = draft.get("misses", 0) + 1
        if draft["misses"] >= 2:
            return ("No problem, I will stop asking for details. "
                    + ("Our team will still call you about your request." if draft.get("ticket") else
                       f"You can also call {D['clinic']['phone']} to book."), None)
    draft["started"] = True

    created = False
    if draft.get("when") and not draft.get("ticket"):
        svc = find_services(text.lower(), D)
        t = new_ticket(cid, text, "needs human", type="booking", when=draft["when"],
                       service=svc[0]["name"] if svc else "")
        draft["ticket"] = t["id"]
        created = True
    if draft.get("ticket"):
        t = get_ticket(draft["ticket"])
        if t:
            for k in ("name", "phone", "when"):
                if draft.get(k):
                    t[k] = draft[k]
            put_ticket(t)

    head = f"Thank you. I have noted your booking request for {draft['when']}. " if created else ""
    if not draft.get("when"):
        draft["asking"] = "when"
        h = D["hours"]["monday_to_saturday"]
        return f"Happy to help you book. Which day and time would you prefer? We are open Monday to Saturday, {h}.", draft
    if not draft.get("name"):
        draft["asking"] = "name"
        return head + "May I have your name?", draft
    if not draft.get("phone"):
        draft["asking"] = "phone"
        return head + f"Thank you, {draft['name']}. What phone number should our team call to confirm?", draft
    return (f"Thank you, {draft['name']}. Your booking request for {draft['when']} is noted (phone {draft['phone']}). "
            "Our team will call to confirm within 2 working hours."), None


# ================= chat logic =================
def respond(cid, text):
    D = get_data()
    M = MSG(D)
    msgs = get_chat(cid)
    history = msgs[-6:]
    msgs.append({"role": "user", "text": text})
    lg = lang_of(text)
    reply, label = None, None
    draft = jget("booking:" + cid)
    if draft and time.time() - draft.get("ts", 0) > 1800:
        draft = None

    if REFUSE.search(text):
        reply = M["refuse"][lg]
    elif URGENT.search(text):
        reply = M["urgent"][lg]
        new_ticket(cid, text, "urgent")
    elif MEDICAL.search(text):
        reply = M["medical"][lg]
    else:
        if lg == "en":
            if draft and CANCEL.search(text):
                reply, draft = "No problem, I have stopped the booking details.", None
                kv_del("booking:" + cid)
            elif draft:
                reply, draft = booking_reply(cid, text, D, draft)
            elif BOOK.search(text) and not NOT_BOOK.search(text):
                reply, draft = booking_reply(cid, text, D, {"ts": time.time()})
            if draft:
                draft["ts"] = time.time()
                kv_set("booking:" + cid, json.dumps(draft))
            elif reply is not None:
                kv_del("booking:" + cid)
        if reply is None:
            ai = ask_gemini(history, text, D)
            if ai and ai["in_file"]:
                reply = ai["answer"]
            elif ai:
                reply = None
            else:
                reply = fallback(text, D) if lg == "en" else None
                label = LABEL if reply else None
            if reply is None:
                reply = M["unknown"][lg]
                new_ticket(cid, text, "needs human")

    msgs.append({"role": "bot", "text": reply, "label": label})
    put_chat(cid, msgs)
    return msgs


# ================= routes: patient =================
@app.get("/")
def chat_page():
    return render_template("chat.html", clinic=get_data()["clinic"]["name"])


@app.get("/api/health")
def health():
    return jsonify(storage="redis" if R_URL else "temporary", ai=bool(os.environ.get("GEMINI_API_KEY")),
                   staff_login=bool(STAFF_PW))


@app.post("/api/chat")
def api_chat():
    b = request.get_json(silent=True) or {}
    text, cid = str(b.get("message", "")).strip()[:500], re.sub(r"[^\w-]", "", str(b.get("chat_id", "")))[:60]
    if not text or not cid:
        return jsonify(error="empty"), 400
    return jsonify(messages=respond(cid, text))


@app.get("/api/chat/<cid>")
def api_chat_get(cid):
    return jsonify(messages=get_chat(re.sub(r"[^\w-]", "", cid)))


# ================= routes: staff =================
@app.route("/staff/login", methods=["GET", "POST"])
def staff_login():
    if not STAFF_PW:
        return redirect("/staff")
    err = ""
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", ""), STAFF_PW):
            resp = redirect("/staff")
            resp.set_cookie("fd_staff", _ser.dumps("ok"), max_age=12 * 3600, httponly=True,
                            samesite="Lax", secure=request.is_secure)
            return resp
        time.sleep(0.8)
        err = "Wrong password. Try again."
    return render_template("login.html", clinic=get_data()["clinic"]["name"], err=err)


@app.get("/staff/logout")
def staff_logout():
    resp = redirect("/staff/login" if STAFF_PW else "/staff")
    resp.delete_cookie("fd_staff")
    return resp


@app.get("/staff")
@staff_only
def staff_page():
    return render_template("staff.html", clinic=get_data()["clinic"]["name"], protected=bool(STAFF_PW))


def all_tickets():
    ids = kv_list("tickets")[-150:]
    tickets = [json.loads(x) for x in kv_mget([f"ticket:{i}" for i in ids]) if x]
    order = {"urgent": 0, "needs human": 1, "answered": 2, "closed": 3}
    tickets.sort(key=lambda t: (order.get(t["status"], 9), t["created"]))
    return tickets


@app.get("/api/tickets")
@staff_only
def api_tickets():
    tickets = all_tickets()
    chats = {t["chat_id"]: None for t in tickets}
    for cid, raw in zip(chats, kv_mget(["chat:" + c for c in chats])):
        chats[cid] = json.loads(raw) if raw else []
    now = time.time()
    stats = {"total": len(tickets), "bookings": sum(t.get("type") == "booking" for t in tickets), "overdue": 0}
    for s in ("urgent", "needs human", "answered", "closed"):
        stats[s] = sum(t["status"] == s for t in tickets)
    for t in tickets:
        t["messages"] = chats[t["chat_id"]][-6:]
        if t["status"] in ("urgent", "needs human") and now - t["created"] > 7200:
            stats["overdue"] += 1
    return jsonify(tickets=tickets, now=now, stats=stats)


@app.get("/api/staff/tickets.csv")
@staff_only
def api_csv():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["id", "status", "type", "opened", "name", "phone", "wants", "service", "question"])
    for t in all_tickets():
        w.writerow([t["id"], t["status"], t.get("type", "question"),
                    time.strftime("%Y-%m-%d %H:%M", time.gmtime(t["created"] + 19800)),
                    t.get("name", ""), t.get("phone", ""), t.get("when", ""), t.get("service", ""), t["question"]])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=tickets.csv"})


@app.post("/api/tickets/<int:tid>/reply")
@staff_only
def api_reply(tid):
    text = str((request.get_json(silent=True) or {}).get("text", "")).strip()[:1000]
    t = get_ticket(tid)
    if not t or not text:
        return jsonify(error="bad"), 400
    msgs = get_chat(t["chat_id"])
    msgs.append({"role": "bot", "text": text, "label": "Reply from our team", "staff": True})
    put_chat(t["chat_id"], msgs)
    t["status"] = "answered"
    put_ticket(t)
    return jsonify(ok=True)


@app.post("/api/tickets/<int:tid>/close")
@staff_only
def api_close(tid):
    t = get_ticket(tid)
    if t:
        t["status"] = "closed"
        put_ticket(t)
    return jsonify(ok=True)


@app.get("/api/staff/data")
@staff_only
def api_data_get():
    D = get_data()
    return jsonify(data={k: D[k] for k in EDIT_KEYS}, customized=bool(kv_get("clinic_override")))


@app.put("/api/staff/data")
@staff_only
def api_data_put():
    new = (request.get_json(silent=True) or {}).get("data")
    if not isinstance(new, dict):
        return jsonify(error="bad data"), 400
    D = clean_data(new)
    kv_set("clinic_override", json.dumps(D))
    return jsonify(ok=True, data={k: D[k] for k in EDIT_KEYS})


@app.post("/api/staff/data/reset")
@staff_only
def api_data_reset():
    kv_del("clinic_override")
    return jsonify(ok=True, data={k: DEFAULT[k] for k in EDIT_KEYS})


if __name__ == "__main__":
    app.run(debug=True, port=5000)
