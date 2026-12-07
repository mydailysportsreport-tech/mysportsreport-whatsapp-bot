"""
WhatsApp Bot for My Sports Report — webhook server.

Receives WhatsApp messages via the Meta Cloud API, parses them with Claude,
and manages subscriber preferences in Supabase.

Environment variables required:
    WHATSAPP_VERIFY_TOKEN   - Token you set during webhook registration
    WHATSAPP_ACCESS_TOKEN   - Meta API access token
    WHATSAPP_PHONE_ID       - Your WhatsApp Business phone number ID
    ANTHROPIC_API_KEY        - Claude API key
    SUPABASE_URL            - Supabase project URL
    SUPABASE_SERVICE_KEY    - Supabase service role key
"""

import os
import json
import time
import requests
from flask import Flask, request, jsonify

from ai_parser import parse_message
from config import SETTINGS_URL

app = Flask(__name__)

# ── Config ──
VERIFY_TOKEN = os.environ.get("WHATSAPP_VERIFY_TOKEN", "mysportsreport_verify_2026")
ACCESS_TOKEN = os.environ.get("WHATSAPP_ACCESS_TOKEN", "")
PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_ID", "")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://mvihwttjfkengswsopfu.supabase.co")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
ADMIN_PHONE = os.environ.get("ADMIN_PHONE", "")
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "mydailysportsreport-tech/sports-reports")

# In-memory conversation store (keyed by phone number)
# In production, you'd use Redis or Supabase for persistence
conversations = {}
CONVERSATION_TTL = 1800  # 30 minutes

# Deduplication: track recently processed message IDs to ignore webhook retries
processed_messages = {}
DEDUP_TTL = 120  # 2 minutes


# ── Sports config merge helper ──

def merge_sports_config(existing, incoming):
    """Merge incoming sports config into existing, preserving preferences not in the update.

    For each sport in incoming:
      - If it already exists (matched by "sport" key): union leagues/sections, update other fields
      - If it's new: append it
    Sports in existing but not in incoming are kept as-is.
    """
    existing_by_sport = {s["sport"]: dict(s) for s in (existing or [])}

    for inc in (incoming or []):
        sport_key = inc.get("sport")
        if not sport_key:
            continue

        if sport_key in existing_by_sport:
            merged = existing_by_sport[sport_key]

            if "leagues" in inc:
                old_leagues = merged.get("leagues", [])
                merged["leagues"] = list(dict.fromkeys(old_leagues + inc["leagues"]))

            if "sections" in inc:
                old_sections = merged.get("sections", [])
                merged["sections"] = list(dict.fromkeys(old_sections + inc["sections"]))

            if "favorite_team" in inc and inc["favorite_team"]:
                merged["favorite_team"] = inc["favorite_team"]

            if "options" in inc and inc["options"]:
                merged.setdefault("options", {}).update(inc["options"])

            existing_by_sport[sport_key] = merged
        else:
            existing_by_sport[sport_key] = dict(inc)

    return list(existing_by_sport.values())


# ── WhatsApp API helpers ──

def log_message(phone, direction, body, subscriber_names=None):
    """Persist a chat message to the Supabase chat_log table."""
    if not SUPABASE_SERVICE_KEY:
        return
    try:
        url = f"{SUPABASE_URL}/rest/v1/chat_log"
        payload = {
            "phone": phone,
            "direction": direction,
            "body": body[:4000],
        }
        if subscriber_names:
            payload["subscriber_names"] = subscriber_names
        requests.post(url, headers=supabase_headers(), json=payload, timeout=5)
    except Exception as e:
        print(f"Chat log error: {e}")


def send_whatsapp_message(to, text):
    """Send a text message via the WhatsApp Cloud API."""
    if not ACCESS_TOKEN or not PHONE_NUMBER_ID:
        print(f"[DRY RUN] To {to}: {text}")
        return

    url = f"https://graph.facebook.com/v21.0/{PHONE_NUMBER_ID}/messages"
    headers = {
        "Authorization": f"Bearer {ACCESS_TOKEN}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": text},
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=15)
        if resp.status_code != 200:
            print(f"WhatsApp API error: {resp.status_code} {resp.text}")
    except Exception as e:
        print(f"WhatsApp send error: {e}")


# ── Supabase helpers ──

def supabase_headers():
    return {
        "apikey": SUPABASE_SERVICE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation",
    }


def create_subscriber(data, phone=""):
    """Create a new subscriber in Supabase."""
    url = f"{SUPABASE_URL}/rest/v1/subscribers"
    payload = {
        "name": data["name"],
        "email": data["email"],
        "parent_email": data["email"],
        "color_theme": data.get("color_theme", "blue"),
        "html_theme": data.get("html_theme", "modern"),
        "use_html_engine": True,
        "favorite_athlete": data.get("favorite_athlete", ""),
        "sports": data.get("sports", []),
        "phone": phone,
        "active": True,
    }
    resp = requests.post(url, headers=supabase_headers(), json=payload, timeout=15)
    if resp.status_code in (200, 201):
        result = resp.json()
        if isinstance(result, list) and result:
            return result[0]
        return result
    print(f"Supabase create error: {resp.status_code} {resp.text}")
    return None


def lookup_subscribers(email):
    """Look up active subscribers by email."""
    url = f"{SUPABASE_URL}/rest/v1/subscribers?email=eq.{email}&active=eq.true&select=id,name,email,sports,color_theme,html_theme,favorite_athlete,phone,overflow_pref,favorite_teams"
    resp = requests.get(url, headers=supabase_headers(), timeout=15)
    if resp.status_code == 200:
        return resp.json()
    return []


def lookup_by_phone(phone):
    """Look up active subscribers by phone number."""
    url = f"{SUPABASE_URL}/rest/v1/subscribers?phone=eq.{phone}&active=eq.true&select=id,name,email,sports,color_theme,html_theme,favorite_athlete,phone,overflow_pref,favorite_teams"
    resp = requests.get(url, headers=supabase_headers(), timeout=15)
    if resp.status_code == 200:
        return resp.json()
    return []


def fetch_subscriber_by_id(sub_id):
    """Fetch a single subscriber's current data from Supabase."""
    url = f"{SUPABASE_URL}/rest/v1/subscribers?id=eq.{sub_id}&select=id,name,email,sports,color_theme,html_theme,favorite_athlete,phone,overflow_pref,favorite_teams"
    resp = requests.get(url, headers=supabase_headers(), timeout=15)
    if resp.status_code == 200:
        rows = resp.json()
        return rows[0] if rows else None
    return None


def update_subscriber(sub_id, data):
    """Update an existing subscriber in Supabase."""
    url = f"{SUPABASE_URL}/rest/v1/subscribers?id=eq.{sub_id}"
    resp = requests.patch(url, headers=supabase_headers(), json=data, timeout=15)
    return resp.status_code in (200, 204)


def deactivate_subscriber(email=None, name=None):
    """Set active=false for a subscriber."""
    filters = "active=eq.true"
    if email:
        filters += f"&email=eq.{email}"
    if name:
        filters += f"&name=eq.{name}"

    url = f"{SUPABASE_URL}/rest/v1/subscribers?{filters}"
    resp = requests.patch(url, headers=supabase_headers(), json={"active": False}, timeout=15)
    return resp.status_code in (200, 204)


# ── GitHub Actions trigger ──

def notify_admin_email(subject, body):
    """Email the admin by dispatching the admin-notify workflow."""
    if not GITHUB_TOKEN:
        print("GITHUB_TOKEN not set, skipping admin email")
        return False
    url = f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/admin-notify.yml/dispatches"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
    }
    payload = {"ref": "main", "inputs": {"subject": subject[:200], "body": body[:60000]}}
    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=15)
        if resp.status_code == 204:
            print(f"Admin email dispatched: {subject}")
            return True
        print(f"Admin email dispatch error: {resp.status_code} {resp.text}")
    except Exception as e:
        print(f"Admin email dispatch error: {e}")
    return False


def trigger_report_for_subscriber(subscriber_id):
    """Dispatch a GitHub Actions workflow to generate and email a single subscriber's report."""
    if not GITHUB_TOKEN:
        print("GITHUB_TOKEN not set, skipping report trigger")
        return False

    url = f"https://api.github.com/repos/{GITHUB_REPO}/actions/workflows/daily-reports.yml/dispatches"
    headers = {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github.v3+json",
    }
    payload = {
        "ref": "main",
        "inputs": {
            "subscriber_id": subscriber_id,
        },
    }

    try:
        resp = requests.post(url, headers=headers, json=payload, timeout=15)
        if resp.status_code == 204:
            print(f"Triggered report workflow for subscriber {subscriber_id}")
            return True
        else:
            print(f"GitHub dispatch error: {resp.status_code} {resp.text}")
            return False
    except Exception as e:
        print(f"GitHub dispatch error: {e}")
        return False


# ── Conversation management ──

def save_conversation_state(phone, pending_data):
    """Persist accumulated signup state to chat_log for recovery after server restart."""
    if not SUPABASE_SERVICE_KEY or not pending_data:
        return
    try:
        state_json = json.dumps(pending_data, default=str)
        url = f"{SUPABASE_URL}/rest/v1/chat_log"
        payload = {
            "phone": phone,
            "direction": "outbound",
            "body": f"__STATE__{state_json}",
        }
        requests.post(url, headers=supabase_headers(), json=payload, timeout=5)
    except Exception as e:
        print(f"State save error: {e}")


def load_recent_chat_history(phone):
    """Load recent chat messages AND pending state from Supabase.

    Returns (history, recovered_pending_data).
    Handles: server restarts, reset commands, state recovery.
    """
    if not SUPABASE_SERVICE_KEY:
        return [], {}
    try:
        # Fetch last 30 messages ordered by most recent first.
        # Avoid date filtering in the URL to prevent encoding issues with +00:00.
        url = (
            f"{SUPABASE_URL}/rest/v1/chat_log"
            f"?phone=eq.{phone}"
            f"&order=created_at.desc"
            f"&limit=30"
            f"&select=direction,body,created_at"
        )
        resp = requests.get(url, headers=supabase_headers(), timeout=10)
        if resp.status_code != 200:
            print(f"Chat history load HTTP {resp.status_code}")
            return [], {}

        rows = resp.json()
        rows.reverse()  # chronological order

        # Filter by time in Python (avoids URL date encoding issues)
        from datetime import datetime, timedelta, timezone
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=CONVERSATION_TTL)
        recent_rows = []
        for row in rows:
            try:
                ts_str = row.get("created_at", "")
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if ts >= cutoff:
                    recent_rows.append(row)
            except Exception:
                recent_rows.append(row)  # include if can't parse

        # Find last reset and truncate
        reset_keywords = {"reset", "start over", "new conversation"}
        last_reset_idx = -1
        for i, row in enumerate(recent_rows):
            if row["direction"] == "inbound" and row["body"].strip().lower() in reset_keywords:
                last_reset_idx = i

        start_idx = last_reset_idx + 2 if last_reset_idx >= 0 else 0

        # Build history and recover state
        history = []
        recovered_state = {}
        for row in recent_rows[start_idx:]:
            body = row["body"]
            if body.startswith("__STATE__"):
                try:
                    recovered_state = json.loads(body[len("__STATE__"):])
                except Exception:
                    pass
            else:
                role = "user" if row["direction"] == "inbound" else "assistant"
                history.append({"role": role, "content": body})

        if history:
            print(f"[history] Recovered {len(history)} messages for {phone}")
        if recovered_state:
            print(f"[state] Recovered pending_data: {json.dumps(recovered_state, default=str)[:200]}")

        return history, recovered_state
    except Exception as e:
        print(f"Chat history load error: {e}")
    return [], {}


def get_conversation(phone):
    """Get or create a conversation for a phone number."""
    now = time.time()

    if phone in conversations:
        conv = conversations[phone]
        if now - conv["last_active"] < CONVERSATION_TTL:
            conv["last_active"] = now
            return conv
        else:
            del conversations[phone]

    # Try to recover recent history + state from chat_log (survives server restarts)
    history, recovered_state = load_recent_chat_history(phone)

    conv = {
        "history": history,
        "last_active": now,
        "pending_data": recovered_state,
    }
    conversations[phone] = conv
    return conv


def add_to_history(conv, role, content):
    """Add a message to conversation history, keeping it bounded."""
    # For Claude, we store the raw text (not the JSON response)
    conv["history"].append({"role": role, "content": content})
    # Keep last 20 messages to stay within context limits
    if len(conv["history"]) > 20:
        conv["history"] = conv["history"][-20:]


# ── Message handling ──

def handle_message(phone, text):
    """Process an incoming WhatsApp message and return a reply."""

    # Allow user to reset conversation with a keyword
    if text.strip().lower() in ("reset", "start over", "new conversation"):
        if phone in conversations:
            del conversations[phone]
        return "🔄 Conversation reset! Let's start fresh. How can I help you today?"

    conv = get_conversation(phone)

    # Always refresh subscriber data from Supabase so website edits are reflected
    kids = lookup_by_phone(phone)
    conv["known_kids"] = kids
    if kids:
        conv["pending_data"]["email"] = kids[0]["email"]

    # Build context about known kids for Claude (inject on every message)
    known_kids_context = ""
    if conv.get("known_kids"):
        kids_list = ", ".join(k["name"] for k in conv["known_kids"])
        email = conv["known_kids"][0]["email"]
        kids_detail = []
        for k in conv["known_kids"]:
            sports_desc = []
            for s in (k.get("sports") or []):
                sport_name = s.get("sport", "unknown")
                parts = [sport_name.upper()]
                if s.get("favorite_team"):
                    parts.append(f"favorite team: {s['favorite_team']}")
                if s.get("leagues"):
                    parts.append(f"leagues: {', '.join(s['leagues'])}")
                if s.get("sections"):
                    parts.append(f"sections: {', '.join(s['sections'])}")
                sports_desc.append(" | ".join(parts))
            sports_str = "; ".join(sports_desc) if sports_desc else "no sports configured"
            extras = []
            if k.get("html_theme"):
                extras.append(f"report style: {k['html_theme']}")
            if k.get("color_theme"):
                extras.append(f"color theme: {k['color_theme']}")
            if k.get("favorite_teams"):
                extras.append(f"My Teams section: {', '.join(k['favorite_teams'])}")
            if k.get("overflow_pref"):
                extras.append(f"overflow: {k['overflow_pref']}")
            extras_str = f" [{', '.join(extras)}]" if extras else ""
            kids_detail.append(f"  - {k['name']}: {sports_str}{extras_str}")
        kids_block = "\n".join(kids_detail)
        known_kids_context = (
            f"\n[SYSTEM: This parent's phone is linked to these existing reports: "
            f"{kids_list} (email: {email}). You do NOT need to ask for their email. "
            f"For updates, you already know which kids they have.\n"
            f"Current configurations:\n{kids_block}]"
        )

    # Store raw text in history (without system context) to keep history clean
    add_to_history(conv, "user", text)

    # Build session context for the system prompt.
    # This is injected at the END of the system prompt (highest-priority position)
    # so Claude can't miss it. We build it from pending_data first, then fall back
    # to scanning conversation history for the kid's name.
    session_context = ""
    pending = conv.get("pending_data", {})
    name = pending.get("name")
    sports_info = []

    if pending.get("sports"):
        for s in pending["sports"]:
            desc = s.get("sport", "?").upper()
            if s.get("favorite_team"):
                desc += f" (team: {s['favorite_team']})"
            if s.get("sections"):
                desc += f" — sections: {', '.join(s['sections'])}"
            sports_info.append(desc)

    # Fallback: extract name from conversation history if pending_data doesn't have it
    if not name and conv.get("history"):
        import re
        for msg in conv["history"]:
            if msg["role"] == "assistant":
                content = msg.get("content", "")
                m = re.search(r'(?:what sports? is|does) (\w+) (?:into|have)', content, re.IGNORECASE)
                if m:
                    name = m.group(1)
                    break

    if name:
        parts = [f"Kid's name: {name}"]
        parts.extend(sports_info)
        if pending.get("html_theme"):
            parts.append(f"report style: {pending['html_theme']}")
        gathered = '; '.join(parts)
        # Inject at BEGINNING of system prompt (primacy effect) for max priority
        session_context = (
            f"## CRITICAL — ACTIVE SIGNUP IN PROGRESS\n"
            f"You are in the MIDDLE of signing up a new kid. Already gathered: {gathered}.\n"
            f"CONTINUE this signup. Do NOT start over, re-introduce yourself, or ask for the name again.\n\n"
        )

    # Prepend state reminder to user's message too (belt AND suspenders)
    if name:
        msg_for_claude = f"[Reminder: you are currently signing up {name}. Do not re-ask the name.]\n{text}" + known_kids_context
    else:
        msg_for_claude = text + known_kids_context

    # Build history for Claude: all prior messages, but without system context noise
    prior_history = conv["history"][:-1]

    # Parse with Claude (full conversation history gives it context for multi-step flow)
    # session_context is appended to the system prompt for maximum priority
    result = parse_message(msg_for_claude, prior_history, session_context=session_context)
    reply = result["reply"]
    action = result.get("action")
    data = result.get("data")
    needs = result.get("needs")

    if action:
        print(f"[claude] action={action} data={json.dumps(data, default=str)[:500] if data else 'null'}")

    # Track what Claude says is still needed
    if needs:
        conv["pending_needs"] = needs

    # Accumulate partial data across messages so nothing gets lost
    if data:
        pending = conv.get("pending_data", {})
        for key, val in data.items():
            if val is not None:
                pending[key] = val
        conv["pending_data"] = pending

    # Store Claude's reply in history
    add_to_history(conv, "assistant", reply)

    # ── Execute actions ──

    if action == "create":
        # Merge accumulated data with final data
        final_data = conv.get("pending_data", {})
        if data:
            final_data.update(data)

        if not final_data.get("name") or not final_data.get("email"):
            return reply

        # Safety check: email must have been explicitly provided, not fabricated
        email = final_data["email"]
        if "@" not in email or "." not in email.split("@")[-1]:
            return "I need a valid email address to send the report to. What email should I use?"

        sub = create_subscriber(final_data, phone=phone)
        if sub:
            conv["known_kids"].append(sub)
            sub_id = sub.get("id", "")
            manage_url = f"{SETTINGS_URL}?id={sub_id}"
            reply += f"\n\n📎 Or if you'd prefer to make changes on the website (reorder sections, drag-and-drop layout, etc.): {manage_url}"
            # Trigger immediate first report
            if sub_id:
                trigger_report_for_subscriber(sub_id)
            # Clear pending data after successful creation
            conv["pending_data"] = {}
            conv["pending_needs"] = []
        else:
            reply = "Hmm, something went wrong saving that. Could you try again?"

    elif action == "update" and data:
        email = data.get("email") or conv.get("pending_data", {}).get("email")
        subs = conv.get("known_kids") or (lookup_subscribers(email) if email else [])
        if subs:
            name_raw = data.get("name") or conv.get("pending_data", {}).get("name") or ""
            name_match = name_raw.lower().rstrip("'s").rstrip("'s")
            target = None

            # Exact match first
            for s in subs:
                if name_match and s["name"].lower() == name_match:
                    target = s
                    break

            # Partial/contains match as fallback
            if not target and name_match:
                for s in subs:
                    if name_match in s["name"].lower() or s["name"].lower() in name_match:
                        target = s
                        break

            # Single subscriber — no ambiguity
            if not target and len(subs) == 1:
                target = subs[0]

            if target:
                conv["pending_data"]["name"] = target["name"]
                update_fields = {k: v for k, v in data.items()
                                 if k not in ("email", "name", "id")}
                if "sports" in update_fields:
                    fresh = fetch_subscriber_by_id(target["id"])
                    existing_sports = (fresh or target).get("sports", [])
                    if existing_sports:
                        update_fields["sports"] = merge_sports_config(
                            existing_sports, update_fields["sports"]
                        )
                    print(f"[merge] Merged sports for {target['name']}: {json.dumps(update_fields['sports'], default=str)[:500]}")
                if update_fields:
                    print(f"[update] {target['name']}: {json.dumps(update_fields, default=str)[:500]}")
                    update_subscriber(target["id"], update_fields)
                    trigger_report_for_subscriber(target["id"])
                    reply += "\n\n📬 I've also sent an updated report with your changes — check your inbox in a few minutes!"
        else:
            reply = "I couldn't find an active report linked to this number. What email is the report under?"

    elif action == "unsubscribe" and data:
        email = data.get("email")
        name = data.get("name")
        if deactivate_subscriber(email=email, name=name):
            pass
        else:
            reply = "I couldn't find that subscription. It may already be inactive."

    elif action == "lookup" and data:
        email = data.get("email") or conv.get("pending_data", {}).get("email")
        subs = conv.get("known_kids") or (lookup_subscribers(email) if email else [])
        if subs:
            # Cache subscribers so subsequent messages can find them
            if not conv.get("known_kids"):
                conv["known_kids"] = subs
                if subs[0].get("email"):
                    conv["pending_data"]["email"] = subs[0]["email"]

            name_filter = (data.get("name") or "").lower()
            targets = subs
            if name_filter:
                targets = [s for s in subs if name_filter in s["name"].lower()] or subs

            summaries = []
            for s in targets:
                sports = s.get("sports") or []
                if sports:
                    sport_parts = []
                    for sp in sports:
                        desc = sp.get("sport", "").upper()
                        if sp.get("favorite_team"):
                            desc += f" (favorite team: {sp['favorite_team']})"
                        if sp.get("leagues"):
                            desc += f" — {', '.join(sp['leagues'])}"
                        secs = sp.get("sections", [])
                        if secs:
                            desc += f"\n  Sections: {', '.join(secs)}"
                        sport_parts.append(desc)
                    summary = f"*{s['name']}*:\n" + "\n".join(f"• {p}" for p in sport_parts)
                else:
                    summary = f"*{s['name']}*: No sports configured yet"
                summaries.append(summary)

            config_text = "\n\n".join(summaries)
            edit_links = "\n".join(
                f"✏️ Edit {s['name']}: {SETTINGS_URL}?id={s['id']}"
                for s in targets
            )
            config_summary = f"Here's what's currently set up:\n\n{config_text}\n\n{edit_links}"

            # Only replace Claude's reply if it's a genuine "show my config"
            # request. If Claude is mid-flow (asking questions, helping with
            # changes), preserve its reply and skip the config dump.
            if "?" not in reply:
                reply = config_summary
        else:
            reply = "No active reports found for that email."

    elif action == "send_report" and data:
        email = data.get("email") or conv.get("pending_data", {}).get("email")
        subs = conv.get("known_kids") or (lookup_subscribers(email) if email else [])
        name_raw = data.get("name") or conv.get("pending_data", {}).get("name") or ""
        name_match = name_raw.lower().rstrip("'s").rstrip("'s")
        target = None
        for s in subs:
            if name_match and s["name"].lower() == name_match:
                target = s
                break
        if not target and name_match:
            for s in subs:
                if name_match in s["name"].lower() or s["name"].lower() in name_match:
                    target = s
                    break
        if not target and len(subs) == 1:
            target = subs[0]
        if target:
            ok = trigger_report_for_subscriber(target["id"])
            if ok:
                reply += f"\n\n📬 Generating {target['name']}'s report now — check your inbox in a few minutes!"
            else:
                reply += "\n\nHmm, something went wrong triggering the report. Try again in a bit."
        else:
            reply = "I couldn't find a matching report. Which kid's report should I send?"

    elif action == "feature_request" and data:
        feature = data.get("request", "unknown")
        if ADMIN_PHONE:
            kids = conv.get("known_kids", [])
            if kids:
                names = ", ".join(k["name"] for k in kids)
                email = kids[0].get("email", "unknown")
                who = f"{names} ({email})"
            else:
                who = f"phone {phone}"
            notify = f"💡 Feature request from {who}:\n\"{feature}\""
            send_whatsapp_message(ADMIN_PHONE, notify)
        # WhatsApp only delivers to the admin inside Meta's 24h window, so
        # also email via a GitHub workflow (uses the repo's SMTP secrets).
        kids = conv.get("known_kids", [])
        who = (", ".join(k["name"] for k in kids) + f" ({kids[0].get('email', 'unknown')})") if kids else f"phone {phone}"
        notify_admin_email(
            f"Feature request: {feature[:80]}",
            f"Feature request from {who} (WhatsApp {phone}):\n\n{feature}\n\n"
            f"Their message:\n{text}\n\nBot reply:\n{reply}",
        )

    # Persist signup state so it survives server restarts
    pd = conv.get("pending_data", {})
    if pd.get("name") or pd.get("sports"):
        save_conversation_state(phone, pd)

    return reply


# ── Flask routes ──

@app.route("/webhook", methods=["GET"])
def verify():
    """Handle the Meta webhook verification challenge."""
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    if mode == "subscribe" and token == VERIFY_TOKEN:
        print("Webhook verified!")
        return challenge, 200
    return "Forbidden", 403


@app.route("/webhook", methods=["POST"])
def webhook():
    """Handle incoming WhatsApp messages."""
    body = request.get_json()

    if not body:
        return "OK", 200

    try:
        for entry in body.get("entry", []):
            for change in entry.get("changes", []):
                value = change.get("value", {})
                messages = value.get("messages", [])

                for msg in messages:
                    if msg.get("type") != "text":
                        continue

                    msg_id = msg.get("id", "")
                    if msg_id:
                        now = time.time()
                        if msg_id in processed_messages and now - processed_messages[msg_id] < DEDUP_TTL:
                            print(f"[dedup] Skipping duplicate message {msg_id}")
                            continue
                        processed_messages[msg_id] = now
                        # Clean old entries
                        for k in list(processed_messages):
                            if now - processed_messages[k] > DEDUP_TTL:
                                del processed_messages[k]

                    phone = msg["from"]
                    text = msg["text"]["body"]
                    print(f"[{phone}] {text}")

                    # Resolve subscriber names for the log
                    kids = lookup_by_phone(phone)
                    names_str = ", ".join(k["name"] for k in kids) if kids else None

                    log_message(phone, "inbound", text, names_str)
                    reply = handle_message(phone, text)
                    log_message(phone, "outbound", reply, names_str)
                    send_whatsapp_message(phone, reply)

    except Exception as e:
        print(f"Webhook error: {e}")
        import traceback
        traceback.print_exc()

    return "OK", 200


@app.route("/trigger-report", methods=["POST", "OPTIONS"])
def trigger_report():
    """Trigger an immediate report for a newly signed-up subscriber."""
    if request.method == "OPTIONS":
        resp = jsonify({"ok": True})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        resp.headers["Access-Control-Allow-Methods"] = "POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        return resp, 200

    data = request.get_json()
    sub_id = data.get("subscriber_id") if data else None
    if not sub_id:
        resp = jsonify({"error": "subscriber_id required"})
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp, 400

    ok = trigger_report_for_subscriber(sub_id)
    resp = jsonify({"triggered": ok})
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp, 200 if ok else 500


@app.route("/", methods=["GET", "HEAD"])
@app.route("/health", methods=["GET", "HEAD"])
def health():
    """Health check endpoint."""
    return jsonify({"status": "ok", "service": "mysportsreport-whatsapp-bot"}), 200


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
