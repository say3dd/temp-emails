from unittest.mock import MagicMock, Mock
import requests
import main


def make_response(data):
    response = Mock()
    response.json.return_value = data
    response.raise_for_status.return_value = None
    return response


def test_display_email_prints_message(monkeypatch, capsys):
    fake_email_data = {
        "from": {"name": "John Lewis", "address": "JL@testing.com"},
        "subject": "hacked!!",
        "createdAt": "2026-06-15T16:06:40+00:00",
        "text": "you've been hacked.",
        "html": [],
    }

    monkeypatch.setattr(
        main.requests,
        "get",
        lambda *args, **kwargs: make_response(fake_email_data),
    )

    assert main.display_email("message-123", {"Authorization": "Bearer test"})
    output = capsys.readouterr().out

    assert "John Lewis" in output
    assert "JL@testing.com" in output
    assert "hacked!!" in output
    assert "you've been hacked." in output
    assert "2026-06-15" in output


def test_display_email_falls_back_to_html(monkeypatch, capsys):
    fake_email_data = {
        "from": {"name": "Shop", "address": "shop@example.com"},
        "subject": "Receipt",
        "text": "",
        "html": ["<p>Thanks for ", "your order</p>"],
    }
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: make_response(fake_email_data))

    main.display_email("message-123", {})

    assert "Thanks for your order" in capsys.readouterr().out


def test_display_email_handles_http_error(monkeypatch, capsys):
    def mock_get(*args, **kwargs):
        raise requests.exceptions.Timeout("Request timed out")

    monkeypatch.setattr(main.requests, "get", mock_get)

    assert main.display_email("message-123", {}) is False
    assert "There was an error" in capsys.readouterr().out


def test_check_inbox_processes_new_messages(monkeypatch):
    inbox_data = {"hydra:member": [{"id": "message-1"}]}
    email_data = {
        "from": {"name": "Alice", "address": "alice@example.com"},
        "subject": "Hello",
        "text": "Test message",
    }
    responses = [make_response(inbox_data), make_response(email_data)]
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: responses.pop(0))

    seen_ids = set()
    main.display_inbox({}, seen_ids)

    assert "message-1" in seen_ids


def test_check_inbox_handles_invalid_json(monkeypatch, capsys):
    response = Mock()
    response.raise_for_status.return_value = None
    response.json.side_effect = requests.exceptions.JSONDecodeError("bad", "", 0)
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: response)

    assert main.display_inbox({}, set()) is False
    assert "Invalid inbox response" in capsys.readouterr().out


def test_check_inbox_does_not_mark_failed_emails_seen(monkeypatch):
    def mock_get(url, *args, **kwargs):
        if url.endswith("/messages"):
            return make_response({"hydra:member": [{"id": "message-1"}]})
        raise requests.exceptions.Timeout("Request timed out")

    monkeypatch.setattr(main.requests, "get", mock_get)

    seen_ids = set()
    main.display_inbox({}, seen_ids)

    assert "message-1" not in seen_ids


def test_create_mailbox(monkeypatch):
    posted = []

    def mock_get(url, *args, **kwargs):
        return make_response({"hydra:member": [
            {"domain": "old.com", "isActive": False},
            {"domain": "live.com", "isActive": True},
        ]})

    def mock_post(url, json=None, **kwargs):
        posted.append((url, json))
        if url.endswith("/token"):
            return make_response({"token": "tok", "id": "acc-1"})
        return make_response({"id": "acc-1", "address": json["address"]})

    monkeypatch.setattr(main.requests, "get", mock_get)
    monkeypatch.setattr(main.requests, "post", mock_post)

    address, token, account_id = main.create_mailbox()

    assert address.endswith("@live.com")
    assert (token, account_id) == ("tok", "acc-1")
    assert [url for url, _ in posted] == [f"{main.API_URL}/accounts", f"{main.API_URL}/token"]
    # Logs in with the same credentials it registered
    assert posted[0][1] == posted[1][1]


def test_listen_for_emails_shows_only_new_messages(monkeypatch):
    stream = MagicMock()
    stream.__enter__.return_value = stream
    stream.raise_for_status.return_value = None
    stream.iter_lines.return_value = [
        ": keep-alive comment",
        'data: {"@type": "Account", "id": "acc-1"}',
        "data: not json",
        'data: {"@type": "Message", "id": "m1"}',
        'data: {"@type": "Message", "id": "m1"}',
        'data: {"@type": "Message", "id": "m0"}',
    ]
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: stream)

    shown = []
    monkeypatch.setattr(main, "display_email", lambda email_id, headers: shown.append(email_id) or True)

    seen_ids = {"m0"}
    main.listen_for_emails("acc-1", {}, seen_ids)

    assert shown == ["m1"]
    assert seen_ids == {"m0", "m1"}


def test_ctrl_c_stops_while_waiting_on_network(monkeypatch, capsys):
    import _thread
    import socket
    import threading
    import time

    monkeypatch.setattr(main, "create_mailbox", lambda: ("a@b.c", "tok", "acc-1"))
    monkeypatch.setattr(main, "copy_to_clipboard", lambda value: None)

    # Simulate the live feed: block on a socket read that never receives anything
    # (gives up after 5 seconds so a regression fails instead of hanging the tests)
    def blocked_watch(*args):
        server, client = socket.socketpair()
        client.settimeout(5)
        try:
            client.recv(1)
        except socket.timeout:
            pass

    monkeypatch.setattr(main, "watch_mailbox", blocked_watch)

    # Press "Ctrl+C" one second in
    threading.Timer(1, _thread.interrupt_main).start()

    start = time.monotonic()
    main.main()

    assert time.monotonic() - start < 3
    assert "Stopped" in capsys.readouterr().out
