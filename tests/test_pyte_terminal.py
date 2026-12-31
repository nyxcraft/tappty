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


# ---- background colour erase (bce) ----
# After `ESC[40m` (black background), every blank the terminal makes must be black, or the
# renderer's own background shows through in a program that paints the screen black.


def _bgs(t):
    """The background colour of every cell on the live screen, row by row."""
    return [[c.bg for c in row] for row in t.cells()]


def test_bce_clear_screen_fills_every_cell_including_unwritten_rows():
    """ED 2 with a background set colours the whole screen, not just cells already written
    (stock pyte leaves never-written cells default)."""
    t = PyteTerminal(10, 4)
    t.write("hi")  # row 0 partly written; rows 1-3 never touched
    t.write("\x1b[40m\x1b[2J")
    assert all(bg == "black" for row in _bgs(t) for bg in row)
    assert t.snapshot().strip() == ""


def test_bce_partial_erase_in_display():
    """ED 0 (cursor to end) colours the rest of the cursor's row and every row below;
    ED 1 colours the rows above and the start of the cursor's row."""
    t = PyteTerminal(6, 4)
    t.write("\x1b[2;3H\x1b[44m\x1b[J")  # row 1, col 2
    bgs = _bgs(t)
    assert bgs[0] == ["default"] * 6
    assert bgs[1] == ["default"] * 2 + ["blue"] * 4
    assert bgs[2] == bgs[3] == ["blue"] * 6
    t = PyteTerminal(6, 4)
    t.write("\x1b[3;3H\x1b[44m\x1b[1J")  # row 2, col 2
    bgs = _bgs(t)
    assert bgs[0] == bgs[1] == ["blue"] * 6
    assert bgs[2] == ["blue"] * 3 + ["default"] * 3
    assert bgs[3] == ["default"] * 6


def test_bce_carries_only_the_background():
    """Erased cells take the background colour but not bold/underline/reverse."""
    t = PyteTerminal(6, 2)
    t.write("\x1b[1;4;7;31;42m\x1b[2J")
    for row in t.cells():
        for c in row:
            assert c.bg == "green" and c.fg == "default"
            assert not (c.bold or c.underline or c.reverse)


def test_bce_delete_characters_fills_the_gap_at_the_line_end():
    """DCH shifts the rest of the line left; the gap it opens at the right takes the
    background colour (the case of a status line that got shorter)."""
    t = PyteTerminal(8, 1)
    t.write("\x1b[40m\x1b[2Jabcdefgh\x1b[1;3H\x1b[3P")  # delete "cde"
    assert t.rows_text()[0] == "abfgh   "
    assert _bgs(t)[0] == ["black"] * 8


def test_bce_insert_characters_fills_the_inserted_blanks():
    t = PyteTerminal(8, 1)
    t.write("abcdef\x1b[1;3H\x1b[41m\x1b[2@")
    assert t.rows_text()[0] == "ab  cdef"
    bgs = _bgs(t)[0]
    assert bgs[2:4] == ["red", "red"]
    assert bgs[:2] == ["default", "default"] and bgs[4:] == ["default"] * 4


def test_bce_scrolling_inside_margins():
    """Scrolling within a DECSTBM region (line feed at the bottom margin, RI at the top
    margin, IL and DL) fills the new row with the background colour and leaves the rows
    outside the region alone."""
    t = PyteTerminal(4, 5)
    t.write("\x1b[40m\x1b[2J")  # all black
    t.write("\x1b[0m\x1b[1;1HTTTT\x1b[5;1HBBBB")  # rows outside the region, default bg
    t.write("\x1b[2;4r")  # region rows 1-3 (0-based)
    t.write("\x1b[44m\x1b[4;1H\n")  # line feed at the bottom margin scrolls the region up
    bgs = _bgs(t)
    assert bgs[3] == ["blue"] * 4
    assert t.rows_text()[0] == "TTTT" and t.rows_text()[4] == "BBBB"
    assert bgs[0] == ["default"] * 4 and bgs[4] == ["default"] * 4
    t.write("\x1b[42m\x1b[2;1H\x1bM")  # RI at the top margin scrolls the region down
    assert _bgs(t)[1] == ["green"] * 4
    t.write("\x1b[41m\x1b[3;1H\x1b[L")  # IL: new row at the cursor
    assert _bgs(t)[2] == ["red"] * 4
    t.write("\x1b[45m\x1b[2;1H\x1b[M")  # DL: new row at the bottom margin
    assert _bgs(t)[3] == ["magenta"] * 4
    assert t.rows_text()[0] == "TTTT" and t.rows_text()[4] == "BBBB"


def test_bce_without_a_background_blanks_stay_default():
    """With no background colour set, every erase/insert/scroll leaves default blanks, so
    an ordinary program still shows the renderer's own background."""
    t = PyteTerminal(6, 3)
    t.write("abcdef\r\nghijkl\r\nmnopqr")
    t.write("\x1b[1;3H\x1b[2P\x1b[2;2H\x1b[@\x1b[L\x1b[M\x1b[3;1H\n\x1b[H\x1bM\x1b[J\x1b[2J")
    assert all(bg == "default" for row in _bgs(t) for bg in row)


def test_bce_scrolling_does_not_recolour_history():
    """A line that scrolls off the top keeps its own colours in history; the blank row
    that replaces it at the bottom is the one that takes the background."""
    t = PyteTerminal(4, 2)
    t.write("\x1b[31mAAAA\x1b[0m\r\nBBBB")
    t.write("\x1b[44m\r\n")  # scroll: "AAAA" goes to history
    old = t.cells(1)[0]
    assert "".join(c.char for c in old) == "AAAA"
    assert all(c.fg == "red" and c.bg == "default" for c in old)
    assert _bgs(t)[1] == ["blue"] * 4


def test_delete_lines_moves_up_a_never_written_row():
    """DL at a written row whose successor was never written must blank it; stock pyte
    skipped the move and left the old text in place."""
    t = PyteTerminal(5, 3)
    t.write("AAAAA\x1b[H\x1b[M")
    assert t.rows_text() == ["     "] * 3
