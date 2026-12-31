"""A full-ANSI terminal backend -- a drop-in for the VT52 `Terminal`.

`Terminal` (terminal.py) models a VT52-spirit glass with zero dependencies -- right for
plain/legacy programs that speak VT52, wrong for anything that speaks modern
ANSI/VT100+ (colors, cursor addressing, line/char edits, scroll regions). `PyteTerminal`
wraps the `pyte` library (an in-process VTxxx emulator) behind the *same read interface* a
Session and the renderers use -- `cols`/`rows`/`cx`/`cy`/`write()`/`snapshot()`/
`rows_text()`/`view_rows()`/`max_scroll()` -- so it slots in wherever a `Terminal` goes
(`Session(PyteTerminal())`, `tapterm --ansi`) with nothing else changing.

This is the "b-full" backend the design always anticipated, and the prerequisite for
hosting a Windows ConPTY, which emits VT100+ rather than VT52. See docs/DESIGN.md.

`pyte` is an optional dependency (the `ansi` extra) imported lazily in __init__, so
`import tappty` works without it. pyte is LGPLv3 -- fine as a separately-installed,
optional backend. Thread-safe like `Terminal` (the program thread writes while a render
thread reads). Text handling matches the VT52 `Terminal`: the incoming str is fed as code
points and rendered as written. It is encoding-agnostic -- the Session decodes a byte
source's raw bytes to characters before calling write(), so this backend just renders the
text it's handed (Unicode included). Scrollback is kept too (via `HistoryScreen`), so
`view_rows(offset)`/`max_scroll()` behave like the VT52 model's paper roll.
"""

import threading

_SCREEN_CLS = None
_STREAM_CLS = None


def _screen_class():
    """A `pyte.HistoryScreen` subclass with two fixes over the stock screen, built lazily so
    `pyte` stays an optional import:

    * It tolerates a *private* SGR. pyte routes a private `CSI > … m` (e.g. xterm's
      modifyOtherKeys, which vim emits) to `select_graphic_rendition` with `private=True`,
      but the stock handler's signature rejects that keyword and raises -- killing the reader
      thread. It isn't a real color/attribute request, so ignore the private form.
    * It implements REP (`CSI Ps b`, "repeat the preceding graphic character Ps times"),
      which pyte does not. ncurses uses REP whenever the terminfo entry offers it -- the
      common `xterm-256color` does -- to draw runs of one character (box edges, rules,
      Rogue's room walls), so without it those runs collapse to a single character.
    * Blanks it makes keep the current background colour (xterm's "bce", which
      `xterm-256color` advertises, so ncurses relies on it). pyte gets this wrong in several
      places: ED recolours only cells already written; DCH, ICH, IL, DL and scrolling (IND,
      RI, line feed at the bottom margin) fill the gap with the default colour. Then a program
      that paints the whole screen black after `ESC[40m` shows the host's own background in
      those cells. Only the background carries over, not bold/underline/reverse. With no
      background set the blanks are plain default cells, so the host's background shows.
    * DL moves up a row that was never written. Stock pyte skips such a row, leaving stale
      text where a blank row should have moved up.
    """
    global _SCREEN_CLS
    if _SCREEN_CLS is None:
        import pyte

        class _HistoryScreen(pyte.HistoryScreen):
            _rep_char = None  # the last graphic character drawn, for REP

            def select_graphic_rendition(self, *attrs, private=False, **kwargs):
                if private:
                    return
                super().select_graphic_rendition(*attrs)

            def draw(self, data):
                super().draw(data)
                if data:
                    self._rep_char = data[-1]

            def repeat_last_character(self, count=1, *args, private=False, **kwargs):
                # ECMA-48 REP: a missing/0 parameter means 1. Clamp to one screenful so a
                # hostile or garbled count can't stall the reader thread.
                if private or self._rep_char is None:
                    return
                count = max(1, min(count or 1, self.columns * self.lines))
                super().draw(self._rep_char * count)

            def reset(self):
                super().reset()
                self._rep_char = None

            # ---- background colour erase (bce) ----
            # Each override lets pyte do the move, then repaints the blank cells pyte left
            # with the default colour. Only rows still on the live screen are touched: a line
            # that scrolled into history has already left self.buffer.

            def _bce_blank(self):
                """The blank cell for erased/inserted space, or None when no background
                colour is set (stock pyte's blanks are already right then)."""
                bg = self.cursor.attrs.bg
                if bg == self.default_char.bg:
                    return None
                return self.default_char._replace(bg=bg)

            def _bce_fill(self, y, xs, blank):
                line = self.buffer[y]
                for x in xs:
                    line[x] = blank

            def _bce_rows(self, rows):
                blank = self._bce_blank()
                for y in rows:
                    line = self.buffer[y]
                    line.clear()
                    if blank is not None:
                        line.update(dict.fromkeys(range(self.columns), blank))

            def _region(self):
                return self.margins or (0, self.lines - 1)

            def erase_in_display(self, how=0, *args, **kwargs):
                super().erase_in_display(how, *args, **kwargs)
                y = self.cursor.y
                rows = {0: range(y + 1, self.lines), 1: range(y)}.get(how, range(self.lines))
                # pyte's own pass recoloured only cells already written and copied every
                # cursor attribute; redo the rows whole. The cursor's row (how 0/1) went
                # through erase_in_line, which already writes every cell it erases.
                self._bce_rows(rows)

            def delete_characters(self, count=None):
                super().delete_characters(count)
                blank = self._bce_blank()
                if blank is not None:
                    n = min(count or 1, self.columns - self.cursor.x)
                    self._bce_fill(self.cursor.y, range(self.columns - n, self.columns), blank)

            def insert_characters(self, count=None):
                super().insert_characters(count)
                blank = self._bce_blank()
                if blank is not None:
                    x = self.cursor.x
                    n = min(count or 1, self.columns - x)
                    self._bce_fill(self.cursor.y, range(x, x + n), blank)

            def insert_lines(self, count=None):
                top, bottom = self._region()
                y = self.cursor.y
                if not top <= y <= bottom:
                    return super().insert_lines(count)
                super().insert_lines(count)
                self._bce_rows(range(y, min(y + (count or 1), bottom + 1)))

            def delete_lines(self, count=None):
                top, bottom = self._region()
                y = self.cursor.y
                if not top <= y <= bottom:
                    return super().delete_lines(count)
                for r in range(y, bottom + 1):  # make every row exist, so pyte moves them all
                    self.buffer[r]
                super().delete_lines(count)
                self._bce_rows(range(max(y, bottom + 1 - (count or 1)), bottom + 1))

            def index(self):
                top, bottom = self._region()
                at_bottom = self.cursor.y == bottom
                super().index()
                if at_bottom:
                    self._bce_rows((bottom,))

            def reverse_index(self):
                top, bottom = self._region()
                at_top = self.cursor.y == top
                super().reverse_index()
                if at_top:
                    self._bce_rows((top,))

        _SCREEN_CLS = _HistoryScreen
    return _SCREEN_CLS


def _stream_class():
    """A `pyte.Stream` whose CSI table also routes `b` (REP) to the screen's
    `repeat_last_character` -- the parser half of the REP support in `_screen_class`."""
    global _STREAM_CLS
    if _STREAM_CLS is None:
        import pyte

        class _Stream(pyte.Stream):
            csi = dict(pyte.Stream.csi, b="repeat_last_character")

        _STREAM_CLS = _Stream
    return _STREAM_CLS


class PyteTerminal:
    def __init__(self, cols=80, rows=24, scrollback=5000):
        if cols < 1 or rows < 1:
            raise ValueError(f"cols and rows must be >= 1 (got {cols}x{rows})")
        self.cols, self.rows = cols, rows
        self.lock = threading.RLock()
        self.dirty = True
        # HistoryScreen accumulates scrolled-off lines in `.history.top` automatically as
        # the program scrolls -- the scrollback "paper roll", read non-mutatingly below.
        self._screen = _screen_class()(cols, rows, history=scrollback)
        self._stream = _stream_class()(self._screen)  # parses full ANSI on a code-point str

    # cursor position mirrors the VT52 Terminal's plain cx/cy attributes (read-only here)
    @property
    def cx(self):
        return self._screen.cursor.x

    @property
    def cy(self):
        return self._screen.cursor.y

    # ---- output (called by the hosted program, via the Session) ----
    def write(self, text):
        # The incoming str is treated as code points -- exactly how the VT52 `Terminal`
        # treats it -- so text renders as written (e.g. "café"). The Session has already
        # decoded a byte source's bytes to characters, so this just renders text.
        with self.lock:
            try:
                self._stream.feed(text)
            except Exception:
                # A hosted program must never kill the reader thread with a sequence pyte
                # can't parse: drop it and rebuild the parser so later output still renders.
                self._stream = _stream_class()(self._screen)
            self.dirty = True

    def clear(self):
        with self.lock:
            self._screen.reset()

    # ---- view (called by a renderer) ----
    def snapshot(self):
        """The whole screen as text -- exact content, no deps. How an observer reads it."""
        with self.lock:
            return "\n".join(self._screen.display)

    def rows_text(self):
        with self.lock:
            return list(self._screen.display)

    def _line_text(self, line):
        """Stringify a history line (a column->Char mapping) to a full-width row."""
        return "".join(line[x].data for x in range(self.cols))

    def max_scroll(self):
        return len(self._screen.history.top)  # scrolled-off lines available

    def view_rows(self, offset=0):
        """`rows` lines scrolled back `offset` into the history (0 = the live screen),
        without disturbing the live grid -- same contract as Terminal.view_rows."""
        with self.lock:
            display = list(self._screen.display)
            if offset <= 0:
                return display
            top = [self._line_text(ln) for ln in self._screen.history.top]
            offset = min(offset, len(top))
            combined = top + display
            end = len(combined) - offset
            return combined[end - self.rows : end]

    def _cell_row(self, line):
        """A line (column->Char mapping) -> a full-width list of styled `style.Cell`s,
        carrying each pyte Char's fg/bg/bold/reverse."""
        from tappty.style import Cell

        out = []
        for x in range(self.cols):
            c = line[x]
            out.append(
                Cell(
                    c.data or " ",
                    c.fg,
                    c.bg,
                    c.bold,
                    c.italics,
                    c.underscore,
                    c.strikethrough,
                    c.blink,
                    c.reverse,
                )
            )
        return out

    def cells(self, offset=0):
        """`rows` rows of styled `style.Cell`s scrolled back `offset` into the history
        (0 = live) -- the colored parallel to view_rows, same windowing."""
        with self.lock:
            live = [self._cell_row(self._screen.buffer[y]) for y in range(self.rows)]
            if offset <= 0:
                return live
            top = [self._cell_row(ln) for ln in self._screen.history.top]
            offset = min(offset, len(top))
            combined = top + live
            end = len(combined) - offset
            return combined[end - self.rows : end]
