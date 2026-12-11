from unittest.mock import MagicMock, Mock
import pytest
import requests
import main


def make_response(data, status_code=200):
    response = Mock()
    response.status_code = status_code
    response.json.return_value = data
    response.raise_for_status.return_value = None
    return response


def make_mailbox(number=1):
    return main.Mailbox(number, f"inbox{number}@test.com", "tok", f"acc-{number}")


EMAIL = {
    "from": {"name": "John Lewis", "address": "JL@testing.com"},
    "subject": "hacked!!",
    "createdAt": "2026-06-15T16:06:40+00:00",
    "text": "you've been hacked.",
    "html": [],
}


def test_print_email(capsys):
    main.print_email(EMAIL)
    output = capsys.readouterr().out

    assert "John Lewis" in output
    assert "JL@testing.com" in output
    assert "hacked!!" in output
    assert "you've been hacked." in output
    assert "2026-06-15" in output


def test_print_email_falls_back_to_html(capsys):
    main.print_email({"text": "", "html": ["<p>Thanks for ", "your order</p>"]})

    assert "Thanks for your order" in capsys.readouterr().out


def test_fetch_email_handles_http_error(monkeypatch, capsys):
    def mock_get(*args, **kwargs):
        raise requests.exceptions.Timeout("Request timed out")

    monkeypatch.setattr(main.requests, "get", mock_get)

    assert main.fetch_email("message-123", {}) is None
    assert "There was an error" in capsys.readouterr().out


def test_check_inbox_handles_new_messages_oldest_first(monkeypatch):
    inbox = {"hydra:member": [{"id": "new"}, {"id": "old"}, {"id": "seen"}]}
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: make_response(inbox))

    handled = []
    seen_ids = {"seen"}
    main.check_inbox({}, seen_ids, lambda email_id: handled.append(email_id) or True)

    assert handled == ["old", "new"]
    assert seen_ids == {"seen", "old", "new"}


def test_check_inbox_handles_invalid_json(monkeypatch, capsys):
    response = make_response(None)
    response.json.side_effect = requests.exceptions.JSONDecodeError("bad", "", 0)
    monkeypatch.setattr(main.requests, "get", lambda *args, **kwargs: response)

    assert main.check_inbox({}, set(), lambda email_id: True) is False
    assert "Invalid inbox response" in capsys.readouterr().out


def test_check_inbox_does_not_mark_failed_emails_seen(monkeypatch):
    monkeypatch.setattr(main.requests, "get",
                        lambda *args, **kwargs: make_response({"hydra:member": [{"id": "message-1"}]}))

    seen_ids = set()
    main.check_inbox({}, seen_ids, lambda email_id: False)

    assert "message-1" not in seen_ids


def test_listen_for_emails_handles_only_new_messages(monkeypatch):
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

    handled = []
    seen_ids = {"m0"}
    main.listen_for_emails("acc-1", {}, seen_ids, lambda email_id: handled.append(email_id) or True)

    assert handled == ["m1"]
    assert seen_ids == {"m0", "m1"}


def test_create_mailboxes(monkeypatch):
    calls = []

    def mock_request(method, url, json=None, **kwargs):
        calls.append((method, url, json))
        if url.endswith("/domains"):
            return make_response({"hydra:member": [
                {"domain": "old.com", "isActive": False},
                {"domain": "live.com", "isActive": True},
            ]})
        if url.endswith("/token"):
            return make_response({"token": "tok", "id": f"acc-{len(calls)}"})
        return make_response({})

    monkeypatch.setattr(main.requests, "request", mock_request)

    mailboxes = main.create_mailboxes(3)

    assert [m.number for m in mailboxes] == [1, 2, 3]
    assert [m.nickname for m in mailboxes] == ["alpha", "beta", "gamma"]
    assert all(m.address.endswith("@live.com") for m in mailboxes)
    assert len({m.address for m in mailboxes}) == 3
    # Each account logs in with the same credentials it registered with
    posts = [json for method, url, json in calls if method == "POST"]
    assert posts[0] == posts[1] and posts[2] == posts[3]


def test_create_mailboxes_keeps_going_when_one_fails(monkeypatch, capsys):
    accounts_made = []

    def mock_request(method, url, json=None, **kwargs):
        if url.endswith("/domains"):
            return make_response({"hydra:member": [{"domain": "live.com", "isActive": True}]})
        if url.endswith("/accounts"):
            accounts_made.append(json)
            if len(accounts_made) == 2:
                raise requests.exceptions.HTTPError("422 address taken")
        return make_response({"token": "tok", "id": "acc"})

    monkeypatch.setattr(main.requests, "request", mock_request)

    mailboxes = main.create_mailboxes(3)

    # Names stay in order with no gaps even though one address failed
    assert [m.nickname for m in mailboxes] == ["alpha", "beta"]
    assert "Could not create address 2" in capsys.readouterr().out


def test_request_with_retry_waits_out_rate_limit(monkeypatch):
    responses = [make_response({}, 429), make_response({}, 429), make_response({"ok": True})]
    monkeypatch.setattr(main.requests, "request", lambda *args, **kwargs: responses.pop(0))
    monkeypatch.setattr(main.time, "sleep", lambda seconds: None)

    assert main.request_with_retry("GET", "url").json() == {"ok": True}


def test_new_email_in_active_inbox_is_printed(monkeypatch, capsys):
    monkeypatch.setattr(main, "fetch_email", lambda email_id, headers: EMAIL)
    app = main.App([make_mailbox(1), make_mailbox(2)])

    assert app.receive_email(app.mailboxes[0], "m1")

    assert "you've been hacked." in capsys.readouterr().out
    assert app.mailboxes[0].unread == 0


def test_new_email_in_other_inbox_shows_notice(monkeypatch, capsys):
    monkeypatch.setattr(main, "fetch_email", lambda email_id, headers: EMAIL)
    app = main.App([make_mailbox(1), make_mailbox(2)])

    app.receive_email(app.mailboxes[1], "m1")
    output = capsys.readouterr().out

    assert "New email in beta" in output
    assert "Type beta to view it" in output
    assert "you've been hacked." not in output
    assert app.mailboxes[1].unread == 1


def test_switching_inbox_shows_its_emails(monkeypatch, capsys):
    copied = []
    monkeypatch.setattr(main, "copy_to_clipboard", copied.append)
    app = main.App([make_mailbox(1), make_mailbox(2)])
    app.mailboxes[1].emails.append(EMAIL)
    app.mailboxes[1].unread = 1

    assert app.handle_command("2")
    output = capsys.readouterr().out

    assert app.active is app.mailboxes[1]
    assert "beta: inbox2@test.com" in output
    assert "you've been hacked." in output
    assert app.mailboxes[1].unread == 0
    assert copied == ["inbox2@test.com"]


def test_list_and_bad_commands(capsys):
    app = main.App([make_mailbox(1), make_mailbox(2)])
    app.mailboxes[1].emails.append(EMAIL)
    app.mailboxes[1].unread = 1

    app.handle_command("l")
    app.handle_command("9")
    app.handle_command("xyz")
    output = capsys.readouterr().out

    assert "> 1. alpha    inbox1@test.com  (0 emails)" in output
    assert "  2. beta     inbox2@test.com  (1 email, 1 new)" in output
    assert "There is no inbox 9" in output
    assert "Unknown command" in output
    assert app.handle_command("q") is False


def test_count_option_is_validated():
    assert main.parse_args(["-n", "5"]).count == 5
    with pytest.raises(SystemExit):
        main.parse_args(["--count", "0"])


def test_ctrl_c_stops_while_waiting_on_network(monkeypatch, capsys):
    import _thread
    import socket
    import threading
    import time

    monkeypatch.setattr(main, "create_mailboxes", lambda count: [make_mailbox(1)])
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

    # No commands to read, as when input is piped in: the program should keep watching
    def no_input(*args):
        raise EOFError

    monkeypatch.setattr("builtins.input", no_input)
    monkeypatch.setattr(main.sys.stdin, "isatty", lambda: False, raising=False)

    # Press "Ctrl+C" one second in
    threading.Timer(1, _thread.interrupt_main).start()

    start = time.monotonic()
    main.main(["-n", "1"])

    assert time.monotonic() - start < 3
    assert "Stopped" in capsys.readouterr().out


def test_switch_by_nickname(monkeypatch, capsys):
    monkeypatch.setattr(main, "copy_to_clipboard", lambda value: None)
    app = main.App([make_mailbox(1), make_mailbox(2), make_mailbox(3)])

    app.handle_command("Gamma")
    assert app.active is app.mailboxes[2]

    app.handle_command("alpha")
    assert app.active is app.mailboxes[0]

    app.handle_command("omega")
    assert app.active is app.mailboxes[0]
    assert "Unknown command or nickname" in capsys.readouterr().out
