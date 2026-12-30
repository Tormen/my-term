# my-term

One Python module, `my_term.py` (with a companion POSIX dash library, `my-term.sh`), for **terminal detection**,
**images pasted or shown**, **interactive key prompts**, **a one-line editor**, **a hidden line**, **the window's
width**, **a busy line**, **rich text**, **a full-screen viewer** and **a free-text editor** -- for iTerm2 on macOS
and Secure ShellFish on iOS and iPadOS, directly or inside tmux, over ssh or not. Every `my-*` tool views and edits
text through `view()` and `edit()`, both drawing Markdown with `render()` so every view and editor shares one look
and feel. A tool asks this module by capability and never looks at a terminal itself, so a new terminal changes this
file alone.

Standard library only, Python 3.9 or newer, macOS or Linux (it uses `termios`).

## What a tool can call

`python3 my_term.py` with no argument prints this list (its tests check the two agree); each unit is described
under "Use", each demo under "From a shell":

```
my_term: what a tool can call (demo: python3 my_term.py <demo>)
  detect()                    the terminal (iTerm2, ShellFish, other), directly or in tmux      kind
  Terminal.draws()            whether an image is drawn here                                    kind
  cell_size()                 a cell's height and width in pixels
  Prompt(keys, labels)        one key, no Enter: house labels, groups, marks, w writes, ⎋ back
  drop_pending(fd)            typed-ahead keys and late replies dropped before a question
  settle(fd)                  a late answer read before another program gets the terminal
  line(prompt, value)         one line edited in place: Tab completes from choices, ⎋
  secret(prompt)              one hidden line: typed text never shown, Ctrl+W writes, ⎋ back
  widen(term, cols)           the window made at least COLS wide                                widen 120
  Busy(text)                  a scanner beside slow work, then its result and time              busy 3
  Frame()                     a full-screen view: alternate screen, clear(), left on exit
  render(text, width)         Markdown as lines: bold, italic, lists, boxes, tables, fences     sample
  wrap(text, width)           literal text as lines: wrapped at words, never Markdown
  paint(text, how)            red, yellow, green, dim, bold or italic                           sample
  tag(text, how)              a light-purple or dark-purple fill, its text readable on it       sample
  Terminal.mark(text, level)  a level of PRIORITY or TRAFFIC_LIGHT, never in the text's colour  sample
  where(who, host, runnable)  who @ host and whether it runs from here, in one line             sample
  plain(text)                 the text without escape codes
  cells(text)                 the cells it takes: wide characters, emoji, codes
  image_from(text, dir)       a pasted image (a path, base64) as a file, else None
  show(term, png, ...)        a PNG drawn at a place on the screen                              show <PNG>
  clear_images(term)          every picture show() drew taken off the screen
  view(text, title)           Markdown or text full screen: scroll, search, q                   view
  edit(what, keep_dir)        free text: arrows across lines, vi keys, images pasted            edit
```

## Use

Put `my_term.py` beside your tool (a copy or a link) and import it:

```python
import my_term

term = my_term.detect()          # once per run: a round trip, 2 s where nothing answers
print(term.said())               # terminal: iterm2 (XTVERSION 'iTerm2 3.7.7') -- images drawn

got = my_term.image_from(typed, keep_dir)   # a typed or pasted answer: an image, or None (text)
if got and got.how == "elsewhere":
    print(got.path, "--", got.said)          # a path on another machine: what to do instead

with my_term.Busy("sending your 1 answer to the server") as b:  # a scanner beside it while it runs
    rc = push(answers)
    b.done(f"#45 sent [rc {rc}]")                           # then: #45 sent [rc 0], 61s

prompt = my_term.Prompt(("y", "n", "r", "q", "Q"), {"r": "run"}, discards=lambda: len(pending))
key = prompt.read()              # [y]es [n]o [r]un [q]uit [Q] cancel: ; no Enter; Q asks while pending holds any

prompt = my_term.Prompt(("y", "n"), write=my_term.Write("your answer to #7", keep_dir, editor=conf_editor))
if prompt.read() == "w":         # [y]es [n]o [w]rite: ; w opened the editor
    send(prompt.written.text, prompt.written.images)

name, how = my_term.line("file name: ", "scan.pdf", folders)   # Tab completes from folders
if how == "enter":               # "esc": backed out; "eof": Ctrl-D, the value given back
    rename(path, name)

password = my_term.secret("Password: ")   # typed text is never shown or recorded

got = my_term.secret("Password: ", write=my_term.Write("a note on the password", keep_dir))
if isinstance(got, my_term.Edited):       # Password [Ctrl+W] write [⎋] back: ; Ctrl+W: words, no password
    send(got.text, got.images)            # ask again or not: yours to decide
elif got is not None:                     # None: Esc, back
    login(got)

if not my_term.widen(term, 100):
    sys.exit("needs a window 100 columns wide")   # the caller's own words

out = my_term.render(question, min(columns, 100), sys.stdout.isatty())
print("\n".join(out.lines))      # bold, italic, tables, fenced blocks; the same layout in a pipe
print(my_term.paint("q3", "red") + " " + my_term.paint("q4", "yellow"))
print(my_term.where("root", "box1", True, term=term))  # root @ box1 -- [r] runs it from here

print("\n" * 9)                # the text first, 10 rows kept free for the image
if not my_term.show(term, png, cols=40, rows=10, up=10, col=1):
    print(png_path)              # cannot be drawn here: name the file

my_term.view(markdown_text, "notes.md")       # full-screen viewer: scroll, / search (case-insensitive), q

got = my_term.edit("your answer to #7", keep_dir, info=item_text, editor=conf_editor)   # "" or "vim"
if got is not None:              # None: thrown away (ZQ or :q!, or the editor ended non-zero)
    send(got.text, got.images)   # "see [image 1]", ("/tmp/.../pasted-1.png",)
```

- **`detect()` -> `Terminal`** (`kind`: `iterm2`, `shellfish` or `other`; `answer`: what named it; `tmux`,
  `passthrough`, `at_terminal`, `emoji_cells`; `draws()`; `said()` one line for a `-V`). Directly, the terminal
  is asked XTVERSION (`ESC [ > q`): the answer comes over ssh, where `TERM_PROGRAM` and `LC_TERMINAL` do not. DA1
  is sent after it, so a terminal that does not know XTVERSION ends the wait at once. Inside tmux, tmux answers
  XTVERSION for itself, so tmux is asked instead: the terminal its client names (`client_termtype`) and whether
  `allow-passthrough` is on. Not a terminal, or no answer within 2 s: `other`, and no image is drawn. The wait is
  that long because answers over ssh were seen to take more than 0.2 s; a terminal that began to answer has 5 s.
  An answer that comes later still is owed: `settle()` reads it. `UNANSWERED` lists each question that ended
  without its answer: `said()` is a line for the tool's log -- the seconds waited, why it ended (`time up`, `empty read`), the replies
  that came, never what was typed -- and the caller clears the list.
  Directly, the same question measures `⚠️`: written between two cursor reports (DSR), then wiped (the cursor put
  back, the line cleared from there on); the columns it moved (`emoji_cells`, in `said()` when not 2) are what
  `cells()` counts for it from then on -- 2 when not measured (inside tmux, no answer, the line wrapped).
- **`cell_size()` -> `tuple[int, int] | None`**: the cell's height and width in pixels, or `None` when unknown.
  Directly it asks the terminal with CSI 16 t; inside tmux it reads the window's cell dimensions. Call it again
  after a resize. It waits at most 2 s for a direct answer, 5 s once one began (DA1's answer ends it
  sooner), and does not require tmux passthrough.
- **`Prompt(keys, labels=None, stdin=None, stdout=None)`** draws a key line and reads one of the offered keys with
  `read(wait=0, draw=True)`. It reads `stdin` and writes `stdout`, text streams -- `sys.stdin` and `sys.stdout`
  as they are at each call, unless given -- so the line lands in order with the tool's own `print()`s, and a
  stream a test puts in their place (`io.StringIO`) is read and written like any; `stdout=sys.stderr` draws on
  stderr. A key is one character; the keys that type none are `KEY_ESC` ⎋, `KEY_RETURN` ↩,
  `KEY_PGUP` ⇞, `KEY_PGDN` ⇟, `KEY_HOME` ↖, `KEY_END` ↘, `KEY_DELETE` ⌦ and the arrows ↑ ↓ → ← -- the Mac's signs for them,
  drawn so (`[⎋] back`). The shared labels are `y` yes, `n` no, `o` ok, `w` write, `b` back, `?` unclear, `s` skip,
  `@` later or agent, `u` undo, `e` edit, `v` view, `c` cycle, `q` quit, `Q` cancel, `A` apply and ⎋ back.
  `q` quits applying what is pending, `Q` cancels: quits with nothing of it applied; `C` is no key.
  `Prompt(..., discards=callback)`: the number of changes `Q` would throw away; when it is more than none, `Q`
  asks `Are you sure that you want to discard <N> changes and quit? [y]es [n]o:` first, and `n` goes on reading.
  Supply a label for each other key; a label overriding a shared key or naming an unoffered key raises
  `ValueError`. Keys given the same label are drawn as one group: `[B D E] folder`, `[1-3] as similar`,
  `[a-z 1-9] Quick Look` (three or more consecutive keys as a range).
  Unoffered input is refused and told, every time, on a line of its own after the key, then the key line again:
  `    > 'x' is no key here`; a `y` or an `n` names the key that does its work where that one is offered
  (`KEY_DOES`: `y` -> `o`, `n` -> `b`): `    > 'y' is no key here -- [o]k does it`. `Prompt(..., lead="    > ")`
  starts the key line with `lead` each time it is drawn. `read` returns `None` after `wait` seconds (zero waits without
  a timeout); `draw=False` continues a timed wait without repeating the line. `draw()` draws it separately,
  before other output such as an image; follow it with `read(draw=False)`. Reuse the prompt across waits:
  split UTF-8 and arrow sequences stay pending. Esc alone is ⎋ when nothing follows it within 50 ms. A control
  string -- APC, DCS, OSC, PM, SOS, up to `ESC \` (an OSC also up to BEL) -- is a terminal's answer, never a key
  and no bell, whenever it comes (iTerm2 answers a picture `ESC _Gi=0;OK ESC \`); one that stops coming for 200
  ms is dropped as far as it came. The editor of `edit()` drops it the same way, outside a paste. Ctrl-C
  raises `KeyboardInterrupt`; Ctrl-D and the end of the input raise `EOFError`; the terminal mode is restored.
  Input that is no terminal (a pipe, a file, a `StringIO`: a tool's tests) gives one key per line, the line's
  first character -- an empty line ↩ -- read with `readline()`, waiting for a line whatever `wait` says;
  `discard()` keeps its lines. `discard()` clears typed-ahead input on a
  terminal before a new question, as `drop_pending()` does; reads otherwise keep it, so a key followed by text
  leaves that text for the caller, and keys typed while my_term asks the terminal something (the cursor for
  `show()`) are read next.
  When `v` is offered with its shared label, space returns `v` (`[v]iew (space)`) -- unless the caller offers `" "`
  with a label: then it is a key of its own, drawn by its name, `[v]iew [space] next page`.
  `read(fresh=True)` takes only a key pressed once the key line is on the screen: the line drawn and its output
  drained, everything typed before is dropped, as `discard()` does (a key within its 0.1 s too), then `wait` starts;
  a terminal that refuses it raises `EOFError`. Input that is no terminal keeps its lines.
  `read(resized=callback)` returns `KEY_RESIZED` when the callback consumes a resize notification, within 100
  ms. `read(refused=callback)` passes an unoffered key to the callback instead of telling it; the
  callback can report it and redraw. `read(wake=fd)` returns `KEY_WAKE` the moment the file descriptor `fd` (the
  caller's background work writes to it) is readable and no key is, its bytes left for the caller to read; a key
  typed wins, and a key begun is finished first. The caller handles what each accepted key does.
- **`drop_pending(fd, wait=0.1)`**, called right before a question is shown, for a tool that reads its answer
  itself (`readline()`): what was typed on the terminal `fd` before it, and a terminal's reply that comes within
  `wait` seconds, is dropped and not echoed, so the answer was typed after the question. `fd` that is no terminal
  keeps its input, with no wait. An answer the terminal still owes is waited for first, as `settle()` does.
- **`settle(fd)`**: a question to the terminal (`detect()`, `cell_size()`, ...) that ended without its answer leaves
  the answer owed; read by a shell, it is typed at its prompt (`^[[41;3R`). `settle(fd)` reads it, unechoed, and
  drops it, 5 s after the question at the latest; keys typed meanwhile are read next; nothing owed, no wait. A
  normal exit, the next question and `drop_pending()` do it by themselves: call it before a program is started on
  the terminal, and before `os.execv()` or `os._exit()`.
- `Prompt(..., write=Write(what, keep_dir, info="", editor="", text="", images=()))`, for every prompt that
  takes words: `w` is offered with its shared label, `[w]rite`, and opens `edit()` with those arguments -- my own
  editor, or the tool's configured `editor` -- pictures pasted in, `text` and `images` there to change (for `w`
  pressed again: `Write(..., text=prompt.written.text, images=prompt.written.images)`). `read()` returns `w` once
  something was written, the text and its images in `prompt.written` (an `Edited`); thrown away or empty, the key
  line is drawn again. Input that is no terminal: the rest of `w`'s line is the text. Without `write=`, `w` is a
  key like any.
- `Prompt(..., submenu=True)`: a prompt entered from another (my-docs sort's `e`) offers its keys and ⎋ (back to
  the one above) and nothing else, so its labels may name house keys: `[c]ountry [y] type [n]ame [⎋] back`.
- `Prompt(..., mark={"y": "✅ (recommended)"})` adds a mark after the shared label; `quiet="g"` accepts an
  offered key without drawing it; `chosen="y"` draws the letter of the key chosen before green, `[y]es`, a
  style around the line kept. `style="2"` dims the line; `plain_mark=("y",)` draws y's mark without it, so the
  words a key records read at full intensity (widths and wrapping unchanged). A line wider than the terminal -- or
  `width=<columns>` -- is broken between keys, before `wrap_before="@"` first; `indent=<columns>` starts every
  row after the first that far in (a column beside a page).
- **`line(prompt, value="", choices=(), stdin=None, stdout=None, *, width=None, indent=0, idle=None)` -> `(text,
  how)`**, `how` `enter`, `esc` or `eof`: one line edited in place after PROMPT, VALUE to start from. A character
  inserts at the cursor; Backspace, Delete, ← → Home End (Ctrl-B F A E) move and delete, Ctrl-U and Ctrl-K delete
  to the start and the end. Tab completes from `choices` as a shell does -- as far as the matching ones agree --
  and a second Tab where nothing more is common lists them, 20 at most, then `... N more`; `choices` are whole
  lines, or a function making them from the text before the cursor (`common_start(words)` is the part they
  share). Enter ends it; Esc alone gives `esc` and the line as it stands; Ctrl-D or the input's end `eof` and
  VALUE back; Ctrl-C raises `KeyboardInterrupt`. A line wider than `width` (the terminal's, unless given) goes on
  in rows `indent` columns in; line() breaks them itself, so it draws on any writer (`stdout`: a `Writes`, a
  column beside a page). `idle(fd)`, while a key is awaited, gets the input's descriptor and returns once input is
  there: the caller's own drawing meanwhile. What was typed ahead is the line's first keys (TCSANOW, never
  TCSAFLUSH); the terminal mode is restored on every return. Input that is no terminal: its next line is the
  answer, an empty one VALUE, one starting with ESC `esc`, the input's end `eof`.
- **`secret(prompt, stdin=None, stdout=None, *, write=None)` -> `str`** (with `write`: `str | Edited | None`):
  PROMPT, a hidden line read without echo. On a terminal, typed characters are never shown and never written to
  `MY_TERM_RECORD`; Backspace deletes the last character, Ctrl-U clears the line, Enter finishes, Ctrl-C raises
  `KeyboardInterrupt`, Ctrl-D or closed input raises `EOFError`, and the terminal mode is restored on every return.
  Input that is no terminal reads one line from `stdin` without writing it back, raising `EOFError` at the end of the
  input. With `write=Write(...)` the prompt ends in `[Ctrl+W] write [⎋] back: ` and the result is one of three: a
  `str`, the secret; an `Edited`, the words written in `edit()` after Ctrl+W; `None`, Esc. `w` and `b` are characters
  of the secret like any. What was typed of it before Ctrl+W or Esc is dropped; a note thrown away or empty asks
  again. Input that is no terminal has neither key: its line is the secret.
- **`widen(term, cols)` -> `bool`**: the window made at least `cols` columns wide when it is narrower, and left so;
  `True` when it now is. It asks with xterm's window operation `CSI 8 ; ; <cols> t` (rows kept), inside tmux
  through passthrough, the window widened by what the pane lacks, and watches the size for up to 1 s. A terminal
  that does not obey, tmux without passthrough, or no terminal: `False` -- the caller says what it needed. Which
  terminals obey: not yet tried (`python3 my_term.py widen 120` answers it in one).
- **`Busy(text, stdout=None)`**: a context manager around slow work. On a terminal it draws TEXT, a scanner (a
  block with a dim fading tail that runs back and forth in 8 cells) and, after 1 s, the seconds since it started,
  redrawn in place every 80 ms by a thread of its own. `b.done(result)` makes the line, when the block ends, RESULT
  and the time it took (`#45 sent [rc 0], 61s`); without it the line becomes `<text> -- done, 61s`. `b.say(line)`
  prints a line above the moving one: output while it runs goes through it, anything else breaks the line. If the
  block raises -- Ctrl-C among it -- the line is cleared and the exception goes on, so the tool's own ERROR or
  interrupt line stands alone. TEXT is cut to fit the window. Not a terminal (a log, a pipe): nothing while it
  runs, the result line at the end. It writes `stdout`, `sys.stdout` unless given; plain `\r` and `ESC [ K`, the
  same in iTerm2, ShellFish and tmux; the scanner in the terminal's own color, as red, yellow and green mean
  something else. It reads no input: keys typed meanwhile stay for the next `Prompt`.
- **`Frame(stdout=None)`**: a context manager around a full-screen view, drawn in the terminal's alternate screen
  (`ESC [ ? 1049 h`, as less and vim use it). `f.clear()` before each view: the screen cleared, the cursor top
  left. `f.leave()` before output that must stay on the screen after, a result or an error: the screen is as it
  was before, erased below the cursor (`ESC [ J`: a terminal that keeps the frame's rows shows no tails of
  them), and what follows is written below it. When the block ends -- raised, Ctrl-C among it -- the frame is
  left, once. A `Frame` nested inside another on the same stream shares its alternate screen and does not leave
  it on exit. Not a terminal: no escape codes, the output as it comes.
- **`image_from(text, keep_dir)` -> `Pasted | None`**: a path naming a readable image file here is that file
  (ShellFish uploads a pasted image and types its path; a file dragged in); an absolute image path that is not here
  is `elsewhere` (iTerm2's "Save to Temp File and Paste Path" over ssh types a path on the Mac), with the hint to
  paste it as base64; base64 that decodes to a PNG, JPEG, GIF or WebP (iTerm2's "Paste Base64-Encoded Contents",
  line breaks and all) is written into `keep_dir` as `pasted-<n>.<type>`, written whole before it gets its name and
  never over another; base64 that does not decode whole but starts as such an image is `cut` (the paste broke off),
  nothing kept, with the hint to paste it again. Words that happen to be valid base64 (`done`) decode to no image:
  text.
- **`show(term, png, cols, rows, up, col)` -> `bool`**: the PNG drawn by kitty's graphics protocol, `cols` cells
  by `rows`, over what is already on the screen: its top-left cell `up` rows above the cursor's row, in column
  `col`; the cursor stays where it is. So a tool prints its text first, with the rows kept free where the image
  goes, and a terminal that cannot draw still shows that text. Inside tmux the image goes through passthrough,
  placed by the module itself (the terminal would draw it at its own cursor, the window's top-left): the pane is
  asked for its cursor (DSR) and tmux for the pane's place in the window. tmux does not know the image: it is gone
  when tmux redraws those cells. `False`: it cannot be drawn here (`term.draws()`, or the pane's place not found)
  and nothing was written -- name the file.
  Every chunk asks the terminal for no answer (`q=2`); iTerm2 answered a picture whose later chunks lacked it.
- **`clear_images(term, fd_out=1)` -> `bool`**: every picture on the screen deleted, its data freed (kitty's
  `a=d,d=A`, inside tmux through passthrough): `True`; a terminal that draws none: `False`, nothing written. A
  tool that drew calls it before it leaves -- in a `finally`, Ctrl-C among the ways out -- so no picture is left
  over the shell's lines.
- **`render(text, width, style=True)` -> `Rendered`**: TEXT in the house's Markdown as lines of at most `width`
  cells -- pass `min(<the terminal's columns>, 100)`, or the window's width. `style=False` (`stdout.isatty()` is
  the caller's test) gives the same lines without escape codes, emphasis as written. Each source line stays a
  line: wrapped at words, a word wider than the room alone, never split; an indented line keeps its indent on
  every row.
  - `**bold**`, `*italic*`; `` `code` `` stays plain as written (no grey box, no red, no added spaces around it).
  - `# heading` bold and underlined, `## heading` (and deeper) bold, without their `#`s when styled (kept in a
    pipe); everything belonging to a heading is indented two spaces under its title.
  - `- item` and `1. item` hang their later lines under the first line's text (indented under their heading when
    inside one); `> text` is drawn in the one-sided box, `| ` on every row.
  - A Markdown table (`| a | b |`, then its `|---|` row) is drawn with thin lines (no outer box, header row bold);
    columns are sized by `cells()`, and when it is wider than `width` the widest column is narrowed and its cells
    wrapped -- a word longer than its cell is the one place a word is split.
  - A fenced block (```` ``` ```` to ```` ``` ````) -- code, ASCII art -- is kept as written behind a dim `▏`,
    never wrapped: a row wider than the room is cut with `…`.

  Styling still open at the end of a row is closed there and opened again on the next, so what a caller puts
  before a row is never styled. `Rendered.lines` are the lines; `Rendered.blocks` lists each fenced block as
  `Block(row, col, cols, rows, text)`, where it sits and its text as written, for a tool that draws it as a
  picture over its text with `show()`.
- **`wrap(text, width)` -> `list[str]`**: TEXT as it is written -- a TODO line, a log excerpt, quoted output --
  never read as Markdown (`- x` stays as written, a `|` row is no table), in lines of at most `width` cells. A
  line that fits stays exactly as written, its spaces among it; a longer one is wrapped at words, its indent kept
  on every row, and a word wider than the room is split, so no row is wider. Painted text is carried across a
  row's end as in `render()`.
- **`view(text, title="", *, markdown=True, highlight=())` -> `None`**: full-screen viewer in `Frame()` (the screen
  before it is back when it ends, and a `Frame` nested inside another shares the outer alternate screen), drawing
  Markdown with `render()` at the window's width (or literal text with `wrap()` when `markdown=False`). Every
  `my-*` tool views text through `view()` and edits text through `edit()`, both drawing Markdown with `render()`
  for one consistent look and feel. `highlight`, a sequence of `(pattern, style)` pairs (a regex string or compiled
  `re.Pattern`, and a style name in `SGR` / `TAGS` or SGR numbers), colours every non-empty match on a terminal,
  across wrapped rows too, with earlier rules winning overlaps. Its keys follow `less`: `↑`/`↓`, `j`/`k`, `Enter`,
  `y` scroll a line; `Space`, `f`, `PgDn`, `b`, `PgUp` scroll a page; `d`/`Ctrl+D`, `u`/`Ctrl+U` scroll half a page;
  `g`/`<`/`Home` and `G`/`>`/`End` jump to top and bottom; `/` and `?` search ignoring case (`n`/`N` next and
  previous match, empty Enter repeats, `Esc` cancels or clears highlights); `q` or `Q` quits; `Ctrl+C` raises
  `KeyboardInterrupt`. Window resizes re-render at the new width. When stdin or stdout is no terminal, the rendered
  lines are printed to stdout.
- **`edit(what, keep_dir, text="", images=(), info="", editor="", *, highlight=(), start_line=None)` -> `Edited | None`**:
  free text written at the terminal, images pasted into it. `Edited.text` holds each image as `[image N]`, `Edited.images`
  the files, the Nth for `[image N]`; `None`: thrown away. `text` and `images` are there to edit at the start.
  `highlight`, the same `(pattern, style)` sequence as `view()`, colours every non-empty match live after each key,
  across wrapped rows too, and is never part of the text returned.
  `start_line=120` starts on line 120 of `text`; line numbers start at 1 and are clamped to the text's bounds.
  - My own editor (`editor=""`): full screen in `Frame()` (the screen before it is back when it ends). `info`
    (when given) stands on top, drawn by `render()` at the window's width and scrolled on its own (`Ctrl+U`/`D`
    half-page, `Ctrl+B`/`F` or `Shift`/`Alt`/`Ctrl`+`PgUp`/`PgDn` page, `Shift`/`Alt`/`Ctrl`+`↑`/`↓` line) when
    longer than its part, never part of the text; below a divider stand `what` and the keys, below that the
    text to write (at least 5 lines kept for writing even on a long `info`), and the window's last row is kept
    free for vi's `:` command line and messages (as in vim, so typing `:wq` or adding an image moves no line of
    the text) -- a line wider than the window wraps, a text taller than it scrolls. The cursor starts in column 1 of
    `start_line`, or at the end of `text` when omitted. Arrows, Home, End, PgUp,
    PgDn, Backspace and Delete, across lines too; Enter breaks a line, Tab types four spaces. **Ctrl+S saves**,
    **Ctrl+C** raises `KeyboardInterrupt` as `Prompt` does. **Esc** gives a few vi keys: `h j k l 0 $ x dd`,
    `i a A I o O` back to writing, `ZZ`, `:wq` or `:x` saves, `ZQ` or `:q!` throws the text away (a `:` command
    is typed on the last row; Esc leaves it).
  - **Cmd+V of an image**: a paste is taken whole when it ends, nothing drawn while it comes in (base64 runs to
    100s of KB). Wholly an image -- its path first (iTerm2's "Save to Temp File and Paste Path", ShellFish's
    uploaded file), else its base64 (`image_from`, written into `keep_dir`) -- it is `[image N]` at the cursor,
    said on the last row (`[image 1]: pasted-1.png, 812x430 PNG, 140 KB, pasted as base64`); a path on another
    machine, or base64 cut off, is said there with what to do instead, and nothing is added; any other paste is
    text, its line breaks kept. A line that is wholly an image's path when Enter ends it (a file dragged in) becomes
    `[image N]` too; Backspace right after a `[image N]` takes it out whole. While it runs the terminal is told
    (OSC 7) the shell is in `keep_dir`, made if missing, so a terminal that uploads a pasted image (ShellFish)
    puts it there; at the end, the working folder again.
  - `editor="vim"` (any command): a temp file opened in it -- `what`, `info` (the whole item) and the images as
    `# ` lines on top, then the line `# ---- write below this line: the lines above it are left out ----`, then
    `text`. Vim, nvim, nano and emacs receive `+LINE` for `start_line`, offset by the header, or for the
    first editable line when omitted. Vim and nvim enter insert mode. After editing, the lines below the
    marker are the text (marker deleted: the whole file), a line wholly
    an image's path is `[image N]`; the editor ending non-zero (vim's `:cq`) throws it away. A command that is
    not there: `Err` 006.
  - Input that is no terminal (a pipe, a `StringIO`): all of it is the text, a line wholly an image's path
    `[image N]`; nothing is drawn.
  - In the result images are numbered as their marks first appear, an image whose mark was deleted is left out,
    and empty lines at the text's start and end are dropped. The terminal's mode and paste mode are put back
    however it ends.
- **`paint(text, how)`**: TEXT in one of the house's colours -- `red` (attention now), `yellow` (attention that
  can wait), `green` (ok, done) -- or `dim` (secondary: a source, a date, a raw value), `bold` or `italic`.
  Markdown has no colour: a tool paints, and `render()` measures painted text without its codes.
  **`tag(text, how)`**: TEXT on a filled background, `light-purple` (black text) or `dark-purple` (white text), so
  it reads whatever the terminal's own colours are; nothing is added around it: `tag("[design]", "dark-purple")`
  takes 8 cells. A text to be shortened is `cut()` first, then tagged or painted: a cut drops the closing code.
  **`Terminal.mark(text, level)`**: TEXT marked as a level -- asked by its meaning, never by a colour -- of one of
  two scales:

  | scale | levels, lowest first |
  |---|---|
  | `PRIORITY` -- how much a thing matters | `low` grey, `normal` the terminal's own text colour, `high` yellow, `urgent` red |
  | `TRAFFIC_LIGHT` -- how a thing stands | `ok` green, `check` (check needed) yellow, `attention` (now) red |

  A level whose colour has the hue of the terminal's own text colour (`detect()` asks it, OSC 10) is drawn in a
  highlight instead, which always differs from it: `low` dim, any other reverse video -- so no level ever looks
  like normal text, and a scale's levels never look alike. Not known (inside tmux, which would answer for itself,
  or nothing answered): the colours stand. Not a terminal (piped, captured): the text unmarked. Leading spaces
  stay plain, and the mark holds across the text's own codes (a bold word inside).
  **`where(who, host, runnable, why="", *, key="r", width=75, term=None)` -> `str`**: one line naming
  `WHO @ HOST` and whether the caller can run it from here, cut to at most `width` cells (default 75). With
  `runnable=True`: `root @ box1 -- [r] runs it from here` (`key=""` omits `[r]`; `why`, if given, follows `: `);
  with `runnable=False`: `alice @ box2 -- not from here: box2 takes no ssh` (`why=""` omits `: ...`). Empty
  `who` or `host` is drawn as `?`; newlines and extra spaces are collapsed to one line. With `term` on a
  terminal, `WHO @ HOST` is bold and the status is marked `ok` or `check` through `Terminal.mark()` (cut before
  marking, so closing codes stay intact); without `term` or in a pipe, plain text. The caller decides what is
  reachable; `where()` only draws it.
  **`plain(text)`**: TEXT without escape codes. **`cells(text)`**: the cells it takes -- a wide character two,
  an escape code none, a character followed by U+FE0F (`⚠️`) as many as `detect()` measured -- two until it has
  (iTerm2 draws two, ShellFish 2026.36 fewer): a tool that draws `⚠️` in a table calls `detect()` first.

Font sizes are not offered: a terminal has one per window, and its only other size, a whole line drawn
double-height (DEC `ESC #3`/`#4`), is seen in ShellFish 2026.36, not yet in iTerm2 -- `sample` shows one.

**What is drawn where** -- `Terminal.draws()`:

| terminal | directly | inside tmux, `allow-passthrough on` |
|---|---|---|
| iTerm2 | yes | yes (seen: iTerm2 3.7.7, tmux 3.8) |
| ShellFish | yes | not yet: its own page says images do not come through tmux, and no run has shown otherwise |
| anything else | no | no |

One protocol, kitty's: both terminals draw it, and only it passes tmux. iTerm2's own (OSC 1337) is not used.

## From a dash script (`my-term.sh`)

Put `my-term.sh` beside your dash tool (a link or copy, just as Python tools link `my_term.py`) and source it:

```sh
. "$MY_DIR/my-term.sh"

key=$(term_key "y n" "Apply these changes?") || exit $?
name=$(term_line "New name: " "$old") || exit $?
password=$(term_secret "Password: ") || exit $?
```

- **`term_key [--notes <DIR>] [--editor <CMD>] [--] <keys> [<question>]`**: reads one key at the terminal and
  prints it on stdout. `<keys>` lists space-separated keys (or `|`-separated when a label holds spaces): house
  keys keep their shared labels (`y`, `n`, `o`, `w`, `b`, `?`, `s`, `@`, `u`, `e`, `v`, `c`, `q`, `Q`, `A`), and
  other keys take `<key>=<label>` (`"S=sidecar|M=merge|g=all rest"`). Named keys: `return`, `esc`, `space`. `w`
  and `b` are always offered: `w` opens the editor for a note, saves it (`note.txt`) and asks the key again; `b`
  opens the editor, saves the words (`back.txt`) and prints `b` (discarding the editor asks again).
- **`term_line [--] <question> [<value>]`**: edits one line in place at the terminal (starting from `<value>`) and
  prints it on stdout.
- **`term_secret [--] <question>`**: reads one hidden line at the terminal (never shown on screen) and prints it on
  stdout.

All three read and draw on `/dev/tty` (or `MY_TERM_TTY`, or stdin/stderr when both are terminals) so they work
inside `$(...)` and pipelines. Without a terminal they exit `2`, print nothing on stdout, and read nothing. Other
exit codes: `0` answer on stdout, `1` cancelled or EOF (Esc / Ctrl-D), `64` usage error, `130` Ctrl-C.

When `python3` and `my_term.py` are found (beside the script, beside the resolved `my-term.sh`, in `../lib/`, on
`PATH`, or via `MY_TERM_PY`), every call delegates to `my_term.py`. Without them (for example a published clone
without `python3`), `my-term.sh` falls back to plain POSIX reads (with `stty -echo` for `term_secret`, and `w`/`b`
notes) so callers need no fallback code of their own. Optional environment variables: `MY_TERM_PY`, `MY_TERM_PYTHON`,
`MY_TERM_NOTES`, `MY_TERM_EDITOR`, `MY_TERM_TTY`.

## From a shell

```
usage: my_term.py [-h] [--version] [--run-tests [<filter> | --list | --titles <FILE>]]
                  [kind | show <PNG> | widen <COLUMNS> | busy <SECONDS> | sample |
                  view [<FILE>] | edit [<EDITOR>] | record <FIXTURE> |
                  key <KEYS> [<QUESTION>] | line <PROMPT> [<VALUE>] | secret <PROMPT>]
```

- `python3 my_term.py` -- what a tool can call, the list above.
- `python3 my_term.py kind` -- the terminal, what named it, its own text colour and that colour's hue when it
  said them (`text #c7c7c7 grey`), whether images are drawn.
- `python3 my_term.py show <PNG>` -- draws it 20 cells wide, or says why not.
- `python3 my_term.py widen <COLUMNS>` -- asks the terminal for a window that wide: `widen 120: 120 columns
  (was 90) -- fits`, rc 0; rc 1 when it stays narrower.
- `python3 my_term.py busy <SECONDS>` -- the busy line with its scanner for that long, then `busy 3 -- done, 3s`.
- `python3 my_term.py sample` -- one of everything `render()` draws, each colour and each level `mark()` draws
  here by name, and a double-height line, to check a terminal by eye: does the table's border line up beside `⚠️` (measured by `detect()` first),
  does italic show, is the double-height line two rows tall?
- `python3 my_term.py view [<FILE>]` -- view a Markdown file (or the sample) full screen with `less`'s keys
  (scroll, case-insensitive `/` search, `q`).
- `python3 my_term.py edit [<EDITOR>]` -- write a text, paste images into it, then it and its images' files are
  printed; in EDITOR (`vim`) when given. Nothing is kept but the pasted images' files.
- `python3 my_term.py record <FIXTURE>` -- the same edit, its input recorded into FIXTURE for the tests to replay:
  each part as it came, with its time; a paste that is an image's path becomes `{PNG}` (the replay's own file),
  its base64 the base64 of a fake PNG of the same size -- no screenshot of yours is in it. What edit gave back is
  printed and kept in the fixture as what the replay must give. `MY_TERM_RECORD=<file>` records the input of any
  tool's `Prompt` and `edit()` the same way, unprocessed.
- `python3 my_term.py key [--tty <PATH>] [--notes <DIR>] [--editor <CMD>] <KEYS> [<QUESTION>]` -- one key at the
  terminal (`w` writes a note and asks again, `b` writes words and prints `b`), printed on stdout; rc `2` with no
  terminal.
- `python3 my_term.py line [--tty <PATH>] <PROMPT> [<VALUE>]` -- one line edited in place at the terminal, printed
  on stdout; rc `1` on Esc or Ctrl-D, rc `2` with no terminal.
- `python3 my_term.py secret [--tty <PATH>] <PROMPT>` -- one hidden line at the terminal (never shown), printed on
  stdout; rc `1` on Ctrl-D, rc `2` with no terminal.
- `python3 my_term.py --run-tests [<filter>]` -- its tests, TAP (`1..N`, then `ok K - title` per test), those whose
  title holds the filter. A terminal is faked on a pty, tmux by a stand-in: no real terminal is needed. A copy
  shipped without `README.md` or `replay/` beside it still passes: those tests' lines end `# not seen: <file>`. Each
  session in `replay/*.txt` (`record`) is played into `edit()` at its own pace (pauses cut to 0.2 s): it must
  give what it gave when recorded, each line once on the screen, no base64 drawn. `synthetic-iterm2.txt` is
  shaped as the iTerm2 probes under "Learned" until a real recording stands beside it.
- `python3 my_term.py --run-tests --list` -- the run list, `<title> TAB <function>` per test, nothing run; `--run-tests
  --titles <FILE>` runs exactly the tests FILE names, a title per line, and fails on a title no test has. A commit
  gate picks the tests a change touches this way; `my_term.py.tests.links` beside it adds the links a name alone
  does not show.
- `python3 my_term.py --version` -- the version, git's describe when run in its own checkout, and the build (the
  file's own sha-256, 12 digits): two copies that differ never print the same line.

Errors are one line on stderr, `ERROR <code> [<rc>]: ...`; Ctrl-C ends with one line and 130.

## Learned

### 2026-11-30 19:03  #FROM:a probe run by the author: Secure ShellFish over ssh to a Mac, no tmux, no ShellFish shell integration there

- Cmd+V of an image in `my_term.py edit` gave ShellFish's dialog "Unable to upload to replace /
  pasted-from-shellfish-<time>.png Permission denied": with nothing telling it the shell's folder, it uploads to
  `/`. That it follows OSC 7 instead is not yet observed.

### 2026-11-24 21:20  #FROM:Secure ShellFish 2026.36 (XTVERSION), observed by the user over ssh to a Mac, no tmux

- `ESC[2J` removes a kitty-protocol image.
- ECH (`ESC[<n>X`) over 20 cells of one of its rows does NOT erase that row of the image.
- A window resize request is ignored: `widen 200` stayed at 125 columns (rc 1).
- `⚠️` (U+26A0 U+FE0F) is not drawn two cells wide: the table row holding it is out of line.
- Italic is drawn slanted; a DEC double-height line (`ESC #3`/`#4`) is two rows tall.

### 2026-11-24 00:51  #FROM:my-ai/my_ai.py@73a0bf549

- The walk reads a key without Enter, retains keys read ahead, and uses timed waits to refresh its view.

### 2026-11-23 20:57  #FROM:`man tmux` (tmux 3.8)

- `window_cell_height` and `window_cell_width` are the window's cell dimensions in pixels.

### 2026-11-23 13:25  #FROM:`man tmux` (tmux 3.8)

- `client_termtype`: "Terminal type of client, if available"; `allow-passthrough [on | off | all]`. That
  `client_termtype` holds the client terminal's XTVERSION answer is my reading, not observed (a client is needed).

### 2026-11-23 13:20  #FROM:tmux 3.8 (Homebrew, macOS), observed: `my_term.ask` and `my_term.show` in a detached pane

- tmux answers XTVERSION itself, `ESC P >|tmux 3.8 ESC \`, and DA1 `ESC [?1;2;4c` -- a tool inside tmux asking the
  terminal learns only "tmux".
- `display-message -p` expands an option by name as a format: `#{allow-passthrough}` gave `off`, then `on` after
  `set -g allow-passthrough on`; `#{status}` `on`, `#{status-position}` `bottom`, `#{pane_top}` `0`.
- `#{client_termtype}` is empty with no client attached.
- `show()` inside it, after three lines of text: the pane answered DSR, `pane_top` and the rest came, it returned
  True, and the pane still showed its text. Whether the image lands at the right cell on a real terminal is not
  observed here (no client attached).

### 2026-11-22 15:41  #FROM:a probe run by the author: iTerm2 3.7.7 on a Mac, over ssh to another Mac, tmux 3.8

- The terminal names itself to XTVERSION (`ESC P >|iTerm2 3.7.7 ESC \`) although the ssh session carries no
  `TERM_PROGRAM` or `LC_TERMINAL`; DA2 answers `>64;2500;0`.
- Over plain ssh both an iTerm2 inline image (OSC 1337) and a kitty-protocol image (`ESC _G f=100,a=T,c=4,r=2`)
  are drawn; without `c`/`r` the kitty image is drawn at its pixel size.
- Inside tmux 3.8 with `allow-passthrough on` the kitty image comes through, drawn at the window's top-left, not at
  the pane's cursor; the iTerm2 one does not.
- A 160 KB screenshot pasted with "Paste Base64-Encoded Contents": ONE bracketed paste of 215,682 bytes, base64
  broken into lines with CR, arriving in 280 reads over 10 s.

### 2026-11-22 14:20  #FROM:https://shellfishapp.com/ and its App Store page https://apps.apple.com/app/apple-store/id1336634154

- Secure ShellFish 2026.35. Pasting an image or a file uploads it to the server; 2026.16 added inserting the
  uploaded file's path, 2026.23 names like `pasted-from-shellfish-20260701-143012.png`. The upload folder is not
  stated.
- Inline images by kitty's graphics protocol (2026.35); "Images do not come through tmux or Mosh". The iTerm2
  protocol and sixel: not stated.

### 2026-11-22 07:33  #FROM:https://iterm2.com/documentation-images.html

- iTerm2 draws images by its own protocol (OSC 1337) and also supports kitty's graphics protocol.

### 2026-11-19 23:23  #FROM:a probe run by the author: iTerm2 3.7.7 on macOS, Cmd+V with a PNG in the clipboard

- Cmd+V with an image opens iTerm2's "Paste Image" dialog: "Save to Temp File and Paste Path", "Paste
  Base64-Encoded Contents" or Cancel. The path arrives as one bracketed paste,
  `/var/folders/.../pasted-image-<time>-<uuid>.png`; base64 as one bracketed paste starting `iVBORw0KGgo`.
- Ctrl+V reaches the program as one byte, `0x16`, no paste.

What follows for this module: XTVERSION directly, tmux asked inside tmux; kitty's protocol only, placed by the
module through passthrough; a pasted image is a file whichever way it came. ShellFish through tmux stays
"not drawn" until a run shows it drawing.

## License

GPL-3.0 -- see `LICENSE`.
