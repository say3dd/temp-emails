import json
import os
import secrets
import subprocess
import threading
import time
from datetime import datetime

import requests
from bs4 import BeautifulSoup

API_URL = "https://api.mail.tm"
MERCURE_URL = "https://mercure.mail.tm/.well-known/mercure"


def copy_to_clipboard(value):
    environment = os.environ.copy()
    environment['CLIPBOARD_TEXT'] = value
    subprocess.run(
        ['powershell.exe', '-NoProfile', '-Command', 'Set-Clipboard -Value $env:CLIPBOARD_TEXT'],
        check=True,
        capture_output=True,
        text=True,
        env=environment,
    )


# Create a new mail.tm mailbox and log in to it.
# Returns (address, token, account_id).
def create_mailbox():
    domains = requests.get(f"{API_URL}/domains", timeout=(3, 10))
    domains.raise_for_status()
    active = [d['domain'] for d in domains.json().get('hydra:member', []) if d.get('isActive')]
    if not active:
        raise RuntimeError("mail.tm has no active domains right now")

    address = f"{secrets.token_hex(5)}@{active[0]}"
    password = secrets.token_urlsafe(16)
    credentials = {"address": address, "password": password}

    account = requests.post(f"{API_URL}/accounts", json=credentials, timeout=(3, 10))
    account.raise_for_status()

    login = requests.post(f"{API_URL}/token", json=credentials, timeout=(3, 10))
    login.raise_for_status()
    login_data = login.json()

    return address, login_data['token'], login_data['id']


def format_timestamp(value):
    if not value:
        return "Unknown"
    try:
        return datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    except ValueError:
        return value


# Display an individual email
def display_email(email_id, headers):
    try:
        get_email = requests.get(f'{API_URL}/messages/{email_id}', headers=headers, timeout=(3, 10))
        get_email.raise_for_status()
        email_data = get_email.json()

    # JSONDecodeError is a subclass of RequestException, so it must be caught first
    except requests.exceptions.JSONDecodeError as e:
        print(f'JSON DECODE ERROR: {e}')
        return False
    except requests.exceptions.RequestException as e:
        print(f'There was an error: {e}')
        return False

    sender = email_data.get('from') or {}
    print(f"From: {sender.get('name') or 'Unknown sender'}")
    print(f"Email: {sender.get('address') or 'Unknown address'}")
    print(f"Subject: {email_data.get('subject') or '(No subject)'}")
    print(f"Received At: {format_timestamp(email_data.get('createdAt'))}")

    email_body = email_data.get('text')
    # mail.tm sends the HTML body as a list of strings
    email_body_html = email_data.get('html')
    if isinstance(email_body_html, list):
        email_body_html = ''.join(email_body_html)

    if email_body and email_body.strip():
        print(email_body)
    elif email_body_html and email_body_html.strip():
        soup = BeautifulSoup(markup=email_body_html, features='html.parser')
        print(soup.get_text(separator='\n', strip=True))
    else:
        print("This email has no readable body.")
    print("-" * 50)

    return True


# Show any emails in the inbox that haven't been shown yet
def display_inbox(headers, seen_ids):
    try:
        response = requests.get(f"{API_URL}/messages", headers=headers, timeout=(3, 10))
        response.raise_for_status()
        data = response.json()

    except requests.exceptions.JSONDecodeError as e:
        print(f'Invalid inbox response: {e}')
        return False

    except requests.exceptions.RequestException as e:
        print(f'Could not check inbox: {e}')
        return False

    emails = data.get('hydra:member') if isinstance(data, dict) else data
    if not isinstance(emails, list):
        print('Unexpected inbox response format')
        return False

    # The API lists newest first; show oldest first
    for email in reversed(emails):
        if not isinstance(email, dict):
            continue
        email_id = email.get('id')

        if email_id and email_id not in seen_ids:
            if display_email(email_id, headers):
                seen_ids.add(email_id)

    return True


# Listen to mail.tm's live feed (Server-Sent Events) and show new emails as they arrive.
# Returns when the connection closes so the caller can reconnect.
def listen_for_emails(account_id, headers, seen_ids):
    params = {"topic": f"/accounts/{account_id}"}
    # No read timeout: the connection stays open waiting for events
    with requests.get(MERCURE_URL, params=params, headers=headers, stream=True, timeout=(3, None)) as response:
        response.raise_for_status()
        print("Listening for new emails... (Ctrl+C to stop)")

        for line in response.iter_lines(decode_unicode=True):
            if not line or not line.startswith('data:'):
                continue

            try:
                event_data = json.loads(line[len('data:'):])
            except json.JSONDecodeError:
                print("Received an invalid event")
                continue

            # The feed also sends account updates; only react to messages
            if not isinstance(event_data, dict) or event_data.get('@type') != 'Message':
                continue

            message_id = event_data.get('id')
            if message_id and message_id not in seen_ids:
                if display_email(message_id, headers):
                    seen_ids.add(message_id)


# Keep showing new emails forever, reconnecting to the live feed whenever it drops
def watch_mailbox(account_id, headers, seen_ids):
    while True:
        # Catch up on anything that arrived while we weren't connected
        display_inbox(headers, seen_ids)
        try:
            listen_for_emails(account_id, headers, seen_ids)
            print("Live connection closed, reconnecting...")
            time.sleep(1)
        except requests.exceptions.RequestException as e:
            print(f"Live connection error: {e}. Reconnecting in 5 seconds...")
            time.sleep(5)


def main():
    try:
        try:
            email, token, account_id = create_mailbox()
        except (requests.exceptions.RequestException, KeyError, RuntimeError) as e:
            print(f"Could not create a mailbox: {e}")
            return

        print(f'Your email is {email}')
        try:
            copy_to_clipboard(email)
            print('Email copied to clipboard')
        except (OSError, subprocess.CalledProcessError):
            print('Could not copy email to clipboard')

        headers = {"Authorization": f'Bearer {token}'}

        # On Windows, Ctrl+C can't interrupt a thread that is blocked waiting on the network.
        # So the mailbox is watched in a background thread, and the main thread just waits
        # in short steps, where Ctrl+C is always noticed straight away.
        watcher = threading.Thread(target=watch_mailbox, args=(account_id, headers, set()), daemon=True)
        watcher.start()
        while watcher.is_alive():
            watcher.join(0.5)

    except KeyboardInterrupt:
        print("Stopped")


if __name__ == "__main__":
    main()
