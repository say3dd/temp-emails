import argparse
import json
import os
import secrets
import subprocess
import sys
import threading
import time
from datetime import datetime

import requests
from bs4 import BeautifulSoup

API_URL = "https://api.mail.tm"
MERCURE_URL = "https://mercure.mail.tm/.well-known/mercure"
MAX_MAILBOXES = 10

# Each inbox gets one of these as its nickname, in order
NICKNAMES = ['alpha', 'beta', 'gamma', 'delta', 'epsilon', 'zeta', 'eta', 'theta', 'iota', 'kappa']

HELP_TEXT = """Commands:
  alpha, beta...  switch to that inbox and show its emails (1, 2... work too)
  l               list all inboxes
  c               copy the current inbox's address
  h               show this help
  q               quit (Ctrl+C works too)"""

# Watcher threads print while the user types commands; this keeps output from interleaving
print_lock = threading.Lock()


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


def try_copy_to_clipboard(value):
    try:
        copy_to_clipboard(value)
        return True
    except (OSError, subprocess.CalledProcessError):
        return False


# mail.tm allows only a few requests per second, so retry when it says "too many requests"
def request_with_retry(method, url, attempts=4, **kwargs):
    for attempt in range(1, attempts + 1):
        response = requests.request(method, url, timeout=(3, 10), **kwargs)
        if response.status_code != 429 or attempt == attempts:
            response.raise_for_status()
            return response
        time.sleep(attempt)


def get_domain():
    response = request_with_retry("GET", f"{API_URL}/domains")
    active = [d['domain'] for d in response.json().get('hydra:member', []) if d.get('isActive')]
    if not active:
        raise RuntimeError("mail.tm has no active domains right now")
    return active[0]


class Mailbox:
    def __init__(self, number, address, token, account_id):
        self.number = number
        self.address = address
        self.account_id = account_id
        self.headers = {"Authorization": f"Bearer {token}"}
        self.emails = []       # full email data, oldest first
        self.seen_ids = set()  # only touched by this mailbox's watcher thread
        self.unread = 0
        self.nickname = NICKNAMES[number - 1]


# Create a new mail.tm account on the given domain and log in to it
def create_mailbox(number, domain):
    credentials = {
        "address": f"{secrets.token_hex(5)}@{domain}",
        "password": secrets.token_urlsafe(16),
    }
    request_with_retry("POST", f"{API_URL}/accounts", json=credentials)
    login = request_with_retry("POST", f"{API_URL}/token", json=credentials).json()
    return Mailbox(number, credentials['address'], login['token'], login['id'])


def format_timestamp(value):
    if not value:
        return "Unknown"
    try:
        return datetime.fromisoformat(value).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    except ValueError:
        return value


# Download one email. Returns its data, or None if it couldn't be fetched.
def fetch_email(email_id, headers):
    try:
        response = requests.get(f'{API_URL}/messages/{email_id}', headers=headers, timeout=(3, 10))
        response.raise_for_status()
        return response.json()

    # JSONDecodeError is a subclass of RequestException, so it must be caught first
    except requests.exceptions.JSONDecodeError as e:
        print(f'JSON DECODE ERROR: {e}')
    except requests.exceptions.RequestException as e:
        print(f'There was an error: {e}')
    return None


def print_email(email_data):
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


# Pass any emails in the inbox that haven't been seen yet to on_email(email_id).
# on_email returns True once it has handled the email.
def check_inbox(headers, seen_ids, on_email):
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

    # The API lists newest first; handle oldest first
    for email in reversed(emails):
        if not isinstance(email, dict):
            continue
        email_id = email.get('id')

        if email_id and email_id not in seen_ids:
            if on_email(email_id):
                seen_ids.add(email_id)

    return True


# Listen to mail.tm's live feed (Server-Sent Events) and pass each new email to on_email.
# Returns when the connection closes so the caller can reconnect.
def listen_for_emails(account_id, headers, seen_ids, on_email):
    params = {"topic": f"/accounts/{account_id}"}
    # No read timeout: the connection stays open waiting for events
    with requests.get(MERCURE_URL, params=params, headers=headers, stream=True, timeout=(3, None)) as response:
        response.raise_for_status()

        for line in response.iter_lines(decode_unicode=True):
            if not line or not line.startswith('data:'):
                continue

            try:
                event_data = json.loads(line[len('data:'):])
            except json.JSONDecodeError:
                continue

            # The feed also sends account updates; only react to messages
            if not isinstance(event_data, dict) or event_data.get('@type') != 'Message':
                continue

            message_id = event_data.get('id')
            if message_id and message_id not in seen_ids:
                if on_email(message_id):
                    seen_ids.add(message_id)


# Keep receiving emails for one mailbox forever, reconnecting whenever the feed drops
def watch_mailbox(mailbox, on_email):
    def handle(email_id):
        return on_email(mailbox, email_id)

    while True:
        # Catch up on anything that arrived while we weren't connected
        check_inbox(mailbox.headers, mailbox.seen_ids, handle)
        try:
            listen_for_emails(mailbox.account_id, mailbox.headers, mailbox.seen_ids, handle)
            time.sleep(1)
        except requests.exceptions.RequestException as e:
            with print_lock:
                print(f"{mailbox.nickname}: live connection error ({e}), reconnecting in 5 seconds...")
            time.sleep(5)


class App:
    def __init__(self, mailboxes):
        self.mailboxes = mailboxes
        self.active = mailboxes[0]

    # Called from a watcher thread whenever a mailbox gets a new email
    def receive_email(self, mailbox, email_id):
        email_data = fetch_email(email_id, mailbox.headers)
        if email_data is None:
            return False

        with print_lock:
            mailbox.emails.append(email_data)
            if mailbox is self.active:
                print_email(email_data)
            else:
                mailbox.unread += 1
                sender = (email_data.get('from') or {}).get('address') or 'unknown sender'
                subject = email_data.get('subject') or '(No subject)'
                print(f"[New email in {mailbox.nickname} from {sender}: {subject}] Type {mailbox.nickname} to view it")
        return True

    def list_mailboxes(self):
        with print_lock:
            for mailbox in self.mailboxes:
                marker = '>' if mailbox is self.active else ' '
                new = f", {mailbox.unread} new" if mailbox.unread else ""
                count = len(mailbox.emails)
                print(f"{marker} {mailbox.number}. {mailbox.nickname:<8} {mailbox.address}  ({count} email{'s' if count != 1 else ''}{new})")

    # Find an inbox by its number or nickname (case doesn't matter)
    def find_mailbox(self, text):
        if text.isdigit():
            number = int(text)
            return self.mailboxes[number - 1] if 1 <= number <= len(self.mailboxes) else None
        for mailbox in self.mailboxes:
            if mailbox.nickname == text.lower():
                return mailbox
        return None

    def switch_to(self, mailbox):
        with print_lock:
            self.active = mailbox
            self.active.unread = 0
            print(f"\n===== {mailbox.nickname}: {mailbox.address} =====")
            if not self.active.emails:
                print("No emails yet.")
            for email_data in self.active.emails:
                print_email(email_data)

        if try_copy_to_clipboard(self.active.address):
            print("Address copied to clipboard")

    # Handle one typed command. Returns False when the user wants to quit.
    def handle_command(self, command):
        command = command.strip()
        word = command.lower()
        if not command:
            return True
        if word in ('q', 'quit', 'exit'):
            return False
        if word in ('l', 'list'):
            self.list_mailboxes()
        elif word in ('c', 'copy'):
            if try_copy_to_clipboard(self.active.address):
                print(f"Copied {self.active.address}")
            else:
                print("Could not copy email to clipboard")
        elif word in ('h', 'help', '?'):
            print(HELP_TEXT)
        elif mailbox := self.find_mailbox(command):
            self.switch_to(mailbox)
        elif command.isdigit():
            print(f"There is no inbox {command}. Pick 1 to {len(self.mailboxes)}.")
        else:
            print("Unknown command or nickname. Type h for help.")
        return True


def ask_mailbox_count():
    while True:
        answer = input(f"How many email addresses do you want? (1-{MAX_MAILBOXES}, Enter for 1): ").strip()
        if not answer:
            return 1
        if answer.isdigit() and 1 <= int(answer) <= MAX_MAILBOXES:
            return int(answer)
        print(f"Please enter a number from 1 to {MAX_MAILBOXES}.")


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Create temporary email addresses and watch their inboxes.")
    parser.add_argument('-n', '--count', type=int, help=f"how many addresses to create (1-{MAX_MAILBOXES})")
    args = parser.parse_args(argv)
    if args.count is not None and not 1 <= args.count <= MAX_MAILBOXES:
        parser.error(f"--count must be between 1 and {MAX_MAILBOXES}")
    return args


def create_mailboxes(count):
    domain = get_domain()
    mailboxes = []
    for number in range(1, count + 1):
        try:
            mailboxes.append(create_mailbox(len(mailboxes) + 1, domain))
        except (requests.exceptions.RequestException, KeyError) as e:
            print(f"Could not create address {number}: {e}")
    return mailboxes


# Wait without blocking Ctrl+C (used when there is no keyboard to read commands from)
def wait_forever():
    while True:
        time.sleep(0.5)


def main(argv=None):
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
        count = args.count or (ask_mailbox_count() if sys.stdin.isatty() else 1)

        try:
            mailboxes = create_mailboxes(count)
        except (requests.exceptions.RequestException, RuntimeError) as e:
            print(f"Could not create a mailbox: {e}")
            return
        if not mailboxes:
            return

        for mailbox in mailboxes:
            print(f"{mailbox.number}. {mailbox.nickname:<8} {mailbox.address}")
        if try_copy_to_clipboard(mailboxes[0].address):
            print(f"Copied {mailboxes[0].address} to clipboard")

        app = App(mailboxes)
        # One background thread per mailbox. On Windows, Ctrl+C can't interrupt a thread
        # blocked on the network, so the main thread stays free to notice it.
        for mailbox in mailboxes:
            threading.Thread(target=watch_mailbox, args=(mailbox, app.receive_email), daemon=True).start()

        print(f"\nShowing {mailboxes[0].nickname}. Listening for new emails...\n{HELP_TEXT}\n")

        while True:
            try:
                command = input()
            except EOFError:
                # No more input to read. If commands were piped in, keep watching the
                # inboxes; at a keyboard, Windows can raise this on Ctrl+C, so stop.
                if not sys.stdin.isatty():
                    wait_forever()
                break
            if not app.handle_command(command):
                break
        print("Stopped")

    except KeyboardInterrupt:
        print("Stopped")


if __name__ == "__main__":
    main()
