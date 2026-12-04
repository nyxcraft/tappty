"""tapterm CLI: xterm-style arguments and the regular-terminal vs instrument defaults.

The interactive-default tests stub out `_run_mode` (so no real renderer/window runs) and inspect
what main() built: whether keystrokes are raw and which terminal backend was chosen.
"""

import os

import pytest

from tappty import cli

pty_only = pytest.mark.skipif(os.name == "nt", reason="hosts a command on a POSIX pty")
needs_pyte = pytest.mark.skipif(
    not cli._have_pyte(), reason="the real-terminal default needs pyte"
)


@pty_only
def test_e_runs_command_like_dashdash(capsys):
    assert cli.main(["--headless", "-e", "echo", "hi-from-e"]) == 0
    assert "hi-from-e" in capsys.readouterr().out


@pty_only
def test_cwd_runs_in_directory(tmp_path, capsys):
    assert cli.main(["--headless", "-cd", str(tmp_path), "--", "sh", "-c", "pwd"]) == 0
    out = capsys.readouterr().out
    assert str(tmp_path) in out or os.path.realpath(str(tmp_path)) in out


def _capture_build(monkeypatch):
    """Run main() with a stubbed renderer; return the (raw, terminal-class-name) it built."""
    seen = {}

    def fake_run_mode(ap, a, sess, term, mode, title):
        seen["raw"] = a.raw
        seen["term"] = type(term).__name__
        seen["cols"], seen["rows"] = term.cols, term.rows
        seen["exit_when_done"] = a.exit_when_done
        return 0

    monkeypatch.setattr(cli, "_run_mode", fake_run_mode)
    return seen


@pty_only
@needs_pyte
def test_interactive_is_a_real_terminal_by_default(monkeypatch):
    seen = _capture_build(monkeypatch)
    cli.main(["--cui", "--", "true"])
    assert seen["raw"] is True
    assert seen["term"] == "PyteTerminal"  # full-ANSI backend
    assert seen["exit_when_done"] is True  # closes on exit, like xterm


@pty_only
def test_cooked_is_line_oriented_vt52(monkeypatch):
    seen = _capture_build(monkeypatch)
    cli.main(["--cui", "--cooked", "--", "true"])
    assert seen["raw"] is False
    assert seen["term"] == "Terminal"  # the VT52 instrument grid
    assert seen["exit_when_done"] is False  # instrument mode holds the view


@pty_only
def test_hold_keeps_an_interactive_session_open(monkeypatch):
    seen = _capture_build(monkeypatch)
    cli.main(["--cui", "-hold", "--", "true"])
    assert seen["exit_when_done"] is False


@pty_only
def test_geometry_overrides_cols_rows(monkeypatch):
    seen = _capture_build(monkeypatch)
    cli.main(["--cui", "--cooked", "-geometry", "100x30", "--", "true"])
    assert (seen["cols"], seen["rows"]) == (100, 30)


def test_bad_geometry_errors_cleanly(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["-geometry", "not-a-size", "--", "true"])
    assert e.value.code == 2
    assert "COLSxROWS" in capsys.readouterr().err


def test_web_page_requires_web(tmp_path, capsys):
    page = tmp_path / "view.html"
    page.write_text("<html></html>")
    with pytest.raises(SystemExit) as e:
        cli.main(["--headless", "--web-page", str(page), "--", "true"])
    assert e.value.code == 2 and "--web-page only applies to --web" in capsys.readouterr().err


def test_web_page_missing_file_errors_cleanly(tmp_path, capsys, monkeypatch):
    pytest.importorskip("websockets")
    monkeypatch.setattr("tappty.web_ui.run", lambda *a, **k: pytest.fail("should not serve"))
    with pytest.raises(SystemExit) as e:
        cli.main(["--web", "--web-page", str(tmp_path / "nope.html"), "--", "true"])
    assert e.value.code == 2 and "--web-page: cannot read" in capsys.readouterr().err


def test_web_page_is_passed_to_web_ui(tmp_path, monkeypatch):
    pytest.importorskip("websockets")
    page = tmp_path / "view.html"
    page.write_text("<html>__TITLE__</html>")
    seen = {}
    monkeypatch.setattr("tappty.web_ui.run", lambda *a, **k: seen.update(k))
    assert cli.main(["--web", "--web-page", str(page), "--", "true"]) == 0
    assert seen["page"] == "<html>__TITLE__</html>"


def test_linger_is_passed_to_web_ui(monkeypatch):
    pytest.importorskip("websockets")
    seen = {}
    monkeypatch.setattr("tappty.web_ui.run", lambda *a, **k: seen.update(k))
    assert cli.main(["--web", "--exit-when-done", "--linger", "3", "--", "true"]) == 0
    assert seen["linger"] == 3.0 and seen["exit_when_done"] is True


def test_negative_linger_errors_cleanly(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--web", "--linger", "-1", "--", "true"])
    assert e.value.code == 2 and "--linger must be a finite number >= 0" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["nan", "inf"])
def test_non_finite_linger_errors_cleanly(bad, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--web", "--linger", bad, "--", "true"])
    assert e.value.code == 2 and "finite" in capsys.readouterr().err


def test_linger_requires_web(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--headless", "--linger", "2", "--", "true"])
    assert e.value.code == 2 and "--linger only applies to --web" in capsys.readouterr().err
