"""The web renderer: the frame/key bridge (pure) and a real HTTP+WebSocket round-trip.

The bridge logic (RLE color frames, logical-key routing) is tested without a server. The
integration test runs the actual `web_ui.run` and drives it from a real `websockets` client,
so the HTTP page, the WS handler, and the keystroke->program->frame path all execute. It
skips when the `web` extra (`websockets`) isn't installed.
"""

import json

from tappty import web_ui
from tappty.session import Session
from tappty.source import Source
from tappty.terminal import Terminal


class _Rec(Source):  # records input that reaches the program
    def __init__(self):
        self.got = []

    def start(self, *a):
        pass

    def send_input(self, t):
        self.got.append(t)


def test_frame_json_is_rle_runs_with_hex_colors():
    import pytest

    pytest.importorskip("pyte")  # the full-ANSI backend; skip cleanly in the core-only profile
    from tappty.pyte_terminal import PyteTerminal

    p = PyteTerminal(20, 2)
    sess = Session(p)
    p.write("\x1b[31mRED\x1b[0m hi")
    fr = json.loads(web_ui._frame_json(sess))
    assert fr["t"] == "frame" and fr["cx"] >= 0 and len(fr["rows"]) == 2
    run0 = fr["rows"][0][0]  # [col, text, fg_hex, bg_hex]
    assert run0[0] == 0 and run0[1] == "RED" and run0[2] == "cd0000"  # red fg
    assert all(len(run[2]) == 6 and len(run[3]) == 6 for row in fr["rows"] for run in row)


def test_handle_key_routes_raw_vs_line():
    # raw mode: printable, named, and ctrl keys all go through as bytes
    rec = _Rec()
    s = Session(Terminal(20, 2), source=rec)
    s.claim_control("web-1", "human")
    s.raw_keys = True
    for k in ("x", "up", "ctrl-c", "enter"):
        web_ui._handle_key(s, "web-1", json.dumps({"t": "key", "k": k}))
    assert rec.got == ["x", "\x1b[A", "\x03", "\r"]

    # line mode: only printable + enter/backspace; specials are ignored
    rec2 = _Rec()
    s2 = Session(Terminal(20, 2), source=rec2)
    s2.claim_control("web-1", "human")  # line mode (raw_keys False by default)
    for k in ("h", "up", "i", "enter"):  # the "up" must be dropped
        web_ui._handle_key(s2, "web-1", json.dumps({"t": "key", "k": k}))
    # h, i echoed+buffered locally; Enter sends the assembled line
    assert rec2.got == ["hi\n"]


def test_handle_key_ignores_malformed():
    rec = _Rec()
    s = Session(Terminal(20, 2), source=rec)
    s.claim_control("web-1", "human")
    s.raw_keys = True
    for bad in ("not json", json.dumps({"t": "nope"}), json.dumps({"t": "key"})):
        web_ui._handle_key(s, "web-1", bad)  # must not raise
    assert rec.got == []


def _free_port():
    import socket

    for _ in range(20):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        p = s.getsockname()[1]
        s.close()
        s2 = socket.socket()
        try:
            s2.bind(("127.0.0.1", p + 1))  # web_ui uses port and port+1
            s2.close()
            return p
        except OSError:
            s2.close()
    return p


def test_web_ui_refuses_non_loopback_without_allow_remote():
    import pytest

    s = Session(Terminal(80, 24))
    with pytest.raises(ValueError):
        web_ui.run(s, None, host="0.0.0.0")  # would expose an unauthenticated terminal


def test_web_ui_rejects_cross_origin_websocket():
    """A site the user merely visits must not be able to drive the terminal (CSWSH): a forged
    cross-origin WS is closed before it touches the session; the page's own origin is accepted."""
    import pytest

    pytest.importorskip("websockets")
    import threading
    import time
    import urllib.request

    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    from tappty.source import EngineSource

    sess = Session(Terminal(80, 24), source=EngineSource(lambda emit, readline: emit("hi")))
    port = _free_port()
    th = threading.Thread(
        target=web_ui.run,
        kwargs=dict(session=sess, runner=None, port=port, max_seconds=2),
        daemon=True,
    )
    th.start()
    deadline = time.time() + 3
    while time.time() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1).read()
            break
        except OSError:
            time.sleep(0.1)

    try:
        with connect(f"ws://127.0.0.1:{port + 1}/", origin="http://evil.example") as evil:
            with pytest.raises(ConnectionClosed):
                evil.recv(timeout=2)  # rejected -> closed, no frame

        with connect(f"ws://127.0.0.1:{port + 1}/", origin=f"http://127.0.0.1:{port}") as ok:
            assert json.loads(ok.recv(timeout=2))["t"] == "frame"  # same origin -> served
    finally:
        th.join(timeout=6)


def test_web_ui_token_gates_page_and_is_not_embedded():
    """With a token, the page is gated (403 without it) and the served HTML never contains the
    token — the client reads it from its own URL, so a leaked page leaks no secret."""
    import pytest

    pytest.importorskip("websockets")
    import threading
    import time
    import urllib.error
    import urllib.request

    from tappty.source import EngineSource

    sess = Session(Terminal(80, 24), source=EngineSource(lambda emit, readline: emit("hi")))
    port = _free_port()
    secret = "s3cret-token"
    th = threading.Thread(
        target=web_ui.run,
        kwargs=dict(session=sess, runner=None, port=port, token=secret, max_seconds=2),
        daemon=True,
    )
    th.start()
    base = f"http://127.0.0.1:{port}/"

    deadline = time.time() + 3
    got_403 = False
    while time.time() < deadline:
        try:
            urllib.request.urlopen(base, timeout=1).read()  # no token -> should 403
        except urllib.error.HTTPError as e:
            got_403 = e.code == 403
            break
        except OSError:
            time.sleep(0.1)
    assert got_403, "unauthenticated page request was not rejected"

    page = urllib.request.urlopen(base + f"?token={secret}", timeout=2).read().decode()
    assert "<canvas" in page and secret not in page  # served, but the token isn't in the HTML
    th.join(timeout=6)


def test_web_ui_serves_and_round_trips():
    import pytest

    pytest.importorskip("websockets")
    import threading
    import time
    import urllib.request

    from websockets.sync.client import connect

    from tappty.source import EngineSource

    def runner(emit, readline):
        emit("READY> ")
        while True:
            line = readline()
            emit("\r\n" + line.strip().upper() + "\r\n> ")

    sess = Session(Terminal(80, 24), source=EngineSource(runner))
    port = _free_port()
    th = threading.Thread(
        target=web_ui.run,
        kwargs=dict(session=sess, runner=None, port=port, max_seconds=2),
        daemon=True,
    )
    th.start()

    page = None
    deadline = time.time() + 3
    while time.time() < deadline:
        try:
            page = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1).read().decode()
            break
        except OSError:
            time.sleep(0.1)
    assert page and "<canvas" in page and str(port + 1) in page

    try:
        with connect(f"ws://127.0.0.1:{port + 1}/") as c:
            f0 = json.loads(c.recv())
            assert f0["t"] == "frame" and len(f0["rows"]) == 24
            for ch in "hi":
                c.send(json.dumps({"t": "key", "k": ch}))
            c.send(json.dumps({"t": "key", "k": "enter"}))
            got = ""
            for _ in range(40):  # collect frames until the program's echo appears (bounded)
                try:
                    fr = json.loads(c.recv(timeout=0.2))
                    got = "\n".join("".join(run[1] for run in row) for row in fr["rows"])
                    if "HI" in got:
                        break
                except TimeoutError:
                    pass
            assert "HI" in got  # the keystrokes reached the program and its output came back
    finally:
        th.join(timeout=6)


def test_render_page_custom_template_substitutes_placeholders():
    """A custom page template gets the same placeholders filled as the built-in one, and the
    title is HTML-escaped (a template can't be broken out of by a hostile title)."""
    tpl = "<p>__TITLE__|__WS_PORT__|__COLS__x__ROWS__|__FG__/__BG__</p>"
    out = web_ui._render_page("<b>rogue</b>", 9001, 80, 24, template=tpl)
    assert out.startswith("<p>&lt;b&gt;rogue&lt;/b&gt;|9001|80x24|")
    assert "__" not in out
    # the built-in page is still the default
    assert "<canvas" in web_ui._render_page("t", 1, 80, 24)


def test_web_ui_rejects_non_str_page():
    import pytest

    s = Session(Terminal(10, 2))
    with pytest.raises(TypeError):
        web_ui.run(s, None, page=b"<html></html>")


def test_web_ui_serves_custom_page_behind_the_token():
    """A custom view is served in place of the built-in page, still gated by the token and
    still free of it; the websocket protocol is unchanged (covered by the round-trip test)."""
    import pytest

    pytest.importorskip("websockets")
    import threading
    import time
    import urllib.error
    import urllib.request

    from tappty.source import EngineSource

    sess = Session(Terminal(80, 24), source=EngineSource(lambda emit, readline: emit("hi")))
    port = _free_port()
    secret = "view-token"
    tpl = "<!doctype html><title>__TITLE__</title><div id=iso data-ws=__WS_PORT__></div>"
    th = threading.Thread(
        target=web_ui.run,
        kwargs=dict(
            session=sess,
            runner=None,
            port=port,
            token=secret,
            max_seconds=2,
            page=tpl,
            title="iso",
        ),
        daemon=True,
    )
    th.start()
    base = f"http://127.0.0.1:{port}/"
    deadline = time.time() + 3
    got_403 = False
    while time.time() < deadline:
        try:
            urllib.request.urlopen(base, timeout=1).read()
        except urllib.error.HTTPError as e:
            got_403 = e.code == 403
            break
        except OSError:
            time.sleep(0.1)
    assert got_403, "the custom page was served without the token"
    page = urllib.request.urlopen(base + f"?token={secret}", timeout=2).read().decode()
    assert f"id=iso data-ws={port + 1}" in page and "<canvas" not in page
    assert "<title>iso</title>" in page and secret not in page
    th.join(timeout=6)


def test_builtin_page_declares_an_inline_icon():
    """The page names an inline icon so the browser never requests /favicon.ico (which, carrying
    no token, would 403 on a token-gated page and log a console error on every load)."""
    assert 'rel="icon" href="data:,"' in web_ui._render_page("t", 1, 80, 24)


def test_web_ui_rejects_negative_linger():
    import pytest

    for bad in (-1, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            web_ui.run(Session(Terminal(10, 2)), None, linger=bad)


def test_web_ui_linger_delivers_the_final_screen_then_closes():
    """With exit_when_done + linger, a viewer connected when the program exits still receives
    its last screen, and the server closes once the linger time is up."""
    import pytest

    pytest.importorskip("websockets")
    import threading
    import time

    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect

    from tappty.source import EngineSource

    go = threading.Event()

    def runner(emit, readline):
        emit("playing")
        go.wait(5)  # exit only once the viewer is connected
        emit("\r\nGAME OVER")

    sess = Session(Terminal(40, 4), source=EngineSource(runner))
    port = _free_port()
    th = threading.Thread(
        target=web_ui.run,
        kwargs=dict(
            session=sess, runner=None, port=port, exit_when_done=True, linger=1.5, max_seconds=10
        ),
        daemon=True,
    )
    th.start()
    c = None
    for _ in range(50):
        try:
            c = connect(f"ws://127.0.0.1:{port + 1}/")
            break
        except OSError:
            time.sleep(0.1)
    assert c is not None
    seen = ""
    with c:
        json.loads(c.recv(timeout=2))  # the initial frame
        t0 = time.time()
        go.set()
        try:
            while time.time() - t0 < 6:
                fr = json.loads(c.recv(timeout=1))
                seen = "\n".join("".join(run[1] for run in row) for row in fr["rows"])
        except (ConnectionClosed, TimeoutError):
            pass
    assert "GAME OVER" in seen
    th.join(timeout=4)
    assert not th.is_alive(), "the server should close once the linger time is up"


def _raw_session():
    rec = _Rec()
    s = Session(Terminal(20, 2), source=rec)
    s.claim_control("web-1", "human")
    s.raw_keys = True
    return s, rec


def test_handle_key_is_public_and_takes_a_dict():
    s, rec = _raw_session()
    web_ui.handle_key(s, "web-1", {"t": "key", "k": "x", "assist": True})  # extras ignored
    web_ui.handle_key(s, "web-1", {"t": "ping"})  # not a key -> nothing
    web_ui.handle_key(s, "web-1", "not a dict")  # must not raise
    assert rec.got == ["x"]


def test_on_message_sees_the_whole_message_and_can_claim_it():
    """The hook gets the decoded dict (extra fields intact) and the connection's name; a truthy
    return skips the default key handling, a falsy one falls through to it."""
    s, rec = _raw_session()
    seen = []

    def hook(session, by, m):
        seen.append((by, m))
        return m.get("assist", False)

    for m in ({"t": "key", "k": " ", "assist": True}, {"t": "key", "k": "i"}, {"t": "custom"}):
        web_ui._dispatch(hook, s, "web-1", json.dumps(m))
    web_ui._dispatch(hook, s, "web-1", "{not json")  # undecodable -> hook never called
    web_ui._dispatch(hook, s, "web-1", "[1, 2]")  # not an object -> hook never called
    assert [m for _, m in seen] == [
        {"t": "key", "k": " ", "assist": True},
        {"t": "key", "k": "i"},
        {"t": "custom"},
    ]
    assert all(by == "web-1" for by, _ in seen)
    assert rec.got == ["i"]  # only the unclaimed key reached the program


def test_on_message_hook_that_raises_drops_the_message(caplog):
    s, rec = _raw_session()

    def boom(session, by, m):
        raise RuntimeError("bad hook")

    web_ui._dispatch(boom, s, "web-1", json.dumps({"t": "key", "k": "x"}))  # must not raise
    assert rec.got == []  # dropped, not applied by default
    assert "on_message hook raised" in caplog.text


def test_web_ui_rejects_non_callable_on_message():
    import pytest

    with pytest.raises(TypeError):
        web_ui.run(Session(Terminal(10, 2)), None, on_message="nope")


def test_web_ui_on_message_over_the_websocket():
    """End to end: a browser message with extra fields reaches the hook from run()'s handler, and
    a claimed message never reaches the program while an unclaimed one does."""
    import pytest

    pytest.importorskip("websockets")
    import threading
    import time

    from websockets.sync.client import connect

    rec = _Rec()
    sess = Session(Terminal(20, 2), source=rec)
    sess.raw_keys = True
    seen = []

    def hook(session, by, m):
        seen.append((by, m))
        return bool(m.get("assist"))

    port = _free_port()
    th = threading.Thread(
        target=web_ui.run,
        kwargs=dict(session=sess, runner=None, port=port, max_seconds=3, on_message=hook),
        daemon=True,
    )
    th.start()
    c = None
    for _ in range(50):
        try:
            c = connect(f"ws://127.0.0.1:{port + 1}/")
            break
        except OSError:
            time.sleep(0.1)
    assert c is not None
    with c:
        c.recv(timeout=2)  # initial frame
        c.send(json.dumps({"t": "key", "k": " ", "assist": True}))
        c.send(json.dumps({"t": "key", "k": "q"}))
        deadline = time.time() + 2
        while time.time() < deadline and (len(seen) < 2 or not rec.got):
            time.sleep(0.05)
    assert [m for _, m in seen] == [{"t": "key", "k": " ", "assist": True}, {"t": "key", "k": "q"}]
    assert seen[0][0].startswith("web-")
    assert rec.got == ["q"]
    th.join(timeout=5)
