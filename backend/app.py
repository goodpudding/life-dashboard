import os
import re
import json
import pickle
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from flask import Flask, jsonify, request, send_from_directory
from googleapiclient.discovery import build

BASE_DIR = os.path.dirname(os.path.dirname(__file__))
WORKSPACE = os.path.dirname(BASE_DIR)
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
TOKEN_FILE = os.path.expanduser("~/cleowd-integrations/google-token.pickle")
DATA_DIR = os.path.join(BASE_DIR, "data")
STATE_FILE = os.path.join(DATA_DIR, "dashboard-state.json")

app = Flask(__name__, static_folder=FRONTEND_DIR, static_url_path="")
os.makedirs(DATA_DIR, exist_ok=True)

DEFAULT_STATE = {
    "daily": {
        "Brush teeth (AM)": False,
        "Brush teeth (PM)": False,
        "Drink water": False,
        "Dishes / kitchen reset": False,
        "Japanese practice": False,
        "Touch one important project": False,
        "Review calendar / priorities": False,
    }
}


def load_state():
    if not os.path.exists(STATE_FILE):
        save_state(DEFAULT_STATE)
        return DEFAULT_STATE
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def load_creds():
    if not os.path.exists(TOKEN_FILE):
        raise FileNotFoundError(f"Missing token file: {TOKEN_FILE}")
    with open(TOKEN_FILE, "rb") as token:
        return pickle.load(token)


def get_services():
    creds = load_creds()
    return build("calendar", "v3", credentials=creds), build("gmail", "v1", credentials=creds)


def classify_email(sender: str, subject: str):
    text = f"{sender} {subject}".lower()
    security_keywords = ["2-step verification", "security alert", "payment confirmation", "payment", "receipt", "verification"]
    calendar_keywords = ["invited", "invitation", "seminar", "meeting", "event", "appointment", "schedule", "rsvp", "showcase"]
    marketing_keywords = ["sale", "coupon", "promo", "promotion", "season tickets", "shop", "savings", "newsletter", "top post", "pre-approved"]

    if any(k in text for k in security_keywords):
        return "security"
    if any(k in text for k in calendar_keywords):
        return "calendar_candidate"
    if "nextdoor" in text or "linkedin" in text or any(k in text for k in marketing_keywords) or "no-reply" in text or "noreply" in text:
        return "marketing"
    if any(ch.isalpha() for ch in sender.split("<")[0]):
        return "person_or_org"
    return "other"


def safe_date_sort_key(value: str):
    try:
        return parsedate_to_datetime(value)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


def fetch_calendar():
    calendar, _ = get_services()
    now = datetime.now(timezone.utc)
    soon = now + timedelta(days=14)
    result = calendar.events().list(
        calendarId="primary",
        timeMin=now.isoformat(),
        timeMax=soon.isoformat(),
        maxResults=30,
        singleEvents=True,
        orderBy="startTime",
    ).execute()
    return [{
        "start": e.get("start", {}).get("dateTime", e.get("start", {}).get("date")),
        "summary": e.get("summary", "(No title)"),
        "location": e.get("location", ""),
    } for e in result.get("items", [])]


def fetch_emails():
    _, gmail = get_services()
    result = gmail.users().messages().list(userId="me", maxResults=50, q="in:inbox").execute()
    items = []
    for m in result.get("messages", []):
        msg = gmail.users().messages().get(userId="me", id=m["id"], format="metadata", metadataHeaders=["From", "Subject", "Date"]).execute()
        headers = msg.get("payload", {}).get("headers", [])
        sender = next((h["value"] for h in headers if h["name"].lower() == "from"), "(Unknown sender)")
        subject = next((h["value"] for h in headers if h["name"].lower() == "subject"), "(No subject)")
        date = next((h["value"] for h in headers if h["name"].lower() == "date"), "(No date)")
        labels = msg.get("labelIds", [])
        items.append({
            "id": m["id"],
            "from": sender,
            "subject": subject,
            "date": date,
            "labels": labels,
            "category": classify_email(sender, subject),
            "unread": "UNREAD" in labels,
        })
    items.sort(key=lambda x: safe_date_sort_key(x["date"]), reverse=True)
    return items


def read_checklist(path):
    items = []
    if not os.path.exists(path):
        return items
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            m = re.match(r"- \[( |x)\] (.+)", line.strip())
            if m:
                items.append({"text": m.group(2), "done": m.group(1) == "x"})
    return items


def read_lines(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.rstrip() for line in f if line.strip()]


def top_three_from_today(path):
    items = []
    section = None
    if not os.path.exists(path):
        return items
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if line.startswith('## '):
                section = line[3:]
                continue
            if section == 'Top 3':
                m = re.match(r"- \[( |x)\] (.+)", line)
                if m:
                    items.append({"text": m.group(2), "done": m.group(1) == 'x'})
    return items


def overdue_items():
    return [
        {"text": "Finish sister's birthday present", "why": "Original date was 2026-03-05"},
    ]


def infer_needs_attention(events, emails):
    items = []
    for e in events[:4]:
        items.append({"type": "calendar", "text": f"Upcoming: {e['summary']} — {e['start']}"})
    for e in emails:
        if e["category"] in ("security", "calendar_candidate"):
            items.append({"type": e["category"], "text": f"{e['subject']} ({e['from']})"})
    items.append({"type": "goal", "text": "Finish sister's birthday present — overdue, choose a finish date"})
    items.append({"type": "habit", "text": "Japanese practice — minimum 10-15 minutes today"})
    return items[:10]


@app.route('/api/summary')
def api_summary():
    try:
        events = fetch_calendar()
        emails = fetch_emails()
        state = load_state()
        daily_items = [{"text": k, "done": v} for k, v in state.get('daily', {}).items()]
        goals = read_lines(os.path.join(WORKSPACE, 'personal/goals/active-goals.md'))
        maintenance = read_lines(os.path.join(WORKSPACE, 'personal/maintenance/upcoming.md'))
        top3 = top_three_from_today(os.path.join(WORKSPACE, 'ops/today.md'))
        overdue = overdue_items()
        return jsonify({
            'ok': True,
            'generatedAt': datetime.now(timezone.utc).isoformat(),
            'calendar': events,
            'emails': emails,
            'daily': daily_items,
            'goals': goals,
            'maintenance': maintenance,
            'top3': top3,
            'overdue': overdue,
            'needsAttention': infer_needs_attention(events, emails),
            'counts': {
                'events': len(events),
                'emails': len(emails),
                'unread': sum(1 for e in emails if e['unread']),
                'dailyDone': sum(1 for item in daily_items if item['done']),
                'dailyTotal': len(daily_items),
            }
        })
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/checklist', methods=['POST'])
def api_checklist_post():
    data = request.get_json(force=True)
    state = load_state()
    item = data.get('item')
    done = bool(data.get('done'))
    if item in state.get('daily', {}):
        state['daily'][item] = done
        save_state(state)
        return jsonify({'ok': True})
    return jsonify({'ok': False, 'error': 'Unknown checklist item'}), 400


@app.route('/')
def root():
    return send_from_directory(FRONTEND_DIR, 'index.html')


@app.route('/<path:path>')
def static_proxy(path):
    return send_from_directory(FRONTEND_DIR, path)


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=8787, debug=False)
