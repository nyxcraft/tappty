"""A web renderer for a Session -- view and drive a hosted program in a browser tab.

The fourth renderer on the same `run(session, runner, ...)` contract, and the maximal
demonstration of tappty's premise (every consumer is an equal client of the observe/control
contract): a browser is just another client. The screen is tappty's own grid -- the browser
is a *thin painter* (a canvas drawing the `cells()` rows in phosphor + SGR color), not a
terminal emulator, exactly as `pygame_ui`/`arcade_ui` are. The hard, standard parts are
libraries: a stdlib `http.server` serves the one page, and `websockets` (the `web` extra, its
synchronous server -- no asyncio) carries the live connection.

Per connection a single handler thread runs a poll loop: it `recv`s keystrokes (with a short
timeout) and pushes the latest frame when the grid is dirty -- so only that thread ever sends,
and the source thread merely flips a flag. Keystrokes arrive as *logical* keys (a char, or a
name like "up"/"enter"/"f1"/"ctrl-c"); the server translates them via `tappty.keys` and routes
to `send_key` (raw mode) or `feed_key` (line mode), keeping byte-mapping in one place.

Security: it binds loopback by default (a non-loopback `host` needs `allow_remote=True`), and it
**rejects WebSocket connections whose `Origin` isn't the page's own** -- browsers don't apply the
same-origin policy to WebSockets, so without this a site the user merely *visits* could connect
to the loopback port and drive the terminal (CSWSH). An optional `token` (a query param,
constant-time compared) gates **both** the HTML page and the websocket; it is never embedded in
the served page (the client reads it from its own URL), so a leaked page leaks no secret. It is a
terminal control plane, not a public service -- no TLS; set a `token` if loopback + same-origin
isn't isolation enough.
`websockets` is imported lazily, so `import tappty` / `import tappty.web_ui` work without it.
"""

import html
import json
import logging
import math
import sys

log = logging.getLogger(__name__)


def _is_loopback(host):
    return host in ("127.0.0.1", "::1", "localhost") or host.startswith("127.")


def _allowed_origins(host, port):
    """The origins a browser may legitimately connect from: the page's own host (and the loopback
    aliases it might be typed as), on the page port, over http or https."""
    origins = set()
    for h in {host, "localhost", "127.0.0.1", "::1"}:
        hb = f"[{h}]" if ":" in h else h  # bracket bare IPv6 in a URL authority
        origins.add(f"http://{hb}:{port}")
        origins.add(f"https://{hb}:{port}")
    return origins


# The inline empty icon (`<link rel="icon" href="data:,">`) stops the browser's automatic
# /favicon.ico request, which carries no token and would log a 403 on every load of a
# token-gated page.
_PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>__TITLE__</title>
<link rel="icon" href="data:,">
<style>html,body{margin:0;background:#__BG__;height:100%}
#c{display:block;margin:0 auto}
#s{color:#__FG__;font:12px monospace;text-align:center;padding:4px}</style>
</head><body>
<canvas id="c"></canvas><div id="s">connecting…</div>
<script>
const COLS=__COLS__, ROWS=__ROWS__, WS_PORT=__WS_PORT__;
const TOKEN=new URLSearchParams(location.search).get("token")||"";  // from the URL, never embedded
const FG="__FG__", BG="__BG__", FONT="16px monospace";
const cv=document.getElementById("c"), ctx=cv.getContext("2d"), st=document.getElementById("s");
ctx.font=FONT;
const CW=Math.max(1,Math.ceil(ctx.measureText("M").width)), CH=19;
cv.width=COLS*CW; cv.height=ROWS*CH;
let rows=null, cx=0, cy=0, blink=true;
function draw(){
  ctx.fillStyle="#"+BG; ctx.fillRect(0,0,cv.width,cv.height);
  ctx.font=FONT; ctx.textBaseline="top";
  if(rows){ for(let r=0;r<rows.length;r++){ for(const run of rows[r]){
    const x=run[0], text=run[1], fg=run[2], bg=run[3];
    const bold=run[4], italic=run[5], underline=run[6], strike=run[7], blinkAttr=run[8];
    if(bg!==BG){ ctx.fillStyle="#"+bg; ctx.fillRect(x*CW, r*CH, text.length*CW, CH); }
    if(blinkAttr && !blink) continue;   // blinking run is hidden this phase (bg still shows)
    ctx.font=(italic?"italic ":"")+(bold?"bold ":"")+FONT;
    ctx.fillStyle="#"+fg;
    for(let i=0;i<text.length;i++){ ctx.fillText(text[i], (x+i)*CW, r*CH+2); }
    if(underline){ ctx.fillRect(x*CW, r*CH+CH-2, text.length*CW, 1); }
    if(strike){ ctx.fillRect(x*CW, r*CH+Math.floor(CH/2), text.length*CW, 1); }
  }}}
  if(blink){ ctx.strokeStyle="#"+FG; ctx.strokeRect(cx*CW+0.5, cy*CH+0.5, CW-1, CH-1); }
}
setInterval(()=>{blink=!blink; draw();}, 500);
const proto = location.protocol==="https:"?"wss":"ws";
const url = proto+"://"+location.hostname+":"+WS_PORT+"/"+(TOKEN?("?token="+encodeURIComponent(TOKEN)):"");
const ws = new WebSocket(url);
ws.onopen = ()=>{ st.textContent=""; };
ws.onclose = ()=>{ st.textContent="— disconnected —"; };
ws.onmessage = ev=>{ const m=JSON.parse(ev.data);
  if(m.t==="frame"){ rows=m.rows; cx=m.cx; cy=m.cy; draw(); } };
const NAMED={ArrowUp:"up",ArrowDown:"down",ArrowLeft:"left",ArrowRight:"right",Home:"home",
  End:"end",PageUp:"pageup",PageDown:"pagedown",Insert:"insert",Delete:"delete",
  Enter:"enter",Tab:"tab",Escape:"escape",Backspace:"backspace"};
function classify(e){
  const k=e.key;
  if(k in NAMED) return NAMED[k];
  if(/^F([1-9]|1[0-2])$/.test(k)) return k.toLowerCase();
  if(e.ctrlKey && k.length===1 && /[a-zA-Z]/.test(k)) return "ctrl-"+k.toLowerCase();
  if(k.length===1) return k;
  return null;
}
document.addEventListener("keydown", e=>{
  if(ws.readyState!==1) return;
  const k=classify(e);
  if(k===null) return;
  e.preventDefault();
  ws.send(JSON.stringify({t:"key", k:k}));
});
</script></body></html>
"""


def _render_page(title, ws_port, cols, rows, template=None):
    """Fill the page template's placeholders. `template` is an alternative page (a str of HTML,
    e.g. a custom view such as an isometric renderer) that speaks the same websocket protocol;
    None serves the built-in phosphor canvas. Placeholders: __TITLE__ (HTML-escaped),
    __WS_PORT__, __COLS__, __ROWS__, __FG__ and __BG__ (6-digit hex, no '#')."""
    # The token is NOT embedded here -- the page is itself gated by the token (do_GET), and the
    # client reads it from its own URL to forward to the websocket, so the served HTML holds no
    # secret (a leaked page can't leak a token it never contained).
    from tappty import style

    repl = {
        "__TITLE__": html.escape(title),
        "__WS_PORT__": str(ws_port),
        "__COLS__": str(cols),
        "__ROWS__": str(rows),
        "__FG__": style.hex_rgb(style.FG),
        "__BG__": style.hex_rgb(style.BG),
    }
    page = _PAGE if template is None else template
    for k, v in repl.items():
        page = page.replace(k, v)
    return page


def _frame_json(session):
    """The current grid as a styled frame for the browser: `rows` is the shared run-length
    encoding (`style.encode_row`), plus the cursor."""
    from tappty import style

    with session.term.lock:  # grid + cursor read atomically (the source thread may be writing)
        rows = [style.encode_row(r) for r in session.term.cells()]
        cx, cy = session.term.cx, session.term.cy
    return json.dumps({"t": "frame", "rows": rows, "cx": cx, "cy": cy})


def _decode(msg):
    """One websocket message -> its JSON object (a dict), or None if it isn't one."""
    try:
        m = json.loads(msg)
    except (ValueError, TypeError):
        return None
    return m if isinstance(m, dict) else None


def _handle_key(session, by, msg):
    """The default handling of one raw websocket message: decode it and apply it as a key."""
    m = _decode(msg)
    if m is not None:
        handle_key(session, by, m)


def _dispatch(on_message, session, by, msg):
    """Hand one decoded message to the host's `on_message` hook; apply it as a key unless the
    hook returns a truthy value. A hook that raises is logged and the message is dropped (not
    applied by default) -- a host that meant to intercept a key must not have it leak through."""
    m = _decode(msg)
    if m is None:
        return
    try:
        handled = on_message(session, by, m)
    except Exception:
        log.exception("web_ui on_message hook raised; message dropped")
        return
    if not handled:
        handle_key(session, by, m)


def handle_key(session, by, m):
    """Apply one decoded browser message `m` (a dict) as a key, as controller `by` -- the default
    handling, public so an `on_message` hook can delegate to it. Only `{"t": "key", "k": ..}`
    acts: `k` is a printable char, a named key (`tappty.keys.KEYS`), or `ctrl-<letter>`. Raw mode
    sends bytes straight through; line mode keeps only printable + Enter/Backspace (specials are
    ignored, as the other UIs do). Any other message, or extra fields, are ignored."""
    from tappty import keys

    if not isinstance(m, dict) or m.get("t") != "key":
        return
    k = m.get("k")
    if not isinstance(k, str) or not k:
        return
    if session.raw_keys:
        if len(k) == 1 and k.isprintable():
            data = k
        elif k.startswith("ctrl-") and len(k) == 6:
            data = keys.ctrl(k[5])
        else:
            data = keys.KEYS.get(k)
        if data:
            session.send_key(data, by=by)
    elif len(k) == 1 and k.isprintable():
        session.feed_key(k, by=by)
    elif k == "enter":
        session.feed_key("\r", by=by)
    elif k == "backspace":
        session.feed_key("\b", by=by)


def run(
    session,
    runner,
    title="tapterm",
    host="127.0.0.1",
    port=8023,
    token=None,
    exit_when_done=False,
    max_seconds=None,
    fps=30,
    allow_remote=False,
    page=None,
    linger=0.0,
    on_message=None,
):
    """Serve `session` in a browser. `page` optionally replaces the built-in page with another
    HTML template (see `_render_page` for its placeholders) that speaks the same protocol: it
    receives `{"t": "frame", "rows": [...], "cx": .., "cy": ..}` and sends `{"t": "key", "k": ..}`.
    The token gate, the same-origin check and the loopback default apply to it unchanged.

    With `exit_when_done`, `linger` keeps serving that many seconds after the program exits, so
    connected viewers receive its final screen (a game's tombstone, a command's last output)
    before the server closes.

    `on_message(session, by, msg)` optionally sees every decoded message a browser sends (`msg`
    is the JSON object as a dict, extra fields included; `by` is that connection's controller
    name, e.g. "web-1") before the default key handling. Return a truthy value to mark it
    handled; otherwise it is applied as a key (`handle_key`). It runs on the connection's
    thread; if it raises, the message is logged and dropped."""
    if fps < 1:
        raise ValueError("fps must be >= 1")
    if not math.isfinite(linger) or linger < 0:  # NaN/inf would never let the server close
        raise ValueError("linger must be a finite number >= 0")
    if page is not None and not isinstance(page, str):
        raise TypeError("page must be an HTML template str or None")
    if on_message is not None and not callable(on_message):
        raise TypeError("on_message must be callable or None")
    if token is not None and not (isinstance(token, str) and token):
        raise ValueError("token must be a non-empty string or None")
    if not allow_remote and not _is_loopback(host):
        raise ValueError(
            f"refusing to serve the web UI on non-loopback host {host!r}: it is a terminal "
            "control plane, not a public service; pass allow_remote=True (and ideally token=)"
        )
    if token is None:
        sys.stderr.write(
            "tapterm web UI: no token set -- access is gated only by the loopback bind and a "
            "same-origin check; anyone who can reach this port may drive the terminal\n"
        )
    import hmac
    import http.server
    import threading
    import time
    from urllib.parse import parse_qs, urlsplit

    from websockets.exceptions import ConnectionClosed
    from websockets.sync.server import serve as ws_serve

    cols, rows = session.term.cols, session.term.rows
    ws_port = port + 1
    body = _render_page(title, ws_port, cols, rows, template=page).encode("utf-8")

    class _Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if token is not None:  # gate the page itself, so the token must already be known
                got = (parse_qs(urlsplit(self.path).query).get("token") or [""])[0]
                if not hmac.compare_digest(got, token):
                    self.send_response(403)
                    self.end_headers()
                    return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):  # quiet -- no request logging to stderr
            pass

    httpd = http.server.ThreadingHTTPServer((host, port), _Page)
    allowed_origins = _allowed_origins(host, port)
    counter = {"n": 0}
    clock = threading.Lock()

    def ws_handler(conn):
        # Same-origin gate (anti-CSWSH): a browser always sends Origin, so reject any cross-origin
        # browser connection. A missing Origin is a non-browser local client (not a drive-by) and
        # is allowed -- consistent with the trusted-local model. Checked before claim_control, so a
        # rejected connection never touches the session.
        origin = conn.request.headers.get("Origin")
        if origin is not None and origin not in allowed_origins:
            conn.close()
            return
        if token is not None:  # optional shared-secret gate (query param)
            got = (parse_qs(urlsplit(conn.request.path).query).get("token") or [""])[0]
            if not hmac.compare_digest(got, token):
                conn.close()
                return
        with clock:
            counter["n"] += 1
            name = f"web-{counter['n']}"
        session.claim_control(name, "human")
        dirty = threading.Event()
        dirty.set()  # send an initial frame on connect
        session.on_frame(dirty.set)
        try:
            while True:
                try:
                    msg = conn.recv(timeout=1.0 / fps)
                except TimeoutError:
                    msg = None
                if msg:
                    if on_message is None:
                        _handle_key(session, name, msg)
                    else:
                        _dispatch(on_message, session, name, msg)
                if dirty.is_set():
                    dirty.clear()
                    conn.send(_frame_json(session))  # only this thread ever sends
        except ConnectionClosed:
            pass
        finally:
            session.off_frame(dirty.set)
            session.drop_controller(name)

    wsd = ws_serve(ws_handler, host, ws_port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=wsd.serve_forever, daemon=True).start()
    sys.stderr.write(f"tapterm web UI on http://{host}:{port}/  (websocket :{ws_port})\n")

    session.run_in_thread(runner)  # start the hosted program
    elapsed = 0.0
    done_at = None
    try:
        while True:
            time.sleep(0.1)
            elapsed += 0.1
            if max_seconds is not None and elapsed >= max_seconds:
                break
            if session.done and exit_when_done:
                if done_at is None:
                    done_at = elapsed
                if elapsed - done_at >= linger:
                    break
    except KeyboardInterrupt:
        pass
    finally:
        for srv, what in ((wsd, "ws"), (httpd, "http")):
            try:
                srv.shutdown()
                srv.server_close()  # release the listening socket, don't leak the fd
            except Exception as e:
                log.debug("%s shutdown: %s", what, e)
        session.stop()  # owning renderer
