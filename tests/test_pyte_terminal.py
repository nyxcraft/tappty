"""PyteTerminal: the full-ANSI backend, drop-in for the VT52 Terminal.

These exercise sequences the VT52 `Terminal` cannot handle (SGR color, CSI cursor
addressing, erase-in-display, UTF-8), and confirm it presents the same read interface a
Session/renderer needs. Skips if `pyte` (the `ansi` extra) isn't installed.
"""

import pytest

pytest.importorskip("pyte")

from tappty.pyte_terminal import PyteTerminal
from tappty.session import Session
from tappty.source import EngineSource
from tappty.terminal import Terminal


def test_cells_carry_sgr_color_bold_and_reverse():
    """cells() exposes per-cell SGR attributes (what the GUI renderers draw in color)."""
    t = PyteTerminal(40, 2)
    t.write("\x1b[31mRED\x1b[0m \x1b[1;32mB\x1b[0m\x1b[7mV\x1b[0m")
    row = t.cells()[0]
    assert "".join(c.char for c in row).rstrip() == "RED BV"
    assert row[0].char == "R" and row[0].fg == "red" and not row[0].bold
    assert row[4].char == "B" and row[4].fg == "green" and row[4].bold  # 1;32 = bold green
    assert row[5].char == "V" and row[5].reverse
    # plain text is the default style, so a renderer draws it in the phosphor color
    plain = PyteTerminal(10, 1)
    plain.write("hi")
    assert all(c.fg == "default" and c.bg == "default" for c in plain.cells()[0])


def test_cells_carry_italic_underline_strike_blink():
    """cells() exposes italic (SGR 3), underline (4), strikethrough (9), blink (5)."""
    t = PyteTerminal(20, 1)
    t.write("\x1b[3mI\x1b[0m\x1b[4mU\x1b[0m\x1b[9mS\x1b[0m\x1b[5mB\x1b[0m")
    row = t.cells()[0]
    assert row[0].char == "I" and row[0].italic and not row[0].underline
    assert row[1].char == "U" and row[1].underline
    assert row[2].char == "S" and row[2].strike and not row[2].blink
    assert row[3].char == "B" and row[3].blink and not row[3].strike


def test_cells_include_scrollback_with_color():
    """cells(offset) windows into history like view_rows, keeping each line's color."""
    t = PyteTerminal(20, 2)
    t.write("\x1b[34mTOP\x1b[0m\r\n")  # blue, will scroll into history
    for i in range(5):
        t.write(f"line{i}\r\n")
    assert t.max_scroll() >= 4
    back = t.cells(t.max_scroll())  # the oldest window
    assert back[0][0].char == "T" and back[0][0].fg == "blue"


def test_sgr_color_is_parsed_not_printed():
    """ANSI color codes affect attributes, not text -- the VT52 model would print them."""
    t = PyteTerminal(40, 5)
    t.write("\x1b[31;1mRED\x1b[0m done")
    assert t.rows_text()[0].startswith("RED done")
    # the VT52 Terminal, by contrast, leaves the escape bytes mangling the line
    v = Terminal(40, 5)
    v.write("\x1b[31;1mRED\x1b[0m done")
    assert "RED done" not in v.rows_text()[0]


def test_csi_cursor_addressing():
    t = PyteTerminal(40, 6)
    t.write("\x1b[3;5Hhi")  # row 3, col 5 (1-based) -> y=2, x=4
    assert t.rows_text()[2][4:6] == "hi"
    assert (t.cx, t.cy) == (6, 2)  # cursor advanced past "hi"


def test_erase_in_display():
    t = PyteTerminal(20, 3)
    t.write("aaaa\r\nbbbb\r\ncccc")
    t.write("\x1b[H\x1b[2J")  # home + clear whole screen
    assert t.snapshot().strip() == ""
    assert (t.cx, t.cy) == (0, 0)


def test_unicode_text_renders_as_written():
    """Text is treated as code points (like the VT52 Terminal): EngineSource/CastSource
    Unicode renders as written -- it is NOT re-encoded as latin-1 bytes."""
    t = PyteTerminal(20, 2)
    t.write("café — ok")  # plain Python text, em dash included
    assert t.rows_text()[0].startswith("café — ok")


def test_drop_in_read_interface_matches_terminal():
    """Same attributes/methods a Session.snapshot() and the renderers read."""
    t = PyteTerminal(80, 24)
    for name in ("cols", "rows", "cx", "cy"):
        assert isinstance(getattr(t, name), int)
    for meth in ("write", "snapshot", "rows_text", "view_rows", "max_scroll", "clear"):
        assert callable(getattr(t, meth))


def test_scrollback_paper_roll():
    """Scrolled-off lines are kept and viewable via view_rows(offset)/max_scroll(), without
    disturbing the live screen -- same contract as the VT52 Terminal's scrollback."""
    t = PyteTerminal(12, 3)  # 3 visible rows
    for i in range(8):
        t.write(f"line{i}\r\n")  # several lines scroll off the top
    assert t.max_scroll() >= 5
    assert t.view_rows(0) == t.rows_text()  # offset 0 = the live screen
    assert not any("line0" in r for r in t.view_rows(0))  # line0 is off the live screen
    top = t.view_rows(t.max_scroll())  # scroll to the very top of history
    assert top[0].startswith("line0")
    assert len(top) == 3  # always returns `rows` lines


def test_as_session_backend():
    """A Session driving PyteTerminal renders an ANSI-emitting program correctly."""

    def runner(emit, readline):
        emit("\x1b[2;1Hsecond line\x1b[1;1Hfirst")

    sess = Session(PyteTerminal(80, 24), source=EngineSource(runner))
    sess.run_blocking()
    snap = sess.snapshot()
    assert snap["rows"][0].startswith("first")
    assert snap["rows"][1].startswith("second line")
    assert snap["cols"] == 80 and snap["rows_n"] == 24


def test_rep_repeats_the_preceding_character():
    """REP (`CSI Ps b`) repeats the last graphic character -- ncurses emits it for runs of one
    character whenever terminfo offers `rep` (xterm-256color does), e.g. a box's top edge."""
    t = PyteTerminal(20, 2)
    t.write("-\x1b[9b|")
    assert t.rows_text()[0].rstrip() == "-" * 10 + "|"
    # it keeps the current SGR, like any drawn character
    c = PyteTerminal(10, 1)
    c.write("\x1b[32m=\x1b[3b\x1b[0m")
    row = c.cells()[0]
    assert "".join(x.char for x in row[:4]) == "====" and all(x.fg == "green" for x in row[:4])


def test_rep_edge_cases_are_harmless():
    """A missing/zero count means 1; REP before anything was drawn is a no-op; a huge count is
    clamped to one screenful (no stall); a reset forgets the character."""
    t = PyteTerminal(10, 2)
    t.write("\x1b[b")  # nothing drawn yet -> no-op
    assert t.rows_text()[0].strip() == ""
    t.write("x\x1b[b\x1b[0b")  # missing and zero both mean 1
    assert t.rows_text()[0].rstrip() == "xxx"
    t.write("\x1b[999999999b")  # clamped -- returns promptly, screen still sane
    assert len(t.rows_text()) == 2 and all(len(r) == 10 for r in t.rows_text())
    t.write("\x1bc\x1b[3b")  # RIS resets; REP has nothing to repeat
    assert all(r.strip() == "" for r in t.rows_text())


def test_rep_survives_parser_rebuild():
    """The rebuilt parser after an unparseable sequence still understands REP."""
    t = PyteTerminal(20, 1)
    t._stream = None  # force the error path: feed() on None raises, write() rebuilds
    t.write("ignored")
    t.write("*\x1b[4b")
    assert "*****" in t.rows_text()[0]
