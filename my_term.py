#!/usr/bin/env -S python3 -I -S
"""my_term -- the one module that knows the terminal.

Which terminal it is, an image pasted into it, an image shown in it, a
key prompt, one line edited, the window's width, a busy line, rich text, a full-screen viewer and a free-text editor: for iTerm2 (macOS) and Secure
ShellFish (iOS, iPadOS), directly or inside tmux, over ssh or not. A tool
asks it by capability -- detect(), image_from(), show(), Prompt, line(), widen(),
Busy, render(), view(), edit() -- and never
looks at a terminal itself, so a new terminal changes this file alone.

Python 3.9 grammar and the standard library only. `python3 my_term.py -h`
says how to try it from a shell; `--run-tests [<filter>]` runs its tests.
"""
from __future__ import annotations

import ast
import atexit
import base64
import binascii
import codecs
import colorsys
import contextlib
import fcntl
import hashlib
import io
import json
import os
import re
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Final, Generator, Iterator, Literal, Mapping, Protocol, Sequence, TextIO, Union, \
    cast, overload

VERSION: Final = "1.13"
NAME: Final = "my_term"

Kind = Literal["iterm2", "shellfish", "other"]
Run = Callable[[Sequence[str]], str]    # a command's words -> its stdout; OSError or CalledProcessError when it fails

ANSWER_WAIT: Final = 0.2                # seconds a control string's next byte may take: Alt and _ typed end sooner
# seconds a terminal has to answer ask(): DA1's answer ends the wait, so only a terminal that answers nothing waits
# it out. Over ssh iTerm2's answers were seen to take more than 0.2 s: one that comes after the wait is echoed.
REPLY_WAIT: Final = 2.0
# seconds after its question an answer is still waited for: by ask() once the terminal began to answer (over ssh DA1's
# came seconds after the others), and by settle(), so it never lands in what reads the terminal next
OWED_WAIT: Final = 5.0
LATE_WAIT: Final = 0.1                  # seconds drop_pending() gives a reply that comes late to come, before it flushes
XTVERSION: Final = b"\x1b[>q"           # "which terminal are you?" -- answered ESC P >| <name version> ESC \
DA1: Final = b"\x1b[c"                  # answered by every terminal: sent after a question, its answer ends the wait
DSR: Final = b"\x1b[6n"                 # "where is the cursor?" -- answered ESC [ <row> ; <column> R
XTVERSION_ANSWER: Final = re.compile(rb"\x1bP>\|([^\x1b]*)\x1b\\")
DA1_ANSWER: Final = re.compile(rb"\x1b\[\?[0-9;]*c")
DSR_ANSWER: Final = re.compile(rb"\x1b\[([0-9]+);([0-9]+)R")
OSC10: Final = b"\x1b]10;?\x1b\\"      # "what is your text colour?" -- answered ESC ] 10;rgb:<r>/<g>/<b> ST or BEL
FOREGROUND_ANSWER: Final = re.compile(
    rb"\x1b\]10;rgb:([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})/([0-9a-fA-F]{1,4})(?:\x1b\\|\x07)")
# ⚠️ between two cursor reports, then wiped: the cursor saved before it put back, the line cleared from there
EMOJI_MEASURE: Final = b"\x1b7" + DSR + "⚠️".encode() + DSR + b"\x1b8\x1b[K"
CELL_SIZE_ANSWER: Final = re.compile(rb"\x1b\[6;([0-9]+);([0-9]+)t")
# after ESC, what opens a control string -- APC, DCS, OSC, PM, SOS -- which ends at ST (ESC \), an OSC also at BEL:
# a terminal's answer (iTerm2 answers a picture ESC _Gi=0;OK ESC \ although asked not to), never a key
STRING_INTRO: Final = "_P]^X"
# any of the answers above: a CSI ending R, c or t (no key a terminal sends ends so), or a control string
REPLY: Final = re.compile(rb"\x1b\[[?>]?[0-9;]*[Rct]|\x1b[_P^X][^\x1b]*\x1b\\|\x1b\][^\x1b\x07]*(?:\x1b\\|\x07)")
TYPED_AHEAD: Final = bytearray()        # input that came while ask() waited for a reply: Prompt reads it first
TMUX_CELL_SIZE: Final = "#{window_cell_height}\t#{window_cell_width}"
TMUX_WHO: Final = "#{client_termtype}\t#{allow-passthrough}"
TMUX_WHERE: Final = "#{pane_top}\t#{pane_left}\t#{status}\t#{status-position}"
TMUX_WIDTHS: Final = "#{client_width}\t#{pane_width}"
WIDEN_WAIT: Final = 1.0                 # seconds a terminal has to widen its window
# the terminals seen to draw an image sent through tmux's passthrough (iTerm2 3.7.7, tmux 3.8); ShellFish's own
# page says images do not come through tmux, and no run has shown otherwise yet
DRAWS_THROUGH_TMUX: Final[frozenset[str]] = frozenset({"iterm2"})
KITTY_CHUNK: Final = 4096               # base64 bytes in one kitty graphics escape: the protocol's limit
IMAGE_SUFFIXES: Final = (".png", ".jpg", ".jpeg", ".gif", ".heic", ".webp", ".tiff", ".tif", ".bmp")
IMAGE_MAGIC: Final = ((b"\x89PNG\r\n\x1a\n", ".png"), (b"\xff\xd8\xff", ".jpg"), (b"GIF87a", ".gif"),
                      (b"GIF89a", ".gif"))
BASE64_TEXT: Final = re.compile(r"[A-Za-z0-9+/=\s]+")
PASTED_PREFIX: Final = "pasted-"
BASE64_HINT: Final = "paste the image as base64 instead (iTerm2: Paste Base64-Encoded Contents)"


class Err(Exception):
    """A failure a person can act on: CODE names the line that raised it."""

    def __init__(self, code: str, text: str, rc: int = 1) -> None:
        super().__init__(f"{code}: {text}")
        self.code, self.text, self.rc = code, text, rc


# -------------------------------------------------------------------------
# which terminal
# -------------------------------------------------------------------------

@dataclass(frozen=True)
class Terminal:
    """The terminal a tool talks to, as detect() found it."""
    kind: Kind
    answer: str             # what named it: XTVERSION's answer, or tmux's client_termtype; "" when nothing did
    tmux: bool              # inside tmux ($TMUX)
    passthrough: bool       # tmux lets an escape sequence through to the terminal (allow-passthrough on|all)
    at_terminal: bool       # stdin and stdout are a terminal
    emoji_cells: int = 2    # the cells ⚠️ (a character, then U+FE0F) moved the cursor: 2 unless measured otherwise
    foreground: tuple[int, int, int] | None = None    # its own text colour (OSC 10), 0-255 each; None: not known

    def draws(self) -> bool:
        """An image can be drawn here: a terminal that draws kitty's
        graphics protocol, reached directly, or through tmux's passthrough
        where that terminal is seen to draw through it."""
        if not self.at_terminal or self.kind == "other":
            return False
        return not self.tmux or (self.passthrough and self.kind in DRAWS_THROUGH_TMUX)

    def mark(self, text: str, level: Level) -> str:
        """TEXT marked as LEVEL, a level of PRIORITY or TRAFFIC_LIGHT: in
        its colour (LEVEL_STYLES) -- or, where this terminal's own text
        colour has that colour's hue, in its highlight (dim, reverse video),
        so no level looks like normal text; normal is that text colour.
        Its leading spaces stay plain, and each stretch between TEXT's own
        codes is marked on its own, so a bold word inside does not end the
        mark. Not a terminal (piped, captured): TEXT unmarked."""
        colour, highlight = LEVEL_STYLES[level]
        if not self.at_terminal or not colour:
            return text
        how = highlight if self.foreground is not None and hue_of(self.foreground) == colour else colour
        body = text.lstrip(" ")
        parts = SGR_SPLIT.split(body)        # the codes at the odd places
        return text[:len(text) - len(body)] + "".join(
            _styled(part, how) if k % 2 == 0 and part else part for k, part in enumerate(parts))

    def said(self) -> str:
        """One line for a tool's -V: what the terminal is, what named it,
        its own text colour when it said it (the hue mark() keeps apart
        from), and whether images are drawn -- if not, why not."""
        if not self.at_terminal:
            named = "not a terminal"
        elif self.answer:
            named = f"{'tmux client_termtype' if self.tmux else 'XTVERSION'} {self.answer!r}"
            named += "" if self.emoji_cells == 2 else f", ⚠️ {self.emoji_cells} cell{'s' * (self.emoji_cells != 1)}"
        else:
            named = ""
        if self.foreground is not None:
            r, g, b = self.foreground
            named += f"{', ' * bool(named)}text #{r:02x}{g:02x}{b:02x} {hue_of(self.foreground)}"
        if not named:
            named = f"no answer in {REPLY_WAIT:g} s" if not self.tmux else "tmux names no terminal"
        where = f", inside tmux (passthrough {'on' if self.passthrough else 'off'})" if self.tmux else ""
        if self.draws():
            how = "images drawn"
        elif self.at_terminal and self.kind != "other" and not self.passthrough:
            how = "images named by their file: tmux holds them back (set -g allow-passthrough on)"
        elif self.at_terminal and self.kind != "other":
            how = f"images named by their file: {self.kind} through tmux not yet seen to draw"
        else:
            how = "images named by their file"
        return f"terminal: {self.kind} ({named}){where} -- {how}"


def kind_of(answer: str) -> Kind:
    """The terminal ANSWER names: iTerm2's XTVERSION answer starts
    'iTerm2'; ShellFish's names it. Anything else -- tmux answering for
    itself among them -- is 'other'."""
    low = answer.strip().lower()
    if low.startswith("iterm2"):
        return "iterm2"
    if "shellfish" in low:
        return "shellfish"
    return "other"


def string_opens(seq: str) -> bool:
    """SEQ, input since an ESC, opens a control string (STRING_INTRO)."""
    return len(seq) >= 2 and seq[0] == "\x1b" and seq[1] in STRING_INTRO


def string_done(seq: str) -> bool:
    """SEQ, a control string from its ESC, is whole: it ends at ST, an OSC also at BEL."""
    return len(seq) >= 4 and seq.endswith("\x1b\\") or seq[1:2] == "]" and seq.endswith("\x07")


def run_cmd(words: Sequence[str]) -> str:
    """WORDS run, their stdout: the Run every caller gets unless a test
    gives another. CalledProcessError when they fail."""
    return subprocess.run(list(words), check=True, capture_output=True, text=True, timeout=5).stdout


@dataclass(frozen=True)
class Unanswered:
    """A question of ask()'s that ended without the answer it waited for:
    what is missing may still come, into whatever is read next."""
    waited: float                           # seconds, from the question written
    why: Literal["time up", "empty read"]   # WAIT passed, or the terminal was readable and gave nothing
    replies: bytes                          # the terminal's replies that did come; what was typed is none

    def said(self) -> str:
        """One line for a tool's log."""
        return f"the terminal's answer missing after {self.waited:.2f} s ({self.why}); came: {self.replies!r}"


UNANSWERED: Final[list[Unanswered]] = []    # this run's, the oldest first: ask() adds, the caller prints and clears


@dataclass(frozen=True)
class Owed:
    """An answer a terminal may still send: ask() ended before it came."""
    until: re.Pattern[bytes]                # what ends it
    end: float                              # time.monotonic() it is given up at
    pid: int                                # the process that asked: a fork of it owes nothing


OWED: Final[dict[int, Owed]] = {}           # by the descriptor the answer comes on: ask() adds, settle() takes


@contextlib.contextmanager
def _unechoed(fd: int, lines: bool) -> Generator[None]:
    """FD's terminal without echo -- without LINES, each byte readable as it comes, too. Its mode is put back however
    this ends; Ctrl-C still interrupts."""
    saved = termios.tcgetattr(fd)
    quiet = termios.tcgetattr(fd)
    quiet[3] &= ~termios.ECHO
    if not lines:
        quiet[3] &= ~termios.ICANON
        quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 0, 0
    termios.tcsetattr(fd, termios.TCSANOW, quiet)
    try:
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def _read_until(fd: int, until: re.Pattern[bytes], end: float, answering_end: float,
                ) -> tuple[bytes, Literal["", "time up", "empty read"]]:
    """What came on FD until UNTIL matched it (""), or why it ended without: END passed -- ANSWERING_END, once a
    reply came -- or an empty read. What is there already is read even after END."""
    got = b""
    while not until.search(got):
        left = (answering_end if REPLY.search(got) else end) - time.monotonic()
        if not select.select([fd], [], [], max(left, 0.0))[0]:
            return got, "time up"
        chunk = os.read(fd, 1024)
        if not chunk:
            return got, "empty read"
        got += chunk
    return got, ""


def ask(question: bytes, until: re.Pattern[bytes], fd_in: int = 0, fd_out: int = 1,
        wait: float = REPLY_WAIT) -> bytes:
    """QUESTION written to the terminal (FD_OUT), its answer read from it
    (FD_IN) without echo, line editing or waiting for a line, until UNTIL
    matches what came or WAIT seconds pass -- OWED_WAIT once a first reply
    came: the terminal's replies that came. What the user typed meanwhile
    is no reply: it is kept in TYPED_AHEAD, where Prompt reads it first.
    Ended without UNTIL, it leaves an entry in UNANSWERED, and the answer
    is owed: settle() reads it. The terminal's mode is put back however
    this ends; Ctrl-C still interrupts."""
    settle(fd_in)                           # an earlier question's late answer would end this one
    with _unechoed(fd_in, lines=False):
        start = time.monotonic()
        OWED[fd_in] = Owed(until, start + OWED_WAIT, os.getpid())
        os.write(fd_out, question)
        got, why = _read_until(fd_in, until, start + wait, start + max(wait, OWED_WAIT))
        waited = time.monotonic() - start
    TYPED_AHEAD.extend(REPLY.sub(b"", got))
    replies = b"".join(m.group(0) for m in REPLY.finditer(got))
    if why:
        UNANSWERED.append(Unanswered(waited, why, replies))
    else:
        del OWED[fd_in]
    return replies


def settle(fd: int) -> None:
    """The answer FD's terminal still owes (ask() ended before it came) read and dropped, not echoed; keys typed
    meanwhile are kept in TYPED_AHEAD. Called before something else reads the terminal: a program started on it, an
    execv(), os._exit() -- a normal exit does it by itself. Nothing owed: nothing done. Else it ends with the answer,
    OWED_WAIT seconds after its question at the latest. A terminal that is gone owes nothing; in the background
    nothing is read, as it would stop this process."""
    owed = OWED.get(fd)
    if owed is None:
        return
    if owed.pid == os.getpid() and _foreground(fd):
        try:
            with _unechoed(fd, lines=False):
                got, _ = _read_until(fd, owed.until, owed.end, owed.end)
            TYPED_AHEAD.extend(REPLY.sub(b"", got))
        except (OSError, termios.error):
            pass
    del OWED[fd]


def _foreground(fd: int) -> bool:
    """This process may use FD's terminal: it is in its foreground, or no job control is on it."""
    try:
        return os.tcgetpgrp(fd) == os.getpgrp()
    except OSError:
        return True


@atexit.register
def _settle_all() -> None:
    """Nothing a terminal still owes this process is left to the shell that reads it next. Ctrl-C ends the wait."""
    with contextlib.suppress(KeyboardInterrupt):
        for fd in list(OWED):
            settle(fd)


def drop_pending(fd: int, wait: float = LATE_WAIT) -> None:
    """All input that came on FD before now, or comes within WAIT seconds,
    dropped, so an answer read next was given after its question was shown:
    keys typed ahead (TYPED_AHEAD too) and a terminal's late replies, not
    echoed meanwhile; an answer still owed is waited for (settle()). Called
    right before the question is shown. FD that is no terminal keeps its
    input: its lines are the answers. The terminal's mode is put back
    however this ends; Ctrl-C still interrupts."""
    if not os.isatty(fd):
        return
    settle(fd)
    with _unechoed(fd, lines=True):
        time.sleep(wait)
        termios.tcflush(fd, termios.TCIFLUSH)
        TYPED_AHEAD.clear()


def detect(env: Mapping[str, str] | None = None, fd_in: int = 0, fd_out: int = 1, run: Run = run_cmd) -> Terminal:
    """The terminal on FD_IN and FD_OUT. Directly: its own answer to
    XTVERSION (it comes over ssh, where TERM_PROGRAM and LC_TERMINAL do
    not), DA1 sent after it so a terminal that does not know XTVERSION ends
    the wait at once. Inside tmux ($TMUX in ENV) tmux answers XTVERSION for
    itself, so tmux is asked instead: the terminal its client names
    (client_termtype) and whether passthrough is on. Not a terminal, or no
    answer: 'other'. Asked once per run: the answer costs a round trip,
    REPLY_WAIT where nothing answers.

    Directly, the same question also measures ⚠️: written between two
    cursor reports (DSR), then wiped (the cursor put back, the line cleared
    from there on); the columns it moved are what cells() counts for it from
    then on -- 2 when not measured (tmux, no answer, the line wrapped).
    And it asks the terminal's own text colour (OSC 10), which
    Terminal.mark() keeps every level apart from -- unknown (None) inside
    tmux, which would answer for itself, and where nothing answers."""
    env = os.environ if env is None else env
    tmux = bool(env.get("TMUX"))
    EMOJI_CELLS[0] = 2
    if not (os.isatty(fd_in) and os.isatty(fd_out)):
        return Terminal("other", "", tmux, False, False)
    if tmux:
        try:
            said = run(["tmux", "display-message", "-p", TMUX_WHO])
        except (OSError, subprocess.SubprocessError):
            said = ""
        answer, _, passthrough = said.rstrip("\n").partition("\t")
        return Terminal(kind_of(answer), answer, True, passthrough in ("on", "all"), True)
    got = ask(XTVERSION + OSC10 + EMOJI_MEASURE + DA1, DA1_ANSWER, fd_in, fd_out)
    m = XTVERSION_ANSWER.search(got)
    answer = m.group(1).decode("utf-8", "replace") if m else ""
    at = [(int(row), int(col)) for row, col in DSR_ANSWER.findall(got)]
    if len(at) == 2 and at[0][0] == at[1][0] and at[1][1] - at[0][1] in (1, 2):
        EMOJI_CELLS[0] = at[1][1] - at[0][1]
    fg = FOREGROUND_ANSWER.search(got)
    return Terminal(kind_of(answer), answer, False, False, True, EMOJI_CELLS[0], rgb_of(fg) if fg else None)


def rgb_of(answer: re.Match[bytes]) -> tuple[int, int, int]:
    """The colour in an OSC 10 ANSWER, 0-255 each: a component has 1 to 4
    hex digits, scaled by their count -- ffff, ff and f are all full."""
    r, g, b = (round(int(x, 16) * 255 / (16 ** len(x) - 1)) for x in answer.groups())
    return r, g, b


def hue_of(rgb: tuple[int, int, int]) -> Hue:
    """The colour a person sees in RGB (0-255 each), as near as the levels
    need it: grey (little colour, neither near black nor near white), red,
    yellow (orange among it) or green; anything else is 'other'."""
    hi, lo = max(rgb) / 255, min(rgb) / 255
    if hi - lo < 0.15:
        return "grey" if 0.25 <= (hi + lo) / 2 <= 0.85 else "other"
    degrees = colorsys.rgb_to_hsv(*(c / 255 for c in rgb))[0] * 360
    if degrees < 20 or degrees >= 330:
        return "red"
    if degrees < 75:
        return "yellow"
    return "green" if degrees < 165 else "other"


def cell_size(env: Mapping[str, str] | None = None, fd_in: int = 0, fd_out: int = 1,
              run: Run = run_cmd) -> tuple[int, int] | None:
    """Cell height and width in pixels, or None when unknown.

    tmux's window reports its cell dimensions; directly, CSI 16 t asks the
    terminal, with DA1 ending the wait when the terminal does not answer."""
    env = os.environ if env is None else env
    if not (os.isatty(fd_in) and os.isatty(fd_out)):
        return None
    if env.get("TMUX"):
        try:
            parts = run(["tmux", "display-message", "-p", TMUX_CELL_SIZE]).strip().split("\t")
            if len(parts) != 2:
                return None
            height, width = (int(part) for part in parts)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    else:
        match = CELL_SIZE_ANSWER.search(ask(b"\x1b[16t" + DA1, DA1_ANSWER, fd_in, fd_out))
        if match is None:
            return None
        height, width = int(match.group(1)), int(match.group(2))
    return (height, width) if height > 0 and width > 0 else None


# -------------------------------------------------------------------------
# a prompt's key line and input
# -------------------------------------------------------------------------

KEY_ESC: Final = "⎋"                   # the keys that type no character, by the Mac's signs for them, as the
KEY_RETURN: Final = "↩"                # arrows are ↑ ↓ → ←: a Prompt offers and returns them like any key
KEY_PGUP: Final = "⇞"
KEY_PGDN: Final = "⇟"
KEY_HOME: Final = "↖"
KEY_END: Final = "↘"
KEY_DELETE: Final = "⌦"                # the forward-delete key, ESC [ 3 ~
KEY_LABELS: Final[Mapping[str, str]] = {
    "y": "yes", "n": "no", "o": "ok", "w": "write", "b": "back", "?": "unclear",
    "s": "skip", "@": "later or agent", "u": "undo", "e": "edit",
    "v": "view", "c": "cycle", "q": "quit", "Q": "cancel", "A": "apply",
    KEY_ESC: "back",
}
# a house key a prompt does not offer -> the house key that does its work where that one is offered: y (yes, it is
# done) is o, n (no, it is not) is b, sending it back -- a refused y or n names it
KEY_DOES: Final[Mapping[str, str]] = {"y": "o", "n": "b"}
KEY_NAMES: Final[Mapping[str, str]] = {" ": "space"}     # a key whose character shows nothing: drawn by its name
NO_KEY: Final = "    > {!r} is no key here"    # a refused key's line, the house's minor-detail prefix
KEY_RESIZED: Final = "\x00resize"
KEY_WAKE: Final = "\x00wake"         # read(wake=FD): FD became readable, its bytes left to the caller
WOKE: Final = b"\x00wake"            # Prompt._byte for KEY_WAKE: longer than any byte it reads
ESC_WAIT: Final = 0.05                  # seconds after a lone ESC with nothing behind it: the Esc key itself
SEQUENCES: Final[Mapping[bytes, str]] = {
    b"\x1b[A": "↑", b"\x1b[B": "↓", b"\x1b[C": "→", b"\x1b[D": "←",
    b"\x1bOA": "↑", b"\x1bOB": "↓", b"\x1bOC": "→", b"\x1bOD": "←",
    b"\x1b[5~": KEY_PGUP, b"\x1b[6~": KEY_PGDN,
    b"\x1b[H": KEY_HOME, b"\x1bOH": KEY_HOME, b"\x1b[1~": KEY_HOME, b"\x1b[7~": KEY_HOME,
    b"\x1b[F": KEY_END, b"\x1bOF": KEY_END, b"\x1b[4~": KEY_END, b"\x1b[8~": KEY_END,
    b"\x1b[3~": KEY_DELETE,
}


ESCAPE: Final = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[#()][0-9A-Za-z]")    # CSI (colours among them), DEC line size
EMOJI_STYLE: Final = chr(0xFE0F)     # after a character: drawn as an emoji (⚠️), two cells in iTerm2
# the cells a one-cell character followed by U+FE0F takes on this run's terminal: 2 until detect() measures it
EMOJI_CELLS: Final = [2]


def cells(text: str) -> int:
    """The terminal cells TEXT takes: a wide character two, a combining one
    none, an escape code none; a one-cell character followed by U+FE0F
    (drawn as an emoji: ⚠️) as many as detect() measured on this terminal,
    two until it has (iTerm2 draws two, ShellFish 2026.36 fewer)."""
    total = 0
    for total in _prefix_cells(text):
        pass
    return total


def _prefix_cells(text: str) -> Iterator[int]:
    """cells(text[:k]) for k = 1 .. len(text), in one pass: what cut() asks
    of every start of TEXT. An escape code cut short is no escape code: its
    characters count a cell each until its last one, which makes it none."""
    ends = {m.start(): m.end() for m in ESCAPE.finditer(text)}
    total, last, start, end = 0, 0, 0, 0
    for k, ch in enumerate(text):
        if k in ends:
            start, end = k, ends[k]
        if k < end:
            yield total if k + 1 == end else total + k + 1 - start
            continue
        if ch == EMOJI_STYLE:
            if last == 1:
                total, last = total + EMOJI_CELLS[0] - 1, 2
            yield total
            continue
        last = 0 if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf") \
            else 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        total += last
        yield total


def keys_text(keys: Sequence[str]) -> str:
    """KEYS as a group of them is drawn: a run of three or more consecutive
    characters as its first and last ('1-3', 'a-z'), any other key alone,
    all apart by a space: 'B D E', 'a-z 1-9'. A key of KEY_NAMES is drawn by
    its name: 'n space'."""
    runs: list[list[str]] = []
    for key in keys:
        if runs and ord(key) == ord(runs[-1][-1]) + 1:
            runs[-1].append(key)
        else:
            runs.append([key])
    named = [[KEY_NAMES.get(key, key) for key in run] for run in runs]
    return " ".join(f"{run[0]}-{run[-1]}" if len(run) >= 3 else " ".join(run) for run in named)


def key_mode(fd: int) -> tuple[list[Any], list[Any]]:
    """The terminal FD put in the mode keys are read in, one at a time --
    no echo, no line buffering, Ctrl-C a key -- and its mode before, to put
    back with TCSADRAIN. Set with TCSANOW, never TCSAFLUSH: what was typed
    ahead stays, the first keys read."""
    saved = termios.tcgetattr(fd)
    mode = termios.tcgetattr(fd)
    mode[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
    mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
    termios.tcsetattr(fd, termios.TCSANOW, mode)
    return saved, mode


class _Keys:
    """Keys read from STDIN, a terminal, one at a time: escape sequences by
    SEQUENCES, a lone ESC the Esc key, a terminal's answer no key, a UTF-8
    character whole -- what is incomplete stays PENDING for the next read.
    STDIN is sys.stdin as it is at each call, unless given."""

    def __init__(self, stdin: TextIO | None) -> None:
        self.stdin = stdin
        self.pending = bytearray()

    def _in(self) -> TextIO:
        return sys.stdin if self.stdin is None else self.stdin

    def _byte(self, wait: float | None, wake: int | None = None) -> bytes | None:
        """The next byte of input: what a question to the terminal left
        typed ahead first. None when none came within WAIT seconds (None:
        no limit); b"" at the end of the input; WOKE when the file
        descriptor WAKE is readable and no input is, nothing read from it."""
        if TYPED_AHEAD:
            byte = bytes(TYPED_AHEAD[:1])
            del TYPED_AHEAD[:1]
            return recorded(byte)
        fd = self._in().fileno()
        ready = select.select([fd] if wake is None else [fd, wake], [], [], wait)[0]
        if not ready:
            return None
        if fd not in ready:
            return WOKE
        return recorded(os.read(fd, 1))

    def _key(self, byte: bytes) -> tuple[str, str] | None:
        """BYTE from a terminal added to what is pending: the key it
        completes ('' for none known) and the text it came as; None while it
        is incomplete. A lone ESC is the Esc key when nothing follows it
        within ESC_WAIT; a control string is no key (_string)."""
        if not byte:
            raise EOFError("terminal input closed")
        if byte in (b"\x03", b"\x04"):
            self.pending.clear()
            if byte == b"\x03":
                raise KeyboardInterrupt
            raise EOFError("Ctrl-D")
        self.pending.extend(byte)
        if string_opens(self.pending.decode("latin-1")):
            return self._string()
        if self.pending[0] == 27:
            if len(self.pending) == 1:
                follows = self._byte(ESC_WAIT)
                if follows:
                    return self._key(follows)
                key = KEY_ESC
            elif self.pending[1] in (ord("["), ord("O")) and (len(self.pending) < 3 or
                                                               not 0x40 <= self.pending[-1] <= 0x7e):
                return None
            else:
                key = SEQUENCES.get(bytes(self.pending), "")
        elif bytes(self.pending) in (b"\r", b"\n"):
            key = KEY_RETURN
        else:
            try:
                key = self.pending.decode("utf-8")
            except UnicodeDecodeError as e:
                if e.reason == "unexpected end of data" and len(self.pending) < 4:
                    return None
                key = ""
        said = bytes(self.pending).decode("utf-8", "replace")
        self.pending.clear()
        return key, said

    def _string(self) -> None:
        """The control string pending, read to its end and dropped: a
        terminal's answer, never a key, no bell. Its rest may take
        ANSWER_WAIT per byte; one that stops coming (Alt and _ typed) is
        dropped as far as it came. Ctrl-C inside it still interrupts."""
        while not string_done(self.pending.decode("latin-1")):
            follows = self._byte(ANSWER_WAIT)
            if not follows:
                break
            if follows == b"\x03":
                self.pending.clear()
                raise KeyboardInterrupt
            self.pending.extend(follows)
        self.pending.clear()


class Prompt(_Keys):
    """A key line and its input: only the offered keys are returned.

    Each key is one character; the keys that type none are KEY_ESC,
    KEY_RETURN, KEY_PGUP, KEY_PGDN, KEY_HOME, KEY_END, KEY_DELETE and the arrows
    ↑ ↓ → ←. LABELS names every key KEY_LABELS does not; keys given the
    same label are drawn as one group, '[1-3] as similar'. A SUBMENU -- a
    prompt entered from another -- offers its keys and KEY_ESC (back) and
    nothing else, so its labels may name house keys too. Reuse the prompt
    across timed reads so an incomplete escape or UTF-8 character remains
    pending. Ctrl-C raises KeyboardInterrupt; Ctrl-D and the end of the
    input raise EOFError. CHOSEN, a visible key drawn alone, is the key
    chosen before: its letter inside its brackets is drawn green.
    PLAIN_MARK, keys with a MARK: their marks are drawn without STYLE (in
    a dim line, the words a key records read at full intensity). LEAD,
    printable, starts the key line each time it is drawn ('    > ').
    A key not offered is told on a line of its own, with the key that does
    its work (KEY_DOES): "    > 'y' is no key here -- [o]k does it".
    The space bar is a second key for v wherever v is offered with its
    shared label -- unless LABELS names " ", then a key of its own, drawn
    '[space] next page'.

    q quits applying what is pending, Q cancels: quits with nothing of it
    applied. DISCARDS, the number of changes Q would throw away: when it
    is more than none, Q asks 'are you sure' first; n goes on reading.

    WRITE, for a prompt that takes words: w is offered with its shared
    label, [w]rite, and opens edit() as WRITE says -- my own editor, or
    WRITE.editor -- pictures pasted in. read() returns w once something
    was written, the text and its images in WRITTEN; thrown away or
    empty, the key line is drawn again. Input that is no terminal: the
    rest of w's line is the text. Without WRITE, w is a key like any.

    It reads STDIN and draws on STDOUT, text streams -- sys.stdin and
    sys.stdout as they are at each call, unless given -- so the key line
    lands in order with the tool's own lines on that stream, and a stream a
    test put in their place (io.StringIO) is read and written like any.
    """

    def __init__(self, keys: Sequence[str], labels: Mapping[str, str] | None = None,
                 stdin: TextIO | None = None, stdout: TextIO | None = None, *, mark: Mapping[str, str] | None = None,
                 quiet: Sequence[str] = (), style: str = "", width: int | None = None,
                 wrap_before: str = "", indent: int = 0, submenu: bool = False, chosen: str = "",
                 discards: Callable[[], int] | None = None, write: Write | None = None,
                 plain_mark: Sequence[str] = (), lead: str = "") -> None:
        if not lead.isprintable():
            raise ValueError("lead must be printable")
        extra = {} if labels is None else dict(labels)
        marks = {} if mark is None else dict(mark)
        if write is not None and "w" in extra:
            raise ValueError("write= offers w with its shared label")
        keys = (*keys, "w") if write is not None and "w" not in keys else tuple(keys)
        keys = (*keys, KEY_ESC) if submenu and KEY_ESC not in keys else keys
        if not keys or len(set(keys)) != len(keys):
            raise ValueError("keys must be nonempty and unique")
        if any(len(k) != 1 or not k.isprintable() for k in keys):
            raise ValueError("each key must be one printable character")
        if set(extra) - set(keys):
            raise ValueError("labels may name only offered keys")
        if not submenu and any(extra[k] != KEY_LABELS[k] for k in set(extra) & set(KEY_LABELS)):
            raise ValueError("a house key keeps its shared label outside a submenu")
        if not submenu:
            extra = {k: v for k, v in extra.items() if k not in KEY_LABELS}
        if any(not label or not label.isprintable() for label in extra.values()):
            raise ValueError("labels must be printable and nonempty")
        if any(k not in KEY_LABELS and k not in extra for k in keys):
            raise ValueError("each key needs a shared or caller label")
        self.space_is_view = "v" in keys and "v" not in extra and " " not in extra
        if set(quiet) - set(keys) or set(marks) - (set(keys) - set(quiet)):
            raise ValueError("quiet keys must be offered and marks must name visible keys")
        if any(not text or not text.isprintable() for text in marks.values()):
            raise ValueError("marks must be printable and nonempty")
        if set(plain_mark) - set(marks):
            raise ValueError("plain_mark must name keys with a mark")
        if chosen and (chosen not in keys or chosen in quiet):
            raise ValueError("chosen must name a visible key")
        if wrap_before and (wrap_before not in keys or wrap_before in quiet):
            raise ValueError("wrap_before must name a visible key")
        if width is not None and width < 1:
            raise ValueError("width must be positive")
        if indent < 0:
            raise ValueError("indent must not be negative")
        if style and re.fullmatch(r"[0-9]+(?:;[0-9]+)*", style) is None:
            raise ValueError("style must be SGR numbers")
        self.keys = frozenset(keys)
        visible = [k for k in keys if k not in quiet]
        self.parts: list[tuple[frozenset[str], str]] = []     # the keys a part of the line draws, and its text
        drawn: set[str] = set()
        for k in visible:
            if k in drawn:
                continue
            group = [m for m in visible if m in extra and extra[m] == extra[k]] if k in extra else [k]
            drawn.update(group)
            if len(group) > 1:
                if set(group) & {*marks, chosen}:
                    raise ValueError("a mark and chosen must name a key drawn alone")
                self.parts.append((frozenset(group), f"[{keys_text(group)}] {extra[k]}"))
            else:
                text = self._label(k, extra[k] if k in extra else KEY_LABELS[k], k == chosen)
                text += " (space)" if k == "v" and self.space_is_view else ""
                if k in marks:          # a plain mark: the line's style off around it, on again after it
                    plain = k in plain_mark and style
                    text += " " + (f"\x1b[0m{marks[k]}\x1b[{style}m" if plain else marks[k])
                self.parts.append((frozenset(group), text))
        self.style, self.width, self.wrap_before, self.indent, self.lead = style, width, wrap_before, indent, lead
        # what names a key a refused y or n points at: its own label, drawn alone ([o]k), never a group's
        self.does = {k: self._label(k, extra[k] if k in extra else KEY_LABELS[k], False)
                     for k in KEY_DOES.values() if k in visible}
        super().__init__(stdin)
        self.stdout = stdout
        self.discards = discards
        self.write = write
        self.written: Edited | None = None

    def _write(self, line: str | None) -> bool:
        """w's text written, into WRITTEN: whether there is any. LINE, w's
        line when the input is no terminal: its rest is the text."""
        assert self.write is not None
        w = self.write
        if line is None:
            self._out().write("\n")
            self._out().flush()
            got = edit(w.what, w.keep_dir, w.text, w.images, info=w.info, editor=w.editor, stdin=self._in(),
                       stdout=self._out())
        else:
            got = edit(w.what, w.keep_dir, stdin=io.StringIO(line[1:].strip()))
        if got is None or not (got.text or got.images):
            return False
        self.written = got
        return True

    def _sure(self, changes: int) -> bool:
        """Whether Q, which throws CHANGES changes away, is meant: asked
        below the key line, y or n."""
        self._out().write(f"\nAre you sure that you want to discard {changes} change{'s' if changes != 1 else ''}"
                          " and quit? ")
        sure = Prompt(("y", "n"), None, self.stdin, self.stdout, style=self.style)
        sure.pending = self.pending      # what was typed after Q answers the question
        try:
            return sure.read() == "y"
        finally:
            self._out().write("\n")

    def _out(self) -> TextIO:
        return sys.stdout if self.stdout is None else self.stdout

    @staticmethod
    def _label(key: str, label: str, chosen: bool) -> str:
        name = KEY_NAMES.get(key, key)
        drawn = paint(name, "green") if chosen else name  # green on, then 39: a style around the line goes on
        return f"[{drawn}]{label[1:]}" if label.startswith(key) else f"[{drawn}] {label}"

    def draw(self) -> None:
        """Draw the offered keys; read(draw=False) can follow other output.

        A line wider than WIDTH (the terminal's, unless given) is broken
        between keys -- before WRAP_BEFORE first -- and every row after the
        first starts INDENT columns in. LEAD, unstyled, starts the first row."""
        try:
            width = self.width or os.get_terminal_size(self._out().fileno()).columns or 80   # 0: a size nobody set
        except (OSError, ValueError):                                   # ValueError: a stream with no fd
            width = 80
        whole = " ".join(text for _, text in self.parts) + ": "
        rows: list[str] = []
        if cells(self.lead + whole) <= width:
            rows.append(whole)
        else:
            row = ""
            for i, (keys, text) in enumerate(self.parts):
                text += ": " if i == len(self.parts) - 1 else ""
                room = width - (self.indent if rows else cells(self.lead))
                if row and (self.wrap_before in keys or cells(f"{row} {text}") > room):
                    rows.append(row)
                    row = text
                else:
                    row = f"{row} {text}" if row else text
            rows.append(row)
        line = ("\n" + " " * self.indent).join(rows)
        if self.style:
            line = f"\x1b[{self.style}m{line}\x1b[0m"
        self._out().write(self.lead + line)
        self._out().flush()

    def no_key(self, key: str) -> str:
        """The line telling that KEY is none of this prompt's: "    > 'y' is
        no key here", and the offered key that does its work, KEY_DOES,
        when one does: " -- [o]k does it"."""
        does = self.does.get(KEY_DOES.get(key, ""), "")
        return NO_KEY.format(key) + (f" -- {does} does it" if does else "")

    def discard(self) -> None:
        """Discard typed-ahead input before showing a new question, as
        drop_pending() does: it takes LATE_WAIT. Input that is no terminal
        keeps its lines: they are the answers."""
        if self._in().isatty():
            self.pending.clear()
            drop_pending(self._in().fileno())

    def _line(self) -> tuple[str, str]:
        """The next line of input that is no terminal: its first character
        as the key -- an empty line KEY_RETURN, ESC KEY_ESC -- and the line.
        At the end of the input EOFError."""
        line = self._in().readline()
        if not line:
            raise EOFError("input closed")
        line = line.rstrip("\n").rstrip("\r")
        first = line[:1]
        return {"": KEY_RETURN, "\x1b": KEY_ESC}.get(first, first), line

    def read(self, wait: float = 0, draw: bool = True, resized: Callable[[], bool] | None = None,
             refused: Callable[[str], None] | None = None, wake: int | None = None,
             fresh: bool = False) -> str | None:
        """Draw the line and return an offered key, or None after WAIT seconds.

        WAIT zero waits indefinitely; DRAW false continues a timed wait
        without repeating the line. RESIZED consumes resize notifications;
        REFUSED receives each unoffered key; without it the key is told
        (no_key) on a line of its own and the key line drawn again. WAKE, a
        file descriptor the caller's background work writes to: KEY_WAKE the
        moment it is readable and no key is, its bytes left for the caller to
        read. FRESH: only a key pressed once the line is on the screen counts;
        what was typed before, or within LATE_WAIT after, is dropped
        (discard()), WAIT counted from then; a terminal that refuses this
        gives no key: EOFError. Input that is no terminal (a pipe, a file, a
        StringIO) gives a key per line, the line's first character; there a
        read waits for a line, whatever WAIT, WAKE and FRESH say. The terminal
        mode is restored on every return or exception.
        """
        if wait < 0:
            raise ValueError("wait must not be negative")
        tty = self._in().isatty()
        fd = self._in().fileno() if tty else -1
        saved, raw = key_mode(fd) if tty else (None, [])
        self.written = None
        try:
            if draw:
                self.draw()
            if fresh and tty:
                try:
                    termios.tcdrain(fd)
                    self.discard()
                except (OSError, termios.error) as e:
                    raise EOFError("the terminal refused to drop what was typed before") from e
            end = time.monotonic() + wait
            while True:
                if resized is not None and resized():
                    return KEY_RESIZED
                if not tty:
                    got = self._line()
                else:
                    left = max(0.0, end - time.monotonic()) if wait else None
                    if resized is not None:
                        left = min(left, 0.1) if left is not None else 0.1
                    byte = self._byte(left, None if self.pending else wake)   # a key begun is finished first
                    if byte == WOKE:
                        return KEY_WAKE
                    if byte is None:
                        if resized is not None and (not wait or time.monotonic() < end):
                            continue
                        return None
                    got = self._key(byte)
                    if got is None:
                        continue
                key, said = got
                if key == " " and self.space_is_view:
                    return "v"
                if key in self.keys:
                    if key == "Q" and self.discards is not None and (changes := self.discards()) > 0 \
                            and not self._sure(changes):
                        self.draw()
                        continue
                    if key == "w" and self.write is not None:
                        if saved is not None:           # the editor gets the terminal as the caller had it
                            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
                        try:
                            wrote = self._write(None if tty else said)
                        finally:
                            if saved is not None:
                                termios.tcsetattr(fd, termios.TCSANOW, raw)
                        if not wrote:
                            if tty and resized is not None and _FRAMES.get(_stream_key(self._out()), 0) > 0:
                                return KEY_RESIZED
                            self.draw()
                            continue
                    return key
                if refused is None:             # told, every time, under the key typed; then the keys again
                    shown = key if key.isprintable() else ""
                    self._out().write(f"{shown}\n{self.no_key(key or said)}\n")
                    self.draw()
                else:
                    refused(key or said)
        finally:
            if saved is not None:
                with contextlib.suppress(termios.error):    # a terminal gone has no mode; its EOFError goes on
                    termios.tcsetattr(fd, termios.TCSADRAIN, saved)


# -------------------------------------------------------------------------
# one line edited
# -------------------------------------------------------------------------

Choices = Union[Sequence[str], Callable[[str], Sequence[str]]]   # Tab's: whole lines, or made from the text before the cursor
LineEnd = Literal["enter", "eof", "esc"]
LINE_LIST: Final = 20                   # Tab-Tab lists this many choices, then '... N more'


class Writes(Protocol):
    """What line() draws on: a text stream, or a writer in front of one (a column beside a page)."""

    def write(self, s: str, /) -> int: ...

    def flush(self) -> None: ...


def common_start(words: Sequence[str]) -> str:
    """The longest start all WORDS share, "" for none: Tab's completion.
    (os.path.commonprefix did it; Python 3.15 deprecates it, and its warning
    would land on the screen at every Tab.)"""
    if not words:
        return ""
    lo, hi = min(words), max(words)             # the two that differ first, in sort order
    n = 0
    while n < len(lo) and lo[n] == hi[n]:
        n += 1
    return lo[:n]


def line(prompt: str, value: str = "", choices: Choices = (), stdin: TextIO | None = None,
         stdout: Writes | None = None, *, width: int | None = None, indent: int = 0,
         idle: Callable[[int], None] | None = None) -> tuple[str, LineEnd]:
    """PROMPT and VALUE, the line edited in place: (the line, how it ended).

    A character inserts at the cursor; Backspace, Delete; ← → Home End
    (Ctrl-B F A E) move; Ctrl-U and Ctrl-K delete to the start and the end;
    Tab completes from CHOICES as a shell does -- as far as the matching
    ones agree (one match: it) -- and a second Tab where nothing more is
    common lists them, LINE_LIST at most. CHOICES are the whole lines, or a
    function making them from the text before the cursor. Enter ends it as
    'enter'; Esc alone as 'esc', the line as it stands; Ctrl-D or the input's
    end as 'eof', VALUE given back. Ctrl-C raises KeyboardInterrupt.

    A line wider than WIDTH (the terminal's, unless given) goes on in rows
    INDENT columns in. IDLE(fd), while a key is awaited, gets the input's
    file descriptor and returns once input is there: a caller's own drawing
    meanwhile. What was typed ahead is the line's first keys: the terminal
    is set with TCSANOW, never TCSAFLUSH, and put back on every return or
    exception. It reads STDIN and draws on STDOUT -- sys.stdin and
    sys.stdout as they are at the call, unless given. Input that is no
    terminal: its next line is the answer, an empty one VALUE; a line that
    starts with ESC is 'esc', the input's end 'eof', VALUE given back."""
    if not prompt.isprintable():
        raise ValueError("prompt must be printable")
    if indent < 0:
        raise ValueError("indent must not be negative")
    if width is not None and width <= indent:
        raise ValueError("width must be more than indent")
    source = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    if source.isatty():
        return _Line(prompt, value, choices, source, out, width, indent, idle).run()
    out.write(prompt + value)
    out.flush()
    got = source.readline()
    out.write("\n")
    out.flush()
    answer = got.rstrip("\n").rstrip("\r")
    if not got:
        return value, "eof"
    if answer.startswith("\x1b"):
        return value, "esc"
    return answer or value, "enter"


class _Line(_Keys):
    """line() on a terminal: the text, the cursor in it, and the cursor's
    row in what was drawn -- the rows redrawn in place from the first."""

    def __init__(self, prompt: str, value: str, choices: Choices, stdin: TextIO, out: Writes,
                 width: int | None, indent: int, idle: Callable[[int], None] | None) -> None:
        super().__init__(stdin)
        self.prompt, self.value, self.choices, self.out, self.indent, self.idle = \
            prompt, value, choices, out, indent, idle
        self.fd = stdin.fileno()
        if width is None:
            try:
                width = os.get_terminal_size(self.fd).columns or 80     # 0: a size nobody set
            except OSError:
                width = 80
            width = max(width, indent + 1)
        self.width = width
        self.text, self.pos = list(value), len(value)
        self.at = 0                 # the row drawn the cursor is on, from the first

    def run(self) -> tuple[str, LineEnd]:
        saved, _ = key_mode(self.fd)
        how: LineEnd = "enter"
        try:
            self.draw()
            tabbed = False          # the key before was Tab: a second one lists the choices
            while True:
                if self.idle is not None and not TYPED_AHEAD and not self.pending:
                    self.idle(self.fd)
                try:
                    got = self._key(self._byte(None) or b"")
                except EOFError:    # Ctrl-D, the input's end
                    self.text, how = list(self.value), "eof"
                    break
                if got is None:
                    continue
                key, said = got
                if key == KEY_RETURN:
                    break
                if key == KEY_ESC:
                    how = "esc"
                    break
                twice, tabbed = tabbed and key == "\t", key == "\t"
                self._edit(key, said, twice)
                self.draw()
            self.pos = len(self.text)
            self.draw(final=True)
        except KeyboardInterrupt:
            self.draw(final=True)   # the line as it stands: what follows starts on a line of its own
            raise
        finally:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, saved)
        return "".join(self.text), how

    def _edit(self, key: str, said: str, twice: bool) -> None:
        """KEY, which came as SAID, done to the text; TWICE: a Tab after a Tab."""
        text, pos = self.text, self.pos
        if key == "\t":
            self._tab(twice)
        elif key in ("\x7f", "\x08"):
            if pos:
                del text[pos - 1]
                self.pos -= 1
        elif key == KEY_DELETE:
            del text[pos:pos + 1]
        elif key in ("←", "\x02"):
            self.pos = max(pos - 1, 0)
        elif key in ("→", "\x06"):
            self.pos = min(pos + 1, len(text))
        elif key in (KEY_HOME, "\x01"):
            self.pos = 0
        elif key in (KEY_END, "\x05"):
            self.pos = len(text)
        elif key == "\x15":
            del text[:pos]
            self.pos = 0
        elif key == "\x0b":
            del text[pos:]
        elif key == said and len(key) == 1 and key.isprintable():     # typed, not a key's sign (⇞ for PgUp)
            text.insert(pos, key)
            self.pos += 1

    def _tab(self, twice: bool) -> None:
        before = "".join(self.text[:self.pos])
        offered = self.choices(before) if callable(self.choices) else self.choices
        found = [c for c in offered if c.startswith(before)]
        common = common_start(found) if found else before
        if len(common) > len(before):
            self.text[:self.pos] = list(common)
            self.pos = len(common)
        elif len(found) > 1 and twice:      # Tab-Tab, nothing more in common: the list, then the line again
            self.draw(final=True)
            more = len(found) - LINE_LIST
            self.out.write("".join(f"  {c}\n" for c in found[:LINE_LIST]) + (f"  ... {more} more\n" if more > 0 else ""))
        else:
            self.out.write("\a")

    def draw(self, final: bool = False) -> None:
        """The rows redrawn from the first, the cursor put where it edits;
        FINAL: the line without the cursor's cell, then a newline."""
        shown = self.prompt + "".join(self.text) + ("" if final else " ")     # " ": the cell the cursor has at the end
        spans = _spans(shown, self.width, self.indent)
        s = (f"\x1b[{self.at}A" if self.at else "") + "\r\x1b[J" \
            + ("\n" + " " * self.indent).join(shown[a:b] for a, b in spans)
        if final:
            s, self.at = s + "\n", 0
        else:
            c = len(self.prompt) + self.pos
            self.at = next(r for r, (a, b) in enumerate(spans) if a <= c < b)
            col = (self.indent if self.at else 0) + cells(shown[spans[self.at][0]:c])
            up = len(spans) - 1 - self.at
            s += (f"\x1b[{up}A" if up else "") + "\r" + (f"\x1b[{col}C" if col else "")
        self.out.write(s)
        self.out.flush()


SECRET_WRITE: Final = "\x17"            # Ctrl+W: secret()'s write key -- w itself may be in a secret, or all of it
SECRET_KEYS: Final = f"[Ctrl+W] write [{KEY_ESC}] back"


@overload
def secret(prompt: str, stdin: TextIO | None = None, stdout: Writes | None = None, *, write: None = None) -> str: ...


@overload
def secret(prompt: str, stdin: TextIO | None = None, stdout: TextIO | None = None, *,
           write: Write | None) -> str | Edited | None: ...


def secret(prompt: str, stdin: TextIO | None = None, stdout: Writes | None = None, *,
           write: Write | None = None) -> str | Edited | None:
    """PROMPT, a hidden line read without echo: the line typed, never shown.

    On a terminal each printable character is added to the line without
    echoing anything; Backspace deletes the last character, Ctrl-U clears
    the line, Enter ends it, Ctrl-C raises KeyboardInterrupt and Ctrl-D or
    the end of the input raises EOFError. Control strings (terminal replies)
    and non-printable keys are ignored; the typed text is never written to
    MY_TERM_RECORD. The terminal mode is restored on every return or
    exception. Input that is no terminal reads one line from STDIN, raising
    EOFError at the end of the input.

    WRITE offers two more ways out, named at the end of PROMPT: Ctrl+W opens
    edit() with it and gives the words, an Edited; Esc goes back and gives
    None. What was typed of the secret before either is dropped. A note
    thrown away or empty asks for the secret again; whether to ask again
    after words is the caller's. Input that is no terminal has no such keys:
    its line is the secret, whatever it holds."""
    if not prompt.isprintable():
        raise ValueError("prompt must be printable")
    source = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    if source.isatty():
        return _Secret(prompt, source, out, write).run()
    out.write(prompt + "\n")
    out.flush()
    got = source.readline()
    if not got:
        raise EOFError("input closed")
    return got.rstrip("\n").rstrip("\r")


class _Secret(_Keys):
    """secret() on a terminal: reads a line with echo off and never records it."""

    def __init__(self, prompt: str, stdin: TextIO, out: Writes, write: Write | None) -> None:
        super().__init__(stdin)
        self.prompt = prompt if write is None else f"{prompt.rstrip(': ')} {SECRET_KEYS}: ".lstrip()
        self.out, self.write = out, write
        self.fd = stdin.fileno()

    def _byte(self, wait: float | None, wake: int | None = None) -> bytes | None:
        """Read one byte without passing it to recorded() so secrets never hit MY_TERM_RECORD."""
        if TYPED_AHEAD:
            byte = bytes(TYPED_AHEAD[:1])
            del TYPED_AHEAD[:1]
            return byte
        fd = self._in().fileno()
        ready = select.select([fd] if wake is None else [fd, wake], [], [], wait)[0]
        if not ready:
            return None
        if fd not in ready:
            return WOKE
        return os.read(fd, 1)

    def _words(self, w: Write) -> Edited | None:
        """The words written in the editor W opens, None when there are none."""
        got = edit(w.what, w.keep_dir, w.text, w.images, info=w.info, editor=w.editor, stdin=self._in(),
                   stdout=cast(TextIO, self.out))       # secret() takes WRITE only with a TextIO
        return got if got is not None and (got.text or got.images) else None

    def run(self) -> str | Edited | None:
        saved, raw = key_mode(self.fd)
        chars: list[str] = []
        try:
            self.out.write(self.prompt)
            self.out.flush()
            while True:
                got = self._key(self._byte(None) or b"")
                if got is None:
                    continue
                key, said = got
                if key == KEY_RETURN:
                    return "".join(chars)
                if self.write is not None and key == KEY_ESC:
                    return None
                if self.write is not None and key == SECRET_WRITE:
                    chars.clear()
                    termios.tcsetattr(self.fd, termios.TCSADRAIN, saved)    # the editor gets the caller's mode
                    try:
                        words = self._words(self.write)
                    finally:
                        termios.tcsetattr(self.fd, termios.TCSANOW, raw)
                    if words is not None:
                        return words
                    self.out.write("\n" + self.prompt)
                    self.out.flush()
                elif key in ("\x7f", "\x08"):
                    if chars:
                        chars.pop()
                elif key == "\x15":
                    chars.clear()
                elif key == said and len(key) == 1 and key.isprintable():
                    chars.append(key)
        finally:
            self.out.write("\n")
            self.out.flush()
            with contextlib.suppress(termios.error):
                termios.tcsetattr(self.fd, termios.TCSADRAIN, saved)


# -------------------------------------------------------------------------
# an image pasted
# -------------------------------------------------------------------------

@dataclass(frozen=True)
class Pasted:
    """An image a person pasted: HOW it came and the file it is."""
    how: Literal["file", "base64", "elsewhere", "cut"]
    path: str               # the image file on this host; for NO_FILE what was pasted, which is no file here
    said: str               # one line: how it came, or (NO_FILE) what to do instead


NO_FILE: Final = ("elsewhere", "cut")   # a paste that is an image, but no file of it is here: said, never kept


def one_word(text: str) -> str | None:
    """TEXT as one shell word -- a dragged or pasted path, quoted or with
    a space escaped, a trailing space dropped -- else None."""
    try:
        words = shlex.split(text)
    except ValueError:
        return None
    return words[0] if len(words) == 1 else None


def image_suffix(data: bytes) -> str:
    """DATA's image type as a file suffix, by its first bytes: PNG, JPEG,
    GIF or WebP; "" when it is none of them."""
    for magic, suffix in IMAGE_MAGIC:
        if data.startswith(magic):
            return suffix
    return ".webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else ""


def keep_image(data: bytes, suffix: str, keep_dir: str) -> str:
    """DATA written into KEEP_DIR as pasted-<n><suffix>, n the first number
    no pasted image there has, whatever its type: written whole into a temp
    file first, then linked to its name, so no file is ever half written
    and none is overwritten. Its path."""
    os.makedirs(keep_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".pasted.", dir=keep_dir)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        n = 1
        while True:
            taken = {os.path.splitext(f)[0] for f in os.listdir(keep_dir)}
            if f"{PASTED_PREFIX}{n}" in taken:
                n += 1
                continue
            path = os.path.join(keep_dir, f"{PASTED_PREFIX}{n}{suffix}")
            try:
                os.link(tmp, path)
                return path
            except FileExistsError:
                n += 1
    finally:
        os.unlink(tmp)


def image_from(text: str, keep_dir: str) -> Pasted | None:
    """TEXT a person typed or pasted, as an image, else None (it is text).

    - a path naming a readable image file here: that file (ShellFish
      uploads a pasted image and types its path; a file dragged in);
    - an absolute image path that is not here: 'elsewhere' -- iTerm2's
      'Save to Temp File and Paste Path' over ssh types a path on the Mac;
    - base64 that decodes to a PNG, JPEG, GIF or WebP (iTerm2's 'Paste
      Base64-Encoded Contents', line breaks and all): written into KEEP_DIR
      (keep_image);
    - base64 that does not decode whole but starts as such an image: 'cut'
      -- the paste broke off; nothing is kept.
    Words that happen to be valid base64 ('done') decode to no image: text."""
    word = one_word(text)
    if word is not None:
        path = os.path.expanduser(word)
        if path.lower().endswith(IMAGE_SUFFIXES):
            if os.path.isfile(path) and os.access(path, os.R_OK):
                return Pasted("file", path, "")
            if os.path.isabs(path) and not os.path.lexists(path):
                host = socket.gethostname().split(".")[0]
                return Pasted("elsewhere", path, f"a path on another machine, not on {host} -- {BASE64_HINT}")
    if not BASE64_TEXT.fullmatch(text):
        return None
    b64 = re.sub(r"\s", "", text)
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        try:
            start = base64.b64decode(b64[:len(b64) // 4 * 4], validate=True)
        except (binascii.Error, ValueError):
            return None
        if not image_suffix(start):
            return None
        return Pasted("cut", f"{b64[:12]}...", "an image's base64 cut off, the rest missing -- paste it again")
    suffix = image_suffix(data)
    if not suffix:
        return None
    return Pasted("base64", keep_image(data, suffix, keep_dir), "pasted as base64")


# -------------------------------------------------------------------------
# an image shown
# -------------------------------------------------------------------------

def kitty(png: bytes, cols: int, rows: int, stay: bool = False) -> list[str]:
    """PNG as kitty graphics escapes, drawn at the cursor COLS cells wide
    and ROWS tall: the cursor then after the image, on its last row (STAY:
    where it was). One escape per KITTY_CHUNK of base64, every one but the
    last saying more follows; q=2 on every one: the terminal answers
    nothing (iTerm2 answered a picture whose later chunks lacked it)."""
    data = base64.b64encode(png).decode("ascii")
    chunks = [data[i:i + KITTY_CHUNK] for i in range(0, len(data), KITTY_CHUNK)] or [""]
    keys = f"a=T,f=100,c={cols},r={rows}," + ("C=1," if stay else "")
    return [f"\x1b_G{keys if k == 0 else ''}q=2,m={int(k < len(chunks) - 1)};{c}\x1b\\"
            for k, c in enumerate(chunks)]


KITTY_CLEAR: Final = "\x1b_Ga=d,d=A,q=2\x1b\\"  # every picture on the screen deleted, its data freed; no answer


def clear_images(term: Terminal, fd_out: int = 1) -> bool:
    """Every picture show() drew taken off the screen -- kitty's delete
    of all those visible, inside tmux through passthrough: True. A
    terminal that draws none: False, nothing written. A caller that drew
    calls it before it leaves (a finally, Ctrl-C among the ways out), so
    no picture is left over the shell's lines."""
    if not term.draws():
        return False
    os.write(fd_out, (passthrough(KITTY_CLEAR) if term.tmux else KITTY_CLEAR).encode("ascii"))
    return True


def passthrough(seq: str) -> str:
    """SEQ wrapped for tmux to hand it to the terminal unread: its every
    ESC doubled, as tmux's DCS passthrough requires."""
    return "\x1bPtmux;" + seq.replace("\x1b", "\x1b\x1b") + "\x1b\\"


def cursor(fd_in: int, fd_out: int) -> tuple[int, int] | None:
    """The cursor's row and column (from 1), as the terminal -- or the tmux
    pane -- answers DSR; None when it does not."""
    m = DSR_ANSWER.search(ask(DSR, DSR_ANSWER, fd_in, fd_out))
    return (int(m.group(1)), int(m.group(2))) if m else None


def show(term: Terminal, png: bytes, cols: int, rows: int, up: int, col: int, fd_in: int = 0, fd_out: int = 1,
         run: Run = run_cmd) -> bool:
    """PNG drawn COLS cells by ROWS over what is already on the screen, its
    top-left cell UP rows above the cursor's row, in column COL (from 1);
    the cursor stays where it is: True. The caller printed the text first,
    ROWS lines kept free where the image goes, so a terminal that cannot
    draw shows the text as it is. False when it cannot be drawn
    (term.draws(), or inside tmux the pane's place not found): nothing
    written -- the caller names the image's file.

    Inside tmux the image goes through passthrough, and the terminal would
    draw it wherever its own cursor is (the window's top-left), so it is
    placed: the pane's cursor (DSR, which tmux answers after everything
    written before it) plus the pane's place in the window (tmux
    display-message) gives the terminal's row and column. tmux does not
    know the image: it is gone when tmux redraws those cells."""
    if not term.draws():
        return False
    if not term.tmux:
        draw = ["\x1b7", f"\x1b[{up}A" if up else "", f"\x1b[{col}G", *kitty(png, cols, rows, stay=True), "\x1b8"]
        os.write(fd_out, "".join(draw).encode("ascii"))
        return True
    at = cursor(fd_in, fd_out)
    try:
        top, left, status, where = run(["tmux", "display-message", "-p", TMUX_WHERE]).rstrip("\n").split("\t")
        lines = 1 if status == "on" else int(status) if status.isdigit() else 0
        row, column = int(top) + (lines if where == "top" else 0), int(left)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if at is None:
        return False
    draw = ["\x1b7", f"\x1b[{row + at[0] - up};{column + col}H", *kitty(png, cols, rows, stay=True), "\x1b8"]
    os.write(fd_out, "".join(passthrough(s) for s in draw).encode("ascii"))
    return True


def widen(term: Terminal, cols: int, fd_out: int = 1, run: Run = run_cmd, wait: float = WIDEN_WAIT) -> bool:
    """The window made at least COLS columns wide when it is narrower, and
    left so: True when FD_OUT now has COLS columns or more. The terminal is
    asked by xterm's window operation CSI 8 ; ; <columns> t, its rows kept;
    inside tmux through passthrough, the window widened by what the pane
    lacks. Then the size is watched for up to WAIT seconds. A terminal that
    does not obey, tmux without passthrough, or no terminal: False -- the
    caller says what it needed."""
    try:
        now = os.get_terminal_size(fd_out).columns
    except OSError:
        return False
    if now >= cols:
        return True
    if not term.at_terminal or (term.tmux and not term.passthrough):
        return False
    window = cols
    if term.tmux:
        try:
            client, pane = (int(n) for n in run(["tmux", "display-message", "-p", TMUX_WIDTHS]).split("\t"))
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        window = client + cols - pane
    seq = f"\x1b[8;;{window}t"
    os.write(fd_out, (passthrough(seq) if term.tmux else seq).encode("ascii"))
    end = time.monotonic() + wait
    while time.monotonic() < end:
        time.sleep(0.02)
        if os.get_terminal_size(fd_out).columns >= cols:
            return True
    return False


def png_size(png: bytes) -> tuple[int, int] | None:
    """A PNG's width and height in pixels, from its header; None: no PNG."""
    if png[:8] != b"\x89PNG\r\n\x1a\n" or png[12:16] != b"IHDR" or len(png) < 24:
        return None
    w, h = struct.unpack(">II", png[16:24])
    return int(w), int(h)


# -------------------------------------------------------------------------
# slow work: a busy line
# -------------------------------------------------------------------------

BUSY_CELLS: Final = 8                   # the scanner's width
BUSY_TICK: Final = 0.08                 # seconds between two of its frames
BUSY_SECONDS_FROM: Final = 1.0          # the seconds since the start shown from then on
SCANNER_TAIL: Final = "▓▒░"             # behind the head, nearest first


def scanner(tick: int, dim: bool = True) -> str:
    """The scanner at frame TICK: a head █ running back and forth across
    BUSY_CELLS, its tail SCANNER_TAIL behind it -- dim, when DIM."""
    span = BUSY_CELLS - 1
    pos = tick % (2 * span)
    forward = pos < span
    head = pos if forward else 2 * span - pos
    row = [" "] * BUSY_CELLS
    for i, ch in enumerate(SCANNER_TAIL, 1):
        at = head - i if forward else head + i
        if 0 <= at < BUSY_CELLS:
            row[at] = f"\x1b[2m{ch}\x1b[22m" if dim else ch
    row[head] = "█"
    return "".join(row)


def cut(text: str, room: int) -> str:
    """TEXT in at most ROOM cells: cut, with … at its end, when longer -- the
    longest start of it that leaves the … its cell."""
    keep, total = 0, 0
    for k, total in enumerate(_prefix_cells(text), 1):
        if total <= room - 1:
            keep = k
    if total <= room:
        return text
    return text[:keep] + "…" if room > 0 else ""


class Busy:
    """A line saying what slow work runs, around it: `with Busy(text) as b:`.

    On a terminal TEXT shows with a scanner moving beside it, and after
    BUSY_SECONDS_FROM the seconds since the start, redrawn in place every
    BUSY_TICK by a thread of its own. When the block ends, the line becomes
    done()'s result and the time it took (`#45 sent [rc 0], 61s`), else
    `<text> -- done, 61s`. If the block raises -- Ctrl-C among it -- the
    line is cleared and the exception goes on, so the tool's own ERROR or
    interrupt line stands alone. Not a terminal: nothing while it runs, the
    result line at the end. It writes STDOUT, sys.stdout unless given."""

    def __init__(self, text: str, stdout: TextIO | None = None) -> None:
        self.text = text
        self.out = sys.stdout if stdout is None else stdout
        self.live = self.out.isatty()
        self.result: str | None = None
        self.start = time.monotonic()
        self.tick = 0
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> Busy:
        self.start = time.monotonic()
        if self.live:
            self._draw()
            self.thread.start()
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, trace: object) -> None:
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join()
        took = f"{int(time.monotonic() - self.start)}s"
        line = "" if kind is not None else (f"{self.result}, {took}" if self.result is not None
                                            else f"{self.text} -- done, {took}")
        with self.lock:
            self.out.write(("\r\x1b[K" if self.live else "") + (line + "\n" if line else ""))
            self.out.flush()

    def done(self, result: str) -> None:
        """The line that replaces the busy one when the block ends: RESULT and the time it took."""
        self.result = result

    def say(self, line: str) -> None:
        """LINE printed above the busy one, which goes on below it: output while the work runs."""
        with self.lock:
            self.out.write(("\r\x1b[K" if self.live else "") + line + "\n")
            if self.live:
                self.out.write(self._frame())
            self.out.flush()

    def _run(self) -> None:
        while not self.stop.wait(BUSY_TICK):
            self.tick += 1
            self._draw()

    def _frame(self) -> str:
        try:
            width = os.get_terminal_size(self.out.fileno()).columns or 80
        except (OSError, ValueError):
            width = 80
        took = time.monotonic() - self.start
        seconds = f"  {int(took)}s" if took >= BUSY_SECONDS_FROM else ""
        room = width - 1 - (BUSY_CELLS + 4) - len(seconds)
        return f"\r{cut(self.text, room)}  [{scanner(self.tick)}]{seconds}\x1b[K"

    def _draw(self) -> None:
        with self.lock:
            if not self.stop.is_set():
                self.out.write(self._frame())
                self.out.flush()


# -------------------------------------------------------------------------
# a full-screen view: Frame
# -------------------------------------------------------------------------

FRAME_ON: Final = "\x1b[?1049h"         # the terminal's alternate screen, as less and vim use it
FRAME_OFF: Final = "\x1b[?1049l\x1b[J"  # ...left: the screen as it was before, erased below the cursor --
                                        # a terminal that keeps the frame's rows shows no tails of them
FRAME_CLEAR: Final = "\x1b[H\x1b[2J"    # the cursor home, the screen cleared
_FRAMES: Final[dict[int, int]] = {}     # active Frame() depth per terminal stream, so an inner Frame keeps the screen


def _stream_key(out: TextIO) -> int:
    """An identifier for OUT across Frame()s on the same terminal."""
    try:
        return out.fileno()
    except (OSError, ValueError):
        return id(out)


class Frame:
    """A full-screen view in the terminal's alternate screen, around it:
    `with Frame() as f:` -- f.clear() before each view drawn, f.leave()
    before output that must stay on the screen after (a result, an error).
    When the block ends -- raised, Ctrl-C among it -- the frame is left, so
    the screen is as it was before plus what was said after leave(). A Frame
    nested inside another on the same stream shares its alternate screen and
    does not leave it on exit. Not a terminal: no escape codes, the output
    as it comes. It writes STDOUT, sys.stdout unless given."""

    def __init__(self, stdout: TextIO | None = None) -> None:
        self.out = sys.stdout if stdout is None else stdout
        self.live = self.out.isatty()
        self.framed = False

    def __enter__(self) -> Frame:
        if not self.framed:
            if self.live:
                key = _stream_key(self.out)
                depth = _FRAMES.get(key, 0)
                _FRAMES[key] = depth + 1
                if depth == 0:
                    self._write(FRAME_ON)
            self.framed = True
        return self

    def __exit__(self, kind: type[BaseException] | None, value: BaseException | None, trace: object) -> None:
        self.leave()

    def clear(self) -> None:
        """The screen cleared, the cursor top left: the next view drawn on an empty frame."""
        if self.framed:
            self._write(FRAME_CLEAR)

    def leave(self) -> None:
        """The frame left, once: what is written next stays on the normal screen."""
        if self.framed:
            self.framed = False
            if self.live:
                key = _stream_key(self.out)
                depth = max(0, _FRAMES.get(key, 1) - 1)
                if depth == 0:
                    _FRAMES.pop(key, None)
                    self._write(FRAME_OFF)
                else:
                    _FRAMES[key] = depth

    def _write(self, code: str) -> None:
        if self.live:
            self.out.write(code)
            self.out.flush()


# -------------------------------------------------------------------------
# free text: the editor
# -------------------------------------------------------------------------

EDIT_SAVE: Final = "\x13"               # Ctrl+S: a key here, flow control (IXON) being off
PASTE_ON: Final = "\x1b[?2004h"         # bracketed paste: a paste comes between PASTE_START and PASTE_END
PASTE_OFF: Final = "\x1b[?2004l"


def osc7(folder: str) -> str:
    """OSC 7: tells the terminal the shell is in FOLDER on this host. ShellFish
    uploads a pasted image into the folder it believes the shell is in -- with
    nothing telling it, '/', which a user cannot write."""
    return f"\x1b]7;file://{socket.gethostname()}{urllib.parse.quote(os.path.abspath(folder))}\x1b\\"
PASTE_START: Final = "\x1b[200~"
PASTE_END: Final = "\x1b[201~"
EDIT_MIN_ROWS: Final = 5                 # rows kept for writing even when info= is hundreds of lines long
EDIT_INFO_SCROLL: Final[Mapping[str, str]] = {
    "\x1b[1;2A": "info_up", "\x1b[1;2B": "info_down",       # Shift+↑/↓
    "\x1b[1;3A": "info_up", "\x1b[1;3B": "info_down",       # Alt+↑/↓
    "\x1b[1;5A": "info_up", "\x1b[1;5B": "info_down",       # Ctrl+↑/↓
    "\x1b[5;2~": "info_pgup", "\x1b[6;2~": "info_pgdn",     # Shift+PgUp/PgDn
    "\x1b[5;3~": "info_pgup", "\x1b[6;3~": "info_pgdn",     # Alt+PgUp/PgDn
    "\x1b[5;5~": "info_pgup", "\x1b[6;5~": "info_pgdn",     # Ctrl+PgUp/PgDn
}
EDIT_SEQUENCES: Final[Mapping[str, str]] = {**{k.decode("ascii"): v for k, v in SEQUENCES.items()}, **EDIT_INFO_SCROLL}
IMAGE_MARK: Final = re.compile(r"\[image ([0-9]+)\]")
IMAGE_MARK_BEFORE: Final = re.compile(r"\[image [0-9]+\]$")
EDIT_TAB: Final = "    "                 # Tab types four spaces: a tab's width is the terminal's to choose
EDIT_HINT: Final = "Ctrl+S saves · Cmd+V adds an image · Esc: vi keys · Ctrl+C cancels"
EDIT_VI_HINT: Final = "vi: h j k l 0 $ x dd · i a A I o O write · ZZ :wq :x save · ZQ :q! throw away"
EDIT_MARKER: Final = "# ---- write below this line: the lines above it are left out ----"
_VIM_START: Final = ("+{line}", "+startinsert")
EDITOR_START: Final[Mapping[str, tuple[str, ...]]] = {   # an editor's options to start ready to type at {line}
    "vi": _VIM_START, "vim": _VIM_START, "nvim": _VIM_START, "nano": ("+{line}",), "emacs": ("+{line}",)}
Outcome = Literal["save", "discard"]
EDIT_COMMANDS: Final[Mapping[str, Outcome]] = {"wq": "save", "x": "save", "q!": "discard"}   # vi's, after ':'


@dataclass(frozen=True)
class Edited:
    """What edit() gives back: TEXT, each image in it as `[image N]`, and
    IMAGES, the files, the Nth for `[image N]`."""
    text: str
    images: tuple[str, ...]


@dataclass(frozen=True)
class Write:
    """What a Prompt's w and secret()'s Ctrl+W open: edit() with WHAT, KEEP_DIR, INFO, EDITOR,
    TEXT and IMAGES, as edit() takes them -- TEXT and IMAGES the words given
    before, there to change (Prompt's WRITTEN, for a w pressed again)."""
    what: str
    keep_dir: str
    info: str = ""
    editor: str = ""
    text: str = ""
    images: tuple[str, ...] = ()


def edit(what: str, keep_dir: str, text: str = "", images: Sequence[str] = (), info: str = "", editor: str = "",
         stdin: TextIO | None = None, stdout: TextIO | None = None, *,
         highlight: Sequence[Highlight] = (), start_line: int | None = None) -> Edited | None:
    """Free text written at the terminal -- an answer, a note -- with images
    pasted into it: the text and its images, or None when it was thrown away.

    TEXT (and its IMAGES, the Nth for `[image N]` in it) is there to edit.
    START_LINE counts from 1 in TEXT and is clamped to its first or last
    line. My own editor, unless EDITOR is given, puts the cursor at the
    start of that line, or at the end of TEXT when omitted. It takes the
    whole window in the alternate screen (Frame, restoring the screen
    before it when it ends): INFO (when given) on top, drawn by render() at the window's width
    (bold headings without `#`, indented sections, hanging bullets, plain
    code, thin-line tables) and scrolled on its own (Ctrl+U/D half-page,
    Ctrl+B/F or Shift/Alt/Ctrl+PgUp/PgDn page, Shift/Alt/Ctrl+↑/↓ line) when
    longer than its part, never part of the text; WHAT and the keys in a band
    below it, the text to write below that (at least EDIT_MIN_ROWS lines kept
    for writing even on a long INFO), and the window's last row kept free for
    vi's `:` command line and messages (so nothing moves when it fills) -- a
    line wider than the window wraps, a text taller than it scrolls.
    HIGHLIGHT, a sequence of (pattern, style) pairs (regex string or compiled
    Pattern, and a style name in SGR/TAGS or SGR numbers): colours every
    non-empty match on screen as the text is edited, across wrapped rows too,
    earlier rules winning overlaps; never part of the text returned.
    Arrows, Home, End, PgUp, PgDn, Backspace and Delete, across lines too;
    Esc gives a few vi keys (EDIT_VI_HINT). Ctrl+S saves (vi: ZZ, :wq, :x),
    vi's ZQ or :q! throws the text away (None), Ctrl+C raises KeyboardInterrupt as Prompt
    does. A paste (bracketed) is taken whole when it ends, nothing drawn
    while it comes in: wholly an image -- its path first, else its base64
    (image_from, into KEEP_DIR) -- it is `[image N]` at the cursor, said on
    the last row; a path on another machine is said there, with what to
    do instead; anything else is text, its line breaks kept. A line that is
    wholly an image's path when Enter ends it becomes `[image N]` too, and
    Backspace right after a `[image N]` takes it out whole. While it runs
    the terminal is told (OSC 7) the shell is in KEEP_DIR, made if missing,
    so a terminal that uploads a pasted image (ShellFish) puts it there;
    at the end, the working folder again.

    EDITOR (a command, 'vim'): a temp file opened in it -- WHAT, INFO (the
    whole item) and the images as '# ' lines on top, EDIT_MARKER under
    them, TEXT below, ready to type on START_LINE or the first line below
    the marker when omitted (vim and nvim in insert mode, nano and emacs:
    EDITOR_START, by the command's name). After editing, the lines below
    the marker are the text (marker gone: the whole file), a line wholly an image's path
    `[image N]`. The editor ending non-zero (vim's :cq) throws it away.
    Input that is no terminal: all of it is the text, a line wholly an
    image's path `[image N]`.

    In the result images are numbered as their marks first appear, an
    image whose mark was deleted is left out, and the text's empty lines
    at its start and end are dropped. STDIN and STDOUT: sys.stdin and
    sys.stdout unless given; the terminal's mode and paste mode are put
    back however this ends."""
    rules = _compile_highlights(highlight)
    src = sys.stdin if stdin is None else stdin
    if start_line is not None:
        start_line = max(1, min(start_line, text.count("\n") + 1))
    if editor:
        return _edit_external(editor, what, keep_dir, text, images, info, start_line)
    if not src.isatty():
        kept = list(images)
        return _finished(_image_lines(src.read().replace("\r\n", "\n"), kept, keep_dir), kept)
    return _Editor(what, keep_dir, text, images, info, src, sys.stdout if stdout is None else stdout,
                   highlights=rules, start_line=start_line).run()


def _finished(text: str, images: Sequence[str]) -> Edited:
    """TEXT and IMAGES as edit() gives them back: the images renumbered as
    their marks first appear, those without a mark left out, empty lines at
    the text's start and end dropped. A mark naming no image stays text."""
    order: list[int] = []
    for m in IMAGE_MARK.finditer(text):
        n = int(m.group(1))
        if 1 <= n <= len(images) and n not in order:
            order.append(n)

    def mark(m: re.Match[str]) -> str:
        n = int(m.group(1))
        return f"[image {order.index(n) + 1}]" if n in order else m.group(0)
    return Edited(IMAGE_MARK.sub(mark, text).strip("\n"), tuple(images[n - 1] for n in order))


def _image_lines(text: str, images: list[str], keep_dir: str) -> str:
    """TEXT with each line that is wholly an image here (image_from) made
    `[image N]`, its file added to IMAGES."""
    lines: list[str] = []
    for line in text.split("\n"):
        got = image_from(line, keep_dir) if line.strip() and not IMAGE_MARK.search(line) else None
        if got is not None and got.how not in NO_FILE:
            images.append(got.path)
            line = f"[image {len(images)}]"
        lines.append(line)
    return "\n".join(lines)


def _edit_external(editor: str, what: str, keep_dir: str, text: str, images: Sequence[str],
                   info: str, start_line: int | None) -> Edited | None:
    """edit() in EDITOR: see there."""
    head = [what, *(info.split("\n") if info else ()), *(f"[image {n}]: {p}" for n, p in enumerate(images, 1))]
    header = "\n".join([*(f"# {x}".rstrip() for x in head), EDIT_MARKER]) + "\n"
    fd, path = tempfile.mkstemp(prefix=f"{NAME}-edit.", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(header + text + "\n")
        try:
            argv = shlex.split(editor)
            start = EDITOR_START.get(os.path.basename(argv[0]), ()) if argv else ()
            line = header.count("\n") + (start_line or 1)
            rc = subprocess.run([*argv, *(a.format(line=line) for a in start), path], check=False).returncode
        except (OSError, ValueError) as e:
            raise Err("006", f"EDITOR {editor!r}: {getattr(e, 'strerror', None) or e}") from e
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().split("\n")
    finally:
        os.unlink(path)
    if rc != 0:
        return None
    if EDIT_MARKER in lines:
        lines = lines[lines.index(EDIT_MARKER) + 1:]
    kept = list(images)
    return _finished(_image_lines("\n".join(lines), kept, keep_dir), kept)


def _escape_done(seq: str) -> bool:
    """SEQ, the keys since an ESC, is a whole escape sequence: ESC and one
    key, ESC O and one (an arrow in application mode), or ESC [ up to its
    final byte (a paste's marks among them)."""
    if len(seq) == 2:
        return seq[1] not in "[O"
    return seq[1] == "O" or "\x40" <= seq[-1] <= "\x7e"


def _spans(line: str, width: int, indent: int = 0) -> list[tuple[int, int]]:
    """LINE's rows in a window WIDTH cells wide, every row after the first
    INDENT cells in: each row's first character and the one after its last."""
    spans: list[tuple[int, int]] = []
    start, used, room = 0, 0, width
    for i, ch in enumerate(line):
        w = cells(line[i - 1:i + 1]) - cells(line[i - 1]) if i > start else cells(ch)
        if used + w > room and i > start:
            spans.append((start, i))
            start, used, room = i, cells(ch), width - indent
            continue
        used += w
    spans.append((start, len(line)))
    return spans


def _image_said(got: Pasted) -> str:
    """The image GOT, as the last row says it: its name, a PNG's pixels, its size, how it came."""
    with open(got.path, "rb") as fh:
        size = png_size(fh.read(24))
    kb = max(1, round(os.path.getsize(got.path) / 1024))
    return ", ".join(x for x in (os.path.basename(got.path), f"{size[0]}x{size[1]} PNG" if size else "",
                                 f"{kb} KB", got.said) if x)


class _Editor:
    """edit()'s own editor on a terminal, full screen in Frame(): INFO on
    top rendered as Markdown at the window's width and scrolled on its own,
    then a divider, a band of WHAT and the keys, the text below it, and the
    last row kept free for vi's command line and messages."""

    def __init__(self, what: str, keep_dir: str, text: str, images: Sequence[str], info: str, stdin: TextIO,
                 stdout: TextIO, highlights: Sequence[_CompiledHighlight] = (), *,
                 start_line: int | None = None) -> None:
        self.what, self.keep_dir, self.info, self.out = what, keep_dir, info, stdout
        self.fd = stdin.fileno()
        self.lines = text.split("\n")
        self.row, self.col = (len(self.lines) - 1, len(self.lines[-1])) if start_line is None else (start_line - 1, 0)
        self.images = list(images)
        self.highlights = tuple(highlights)
        self.vi = False
        self.said = ""              # the last row's message: the image added last, a path from elsewhere
        self.first = ""             # vi: the first key of two (d, Z)
        self.command: str | None = None     # vi: the command typed after ':', None outside one
        self.seq = ""               # an escape sequence coming in
        self.paste: str | None = None   # a paste coming in, None outside one
        self.top = 0                # the first of the text's rows shown
        self.info_top = 0           # the first of info's rendered rows shown
        self.info_room = 0          # the rows given to info on the last draw
        self._info_cache: tuple[int, tuple[str, ...]] = (-1, ())

    def run(self) -> Edited | None:
        saved = termios.tcgetattr(self.fd)
        mode = termios.tcgetattr(self.fd)
        mode[0] &= ~(termios.ICRNL | termios.IXON)
        mode[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)   # Ctrl-C, Ctrl-S: keys
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
        termios.tcsetattr(self.fd, termios.TCSANOW, mode)
        decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        os.makedirs(self.keep_dir, exist_ok=True)
        resized = [False]
        old_winch = None
        if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGWINCH"):
            def on_winch(_sig: int, _frame: object) -> None:
                resized[0] = True
            old_winch = signal.signal(signal.SIGWINCH, on_winch)
        frame = Frame(self.out)
        frame.__enter__()
        frame.clear()
        self._write(PASTE_ON + osc7(self.keep_dir))
        outcome: Outcome | None = None
        try:
            self._draw()
            while outcome is None:
                if resized[0]:
                    resized[0] = False
                    self._draw()
                chunk = self._read(resized)
                if chunk is None:
                    continue
                if not chunk:
                    raise EOFError("terminal input closed")
                for ch in decode(chunk):
                    outcome = self._feed(ch)
                    if outcome is not None:
                        break
                if outcome is None and self.seq == "\x1b" and self.paste is None and not self._ready(ESC_WAIT):
                    self.seq = ""
                    outcome = self._key(KEY_ESC)
                if outcome is None and self.paste is None and string_opens(self.seq) and not self._ready(ANSWER_WAIT):
                    self.seq = ""               # a control string that stopped coming: dropped as far as it came
                if outcome is None and self.paste is None and not self.seq:
                    self._draw()
            return _finished("\n".join(self.lines), self.images) if outcome == "save" else None
        finally:
            frame.leave()
            self._write(osc7(os.getcwd()) + PASTE_OFF)
            if old_winch is not None:
                signal.signal(signal.SIGWINCH, old_winch)
            termios.tcsetattr(self.fd, termios.TCSADRAIN, saved)

    def _write(self, s: str) -> None:
        self.out.write(s)
        self.out.flush()

    def _read(self, resized: list[bool]) -> bytes | None:
        """The next input: what a question to the terminal left typed ahead first.
        None when the window resized while waiting."""
        if TYPED_AHEAD:
            got = bytes(TYPED_AHEAD)
            TYPED_AHEAD.clear()
            return recorded(got)
        while True:
            if resized[0]:
                return None
            try:
                ready = select.select([self.fd], [], [], 0.1)[0]
            except InterruptedError:
                continue
            if ready:
                return recorded(os.read(self.fd, 65536))

    def _ready(self, wait: float) -> bool:
        return bool(TYPED_AHEAD) or bool(select.select([self.fd], [], [], wait)[0])

    def _size(self) -> tuple[int, int]:
        """The window's columns and rows; 80 by 24 when it has none."""
        try:
            size = os.get_terminal_size(self.out.fileno())
        except (OSError, ValueError):
            return 80, 24
        return (size.columns if size.columns >= 10 else 80), (size.lines if size.lines >= 4 else 24)

    def _info_lines(self, width: int) -> tuple[str, ...]:
        """INFO rendered at the window's WIDTH (render), each row at most WIDTH
        cells so no unsplit token wraps a physical row and shifts the cursor."""
        if not self.info.strip():
            return ()
        if self._info_cache[0] != width:
            self._info_cache = (width, _screen_lines(self.info.strip("\n"), width, markdown=True, style=True))
        return self._info_cache[1]

    def _scroll_info(self, delta: int) -> None:
        """Move the upper INFO pane by DELTA rows; clamped on the next draw."""
        self.info_top = max(0, self.info_top + delta)

    def _draw(self) -> None:
        """The whole window redrawn in place: INFO (when given) on top with its
        divider, then the band (WHAT and the keys), then as many of the text's
        rows as the rest holds around the cursor, and on the last row vi's
        command line or the last message (kept free so nothing moves when it
        fills); the cursor put where it edits, or on the command line."""
        columns, rows = self._size()
        width = columns - 1                     # never the last column: no terminal wraps a row on its own
        band = [paint(cut(self.what, width), "bold"), paint(cut(EDIT_VI_HINT if self.vi else EDIT_HINT, width), "dim")]
        bottom = (cut(":" + self.command, width) if self.command is not None else
                  cut(self.said, width) if self.said else "")
        info_lines = self._info_lines(width)
        top_rows: list[str] = []
        if info_lines and rows - len(band) - 2 >= 2:
            avail = rows - len(band) - 2        # 1 for the divider, 1 for the bottom row
            reserve = min(max(EDIT_MIN_ROWS, avail // 3), avail - 1)
            info_room = min(len(info_lines), avail - reserve)
            text_room = avail - info_room
            self.info_room = info_room
            self.info_top = min(max(self.info_top, 0), max(0, len(info_lines) - info_room))
            if len(info_lines) > info_room:
                label = (f" {self.info_top + 1}-{self.info_top + info_room}/{len(info_lines)}"
                         " · Ctrl+U/D or Shift+↑/↓ scrolls ")
                fill = max(0, width - cells(label) - 3)
                divider = paint(cut("───" + label + "─" * fill, width), "dim")
            else:
                divider = paint("─" * width, "dim")
            top_rows = [*info_lines[self.info_top:self.info_top + info_room], divider]
        else:
            self.info_room = 0
            text_room = max(1, rows - len(band) - 1)
        shown: list[tuple[int, int, int]] = []  # the text's rows: its line, first character, the one after its last
        cur, col = 0, 0
        for i, line in enumerate(self.lines):
            for start, stop in _spans(line, width):
                if i == self.row and start <= self.col and (self.col < stop or stop == len(line)):
                    cur, col = len(shown), cells(line[start:self.col])
                shown.append((i, start, stop))
        self.top = min(max(self.top, cur - text_room + 1), cur, max(0, len(shown) - text_room))
        visible = shown[self.top:self.top + text_room]
        if self.highlights:
            styled = {i: _line_styles(self.lines[i], self.highlights) for i, _, _ in visible}
            text_rows = [_paint_slice(self.lines[i], styled[i], a, b) for i, a, b in visible]
        else:
            text_rows = [self.lines[i][a:b] for i, a, b in visible]
        text_rows.extend("" for _ in range(text_room - len(text_rows)))
        out = [*top_rows, *band, *text_rows, bottom]
        if self.command is not None:
            target_row, target_col = rows, cells(bottom) + 1
        else:
            target_row = len(top_rows) + len(band) + (cur - self.top) + 1
            target_col = col + 1
        body = "\r\n".join(ln + "\x1b[K" for ln in out)
        self._write(f"\x1b[H{body}\x1b[J\x1b[{target_row};{target_col}H")

    def _feed(self, ch: str) -> Outcome | None:
        """CH, the next character of input: an escape sequence's, a paste's, or a key.
        A control string outside a paste is a terminal's answer: dropped, Ctrl-C inside it still a key."""
        if self.seq:
            string = self.paste is None and string_opens(self.seq + ch)
            if string and ch == "\x03":
                self.seq = ""
                return self._key(ch)
            self.seq += ch
            if not (string_done(self.seq) if string else _escape_done(self.seq)):
                return None
            seq, self.seq = self.seq, ""
            if string:
                return None
            if seq == PASTE_START:
                self.paste = ""
            elif seq == PASTE_END and self.paste is not None:
                pasted, self.paste = self.paste, None
                self._pasted(pasted)
            elif self.paste is not None:
                self.paste += seq
            elif len(seq) == 2:                 # Esc and a key typed at once
                return self._key(KEY_ESC) or self._key(seq[1])
            else:
                return self._key(EDIT_SEQUENCES.get(seq, ""))
            return None
        if ch == "\x1b":
            self.seq = ch
        elif self.paste is not None:
            self.paste += ch
        else:
            return self._key(ch)
        return None

    def _key(self, key: str) -> Outcome | None:
        """KEY: what it does in the mode the editor is in; an unknown escape sequence ('') nothing."""
        if not key:
            return None
        if key == "\x03":
            raise KeyboardInterrupt
        if key == EDIT_SAVE:
            return "save"
        if self.command is not None:
            return self._command_key(key)
        if key in ("info_up", "info_down", "info_pgup", "info_pgdn", "\x15", "\x04", "\x02", "\x06"):
            half, page = max(1, self.info_room // 2), max(1, self.info_room - 1)
            self._scroll_info({"info_up": -1, "info_down": 1, "\x15": -half, "\x04": half,
                               "info_pgup": -page, "info_pgdn": page, "\x02": -page, "\x06": page}[key])
        elif key in ("←", "→", "↑", "↓", KEY_HOME, KEY_END, KEY_PGUP, KEY_PGDN, KEY_DELETE):
            self._move(key)
        elif self.vi:
            return self._vi_key(key)
        elif key == KEY_ESC:
            self.vi = True
        elif key in ("\r", "\n"):
            self._enter()
        elif key in ("\x7f", "\x08"):
            self._backspace()
        elif key == "\t":
            self._insert(EDIT_TAB)
        elif key and key >= " ":
            self._insert(key)
        return None

    def _move(self, key: str) -> None:
        line = self.lines[self.row]
        last = len(self.lines) - 1
        page = max(1, self._size()[1] - 4)
        if key == "←" and self.col > 0:
            self.col -= 1
        elif key == "←" and self.row > 0:
            self.row -= 1
            self.col = len(self.lines[self.row])
        elif key == "→" and self.col < len(line):
            self.col += 1
        elif key == "→" and self.row < last:
            self.row, self.col = self.row + 1, 0
        elif key in ("↑", "↓", KEY_PGUP, KEY_PGDN):
            step = {"↑": -1, "↓": 1, KEY_PGUP: -page, KEY_PGDN: page}[key]
            self.row = min(max(self.row + step, 0), last)
            self.col = min(self.col, len(self.lines[self.row]))
        elif key == KEY_HOME:
            self.col = 0
        elif key == KEY_END:
            self.col = len(line)
        elif key == KEY_DELETE and self.col < len(line):
            self.lines[self.row] = line[:self.col] + line[self.col + 1:]
        elif key == KEY_DELETE and self.row < last:
            self.lines[self.row:self.row + 2] = [line + self.lines[self.row + 1]]

    def _vi_key(self, key: str) -> Outcome | None:
        two, self.first = self.first + key, ""
        line = self.lines[self.row]
        if two in ("d", "Z"):
            self.first = two
        elif two == ":":
            self.command = ""
        elif two == "ZZ":
            return "save"
        elif two == "ZQ":
            return "discard"
        elif two == "dd":
            del self.lines[self.row]
            self.lines = self.lines or [""]
            self.row, self.col = min(self.row, len(self.lines) - 1), 0
        elif two in ("h", "\x7f", "\x08"):
            self.col = max(0, self.col - 1)
        elif two == "l":
            self.col = min(len(line), self.col + 1)
        elif two in ("j", "k"):
            self._move("↓" if two == "j" else "↑")
        elif two in ("0", "$"):
            self.col = 0 if two == "0" else len(line)
        elif two == "x":
            if self.col < len(line):
                self._move(KEY_DELETE)
        elif two in ("i", "a", "A", "I"):
            self.vi = False
            self.col = {"i": self.col, "a": min(len(line), self.col + 1), "A": len(line), "I": 0}[two]
        elif two in ("o", "O"):
            self.vi = False
            self.row += two == "o"
            self.lines.insert(self.row, "")
            self.col = 0
        elif two != KEY_ESC:
            self._write("\a")
        return None

    def _command_key(self, key: str) -> Outcome | None:
        """KEY on vi's command line, shown on the last row: Return runs what was
        typed after ':' (EDIT_COMMANDS; anything else is said there), Esc or
        Backspace past the ':' leaves it -- both back to the vi keys."""
        command = self.command or ""
        if key in ("\r", "\n"):
            self.command = None
            outcome = EDIT_COMMANDS.get(command.strip())
            if outcome is None:
                self.said = f"not an editor command: :{command} -- :wq or :x saves, :q! throws it away"
                self._write("\a")
            return outcome
        if key == KEY_ESC or (key in ("\x7f", "\x08") and not command):
            self.command = None
        elif key in ("\x7f", "\x08"):
            self.command = command[:-1]
        elif len(key) == 1 and key >= " ":
            self.command = command + key
        return None

    def _insert(self, text: str) -> None:
        """TEXT typed at the cursor, its line breaks new lines; the cursor after it."""
        line = self.lines[self.row]
        head, tail = line[:self.col], line[self.col:]
        parts = (head + text + tail).split("\n")
        self.lines[self.row:self.row + 1] = parts
        self.row += len(parts) - 1
        self.col = len(parts[-1]) - len(tail)

    def _enter(self) -> None:
        """The line broken at the cursor -- one that is wholly an image's path made `[image N]` first."""
        line = self.lines[self.row]
        if self.col == len(line):
            got = image_from(line, self.keep_dir) if line.strip() and not IMAGE_MARK.search(line) else None
            if got is not None and got.how in NO_FILE:
                self.said = f"{got.path}: {got.said}"
            elif got is not None:
                self.images.append(got.path)
                self.lines[self.row] = f"[image {len(self.images)}]"
                self.said = f"[image {len(self.images)}]: {_image_said(got)}"
                self.col = len(self.lines[self.row])
        self._insert("\n")

    def _backspace(self) -> None:
        """The character before the cursor out -- a `[image N]` right before it out whole --, at a line's start the
        line joined to the one above."""
        line = self.lines[self.row]
        if self.col > 0:
            m = IMAGE_MARK_BEFORE.search(line[:self.col])
            start = m.start() if m else self.col - 1
            if m:
                self.said = f"{m.group(0)} taken out"
            self.lines[self.row] = line[:start] + line[self.col:]
            self.col = start
        elif self.row > 0:
            self.row -= 1
            self.col = len(self.lines[self.row])
            self.lines[self.row:self.row + 2] = [self.lines[self.row] + line]

    def _pasted(self, text: str) -> None:
        """A paste, whole: an image at the cursor as `[image N]`, said on the last row; else text."""
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        got = image_from(text.strip(), self.keep_dir) if text.strip() else None
        if got is None:
            self._insert(text)
            return
        if got.how in NO_FILE:
            self.said = f"{got.path}: {got.said}"
            return
        self.images.append(got.path)
        before = self.lines[self.row][:self.col]
        self._insert((" " if before and not before[-1].isspace() else "") + f"[image {len(self.images)}]")
        self.said = f"[image {len(self.images)}]: {_image_said(got)}"


# -------------------------------------------------------------------------
# a terminal session recorded, replayed by the tests
# -------------------------------------------------------------------------

RECORD_ENV: Final = "MY_TERM_RECORD"     # a file: every input Prompt and edit() read is appended to it
RECORD_STARTED: Final[list[float]] = []  # when the first input of this run was recorded
RECORD_LINE: Final = re.compile(r"([0-9]+\.[0-9]{3}) (b'.*'|b\".*\")")
FIXTURE_PNG: Final = b"{PNG}"            # in a fixture: an image file's path, the replay's own
FIXTURE_ELSEWHERE: Final = b"/var/folders/00/T/pasted-image-0.png"   # a path from another machine, made neutral
FIXTURE_HEAD: Final = re.compile(r"# (expect|images): (.*)")
BASE64_LINE: Final = 76                  # the length iTerm2 breaks a pasted image's base64 at


def recorded(data: bytes) -> bytes:
    """DATA, input just read from the terminal -- appended, when
    $MY_TERM_RECORD names a file, as one line: the seconds since this run's
    first input and the bytes as a Python literal."""
    path = os.environ.get(RECORD_ENV, "")
    if path and data:
        now = time.monotonic()
        if not RECORD_STARTED:
            RECORD_STARTED.append(now)
        with open(path, "a", encoding="ascii") as fh:
            fh.write(f"{now - RECORD_STARTED[0]:.3f} {data!r}\n")
    return data


def recording(text: str) -> list[tuple[float, bytes]]:
    """The input of a recording or fixture TEXT, each part with its time; its '#' lines left out."""
    parts: list[tuple[float, bytes]] = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line or line.startswith("#"):
            continue
        m = RECORD_LINE.fullmatch(line)
        data = ast.literal_eval(m.group(2)) if m else None
        if m is None or not isinstance(data, bytes):
            raise Err("007", f"line {n}: no '<seconds> <bytes>' line: {line[:60]!r}")
        parts.append((float(m.group(1)), data))
    return parts


@dataclass(frozen=True)
class Fixture:
    """A session recorded for the tests: what edit() gave back then -- the
    text, and how many images -- and the input, each part with its time."""
    expect: str
    images: int
    parts: tuple[tuple[float, bytes], ...]


def fixture_text(said: str, got: Edited, parts: Sequence[tuple[float, bytes]], keep_dir: str) -> str:
    """A fixture of PARTS, the input of an edit() that gave back GOT, SAID
    naming where it was recorded. No pasted image is in it: a paste that is
    wholly an image's path here becomes FIXTURE_PNG, one from another
    machine FIXTURE_ELSEWHERE, base64 the base64 of a fake PNG of the same
    size, broken as it was -- spread over the parts that carried the
    original, so the parts and their times stay as recorded."""
    data = b"".join(p for _, p in parts)
    swaps: list[tuple[int, int, bytes]] = []        # a paste's content: where it is, and what stands for it
    for m in re.finditer(re.escape(PASTE_START.encode()) + b"(.*?)" + re.escape(PASTE_END.encode()), data, re.DOTALL):
        text = m.group(1).decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        got_one = image_from(text.strip(), keep_dir) if text.strip() else None
        if got_one is None:
            continue
        if got_one.how == "base64":
            with open(got_one.path, "rb") as fh:
                size = png_size(fh.read(24)) or (1, 1)
            os.unlink(got_one.path)
            b64 = base64.b64encode(fake_png(*size)).decode("ascii")
            cut_at = BASE64_LINE if b"\r" in m.group(1) else len(b64)
            new = "\r".join(b64[i:i + cut_at] for i in range(0, len(b64), cut_at)).encode("ascii")
        elif got_one.how == "cut":
            new = base64.b64encode(fake_png())[:21]      # a fake PNG's base64 (40 long), cut off as well
        else:
            new = FIXTURE_PNG if got_one.how == "file" else FIXTURE_ELSEWHERE
        swaps.append((m.start(1), m.end(1), new))
    lines = [f"# my_term replay fixture: {said}", f"# expect: {json.dumps(got.text)}", f"# images: {len(got.images)}"]
    at = 0
    for when, part in parts:
        end, piece, i = at + len(part), b"", at
        at = end
        while i < end:
            swap = next((s for s in swaps if s[0] <= i < s[1]), None)
            if swap is None:
                stop = min([end, *(s[0] for s in swaps if i < s[0] < end)])
                piece, i = piece + data[i:stop], stop
                continue
            a, b, new = swap
            stop = min(end, b)
            piece += new[(i - a) * len(new) // (b - a):(stop - a) * len(new) // (b - a)]
            i = stop
        lines.append(f"{when:.3f} {piece!r}")
    return "\n".join(lines) + "\n"


def read_fixture(text: str) -> Fixture:
    """A fixture's TEXT (fixture_text) as a Fixture."""
    head = {m.group(1): m.group(2) for m in map(FIXTURE_HEAD.fullmatch, text.splitlines()) if m}
    try:
        expect, images = json.loads(head["expect"]), int(head["images"])
    except (KeyError, ValueError) as e:
        raise Err("008", f"a fixture needs '# expect: <json text>' and '# images: <n>' lines ({e})") from e
    if not isinstance(expect, str):
        raise Err("008", "a fixture's '# expect:' is a JSON string")
    return Fixture(expect, images, tuple(recording(text)))


# -------------------------------------------------------------------------
# rich text: render(), paint(), plain()
# -------------------------------------------------------------------------

Paint = Literal["red", "yellow", "green", "dim", "bold", "italic"]
PAINTS: Final[tuple[Paint, ...]] = ("red", "yellow", "green", "dim", "bold", "italic")
# each style's SGR codes, on and off: red attention now, yellow attention that can wait, green ok
SGR: Final[Mapping[str, tuple[int, int]]] = {
    "bold": (1, 22), "dim": (2, 22), "italic": (3, 23), "underline": (4, 24), "reverse": (7, 27),
    "red": (31, 39), "green": (32, 39), "yellow": (33, 39), "grey": (90, 39)}
Tag = Literal["light-purple", "dark-purple"]
TAGS: Final[tuple[Tag, ...]] = ("light-purple", "dark-purple")
# each tag's text and background, in the 256 colours' fixed part (16-255): 0-15 are the terminal's own theme
TAG_COLOURS: Final[Mapping[Tag, tuple[int, int]]] = {"light-purple": (16, 183), "dark-purple": (231, 91)}
# the two scales a tool marks a level on (Terminal.mark) -- by its meaning, never by a colour: PRIORITY how much a
# thing matters, TRAFFIC_LIGHT how a thing stands
Priority = Literal["low", "normal", "high", "urgent"]
Light = Literal["ok", "check", "attention"]
Level = Union[Priority, Light]
PRIORITY: Final[tuple[Priority, ...]] = ("low", "normal", "high", "urgent")
TRAFFIC_LIGHT: Final[tuple[Light, ...]] = ("ok", "check", "attention")
Hue = Literal["grey", "red", "yellow", "green", "other"]
# each level's colour (an SGR style, named for its hue), and the highlight that stands in for it where the
# terminal's own text colour has that hue -- one that always differs from it; normal is that text colour itself
LEVEL_STYLES: Final[Mapping[Level, tuple[str, str]]] = {
    "low": ("grey", "dim"), "normal": ("", ""), "high": ("yellow", "reverse"), "urgent": ("red", "reverse"),
    "ok": ("green", "reverse"), "check": ("yellow", "reverse"), "attention": ("red", "reverse")}
SGR_CODE: Final = re.compile(r"\x1b\[([0-9;]*)m")
SGR_PART: Final = re.compile(r"[34]8;5;\d+|[34]8;2;\d+;\d+;\d+|\d+")   # one attribute: a 256 or RGB colour whole
SGR_SPLIT: Final = re.compile(r"(\x1b\[[0-9;]*m)")     # split: the text between SGR codes, each code kept
TOKEN: Final = re.compile(ESCAPE.pattern + r"|.", re.S)        # an escape code whole, else one character
CODE_SPAN: Final = re.compile(r"(`[^`]*`)")
BOLD: Final = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
ITALIC: Final = re.compile(r"(?<![*\w])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![*\w])")
FENCE: Final = re.compile(r"^(\s*)```")
TABLE_RULE: Final = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")
HEADING: Final = re.compile(r"^ {0,3}(#{1,6})\s+(.*)$")
SECTION_INDENT: Final = "  "                                   # body under a heading is indented under its title
QUOTE: Final = re.compile(r"^\s*>\s?(.*)$")
ITEM: Final = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
BAR: Final = "▏"                                               # a fenced block's rows stand behind it


def _styled(text: str, how: str) -> str:
    on, off = SGR[how]
    return f"\x1b[{on}m{text}\x1b[{off}m"


def paint(text: str, how: Paint) -> str:
    """TEXT in one of the house's colours -- red (attention now), yellow
    (attention that can wait), green (ok) -- or dim (secondary: a source, a
    date, a raw value), bold or italic. render() measures it without its
    codes, so a tool may paint inside the text it renders."""
    return _styled(text, how)


def tag(text: str, how: Tag) -> str:
    """TEXT on a filled background, in the text colour that reads on it
    whatever the terminal's own colours are: light-purple (black on it) or
    dark-purple (white on it). Nothing is added around TEXT, and cells(),
    plain() and wrapping take it as they take painted text. TEXT is plain:
    a colour inside would end the tag's own."""
    fg, bg = TAG_COLOURS[how]
    return f"\x1b[38;5;{fg};48;5;{bg}m{text}\x1b[39;49m"


def plain(text: str) -> str:
    """TEXT without its escape codes."""
    return ESCAPE.sub("", text)


WHERE_WIDTH: Final = 75                 # default max width for where(): fits a narrow terminal and a chat block


def where(who: str, host: str, runnable: bool, why: str = "", *, key: str = "r",
          width: int = WHERE_WIDTH, term: Terminal | None = None) -> str:
    """One line naming WHO @ HOST and whether it can be run from here, in
    at most WIDTH cells (default 75). RUNNABLE true: `[r] runs it from here`
    (KEY empty: `runs from here`; WHY, if given, appended after `: `).
    RUNNABLE false: `not from here`, with `: WHY` when WHY is given. Empty
    WHO or HOST is shown as `?`; newlines and extra spaces are collapsed to
    one line. With TERM on a terminal, WHO @ HOST is bold and the status is
    marked `ok` / `check` through Terminal.mark() (never in the terminal's
    own text colour); without TERM or in a pipe, plain text."""
    width = max(width, 1)
    user = " ".join(plain(who).split()) or "?"
    machine = " ".join(plain(host).split()) or "?"
    reason = " ".join(plain(why).split())
    clean_key = plain(key)
    shown_key = KEY_NAMES.get(clean_key, " ".join(clean_key.split()))
    if runnable:
        head = f"[{shown_key}] runs it from here" if shown_key else "runs from here"
    else:
        head = "not from here"
    status = f"{head}: {reason}" if reason else head
    place = f"{user} @ {machine}"
    sep = " -- "
    level: Light = "ok" if runnable else "check"
    if cells(place) + cells(sep) + cells(status) <= width:
        if term is not None and term.at_terminal:
            return f"{paint(place, 'bold')}{sep}{term.mark(status, level)}"
        return f"{place}{sep}{status}"
    room = width - cells(place) - cells(sep)
    if room >= 1:
        shown_status = cut(status, room)
        if term is not None and term.at_terminal:
            return f"{paint(place, 'bold')}{sep}{term.mark(shown_status, level)}"
        return f"{place}{sep}{shown_status}"
    whole = cut(f"{place}{sep}{status}", width)
    return paint(whole, "bold") if term is not None and term.at_terminal else whole


@dataclass(frozen=True)
class Block:
    """A fenced block in render()'s lines: its first row, its column, the
    cells and rows it takes there, and its text as written."""
    row: int
    col: int
    cols: int
    rows: int
    text: str


@dataclass(frozen=True)
class Rendered:
    """render()'s lines, and where each fenced block sits in them."""
    lines: tuple[str, ...]
    blocks: tuple[Block, ...]


def _inline(text: str, style: bool) -> str:
    """TEXT's **bold** and *italic* drawn when STYLE, else as written; `code` always as written."""
    if not style:
        return text
    parts = CODE_SPAN.split(text)
    for k in range(0, len(parts), 2):
        bold = BOLD.sub(lambda m: _styled(m.group(1), "bold"), parts[k])
        parts[k] = ITALIC.sub(lambda m: _styled(m.group(1), "italic"), bold)
    return "".join(parts)


def _carry(rows: Sequence[str]) -> list[str]:
    """ROWS each standing alone: the styling still open where a row starts
    opened again there, and closed at its end -- so what a caller puts
    before a row (an indent, a bar) is never styled."""
    state: dict[str, str] = {}
    out: list[str] = []
    for row in rows:
        opened = "".join(f"\x1b[{c}m" for c in state.values())
        for m in SGR_CODE.finditer(row):
            for code in SGR_PART.findall(";".join(x or "0" for x in m.group(1).split(";"))):
                p = int(code.split(";")[0])
                if p == 0:
                    state.clear()
                elif p in (1, 2):
                    state["weight"] = code
                elif p == 22:
                    state.pop("weight", None)
                elif p in (3, 23, 4, 24, 7, 27):
                    if p < 20:
                        state[str(p)] = code
                    else:
                        state.pop(str(p - 20), None)
                elif 30 <= p <= 38 or 90 <= p <= 97:
                    state["colour"] = code
                elif p == 39:
                    state.pop("colour", None)
                elif 40 <= p <= 48 or 100 <= p <= 107:
                    state["background"] = code
                elif p == 49:
                    state.pop("background", None)
        out.append(opened + row + ("\x1b[0m" if state else ""))
    return out


def _chop(word: str, room: int) -> list[str]:
    """WORD in pieces of at most ROOM cells (at least one character each), its escape codes kept whole."""
    pieces: list[str] = []
    piece, used = "", 0
    for m in TOKEN.finditer(word):
        w = cells(m.group(0))
        if used and used + w > room:
            pieces.append(piece)
            piece, used = "", 0
        piece, used = piece + m.group(0), used + w
    return [*pieces, piece] if piece or not pieces else pieces


def _wrap(text: str, width: int, first: str = "", rest: str | None = None, split: bool = False) -> list[str]:
    """TEXT's words in rows of at most WIDTH cells, FIRST before the first
    row and REST (FIRST's width in spaces, when not given) before each
    other. A word wider than its room stands alone -- or, SPLIT (a table's
    cell), is cut into pieces that fit. At least one row."""
    after = " " * cells(first) if rest is None else rest
    rows: list[str] = []
    row: str | None = None
    for word in text.split():
        room = width - cells(after if rows or row is not None else first)
        for piece in _chop(word, max(width - cells(after), 1)) if split and cells(word) > room else [word]:
            room = width - cells(after if rows else first)
            if row is not None and cells(row) + 1 + cells(piece) <= room:
                row += " " + piece
            else:
                if row is not None:
                    rows.append(row)
                row = piece
    rows.append(row or "")
    return [(first if k == 0 else after) + r for k, r in enumerate(_carry(rows))]


def _table(rows: Sequence[Sequence[str]], width: int, style: bool) -> list[str]:
    """ROWS, the first the header, drawn with thin lines (no outer box) in at
    most WIDTH cells: the widest column narrowed, and its cells wrapped, until
    it fits."""
    n = max(len(r) for r in rows)
    shown = [[_inline(c, style) for c in [*r, *[""] * (n - len(r))]] for r in rows]
    if style:
        shown[0] = [_styled(c.replace("\x1b[22m", "\x1b[1m"), "bold") if c else c for c in shown[0]]
    cols = [max(max(cells(r[k]) for r in shown), 1) for k in range(n)]
    while sum(cols) + 3 * n - 1 > width and max(cols) > 1:
        cols[cols.index(max(cols))] -= 1
    out: list[str] = []
    for k, r in enumerate(shown):
        wrapped = [_wrap(c, cols[j], split=True) for j, c in enumerate(r)]
        for line in range(max(len(w) for w in wrapped)):
            parts = [w[line] if line < len(w) else "" for w in wrapped]
            out.append((" " + " │ ".join(p + " " * (cols[j] - cells(p)) for j, p in enumerate(parts))).rstrip())
        if k == 0 and len(shown) > 1:
            out.append("┼".join("─" * (w + 2) for w in cols))
    return out


def _cells_of(line: str) -> list[str]:
    """A Markdown table row's cells: `| a | b |` -> ['a', 'b']."""
    s = line.strip()
    s = s[1:] if s.startswith("|") else s
    s = s[:-1] if s.endswith("|") else s
    return [c.strip() for c in s.split("|")]


def render(text: str, width: int, style: bool = True) -> Rendered:
    """TEXT in the house's Markdown as terminal lines of at most WIDTH
    cells (the caller passes min(its columns, 100), or the window's width);
    STYLE false (stdout.isatty() is the caller's test) gives the same lines
    without escape codes, emphasis as written. Each source line stays a line
    of its own: wrapped at words, a word wider than the room alone, never
    split; an indented line keeps its indent on every row. `# h` is bold and
    underlined, `## h` (and deeper) bold, without their `#`s when styled
    (kept in a pipe), and everything belonging to a heading is indented under
    it; `- item` and `1. item` hang their later lines under the first line's
    text; `code` stays plain as written (no grey box, no added spaces);
    `> text` is drawn in the one-sided box (`| ` on every row); a Markdown
    table is drawn with thin lines (no outer box, header bold, the widest
    column wrapped inside its cells when too wide); a fenced block is kept as
    written behind a dim ▏, never wrapped, a row too wide cut with …, and
    listed in .blocks."""
    width = max(width, 1)
    lines: list[str] = []
    blocks: list[Block] = []
    src = text.expandtabs(4).split("\n")
    section = ""
    k = 0
    while k < len(src):
        line = src[k]
        fence = FENCE.match(line)
        if fence:
            indent = fence.group(1)
            lead = section + indent
            j = k + 1
            body: list[str] = []
            while j < len(src) and not src[j].strip().startswith("```"):
                body.append(src[j][len(indent):] if src[j].startswith(indent) else src[j].lstrip())
                j += 1
            room = max(width - cells(lead) - 2, 1)
            bar = _styled(BAR, "dim") if style else BAR
            blocks.append(Block(len(lines), cells(lead) + 2, min(max((cells(b) for b in body), default=0), room),
                                len(body), "\n".join(body)))
            lines.extend(f"{lead}{bar} {cut(b, room)}".rstrip() for b in body)
            k = j + 1
            continue
        if line.lstrip().startswith("|") and k + 1 < len(src) and TABLE_RULE.match(src[k + 1]):
            indent = line[:len(line) - len(line.lstrip())]
            lead = section + indent
            rows = [_cells_of(line)]
            k += 2
            while k < len(src) and src[k].lstrip().startswith("|"):
                rows.append(_cells_of(src[k]))
                k += 1
            lines.extend((lead + r).rstrip() for r in _table(rows, max(width - cells(lead), 1), style))
            continue
        k += 1
        heading, quote, item = HEADING.match(line), QUOTE.match(line), ITEM.match(line)
        if not line.strip():
            lines.append("")
        elif heading:
            section = SECTION_INDENT
            if style:
                inner = _inline(heading.group(2), style).replace("\x1b[22m", "\x1b[1m")
                words = _styled(inner, "bold")
                lines.extend(_wrap(_styled(words, "underline") if len(heading.group(1)) == 1 else words, width))
            else:
                lines.extend(_wrap(f"{heading.group(1)} {heading.group(2)}", width))
        elif quote:
            lines.extend(_wrap(_inline(quote.group(1), style), width, f"{section}| ", f"{section}| "))
        elif item:
            lines.extend(_wrap(_inline(item.group(3), style), width, f"{section}{item.group(1)}{item.group(2)} "))
        else:
            indent = line[:len(line) - len(line.lstrip())]
            lines.extend(_wrap(_inline(line.strip(), style), width, section + indent))
    return Rendered(tuple(lines), tuple(blocks))


Highlight = tuple[Union[str, re.Pattern[str]], str]     # (regex or compiled pattern, style name or SGR numbers)
_CompiledHighlight = tuple[re.Pattern[str], str, str]   # (pattern, open escape, close escape)


def _style_codes(style: str) -> tuple[str, str]:
    """Open and close SGR escapes for STYLE: a name in SGR, a Tag, or SGR
    numbers ('36', '1;32'). Raises ValueError for anything else."""
    if style in SGR:
        on, off = SGR[style]
        return f"\x1b[{on}m", f"\x1b[{off}m"
    if style in TAG_COLOURS:
        fg, bg = TAG_COLOURS[style]
        return f"\x1b[38;5;{fg};48;5;{bg}m", "\x1b[39;49m"
    if style and re.fullmatch(r"[0-9]+(?:;[0-9]+)*", style) is not None:
        return f"\x1b[{style}m", "\x1b[0m"
    raise ValueError(f"unknown highlight style: {style!r}")


def _compile_highlights(rules: Sequence[Highlight]) -> tuple[_CompiledHighlight, ...]:
    """Validate and compile caller (pattern, style) highlight rules."""
    compiled: list[_CompiledHighlight] = []
    for pattern, style in rules:
        if isinstance(pattern, str):
            try:
                regex = re.compile(pattern)
            except re.error as e:
                raise ValueError(f"invalid highlight pattern {pattern!r}: {e}") from e
        else:
            regex = pattern
        on, off = _style_codes(style)
        compiled.append((regex, on, off))
    return tuple(compiled)


def _line_styles(text: str, rules: Sequence[_CompiledHighlight]) -> list[tuple[str, str] | None]:
    """Per-character (open, close) style for TEXT from RULES: earlier rules
    win overlaps; empty matches are skipped."""
    marks: list[tuple[str, str] | None] = [None] * len(text)
    for regex, on, off in rules:
        for m in regex.finditer(text):
            if m.end() <= m.start():
                continue
            pair = (on, off)
            for k in range(m.start(), m.end()):
                if marks[k] is None:
                    marks[k] = pair
    return marks


def _paint_slice(text: str, marks: Sequence[tuple[str, str] | None], start: int, stop: int) -> str:
    """TEXT[START:STOP] wrapped with the open/close SGR codes in MARKS[START:STOP],
    every styled run opened at its start and closed at its end (and at STOP)."""
    if start >= stop:
        return ""
    out: list[str] = []
    cur: tuple[str, str] | None = None
    for k in range(start, stop):
        want = marks[k]
        if want != cur:
            if cur is not None:
                out.append(cur[1])
            if want is not None:
                out.append(want[0])
            cur = want
        out.append(text[k])
    if cur is not None:
        out.append(cur[1])
    return "".join(out)


def _highlight_text(text: str, rules: Sequence[_CompiledHighlight]) -> str:
    """Apply compiled RULES to each logical line of TEXT."""
    if not rules:
        return text
    lines: list[str] = []
    for ln in text.split("\n"):
        marks = _line_styles(ln, rules)
        lines.append(_paint_slice(ln, marks, 0, len(ln)) if any(marks) else ln)
    return "\n".join(lines)


def _screen_lines(text: str, width: int, markdown: bool = True, style: bool = True,
                  highlights: Sequence[_CompiledHighlight] = ()) -> tuple[str, ...]:
    """TEXT rendered for a screen WIDTH cells wide (render when MARKDOWN,
    else wrap), every row at most WIDTH cells so no unsplit token wraps a
    physical row. When STYLE and HIGHLIGHTS are given, caller patterns are
    applied before wrapping so matches cut by a row end stay styled across rows."""
    shown = _highlight_text(text, highlights) if style and highlights else text
    raw = render(shown, width, style=style).lines if markdown else wrap(shown, width)
    rows: list[str] = []
    for ln in raw:
        if cells(ln) > width:
            rows.extend(_carry(_chop(ln, width)))
        elif style and highlights:
            rows.extend(_carry([ln]))
        else:
            rows.append(ln)
    return tuple(rows)


# -------------------------------------------------------------------------
# full-screen viewer: view()
# -------------------------------------------------------------------------

VIEW_HINT: Final = "↑↓/jk scroll · Space/b page · g/G top/end · / search · n/N next · q quit"
CURSOR_HIDE: Final = "\x1b[?25l"
CURSOR_SHOW: Final = "\x1b[?25h"


def _search_pattern(query: str) -> re.Pattern[str]:
    """Case-insensitive regex for QUERY; an invalid regex falls back to a literal match."""
    try:
        return re.compile(query, re.IGNORECASE)
    except re.error:
        return re.compile(re.escape(query), re.IGNORECASE)


def _highlight(line: str, pattern: re.Pattern[str]) -> str:
    """LINE with every match of PATTERN in its visible text marked in reverse
    video, its existing SGR codes kept intact."""
    raw = plain(line)
    spans = [(m.start(), m.end()) for m in pattern.finditer(raw) if m.end() > m.start()]
    if not spans:
        return line
    out: list[str] = []
    raw_i, mi, in_hl = 0, 0, False
    for m in TOKEN.finditer(line):
        tok = m.group(0)
        if tok.startswith("\x1b"):
            out.append(tok)
            if in_hl and tok in ("\x1b[0m", "\x1b[m", "\x1b[27m"):
                out.append("\x1b[7m")
            continue
        while mi < len(spans) and spans[mi][1] <= raw_i:
            mi += 1
        want = mi < len(spans) and spans[mi][0] <= raw_i < spans[mi][1]
        if want and not in_hl:
            out.append("\x1b[7m")
            in_hl = True
        elif not want and in_hl:
            out.append("\x1b[27m")
            in_hl = False
        out.append(tok)
        raw_i += 1
        if in_hl and raw_i >= spans[mi][1]:
            out.append("\x1b[27m")
            in_hl = False
    if in_hl:
        out.append("\x1b[27m")
    return "".join(out)


def view(text: str, title: str = "", *, markdown: bool = True,
         highlight: Sequence[Highlight] = (),
         stdin: TextIO | None = None, stdout: TextIO | None = None) -> None:
    """TEXT shown full screen in Frame() (the screen before it back on exit),
    drawn with render() when MARKDOWN (the same Markdown drawing the walk and
    edit()'s info= use), else literal with wrap(). HIGHLIGHT, a sequence of
    (pattern, style) pairs (regex string or compiled Pattern, and a style name
    in SGR/TAGS or SGR numbers): colours every non-empty match on a terminal,
    across wrapped rows too, earlier rules winning overlaps. Keys follow less:
    ↑/↓ or j/k/Enter/y scroll a line, Space/f/PgDn and b/PgUp a page,
    d/Ctrl-D and u/Ctrl-U half a page, g/</Home and G/>/End top and bottom,
    / and ? search ignoring case (n/N next and previous match, empty Enter
    repeats, Esc cancels), q or Q quits, Ctrl-C raises KeyboardInterrupt.
    Window resizes re-render at the new width. When STDIN or STDOUT is no
    terminal, the rendered lines are printed to STDOUT (styled when STDOUT is
    a terminal)."""
    rules = _compile_highlights(highlight)
    src = sys.stdin if stdin is None else stdin
    out = sys.stdout if stdout is None else stdout
    if not (src.isatty() and out.isatty()):
        style = out.isatty()
        width = 100
        if style:
            try:
                cols = os.get_terminal_size(out.fileno()).columns
                width = cols - 1 if cols >= 10 else 80
            except (OSError, ValueError):
                width = 80
        lines = _screen_lines(text.strip("\n"), width, markdown=markdown, style=style, highlights=rules)
        if lines:
            out.write("\n".join(lines) + "\n")
            out.flush()
        return
    _Viewer(text, title, markdown, src, out, highlights=rules).run()


class _Viewer:
    """view() on a terminal: full screen in Frame(), scrolling and
    case-insensitive search with less's keys."""

    def __init__(self, text: str, title: str, markdown: bool, stdin: TextIO, stdout: TextIO,
                 highlights: Sequence[_CompiledHighlight] = ()) -> None:
        self.text, self.title, self.markdown, self.out = text.strip("\n"), title, markdown, stdout
        self.highlights = tuple(highlights)
        self.fd = stdin.fileno()
        self.top = 0
        self.seq = ""
        self.searching: str | None = None          # "/" or "?" while typing a pattern, else None
        self.draft = ""
        self.query = ""
        self.pattern: re.Pattern[str] | None = None
        self.search_dir = 1
        self.match_row: int | None = None
        self.match_top = -1
        self.note = ""
        self._cache: tuple[int, tuple[str, ...]] = (-1, ())
        self._match_cache: tuple[int, str, tuple[int, ...]] = (-1, "", ())

    def run(self) -> None:
        saved = termios.tcgetattr(self.fd)
        mode = termios.tcgetattr(self.fd)
        mode[0] &= ~(termios.ICRNL | termios.IXON)
        mode[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
        mode[6][termios.VMIN], mode[6][termios.VTIME] = 1, 0
        termios.tcsetattr(self.fd, termios.TCSANOW, mode)
        decode = codecs.getincrementaldecoder("utf-8")("replace").decode
        resized = [False]
        old_winch = None
        if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGWINCH"):
            def on_winch(_sig: int, _frame: object) -> None:
                resized[0] = True
            old_winch = signal.signal(signal.SIGWINCH, on_winch)
        frame = Frame(self.out)
        frame.__enter__()
        frame.clear()
        done = False
        try:
            self._draw()
            while not done:
                if resized[0]:
                    resized[0] = False
                    self._draw()
                chunk = self._read(resized)
                if chunk is None:
                    continue
                if not chunk:
                    raise EOFError("terminal input closed")
                for ch in decode(chunk):
                    done = self._feed(ch)
                    if done:
                        break
                if not done and self.seq == "\x1b" and not self._ready(ESC_WAIT):
                    self.seq = ""
                    done = self._key(KEY_ESC)
                if not done and string_opens(self.seq) and not self._ready(ANSWER_WAIT):
                    self.seq = ""
                if not done and not self.seq:
                    self._draw()
        finally:
            self._write(CURSOR_SHOW)
            frame.leave()
            if old_winch is not None:
                signal.signal(signal.SIGWINCH, old_winch)
            termios.tcsetattr(self.fd, termios.TCSADRAIN, saved)

    def _write(self, s: str) -> None:
        self.out.write(s)
        self.out.flush()

    def _read(self, resized: list[bool]) -> bytes | None:
        if TYPED_AHEAD:
            got = bytes(TYPED_AHEAD)
            TYPED_AHEAD.clear()
            return recorded(got)
        while True:
            if resized[0]:
                return None
            try:
                ready = select.select([self.fd], [], [], 0.1)[0]
            except InterruptedError:
                continue
            if ready:
                return recorded(os.read(self.fd, 65536))

    def _ready(self, wait: float) -> bool:
        return bool(TYPED_AHEAD) or bool(select.select([self.fd], [], [], wait)[0])

    def _size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self.out.fileno())
        except (OSError, ValueError):
            return 80, 24
        return (size.columns if size.columns >= 10 else 80), (size.lines if size.lines >= 4 else 24)

    def _lines(self, width: int) -> tuple[str, ...]:
        if self._cache[0] != width:
            self._cache = (width, _screen_lines(self.text, width, markdown=self.markdown, style=True,
                                                highlights=self.highlights))
        return self._cache[1]

    def _matches(self, width: int) -> tuple[int, ...]:
        if self.pattern is None:
            return ()
        if self._match_cache[0] != width or self._match_cache[1] != self.query:
            lines = self._lines(width)
            pat = self.pattern
            found = tuple(i for i, ln in enumerate(lines) if pat.search(plain(ln)))
            self._match_cache = (width, self.query, found)
        return self._match_cache[2]

    def _draw(self) -> None:
        columns, rows = self._size()
        width = columns - 1
        page = max(1, rows - 1)
        lines = self._lines(width)
        max_top = max(0, len(lines) - page)
        self.top = min(max(self.top, 0), max_top)
        visible = list(lines[self.top:self.top + page])
        if self.pattern is not None:
            visible = [_highlight(ln, self.pattern) for ln in visible]
        visible.extend("" for _ in range(page - len(visible)))
        if self.searching is not None:
            prompt = self.searching + self.draft
            while cells(prompt) > width:
                prompt = prompt[1:]
            bar = prompt
            tail = f"\x1b[{rows};{cells(bar) + 1}H{CURSOR_SHOW}"
        else:
            if not lines:
                pos = "empty"
            elif len(lines) <= page:
                pos = f"1-{len(lines)}/{len(lines)} (ALL)"
            else:
                end_line = min(self.top + page, len(lines))
                pct = "END" if end_line >= len(lines) else f"{end_line * 100 // len(lines)}%"
                pos = f"{self.top + 1}-{end_line}/{len(lines)} ({pct})"
            left = " · ".join(p for p in (self.title, pos, self.note) if p)
            text = f"{left} · {VIEW_HINT}" if cells(left) + 3 + cells(VIEW_HINT) <= width else left
            bar_text = cut(text, width)
            bar = f"\x1b[7m{bar_text}{' ' * max(0, width - cells(bar_text))}\x1b[27m"
            tail = CURSOR_HIDE
        body = "\r\n".join(ln + "\x1b[K" for ln in (*visible, bar))
        self._write(f"\x1b[H{body}\x1b[J{tail}")

    def _feed(self, ch: str) -> bool:
        if self.seq:
            string = string_opens(self.seq + ch)
            if string and ch == "\x03":
                self.seq = ""
                return self._key(ch)
            self.seq += ch
            if not (string_done(self.seq) if string else _escape_done(self.seq)):
                return False
            seq, self.seq = self.seq, ""
            if string:
                return False
            if len(seq) == 2:
                return self._key(KEY_ESC) or self._key(seq[1])
            return self._key(EDIT_SEQUENCES.get(seq, ""))
        if ch == "\x1b":
            self.seq = ch
            return False
        return self._key(ch)

    def _key(self, key: str) -> bool:
        if not key:
            return False
        if key == "\x03":
            raise KeyboardInterrupt
        if self.searching is not None:
            self._search_key(key)
            return False
        columns, rows = self._size()
        width, page = columns - 1, max(1, rows - 1)
        lines = self._lines(width)
        max_top = max(0, len(lines) - page)
        step_page = max(1, page - 1)
        half = max(1, page // 2)
        self.note = ""
        if key in ("q", "Q"):
            return True
        if key in ("j", "↓", "\r", "\n", "e", "\x05", "\x0e"):
            self.top = min(self.top + 1, max_top)
        elif key in ("k", "↑", "y", "\x19", "\x10"):
            self.top = max(self.top - 1, 0)
        elif key in (" ", "f", "\x06", KEY_PGDN):
            self.top = min(self.top + step_page, max_top)
        elif key in ("b", "\x02", KEY_PGUP):
            self.top = max(self.top - step_page, 0)
        elif key in ("d", "\x04"):
            self.top = min(self.top + half, max_top)
        elif key in ("u", "\x15"):
            self.top = max(self.top - half, 0)
        elif key in ("g", "<", KEY_HOME):
            self.top = 0
        elif key in ("G", ">", KEY_END):
            self.top = max_top
        elif key in ("/", "?"):
            self.searching = key
            self.draft = ""
        elif key == "n":
            self._jump(self.search_dir, from_current=False)
        elif key == "N":
            self._jump(-self.search_dir, from_current=False)
        elif key == KEY_ESC:
            self.pattern = None
            self.match_row = None
        return False

    def _search_key(self, key: str) -> None:
        assert self.searching is not None
        if key == KEY_ESC or (key in ("\x7f", "\x08") and not self.draft):
            self.searching = None
            self.draft = ""
        elif key in ("\r", "\n"):
            direction = 1 if self.searching == "/" else -1
            self.searching = None
            query = self.draft
            self.draft = ""
            if query:
                self.query = query
                self.pattern = _search_pattern(query)
                self.search_dir = direction
                self.match_row = None
                self._jump(direction, from_current=True)
            elif self.pattern is not None:
                self.search_dir = direction
                self._jump(direction, from_current=False)
            else:
                self.note = ""
        elif key in ("\x7f", "\x08"):
            self.draft = self.draft[:-1]
        elif key == "\x15":
            self.draft = ""
        elif len(key) == 1 and key >= " ":
            self.draft += key

    def _jump(self, direction: int, from_current: bool) -> None:
        if self.pattern is None:
            self.note = "no previous search"
            return
        columns, rows = self._size()
        width, page = columns - 1, max(1, rows - 1)
        lines = self._lines(width)
        max_top = max(0, len(lines) - page)
        matches = self._matches(width)
        if not matches:
            self.match_row = None
            self.note = f"not found: {self.query}"
            return
        wrapped = False
        if from_current:
            if direction > 0:
                target = next((r for r in matches if r >= self.top), None)
                if target is None:
                    target, wrapped = matches[0], True
            else:
                target = next((r for r in reversed(matches) if r <= self.top + page - 1), None)
                if target is None:
                    target, wrapped = matches[-1], True
        else:
            if self.match_row is not None and self.top == self.match_top:
                anchor = self.match_row
            else:
                anchor = self.top if direction > 0 else self.top + page - 1
            if direction > 0:
                target = next((r for r in matches if r > anchor), None)
                if target is None:
                    target, wrapped = matches[0], True
            else:
                target = next((r for r in reversed(matches) if r < anchor), None)
                if target is None:
                    target, wrapped = matches[-1], True
        self.match_row = target
        self.top = min(target, max_top)
        self.match_top = self.top
        idx = matches.index(target) + 1
        prefix = "/" if self.search_dir > 0 else "?"
        self.note = f"{prefix}{self.query} {idx}/{len(matches)}" + (" (wrapped)" if wrapped else "")


def wrap(text: str, width: int) -> list[str]:
    """TEXT as it is written -- a TODO line, a log excerpt, quoted output,
    never read as Markdown -- in lines of at most WIDTH cells. A line that
    fits stays exactly as written, its spaces among it; a longer one is
    wrapped at words, its indent kept on every row, a word wider than the
    room split; styling open at a row's end is closed there and opened
    again on the next."""
    width = max(width, 1)
    lines: list[str] = []
    for line in text.expandtabs(4).split("\n"):
        line = line.rstrip()
        if cells(line) <= width:
            lines.append(line)
            continue
        indent = line[:len(line) - len(line.lstrip())]
        indent = indent if cells(indent) < width else ""
        lines.extend(_wrap(line.strip(), width, indent, split=True))
    return lines


SAMPLE: Final = """# render(): a heading
## a second-level heading

**Keep every answer under its question** until its asker closes it? A paragraph wraps at a word, and *italic* and `code` stay inline.

⚠️ *Today* an answer leaves the file at once.

| state    | kept | where              |
|----------|------|--------------------|
| open     | ✅   | QUESTIONS.local.md |
| answered | ❌   | git only           |
| a risk   | ⚠️   | the cell holds an emoji with U+FE0F: its border lines up when it takes two cells |

- one rule for every session
- an answer reaches the file first, then the chat says so in one line, and a long item wraps under its own text
    an indented line keeps its indent on every row it wraps to, however long it runs on

> Recommend **yes** (no decision is lost with its message).

    ```
    my-ai q py/my-term
    +------+     a fenced block: kept as written, never wrapped
    | art  |
    +------+
    ```"""
DOUBLE_HEIGHT: Final = "\x1b#3double height: two rows tall here?\n\x1b#4double height: two rows tall here?"


# -------------------------------------------------------------------------
# the command line: try it from a shell
# -------------------------------------------------------------------------

USAGE: Final = f"usage: {NAME}.py [-h] [--version] [--run-tests [<filter> | --list | --titles <FILE>]]\n" \
                    "                  [kind | show <PNG> | widen <COLUMNS> | busy <SECONDS> | sample |\n" \
                    "                  view [<FILE>] | edit [<EDITOR>] | record <FIXTURE> |\n" \
                    "                  key <KEYS> [<QUESTION>] | line <PROMPT> [<VALUE>] | secret <PROMPT>]"
CATALOGUE: Final[Sequence[tuple[str, str, str]]] = (     # what a tool can call: its call, what it gives, its demo
    ("detect()", "the terminal (iTerm2, ShellFish, other), directly or in tmux", "kind"),
    ("Terminal.draws()", "whether an image is drawn here", "kind"),
    ("cell_size()", "a cell's height and width in pixels", ""),
    ("Prompt(keys, labels)", "one key, no Enter: house labels, groups, marks, w writes, ⎋ back", ""),
    ("drop_pending(fd)", "typed-ahead keys and late replies dropped before a question", ""),
    ("settle(fd)", "a late answer read before another program gets the terminal", ""),
    ("line(prompt, value)", "one line edited in place: Tab completes from choices, ⎋", ""),
    ("secret(prompt)", "one hidden line: typed text never shown, Ctrl+W writes, ⎋ back", ""),
    ("widen(term, cols)", "the window made at least COLS wide", "widen 120"),
    ("Busy(text)", "a scanner beside slow work, then its result and time", "busy 3"),
    ("Frame()", "a full-screen view: alternate screen, clear(), left on exit", ""),
    ("render(text, width)", "Markdown as lines: bold, italic, lists, boxes, tables, fences", "sample"),
    ("wrap(text, width)", "literal text as lines: wrapped at words, never Markdown", ""),
    ("paint(text, how)", "red, yellow, green, dim, bold or italic", "sample"),
    ("tag(text, how)", "a light-purple or dark-purple fill, its text readable on it", "sample"),
    ("Terminal.mark(text, level)", "a level of PRIORITY or TRAFFIC_LIGHT, never in the text's colour", "sample"),
    ("where(who, host, runnable)", "who @ host and whether it runs from here, in one line", "sample"),
    ("plain(text)", "the text without escape codes", ""),
    ("cells(text)", "the cells it takes: wide characters, emoji, codes", ""),
    ("image_from(text, dir)", "a pasted image (a path, base64) as a file, else None", ""),
    ("show(term, png, ...)", "a PNG drawn at a place on the screen", "show <PNG>"),
    ("clear_images(term)", "every picture show() drew taken off the screen", ""),
    ("view(text, title)", "Markdown or text full screen: scroll, search, q", "view"),
    ("edit(what, keep_dir)", "free text: arrows across lines, vi keys, images pasted", "edit"),
)


def catalogue() -> str:
    """What a tool can call, a line each: its call, what it gives, the shell demo that shows it."""
    wide = max(len(call) for call, _, _ in CATALOGUE)
    what = max(len(gives) for _, gives, _ in CATALOGUE)
    rows = [f"  {call:<{wide}}  {gives:<{what}}  {demo}".rstrip() for call, gives, demo in CATALOGUE]
    return f"{NAME} {VERSION}: what a tool can call (demo: python3 {NAME}.py <demo>)\n" + "\n".join(rows) + "\n"


HELP: Final = f"""{USAGE}

The one module that knows the terminal (iTerm2, Secure ShellFish; directly or
inside tmux). Tools import it; with no argument it lists what a tool can call;
from a shell it shows what it finds:

  kind          the terminal, what named it, its text colour, and whether
                images are drawn
  show <PNG>    draw the PNG at the cursor, {20} cells wide -- or say why not
  widen <COLUMNS>   ask the terminal for a window that wide; rc 0 when it is
  busy <SECONDS>    the busy line with its scanner for that long, then its result
  sample        the paints, the tags, the levels mark() draws here, where(), and
                one of everything render() draws, to check this terminal by eye
  view [<FILE>]     view a Markdown file (or the sample) full screen: scroll,
                search, q
  edit [<EDITOR>]   write a text, images pasted in -- in EDITOR ('vim') when
                given -- then print it and its images' files
  record <FIXTURE>  edit, its input recorded into FIXTURE for --run-tests to
                replay (replay/*.txt): a pasted image replaced by a fake PNG
  key [--tty <PATH>] [--notes <DIR>] [--editor <CMD>] <KEYS> [<QUESTION>]
                one key at the terminal (w writes a note and asks again, b
                writes words and gives b), the key on stdout; rc 2 no terminal
  line [--tty <PATH>] <PROMPT> [<VALUE>]
                one line edited in place at the terminal, printed on stdout;
                rc 1 Esc/Ctrl-D, rc 2 no terminal
  secret [--tty <PATH>] <PROMPT>
                one hidden line at the terminal (never shown), printed on
                stdout; rc 1 Ctrl-D, rc 2 no terminal
  --run-tests [<filter>]   its tests (TAP), those whose title holds FILTER
  --run-tests --list       the run list, nothing run: title TAB function
  --run-tests --titles <FILE>   exactly the tests FILE names, a title per
                line; a title no test has fails the run
  --version     the version, the git release when run in its own checkout,
                and the build (the file's own hash)
"""
SHOW_COLS: Final = 20


def version_line() -> str:
    """The version, git's describe when this file is the top of its own
    git checkout (a copy inside another repository reports none), and the
    build: the first 12 hex digits of the file's sha-256."""
    me = os.path.realpath(__file__)
    with open(me, "rb") as fh:
        build = hashlib.sha256(fh.read()).hexdigest()[:12]
    here = os.path.dirname(me)
    try:
        top = run_cmd(["git", "-C", here, "rev-parse", "--show-toplevel"]).strip()
        describe = run_cmd(["git", "-C", here, "describe", "--tags", "--long", "--always", "--dirty"]).strip() \
            if os.path.realpath(top) == here else ""
    except (OSError, subprocess.SubprocessError):
        describe = ""
    return f"{NAME} {VERSION} ({describe + ', ' if describe else ''}build {build})"


def record(target: str) -> int:
    """`record <FIXTURE>`: one edit() at this terminal, its input recorded,
    written to FIXTURE (fixture_text: no pasted image in it) -- whole into a
    temp file beside it first, then renamed over it. What it gave back is
    printed, for the person to confirm."""
    term = detect()
    fd, raw = tempfile.mkstemp(prefix=f"{NAME}-record.")
    os.close(fd)
    keep = tempfile.mkdtemp(prefix=f"{NAME}-record.")
    os.environ[RECORD_ENV] = raw
    try:
        got = edit("record: type, paste images (Cmd+V), then Ctrl+S", keep)
        del os.environ[RECORD_ENV]
        if got is None:
            raise Err("009", "record: thrown away (ZQ or :q!) -- nothing written")
        with open(raw, encoding="ascii") as fh:
            parts = recording(fh.read())
        text = fixture_text(f"{term.kind} ({term.answer or 'unnamed'}), "
                            f"{time.strftime('%Y-%m-%d %H:%M')}", got, parts, keep)
    finally:
        os.environ.pop(RECORD_ENV, None)
        os.unlink(raw)
        shutil.rmtree(keep, ignore_errors=True)
    folder = os.path.dirname(os.path.abspath(target))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".record.", dir=folder)
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, target)
    print(f"edit() gave back {json.dumps(got.text)} and {len(got.images)} image(s)")
    print(f"{target}: {len(parts)} part(s) recorded, the images replaced by a fake PNG")
    return 0


CLI_KEY_ALIASES: Final[Mapping[str, str]] = {
    "return": KEY_RETURN, "enter": KEY_RETURN, "esc": KEY_ESC, "space": " ",
}
CLI_KEY_OUT: Final[Mapping[str, str]] = {KEY_RETURN: "return", KEY_ESC: "esc"}


def _open_tty(tty_path: str | None) -> tuple[TextIO, TextIO, bool]:
    """Open the terminal for a shell prompt: (in, out, close_both). Refuses
    when there is no terminal (Err 012, rc 2), reading nothing."""
    if tty_path is not None:
        try:
            tty_in = open(tty_path, encoding="utf-8")
        except OSError as e:
            raise Err("012", f"{tty_path}: {e.strerror} -- no terminal", 2) from e
        try:
            tty_out = open(tty_path, "w", encoding="utf-8")
        except OSError as e:
            tty_in.close()
            raise Err("012", f"{tty_path}: {e.strerror} -- no terminal", 2) from e
        if not (tty_in.isatty() and tty_out.isatty()):
            tty_in.close()
            tty_out.close()
            raise Err("012", f"{tty_path}: not a terminal", 2)
        return tty_in, tty_out, True
    if not sys.stdin.isatty():
        raise Err("012", "no terminal", 2)
    out = sys.stderr if sys.stderr.isatty() else sys.stdout if sys.stdout.isatty() else None
    if out is None:
        raise Err("012", "no terminal", 2)
    return sys.stdin, out, False


def _parse_key_spec(spec: str) -> tuple[tuple[str, ...], dict[str, str]]:
    """Parse `<KEYS>` for `my_term.py key`: space-separated tokens, or
    `|`-separated when `|` is present (so labels may hold spaces). Each
    token is `<key>` or `<key>=<label>`; w and b are always offered."""
    parts = [p.strip() for p in spec.split("|") if p.strip()] if "|" in spec else spec.split()
    if not parts:
        raise Err("013", "key: no keys given", 64)
    keys: list[str] = []
    labels: dict[str, str] = {}
    for item in parts:
        raw_key, has_label, label = item.partition("=")
        raw_key = raw_key.strip()
        key = CLI_KEY_ALIASES.get(raw_key.lower(), raw_key)
        if key not in keys:
            keys.append(key)
        if has_label:
            labels[key] = label.strip()
    for house in ("w", "b"):
        if house not in keys:
            keys.append(house)
    return tuple(keys), labels


def _write_note(note_dir: str, filename: str, got: Edited) -> str:
    """Write GOT's text (and its image paths, if any) atomically into
    NOTE_DIR/FILENAME; return that path."""
    os.makedirs(note_dir, exist_ok=True)
    body = got.text
    if got.images:
        imgs = "\n".join(f"[image {n}]: {p}" for n, p in enumerate(got.images, 1))
        body = f"{body}\n\n{imgs}" if body else imgs
    target = os.path.join(note_dir, filename)
    try:
        fd, tmp = tempfile.mkstemp(prefix=".note.", dir=note_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(body + "\n")
        os.replace(tmp, target)
    except OSError as e:
        raise Err("014", f"{target}: {e.strerror}") from e
    return target


def _cli_edit_external(editor: str, what: str, keep_dir: str, text: str, images: Sequence[str],
                       info: str, tty_in: TextIO, tty_out: TextIO) -> Edited | None:
    """Run an external EDITOR connected to TTY_IN/TTY_OUT (so stdout stays clean for $(...))."""
    head = [what, *(info.split("\n") if info else ()), *(f"[image {n}]: {p}" for n, p in enumerate(images, 1))]
    fd, path = tempfile.mkstemp(prefix=f"{NAME}-edit.", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("\n".join([*(f"# {x}".rstrip() for x in head), EDIT_MARKER, text]) + "\n")
        try:
            argv = shlex.split(editor)
            start = EDITOR_START.get(os.path.basename(argv[0]), ()) if argv else ()
            start_line = len(head) + 2
            rc = subprocess.run([*argv, *(a.format(line=start_line) for a in start), path],
                                stdin=tty_in, stdout=tty_out, check=False).returncode
        except (OSError, ValueError) as e:
            raise Err("006", f"EDITOR {editor!r}: {getattr(e, 'strerror', None) or e}") from e
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().split("\n")
    finally:
        os.unlink(path)
    if rc != 0:
        return None
    if EDIT_MARKER in lines:
        lines = lines[lines.index(EDIT_MARKER) + 1:]
    kept = list(images)
    return _finished(_image_lines("\n".join(lines), kept, keep_dir), kept)


def _cli_key(args: Sequence[str]) -> int:
    """`key [--tty <PATH>] [--notes <DIR>] [--editor <CMD>] <KEYS> [<QUESTION>]`."""
    tty_path: str | None = None
    notes_dir = ""
    editor = ""
    pos = list(args)
    while pos and pos[0].startswith("-"):
        flag = pos.pop(0)
        if flag == "--":
            break
        if flag in ("--tty", "--notes", "--editor") and pos:
            val = pos.pop(0)
            if flag == "--tty":
                tty_path = val
            elif flag == "--notes":
                notes_dir = val
            else:
                editor = val
            continue
        raise Err("013", f"key: unknown option {flag!r}", 64)
    if not 1 <= len(pos) <= 2:
        raise Err("013", "key: usage: key [--tty <PATH>] [--notes <DIR>] [--editor <CMD>] <KEYS> [<QUESTION>]", 64)
    keys, labels = _parse_key_spec(pos[0])
    question = pos[1] if len(pos) == 2 else ""
    try:
        Prompt(keys, labels)
    except ValueError as e:
        raise Err("013", f"key: {e}", 64) from e
    tty_in, tty_out, close_tty = _open_tty(tty_path)
    note_dir = notes_dir
    prev_note: Edited | None = None
    try:
        if question:
            tty_out.write(question + "\n")
            tty_out.flush()
        prompt = Prompt(keys, labels, stdin=tty_in, stdout=tty_out)
        while True:
            try:
                chosen = prompt.read()
            except EOFError:
                tty_out.write("\n")
                tty_out.flush()
                return 1
            except KeyboardInterrupt:
                tty_out.write("\n")
                tty_out.flush()
                raise
            if chosen in ("w", "b"):
                tty_out.write(f"{chosen}\n")
                tty_out.flush()
                made_dir = not note_dir
                if made_dir:
                    note_dir = tempfile.mkdtemp(prefix=f"{NAME}-note.")
                what = "your note" if chosen == "w" else "your words sending it back"
                init_text = prev_note.text if chosen == "w" and prev_note is not None else ""
                init_imgs = prev_note.images if chosen == "w" and prev_note is not None else ()
                got = (_cli_edit_external(editor, what, note_dir, init_text, init_imgs, question, tty_in, tty_out)
                       if editor else edit(what, note_dir, init_text, init_imgs, info=question,
                                           stdin=tty_in, stdout=tty_out))
                if got is None or not (got.text or got.images):
                    if made_dir:
                        with contextlib.suppress(OSError):
                            os.rmdir(note_dir)
                        note_dir = ""
                    continue
                if chosen == "w":
                    saved_path = _write_note(note_dir, "note.txt", got)
                    prev_note = got
                    tty_out.write(f"    > note saved: {saved_path}\n")
                    tty_out.flush()
                    continue
                saved_path = _write_note(note_dir, "back.txt", got)
                tty_out.write(f"    > back note saved: {saved_path}\n")
                tty_out.flush()
                sys.stdout.write("b\n")
                sys.stdout.flush()
                return 0
            assert chosen is not None
            shown = chosen if chosen not in CLI_KEY_OUT and chosen.isprintable() else ""
            tty_out.write(f"{shown}\n")
            tty_out.flush()
            sys.stdout.write(f"{CLI_KEY_OUT.get(chosen, chosen)}\n")
            sys.stdout.flush()
            return 0
    finally:
        if close_tty:
            tty_in.close()
            tty_out.close()


def _cli_line(args: Sequence[str]) -> int:
    """`line [--tty <PATH>] <PROMPT> [<VALUE>]`."""
    tty_path: str | None = None
    pos = list(args)
    while pos and pos[0].startswith("-"):
        flag = pos.pop(0)
        if flag == "--":
            break
        if flag == "--tty" and pos:
            tty_path = pos.pop(0)
            continue
        raise Err("013", f"line: unknown option {flag!r}", 64)
    if not 1 <= len(pos) <= 2:
        raise Err("013", "line: usage: line [--tty <PATH>] <PROMPT> [<VALUE>]", 64)
    prompt_text, value = pos[0], (pos[1] if len(pos) == 2 else "")
    if not prompt_text.isprintable():
        raise Err("013", "line: prompt must be printable", 64)
    tty_in, tty_out, close_tty = _open_tty(tty_path)
    try:
        text, how = line(prompt_text, value, stdin=tty_in, stdout=tty_out)
    finally:
        if close_tty:
            tty_in.close()
            tty_out.close()
    if how != "enter":
        return 1
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    return 0


def _cli_secret(args: Sequence[str]) -> int:
    """`secret [--tty <PATH>] <PROMPT>`."""
    tty_path: str | None = None
    pos = list(args)
    while pos and pos[0].startswith("-"):
        flag = pos.pop(0)
        if flag == "--":
            break
        if flag == "--tty" and pos:
            tty_path = pos.pop(0)
            continue
        raise Err("013", f"secret: unknown option {flag!r}", 64)
    if len(pos) != 1:
        raise Err("013", "secret: usage: secret [--tty <PATH>] <PROMPT>", 64)
    prompt_text = pos[0]
    if not prompt_text.isprintable():
        raise Err("013", "secret: prompt must be printable", 64)
    tty_in, tty_out, close_tty = _open_tty(tty_path)
    try:
        value = secret(prompt_text, stdin=tty_in, stdout=tty_out)
    except EOFError:
        return 1
    finally:
        if close_tty:
            tty_in.close()
            tty_out.close()
    sys.stdout.write(value + "\n")
    sys.stdout.flush()
    return 0


def main(argv: Sequence[str]) -> int:
    """The command line: rc 0, 1 an Err, 64 a usage error."""
    args = list(argv)
    if not args:
        print(catalogue(), end="")
        return 0
    if args[0] in ("-h", "--help"):
        print(HELP, end="")
        return 0
    if args[0] == "--version":
        print(version_line())
        return 0
    if args[:2] == ["--run-tests", "--list"] and len(args) == 2:
        print("".join(f"{title}\t{f.__name__}\n" for title, f in TESTS), end="")
        return 0
    if args[:2] == ["--run-tests", "--titles"] and len(args) == 3:
        return run_titles(args[2])
    if args[0] == "--run-tests" and len(args) <= 2:
        pattern = args[1] if len(args) == 2 else ""
        return run_tests([(title, f) for title, f in TESTS if pattern in title])
    if args[0] == "kind" and len(args) == 1:
        print(detect().said())
        return 0
    if args[0] == "show" and len(args) == 2:
        try:
            with open(args[1], "rb") as fh:
                png = fh.read()
        except OSError as e:
            raise Err("001", f"{args[1]}: {e.strerror}") from e
        size = png_size(png)
        if size is None:
            raise Err("002", f"{args[1]}: not a PNG -- kitty's protocol is given PNGs (f=100)")
        term = detect()
        if not term.draws():
            print(f"{args[1]} -- not drawn: {term.said()}")
            return 0
        rows = max(round(SHOW_COLS * size[1] / max(size[0], 1) / 2), 1)   # a cell about twice as tall as wide
        print("\n" * (rows - 1), flush=True)                               # the rows it is drawn over
        if not show(term, png, SHOW_COLS, rows, rows, 1):
            print(f"{args[1]} -- not drawn: tmux did not say where the pane is")
        return 0
    if args[0] == "busy" and len(args) == 2 and args[1].isdigit():
        with Busy(f"busy {args[1]}"):
            time.sleep(int(args[1]))
        return 0
    if args[0] == "sample" and len(args) == 1:
        style = sys.stdout.isatty()
        term = detect()         # measures ⚠️ here, so the table's border lines up; asks the text colour for mark()
        print(" ".join(paint(how, how) if style else how for how in PAINTS))
        print(" ".join(tag(f"[{how}]", how) if style else f"[{how}]" for how in TAGS))
        print("   ".join(" ".join(term.mark(level, level) for level in scale) for scale in (PRIORITY, TRAFFIC_LIGHT)))
        print(where("root", "box1", True, term=term))
        print(where("alice", "box2", False, "box2 takes no ssh", term=term))
        print("\n".join(render(SAMPLE, min(shutil.get_terminal_size().columns, 100), style).lines))
        if style:
            print(DOUBLE_HEIGHT)
        return 0
    if args[0] == "view" and len(args) <= 2:
        if len(args) == 2:
            try:
                with open(args[1], encoding="utf-8", errors="replace") as fh:
                    text = fh.read()
            except OSError as e:
                raise Err("011", f"{args[1]}: {e.strerror}") from e
            view(text, os.path.basename(args[1]))
        else:
            view(SAMPLE, "sample")
        return 0
    if args[0] == "edit" and len(args) <= 2:
        keep = tempfile.mkdtemp(prefix=f"{NAME}-edit.")
        got = edit("edit: a text, images pasted in", keep, editor=args[1] if len(args) == 2 else "",
                   info="my_term.py edit: what is written is printed, nothing is kept")
        if got is None:
            print("thrown away: nothing written")
            return 0
        print(got.text)
        for n, path in enumerate(got.images, 1):
            print(f"[image {n}]: {path}")
        return 0
    if args[0] == "record" and len(args) == 2:
        return record(args[1])
    if args[0] == "key":
        return _cli_key(args[1:])
    if args[0] == "line":
        return _cli_line(args[1:])
    if args[0] == "secret":
        return _cli_secret(args[1:])
    if args[0] == "widen" and len(args) == 2 and args[1].isdigit():
        try:
            was = os.get_terminal_size(1).columns
        except OSError:
            raise Err("003", "widen: standard output is no terminal") from None
        term = detect()
        fits = widen(term, int(args[1]))
        now = os.get_terminal_size(1).columns
        print(f"widen {args[1]}: {now} columns (was {was}) -- " + ("fits" if fits else f"too narrow; {term.said()}"))
        return 0 if fits else 1
    raise Err("004", f"{' '.join(args)!r}: no such command -- {USAGE}", 64)


def entry() -> None:
    """main, with its failures as one line each: an Err its ERROR line,
    Ctrl-C one line and 130, anything else one line and 70, the trace in a
    file."""
    try:
        sys.exit(main(sys.argv[1:]))
    except Err as e:
        print(f"ERROR {e.code} [{e.rc}]: {e.text}", file=sys.stderr)
        sys.exit(e.rc)
    except KeyboardInterrupt:
        print(f"{NAME}: interrupted (Ctrl-C) -- nothing was changed", file=sys.stderr)
        sys.exit(130)
    except Exception:
        import traceback  # here only: a tool importing my_term pays for it only when it fails
        fd, trace = tempfile.mkstemp(prefix=f"{NAME}-trace.", suffix=".txt")
        with os.fdopen(fd, "w") as fh:
            traceback.print_exc(file=fh)
        print(f"ERROR 005 [70]: {NAME} failed unexpectedly -- the trace is in {trace}", file=sys.stderr)
        sys.exit(70)


# -------------------------------------------------------------------------
# --run-tests: TAP, one line per test
# -------------------------------------------------------------------------

class T:
    """One test's checks, its scratch folder, and what it could not see."""

    def __init__(self, tmp: str) -> None:
        self.tmp = tmp
        self.failed: list[str] = []
        self.unseen: list[str] = []

    def check(self, title: str, ok: bool, detail: str = "") -> None:
        if not ok:
            self.failed.append(f"{title}{' -- ' + detail if detail else ''}")

    def beside(self, name: str) -> str | None:
        """NAME's path beside my_term.py; None where it is absent -- a tool that
        ships my_term.py as a module carries no README.md or replay/ -- and the
        test's ok line then says it was not seen."""
        path = os.path.join(os.path.dirname(os.path.realpath(__file__)), name)
        if os.path.exists(path):
            return path
        self.unseen.append(f"{name} not beside my_term.py")
        return None


class FakeTerminal:
    """A terminal on the other side of a pty: answers each question it
    sees with the next of its ANSWERS for it, LATE seconds after it read
    them (a slow link), records all that was written -- the tty's echo too."""

    def __init__(self, answers: Mapping[bytes, Sequence[bytes]], late: float = 0.0) -> None:
        self.master, self.slave = os.openpty()
        self.answers = {q: list(a) for q, a in answers.items()}
        self.late = late
        self.seen = b""
        self.done = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self) -> None:
        pending = b""
        while not self.done.is_set():
            if not select.select([self.master], [], [], 0.02)[0]:
                continue
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                return
            self.seen += chunk
            pending += chunk
            if self.late and any(q in pending for q in self.answers):
                time.sleep(self.late)
            for q, a in self.answers.items():
                while q in pending:
                    pending = pending.replace(q, b"", 1)
                    if a:
                        os.write(self.master, a.pop(0))

    def streams(self) -> tuple[TextIO, TextIO]:
        """Text streams on the slave, as a tool's sys.stdin and sys.stdout are on a terminal."""
        return (open(self.slave, encoding="utf-8", closefd=False),
                open(self.slave, "w", encoding="utf-8", closefd=False))

    def close(self) -> bytes:
        time.sleep(0.05)
        self.done.set()
        self.thread.join()
        os.close(self.slave)
        os.close(self.master)
        return self.seen


def fake_png(w: int = 2, h: int = 1) -> bytes:
    """A PNG's signature and header: enough for every check here."""
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x02\0\0\0"


def t_cell_size(t: T) -> None:
    fake = FakeTerminal({b"\x1b[16t": [b"\x1b[6;21;9t"], DA1: [b"\x1b[?1;2c"]})
    asked: list[Sequence[str]] = []

    def tmux_run(words: Sequence[str]) -> str:
        asked.append(words)
        return "21\t9\n"

    try:
        direct = cell_size({}, fake.slave, fake.slave)
        tmux = cell_size({"TMUX": "x"}, fake.slave, fake.slave, run=tmux_run)
        zero = cell_size({"TMUX": "x"}, fake.slave, fake.slave, run=lambda words: "0\t0\n")
        malformed = cell_size({"TMUX": "x"}, fake.slave, fake.slave, run=lambda words: "oops")
    finally:
        fake.close()
    t.check("direct answer: height and width", direct == (21, 9), repr(direct))
    t.check("tmux window cell size", tmux == (21, 9), repr(tmux))
    t.check("tmux is asked for window dimensions", asked == [["tmux", "display-message", "-p", TMUX_CELL_SIZE]],
            repr(asked))
    t.check("zero is unknown", zero is None, repr(zero))
    t.check("invalid is unknown", malformed is None, repr(malformed))
    silent = FakeTerminal({DA1: [b"\x1b[?1;2c"]})
    try:
        unknown = cell_size({}, silent.slave, silent.slave)
    finally:
        silent.close()
    t.check("unsupported query is unknown", unknown is None, repr(unknown))
    r, w = os.pipe()
    try:
        pipe = cell_size({}, r, w)
    finally:
        os.close(r)
        os.close(w)
    t.check("a pipe is unknown", pipe is None, repr(pipe))


def t_prompt(t: T) -> None:
    fake = FakeTerminal({})
    saved = termios.tcgetattr(fake.slave)
    raw = termios.tcgetattr(fake.slave)
    raw[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
    termios.tcsetattr(fake.slave, termios.TCSANOW, raw)
    try:
        prompt = Prompt(("y", "n", "Q", "r"), {"r": "run"}, *fake.streams())
        os.write(fake.master, b"xyQ")
        first = prompt.read(wait=1)
        second = prompt.read(wait=1)
        timeout = prompt.read(wait=0.05)
        os.write(fake.master, b"\x03")
        try:
            prompt.read(wait=1)
            interrupted = False
        except KeyboardInterrupt:
            interrupted = True
    finally:
        termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
        shown = fake.close()
    t.check("invalid x refused; y and Q kept in order", (first, second) == ("y", "Q"), repr((first, second)))
    t.check("timeout and Ctrl-C", timeout is None and interrupted)
    t.check("line uses shared and own labels", b"[y]es" in shown and b"[r]un" in shown, repr(shown))
    for keys, labels in ((('y',), {'y': 'override'}), (('x',), {}), (('x',), {'z': 'other'})):
        try:
            Prompt(keys, labels)
        except ValueError:
            continue
        t.check("bad key or override refused", False, repr((keys, labels)))


def t_prompt_walk(t: T) -> None:
    fake = FakeTerminal({})
    saved = termios.tcgetattr(fake.slave)
    raw = termios.tcgetattr(fake.slave)
    raw[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
    termios.tcsetattr(fake.slave, termios.TCSANOW, raw)
    rejected: list[str] = []
    try:
        prompt = Prompt(("y", "@", "g"), {"g": "go"}, *fake.streams(),
                        mark={"y": "✅ (recommended)"}, quiet="g", style="2", width=20, wrap_before="@")
        os.write(fake.master, b"xg")
        got = prompt.read(wait=1, refused=rejected.append)
    finally:
        termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
        shown = fake.close().decode("utf-8")
    t.check("mark and wrap before at, dimmed", shown == "\x1b[2m[y]es ✅ (recommended)\r\n[@] later or agent: \x1b[0m",
            repr(shown))
    t.check("quiet key accepted and not shown", got == "g" and "[g]" not in shown, repr(got))
    t.check("refused key passed to callback", rejected == ["x"], repr(rejected))
    out = io.StringIO()
    Prompt(("y", "@"), stdout=out, width=80, wrap_before="@").draw()
    t.check("wide terminal keeps one line", out.getvalue() == "[y]es [@] later or agent: ", repr(out.getvalue()))
    bad: Sequence[Callable[[], Prompt]] = (lambda: Prompt(("y",), mark={"x": "unexpected"}),
                                           lambda: Prompt(("y",), quiet="x"),
                                           lambda: Prompt(("y",), style="2m"),
                                           lambda: Prompt(("y",), wrap_before="x"))
    for create in bad:
        try:
            create()
        except ValueError:
            continue
        t.check("invalid prompt option refused", False)


def t_prompt_plain_mark(t: T) -> None:
    # py/my-ai, the user 2026-12-20 on my-ai q's walk: 'Only the text behind the green checkmark should be white as the
    # text above to clearly show WHAT the ok will use' -- the walk draws style='2', y's mark the words y records
    def drawn(plain: Sequence[str], style: str = "2", width: int = 80) -> str:
        out = io.StringIO()
        Prompt(("y", "w", "@"), stdout=out, style=style, width=width, wrap_before="@", plain_mark=plain,
               mark={"y": "✅ (relayed by run X: ok, as recommended) -- y confirms it",
                     "w": "✅ type wwwok (only the word typed releases it)"}).draw()
        return out.getvalue()
    dim, shown = drawn(()), drawn(("y",))
    words = "✅ (relayed by run X: ok, as recommended) -- y confirms it"
    t.check("y's mark drawn outside the dim, the dim on again after it; w's mark and the rest dim as before",
            shown == dim.replace(words, f"\x1b[0m{words}\x1b[2m", 1) and shown != dim
            and shown.startswith("\x1b[2m[y]es ") and shown.endswith("\x1b[0m"), repr((dim, shown)))
    t.check("cells() unchanged", cells(shown) == cells(dim), repr((cells(dim), cells(shown))))
    narrow, narrow_dim = drawn(("y", "w"), width=70), drawn((), width=70)
    t.check("rows broken where they were", narrow.count("\n") == narrow_dim.count("\n") == 2
            and [cells(r) for r in narrow.split("\n")] == [cells(r) for r in narrow_dim.split("\n")],
            repr((narrow_dim, narrow)))
    t.check("no style: a plain mark is drawn as any", drawn(("y",), style="") == drawn((), style=""),
            repr(drawn(("y",), style="")))
    try:
        Prompt(("y", "w"), mark={"y": "✅"}, plain_mark=("w",))
        t.check("plain_mark on a key with no mark refused", False)
    except ValueError:
        pass


def t_prompt_chosen(t: T) -> None:
    def drawn(chosen: str) -> str:
        out = io.StringIO()
        Prompt(("o", "w", "@"), stdout=out, mark={"o": "✅ yes"}, style="2", width=80, chosen=chosen).draw()
        return out.getvalue()
    before, shown = drawn(""), drawn("o")
    t.check("the chosen key's letter green inside the dim line, the rest as before",
            shown == before.replace("[o]k ✅ yes", f"[{paint('o', 'green')}]k ✅ yes", 1) and shown != before
            and shown.startswith("\x1b[2m[") and shown.count("\x1b[0m") == 1 and "\x1b[22m" not in shown,
            repr((before, shown)))
    t.check("cells() unchanged", cells(shown) == cells(before), repr((cells(before), cells(shown))))
    bad: Sequence[tuple[str, Callable[[], Prompt]]] = (
        ("a key not offered", lambda: Prompt(("o", "w"), chosen="x")),
        ("a quiet key", lambda: Prompt(("o", "g"), {"g": "go"}, quiet="g", chosen="g")),
        ("a grouped key", lambda: Prompt(("1", "2"), {"1": "x", "2": "x"}, chosen="1")))
    for what, create in bad:
        try:
            create()
            t.check(f"chosen: {what} refused", False)
        except ValueError:
            pass


def t_prompt_controls(t: T) -> None:
    fake = FakeTerminal({})
    saved = termios.tcgetattr(fake.slave)
    raw = termios.tcgetattr(fake.slave)
    raw[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
    termios.tcsetattr(fake.slave, termios.TCSANOW, raw)
    try:
        view = Prompt(("v", "y"), None, *fake.streams())
        os.write(fake.master, b" ")
        alias = view.read(wait=1)
        os.write(fake.master, b"yy")
        view.discard()
        discarded = view.read(wait=0.05)
        resized = view.read(wait=1, resized=lambda: True)
        space = Prompt((" ",), {" ": "preview"}, *fake.streams())
        os.write(fake.master, b" ")
        own = space.read(wait=1)
        no_view = Prompt(("y",), None, *fake.streams())
        os.write(fake.master, b" y")
        refused = no_view.read(wait=1)
        notice = threading.Event()
        timer = threading.Timer(0.02, notice.set)
        timer.start()
        delayed = no_view.read(wait=1, resized=notice.is_set)
        timer.join()
        write = Prompt(("w",), None, *fake.streams())
        os.write(fake.master, b"whello\n")
        selected = write.read(wait=1)
        text_after_key = read_within(fake.slave, 6)
    finally:
        termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
        fake.close()
    t.check("space aliases view only when offered", alias == "v" and own == " " and refused == "y",
            repr((alias, own, refused)))
    t.check("discard removes typed-ahead keys", discarded is None, repr(discarded))
    t.check("resize is distinct from timeout", resized == delayed == KEY_RESIZED, repr((resized, delayed)))
    t.check("following text stays for the line editor", (selected, text_after_key) == ("w", b"hello\n"),
            repr((selected, text_after_key)))


def t_prompt_fragments(t: T) -> None:
    fake = FakeTerminal({})
    saved = termios.tcgetattr(fake.slave)
    raw = termios.tcgetattr(fake.slave)
    raw[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
    termios.tcsetattr(fake.slave, termios.TCSANOW, raw)
    before_mode = termios.tcgetattr(fake.slave)
    try:
        p = Prompt(("y", "→"), {"→": "next"}, *fake.streams())
        os.write(fake.master, b"\x1b[")
        before = p.read(wait=0.05)
        os.write(fake.master, b"Cy")
        arrow, yes = p.read(wait=1), p.read(wait=1)
        os.write(fake.master, b"\x1b[5~y")
        ignored = p.read(wait=1)
        restored = termios.tcgetattr(fake.slave) == before_mode
    finally:
        termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
        fake.close()
    t.check("split arrow survives timeout and preserves the next key", (before, arrow, yes) == (None, "→", "y"),
            repr((before, arrow, yes)))
    t.check("unknown escape does not become a key", ignored == "y", repr(ignored))
    t.check("terminal mode restored", restored)


def raw_pty() -> tuple[FakeTerminal, list[int | list[int | bytes]]]:
    """A fake terminal whose slave is in the mode Prompt reads in, and the mode it had."""
    fake = FakeTerminal({})
    saved = termios.tcgetattr(fake.slave)
    raw = termios.tcgetattr(fake.slave)
    raw[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
    termios.tcsetattr(fake.slave, termios.TCSANOW, raw)
    return fake, saved


def read_within(fd: int, n: int, wait: float = 1.0) -> bytes:
    """Up to N bytes of FD, b"" when none came within WAIT seconds: a
    test's read of a pty fails on input that never comes, never waits for
    it. A read in a worker thread is bounded by its join and a Ctrl-C."""
    return os.read(fd, n) if select.select([fd], [], [], wait)[0] else b""


def t_prompt_keys(t: T) -> None:
    fake, saved = raw_pty()
    got: list[str | None] = []
    try:
        p = Prompt((KEY_ESC, KEY_RETURN, KEY_PGUP, KEY_PGDN, KEY_HOME, KEY_END, "↑", "C"),
                   {KEY_RETURN: "keep", KEY_PGUP: "page up", KEY_PGDN: "page down", KEY_HOME: "first",
                    KEY_END: "last", "↑": "up", "C": "plain C"}, *fake.streams())
        os.write(fake.master, b"\x1b")
        got.append(p.read(wait=1))
        os.write(fake.master, b"\x1b[AC\r\x1b[5~\x1b[6~\x1b[H\x1b[F\x1bOH\x1b[4~")
        got += [p.read(wait=1) for _ in range(9)]
        os.write(fake.master, b"\x04")
        try:
            p.read(wait=1)
            eof = False
        except EOFError:
            eof = True
    finally:
        termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
        shown = fake.close().decode("utf-8")
    t.check("Esc alone is the Esc key", got[0] == KEY_ESC, repr(got[:1]))
    t.check("an arrow sent at once stays an arrow, not Esc and text", got[1:3] == ["↑", "C"], repr(got[1:3]))
    t.check("Return, PgUp, PgDn, Home, End in their spellings",
            got[3:] == [KEY_RETURN, KEY_PGUP, KEY_PGDN, KEY_HOME, KEY_END, KEY_HOME, KEY_END], repr(got[3:]))
    t.check("Ctrl-D raises EOFError", eof)
    t.check("Esc drawn with its shared label", "[⎋] back" in shown and "[↩] keep" in shown, repr(shown[:80]))


def t_prompt_pipe(t: T) -> None:
    out = io.StringIO()
    rejected: list[str] = []
    p = Prompt(("y", KEY_RETURN, KEY_ESC, "Q"), {KEY_RETURN: "keep"}, io.StringIO("yes\n\nxz\n\x1b\nQ"), out)
    p.discard()
    got = [p.read(refused=rejected.append) for _ in range(4)]
    try:
        p.read()
        eof = False
    except EOFError:
        eof = True
    t.check("a line's first character; an empty line Return; ESC Esc; a last line without newline",
            got == ["y", KEY_RETURN, KEY_ESC, "Q"], repr(got))
    t.check("an unoffered line refused, discard keeps the lines", rejected == ["x"], repr(rejected))
    t.check("the end of the input raises EOFError", eof)
    t.check("the line is drawn for each read", out.getvalue().count("[y]es") == 5, repr(out.getvalue()))
    r, w = os.pipe()
    try:
        os.write(w, b"Q\n")
        os.close(w)
        with open(r, encoding="utf-8", closefd=False) as piped:
            from_pipe = Prompt(("Q",), None, piped, io.StringIO()).read()
    finally:
        os.close(r)
    t.check("a pipe read the same way", from_pipe == "Q", repr(from_pipe))


def t_prompt_streams(t: T) -> None:
    was = sys.stdin, sys.stdout
    try:
        p = Prompt(("y", "n"))                       # sys.stdin and sys.stdout as they are when it reads
        sys.stdin, sys.stdout = io.StringIO("n\n"), io.StringIO()
        print("delete the 3 copies?", end=" ")
        got = p.read()
        shown = sys.stdout.getvalue()
    finally:
        sys.stdin, sys.stdout = was
    t.check("keys from the sys.stdin a test put in place", got == "n", repr(got))
    t.check("the key line after the tool's own text on the same stream",
            shown == "delete the 3 copies? [y]es [n]o: ", repr(shown))


def t_prompt_groups(t: T) -> None:
    alike, letters = io.StringIO(), io.StringIO()
    Prompt(("B", "D", "E", "1", "2", "3", "s"), {"B": "folder", "D": "folder", "E": "folder", "1": "as similar",
           "2": "as similar", "3": "as similar"}, stdout=alike, width=100).draw()
    look = "abcdefghijklmnopqrstuvwxyz123456789"
    Prompt(tuple(look), dict.fromkeys(look, "Quick Look"), stdout=letters, width=100, submenu=True).draw()
    t.check("one label for keys apart and for a range",
            alike.getvalue() == "[B D E] folder [1-3] as similar [s]kip: ", repr(alike.getvalue()))
    t.check("letters and digits as two ranges", letters.getvalue() == "[a-z 1-9] Quick Look [⎋] back: ",
            repr(letters.getvalue()))
    try:
        Prompt(("1", "2"), {"1": "x", "2": "x"}, mark={"1": "!"})
        t.check("a mark on a grouped key refused", False)
    except ValueError:
        pass


def t_prompt_indent(t: T) -> None:
    out = io.StringIO()
    Prompt(("y", "n", "s", "u", "Q"), stdout=out, width=16, indent=4).draw()
    t.check("broken between keys, each row after the first indented, none wider than the width",
            out.getvalue() == "[y]es [n]o\n    [s]kip\n    [u]ndo\n    [Q] cancel: ", repr(out.getvalue()))


def t_prompt_quit(t: T) -> None:
    # the user's decision (2026-12-08): q applies and quits, Q cancels -- 'are you sure' when typed work would be
    # lost -- and C is no key; the real case: my-mail's '[y]es [d]iff [C] cancel' becomes '[y]es [d]iff [Q] cancel'
    out = io.StringIO()
    Prompt(("y", "d", "Q"), {"d": "diff"}, stdout=out).draw()
    t.check("my-mail's line: [Q] cancel, no C", out.getvalue() == "[y]es [d]iff [Q] cancel: ", repr(out.getvalue()))
    out = io.StringIO()
    Prompt(("q", "Q"), stdout=out).draw()
    t.check("q quits, Q cancels: their shared labels", out.getvalue() == "[q]uit [Q] cancel: ", repr(out.getvalue()))
    try:
        Prompt(("y", "C"))
        t.check("C is no house key: offered without a label it is refused", False)
    except ValueError:
        pass
    typed = ["an answer"]                       # what the tool holds that Q would throw away
    out = io.StringIO()
    p = Prompt(("y", "q", "Q"), None, io.StringIO("Q\nn\nQ\ny\n"), out, discards=lambda: len(typed))
    first = p.read()
    t.check("Q after a typed answer asks 'are you sure'; n goes on, y quits with Q",
            first == "Q" and out.getvalue().count("Are you sure that you want to discard 1 change and quit? ") == 2,
            repr((first, out.getvalue())))
    t.check("after n the key line is drawn again", out.getvalue().count("[y]es [q]uit [Q] cancel: ") == 2,
            repr(out.getvalue()))
    typed.clear()
    out = io.StringIO()
    p = Prompt(("y", "q", "Q"), None, io.StringIO("Q\nq\n"), out, discards=lambda: len(typed))
    got = (p.read(), p.read())
    t.check("nothing typed: Q quits at once, unasked; q is quit", got == ("Q", "q") and "Are you sure" not in
            out.getvalue(), repr((got, out.getvalue())))


def t_prompt_back(t: T) -> None:
    # b is a shared key ([b]ack, send back): offered with no caller label, a different label refused, an identical
    # label accepted without grouping it with a caller key
    out = io.StringIO()
    Prompt(("o", "w", "b", "?"), stdout=out).draw()
    t.check("b drawn from the shared table as [b]ack", out.getvalue() == "[o]k [w]rite [b]ack [?] unclear: ",
            repr(out.getvalue()))
    out = io.StringIO()
    Prompt(("b", "B"), {"b": "back", "B": "back"}, stdout=out).draw()
    t.check("identical label on a house key accepted and stays its own key",
            out.getvalue() == "[b]ack [B] back: ", repr(out.getvalue()))
    for keys, labels in ((("b",), {"b": "other"}), (("y",), {"b": "back"})):
        try:
            Prompt(keys, labels)
            t.check("override or unoffered b refused", False, repr((keys, labels)))
        except ValueError:
            pass


def t_prompt_no_key(t: T) -> None:
    # py/my-rollout 0ffb75d003 (py/my-ai J): its step prompt told "'y' is no key here -- [o]k does it" itself; my-ai's
    # walk said "'y' is no key here" once, naming no key -- one owner now: Prompt tells it, every time, no bell
    out = io.StringIO()
    p = Prompt(("o", "w", "s", "@", "b", "?", KEY_RETURN), {KEY_RETURN: "done"}, io.StringIO("y\nn\nx\ny\no\n"),
               out, quiet=(KEY_RETURN,), lead="    > ")
    got = p.read()
    line = "    > [o]k [w]rite [s]kip [@] later or agent [b]ack [?] unclear: "
    t.check("the step prompt: y and n name the key that does their work, x none, each time; then o",
            got == "o" and out.getvalue() == (
                f"{line}y\n    > 'y' is no key here -- [o]k does it\n{line}n\n    > 'n' is no key here -- [b]ack does it\n"
                f"{line}x\n    > 'x' is no key here\n{line}y\n    > 'y' is no key here -- [o]k does it\n{line}"),
            repr((got, out.getvalue())))
    out = io.StringIO()
    p = Prompt(("s", "b"), None, io.StringIO("y\n\x01\nb\n"), out)
    got = p.read()
    t.check("o not offered: y names none; an unprintable key not echoed, told by its repr; no bell",
            got == "b" and out.getvalue() == "[s]kip [b]ack: y\n    > 'y' is no key here\n[s]kip [b]ack: \n"
            "    > '\\x01' is no key here\n[s]kip [b]ack: ", repr((got, out.getvalue())))
    out = io.StringIO()
    Prompt(("o", "s"), stdout=out, width=20, indent=6, lead="    > ").draw()
    t.check("lead counts in the first row's width", out.getvalue() == "    > [o]k [s]kip: ", repr(out.getvalue()))
    out = io.StringIO()
    Prompt(("o", "s", "b"), stdout=out, width=20, indent=6, lead="    > ").draw()
    t.check("lead too wide with the keys: they wrap", out.getvalue() == "    > [o]k [s]kip\n      [b]ack: ",
            repr(out.getvalue()))
    try:
        Prompt(("o",), lead="\x1b[2m")
        t.check("an unprintable lead refused", False)
    except ValueError:
        pass


def t_prompt_write(t: T) -> None:
    # the user, 2026-12-08, of my-rollout's step prompt: 'please ensure that we always also have a w[rite] that opens
    # an editor (or my-term editor) please!' -- every prompt that takes words offers w by write=, no code of its own
    out = io.StringIO()
    p = Prompt(("y", "n"), None, io.StringIO("w   my note\nw\ny\n"), out, write=Write("a note on #7", t.tmp))
    got = (p.read(), p.written, p.read(), p.written)
    t.check("write=: [w]rite drawn with its shared label", out.getvalue().startswith("[y]es [n]o [w]rite: "),
            repr(out.getvalue()))
    t.check("w returns the rest of its line as the text; a bare w writes nothing, the next answer is read",
            got == ("w", Edited("my note", ()), "y", None), repr(got))
    refused: list[str] = []
    out = io.StringIO()
    p = Prompt(("y", "n"), None, io.StringIO("w my note\ny\n"), out)
    key = p.read(refused=refused.append)
    t.check("no write=: no [w]rite, w refused", key == "y" and refused == ["w"] and "[w]" not in out.getvalue(),
            repr((key, refused, out.getvalue())))
    try:
        Prompt(("y",), {"w": "words"}, write=Write("x", t.tmp), submenu=True)
        t.check("write= keeps w's shared label, even in a submenu", False)
    except ValueError:
        pass
    script = os.path.join(t.tmp, "editor.sh")
    with open(script, "w") as fh:
        fh.write('printf "my answer\\n" >> "$1"\n')
    fake, saved = raw_pty()
    try:
        before = termios.tcgetattr(fake.slave)
        p = Prompt(("y", "n"), None, *fake.streams(), write=Write("an answer", t.tmp, editor=f"sh {script}"))
        os.write(fake.master, b"w")
        key = p.read(wait=1)
        mode = termios.tcgetattr(fake.slave)
    finally:
        termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
        fake.close()
    t.check("a terminal: w opens the editor, its text in written", key == "w"
            and p.written == Edited("my answer", ()), repr((key, p.written)))
    t.check("a terminal: its mode as before the read", mode == before, repr(mode))


def t_prompt_write_again(t: T) -> None:
    # the real case: py/my-ai's walk says '[w]rite (press w again to see / change your answer)' -- w again must open
    # on that answer, with its image, not on an empty page
    img = os.path.join(t.tmp, "shot.png")
    with open(img, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n")
    seen = os.path.join(t.tmp, "seen.md")
    script = os.path.join(t.tmp, "look.sh")
    with open(script, "w") as fh:
        fh.write(f'cat "$1" > "{seen}"\n')
    p = Prompt(("y", "n"), None, io.StringIO(""), io.StringIO(),
               write=Write("an answer", t.tmp, editor=f"sh {script}", text="see [image 1]", images=(img,)))
    wrote = p._write(None)   # pyright: ignore[reportPrivateUsage] -- w's own path, no terminal to press it on
    with open(seen, encoding="utf-8") as fh:
        page = fh.read()
    t.check("w again: the editor opens on the answer and its image, kept unchanged when saved as is",
            wrote and p.written == Edited("see [image 1]", (img,)) and f"[image 1]: {img}" in page
            and page.rstrip("\n").endswith("see [image 1]"), repr((wrote, p.written, page)))
    p = Prompt(("y", "n"), None, io.StringIO(""), io.StringIO(), write=Write("an answer", t.tmp, editor=f"sh {script}"))
    wrote = p._write(None)   # pyright: ignore[reportPrivateUsage]
    t.check("no text given: the editor opens empty and nothing is written", not wrote and p.written is None,
            repr((wrote, p.written)))


def t_prompt_write_own(t: T) -> None:
    fake, saved = raw_pty()
    fcntl.ioctl(fake.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    got: list[object] = []
    p = Prompt(("y", "n"), None, *fake.streams(), write=Write("an answer", os.path.join(t.tmp, "keep")))

    def run() -> None:
        try:
            got.extend([p.read(), p.written, p.read()])
        except (Exception, KeyboardInterrupt) as e:     # noqa: BLE001 -- the test reads what it raised
            got.append(e)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    for part in (b"w", b"hello", b"\x13", b"w", b"\x1b", b"ZQ", b"y"):
        time.sleep(0.15)
        os.write(fake.master, part)
    worker.join(5)
    if worker.is_alive():
        os.write(fake.master, b"\x03")
        worker.join(5)
    termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
    fake.close()
    t.check("my own editor: w, hello, Ctrl+S gives w and the text; w thrown away (ZQ) reads on, y",
            got == ["w", Edited("hello", ()), "y"], repr(got))


def t_prompt_submenu(t: T) -> None:
    fake, saved = raw_pty()
    try:
        p = Prompt(("f", "c", "y", "n"), {"f": "folder", "c": "country", "y": "type", "n": "name"},
                   *fake.streams(), submenu=True)
        os.write(fake.master, b"Qn")
        name = p.read(wait=1)
        os.write(fake.master, b"\x1b")
        back = p.read(wait=1)
    finally:
        termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
        shown = fake.close().decode("utf-8")
    t.check("own labels on house letters, Esc offered as back",
            shown.startswith("[f]older [c]ountry [y] type [n]ame [⎋] back: "), repr(shown[:60]))
    t.check("a house key not listed is refused; Esc returns", (name, back) == ("n", KEY_ESC), repr((name, back)))
    try:
        Prompt(("c",), {"c": "country"})
        t.check("own label on a house key outside a submenu refused", False)
    except ValueError:
        pass


def t_typed_ahead(t: T) -> None:
    fake = FakeTerminal({DSR: [b"\x1b[5;1R"]})
    saved = termios.tcgetattr(fake.slave)
    try:
        TYPED_AHEAD.clear()
        os.write(fake.master, b"\x1b[")
        time.sleep(0.05)
        at = cursor(fake.slave, fake.slave)
        os.write(fake.master, b"C")
        p = Prompt(("→", "C"), {"→": "next", "C": "plain C"}, *fake.streams())
        key = p.read(wait=1)
    finally:
        termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
        TYPED_AHEAD.clear()
        fake.close()
    t.check("the cursor still read", at == (5, 1), repr(at))
    t.check("an arrow cut by the reply is still the arrow, not a plain C", key == "→", repr(key))


def t_unanswered(t: T) -> None:
    # the real case (my-rollout run logs, December 2026): XTVERSION and OSC 10 were read, the cursor reports and
    # DA1 came after ask() had ended, in front of the next answer: '> ^[[9;1R^[[9;3R^[[?64;1;2;4;6;17;18;21;22;52cgo'
    named, da1 = b"\x1bP>|iTerm2 3.7.9\x1b\\", b"\x1b[?64;1;2c"
    fake = FakeTerminal({DA1: [da1, da1, da1]}, late=1.0)
    real = os.read
    UNANSWERED.clear()
    try:
        os.write(fake.master, named + b"n")
        whole = ask(XTVERSION + DA1, DA1_ANSWER, fake.slave, fake.slave, wait=0.1)
        waited_on = list(UNANSWERED)
        os.write(fake.master, b"n")
        ask(DA1, DA1_ANSWER, fake.slave, fake.slave, wait=0.1)
        late = list(UNANSWERED)
        UNANSWERED.clear()
        ask(DA1, DA1_ANSWER, fake.slave, fake.slave, wait=5.0)
        answered = list(UNANSWERED)
        os.write(fake.master, b"x")
        os.read = lambda fd, n, /: b"" if fd == fake.slave else real(fd, n)
        ask(DSR, DSR_ANSWER, fake.slave, fake.slave, wait=5.0)
        empty = list(UNANSWERED)
    finally:
        os.read = real
        UNANSWERED.clear()
        TYPED_AHEAD.clear()
        fake.close()
    t.check("a terminal that began to answer is waited for: its late DA1 read, no record",
            (whole, waited_on) == (named + da1, []), repr((whole, waited_on)))
    t.check("an answer after the wait: time up, the seconds, the replies that came and nothing typed",
            [(u.why, u.replies) for u in late] == [("time up", b"")] and 0.1 <= late[0].waited < 1.0, repr(late))
    said = Unanswered(2.004, "time up", b"\x1b[9;1R").said()
    t.check("said in a line", said == r"the terminal's answer missing after 2.00 s (time up); came: b'\x1b[9;1R'", said)
    t.check("an answer in time leaves no record", not answered, repr(answered))
    t.check("an empty read: named so, at once", [u.why for u in empty] == ["empty read"] and empty[0].waited < 2,
            repr(empty))


def left_unread(fd: int, wait: float) -> bytes:
    """What the next reader of the terminal FD gets within WAIT seconds, a line not ended too, as a shell reads."""
    with _unechoed(fd, lines=False):
        return read_within(fd, 1000, wait)


def t_owed(t: T) -> None:
    # the real case (my-rollout, December 2026): the run's last act asks the terminal, the answer comes after the
    # wait and the run's end, and the shell's prompt holds it: "^[[41;3R#"
    da1 = b"\x1b[?64;1;2;4;6;17;18;21;22;52c"
    here = os.path.dirname(os.path.realpath(__file__))
    asks = f"import sys; sys.path.insert(0, {here!r}); import my_term as m; m.ask(m.DA1, m.DA1_ANSWER, wait=0.1)"
    for how, end in (("ended", ""), ("ended by an error", "; raise SystemExit(3)"),
                     ("replaced by another program after settle()",
                      "; import os; m.settle(0); os.execv('/usr/bin/true', ['true'])")):
        fake = FakeTerminal({DA1: [da1]}, late=0.7)
        subprocess.run([sys.executable, "-I", "-S", "-c", asks + end], stdin=fake.slave, stdout=fake.slave,
                       timeout=60, check=False)
        left = left_unread(fake.slave, 1.0)
        seen = fake.close()
        t.check(f"a tool {how} before the answer came: nothing of it left to the next reader, nor echoed",
                left == b"" and b"^[" not in seen and DA1 in seen, repr((left, seen)))
    fake = FakeTerminal({DA1: [da1, b"\x1b[?2c"]}, late=0.7)
    try:
        ask(DA1, DA1_ANSWER, fake.slave, fake.slave, wait=0.1)
        os.write(fake.master, b"y")
        second = ask(DA1, DA1_ANSWER, fake.slave, fake.slave, wait=5.0)
        kept = bytes(TYPED_AHEAD)
        TYPED_AHEAD.clear()
        OWED[fake.slave] = Owed(DA1_ANSWER, time.monotonic() + 5.0, os.getpid())
        timer = threading.Timer(0.6, os.write, (fake.master, da1))
        timer.start()
        drop_pending(fake.slave)
        timer.join()
        dropped = left_unread(fake.slave, 0.2)
        OWED[fake.slave] = Owed(DA1_ANSWER, time.monotonic() + 0.3, os.getpid())
        start = time.monotonic()
        settle(fake.slave)
        silent = time.monotonic() - start
        OWED[fake.slave] = Owed(DA1_ANSWER, time.monotonic() - 1.0, os.getpid())
        os.write(fake.master, da1)
        time.sleep(0.1)
        settle(fake.slave)
        after_end = left_unread(fake.slave, 0.2)
        owed = dict(OWED)
        OWED[fake.slave] = Owed(DA1_ANSWER, time.monotonic() + 5.0, os.getpid() + 1)
        start = time.monotonic()
        settle(fake.slave)
        forked = time.monotonic() - start
    finally:
        OWED.clear()
        UNANSWERED.clear()
        TYPED_AHEAD.clear()
        fake.close()
    t.check("the next question gets its own answer, not the late one of the question before; a key typed is kept",
            (second, kept) == (b"\x1b[?2c", b"y"), repr((second, kept)))
    t.check("drop_pending() waits for an answer still owed", dropped == b"", repr(dropped))
    t.check("a terminal that never answers is given up at its time", 0.3 <= silent < 3, repr(silent))
    t.check("an answer already there after that time is read all the same", after_end == b"", repr(after_end))
    t.check("nothing is owed any more", not owed, repr(owed))
    t.check("a fork owes nothing of what its parent asked", forked < 3, repr(forked))


def t_drop_pending(t: T) -> None:
    replies = b"\x1b[9;1R\x1b[9;3R\x1b[?64;1;2;4;6;17;18;21;22;52c"
    fake = FakeTerminal({})
    before = termios.tcgetattr(fake.slave)              # echo and whole lines, as a tool's readline() has it

    def after(drop: Callable[[], None], sent: bytes) -> None:
        """DROP run, SENT coming 50 ms into its wait -- after it, when it never
        waits: by the wait itself, no clock beside it (a loaded machine's timer came late)."""
        due, real = [sent], time.sleep

        def wait(seconds: float) -> None:
            real(0.05)
            while due:
                os.write(fake.master, due.pop())
            real(max(seconds - 0.05, 0.0))

        time.sleep = wait
        try:
            drop()
        finally:
            time.sleep = real
        while due:
            os.write(fake.master, due.pop())
        real(0.05)

    try:
        TYPED_AHEAD[:] = b"y"
        os.write(fake.master, b"go\n")                  # typed while the step before ran
        after(lambda: drop_pending(fake.slave), replies)
        kept = bytes(TYPED_AHEAD)
        restored = termios.tcgetattr(fake.slave) == before
        os.write(fake.master, b"no\n")
        line = read_within(fake.slave, 100)
        prompt = Prompt(("y",), None, *fake.streams())
        after(prompt.discard, b"y")
        key = prompt.read(wait=0.05)
    finally:
        TYPED_AHEAD.clear()
        seen = fake.close()
    t.check("replies 50 ms into the wait, and a line typed before, never reach the answer", line == b"no\n", repr(line))
    t.check("nor are the replies echoed", b"^[" not in seen, repr(seen))
    t.check("what ask() kept typed ahead is dropped", not kept, repr(kept))
    t.check("the terminal's mode put back", restored)
    t.check("Prompt.discard() waits the same", key is None, repr(key))
    r, w = os.pipe()
    try:
        TYPED_AHEAD[:] = b"y"
        os.write(w, b"go\n")
        start = time.monotonic()
        drop_pending(r, 5.0)
        took = time.monotonic() - start
        piped, kept = read_within(r, 100), bytes(TYPED_AHEAD)
    finally:
        TYPED_AHEAD.clear()
        os.close(r)
        os.close(w)
    t.check("a pipe keeps its lines, no wait", (piped, kept) == (b"go\n", b"y") and took < 1, repr((piped, kept, took)))


PICTURE_ANSWER: Final = b"\x1b_Gi=0;OK\x1b\\"     # iTerm2's answer to a picture, the real case


def t_prompt_space(t: T) -> None:
    # py/my-ai's walk: '[space] next page' while lines are left, v its pager; without the label space is v
    def drawn(keys: Sequence[str], labels: Mapping[str, str], chosen: str = "") -> str:
        out = io.StringIO()
        Prompt(keys, labels, stdout=out, width=80, chosen=chosen).draw()
        return out.getvalue()

    page = {" ": "next page"}
    t.check("a caller's space beside v: drawn by its name, v without its (space)",
            drawn(("o", "v", " "), page) == "[o]k [v]iew [space] next page: ", repr(drawn(("o", "v", " "), page)))
    t.check("no label for space: v's second key", drawn(("o", "v"), {}) == "[o]k [v]iew (space): ",
            repr(drawn(("o", "v"), {})))
    t.check("chosen: its name green", drawn((" ",), page, " ") == f"[{paint('space', 'green')}] next page: ",
            repr(drawn((" ",), page, " ")))
    t.check("in a group: its name", drawn((" ", "→"), {" ": "next", "→": "next"}) == "[space →] next: ",
            repr(drawn((" ", "→"), {" ": "next", "→": "next"})))
    own, view = (Prompt(keys, labels, io.StringIO(" \n"), io.StringIO()).read()
                 for keys, labels in ((("v", " "), page), (("v",), {})))
    t.check("space returned as itself with a label, as v without", (own, view) == (" ", "v"), repr((own, view)))
    try:
        Prompt(("v", " "))
        t.check("space offered without a label refused", False)
    except ValueError:
        pass


def t_prompt_fresh(t: T) -> None:
    # py/my-ai's walk: a key typed while a question is drawn must not answer it
    fake = FakeTerminal({})

    def mode() -> list[Any]:
        """The terminal's mode, but for PENDIN: the kernel's own note that a key still waits unread."""
        now = termios.tcgetattr(fake.slave)
        return [*now[:3], now[3] & ~termios.PENDIN, *now[4:]]

    before = mode()
    stdin, stdout = fake.streams()
    drain = termios.tcdrain
    order: list[str] = []

    class Typing(Prompt):
        """Keys come while the line is drawn (n), and once what was typed is dropped (o)."""

        def draw(self) -> None:
            super().draw()
            order.append("draw")
            os.write(fake.master, b"n")
            time.sleep(0.05)

        def discard(self) -> None:
            order.append("discard")
            super().discard()
            os.write(fake.master, b"o")

    def drained(fd: int) -> None:
        order.append("drain")
        drain(fd)

    def refuses(error: Exception) -> Callable[[int], None]:
        def call(_fd: int) -> None:
            raise error
        return call

    def ended(p: Prompt) -> str:
        """How P's fresh read ends: the key it returns, or the exception's name."""
        try:
            return repr(p.read(wait=1, fresh=True))
        except (EOFError, OSError, termios.error) as e:
            return type(e).__name__

    try:
        termios.tcdrain = drained
        p = Typing(("y", "n", "o"), None, stdin, stdout)
        TYPED_AHEAD[:] = b"y"                       # each of the three places a key typed before waits in
        p.pending.extend(b"\x1b[")
        os.write(fake.master, b"y")
        key, steps = p.read(wait=1, fresh=True), list(order)
        order.clear()
        kept = p.read(wait=1), list(order)          # not asked for: the key typed during draw() counts
        termios.tcflush(fake.slave, termios.TCIFLUSH)
        refused: list[str] = []
        for error in (termios.error(5, "Input/output error"), OSError(5, "Input/output error")):
            termios.tcdrain = refuses(error)
            refused.append(ended(p))
        termios.tcdrain = drain

        class Refused(Typing):
            def discard(self) -> None:
                raise termios.error(5, "Input/output error")
        refused.append(ended(Refused(("n", "o"), None, stdin, stdout)))
        after = mode()
    finally:
        termios.tcdrain = drain
        TYPED_AHEAD.clear()
        fake.close()
    t.check("only the key typed after the line was drawn and the rest dropped", key == "o", repr(key))
    t.check("drawn, drained, dropped, in that order", steps == ["draw", "drain", "discard"], repr(steps))
    t.check("without fresh a key typed while the line is drawn counts, as ever", kept == ("n", ["draw"]), repr(kept))
    t.check("a terminal that refuses to drain or to drop gives no key: EOFError", refused == ["EOFError"] * 3,
            repr(refused))
    t.check("the terminal's mode put back", after == before, f"{before!r} -> {after!r}")
    piped = Prompt(("y", "n"), None, io.StringIO("n\n"), io.StringIO()).read(fresh=True)
    t.check("input that is no terminal keeps its lines", piped == "n", repr(piped))


def t_prompt_fresh_gone(t: T) -> None:
    # the window closed while the question is drawn: the real refusal, whichever call meets it
    master, slave = os.openpty()

    class Closing(Prompt):
        def draw(self) -> None:
            os.close(master)

    try:
        with open(slave, encoding="utf-8", closefd=False) as stdin:
            try:
                got = repr(Closing(("y",), None, stdin, io.StringIO()).read(wait=1, fresh=True))
            except (EOFError, OSError, termios.error) as e:
                got = f"{type(e).__name__}: {e} (after {e.__context__!r})"
    finally:
        os.close(slave)
    t.check("a terminal gone while the line is drawn ends as the end of the input", got.startswith("EOFError"), got)


def t_picture_answer(t: T) -> None:
    # the real case: my-docs sort in iTerm2 beeped and took no Q or Ctrl-C -- iTerm2's answer to each picture,
    # arriving while the key line waited, was read as keys
    r, w = os.pipe()                    # nothing ever written: the terminal goes quiet after the answers
    stdin, out = os.fdopen(r, "r"), io.StringIO()
    try:
        p = Prompt(("y", "n", "Q"), None, stdin, out)

        def keys(typed: bytes) -> list[str | None]:
            """What the prompt makes of TYPED, byte by byte: a key, or None while nothing is complete."""
            TYPED_AHEAD[:] = typed
            got: list[str | None] = []
            while TYPED_AHEAD:
                key = p._key(p._byte(0) or b"")   # pyright: ignore[reportPrivateUsage] -- the reader alone, no pty
                got.append(None if key is None else key[0])
            return got

        got = [k for k in keys(PICTURE_ANSWER * 2 + b"y\x1b]11;rgb:0/0/0\x07n" + PICTURE_ANSWER + b"Q") if k is not None]
        t.check("prompt: answers dropped, the keys between them kept", got == ["y", "n", "Q"], repr(got))
        cut = keys(b"\x1b_Gi=0;O")
        t.check("prompt: an answer that stops coming is dropped", cut[-1] is None and not p.pending, repr((cut, p.pending)))
        try:
            keys(b"\x1b_Gi=0;OK\x03")
            t.check("prompt: Ctrl-C inside an answer interrupts", False)
        except KeyboardInterrupt:
            pass
        e = _Editor("note", t.tmp, "", (), "", stdin, out)

        def feed(text: str) -> list[Outcome | None]:
            return [e._feed(ch) for ch in text]   # pyright: ignore[reportPrivateUsage] -- the reader alone, no pty

        outcomes = feed((PICTURE_ANSWER + b"a" + PICTURE_ANSWER + b"b").decode("ascii"))
        t.check("editor: answers dropped, the text typed kept", e.lines == ["ab"] and not e.seq and
                not any(outcomes) and "\a" not in out.getvalue(), repr((e.lines, e.seq, outcomes)))
        try:
            feed("\x1b_Gi=0;OK\x03")
            t.check("editor: Ctrl-C inside an answer interrupts", False)
        except KeyboardInterrupt:
            pass
        feed(PASTE_START + "\x1b_x" + PASTE_END)
        t.check("editor: inside a paste, ESC _ is no answer: the paste still ends", e.paste is None and not e.seq,
                repr((e.paste, e.seq)))
        left = REPLY.sub(b"", b"y" + PICTURE_ANSWER + b"\x1b]11;rgb:0/0/0\x07\x1b[5;1Rn")
        t.check("ask(): the answers taken out of what was typed ahead", left == b"yn", repr(left))
    finally:
        TYPED_AHEAD.clear()
        stdin.close()
        os.close(w)


def t_wake(t: T) -> None:
    # the real case: my-pdf's view() waits for a key and for its pane's drawings (a pipe written by a thread) at once
    r, w = os.pipe()                    # stdin: a key is typed by writing here
    wake_r, wake_w = os.pipe()          # the caller's background work writes here
    stdin = os.fdopen(r, "r")
    try:
        TYPED_AHEAD.clear()
        p = Prompt(("y", "Q"), None, stdin, io.StringIO())

        def byte(wait: float | None, wake: int | None) -> bytes | None:
            return p._byte(wait, wake)   # pyright: ignore[reportPrivateUsage] -- the reader alone, no pty

        t.check("wake: nothing written, a timed wait ends with None", byte(0.05, wake_r) is None)
        writer = threading.Timer(0.05, os.write, (wake_w, b"drawn"))
        writer.start()
        start = time.monotonic()
        got = byte(2, wake_r)
        took = time.monotonic() - start
        writer.join()
        t.check("wake: written while the read waits, WOKE at once", got == WOKE and took < 1, repr((got, took)))
        t.check("wake: its bytes left for the caller", read_within(wake_r, 100) == b"drawn")
        os.write(wake_w, b"x")
        os.write(w, b"y")
        t.check("wake: a key typed wins over a wake", byte(0, wake_r) == b"y")
        t.check("wake: the wake still there after the key", byte(0, wake_r) == WOKE)
        TYPED_AHEAD[:] = b"Q"
        t.check("wake: typed ahead input comes before a wake", byte(0, wake_r) == b"Q")
        t.check("wake: no wake fd, a readable one is not looked at", byte(0, None) is None)
    finally:
        TYPED_AHEAD.clear()
        stdin.close()
        for fd in (w, wake_r, wake_w):
            os.close(fd)


def t_prompt_wake(t: T) -> None:
    fake = FakeTerminal({})
    wake_r, wake_w = os.pipe()
    try:
        TYPED_AHEAD.clear()
        p = Prompt(("y", "Q"), None, *fake.streams())
        writer = threading.Timer(0.05, os.write, (wake_w, b"drawn"))
        writer.start()
        key = p.read(wait=2, wake=wake_r)
        writer.join()
        t.check("read(wake=): a pipe written while read waits gives KEY_WAKE", key == KEY_WAKE, repr(key))
        os.write(fake.master, b"y")
        key = p.read(wait=2, draw=False, wake=wake_r)
        t.check("read(wake=): a key typed wins over the unread wake", key == "y", repr(key))
        t.check("read(wake=): the wake's bytes left for the caller", read_within(wake_r, 100) == b"drawn")
    finally:
        TYPED_AHEAD.clear()
        os.close(wake_r)
        os.close(wake_w)
        fake.close()


def t_clear_images(t: T) -> None:
    r, w = os.pipe()
    try:
        direct = clear_images(Terminal("iterm2", "iTerm2", False, False, True), w)
        tmux = clear_images(Terminal("iterm2", "iTerm2", True, True, True), w)
        other = clear_images(Terminal("other", "", False, False, True), w)
        os.close(w)
        w = -1
        with os.fdopen(r, "rb") as f:
            r = -1
            got = f.read()
    finally:
        for fd in (r, w):
            if fd >= 0:
                os.close(fd)
    t.check("drawn: True; a terminal that draws none: False", (direct, tmux, other) == (True, True, False),
            repr((direct, tmux, other)))
    t.check("kitty's delete of every picture, no answer asked; inside tmux through passthrough",
            got == (KITTY_CLEAR + passthrough(KITTY_CLEAR)).encode("ascii"), repr(got))
    t.check("the delete: a=d,d=A,q=2", KITTY_CLEAR == "\x1b_Ga=d,d=A,q=2\x1b\\", repr(KITTY_CLEAR))


def t_widen(t: T) -> None:
    fake = FakeTerminal({})
    size = struct.pack("HHHH", 24, 80, 0, 0)
    fcntl.ioctl(fake.slave, termios.TIOCSWINSZ, size)
    direct = Terminal("iterm2", "iTerm2", False, False, True)
    try:
        def obey() -> None:
            end = time.monotonic() + 1
            while b"\x1b[8;;100t" not in fake.seen and time.monotonic() < end:
                time.sleep(0.01)
            fcntl.ioctl(fake.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 100, 0, 0))
        helper = threading.Thread(target=obey)
        helper.start()
        widened = widen(direct, 100, fake.slave)
        helper.join()
        before = len(fake.seen)
        wide = widen(direct, 90, fake.slave)
        time.sleep(0.05)
        asked_again = len(fake.seen) != before
        stubborn = widen(direct, 120, fake.slave, wait=0.1)
        no_pass = widen(Terminal("iterm2", "iTerm2", True, False, True), 130, fake.slave, wait=0.1)
        widths: list[Sequence[str]] = []

        def tmux(words: Sequence[str]) -> str:
            widths.append(words)
            return "150\t100\n"
        in_tmux = widen(Terminal("iterm2", "iTerm2", True, True, True), 140, fake.slave, run=tmux, wait=0.1)
    finally:
        seen = fake.close()
    t.check("a terminal that obeys: True at the new width", widened, repr(seen[-40:]))
    t.check("wide enough already: True, nothing asked", wide and not asked_again)
    t.check("a terminal that does not obey: False", not stubborn)
    t.check("tmux without passthrough: False, nothing sent", not no_pass and b"130t" not in seen)
    t.check("inside tmux: the window widened by what the pane lacks, through passthrough",
            not in_tmux and passthrough("\x1b[8;;190t").encode() in seen
            and widths == [["tmux", "display-message", "-p", TMUX_WIDTHS]], repr((widths, seen[-40:])))


def frames(seen: bytes) -> list[str]:
    """What a busy line drew, one frame each: its \\r-separated parts, SGR and erase removed."""
    text = re.sub(r"\x1b\[[0-9;]*[mK]", "", seen.decode("utf-8", "replace"))
    return [f for f in text.split("\r") if f]


def t_busy_scanner(t: T) -> None:
    got = [scanner(k, dim=False) for k in (0, 3, 7, 8, 10, 14)]
    t.check("the head runs right with its tail behind, turns, runs back",
            got == ["█       ", "░▒▓█    ", "       █", "      █▓", "    █▓▒░", "█       "], repr(got))
    t.check("the tail dim", scanner(3).startswith("\x1b[2m░\x1b[22m"), repr(scanner(3)))


def t_busy_terminal(t: T) -> None:
    fake = FakeTerminal({})
    fcntl.ioctl(fake.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 30, 0, 0))
    _, out = fake.streams()
    try:
        with Busy("sending your 1 answer to the server", out) as b:
            time.sleep(0.3)
            b.say("a note")
            b.start -= 5
            time.sleep(0.2)
            b.done("#45 sent [rc 0]")
        Busy("waiting", out).say("x")                 # no thread to draw it again: say itself does
    finally:
        seen = fake.close()
    drawn = frames(seen)
    moving = [f for f in drawn if "[" in f and "█" in f]
    t.check("the line redrawn in place, the scanner moving", len(moving) >= 4 and len(set(moving)) >= 3,
            repr(drawn[:6]))
    t.check("no frame wider than the window less one", all(cells(f.rstrip("\n")) <= 29 for f in moving),
            repr([f for f in moving if cells(f) > 29][:2]))
    t.check("the text cut to fit", any(f.startswith("sending your 1 a…  [") for f in moving), repr(moving[:2]))
    t.check("the seconds once past the first", any(f.endswith("  5s") for f in moving), repr(moving[-2:]))
    t.check("say: its line above, the busy line again below", "\r\x1b[Ka note\r\n\r" in seen.decode(), repr(seen[-200:]))
    t.check("the result line with the time it took, in place of the busy one",
            "\r\x1b[K#45 sent [rc 0], 5s\r\n".encode() in seen, repr(seen[-60:]))
    t.check("say draws the busy line again itself", "\r\x1b[Kx\r\n\rwaiting  [".encode() in seen, repr(seen[-60:]))


def t_frame(t: T) -> None:
    fake = FakeTerminal({})
    _, out = fake.streams()
    try:
        with Frame(out) as f:
            f.clear()
            out.write("view 1")
            f.clear()
            out.write("view 2")
            f.leave()
            out.write("stays")
            f.leave()
        try:
            with Frame(out) as f:
                f.clear()
                raise KeyboardInterrupt
        except KeyboardInterrupt:
            pass
    finally:
        seen = fake.close().decode()
    first = seen[:seen.find("stays") + 5]
    t.check("entered, each view on a cleared screen, left once before what stays",
            first == f"{FRAME_ON}{FRAME_CLEAR}view 1{FRAME_CLEAR}view 2{FRAME_OFF}stays", repr(first))
    t.check("Ctrl-C in the block: the frame left all the same",
            seen[len(first):] == f"{FRAME_ON}{FRAME_CLEAR}{FRAME_OFF}", repr(seen[len(first):]))
    pipe = io.StringIO()
    with Frame(pipe) as f:
        f.clear()
        pipe.write("a view")
    t.check("not a terminal: no escape codes", pipe.getvalue() == "a view", repr(pipe.getvalue()))


class _TtyText(io.StringIO):
    """Text kept in memory that says it is a terminal: escape codes checked with no pty."""
    def isatty(self) -> bool:
        return True


def t_frame_leave_erases(t: T) -> None:
    # the real case: a terminal that restores the cursor at ESC[?1049l but keeps the frame's rows
    # showed '... queued]nymore"' -- what came after leave() over the tail of the last view's row
    out = _TtyText()
    with Frame(out) as f:
        out.write("a long row of the last view")
        f.leave()
        out.write("short")
    t.check("left: erased below the restored cursor before what stays",
            out.getvalue().endswith("a long row of the last view\x1b[?1049l\x1b[Jshort"), repr(out.getvalue()))


def t_frame_nested(t: T) -> None:
    out = _TtyText()
    with Frame(out) as outer:
        outer.clear()
        out.write("outer")
        with Frame(out) as inner:
            inner.clear()
            out.write("inner")
        out.write("still-outer")
    out.write("normal")
    got = out.getvalue()
    t.check("nested Frame shares the outer alternate screen: one enter at the start, one leave at the end",
            got.count(FRAME_ON) == 1 and got.count(FRAME_OFF) == 1
            and got.startswith(f"{FRAME_ON}{FRAME_CLEAR}outer{FRAME_CLEAR}innerstill-outer{FRAME_OFF}normal"),
            repr(got))


def t_busy_not_a_terminal(t: T) -> None:
    out = io.StringIO()
    with Busy("sending", out) as b:
        b.say("a note")
        b.done("#45 sent [rc 0]")
    plain = io.StringIO()
    with Busy("rebuilding the index", plain):
        pass
    t.check("nothing moves; say's line and the result line", out.getvalue() == "a note\n#45 sent [rc 0], 0s\n",
            repr(out.getvalue()))
    t.check("without done(): the text, done", plain.getvalue() == "rebuilding the index -- done, 0s\n",
            repr(plain.getvalue()))


def t_busy_raises(t: T) -> None:
    out = io.StringIO()
    try:
        with Busy("sending", out):
            raise KeyboardInterrupt
    except KeyboardInterrupt:
        interrupted = True
    else:
        interrupted = False
    fake = FakeTerminal({})
    _, tty = fake.streams()
    try:
        try:
            with Busy("sending", tty):
                time.sleep(0.1)
                raise ValueError("x")
        except ValueError:
            pass
    finally:
        seen = fake.close()
    t.check("Ctrl-C goes on, nothing printed where nothing moved", interrupted and out.getvalue() == "",
            repr(out.getvalue()))
    t.check("on a terminal the line cleared, no result line", seen.endswith(b"\r\x1b[K") and b"done" not in seen,
            repr(seen[-40:]))


def t_kind_of(t: T) -> None:
    t.check("iTerm2's answer", kind_of("iTerm2 3.7.7") == "iterm2")
    t.check("ShellFish's name", kind_of("Secure ShellFish 2026.35") == "shellfish")
    t.check("tmux answering for itself is no terminal of ours", kind_of("tmux 3.8") == "other")
    t.check("no answer", kind_of("") == "other")
    t.check("a name that merely holds 'iterm2' later", kind_of("xterm(iterm2)") == "other")


def t_detect_direct(t: T) -> None:
    fake = FakeTerminal({XTVERSION: [b"\x1bP>|iTerm2 3.7.7\x1b\\"], DA1: [b"\x1b[?62;4c"]})
    try:
        term = detect({}, fake.slave, fake.slave, run=lambda w: "")
    finally:
        fake.close()
    t.check("XTVERSION names iTerm2", term == Terminal("iterm2", "iTerm2 3.7.7", False, False, True), repr(term))
    t.check("drawn directly", term.draws())
    t.check("-V's line", term.said() == "terminal: iterm2 (XTVERSION 'iTerm2 3.7.7') -- images drawn", term.said())


def t_detect_emoji_cells(t: T) -> None:
    warn = "⚠" + EMOJI_STYLE
    table = "| a | b |\n|---|---|\n| " + warn + " | x |\n| ✅ | long |\n"

    def measured(at: Sequence[bytes]) -> tuple[Terminal, bytes, int, tuple[str, ...]]:
        fake = FakeTerminal({XTVERSION: [b"\x1bP>|ShellFish 2026.36\x1b\\"], DSR: list(at), DA1: [b"\x1b[?62;4c"]})
        try:
            term = detect({}, fake.slave, fake.slave, run=lambda w: "")
        finally:
            seen = fake.close()
        return term, seen, cells(warn), render(table, 40, False).lines

    try:
        one, seen, n, rows = measured([b"\x1b[5;10R", b"\x1b[5;11R"])
        t.check("the terminal moved 1 column for ⚠️: cells() counts it 1", (one.emoji_cells, n) == (1, 1),
                repr((one, n)))
        t.check("the table pads ⚠️ by that count: a space more than ✅ gets",
                len({cells(r.split("│")[0]) for r in rows if "│" in r}) == 1
                and any(warn + "  │" in r for r in rows) and any("✅ │" in r for r in rows), "\n".join(rows))
        t.check("said in -V's line", "⚠️ 1 cell)" in one.said(), one.said())
        t.check("⚠️ written between two cursor reports, then wiped", EMOJI_MEASURE in seen, repr(seen))
        two, _, n, _ = measured([b"\x1b[5;10R", b"\x1b[5;12R"])
        t.check("2 columns: counted 2, -V says nothing of it", (two.emoji_cells, n) == (2, 2)
                and "⚠️" not in two.said(), repr((two, n)))
        measured([b"\x1b[5;10R", b"\x1b[5;11R"])
        wrapped, _, n, _ = measured([b"\x1b[5;80R", b"\x1b[6;3R"])
        t.check("the line wrapped: not measured, 2 again", (wrapped.emoji_cells, n) == (2, 2), repr((wrapped, n)))
        measured([b"\x1b[5;10R", b"\x1b[5;11R"])
        r, w = os.pipe()
        try:
            detect({}, r, w, run=lambda words: "")
        finally:
            os.close(r)
            os.close(w)
        t.check("a later detect() where nothing is measured: 2", cells(warn) == 2, repr(cells(warn)))
    finally:
        EMOJI_CELLS[0] = 2


def t_detect_no_xtversion(t: T) -> None:
    fake = FakeTerminal({DA1: [b"\x1b[?1;2c"]})
    try:
        start = time.monotonic()
        got = ask(XTVERSION + DA1, DA1_ANSWER, fake.slave, fake.slave, wait=5.0)
        took = time.monotonic() - start
    finally:
        fake.close()
    t.check("a terminal that only answers DA1 ends the wait at once, not after it", took < 2.0, f"{took:.2f}s")
    t.check("and names nothing", XTVERSION_ANSWER.search(got) is None, repr(got))


def t_detect_silent(t: T) -> None:
    fake = FakeTerminal({})
    try:
        start = time.monotonic()
        term = detect({}, fake.slave, fake.slave, run=lambda w: "")
        took = time.monotonic() - start
    finally:
        fake.close()
    t.check("a terminal that answers nothing: other", term.kind == "other" and term.at_terminal, repr(term))
    t.check("after the wait, not much longer", took < REPLY_WAIT + 1.0, f"{took:.2f}s")
    t.check("said so", "no answer in 2 s" in term.said(), term.said())


def t_detect_late(t: T) -> None:
    # the real case (a my-rollout run, 2026-12-14, iTerm2 over ssh): the answers came after the wait, and the
    # tty echoed them -- '^[P>|iTerm2 3.7.9^[\^[[41;1R^[[41;3R^[[?64;1;2;4;6;17;18;21;22;52c' -- in front of the
    # next answer typed; an answer read after the wait is one detect() never saw
    fake = FakeTerminal({XTVERSION: [b"\x1bP>|iTerm2 3.7.9\x1b\\"], DSR: [b"\x1b[41;1R", b"\x1b[41;3R"],
                         DA1: [b"\x1b[?64;1;2;4;6;17;18;21;22;52c"]}, late=0.5)
    try:
        term = detect({}, fake.slave, fake.slave, run=lambda w: "")
        time.sleep(0.6)
    finally:
        seen = fake.close()
        EMOJI_CELLS[0] = 2
    t.check("answered 0.5 s late: still iTerm2, ⚠️ measured", (term.kind, term.answer, term.emoji_cells)
            == ("iterm2", "iTerm2 3.7.9", 2), repr(term))
    t.check("nothing of the answers echoed", b"iTerm2" not in seen and b"^[" not in seen, repr(seen))
    t.check("nothing of them left as typed ahead", not TYPED_AHEAD, repr(TYPED_AHEAD))


def t_detect_tmux(t: T) -> None:
    fake = FakeTerminal({})
    asked: list[Sequence[str]] = []

    def tmux(answer: str) -> Run:
        def run(words: Sequence[str]) -> str:
            asked.append(words)
            return answer
        return run
    try:
        it = detect({"TMUX": "/tmp/tmux-1/default,1,0"}, fake.slave, fake.slave, run=tmux("iTerm2 3.7.7\ton\n"))
        sf = detect({"TMUX": "x"}, fake.slave, fake.slave, run=tmux("ShellFish 2026.35\ton\n"))
        off = detect({"TMUX": "x"}, fake.slave, fake.slave, run=tmux("iTerm2 3.7.7\toff\n"))
    finally:
        seen = fake.close()
    t.check("inside tmux, tmux is asked -- never the pane, where tmux answers XTVERSION itself",
            XTVERSION not in seen and asked[0] == ["tmux", "display-message", "-p", TMUX_WHO], f"{seen!r} {asked}")
    t.check("iTerm2 through passthrough: drawn", it.kind == "iterm2" and it.passthrough and it.draws(), repr(it))
    t.check("ShellFish through tmux: not drawn, said why", sf.kind == "shellfish" and not sf.draws()
            and "shellfish through tmux not yet seen to draw" in sf.said(), sf.said())
    t.check("passthrough off: not drawn, said how to turn it on", not off.draws()
            and "set -g allow-passthrough on" in off.said(), off.said())


def t_detect_not_a_terminal(t: T) -> None:
    r, w = os.pipe()
    try:
        term = detect({}, r, w, run=lambda words: "iTerm2\ton")
    finally:
        os.close(r)
        os.close(w)
    t.check("a pipe: other, nothing asked", term == Terminal("other", "", False, False, False), repr(term))
    t.check("said so", "not a terminal" in term.said(), term.said())


def t_mark_foreground(t: T) -> None:
    def asked(osc10: bytes) -> tuple[Terminal, bytes]:
        # answered in the order asked, as a terminal does: OSC 10's before DA1's, which ends the read
        answers = {XTVERSION: [b"\x1bP>|iTerm2 3.7.7\x1b\\"], OSC10: [osc10] if osc10 else [],
                   DA1: [b"\x1b[?62;4c"]}
        fake = FakeTerminal(answers)
        try:
            return detect({}, fake.slave, fake.slave, run=lambda w: ""), fake.close()
        finally:
            EMOJI_CELLS[0] = 2
    yellow, seen = asked(b"\x1b]10;rgb:ffff/ffff/0000\x1b\\")
    t.check("OSC 10 asked with XTVERSION", OSC10 in seen, repr(seen))
    t.check("default text yellow: read as such, said in -V's line", yellow.foreground == (255, 255, 0)
            and "text #ffff00 yellow" in yellow.said(), yellow.said())
    t.check("default text yellow: PRIORITY high in reverse video, never in yellow",
            yellow.mark("x", "high") == "\x1b[7mx\x1b[27m", repr(yellow.mark("x", "high")))
    t.check("... TRAFFIC_LIGHT check too; urgent and attention still red", yellow.mark("x", "check")
            == "\x1b[7mx\x1b[27m" and yellow.mark("x", "urgent") == yellow.mark("x", "attention") == "\x1b[31mx\x1b[39m",
            repr([yellow.mark("x", lv) for lv in ("check", "urgent", "attention")]))
    grey, _ = asked(b"\x1b]10;rgb:c7c7/c7c7/c7c7\x07")
    t.check("default text light grey (BEL-ended): PRIORITY low dim, never grey", grey.foreground == (199, 199, 199)
            and grey.mark("x", "low") == "\x1b[2mx\x1b[22m", repr((grey.foreground, grey.mark("x", "low"))))
    silent, _ = asked(b"")
    t.check("no answer: the colours stand -- high yellow, low grey", silent.foreground is None
            and silent.mark("x", "high") == "\x1b[33mx\x1b[39m" and silent.mark("x", "low") == "\x1b[90mx\x1b[39m"
            and "text #" not in silent.said(), repr((silent, silent.mark("x", "high"))))
    short = FOREGROUND_ANSWER.search(b"\x1b]10;rgb:ff/80/0\x07")
    t.check("two hex digits a component, or one: scaled alike", short is not None and rgb_of(short) == (255, 128, 0),
            repr(short))
    piped = Terminal("other", "", False, False, False, foreground=(255, 255, 0))
    t.check("not a terminal: the text unmarked", all(piped.mark("x", lv) == "x" for lv in (*PRIORITY, *TRAFFIC_LIGHT)))


def t_mark_scales(t: T) -> None:
    texts: list[tuple[int, int, int] | None] = [None, (255, 255, 0), (205, 0, 0), (0, 205, 0), (199, 199, 199),
                                                (255, 255, 255), (0, 0, 0)]
    for fg in texts:
        term = Terminal("iterm2", "iTerm2 3.7.7", False, False, True, foreground=fg)
        for scale in (PRIORITY, TRAFFIC_LIGHT):
            marks = [term.mark("x", level) for level in scale]
            t.check(f"text {fg}: the levels of {'/'.join(scale)} pairwise different", len(set(marks)) == len(scale),
                    repr(marks))
            t.check(f"text {fg}: only normal unmarked", [m == "x" for m in marks]
                    == [level == "normal" for level in scale], repr(marks))
    term = Terminal("iterm2", "iTerm2 3.7.7", False, False, True)
    got = term.mark("  a \x1b[1mbold\x1b[22m b", "low")
    t.check("indent plain; the mark held across a bold word inside",
            got == "  \x1b[90ma \x1b[39m\x1b[1m\x1b[90mbold\x1b[39m\x1b[22m\x1b[90m b\x1b[39m", repr(got))
    rows = _carry(["\x1b[7mlong", "rest\x1b[27m"])
    t.check("reverse video carried onto a wrapped row", rows == ["\x1b[7mlong\x1b[0m", "\x1b[7mrest\x1b[27m"],
            repr(rows))
    hues = {(255, 255, 0): "yellow", (199, 196, 0): "yellow", (255, 128, 0): "yellow", (205, 0, 0): "red",
            (255, 0, 64): "red", (0, 205, 0): "green", (0, 0, 255): "other", (0, 205, 205): "other",
            (104, 104, 104): "grey", (199, 199, 199): "grey", (255, 255, 255): "other", (0, 0, 0): "other"}
    wrong = {rgb: hue_of(rgb) for rgb, hue in hues.items() if hue_of(rgb) != hue}
    t.check("hue_of: yellow, red, green, grey as a person sees them", not wrong, repr(wrong))


def t_image_from_file(t: T) -> None:
    keep = os.path.join(t.tmp, "keep")
    png = os.path.join(t.tmp, "a shot.png")
    with open(png, "wb") as fh:
        fh.write(fake_png())
    t.check("a dragged path, quoted, a trailing space", image_from(shlex.quote(png) + " ", keep)
            == Pasted("file", png, ""))
    t.check("its space escaped", image_from(png.replace(" ", "\\ "), keep) == Pasted("file", png, ""))
    notes = os.path.join(t.tmp, "notes.txt")
    with open(notes, "w") as fh:
        fh.write("x")
    t.check("a file that is no image: text", image_from(notes, keep) is None)
    t.check("a relative image name not here: text", image_from("screenshot.png", keep) is None)
    t.check("nothing written", not os.path.exists(keep))


def t_image_from_elsewhere(t: T) -> None:
    got = image_from("/var/folders/_d/xyz/T/pasted-image-20261123-1310.png", t.tmp)
    t.check("a Mac's temp path, not here: elsewhere, with what to do", got is not None and got.how == "elsewhere"
            and BASE64_HINT in got.said, repr(got))


def t_image_from_base64(t: T) -> None:
    keep = os.path.join(t.tmp, "keep")
    png = fake_png(812, 430) + b"\0" * 300
    wrapped = base64.b64encode(png).decode()
    wrapped = "\r".join(wrapped[i:i + 76] for i in range(0, len(wrapped), 76))      # iTerm2 breaks it with CR
    first = image_from(wrapped, keep)
    second = image_from(base64.b64encode(b"GIF89a" + b"\0" * 40).decode(), keep)
    t.check("a PNG as wrapped base64: kept as pasted-1.png, its bytes whole", first is not None
            and first.how == "base64" and first.path == os.path.join(keep, "pasted-1.png")
            and open(first.path, "rb").read() == png, repr(first))
    t.check("the next one beside it, nothing overwritten", second is not None
            and second.path == os.path.join(keep, "pasted-2.gif"), repr(second))
    t.check("no temp file left", sorted(os.listdir(keep)) == ["pasted-1.png", "pasted-2.gif"], repr(os.listdir(keep)))


def t_image_from_words(t: T) -> None:
    keep = os.path.join(t.tmp, "keep")
    for words in ("done", "TODO", "yes", "abcd1234", base64.b64encode(b"hello, a text").decode(), "a sentence"):
        t.check(f"{words!r}: valid base64 or not, no image -- text", image_from(words, keep) is None)
    t.check("nothing written", not os.path.exists(keep))


def t_image_suffix(t: T) -> None:
    t.check("JPEG", image_suffix(b"\xff\xd8\xff\xe0rest") == ".jpg")
    t.check("WebP", image_suffix(b"RIFF\0\0\0\0WEBPVP8 ") == ".webp")
    t.check("a RIFF that is no WebP (a WAV)", image_suffix(b"RIFF\0\0\0\0WAVEfmt ") == "")


def t_kitty(t: T) -> None:
    png = bytes(range(256)) * 40                    # 10 KB: three chunks of base64
    parts = kitty(png, 20, 5)
    payload = "".join(p.split(";", 1)[1][:-2] for p in parts)
    t.check("chunks of at most 4096", all(len(p.split(";", 1)[1]) - 2 <= KITTY_CHUNK for p in parts)
            and len(parts) == 4, f"{len(parts)} parts")
    t.check("the keys on the first only, q=2 on every one, m=1 but on the last",
            parts[0].startswith("\x1b_Ga=T,f=100,c=20,r=5,q=2,m=1;") and parts[1].startswith("\x1b_Gq=2,m=1;")
            and parts[-1].startswith("\x1b_Gq=2,m=0;"), repr([p[:30] for p in parts]))
    t.check("the chunks together are the PNG", base64.b64decode(payload) == png)
    t.check("stay: C=1", kitty(b"x", 1, 1, stay=True)[0].startswith("\x1b_Ga=T,f=100,c=1,r=1,C=1,q=2,m=0;"))


def t_show_direct(t: T) -> None:
    term = Terminal("iterm2", "iTerm2 3.7.7", False, False, True)
    fake = FakeTerminal({})
    try:
        ok = show(term, b"png", 4, 2, 5, 9, fake.slave, fake.slave)
    finally:
        seen = fake.close().decode("ascii")
    t.check("drawn 5 rows up in column 9, the cursor put back, nothing else written",
            ok and seen == "\x1b7\x1b[5A\x1b[9G" + "".join(kitty(b"png", 4, 2, stay=True)) + "\x1b8", repr(seen))
    fake = FakeTerminal({})
    try:
        no = show(Terminal("other", "", False, False, True), b"png", 4, 2, 5, 9, fake.slave, fake.slave)
    finally:
        seen = fake.close().decode("ascii")
    t.check("a terminal that draws nothing: False, nothing written", not no and seen == "", repr(seen))


def t_show_tmux(t: T) -> None:
    term = Terminal("iterm2", "iTerm2 3.7.7", True, True, True)
    fake = FakeTerminal({DSR: [b"\x1b[20;5R"]})
    asked: list[Sequence[str]] = []

    def run(words: Sequence[str]) -> str:
        asked.append(words)
        return "2\t40\ton\ttop\n"
    try:
        ok = show(term, b"png", 4, 4, 6, 9, fake.slave, fake.slave, run)
    finally:
        seen = fake.close().decode("ascii")
    pt = re.findall(r"\x1bPtmux;((?:[^\x1b]|\x1b\x1b)*)\x1b\\", seen)
    inner = [p.replace("\x1b\x1b", "\x1b") for p in pt]
    t.check("drawn", ok, repr(seen))
    t.check("the pane asked where its cursor is (DSR), nothing written to the pane besides",
            seen.startswith("\x1b[6n\x1bPtmux;") and re.sub(r"\x1bPtmux;(?:[^\x1b]|\x1b\x1b)*\x1b\\", "", seen)
            == "\x1b[6n", repr(seen[:40]))
    t.check("placed in the window: row 2 + 1 (the status line on top) + 20 (the pane's cursor) - 6 up, "
            "column 40 + 9", inner[:2] == ["\x1b7", "\x1b[17;49H"] and inner[-1] == "\x1b8", repr(inner))
    t.check("the image itself, cursor kept, every ESC doubled for tmux", inner[2:-1] == kitty(b"png", 4, 4, stay=True)
            and all(re.fullmatch(r"(?:[^\x1b]|\x1b\x1b)*", p) for p in pt), repr(pt))
    t.check("tmux asked for the pane's place", asked == [["tmux", "display-message", "-p", TMUX_WHERE]], repr(asked))


def t_show_tmux_no_place(t: T) -> None:
    term = Terminal("iterm2", "iTerm2 3.7.7", True, True, True)
    fake = FakeTerminal({})                         # the pane never answers DSR

    def run(words: Sequence[str]) -> str:
        raise subprocess.CalledProcessError(1, list(words))
    try:
        ok = show(term, b"png", 4, 2, 2, 1, fake.slave, fake.slave, run)
    finally:
        seen = fake.close()
    t.check("no cursor answer: False, nothing drawn", not ok and b"\x1bPtmux;" not in seen, repr(seen))


def t_cli(t: T) -> None:
    me = os.path.realpath(__file__)

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-I", "-S", me, *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
    v = cli("--version")
    t.check("--version: name, version, build", v.returncode == 0
            and re.fullmatch(rf"{NAME} {VERSION} \((.+, )?build [0-9a-f]{{12}}\)\n", v.stdout) is not None, v.stdout)
    bad = cli("frobnicate")
    t.check("an unknown command: its ERROR line on stderr, rc 64, no trace", bad.returncode == 64 and bad.stdout == ""
            and bad.stderr.startswith("ERROR 004 [64]: 'frobnicate': no such command") and "Traceback" not in bad.stderr,
            bad.stderr)
    png = os.path.join(t.tmp, "x.png")
    with open(png, "wb") as fh:
        fh.write(fake_png())
    k = cli("show", png)
    t.check("show, not at a terminal: says why it is not drawn", k.returncode == 0
            and "not drawn: terminal: other (not a terminal)" in k.stdout, k.stdout + k.stderr)
    txt = os.path.join(t.tmp, "x.txt")
    with open(txt, "w") as fh:
        fh.write("x")
    n = cli("show", txt)
    t.check("show of a file that is no PNG: ERROR 002", n.returncode == 1 and "ERROR 002 [1]:" in n.stderr, n.stderr)


def t_cli_unexpected(t: T) -> None:
    folder = os.path.dirname(os.path.realpath(__file__))
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import my_term\n"
            "def boom(argv): raise RuntimeError('planted')\n"
            "my_term.main = boom; sys.argv = ['my_term']; my_term.entry()\n")
    r = subprocess.run([sys.executable, "-I", "-S", "-c", code, folder], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=30, env={**os.environ, "TMPDIR": t.tmp})
    m = re.fullmatch(rf"ERROR 005 \[70\]: {NAME} failed unexpectedly -- the trace is in (\S+)\n", r.stderr)
    t.check("an unexpected failure: one ERROR line naming the trace file, rc 70", r.returncode == 70
            and m is not None and r.stdout == "", r.stderr)
    trace = ""
    if m is not None and os.path.isfile(m.group(1)):
        with open(m.group(1), encoding="utf-8") as fh:
            trace = fh.read()
    t.check("the trace file holds the traceback", trace.startswith("Traceback")
            and "RuntimeError: planted" in trace, trace)


def t_cli_run_list(t: T) -> None:
    # the commit gate asks --list for the run list, then runs the tests a change picks by --titles
    me = os.path.realpath(__file__)

    def cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-I", "-S", me, "--run-tests", *args], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=60)
    listed = cli("--list")
    t.check("--list: title TAB function per test, in order, nothing run, rc 0", listed.returncode == 0
            and listed.stdout == "".join(f"{title}\t{f.__name__}\n" for title, f in TESTS), listed.stdout[:300])
    kind = "kind: XTVERSION's answer names the terminal"
    titles = os.path.join(t.tmp, "titles")
    for lines, want_rc, want, what in (
            (f"{kind}\n\n{kind}\n", 0, f"1..1\nok 1 - {kind}\n# 1/1 ok\n", "a title twice and a blank line: it runs once"),
            ("", 0, "1..0\n# 0/0 ok\n", "an empty file: 1..0, rc 0"),
            (f"{kind}\nkind: no such test\n", 1, f"1..1\nok 1 - {kind}\n# 1/1 ok\n# --titles: 1 title(s) name no "
             "test of the run list -- 'kind: no such test'\n", "a title no test has: said, rc 1")):
        with open(titles, "w", encoding="utf-8") as fh:
            fh.write(lines)
        got = cli("--titles", titles)
        t.check(f"--titles, {what}", got.returncode == want_rc and got.stdout == want, f"[{got.returncode}] {got.stdout}")
    gone = cli("--titles", os.path.join(t.tmp, "none"))
    t.check("--titles of a file that is not there: ERROR 010, rc 1", gone.returncode == 1
            and gone.stderr.startswith("ERROR 010 [1]: --run-tests --titles: "), gone.stderr)


def t_import_light(t: T) -> None:
    folder = os.path.dirname(os.path.realpath(__file__))
    code = "import sys; sys.path.insert(0, sys.argv[1]); import my_term; print('traceback' in sys.modules)"
    r = subprocess.run([sys.executable, "-I", "-S", "-c", code, folder], capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=30)
    t.check("import my_term loads no traceback (only a failure needs it)", r.stdout == "False\n",
            r.stdout + r.stderr)


def t_catalogue(t: T) -> None:
    me = os.path.realpath(__file__)
    bare = subprocess.run([sys.executable, "-I", "-S", me], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=30)
    t.check("no argument: the catalogue, rc 0", bare.returncode == 0 and bare.stdout == catalogue()
            and bare.stderr == "", bare.stdout + bare.stderr)
    def found(call: str) -> bool:
        unit: object = sys.modules[__name__]
        for name in call.split("(")[0].split("."):
            unit = getattr(unit, name, None)
        return callable(unit)
    missing = [call for call, _, _ in CATALOGUE if not found(call)]
    t.check("each call the catalogue names exists", not missing, ", ".join(missing))
    demos = {demo.split()[0] for _, _, demo in CATALOGUE if demo}
    t.check("each demo is a shell command", all(re.search(rf"\b{d}\b", USAGE) for d in demos), " ".join(demos))
    path = t.beside("README.md")
    if path is None:
        return
    with open(path, encoding="utf-8") as fh:
        readme = fh.read()
    shown = catalogue().replace(f"{NAME} {VERSION}:", f"{NAME}:", 1)   # a release sets VERSION alone
    t.check("README shows the catalogue as printed, less its version", f"```\n{shown}```\n" in readme, shown)


def t_render_cells(t: T) -> None:
    warn = "⚠" + EMOJI_STYLE
    t.check("⚠ alone one cell, ⚠ with U+FE0F two, ✅ two", (cells("⚠"), cells(warn), cells("✅")) == (1, 2, 2),
            repr((cells("⚠"), cells(warn), cells("✅"))))
    t.check("painted text measured without its codes", cells(paint("ab", "red")) == 2, repr(paint("ab", "red")))
    t.check("plain takes the codes out", plain(paint("x", "dim") + _styled("y", "underline")) == "xy")
    one = render(paint("aaa", "red") + " bbb", 7)
    t.check("render measures painted text by its cells: 7 fit in 7", len(one.lines) == 1, repr(one.lines))


def t_tag(t: T) -> None:
    got = tag("[design]", "dark-purple"), tag("[brainstorm]", "light-purple")
    t.check("the text on its fill, both colours put back",
            got == ("\x1b[38;5;231;48;5;91m[design]\x1b[39;49m", "\x1b[38;5;16;48;5;183m[brainstorm]\x1b[39;49m"), repr(got))
    t.check("measured without its codes", (cells(got[0]), cells(got[1])) == (8, 12), repr([cells(g) for g in got]))
    t.check("plain gives the text back", (plain(got[0]), plain(got[1])) == ("[design]", "[brainstorm]"))
    t.check("cut: whole where it fits, else by its cells", cut(got[0], 8) == got[0] and plain(cut(got[0], 5)) == "[des…",
            repr((cut(got[0], 8), cut(got[0], 5))))
    rows = wrap(tag("alpha beta gamma", "dark-purple") + " delta", 11)     # its 91 alone would read as bright red
    t.check("wrapped: the fill closed at the row's end, both colours whole on the next", rows
            == ["\x1b[38;5;231;48;5;91malpha beta\x1b[0m", "\x1b[38;5;231m\x1b[48;5;91mgamma\x1b[39;49m delta"], repr(rows))
    rows = _carry(["\x1b[1;48;2;1;31;97mlong", "rest\x1b[49m", "bold\x1b[m", "none"])
    t.check("an RGB fill carried whole, ended by 49; an empty code ends all", rows
            == ["\x1b[1;48;2;1;31;97mlong\x1b[0m", "\x1b[1m\x1b[48;2;1;31;97mrest\x1b[49m\x1b[0m", "\x1b[1mbold\x1b[m", "none"],
            repr(rows))

    def light(n: int) -> float:       # WCAG's relative luminance of colour N of the 256 colours' cube
        levels = [0 if v == 0 else 55 + 40 * v for v in ((n - 16) // 36, (n - 16) // 6 % 6, (n - 16) % 6)]
        linear = [c / 255 / 12.92 if c <= 10 else ((c / 255 + 0.055) / 1.055) ** 2.4 for c in levels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    for how in TAGS:
        low, high = sorted(light(n) for n in TAG_COLOURS[how])
        ratio = (high + 0.05) / (low + 0.05)
        t.check(f"{how}: its text reads on its fill, contrast {ratio:.1f} (WCAG AAA: 7)", ratio >= 7)


def t_where(t: T) -> None:
    yes = where("root", "box1", True)
    no = where("alice", "box2", False, "box2 takes no ssh")
    t.check("runnable with default key fits 75 columns",
            yes == "root @ box1 -- [r] runs it from here" and cells(yes) <= 75, repr(yes))
    t.check("not runnable with reason fits 75 columns",
            no == "alice @ box2 -- not from here: box2 takes no ssh" and cells(no) <= 75, repr(no))
    t.check("not runnable without reason omits colon",
            where("alice", "box2", False) == "alice @ box2 -- not from here")
    t.check("runnable with empty key omits brackets",
            where("root", "box1", True, key="") == "root @ box1 -- runs from here")
    t.check("runnable with custom key, space key, and extra note",
            where("root", "box1", True, "over ssh", key="o") == "root @ box1 -- [o] runs it from here: over ssh"
            and where("root", "box1", True, key=" ") == "root @ box1 -- [space] runs it from here")
    t.check("missing who or host becomes ?",
            where("", "box1", False, "user unknown") == "? @ box1 -- not from here: user unknown"
            and where("alice", "  ", False, "host unknown") == "alice @ ? -- not from here: host unknown"
            and where("", "", False, "place unknown") == "? @ ? -- not from here: place unknown")
    messy = where("  root\n", "\tbox1  ", False, "line 1\nline 2   " + paint("here", "red"))
    t.check("newlines, tabs, extra spaces and incoming escapes collapsed to one plain line",
            messy == "root @ box1 -- not from here: line 1 line 2 here" and "\n" not in messy and "\x1b" not in messy,
            repr(messy))
    long_why = "this reason is much longer than seventy five columns when combined with who and host"
    fitted = where("alice", "box2", False, long_why)
    t.check("long reason cut to default 75 cells keeping who @ host intact",
            fitted.startswith("alice @ box2 -- not from here: ") and fitted.endswith("…") and cells(fitted) == 75,
            repr((cells(fitted), fitted)))
    tight = where("alice", "box2", False, "box2 takes no ssh", width=10)
    t.check("very narrow width still fits without raising",
            cells(tight) <= 10 and tight.endswith("…"), repr((cells(tight), tight)))
    tty = Terminal("iterm2", "", False, False, True, 2, (200, 200, 200))
    pipe = Terminal("other", "", False, False, False)
    styled_yes = where("root", "box1", True, term=tty)
    styled_no = where("alice", "box2", False, "box2 takes no ssh", term=tty)
    t.check("on a terminal: who @ host bold, runnable green (ok), not runnable yellow (check)",
            styled_yes == f"{paint('root @ box1', 'bold')} -- {paint('[r] runs it from here', 'green')}"
            and styled_no == f"{paint('alice @ box2', 'bold')} -- {paint('not from here: box2 takes no ssh', 'yellow')}"
            and plain(styled_yes) == yes and plain(styled_no) == no, repr((styled_yes, styled_no)))
    t.check("in a pipe (at_terminal False): no escape codes",
            where("root", "box1", True, term=pipe) == yes and "\x1b" not in where("root", "box1", True, term=pipe))
    green_tty = Terminal("iterm2", "", False, False, True, 2, (0, 200, 0))
    yellow_tty = Terminal("iterm2", "", False, False, True, 2, (220, 200, 0))
    g_yes = where("root", "box1", True, term=green_tty)
    y_no = where("alice", "box2", False, "box2 takes no ssh", term=yellow_tty)
    t.check("foreground clash falls back to reverse via Terminal.mark()",
            "\x1b[7m" in g_yes and "\x1b[32m" not in g_yes and "\x1b[7m" in y_no and "\x1b[33m" not in y_no,
            repr((g_yes, y_no)))
    styled_cut = where("alice", "box2", False, long_why, term=tty)
    t.check("cut happens before styling: closing escape intact and width respected",
            cells(styled_cut) == 75 and plain(styled_cut) == fitted and styled_cut.endswith("\x1b[39m"),
            repr((cells(styled_cut), styled_cut)))
    styled_tight = where("alice", "box2", False, "box2 takes no ssh", width=10, term=tty)
    t.check("very narrow styled line keeps closing escape intact and fits width",
            cells(styled_tight) <= 10 and plain(styled_tight) == tight and styled_tight.endswith("\x1b[22m"),
            repr((cells(styled_tight), styled_tight)))


def t_cut(t: T) -> None:
    import random   # here, not at the top: an import every start of my_term would pay

    def loop_cut(text: str, room: int) -> str:   # cut() until 1.13: a character off, measured again -- O(n^2)
        if cells(text) <= room:
            return text
        while text and cells(text) > room - 1:
            text = text[:-1]
        return text + "…" if room > 0 else ""

    warn = "⚠" + EMOJI_STYLE
    pinned = [   # EMOJI_CELLS, text, room, cut() until 1.13
        (2, "abcdef", 4, "abc…"), (2, "abcdef", 1, "…"), (2, "abcdef", 0, ""), (2, "中文中文", 5, "中文…"),
        (2, "ab\x1b[1mcd\x1b[0mef", 5, "ab\x1b[1mcd\x1b[0m…"), (2, "ab\x1b[1mcd\x1b[0mef", 3, "ab\x1b[1m…"),
        (2, "abc\x1b[38;5;2mdef", 4, "abc\x1b[38;5;2m…"), (2, warn + "ab", 3, warn + "…"), (2, warn + "ab", 2, "⚠…"),
        (2, "e\u0301e\u0301e\u0301x", 3, "e\u0301e\u0301…"), (2, "ab\x1b[", 2, "a…"), (2, "a\x1b[1m", 1, "a\x1b[1m"),
        (2, "abcd\x1b#6", 3, "ab…"), (1, warn + "ab", 3, warn + "ab"), (1, warn + "ab", 2, warn + "…"),
        (0, warn + "ab", 2, warn + "ab"),
    ]
    alphabet = ["a", "b", " ", "-", "é", "e\u0301", "中", "文", "⚠", EMOJI_STYLE, "✅", "\u200b",
                "\x1b[1m", "\x1b[0m", "\x1b[38;5;2m", "\x1b#6", "\x1b[", "[", "m", "1", ";", "👍"]
    rng = random.Random(7)
    wrong: list[tuple[int, str, int, str]] = []
    differ: list[tuple[int, str, int, str, str]] = []
    try:
        for emoji, text, room, want in pinned:
            EMOJI_CELLS[0] = emoji
            if cut(text, room) != want:
                wrong.append((emoji, text, room, cut(text, room)))
        for emoji in (2, 1, 0):
            EMOJI_CELLS[0] = emoji
            for _ in range(300):
                text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 30)))
                for room in (-1, 0, 1, 2, 3, 5, 8, 13, 30):
                    if cut(text, room) != loop_cut(text, room):
                        differ.append((emoji, text, room, cut(text, room), loop_cut(text, room)))
    finally:
        EMOJI_CELLS[0] = 2
    t.check("cut: the cases pinned from the cut until 1.13", not wrong, repr(wrong[:3]))
    t.check("cut: the same result as the loop on mixed text (wide, combining, U+FE0F, escapes whole and cut short)",
            not differ, repr(differ[:3]))
    line = "".join(rng.choice(["word ", "中文 ", warn + " ", "e\u0301 ", "\x1b[33mx\x1b[0m "]) for _ in range(400))[:1000]
    got, start = "", time.perf_counter()
    for _ in range(32):
        got = cut(line, 120)
    took = time.perf_counter() - start
    t.check(f"cut: 32 cuts of a 1000-char line in 120 cells under 0.25 s (took {took:.3f} s; the loop took 1.3 s)",
            took < 0.25)
    t.check("cut: that line's cut is the loop's, in 120 cells", got == loop_cut(line, 120) and cells(got) <= 120,
            repr((cells(got), got[-20:])))


def t_wrap(t: T) -> None:
    cases = [
        ("- CJ OPEN [dev] one two three", 14, ["- CJ OPEN", "[dev] one two", "three"]),   # no list: no hanging indent
        ("| a | b |\n|---|---|", 40, ["| a | b |", "|---|---|"]),                      # no table
        ("# not a heading", 40, ["# not a heading"]),
        ("rc   0   took  3s", 40, ["rc   0   took  3s"]),                              # a line that fits: as written
        ("    alpha beta gamma", 14, ["    alpha beta", "    gamma"]),
        ("see /var/folders/abcdefghij/x.png now", 10, ["see", "/var/folde", "rs/abcdefg", "hij/x.png", "now"]),
        ("x\n\ny", 5, ["x", "", "y"]),
    ]
    for text, width, want in cases:
        got = wrap(text, width)
        t.check(f"wrap {text!r} at {width}", got == want, repr(got))
        t.check(f"wrap {text!r} at {width}: no row wider", all(cells(r) <= width for r in got), repr(got))
    painted = wrap(paint("alpha beta gamma", "yellow") + " delta", 11)
    t.check("painted text carried across a row's end and closed there",
            painted == ["\x1b[33malpha beta\x1b[0m", "\x1b[33mgamma\x1b[39m delta"], repr(painted))


def t_render_wrap(t: T) -> None:
    cases = [
        ("one two three four", 9, ("one two", "three", "four")),
        ("a " + "x" * 20, 10, ("a", "x" * 20)),                 # a word wider than the room stands alone, unsplit
        ("    alpha beta gamma", 14, ("    alpha beta", "    gamma")),
        ("- one two three", 9, ("- one two", "  three")),
        ("12. one two three", 10, ("12. one", "    two", "    three")),
        ("> one two three", 9, ("| one two", "| three")),
        ("# Title", 20, ("# Title",)),
        ("**a** *b* `*c*`", 40, ("**a** *b* `*c*`",)),
        ("x\n\ny", 5, ("x", "", "y")),
    ]
    for text, width, want in cases:
        got = render(text, width, style=False).lines
        t.check(f"pipe: {text!r} at {width}", got == want, repr(got))


def t_render_style(t: T) -> None:
    got = render("**a** *b* `*c*`", 40).lines
    t.check("bold, italic; code plain as written (no grey box, no added space)",
            got == ("\x1b[1ma\x1b[22m \x1b[3mb\x1b[23m `*c*`",), repr(got))
    got = render("**one two**", 3).lines
    t.check("bold across a wrap: closed at the row's end, opened again on the next",
            got == ("\x1b[1mone\x1b[0m", "\x1b[1mtwo\x1b[22m"), repr(got))
    got = render("# Title\n## Sub\n### `POLL` here", 40).lines
    t.check("# bold and underlined, ## and ### bold, their #s gone, code plain inside",
            got == ("\x1b[4m\x1b[1mTitle\x1b[22m\x1b[24m", "\x1b[1mSub\x1b[22m", "\x1b[1m`POLL` here\x1b[22m"), repr(got))
    got = render("> **yes** no", 6).lines
    t.check("a box's bar never styled", got == ("| \x1b[1myes\x1b[22m", "| no"), repr(got))


def t_render_heading_indent(t: T) -> None:
    doc = (
        "## Title\n\n"
        "A paragraph mentioning `POLL` and `0.5s`.\n\n"
        "### Summary\n\n"
        "- **Time base.** One two three four five six seven eight.\n"
        "  - Nested bullet that wraps cleanly too.\n"
        "> Quoted text under a heading.\n"
    )
    got = render(doc, 32).lines
    shown = [plain(x) for x in got]
    t.check("headings bold with no ## or ###; body indented two spaces under its title",
            got[0] == "\x1b[1mTitle\x1b[22m" and shown[2].startswith("  A paragraph")
            and got[5] == "\x1b[1mSummary\x1b[22m" and not any("##" in r for r in shown), repr(shown))
    t.check("code words plain: no grey background, no red, no added space around POLL",
            "`POLL`" in "".join(got) and "48;5;" not in "".join(got) and "38;5;" not in "".join(got)
            and " POLL " not in " ".join(shown), repr(got))
    bullet_i = next(i for i, r in enumerate(shown) if r.startswith("  - Time base."))
    t.check("bullet indented under title, later lines hanging under the first line's text, bold lead word",
            shown[bullet_i + 1].startswith("    ") and not shown[bullet_i + 1].startswith("    -")
            and "\x1b[1mTime base.\x1b[22m" in got[bullet_i], repr((got[bullet_i:bullet_i + 2], shown)))
    nested_i = next(i for i, r in enumerate(shown) if r.startswith("    - Nested"))
    t.check("nested bullet indented deeper, its later line hanging under its text",
            shown[nested_i + 1].startswith("      "), repr(shown[nested_i:nested_i + 2]))
    t.check("blockquote under heading keeps the section indent",
            any(r.startswith("  | Quoted") for r in shown), repr(shown))


def t_render_table(t: T) -> None:
    text = ("| state    | kept | where              |\n|----------|------|--------------------|\n"
            "| open     | ✅   | QUESTIONS.local.md |\n| answered | ❌   | git only           |")
    want = (" state    │ kept │ where",
            "──────────┼──────┼────────────────────",
            " open     │ ✅   │ QUESTIONS.local.md",
            " answered │ ❌   │ git only")
    got = render(text, 60, style=False).lines
    t.check("a table in thin lines (no outer box), its emoji two cells", got == want, "\n".join(got))
    got = render(text, 32, style=False).lines
    t.check("too wide: the widest column narrowed, a word longer than its cell split inside it",
            got[2:4] == (" open     │ ✅   │ QUESTIONS.lo", "          │      │ cal.md")
            and all(cells(x) <= 32 for x in got), "\n".join(got))
    head = render(text, 60).lines[0]
    t.check("the header bold, the dividers not", head.startswith(" \x1b[1mstate\x1b[22m") and plain(head) == want[0],
            repr(head))


def t_render_fence(t: T) -> None:
    got = render("x\n  ```\n  abcdefghij\n  ab\n  ```\ny", 8, style=False)
    t.check("a fenced block kept, behind its bar; a row too wide cut with …, never wrapped",
            got.lines == ("x", f"  {BAR} abc…", f"  {BAR} ab", "y"), repr(got.lines))
    t.check("its place in .blocks", got.blocks == (Block(1, 4, 4, 2, "abcdefghij\nab"),), repr(got.blocks))
    styled = render("```\n**a**\n```", 20).lines
    t.check("inside it no emphasis; the bar dim", styled == (f"\x1b[2m{BAR}\x1b[22m **a**",), repr(styled))


def t_render_sample(t: T) -> None:
    got = subprocess.run([sys.executable, "-I", "-S", os.path.realpath(__file__), "sample"], capture_output=True,
                         text=True, stdin=subprocess.DEVNULL, timeout=30)
    t.check("sample in a pipe: rc 0, no escape codes, a thin-line table and the box", got.returncode == 0
            and "\x1b" not in got.stdout and "┼" in got.stdout and "│" in got.stdout
            and "| Recommend **yes**" in got.stdout
            and "root @ box1 -- [r] runs it from here" in got.stdout
            and "alice @ box2 -- not from here: box2 takes no ssh" in got.stdout, got.stdout + got.stderr)


SCREEN_CODE: Final = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z~])")
SCREEN_OSC: Final = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")   # OSC: a message to the terminal, never shown


class Screen:
    """What a terminal ROWS by COLUMNS shows after the output fed to it --
    the codes the editor and viewer write: CR, LF (scrolling at the bottom),
    the cursor moved up, down, right, to a column, to (row, col) (H), the
    screen and the line erased (2J, J, K), and the alternate screen
    (1049h/1049l); colours, other modes and OSC messages left out."""

    def __init__(self, rows: int, columns: int) -> None:
        self.grid: list[list[str]] = [[" "] * columns for _ in range(rows)]
        self.row: int = 0
        self.col: int = 0
        self.columns: int = columns
        self.saved: tuple[list[list[str]], int, int] | None = None

    def feed(self, text: str) -> Screen:
        i = 0
        while i < len(text):
            osc = SCREEN_OSC.match(text, i)
            if osc:
                i = osc.end()
                continue
            m = SCREEN_CODE.match(text, i)
            if m:
                arg, how, last = m.group(1), m.group(2), len(self.grid) - 1
                n = int(arg) if arg.isdigit() else 1
                if arg == "?1049" and how == "h":
                    if self.saved is None:
                        self.saved = ([list(r) for r in self.grid], self.row, self.col)
                        self.grid = [[" "] * self.columns for _ in range(len(self.grid))]
                        self.row = self.col = 0
                elif arg == "?1049" and how == "l":
                    if self.saved is not None:
                        self.grid, self.row, self.col = self.saved
                        self.saved = None
                elif how == "H":
                    parts = arg.split(";") if arg else []
                    r = int(parts[0]) if parts and parts[0].isdigit() else 1
                    c = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
                    self.row = min(max(r - 1, 0), last)
                    self.col = min(max(c - 1, 0), self.columns - 1)
                elif how == "A":
                    self.row = max(0, self.row - n)
                elif how == "B":
                    self.row = min(last, self.row + n)
                elif how == "C":
                    self.col = min(self.columns - 1, self.col + n)
                elif how == "G":
                    self.col = n - 1
                elif how == "J" and arg == "2":
                    self.grid = [[" "] * self.columns for _ in range(len(self.grid))]
                elif how in "JK":
                    self.grid[self.row][self.col:] = [" "] * (self.columns - self.col)
                    for r in range(self.row + 1, len(self.grid)) if how == "J" else ():
                        self.grid[r] = [" "] * self.columns
                i = m.end()
                continue
            ch = text[i]
            i += 1
            if ch == "\r":
                self.col = 0
            elif ch == "\n":
                if self.row == len(self.grid) - 1:
                    self.grid = self.grid[1:] + [[" "] * self.columns]
                else:
                    self.row += 1
            elif ch >= " " and self.col < self.columns:
                self.grid[self.row][self.col] = ch
                self.col += 1
        return self

    def lines(self) -> list[str]:
        return ["".join(r).rstrip() for r in self.grid]


def view_on_pty(t: T, text: str, feed: Sequence[bytes], rows: int = 24, columns: int = 80, title: str = "",
                markdown: bool = True, outer_frame: bool = False,
                highlight: Sequence[Highlight] = ()) -> tuple[BaseException | None, str]:
    """view() on a fake terminal ROWS by COLUMNS, FEED typed into it a part
    at a time: the exception it raised (or None) and all it wrote."""
    fake, saved = raw_pty()
    fcntl.ioctl(fake.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    before = termios.tcgetattr(fake.slave)
    stdin, stdout = fake.streams()
    raised: list[BaseException | None] = []

    def run() -> None:
        try:
            if outer_frame:
                with Frame(stdout):
                    view(text, title, markdown=markdown, highlight=highlight, stdin=stdin, stdout=stdout)
            else:
                view(text, title, markdown=markdown, highlight=highlight, stdin=stdin, stdout=stdout)
            raised.append(None)
        except (Exception, KeyboardInterrupt) as e:     # noqa: BLE001 -- the test reads what it raised
            raised.append(e)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    for part in feed:
        time.sleep(0.08)
        os.write(fake.master, part)
    worker.join(5)
    stuck = worker.is_alive()
    if stuck:
        os.write(fake.master, b"\x03")
        worker.join(5)
    mode = termios.tcgetattr(fake.slave)
    termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
    seen = fake.close().decode("utf-8", "replace")
    t.check("view: the terminal's mode put back", mode == before, repr(mode))
    return (TimeoutError("view() still waits") if stuck or not raised else raised[0]), seen


def t_view_scroll(t: T) -> None:
    doc = "\n".join(f"row {i:02d}" for i in range(1, 51))
    err, seen = view_on_pty(t, doc, [b"j", b"\x1b[B", b"k", b" ", b"b", b"d", b"u", b"G", b"g", b"\x1b[6~",
                                     b"\x1b[5~", b"\x1b[F", b"\x1b[H", b"G", b"q"], rows=10, columns=60, title="doc")
    t.check("scrolling keys and q end cleanly", err is None, repr(err))
    before_leave = seen.split(FRAME_OFF)[0]
    screen = Screen(10, 60).feed(before_leave).lines()
    t.check("G reaches the end: row 50 visible, status bar shows END and title",
            "row 50" in screen and "row 01" not in screen and "doc" in screen[-1] and "(END)" in screen[-1],
            repr(screen))
    restored = Screen(10, 60).feed("prompt$ \r\n" + seen).lines()
    t.check("the screen before view() is back on exit, cursor shown",
            FRAME_ON in seen and FRAME_OFF in seen and CURSOR_SHOW in seen
            and restored[0] == "prompt$" and "row 50" not in "\n".join(restored), repr(restored[:4]))
    err, seen = view_on_pty(t, doc, [b"\x03"], rows=10, columns=60)
    t.check("Ctrl-C raises KeyboardInterrupt and restores the screen",
            isinstance(err, KeyboardInterrupt) and FRAME_OFF in seen and CURSOR_SHOW in seen, repr(err))
    err, seen = view_on_pty(t, doc, [b"q"], rows=10, columns=60, outer_frame=True)
    t.check("nested inside an outer Frame: only one FRAME_ON and one FRAME_OFF",
            err is None and seen.count(FRAME_ON) == 1 and seen.count(FRAME_OFF) == 1, repr(err))


def t_view_search(t: T) -> None:
    doc = "\n".join([f"line {i:02d}: " + ("Alpha **Marker** here" if i in (2, 18, 35) else "plain words")
                     for i in range(1, 41)])
    err, seen = view_on_pty(t, doc, [b"/marker\r", b"n", b"n", b"n", b"N", b"q"], rows=10, columns=60)
    t.check("case-insensitive / search, n/N and wrap end cleanly", err is None, repr(err))
    before_leave = seen.split(FRAME_OFF)[0]
    screen = Screen(10, 60).feed(before_leave).lines()
    # /marker -> row 2 (idx 1/3), n -> 18 (2/3), n -> 35 (3/3), n -> wraps to 2 (1/3), N -> wraps back to 35 (3/3)
    t.check("case-insensitive search jumps to Marker, wraps on n/N, lands on line 35",
            any(r.startswith("line 35:") for r in screen) and "/marker 3/3 (wrapped)" in screen[-1], repr(screen))
    t.check("matched word highlighted in reverse video inside bold text without breaking codes",
            "\x1b[1m\x1b[7mMarker\x1b[27m\x1b[22m" in before_leave, repr(before_leave[-300:]))
    err, seen = view_on_pty(t, doc, [b"G", b"?marker\r", b"n", b"q"], rows=10, columns=60)
    screen = Screen(10, 60).feed(seen.split(FRAME_OFF)[0]).lines()
    t.check("? searches backwards from the end, n steps further backwards to line 18",
            err is None and screen[0].startswith("line 18:") and "?marker 2/3" in screen[-1], repr(screen))
    err, seen = view_on_pty(t, doc, [b"/nope\r", b"q"], rows=10, columns=60)
    screen = Screen(10, 60).feed(seen.split(FRAME_OFF)[0]).lines()
    t.check("missing pattern reported in the status bar",
            err is None and "not found: nope" in screen[-1], repr(screen[-1]))
    err, seen = view_on_pty(t, doc, [b"/marx\x7fker\r", b"/", b"\x1b", b"q"], rows=10, columns=60)
    t.check("Backspace edits the search query and Esc cancels a new search",
            err is None and "/marker 1/3" in seen, repr(err))


def t_view_markdown(t: T) -> None:
    # same structure as a multi-section design doc: ## title, ### subsections, inline `POLL`, multi-line bullets
    # with bold lead words, nested bullets, top-level and indented tables -- checked at 100 and 160 columns
    doc = (
        "## 6a868a. Test worlds look twice a second: POLL and REST_POLL take a fraction, BUSY stays whole\n\n"
        "### Executive summary\n\n"
        "A supervisor looks every 0.5 s (`POLL`, `REST_POLL` take `0.5s`) and its post waits 0 s, not 1 s. "
        "BUSY stays whole, as tmux tells output to the second.\n\n"
        "### Summary\n\n"
        "- **Time base.** The pause between two looks runs on the process's own clock (`select`/`sleep` with "
        "a float), so it may be a fraction and wraps onto a second line even at wide widths when long enough.\n"
        "- **Records.** Their form does not change. What relied on a whole-second POLL is updated cleanly.\n"
        "  - Nested bullet indented under its parent, its later lines hanging under the first line's text as well.\n\n"
        "### Records\n\n"
        "| record | today | with POLL 0.5s, as built |\n"
        "|---|---|---|\n"
        "| item times | whole seconds | the same |\n"
        "| `limited_now` | looks back POLL, 1 s at least | 1 s (`poll_grace`) |\n"
    )
    table_widths: dict[int, int] = {}
    for cols in (100, 160):
        err, seen = view_on_pty(t, doc, [b"q"], rows=40, columns=cols, title="design 6a868a")
        t.check(f"view markdown at {cols} columns ends cleanly", err is None, repr(err))
        before_leave = seen.split(FRAME_OFF)[0]
        screen = Screen(40, cols).feed(before_leave).lines()
        body = screen[:-1]
        sep_rows = [r for r in body if "┼" in r]
        table_widths[cols] = cells(sep_rows[0]) if sep_rows else 0
        t.check(f"at {cols} columns: no '##', no grey box/red, no added space around POLL",
                not any("##" in r for r in body)
                and "48;5;" not in before_leave and "38;5;" not in before_leave
                and "(`POLL`, `REST_POLL` take `0.5s`)" in " ".join(r.strip() for r in body)
                and "( POLL " not in " ".join(r.strip() for r in body), "\n".join(body[:12]))
        bullet_i = next(i for i, r in enumerate(body) if r.startswith("  - Time base."))
        t.check(f"at {cols} columns: bullet indented under title, bold lead word, later line hangs under text",
                body[bullet_i + 1].startswith("    ") and not body[bullet_i + 1].startswith("    -")
                and "\x1b[1mTime base.\x1b[22m" in before_leave, "\n".join(body[bullet_i - 2:bullet_i + 4]))
        t.check(f"at {cols} columns: thin-line table (no outer box corner), every row fits window",
                bool(sep_rows) and not any("┌" in r for r in body)
                and any("│" in r and "limited_now" in r for r in body)
                and all(cells(r) <= cols - 1 for r in body), "\n".join(body))
    t.check("at 160 columns the rendered text uses more width than at 100",
            table_widths[160] >= table_widths[100] > 0, repr(table_widths))


def t_view_pipe(t: T) -> None:
    out = io.StringIO()
    view("## Heading\n\n- **item** `code`", stdin=io.StringIO(), stdout=out)
    t.check("pipe: rendered Markdown without escape codes, indented under heading",
            "\x1b" not in out.getvalue() and "## Heading\n\n  - **item** `code`\n" == out.getvalue(),
            repr(out.getvalue()))
    lit = io.StringIO()
    view("## literal\n| a | b |\n|---|---|", markdown=False, stdin=io.StringIO(), stdout=lit)
    t.check("pipe with markdown=False: literal text, never Markdown",
            lit.getvalue() == "## literal\n| a | b |\n|---|---|\n", repr(lit.getvalue()))
    md = os.path.join(t.tmp, "note.md")
    with open(md, "w", encoding="utf-8") as fh:
        fh.write("## Note\n\n- one\n")
    me = os.path.realpath(__file__)
    r = subprocess.run([sys.executable, "-I", "-S", me, "view", md], check=False, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=30)
    t.check("cli view <FILE> in a pipe prints the rendered file",
            r.returncode == 0 and r.stdout == "## Note\n\n  - one\n" and r.stderr == "", r.stdout + r.stderr)
    miss = subprocess.run([sys.executable, "-I", "-S", me, "view", os.path.join(t.tmp, "missing.md")],
                          check=False, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=30)
    t.check("cli view of a missing file: ERROR 011, rc 1",
            miss.returncode == 1 and miss.stderr.startswith("ERROR 011 [1]:"), miss.stderr)


def t_view_highlight(t: T) -> None:
    # the real case: template variables -- declared $name in its style, undeclared $nmae in red
    rules: Sequence[Highlight] = [(re.compile(r"\{\{\$name\}\}"), "green"), (r"\{\{\$[^}]+\}\}", "red")]
    text = "Dear {{$name}}, {{$nmae}}"
    for md in (True, False):
        err, seen = view_on_pty(t, text, [b"q"], rows=10, columns=60, markdown=md, highlight=rules)
        before_leave = seen.split(FRAME_OFF)[0]
        t.check(f"view (markdown={md}): declared $name green, undeclared $nmae red",
                err is None and "\x1b[32m{{$name}}\x1b[39m" in before_leave
                and "\x1b[31m{{$nmae}}\x1b[39m" in before_leave, repr(before_leave))
    # search highlight composes with caller syntax highlight without breaking SGR
    err, seen = view_on_pty(t, text, [b"/nmae\r", b"q"], rows=10, columns=60, markdown=False, highlight=rules)
    before_leave = seen.split(FRAME_OFF)[0]
    t.check("view: / search highlights inside caller-coloured match cleanly",
            err is None and "\x1b[31m{{$\x1b[7mnmae\x1b[27m}}\x1b[39m" in before_leave, repr(before_leave))
    # ADVERSARIAL: a match cut by the row end stays coloured across the wrapped rows (columns=10 -> width=9)
    long_rules: Sequence[Highlight] = [(r"\{\{\$long_name\}\}", "green"), (r"\{\{\$[^}]+\}\}", "red")]
    long_text = "Dear {{$long_name}}, {{$long_nmae}}"
    for md in (False, True):
        err, seen = view_on_pty(t, long_text, [b"q"], rows=12, columns=10, markdown=md, highlight=long_rules)
        before_leave = seen.split(FRAME_OFF)[0]
        screen = Screen(12, 10).feed(before_leave).lines()[:-1]
        t.check(f"view wrapped (markdown={md}): match cut by row end coloured on both rows and fits width 9",
                err is None and "\x1b[32m{{$long_n\x1b[0m" in before_leave
                and "\x1b[32mame}}\x1b[39m," in before_leave
                and "\x1b[31m{{$long_n\x1b[0m" in before_leave
                and "\x1b[31mmae}}\x1b[39m" in before_leave
                and all(cells(r) <= 9 for r in screen), repr((before_leave, screen)))
    # fenced block line cut by width closes open highlight colour
    fenced = _screen_lines("```\nDear {{$name}}\n```", 10, markdown=True, style=True,
                           highlights=_compile_highlights(rules))
    t.check("view: cut fenced block line closes open highlight SGR",
            len(fenced) == 1 and "\x1b[32m" in fenced[0] and fenced[0].endswith("\x1b[0m"), repr(fenced))
    # ADVERSARIAL: patterns that match the empty string do not hang, crash, or emit empty wraps
    empty_rules: Sequence[Highlight] = [(r"", "red"), (r"(?=\{\{)", "green"), (r"\b", "red"),
                                        (r"\{\{\$[^}]+\}\}", "red"), (r"a*", "yellow")]
    err, seen = view_on_pty(t, "xaa {{$nmae}}", [b"q"], rows=10, columns=40, markdown=False, highlight=empty_rules)
    before_leave = seen.split(FRAME_OFF)[0]
    t.check("view: empty-matching patterns ignored safely, non-empty matches still coloured",
            err is None and "\x1b[33maa\x1b[39m" in before_leave and "\x1b[31m{{$nmae}}\x1b[39m" in before_leave
            and "\x1b[31m\x1b[39m" not in before_leave and "\x1b[33m\x1b[39m" not in before_leave, repr(before_leave))
    # Tag and raw SGR styles, piped output has no escapes, invalid rules refused
    pipe_out = io.StringIO()
    view(text, highlight=[(r"\{\{\$name\}\}", "dark-purple"), (r"\{\{\$[^}]+\}\}", "36")],
         stdin=io.StringIO(), stdout=pipe_out)
    t.check("view: piped output carries no escape codes", "\x1b" not in pipe_out.getvalue(), repr(pipe_out.getvalue()))
    for bad in ([(r"[", "red")], [(r"x", "no-such-style")]):
        try:
            view("x", highlight=bad, stdin=io.StringIO(), stdout=io.StringIO())
            t.check(f"view: invalid highlight {bad!r} refused", False)
        except ValueError:
            pass


def edit_on_pty(t: T, feed: Sequence[bytes], rows: int = 24, columns: int = 80, text: str = "",
                images: Sequence[str] = (), waits: Sequence[float] = (),
                info: str = "", highlight: Sequence[Highlight] = (), *,
                start_line: int | None = None) -> tuple[Edited | None | BaseException, str]:
    """edit() on a fake terminal ROWS by COLUMNS, FEED typed into it a part
    at a time, each after its WAITS (80 ms where none is given): what it
    gave back -- or raised -- and all it wrote."""
    fake, saved = raw_pty()
    fcntl.ioctl(fake.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    before = termios.tcgetattr(fake.slave)
    stdin, stdout = fake.streams()
    got: list[Edited | None | BaseException] = []

    def run() -> None:
        try:
            got.append(edit("an answer", os.path.join(t.tmp, "keep"), text, images, info=info,
                            stdin=stdin, stdout=stdout, highlight=highlight, start_line=start_line))
        except (Exception, KeyboardInterrupt) as e:     # noqa: BLE001 -- the test reads what it raised
            got.append(e)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    for k, part in enumerate(feed):
        time.sleep(waits[k] if k < len(waits) else 0.08)
        os.write(fake.master, part)
    worker.join(5)
    stuck = worker.is_alive()
    if stuck:       # Ctrl-C ends it, so the run fails on what it gave back instead of hanging
        os.write(fake.master, b"\x03")
        worker.join(5)
    mode = termios.tcgetattr(fake.slave)
    termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
    seen = fake.close().decode("utf-8", "replace")
    t.check("the terminal's mode put back", mode == before, repr(mode))
    return (TimeoutError("edit() still waits") if stuck or not got else got[0]), seen


def t_edit_lines(t: T) -> None:
    got, seen = edit_on_pty(t, [b"hello", b"\r", b"world", b"\x1b[D" * 5, b"\x7f", b"\r", b"\x1b[A", b"\x1b[F",
                                b"!", b"\x1b[B", b"\x1b[H", b"> ", b"\x1b[3~", b"\x1b[200~one\rtwo\x1b[201~", b"\x13"])
    t.check("Backspace joins lines, Enter splits, Up and End, Down and Home, Delete, a pasted text's line breaks",
            got == Edited("hello!\n> one\ntwoorld", ()), repr(got))
    screen = Screen(24, 80).feed(seen.split(FRAME_OFF)[0]).lines()
    t.check("the text on the full-screen editor once, under the band", screen.count("hello!") == 1 and "> one" in screen
            and "twoorld" in screen and screen[0] == "an answer", repr(screen[:8]))
    restored = Screen(24, 80).feed("before edit\r\n" + seen).lines()
    t.check("the screen before edit() is back when it ends, paste mode off",
            FRAME_ON in seen and FRAME_OFF in seen and restored[0] == "before edit" and "hello!" not in restored
            and PASTE_ON in seen and seen.endswith(PASTE_OFF), repr(restored[:4]))


def t_osc7(t: T) -> None:
    folder = os.path.join(t.tmp, "keep dir")
    said = osc7(folder)
    t.check("OSC 7 names the folder itself, quoted, as a file URL on this host, ended by ST",
            said == f"\x1b]7;file://{socket.gethostname()}{urllib.parse.quote(folder)}\x1b\\"
            and " " not in said and said.endswith("keep%20dir\x1b\\"), repr(said))


def t_edit_osc7(t: T) -> None:
    # the real case: ShellFish over ssh, told no folder, uploaded a pasted image to '/' -- 'Permission denied'
    got, seen = edit_on_pty(t, [b"hi", b"\x13"])
    keep = os.path.join(t.tmp, "keep")
    told = re.findall(r"\x1b\]7;file://[^/\x1b]*(/[^\x1b]*)\x1b\\", seen)
    t.check("the terminal told keep_dir before the band, the folder made", got == Edited("hi", ())
            and seen.index(osc7(keep)) < seen.index("an answer") and os.path.isdir(keep), repr(seen[:80]))
    t.check("told the working folder again at the end, then paste mode off",
            told == [urllib.parse.quote(keep), urllib.parse.quote(os.getcwd())]
            and seen.endswith(osc7(os.getcwd()) + PASTE_OFF), repr(told))


def t_edit_paste_path(t: T) -> None:
    png = os.path.join(t.tmp, "shot.png")
    with open(png, "wb") as fh:
        fh.write(fake_png())
    path = png.encode()
    got, seen = edit_on_pty(t, [b"see this", b"\x1b[200~" + path[:9], path[9:] + b"\x1b[201~", b" ok",
                                b"\x1b[200~/var/folders/x/T/pasted-image-1.png\x1b[201~", b"\x13"])
    t.check("a pasted path is that image at the cursor, a space before it", got == Edited("see this [image 1] ok",
                                                                                         (png,)), repr(got))
    screen = Screen(24, 80).feed(seen.split(FRAME_OFF)[0]).lines()
    t.check("the sentence on the screen once, no stray character", screen.count("see this [image 1] ok") == 1
            and sum(r.count("see this") for r in screen) == 1, repr(screen[:6]))
    t.check("said on the last row: the image; a path from another machine, with what to do",
            "[image 1]: shot.png, 2x1 PNG" in seen
            and "pasted-image-1.png: a path on another machine" in screen[-1], repr(screen[-1]))


def t_edit_paste_base64(t: T) -> None:
    data = fake_png(812, 430) + b"\0" * 3000
    b64 = base64.b64encode(data).decode()
    wrapped = "\r".join(b64[i:i + 76] for i in range(0, len(b64), 76)).encode()     # iTerm2 breaks it with CR
    parts = [wrapped[i:i + 1000] for i in range(0, len(wrapped), 1000)]
    got, seen = edit_on_pty(t, [b"a sentence ", b"\x1b[200~" + parts[0], *parts[1:], b"\x1b[201~", b"\x13"])
    keep = os.path.join(t.tmp, "keep", "pasted-1.png")
    kept = b""
    if os.path.isfile(keep):
        with open(keep, "rb") as fh:
            kept = fh.read()
    t.check("base64 pasted in parts: one image, kept whole", got == Edited("a sentence [image 1]", (keep,))
            and kept == data, repr(got))
    t.check("no base64 ever drawn", b64[:12] not in seen and b64[-40:-20] not in seen, repr(seen[:200]))
    screen = Screen(24, 80).feed(seen.split(FRAME_OFF)[0]).lines()
    t.check("the sentence once, and how the image came", screen.count("a sentence [image 1]") == 1
            and "812x430 PNG, 3 KB, pasted as base64" in seen, repr(screen[:6]))


def t_edit_paste_cut(t: T) -> None:
    b64 = base64.b64encode(fake_png(812, 430) + b"\0" * 3000).decode()
    for cut in (1001, 1002, 1003):      # each a length base64 cannot end at: every way a paste breaks off unaligned
        got, seen = edit_on_pty(t, [b"a sentence", b"\x1b[200~" + b64[:cut].encode() + b"\x1b[201~", b"\x13"])
        t.check(f"base64 cut off at {cut}: no image, no base64 in the text", got == Edited("a sentence", ()),
                repr(got)[:200])
        t.check("none drawn either, and said to paste it again", b64[100:140] not in seen
                and "cut off, the rest missing -- paste it again" in seen, repr(seen[-300:]))
    keep = os.path.join(t.tmp, "keep")
    kept = os.listdir(keep) if os.path.isdir(keep) else []
    t.check("nothing kept", not kept, repr(kept))
    parts = ((0.0, b"\x1b[200~" + b64[:1001].encode()), (0.1, b"\x1b[201~"))
    fixture = fixture_text("a test", Edited("", ()), parts, keep)
    t.check("recorded: a fake PNG's base64 cut off in its place, none of the original",
            b64[100:140] not in fixture and repr(base64.b64encode(fake_png())[:21])[2:-1] in fixture, fixture)
    words = base64.b64encode(b"hello, a text").decode()[:-3]
    t.check("cut-off base64 that is no image: text, as typed", image_from(words, keep) is None)


def t_edit_marks(t: T) -> None:
    png = os.path.join(t.tmp, "a.png")
    with open(png, "wb") as fh:
        fh.write(fake_png())
    got, _ = edit_on_pty(t, [b"\x7f", b"\x13"], text="see [image 1]", images=(png,))
    t.check("Backspace after [image N] takes it out whole, its image with it", got == Edited("see ", ()), repr(got))
    got, _ = edit_on_pty(t, [b"\r", png.encode(), b"\r", b"done", b"\x13"], text="first")
    t.check("a line that is an image's path, ended by Enter: [image N]", got == Edited("first\n[image 1]\ndone",
                                                                                      (png,)), repr(got))
    t.check("images renumbered as their marks appear, an unmarked one left out, a stray mark kept as text",
            _finished("[image 2] a [image 2] [image 9]\n\n", ("x", "y")) == Edited("[image 1] a [image 1] [image 9]",
                                                                                   ("y",)))


def t_edit_vi(t: T) -> None:
    got, _ = edit_on_pty(t, [b"one\rtwo\rthree", b"\x1b", b"k", b"dd", b"x", b"O", b"new", b"\x1bZZ"])
    t.check("Esc, k up, dd, x, O, Esc typed with Z at once, ZZ", got == Edited("one\nnew\nhree", ()), repr(got))
    got, seen = edit_on_pty(t, [b"abc", b"\x1b", b"ZQ"])
    t.check("ZQ throws it away: None, screen restored", got is None and FRAME_ON in seen and FRAME_OFF in seen,
            repr(got))
    got, seen = edit_on_pty(t, [b"abc", b"\x1b", b":wq", b"\r"])
    t.check(":wq and Return saves, the command drawn on the last row, not in the text",
            got == Edited("abc", ()) and "\n:wq\x1b[K" in seen and FRAME_OFF in seen, repr(got))
    t.check("both bands fit an 80-column window whole", cells(EDIT_HINT) < 80 and cells(EDIT_VI_HINT) < 80,
            repr(EDIT_VI_HINT))
    got, _ = edit_on_pty(t, [b"abc", b"\x1b", b":x", b"\r"])
    t.check(":x saves", got == Edited("abc", ()), repr(got))
    got, _ = edit_on_pty(t, [b"abc", b"\x1b", b":wqq", b"\x7f", b"\r"])
    t.check("Backspace on the command line takes back a key: :wqq, Backspace, Return saves", got == Edited("abc", ()),
            repr(got))
    got, _ = edit_on_pty(t, [b"abc", b"\x1b", b":q!", b"\r"])
    t.check(":q! throws it away: None", got is None, repr(got))
    got, seen = edit_on_pty(t, [b"abc", b"\x1b", b":w", b"\r", b"A", b"d", b"\x1b", b":wq", b"\x1b", b"A", b"e",
                                b"\x13"])
    t.check("an unknown command (:w) saves nothing and is said; Esc leaves a command line unrun",
            got == Edited("abcde", ()) and "not an editor command: :w" in seen, repr(got))
    got, seen = edit_on_pty(t, [b"abc", b"\x03"])
    t.check("Ctrl-C raises KeyboardInterrupt, frame left and paste mode off", isinstance(got, KeyboardInterrupt)
            and FRAME_OFF in seen and seen.endswith(PASTE_OFF), repr(got))


def _edit_frames(seen: str, rows: int = 24, columns: int = 80) -> list[tuple[list[str], int, int]]:
    """Every redraw of edit() before FRAME_OFF: (screen lines, 1-based cursor row, 1-based cursor col)."""
    scr = Screen(rows, columns)
    parts = seen.split(FRAME_OFF)[0].split("\x1b[H")
    scr.feed(parts[0])
    out: list[tuple[list[str], int, int]] = []
    for part in parts[1:]:
        scr.feed("\x1b[H" + part)
        out.append((scr.lines(), scr.row + 1, scr.col + 1))
    return out


def t_edit_status_line(t: T) -> None:
    # 1. short text on 24x80: 'abc', Esc, ':wq', Return -- 'abc' stays on its row, ':wq' stands on row 24
    got, seen = edit_on_pty(t, [b"abc", b"\x1b", b":wq", b"\r"], rows=24, columns=80,
                            waits=(0.08, 0.12, 0.12, 0.08))
    frames = _edit_frames(seen, 24, 80)
    before = next((f for f in frames if "abc" in f[0] and not f[0][23]), None)
    during = next((f for f in frames if f[0][23] == ":wq"), None)
    t.check("24x80 short text: 'abc' stays on row 3, ':wq' stands on row 24 with cursor on row 24",
            got == Edited("abc", ()) and before is not None and during is not None
            and before[0][0] == "an answer" and during[0][0] == "an answer"
            and during[0][1] == EDIT_VI_HINT
            and before[0].index("abc") == 2 and during[0].index("abc") == 2
            and before[0][2:23] == during[0][2:23]
            and during[1:] == (24, 4), repr((before, during)))
    # 2. text longer than the window (30 lines on 24x80): Esc, ':wq', Return -- no line moves
    long_text = "\n".join(f"line {i:02d}" for i in range(1, 31))
    got, seen = edit_on_pty(t, [b"\x1b", b":wq", b"\r"], rows=24, columns=80, text=long_text,
                            waits=(0.08, 0.12, 0.08))
    frames = _edit_frames(seen, 24, 80)
    before = next((f for f in frames if f[0][0] == "an answer" and not f[0][23]), None)
    during = next((f for f in frames if f[0][23] == ":wq"), None)
    t.check("24x80 text longer than window: every visible row stays put, ':wq' on row 24",
            got == Edited(long_text, ()) and before is not None and during is not None
            and not before[0][23] and before[0][2:23] == [f"line {i:02d}" for i in range(10, 31)]
            and before[0][0] == during[0][0] and during[0][1] == EDIT_VI_HINT
            and before[0][2:23] == during[0][2:23]
            and during[1:] == (24, 4), repr((before, during)))
    # 3. with INFO on top (short and long INFO on 24x80): 'abc', Esc, ':wq', Return
    for label, info in (("short INFO", "\n".join(f"info {i}" for i in range(1, 6))),
                        ("long INFO", "\n".join(f"info {i:02d}" for i in range(1, 31)))):
        got, seen = edit_on_pty(t, [b"abc", b"\x1b", b":wq", b"\r"], rows=24, columns=80, info=info,
                                waits=(0.08, 0.12, 0.12, 0.08))
        frames = _edit_frames(seen, 24, 80)
        before = next((f for f in frames if "abc" in f[0] and not f[0][23]), None)
        during = next((f for f in frames if f[0][23] == ":wq"), None)
        hint_row = before[0].index("an answer") + 1 if before is not None and "an answer" in before[0] else -1
        t.check(f"24x80 with {label}: 'abc' and INFO stay on their rows, ':wq' on row 24",
                got == Edited("abc", ()) and before is not None and during is not None and hint_row > 0
                and before[0][:hint_row] == during[0][:hint_row]
                and during[0][hint_row] == EDIT_VI_HINT
                and before[0][hint_row + 1:23] == during[0][hint_row + 1:23]
                and before[0].index("abc") == during[0].index("abc")
                and during[1:] == (24, 4), repr((before, during)))
    # 4. adding an image and an unknown command: messages on row 24, text stays on its row, cursor in text
    png = os.path.join(t.tmp, "shot.png")
    with open(png, "wb") as fh:
        fh.write(fake_png())
    got, seen = edit_on_pty(t, [b"abc", b"\x1b[200~" + png.encode() + b"\x1b[201~", b"\x1b", b":w", b"\r", b"\x13"],
                            rows=24, columns=80, waits=(0.08, 0.08, 0.08, 0.15, 0.08, 0.08))
    frames = _edit_frames(seen, 24, 80)
    after_abc = next((f for f in frames if f[0][2] == "abc" and not f[0][23]), None)
    after_img = next((f for f in frames if f[0][23].startswith("[image 1]: shot.png")), None)
    after_bad = next((f for f in frames if f[0][23].startswith("not an editor command: :w")), None)
    t.check("adding an image and unknown command put messages on row 24 without moving the text",
            got == Edited("abc [image 1]", (png,))
            and after_abc is not None and after_img is not None and after_bad is not None
            and after_img[0][2] == "abc [image 1]" and after_img[1] == 3
            and after_bad[0][2] == "abc [image 1]" and after_bad[1] == 3,
            repr((after_abc, after_img, after_bad)))
    # 5. long text + adding an image: visible lines stay on their exact rows
    got, seen = edit_on_pty(t, [b"\x1b[200~" + png.encode() + b"\x1b[201~", b"\x13"],
                            rows=24, columns=80, text=long_text)
    frames = _edit_frames(seen, 24, 80)
    before_img = next((f for f in frames if f[0][2] == "line 10" and not f[0][23]), None)
    after_img = next((f for f in frames if f[0][23].startswith("[image 1]: shot.png")), None)
    t.check("long text + adding an image: visible rows stay put, message on row 24",
            got == Edited(long_text + " [image 1]", (png,))
            and before_img is not None and after_img is not None
            and before_img[0][2:22] == after_img[0][2:22]
            and after_img[0][22] == "line 30 [image 1]", repr((before_img, after_img)))
    # 6. minimum window height (4 rows): title row 1, keys row 2, text row 3, ':wq' row 4
    got, seen = edit_on_pty(t, [b"abc", b"\x1b", b":wq", b"\r"], rows=4, columns=30,
                            waits=(0.08, 0.08, 0.15, 0.08))
    frames = _edit_frames(seen, 4, 30)
    during_cmd = next((f for f in frames if f[0][3] == ":wq"), None)
    t.check("4-row window: title row 1, text row 3, ':wq' on row 4",
            got == Edited("abc", ()) and during_cmd is not None
            and during_cmd[0][0] == "an answer" and during_cmd[0][2] == "abc"
            and during_cmd[1:] == (4, 4), repr(during_cmd))


def t_edit_window(t: T) -> None:
    text = "\n".join(f"line {i}" for i in range(1, 11)) + "\n" + "x" * 45
    got, seen = edit_on_pty(t, [b"\x1b[A" * 3, b"\x1b[B" * 3, b"\x1b[F", b"\x13"], rows=8, columns=20, text=text)
    t.check("the text kept", got == Edited(text, ()), repr(got))
    screen = Screen(8, 20).feed(seen.split(FRAME_OFF)[0]).lines()
    t.check("a long line wrapped at 19 cells, the window scrolled to the cursor, no row wider",
            screen.count("x" * 19) == 2 and "x" * 7 in screen and "line 1" not in screen
            and all(cells(r) <= 19 for r in screen), repr(screen))


def t_edit_start_line(t: T) -> None:
    lines = [f"line {n}" for n in range(1, 301)]
    lines[119] = "## Design to edit"
    text = "\n".join(lines)
    rows, columns = 10, 60
    for start_line, row, col in ((120, 119, 0), (1, 0, 0), (400, 299, 0), (None, 299, len(lines[-1]))):
        got, seen = edit_on_pty(t, [b"> \x13"], rows=rows, columns=columns, text=text,
                                info="Edit the selected design.", start_line=start_line)
        first_draw = re.search(r"\x1b\[J\x1b\[\d+;\d+H", seen)
        screen = Screen(rows, columns).feed(seen[:first_draw.end()]) if first_draw else Screen(rows, columns)
        t.check(f"start_line={start_line}: initial cursor on line {row + 1}, column {col + 1}",
                screen.lines()[screen.row] == lines[row] and screen.col == col,
                repr((screen.lines(), screen.row, screen.col)))
        line = lines[row]
        expected = "\n".join([*lines[:row], line[:col] + "> " + line[col:], *lines[row + 1:]])
        t.check(f"start_line={start_line}: typing immediately edits line {row + 1}", got == Edited(expected, ()),
                repr(got if not isinstance(got, Edited) else got.text.split("\n")[row]))


def t_edit_info(t: T) -> None:
    # the real case: a question with bold headings, inline code, bullet list and a Markdown table as info=
    item = (
        "One module, `my_task.py`, checks the form with no model, draws it, and refuses a wall of text.\n\n"
        "  **QUESTION**\n"
        "  Is the design done reviewing, to be built?\n\n"
        "  **GIVEN**\n"
        "  - **Stands:** designed and reviewed in 3 gates.\n\n"
        "  **The standard**, the same for a task and a step, in this order:\n\n"
        "  | part | rule | who writes it |\n"
        "  |---|---|---|\n"
        "  | TITLE | what is reached when it is done; one goal; opens with an action word that is no gesture "
        "(not Click, Press, Run); at most 85 cells (characters on the screen); ends in `?` only in a step, when "
        "y or n answers it | the session |\n"
        "  | WHY | what goes wrong until then; at most 85 cells | the session |\n"
        "  | CAREFUL | what the task breaks or stops, such as a restart; starts only on a `y` you type: no "
        "default | the session |\n"
        "  | KEYS | one key line, the same everywhere | the module |\n"
    )
    widths: dict[int, int] = {}
    for cols in (100, 160):
        got, seen = edit_on_pty(t, [b"split, please", b"\x13"], rows=30, columns=cols, info=item)
        t.check(f"info= at {cols} columns: typed text alone comes back, never info",
                got == Edited("split, please", ()), repr(got))
        before_leave = seen.split(FRAME_OFF)[0]
        screen = Screen(30, cols).feed(before_leave).lines()
        sep_rows = [r for r in screen if "┼" in r]
        widths[cols] = cells(sep_rows[0]) if sep_rows else 0
        t.check(f"info= at {cols} columns: table drawn with thin lines, no '# ' and no '|---|', plain code, "
                "hanging bullet, typed text below",
                bool(sep_rows) and any("part" in r and "rule" in r and "who writes it" in r and "│" in r for r in screen)
                and any("TITLE" in r and "the session" in r for r in screen)
                and not any(r.lstrip().startswith("# ") for r in screen)
                and not any("|---|" in r for r in screen)
                and not any("┌" in r for r in screen)
                and "split, please" in screen
                and "`my_task.py`" in before_leave
                and "48;5;" not in before_leave and "38;5;" not in before_leave
                and "  - \x1b[1mStands:\x1b[22m" in before_leave
                and all(cells(r) <= cols - 1 for r in screen), "\n".join(screen[:18]))
        restored = Screen(30, cols).feed("prompt$ \r\n" + seen).lines()
        t.check(f"info= at {cols} columns: screen before edit() is back when it ends",
                restored[0] == "prompt$" and "TITLE" not in "\n".join(restored), repr(restored[:4]))
    t.check("at 160 columns the table uses the wider window (not capped at 100)",
            widths[160] > widths[100] > 0, repr(widths))
    # scrolling info= independently while typing below
    long_info = "\n".join(f"detail row {i:03d}" for i in range(1, 61))
    got, seen = edit_on_pty(t, [b"hello", b"\x04", b"\x1b[1;2B", b" world", b"\x13"],
                            rows=20, columns=80, info=long_info)
    screen = Screen(20, 80).feed(seen.split(FRAME_OFF)[0]).lines()
    t.check("scrolling info= (Ctrl+D, Shift+Down) moves the upper pane without disturbing typed text",
            got == Edited("hello world", ()) and "detail row 001" not in screen
            and any("detail row 01" in r for r in screen) and "hello world" in screen
            and any("Ctrl+U/D" in r for r in screen), "\n".join(screen))
    # ADVERSARIAL: a 200-line info still leaves at least 5 lines to write in
    huge_info = "\n".join(f"item line {i:03d}" for i in range(1, 201))
    got, seen = edit_on_pty(t, [b"w1\rw2\rw3\rw4\rw5", b"\x13"], rows=24, columns=80, info=huge_info)
    screen = Screen(24, 80).feed(seen.split(FRAME_OFF)[0]).lines()
    t.check("ADVERSARIAL: a 200-line info leaves at least 5 lines to write in (all 5 visible at once)",
            got == Edited("w1\nw2\nw3\nw4\nw5", ()) and all(f"w{k}" in screen for k in range(1, 6))
            and "item line 001" in screen, "\n".join(screen))


def t_edit_external(t: T) -> None:
    png = os.path.join(t.tmp, "b.png")
    with open(png, "wb") as fh:
        fh.write(fake_png())
    seen = os.path.join(t.tmp, "seen.md")
    script = os.path.join(t.tmp, "editor.sh")
    with open(script, "w") as fh:
        fh.write(f'cp "$1" {shlex.quote(seen)}\nprintf "my answer\\n%s\\n" {shlex.quote(png)} >> "$1"\n')
    got = edit("an answer", t.tmp, "before", info="#7 -- the item\nits second line", editor=f"sh {script}",
               stdin=io.StringIO())
    with open(seen, encoding="utf-8") as fh:
        shown = fh.read()
    t.check("the file: what, the item as '# ' lines, the marker, the text", shown == "# an answer\n# #7 -- the item\n"
            f"# its second line\n{EDIT_MARKER}\nbefore\n", repr(shown))
    t.check("the text below the marker, a path's line [image N]", got == Edited("before\nmy answer\n[image 1]", (png,)),
            repr(got))
    vim = os.path.join(t.tmp, "vim")                     # a script named vim is started as vim is
    argv_seen = os.path.join(t.tmp, "argv")
    with open(vim, "w") as fh:
        fh.write(f'#!/bin/sh\nprintf "%s\\n" "$@" > {shlex.quote(argv_seen)}\n'
                 f'for a; do last=$a; done\ncp "$last" {shlex.quote(seen)}\n')
    os.chmod(vim, 0o755)
    edit("an answer", t.tmp, "before", info="#7 -- the item", editor=shlex.quote(vim), stdin=io.StringIO())
    with open(argv_seen, encoding="utf-8") as fh:
        argv = fh.read().split("\n")[:-1]
    with open(seen, encoding="utf-8") as fh:
        lines = fh.read().split("\n")
    n = int(argv[0][1:]) if argv and re.fullmatch(r"\+[0-9]+", argv[0]) else 0
    t.check("vim: opened on the first line below the marker, in insert mode", len(argv) == 3
            and argv[1] == "+startinsert" and 2 <= n <= len(lines) and lines[n - 2] == EDIT_MARKER
            and lines[n - 1] == "before", repr((argv, lines)))
    got = edit("an answer", t.tmp, "first\nsecond\nthird", info="item\ndetails",
               editor=shlex.quote(vim), start_line=2)
    with open(argv_seen, encoding="utf-8") as fh:
        argv = fh.read().splitlines()
    with open(seen, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    t.check("vim: start_line is relative to the editable text, after the header and marker",
            argv[:2] == ["+6", "+startinsert"] and lines[5] == "second" and got == Edited("first\nsecond\nthird", ()),
            repr((argv, lines, got)))
    t.check("the editor ending non-zero: thrown away", edit("x", t.tmp, editor="sh -c 'exit 1' sh") is None)
    try:
        edit("x", t.tmp, editor="no-such-editor-here")
        t.check("an editor that is not there: ERROR 006", False)
    except Err as e:
        t.check("an editor that is not there: ERROR 006", e.code == "006", e.text)


def t_edit_pipe(t: T) -> None:
    png = os.path.join(t.tmp, "c.png")
    with open(png, "wb") as fh:
        fh.write(fake_png())
    out = io.StringIO()
    got = edit("x", t.tmp, stdin=io.StringIO(f"first\r\n{png}\nlast\n"), stdout=out)
    t.check("no terminal: all of the input, a path's line [image N], nothing drawn",
            got == Edited("first\n[image 1]\nlast", (png,)) and out.getvalue() == "", repr(got))


def t_edit_highlight(t: T) -> None:
    # the real case: "Dear {{$name}}, {{$nmae}}" typed live -- $name in green, $nmae in red, re-coloured per key
    rules: Sequence[Highlight] = [(r"\{\{\$name\}\}", "green"), (r"\{\{\$[^}]+\}\}", "red")]
    got, seen = edit_on_pty(t, [b"Dear {{$name}}, {{$nmae", b"}}", b"\x13"], rows=10, columns=60, highlight=rules)
    before_leave = seen.split(FRAME_OFF)[0]
    t.check("edit: typed live -- $name green, $nmae red once closed, returned text has no escapes",
            isinstance(got, Edited) and got == Edited("Dear {{$name}}, {{$nmae}}", ()) and "\x1b" not in got.text
            and "\x1b[32m{{$name}}\x1b[39m" in before_leave and "\x1b[31m{{$nmae}}\x1b[39m" in before_leave,
            repr((got, before_leave[-240:])))
    # editing $nmae -> $name re-colours it green after the key (3 lefts lands between 'a' and 'e')
    got, seen = edit_on_pty(t, [b"\x1b[D\x1b[D\x1b[D\x7f\x7fam", b"\x13"], rows=10, columns=60,
                            text="Dear {{$nmae}}", highlight=rules)
    frames = seen.split(FRAME_OFF)[0].split("\x1b[H")
    t.check("edit: fixing $nmae to $name changes its colour from red to green immediately",
            isinstance(got, Edited) and got == Edited("Dear {{$name}}", ()) and "\x1b" not in got.text
            and any("\x1b[31m{{$nmae}}\x1b[39m" in f for f in frames)
            and "\x1b[32m{{$name}}\x1b[39m" in frames[-1] and "\x1b[31m" not in frames[-1],
            repr((got, frames[-1])))
    # ADVERSARIAL: a match cut by the row end (columns=12 -> width=11: "Dear {{$nam" | "e}}, {{$nma" | "e}}")
    got, seen = edit_on_pty(t, [b"\x13"], rows=10, columns=12, text="Dear {{$name}}, {{$nmae}}", highlight=rules)
    before_leave = seen.split(FRAME_OFF)[0]
    screen = Screen(10, 12).feed(before_leave).lines()
    t.check("edit wrapped: matches cut by row end coloured on every piece, closed per row, plain text back",
            isinstance(got, Edited) and got == Edited("Dear {{$name}}, {{$nmae}}", ()) and "\x1b" not in got.text
            and "Dear \x1b[32m{{$nam\x1b[39m" in before_leave
            and "\x1b[32me}}\x1b[39m, \x1b[31m{{$nma\x1b[39m" in before_leave
            and "\x1b[31me}}\x1b[39m" in before_leave
            and all(cells(r) <= 11 for r in screen), repr((before_leave, screen)))
    # ADVERSARIAL: patterns matching the empty string do not hang or emit empty wraps
    empty_rules: Sequence[Highlight] = [(r"", "red"), (r"(?=\{\{)", "green"), (r"\b", "red"),
                                        (r"\{\{\$[^}]+\}\}", "red"), (r"a*", "yellow")]
    got, seen = edit_on_pty(t, [b"xaa {{$nmae}}", b"\x13"], rows=10, columns=40, highlight=empty_rules)
    before_leave = seen.split(FRAME_OFF)[0]
    t.check("edit: empty-matching patterns ignored safely, returned text plain",
            isinstance(got, Edited) and got == Edited("xaa {{$nmae}}", ()) and "\x1b" not in got.text
            and "\x1b[33maa\x1b[39m" in before_leave and "\x1b[31m{{$nmae}}\x1b[39m" in before_leave
            and "\x1b[31m\x1b[39m" not in before_leave and "\x1b[33m\x1b[39m" not in before_leave,
            repr((got, before_leave)))
    # invalid pattern/style refused even on non-tty input
    for bad in ([(r"[", "red")], [(r"x", "no-such-style")]):
        try:
            edit("x", t.tmp, stdin=io.StringIO("x"), stdout=io.StringIO(), highlight=bad)
            t.check(f"edit: invalid highlight {bad!r} refused", False)
        except ValueError:
            pass


REPLAY_DIR: Final = "replay"            # beside my_term.py: the fixtures t_replay plays, one session each
REPLAY_GAP: Final = 0.2                 # seconds: a longer pause of the person's is replayed this long


def t_record(t: T) -> None:
    rec = os.path.join(t.tmp, "rec")
    os.environ[RECORD_ENV] = rec
    try:
        RECORD_STARTED.clear()
        recorded(b"see")
        time.sleep(0.05)
        recorded(b"\x1b[200~/x\r")
    finally:
        del os.environ[RECORD_ENV]
        RECORD_STARTED.clear()
    with open(rec, encoding="ascii") as fh:
        parts = recording(fh.read())
    t.check("each input a line: its time since the first, its bytes", [p for _, p in parts] == [b"see", b"\x1b[200~/x\r"]
            and parts[0][0] == 0.0 and parts[1][0] >= 0.04, repr(parts))
    shot = os.path.join(t.tmp, "screenshot.png")
    real = fake_png(812, 430) + b"PRIVATE-PIXELS" * 50          # what a real screenshot would hold
    with open(shot, "wb") as fh:
        fh.write(real)
    b64 = base64.b64encode(real).decode()
    wrapped = "\r".join(b64[i:i + 76] for i in range(0, len(b64), 76)).encode()
    paste = b"\x1b[200~" + wrapped + b"\x1b[201~"
    parts = [(0.0, b"see "), (0.3, b"\x1b[200~" + shot.encode()), (0.31, b"\x1b[201~ and "),
             (0.9, paste[:300]), (1.0, paste[300:600]), (1.1, paste[600:]), (1.5, b"\x13")]
    keep = os.path.join(t.tmp, "keep")
    text = fixture_text("a test", Edited("see [image 1] and [image 2]", (shot, "x")), parts, keep)
    fx = read_fixture(text)
    joined = b"".join(p for _, p in fx.parts)
    t.check("no pasted image in the fixture: its path a mark, its base64 a fake PNG's of its size",
            b"PRIVATE" not in base64.b64decode(re.sub(rb"[^A-Za-z0-9+/=]", b"", joined.split(b"\x1b[200~")[2]
                                                         .split(b"\x1b[201~")[0]))
            and shot.encode() not in joined and b"\x1b[200~" + FIXTURE_PNG + b"\x1b[201~" in joined
            and base64.b64encode(fake_png(812, 430))[:30] in joined.replace(b"\r", b""), repr(joined[:120]))
    t.check("the parts and their times as recorded, the text and the count kept",
            [w for w, _ in fx.parts] == [w for w, _ in parts] and fx.expect == "see [image 1] and [image 2]"
            and fx.images == 2 and fx.parts[-1][1] == b"\x13", repr(fx.parts[:3]))
    t.check("the base64 paste, spread over its parts, is exactly a fake PNG of the image's size",
            b"".join(p for _, p in fx.parts[3:6]).replace(b"\r", b"")
            == b"\x1b[200~" + base64.b64encode(fake_png(812, 430)) + b"\x1b[201~", repr(fx.parts[3:6]))
    try:
        read_fixture("# expect: \"x\"\n0.000 nonsense\n")
        t.check("a bad fixture: ERROR 008 or 007", False)
    except Err as e:
        t.check("a bad fixture: ERROR 008 or 007", e.code in ("007", "008"), e.text)


def t_replay(t: T) -> None:
    folder = t.beside(REPLAY_DIR)
    if folder is None:
        return
    names = sorted(f for f in os.listdir(folder) if f.endswith(".txt"))
    t.check(f"fixtures in {REPLAY_DIR}/", bool(names))
    png = os.path.join(t.tmp, "pasted.png")
    with open(png, "wb") as fh:
        fh.write(fake_png(812, 430))
    for name in names:
        with open(os.path.join(folder, name), encoding="ascii") as fh:
            fx = read_fixture(fh.read())
        feed = [p.replace(FIXTURE_PNG, png.encode()) for _, p in fx.parts]
        waits = [min(max(b - a, 0.0), REPLAY_GAP) for a, b in zip([0.0] + [w for w, _ in fx.parts], [w for w, _ in fx.parts])]
        got, seen = edit_on_pty(t, feed, waits=waits)
        t.check(f"{name}: edit() gives back what it gave when recorded", isinstance(got, Edited)
                and got.text == fx.expect and len(got.images) == fx.images, repr(got))
        screen = Screen(24, 80).feed(seen.split(FRAME_OFF)[0]).lines()
        t.check(f"{name}: each line of the text on the screen once", all(
            sum(r.count(line) for r in screen) == 1 for line in fx.expect.split("\n") if line.strip()), repr(screen[:8]))
        t.check(f"{name}: no base64 drawn", "iVBORw0KGgo" not in seen, repr(seen[:200]))


def t_shipped_alone(t: T) -> None:
    # the real case: a tool that imports my_term ships my_term.py without README.md or replay/ beside it,
    # and its run of this suite failed 44 (FileNotFoundError: .../README.md) and 64 ("fixtures in replay/")
    alone = os.path.join(t.tmp, "alone")
    os.mkdir(alone)
    shutil.copy(os.path.realpath(__file__), alone)
    for pattern, title, name in (("catalogue: no argument", "catalogue: no argument, README", "README.md"),
                                 ("replay: each", "replay: each recorded session in replay/ gives what it gave",
                                  REPLAY_DIR),
                                 ("shell: my-term.sh", "shell: my-term.sh key, line, secret, w and b, fallback and no terminal",
                                  "my-term.sh")):
        r = subprocess.run([sys.executable, "-I", "-S", os.path.join(alone, "my_term.py"), "--run-tests", pattern],
                           capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60)
        t.check(f"my_term.py alone: '{title}' passes, its ok line saying {name} was not seen",
                r.returncode == 0 and f"ok 1 - {title} # not seen: {name} not beside my_term.py\n" in r.stdout,
                r.stdout + r.stderr)


def line_on_pty(t: T, value: str, feed: Sequence[bytes], choices: Choices = (), columns: int = 20,
                indent: int = 0, ahead: bytes = b"",
                idle: Callable[[int], None] | None = None) -> tuple[tuple[str, LineEnd] | BaseException, str]:
    """line('name: ', VALUE) on a fake terminal COLUMNS wide, AHEAD typed before it starts and FEED a part
    at a time after it, 80 ms apart: what it gave back -- or raised -- and all it wrote, END after it."""
    fake, saved = raw_pty()
    fcntl.ioctl(fake.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, columns, 0, 0))
    before = termios.tcgetattr(fake.slave)
    stdin, stdout = fake.streams()
    os.write(fake.master, ahead)
    got: list[tuple[str, LineEnd] | BaseException] = []

    def run() -> None:
        try:
            got.append(line("name: ", value, choices, stdin, stdout, indent=indent, idle=idle))
        except (Exception, KeyboardInterrupt) as e:     # noqa: BLE001 -- the test reads what it raised
            got.append(e)
        stdout.write("END")
        stdout.flush()
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    for part in feed:
        time.sleep(0.08)
        os.write(fake.master, part)
    worker.join(5)
    stuck = worker.is_alive()
    if stuck:       # Ctrl-C ends it, so the run fails on what it gave back instead of hanging
        os.write(fake.master, b"\x03")
        worker.join(5)
    mode = termios.tcgetattr(fake.slave)
    termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
    seen = fake.close().decode("utf-8", "replace")
    t.check("line: the terminal's mode put back", mode == before, repr(mode))
    return (TimeoutError("line() still waits") if stuck or not got else got[0]), seen


def t_line_keys(t: T) -> None:
    # the cases of my-docs' t_edit_tty, where line() comes from (its edit_keys)
    for keys, ahead, want, title in (
            ([b"\x7fX\r"], b"", ("abc.pdX", "enter"), "Backspace, then a letter"),
            ([b"\r"], b"", ("abc.pdf", "enter"), "Enter alone keeps VALUE"),
            ([b"\r"], b"Z", ("abc.pdfZ", "enter"), "a key typed ahead is the line's start, never flushed"),
            ([b"ab\x04"], b"", ("abc.pdf", "eof"), "Ctrl-D: eof, VALUE given back"),
            ([b"ab", b"\x1b"], b"", ("abc.pdfab", "esc"), "Esc alone: esc, the line as it stands"),
            ([b"\x1b[D" * 4 + b"_\r"], b"", ("abc_.pdf", "enter"), "four Lefts, then a letter inserted there"),
            ([b"\x02\x02\x06_\r"], b"", ("abc.pd_f", "enter"), "Ctrl-B, Ctrl-F"),
            ([b"\x01\x1b[3~\r"], b"", ("bc.pdf", "enter"), "Home by Ctrl-A, then Delete"),
            ([b"\x1b[H\x1b[C\x0b\r"], b"", ("a", "enter"), "Home, Right, Ctrl-K"),
            ([b"\x1b[D\x1b[D\x15\r"], b"", ("df", "enter"), "Ctrl-U deletes to the start"),
            ([b"\x1b[5~\x1b[A\x1b[B\r"], b"", ("abc.pdf", "enter"), "PgUp and the arrows up and down type nothing")):
        got, _ = line_on_pty(t, "abc.pdf", keys, ahead=ahead)
        t.check(f"line: {title}", got == want, repr(got))
    got, seen = line_on_pty(t, "abc.pdf", [b"\x03"])
    t.check("line: Ctrl-C raises KeyboardInterrupt, the line ended first",
            isinstance(got, KeyboardInterrupt) and Screen(24, 20).feed(seen).lines()[:2] == ["name: abc.pdf", "END"],
            repr((got, seen)))


def t_line_tab(t: T) -> None:
    folders = ["bills_invoices", "bank/one.example", "bank/two.example"]
    for value, keys, want, title in (
            ("bi", b"\t\r", "bills_invoices", "one match: it"),
            ("ba", b"\t\r", "bank/", "as far as the matches agree"),
            ("x", b"\t\r", "x", "no match: the line as it was")):
        got, _ = line_on_pty(t, value, [keys], folders, columns=80)
        t.check(f"line: Tab, {title}", got == (want, "enter"), repr(got))
    _, once = line_on_pty(t, "bank/", [b"\t\r"], folders, columns=80)
    _, twice = line_on_pty(t, "bank/", [b"\t\t\r"], folders, columns=80)
    t.check("line: one Tab with nothing more in common rings, lists nothing",
            "\a" in once and "two.example" not in once, repr(once))
    screen = Screen(24, 80).feed(twice).lines()
    t.check("line: Tab-Tab lists the matches, then the line again below them",
            screen[:5] == ["name: bank/", "  bank/one.example", "  bank/two.example",
                           "name: bank/", "END"], repr(screen[:6]))
    got, seen = line_on_pty(t, "statement_0001_20260702.pdf", [b"\x15\t\t\r"],
                            ["statement_0001_A.pdf", "statement_0001_B.pdf"], columns=80)
    t.check("line: Ctrl-U, then Tab completes from nothing, Tab-Tab lists",
            got == ("statement_0001_", "enter") and "  statement_0001_A.pdf" in seen and "..." not in seen,
            repr((got, seen)))
    _, many = line_on_pty(t, "c", [b"\t\t\r"], [f"c{i:02}" for i in range(25)], columns=80)
    screen = Screen(30, 80).feed(many).lines()
    t.check("line: Tab-Tab lists 20, then '... 5 more'",
            "  c19" in screen and "  c20" not in screen and "  ... 5 more" in screen, repr(screen))

    def words(before: str) -> list[str]:
        return [before.rsplit(" ", 1)[0] + " " + w for w in ("two", "one")] if " " in before else ["bank "]
    got, _ = line_on_pty(t, "", [b"\t", b"t\t\r"], words, columns=80)
    t.check("line: CHOICES a function of the text before the cursor", got == ("bank two", "enter"), repr(got))


def t_line_rows(t: T) -> None:
    long = "abcdefghijklmnopqrstuvwxyz0123"
    got, seen = line_on_pty(t, long, [b"\x01X\x05\x7f\r"], indent=2)
    screen = Screen(24, 20).feed(seen).lines()
    t.check("line: Home and End across rows, at 20 columns", got == ("X" + long[:-1], "enter"), repr(got))
    t.check("line: the rows after the first INDENT in, each drawn once, what follows below them",
            screen[:3] == ["name: Xabcdefghijklm", "  nopqrstuvwxyz012", "END"], repr(screen[:4]))
    got, seen = line_on_pty(t, "x" * 14, [b"\r"])
    screen = Screen(24, 20).feed(seen).lines()
    t.check("line: a line that fills its row exactly -- what follows on the next row, none left empty",
            screen[:2] == ["name: " + "x" * 14, "END"], repr(screen[:3]))
    calls: list[int] = []

    def idle(fd: int) -> None:
        calls.append(fd)
        select.select([fd], [], [])
    got, _ = line_on_pty(t, "abc", [b"d", b"\r"], idle=idle)
    t.check("line: IDLE called with the input's descriptor while each key is awaited",
            got == ("abcd", "enter") and len(calls) >= 2 and len(set(calls)) == 1, repr((got, calls)))


def t_line_pipe(t: T) -> None:
    out = io.StringIO()
    got = [line("name: ", "abc", stdin=io.StringIO(text), stdout=out)
           for text in ("\n", "new.pdf\n", "\x1b\n", "", "last")]
    t.check("line: input that is no terminal -- an empty line VALUE, a line the answer, ESC esc, the end eof",
            got == [("abc", "enter"), ("new.pdf", "enter"), ("abc", "esc"), ("abc", "eof"), ("last", "enter")],
            repr(got))
    t.check("line: the prompt and VALUE written for each", out.getvalue() == "name: abc\n" * 5, repr(out.getvalue()))
    calls: tuple[tuple[Callable[[], object], str], ...] = (
        (lambda: line("a\nb", stdin=io.StringIO("\n"), stdout=io.StringIO()), "a prompt not printable"),
        (lambda: line("p: ", stdin=io.StringIO("\n"), stdout=io.StringIO(), indent=-1), "a negative indent"),
        (lambda: line("p: ", stdin=io.StringIO("\n"), stdout=io.StringIO(), width=2, indent=2),
         "a width no more than the indent"))
    for call, title in calls:
        try:
            call()
            refused = False
        except ValueError:
            refused = True
        t.check(f"line: {title} refused", refused)


def t_line_spans(t: T) -> None:
    text = "a" * 40
    spans = _spans(text, 10, 2)
    at = {i: (r, (2 if r else 0) + i - a) for r, (a, b) in enumerate(spans) for i in range(a, b)}
    want = {x: (0, x) if x < 10 else (1 + (x - 10) // 8, 2 + (x - 10) % 8) for x in range(40)}
    t.check("line: rows after the first 2 in at 10 columns, 8 wide -- as a column beside a page wraps",
            at == want, repr(spans))
    t.check("line: no indent, the rows as the editor has them", _spans(text, 10) == [(0, 10), (10, 20), (20, 30),
                                                                                     (30, 40)], repr(_spans(text, 10)))
    t.check("line: a wide character that does not fit goes to the next row",
            _spans("ab" + "漢" * 5, 5, 1) == [(0, 3), (3, 5), (5, 7)], repr(_spans("ab" + "漢" * 5, 5, 1)))


def t_line_common_start(t: T) -> None:
    for words, want in ((["bank/a", "bank/b"], "bank/"), (["x"], "x"), ([], ""), (["ab", "abc", "b"], ""),
                        (["Bä", "Bäz"], "Bä")):
        t.check(f"line: common_start({words!r}) is {want!r}", common_start(words) == want, repr(common_start(words)))
    with open(os.path.realpath(__file__), encoding="utf-8") as fh:
        source = fh.read()
    t.check("line: no os.path.commonprefix (deprecated in 3.15: its warning would land on the screen)",
            "os.path." + "commonprefix(" not in source)


def secret_on_pty(t: T, feed: Sequence[bytes], write: Write | None = None,
                  ) -> tuple[str | Edited | BaseException | None, str]:
    """secret('Password: ', write=WRITE) on a fake terminal, FEED sent 60 ms
    apart (150 with WRITE: an editor starts): what it returned (or raised)
    and everything written to the terminal."""
    fake, saved = raw_pty()
    fcntl.ioctl(fake.slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    before = termios.tcgetattr(fake.slave)
    stdin, stdout = fake.streams()
    got: list[str | Edited | BaseException | None] = []

    def run() -> None:
        try:
            got.append(secret("Password: ", stdin, stdout, write=write))
        except (Exception, KeyboardInterrupt) as e:     # noqa: BLE001 -- the test reads what it raised
            got.append(e)
        stdout.write("END")
        stdout.flush()
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    for part in feed:
        time.sleep(0.06 if write is None else 0.15)
        os.write(fake.master, part)
    worker.join(5)
    stuck = worker.is_alive()
    if stuck:
        os.write(fake.master, b"\x03")
        worker.join(5)
    mode = termios.tcgetattr(fake.slave)
    termios.tcsetattr(fake.slave, termios.TCSANOW, saved)
    seen = fake.close().decode("utf-8", "replace")
    t.check("secret: the terminal's mode put back", mode == before, repr(mode))
    return (TimeoutError("secret() still waits") if stuck or not got else got[0]), seen


def t_secret(t: T) -> None:
    got, seen = secret_on_pty(t, [b"s3cr3t!\xc3\xa9\r"])
    t.check("secret: returns the hidden line (UTF-8 too), typed text never on screen",
            got == "s3cr3t!é" and "Password: " in seen and "s3cr3t" not in seen and "é" not in seen,
            repr((got, seen)))
    got, seen = secret_on_pty(t, [b"wrong\x15abx\x7fc\x1b[D\x1b_Gi=0;OK\x1b\\d\r"])
    t.check("secret: Ctrl-U, Backspace, arrows and terminal replies handled without echo",
            got == "abcd" and all(w not in seen for w in ("wrong", "abx", "abcd")), repr((got, seen)))
    got, seen = secret_on_pty(t, [b"hidden\x03"])
    t.check("secret: Ctrl-C raises KeyboardInterrupt, typed text never shown",
            isinstance(got, KeyboardInterrupt) and "hidden" not in seen, repr((got, seen)))
    got, seen = secret_on_pty(t, [b"hidden\x04"])
    t.check("secret: Ctrl-D raises EOFError, typed text never shown",
            isinstance(got, EOFError) and "hidden" not in seen, repr((got, seen)))
    rec = os.path.join(t.tmp, "rec")
    os.environ[RECORD_ENV] = rec
    try:
        RECORD_STARTED.clear()
        got, _ = secret_on_pty(t, [b"topsecret\r"])
    finally:
        os.environ.pop(RECORD_ENV, None)
        RECORD_STARTED.clear()
    recorded_bytes = open(rec, "rb").read() if os.path.exists(rec) else b""
    t.check("secret: MY_TERM_RECORD never records the secret",
            got == "topsecret" and b"topsecret" not in recorded_bytes and recorded_bytes == b"",
            repr((got, recorded_bytes)))
    out = io.StringIO()
    piped = secret("pw: ", stdin=io.StringIO("p1p3d\n"), stdout=out)
    t.check("secret: non-terminal reads one line without writing it back",
            piped == "p1p3d" and out.getvalue() == "pw: \n", repr((piped, out.getvalue())))
    try:
        secret("pw: ", stdin=io.StringIO(""), stdout=io.StringIO())
        t.check("secret: closed non-terminal input raises EOFError", False)
    except EOFError:
        pass
    try:
        secret("pw\n", stdin=io.StringIO("x\n"), stdout=io.StringIO())
        t.check("secret: non-printable prompt refused", False)
    except ValueError:
        pass


def t_secret_write(t: T) -> None:
    # a password question answered with words: w and b may be the password, so the keys are two no password holds
    offer = Write("a note on the password", os.path.join(t.tmp, "keep"))
    keys = "Password [Ctrl+W] write [⎋] back: "
    got, seen = secret_on_pty(t, [b"halfway", b"\x17", b"why this one?", b"\x13"], offer)
    t.check("secret write=: Ctrl+W gives the words written, nothing of the secret half typed in them or on the screen",
            got == Edited("why this one?", ()) and keys in seen and "halfway" not in seen, repr((got, seen)))
    got, seen = secret_on_pty(t, [b"w\r"], offer)
    t.check("secret write=: asked again, the password w is w, never shown", got == "w" and seen.count(keys) == 1
            and seen.replace(keys, "").strip() == "END", repr((got, seen)))
    got, _ = secret_on_pty(t, [b"wb bw\r"], offer)
    t.check("secret write=: w and b inside a secret are the secret's", got == "wb bw", repr(got))
    got, seen = secret_on_pty(t, [b"halfway", b"\x1b"], offer)
    t.check("secret write=: Esc goes back, None, no secret", got is None and "halfway" not in seen, repr((got, seen)))
    got, seen = secret_on_pty(t, [b"halfway", b"\x17", b"gone", b"\x1b", b"ZQ", b"b\r"], offer)
    t.check("secret write=: a note thrown away asks again, nothing typed before it in the answer",
            got == "b" and seen.count(keys) == 2 and "halfway" not in seen, repr((got, seen)))
    got, seen = secret_on_pty(t, [b"ab\x1b[D\x1b_Gi=0;OK\x1b\\c\r"], offer)
    t.check("secret write=: an arrow or a terminal's answer is no Esc", got == "abc", repr((got, seen)))
    got, seen = secret_on_pty(t, [b"ab\x17", b"\x1b", b"", b"", b"c\r"])      # c well after Esc: no Alt+c
    t.check("secret without write=: Ctrl+W and Esc do nothing, no key named", got == "abc" and "[" not in seen,
            repr((got, seen)))
    rec = os.path.join(t.tmp, "rec")
    os.environ[RECORD_ENV] = rec
    try:
        RECORD_STARTED.clear()
        got, _ = secret_on_pty(t, [b"halfway", b"\x17", b"note", b"\x13"], offer)
    finally:
        os.environ.pop(RECORD_ENV, None)
        RECORD_STARTED.clear()
    recorded_bytes = b"".join(data for _, data in recording(open(rec, encoding="ascii").read()))
    t.check("secret write=: MY_TERM_RECORD never gets the secret half typed",
            got == Edited("note", ()) and recorded_bytes == b"note\x13", repr((got, recorded_bytes)))
    out = io.StringIO()
    piped = [secret("pw: ", io.StringIO(line), out, write=offer) for line in ("w\n", "\x17\n", "\x1b\n")]
    t.check("secret write=: a pipe's line is the secret, whatever it holds, no key named",
            piped == ["w", "\x17", "\x1b"] and out.getvalue() == "pw: \n" * 3, repr((piped, out.getvalue())))


def proc_on_pty(argv: Sequence[str], feed: Sequence[tuple[float, bytes]],
                env: Mapping[str, str] | None = None, cwd: str | None = None) -> tuple[int, str, str, str]:
    """Run ARGV with a fresh pty as its controlling terminal (/dev/tty) and
    stdin=/dev/null, stdout/stderr captured; send FEED (delay, bytes) to the
    pty master and return (rc, stdout, stderr, pty_screen)."""
    master, slave = os.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
    seen = bytearray()
    stop = threading.Event()

    def drain() -> None:
        while not stop.is_set():
            if not select.select([master], [], [], 0.02)[0]:
                continue
            try:
                chunk = os.read(master, 65536)
            except OSError:
                return
            if not chunk:
                return
            seen.extend(chunk)

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()

    def setup() -> None:
        os.setsid()
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)

    proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=dict(env) if env is not None else None, cwd=cwd, preexec_fn=setup,
                            pass_fds=(slave,))
    try:
        for wait, part in feed:
            if wait:
                time.sleep(wait)
            if proc.poll() is not None:
                break
            os.write(master, part)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate(timeout=5)
    finally:
        time.sleep(0.05)
        stop.set()
        reader.join(2)
        os.close(slave)
        os.close(master)
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"), seen.decode("utf-8", "replace")


def t_cli_prompt(t: T) -> None:
    me = os.path.realpath(__file__)
    notes = os.path.join(t.tmp, "notes")
    rc, out, err, screen = proc_on_pty(
        [sys.executable, "-I", "-S", me, "key", "--tty", "/dev/tty", "--notes", notes, "--", "y n", "Continue?"],
        [(0.2, b"w"), (0.25, b"cli note"), (0.15, b"\x13"), (0.25, b"y")],
    )
    note_text = open(os.path.join(notes, "note.txt"), encoding="utf-8").read() if os.path.isfile(
        os.path.join(notes, "note.txt")) else ""
    t.check("cli key: w writes a note and asks again, y gives y, rc 0",
            rc == 0 and out == "y\n" and note_text == "cli note\n" and "Continue?" in screen
            and "[y]es [n]o [w]rite [b]ack:" in screen and "note saved:" in screen,
            repr((rc, out, err, note_text, screen[-200:])))
    rc, out, err, _ = proc_on_pty(
        [sys.executable, "-I", "-S", me, "key", "--tty", "/dev/tty", "--notes", notes, "--", "y n", "Continue?"],
        [(0.2, b"b"), (0.25, b"send back"), (0.15, b"\x13")],
    )
    back_text = open(os.path.join(notes, "back.txt"), encoding="utf-8").read() if os.path.isfile(
        os.path.join(notes, "back.txt")) else ""
    t.check("cli key: b writes words and gives b, rc 0",
            rc == 0 and out == "b\n" and back_text == "send back\n", repr((rc, out, err, back_text)))
    rc, out, err, _ = proc_on_pty(
        [sys.executable, "-I", "-S", me, "line", "--tty", "/dev/tty", "--", "Name: ", "old.txt"],
        [(0.2, b"\x7f\x7f\x7fmd\r")],
    )
    t.check("cli line: edits value in place, prints on stdout, rc 0", rc == 0 and out == "old.md\n", repr((rc, out, err)))
    rc, out, err, _ = proc_on_pty(
        [sys.executable, "-I", "-S", me, "line", "--tty", "/dev/tty", "--", "Name: ", "old.txt"],
        [(0.2, b"\x1b")],
    )
    t.check("cli line: Esc returns 1, nothing on stdout", rc == 1 and out == "", repr((rc, out, err)))
    rc, out, err, screen = proc_on_pty(
        [sys.executable, "-I", "-S", me, "secret", "--tty", "/dev/tty", "--", "Password: "],
        [(0.2, b"hunter2!\r")],
    )
    t.check("cli secret: returns hidden line, typed text not on screen",
            rc == 0 and out == "hunter2!\n" and "Password: " in screen and "hunter2" not in screen,
            repr((rc, out, err, screen)))
    for args in (["key", "y n", "Continue?"], ["line", "Name: "], ["secret", "Password: "]):
        r = subprocess.run([sys.executable, "-I", "-S", me, *args], input="y\n", capture_output=True, text=True,
                           start_new_session=True, timeout=15)
        t.check(f"cli {args[0]}: no terminal -> rc 2, nothing on stdout",
                r.returncode == 2 and r.stdout == "" and "ERROR 012 [2]:" in r.stderr, repr((r.returncode, r.stdout, r.stderr)))


def t_shell_prompts(t: T) -> None:
    sh_lib = t.beside("my-term.sh")
    if sh_lib is None:
        return
    dash = shutil.which("dash")
    t.check("dash is installed", dash is not None)
    if dash is None:
        return
    tool_dir = os.path.join(t.tmp, "tool")
    os.mkdir(tool_dir)
    os.symlink(sh_lib, os.path.join(tool_dir, "my-term.sh"))
    tool = os.path.join(tool_dir, "demo.sh")
    with open(tool, "w", encoding="utf-8") as fh:
        fh.write(
            '#!/bin/dash\n'
            '_d=$(dirname "$0")\n'
            '. "$_d/my-term.sh"\n'
            'cmd=$1; shift\n'
            '"$cmd" "$@"\n'
        )
    os.chmod(tool, 0o755)
    env = {**os.environ, "MY_TERM_PYTHON": sys.executable}
    notes = os.path.join(t.tmp, "sh-notes")
    # 1. term_key with y and n: w writes a note and asks again, y gives y, rc 0
    rc, out, err, screen = proc_on_pty(
        [dash, tool, "term_key", "--notes", notes, "y n", "Continue?"],
        [(0.2, b"w"), (0.25, b"a shell note"), (0.15, b"\x13"), (0.25, b"y")],
        env=env,
    )
    note_text = open(os.path.join(notes, "note.txt"), encoding="utf-8").read() if os.path.isfile(
        os.path.join(notes, "note.txt")) else ""
    t.check("my-term.sh term_key: w writes a note and asks again, y gives y, rc 0",
            rc == 0 and out == "y\n" and note_text == "a shell note\n" and "[y]es [n]o [w]rite [b]ack:" in screen,
            repr((rc, out, err, note_text, screen[-200:])))
    # 2. term_key: b writes words and gives b; discarded b asks again and n gives n
    rc, out, err, _ = proc_on_pty(
        [dash, tool, "term_key", "--notes", notes, "y n", "Continue?"],
        [(0.2, b"b"), (0.25, b"send it back"), (0.15, b"\x13")],
        env=env,
    )
    back_text = open(os.path.join(notes, "back.txt"), encoding="utf-8").read() if os.path.isfile(
        os.path.join(notes, "back.txt")) else ""
    t.check("my-term.sh term_key: b writes words and gives b, rc 0",
            rc == 0 and out == "b\n" and back_text == "send it back\n", repr((rc, out, err, back_text)))
    rc, out, err, _ = proc_on_pty(
        [dash, tool, "term_key", "--notes", notes, "y n", "Continue?"],
        [(0.2, b"b"), (0.25, b"\x1b"), (0.15, b"ZQ"), (0.25, b"n")],
        env=env,
    )
    t.check("my-term.sh term_key: discarded b asks again, n gives n", rc == 0 and out == "n\n", repr((rc, out, err)))
    # 3. custom pipe-separated multi-word labels
    rc, out, err, screen = proc_on_pty(
        [dash, tool, "term_key", "S=sidecar|M=merge|g=all rest", "Mode:"],
        [(0.2, b"g")],
        env=env,
    )
    t.check("my-term.sh term_key: pipe-separated multi-word labels",
            rc == 0 and out == "g\n" and "[S] sidecar" in screen and "[g] all rest" in screen,
            repr((rc, out, err, screen)))
    # 4. term_line
    rc, out, err, _ = proc_on_pty(
        [dash, tool, "term_line", "Name: ", "old.txt"],
        [(0.2, b"\x7f\x7f\x7fmd\r")],
        env=env,
    )
    t.check("my-term.sh term_line: edits value in place, prints on stdout", rc == 0 and out == "old.md\n",
            repr((rc, out, err)))
    # 5. term_secret: typed text not on screen
    rc, out, err, screen = proc_on_pty(
        [dash, tool, "term_secret", "Password: "],
        [(0.2, b"s3cr3t-sh!\r")],
        env=env,
    )
    t.check("my-term.sh term_secret: returns hidden line, typed text not on screen",
            rc == 0 and out == "s3cr3t-sh!\n" and "Password: " in screen and "s3cr3t" not in screen,
            repr((rc, out, err, screen)))
    # 6. No terminal: rc not 0, nothing read from piped stdin
    check_unread = (
        f'. "{os.path.join(tool_dir, "my-term.sh")}"\n'
        'out=$(term_key "y n" "Q?"); rc1=$?\n'
        'out2=$(term_line "L: "); rc2=$?\n'
        'out3=$(term_secret "S: "); rc3=$?\n'
        'IFS= read -r left\n'
        'printf "%s|%s|%s|%s|%s|%s|%s\\n" "$rc1" "$rc2" "$rc3" "$out" "$out2" "$out3" "$left"\n'
    )
    r = subprocess.run([dash, "-c", check_unread], input="untouched\n", capture_output=True, text=True,
                       start_new_session=True, env=env, timeout=15)
    t.check("my-term.sh no terminal: rc not 0, stdout empty, piped stdin untouched",
            r.stdout == "2|2|2||||untouched\n", repr((r.returncode, r.stdout, r.stderr)))
    # 7. Plain-read fallback (no python3): term_key (w + ask again + y, b), term_line, term_secret (hidden), no tty
    fb_env = {**os.environ, "MY_TERM_PYTHON": ""}
    fb_notes = os.path.join(t.tmp, "fb-notes")
    rc, out, err, screen = proc_on_pty(
        [dash, tool, "term_key", "--notes", fb_notes, "y n", "Continue?"],
        [(0.15, b"x\n"), (0.15, b"w\n"), (0.15, b"fb note\n"), (0.15, b"y\n")],
        env=fb_env,
    )
    fb_note_text = open(os.path.join(fb_notes, "note.txt"), encoding="utf-8").read() if os.path.isfile(
        os.path.join(fb_notes, "note.txt")) else ""
    t.check("my-term.sh fallback term_key: refuses x, w writes note and asks again, y gives y",
            rc == 0 and out == "y\n" and fb_note_text == "fb note\n" and "'x' is no key here" in screen,
            repr((rc, out, err, fb_note_text, screen)))
    rc, out, err, _ = proc_on_pty(
        [dash, tool, "term_key", "--notes", fb_notes, "y n", "Continue?"],
        [(0.15, b"b\n"), (0.15, b"fb back\n")],
        env=fb_env,
    )
    fb_back_text = open(os.path.join(fb_notes, "back.txt"), encoding="utf-8").read() if os.path.isfile(
        os.path.join(fb_notes, "back.txt")) else ""
    t.check("my-term.sh fallback term_key: b writes back note and gives b",
            rc == 0 and out == "b\n" and fb_back_text == "fb back\n", repr((rc, out, err, fb_back_text)))
    rc, out, err, _ = proc_on_pty(
        [dash, tool, "term_line", "Name: ", "def.txt"],
        [(0.15, b"\n")],
        env=fb_env,
    )
    t.check("my-term.sh fallback term_line: empty keeps default", rc == 0 and out == "def.txt\n", repr((rc, out, err)))
    rc, out, err, screen = proc_on_pty(
        [dash, tool, "term_secret", "Password: "],
        [(0.15, b"fb-h1dd3n!\n")],
        env=fb_env,
    )
    t.check("my-term.sh fallback term_secret: returns hidden line, typed text not on screen",
            rc == 0 and out == "fb-h1dd3n!\n" and "Password: " in screen and "fb-h1dd3n" not in screen,
            repr((rc, out, err, screen)))
    r = subprocess.run([dash, "-c", check_unread], input="still-here\n", capture_output=True, text=True,
                       start_new_session=True, env=fb_env, timeout=15)
    t.check("my-term.sh fallback no terminal: rc not 0, piped stdin untouched",
            r.stdout == "2|2|2||||still-here\n", repr((r.returncode, r.stdout, r.stderr)))


def t_guard(t: T) -> None:
    defined = {n for n in globals() if n.startswith("t_")}
    listed = {f.__name__ for _, f in TESTS}
    t.check("every test function is in the run list, and only those", defined == listed, repr(defined ^ listed))


def t_guard_reads(t: T) -> None:
    # the real case: with key_mode's TCSAFLUSH, t_prompt_controls' bare os.read of the pty waited for keys the flush
    # had thrown away -- the gate printed nothing more for 30 minutes
    import inspect      # here only: import my_term pays nothing for it
    bare = "os." + "read("
    reading = sorted(n for n, f in globals().items() if callable(f) and getattr(f, "__module__", "") == __name__
                     and n.startswith("t_") and bare in inspect.getsource(f))
    t.check("no test reads a file descriptor but through read_within, with its deadline", not reading, repr(reading))


TESTS: Final[Sequence[tuple[str, Callable[[T], None]]]] = (
    ("prompt: key line and input", t_prompt),
    ("prompt: walk marks quiet keys and layout", t_prompt_walk),
    ("prompt: the key chosen before, its letter green", t_prompt_chosen),
    ("prompt: plain_mark draws a mark's words outside the line's style", t_prompt_plain_mark),
    ("prompt: alias discard and resize", t_prompt_controls),
    ("prompt: q quits, Q cancels and asks when typed work would be lost, C is no key", t_prompt_quit),
    ("prompt: b back is a shared key, override refused", t_prompt_back),
    ("prompt: a key not offered is told with the key that does its work", t_prompt_no_key),
    ("prompt: write= offers w, the editor behind it", t_prompt_write),
    ("prompt: w again opens on the words given before", t_prompt_write_again),
    ("prompt: w in my own editor on a terminal", t_prompt_write_own),
    ("prompt: split input and terminal mode", t_prompt_fragments),
    ("prompt: Esc, Return, Ctrl-D, page keys", t_prompt_keys),
    ("prompt: input that is no terminal, a key per line", t_prompt_pipe),
    ("prompt: sys.stdin and sys.stdout as text streams, replaced by a test", t_prompt_streams),
    ("prompt: one label for a group of keys", t_prompt_groups),
    ("prompt: a wrapped line indented", t_prompt_indent),
    ("prompt: a submenu offers its keys and Esc", t_prompt_submenu),
    ("prompt: keys typed while the terminal answers are kept", t_typed_ahead),
    ("prompt: drop_pending drops typed-ahead keys and late replies, a pipe keeps its lines", t_drop_pending),
    ("prompt: space with a caller's label is its own key, drawn by its name", t_prompt_space),
    ("prompt: read(fresh=True) takes only a key typed after the line was drawn", t_prompt_fresh),
    ("prompt: read(fresh=True) on a terminal gone meanwhile is the end of the input", t_prompt_fresh_gone),
    ("ask: ended without the answer, a record says how long and why", t_unanswered),
    ("ask: an answer that comes after a tool ended is not left to the shell", t_owed),
    ("picture answer: iTerm2's ESC _G...ESC \\ is no key, in a prompt and the editor", t_picture_answer),
    ("show: clear_images deletes every picture drawn", t_clear_images),
    ("wake: Prompt's reader returns WOKE for a readable wake fd, keys first", t_wake),
    ("prompt: read(wake=) returns KEY_WAKE, a key typed first", t_prompt_wake),
    ("widen: the window asked for more columns", t_widen),
    ("busy: the scanner runs back and forth", t_busy_scanner),
    ("busy: on a terminal, a line in place, then the result", t_busy_terminal),
    ("busy: not a terminal, the result line alone", t_busy_not_a_terminal),
    ("frame: alternate screen, cleared per view, left on Ctrl-C", t_frame),
    ("frame: left, erased below the cursor -- no tails of the last view", t_frame_leave_erases),
    ("frame: nested Frame shares the outer alternate screen", t_frame_nested),
    ("busy: the block raises, the line cleared", t_busy_raises),
    ("cell size: direct and tmux", t_cell_size),
    ("kind: XTVERSION's answer names the terminal", t_kind_of),
    ("detect: directly, by XTVERSION", t_detect_direct),
    ("detect: a terminal without XTVERSION ends the wait at DA1", t_detect_no_xtversion),
    ("detect: answers that come late over ssh are waited for, never echoed", t_detect_late),
    ("detect: cells() counts ⚠️ as the terminal moved for it", t_detect_emoji_cells),
    ("detect: a silent terminal is other, after the wait", t_detect_silent),
    ("detect: inside tmux, tmux is asked", t_detect_tmux),
    ("detect: not a terminal", t_detect_not_a_terminal),
    ("mark: the terminal's text colour (OSC 10) never a level's", t_mark_foreground),
    ("mark: each scale's levels pairwise different, whatever the text colour", t_mark_scales),
    ("paste: a path to an image file here", t_image_from_file),
    ("paste: a path from another machine", t_image_from_elsewhere),
    ("paste: base64 becomes a kept file", t_image_from_base64),
    ("paste: words are text, base64 or not", t_image_from_words),
    ("paste: image types by their bytes", t_image_suffix),
    ("show: kitty escapes, chunked", t_kitty),
    ("show: directly", t_show_direct),
    ("show: inside tmux, placed through passthrough", t_show_tmux),
    ("show: inside tmux, no place found", t_show_tmux_no_place),
    ("cli: --version, errors, show", t_cli),
    ("cli: an unexpected failure, its trace in a file", t_cli_unexpected),
    ("cli: --run-tests --list and --titles, as the commit gate asks them", t_cli_run_list),
    ("cli: key, line and secret on a pty and without a terminal", t_cli_prompt),
    ("cli: import my_term loads only what every start needs", t_import_light),
    ("catalogue: no argument, README", t_catalogue),
    ("render: cells, paint, plain", t_render_cells),
    ("tag: filled, measured, wrapped, readable", t_tag),
    ("where: who @ host and whether it runs from here, width and terminal marks", t_where),
    ("cut: in one pass, the loop's result -- 32 cuts of a 1000-char line in 120 cells under 0.25 s", t_cut),
    ("render: wrapping, lists, boxes, in a pipe", t_render_wrap),
    ("wrap: literal text, never Markdown, every row fits", t_wrap),
    ("render: emphasis and headings on a terminal", t_render_style),
    ("render: headings indent their section and hang bullets under their text", t_render_heading_indent),
    ("render: tables", t_render_table),
    ("render: fenced blocks", t_render_fence),
    ("render: sample from a shell", t_render_sample),
    ("view: full-screen scrolling keys, q restores screen, Ctrl-C, nested Frame", t_view_scroll),
    ("view: case-insensitive / and ? search, n/N, wrapping, highlight", t_view_search),
    ("view: Markdown at 100 and 160 columns -- walk look, bullets, thin-line table", t_view_markdown),
    ("view: pipe and cli view <FILE>", t_view_pipe),
    ("view: caller highlight patterns, overlaps, empty matches and wrapped rows", t_view_highlight),
    ("edit: lines, arrows, Backspace and Delete across them", t_edit_lines),
    ("OSC 7: a folder as the terminal is told it", t_osc7),
    ("edit: the terminal told its folder (OSC 7)", t_edit_osc7),
    ("edit: an image pasted as its path", t_edit_paste_path),
    ("edit: an image pasted as base64, in parts", t_edit_paste_base64),
    ("edit: an image's base64 cut off", t_edit_paste_cut),
    ("edit: image marks, a path's line, numbering", t_edit_marks),
    ("edit: vi keys, ZQ, :wq :x :q!, Ctrl-C", t_edit_vi),
    ("edit: vi's command line and messages stand on the last row without moving the text", t_edit_status_line),
    ("edit: a small window wraps and scrolls", t_edit_window),
    ("edit: start line in a 300-line document", t_edit_start_line),
    ("edit: full-screen info= rendered as Markdown, scrolled on its own, 200 lines leave 5 to write", t_edit_info),
    ("edit: in an external editor", t_edit_external),
    ("edit: input that is no terminal", t_edit_pipe),
    ("edit: caller highlight patterns re-coloured per key, empty matches and wrapped rows", t_edit_highlight),
    ("record: input recorded, a fixture without the image", t_record),
    ("replay: each recorded session in replay/ gives what it gave", t_replay),
    ("shipped alone: tests of the files beside my_term.py say they could not see them", t_shipped_alone),
    ("line: keys, typed ahead, Ctrl-D, Esc, Ctrl-C", t_line_keys),
    ("line: Tab completes, Tab-Tab lists", t_line_tab),
    ("line: rows wrapped INDENT in, idle", t_line_rows),
    ("line: input that is no terminal, refused arguments", t_line_pipe),
    ("line: _spans with an indent", t_line_spans),
    ("line: common_start", t_line_common_start),
    ("secret: hidden line on a terminal, never shown or recorded, pipe", t_secret),
    ("secret: write= offers Ctrl+W for words and Esc back, apart from the secret", t_secret_write),
    ("shell: my-term.sh key, line, secret, w and b, fallback and no terminal", t_shell_prompts),
    ("the suite: every test function is in the run list", t_guard),   # 'the suite:' -- run in every gated run
    ("the suite: every read of a test has a deadline", t_guard_reads),
)


def run_titles(path: str) -> int:
    """`--run-tests --titles FILE`: exactly the tests FILE names, a title per
    line, each once, in the run list's order. A title no test has is said in
    a line and fails the run: a gate never passes on a test it did not run."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            want = {line.rstrip("\n") for line in fh if line.strip()}
    except OSError as e:
        raise Err("010", f"--run-tests --titles: {path}: {e.strerror} -- name a file of test titles, "
                         "one per line") from e
    unknown = sorted(want - {title for title, _ in TESTS})
    rc = run_tests([(title, f) for title, f in TESTS if title in want])
    if unknown:
        print(f"# --titles: {len(unknown)} title(s) name no test of the run list -- "
              + "; ".join(repr(x) for x in unknown[:3]), flush=True)
        return 1
    return rc


def run_tests(chosen: Sequence[tuple[str, Callable[[T], None]]]) -> int:
    """The CHOSEN tests, TAP: the plan, then ok / not ok per test as it
    ends, each failed check under it. rc 0 when all passed."""
    print(f"1..{len(chosen)}", flush=True)
    failed = 0
    for k, (title, f) in enumerate(chosen, 1):
        tmp = tempfile.mkdtemp(prefix=f"{NAME}-test.")
        t = T(tmp)
        try:
            f(t)
        except Exception as e:  # a test that raises has failed; the run goes on
            t.failed.append(f"raised {type(e).__name__}: {e}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        note = f" # not seen: {', '.join(t.unseen)}" if t.unseen else ""
        print(f"{'not ok' if t.failed else 'ok'} {k} - {title}{note}", flush=True)
        for line in t.failed:
            print(f"#   FAILED: {line}", flush=True)
        failed += bool(t.failed)
    print(f"# {len(chosen) - failed}/{len(chosen)} ok" + (f", {failed} FAILED" if failed else ""), flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    entry()
