"""The board's log has the time in front of every line (factory/logstamp.py)."""
import io
import re
import sys
import threading
from types import SimpleNamespace

from factory import board, cli, keepalive, logstamp

T = "2026-12-15T09:30:00Z"
STAMP = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ")


def _stamped():
    out = io.StringIO()
    return logstamp.Stamped(out, clock=lambda: T), out


def test_every_line_starts_with_the_time():
    s, out = _stamped()
    print("[factory] keepalive o/game: HTTP 500", file=s)   # print writes the text and the line end separately
    s.write("two\nlines\n")
    assert out.getvalue() == f"{T} [factory] keepalive o/game: HTTP 500\n{T} two\n{T} lines\n"


def test_a_line_written_in_pieces_is_stamped_once():
    s, out = _stamped()
    for piece in ("Traceback ", "(most recent call last):", "\n", "", "  File x\n"):
        s.write(piece)
    assert out.getvalue() == f"{T} Traceback (most recent call last):\n{T}   File x\n"


def test_an_empty_line_gets_its_time_too():
    s, out = _stamped()
    s.write("a\n\nb")
    s.writelines(["c\n"])
    assert out.getvalue() == f"{T} a\n{T} \n{T} bc\n"


def test_the_stream_underneath_answers_the_rest():
    s, out = _stamped()
    assert s.closed is False and s.getvalue() == ""


def test_the_time_is_iso_8601_in_utc():
    out = io.StringIO()
    logstamp.Stamped(out).write("x\n")
    assert STAMP.match(out.getvalue())


def test_lines_of_several_threads_each_get_their_time():
    s, out = _stamped()
    threads = [threading.Thread(target=lambda n=n: [s.write(f"thread {n}\n") for _ in range(50)]) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    lines = out.getvalue().splitlines()
    assert len(lines) == 200 and all(line.startswith(f"{T} thread ") for line in lines)


def test_the_board_stamps_what_it_and_its_loops_print(monkeypatch):
    """cmd_board wraps stdout and stderr once; the keepalive's lines and errors carry the time from then on."""
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    def serve(repos, local, branch, port, conf):
        keepalive.tick(["o/game"], {}, 0.0, 40, last=lambda repo: 1 / 0)
        print("Traceback (most recent call last):", file=sys.stderr)
    monkeypatch.setattr(board, "serve", serve)
    assert cli.cmd_board(SimpleNamespace(repos=["o/game"], local=[], port=0)) == 0
    logstamp.install()   # a second call does not stamp twice
    print("again")
    assert re.fullmatch(STAMP.pattern + r"\[factory\] keepalive o/game: division by zero\n" + STAMP.pattern[1:] + r"again\n",
                        out.getvalue())
    assert STAMP.match(err.getvalue()) and err.getvalue().count("Z ") == 1
