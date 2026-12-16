# ntkanban

A terminal kanban client for a self-hosted task hub. It reads tasks from the hub API and moves cards with one compare-and-set operation per move. The API is in `../../docs/api.md`.

**Windows only.** The input loop uses `msvcrt`. `ntkanban --help` and `--version` work on any system.

## Features

- Boards: Section, Priority and Agents (tasks that have a run, grouped by the newest run state).
- Move cards with the keyboard (`H` `L`) or the mouse (drag a card to another column).
- Task detail popup with tabs: Details, Body, Spec, Plan, Files, Runs.
- Edit a body, spec, plan or attachment in `$VISUAL` or `$EDITOR`. Notepad is the default. A conflict keeps your text for the next try.
- Start, delegate, accept, reject, answer, retry and cancel runs.
- Runs screen with a state filter.
- Devices screen: list, pair, rotate and revoke devices.
- Admin screen: sections, projects, error feed. Archive a section or project.
- Offline read: the last sync stays readable from a local cache. Moves need the hub.
- The board polls the hub every 20 seconds. The hub can change this with `X-Poll-Seconds`.

## Requirements

- Windows 10 or 11.
- Windows Terminal or any terminal with ConPTY and VT support.
- Python 3.10 or newer.
- A hub URL and a token.

## Install

From the repository root:

```
pip install ./apps/tui
ntkanban
```

Or run from source:

```
cd apps/tui
python ntkanban.py
```

Optional extras:

- `pip install "./apps/tui[qr]"` adds `segno`, for the QR code on the pairing screen.
- `pip install "./apps/tui[tls]"` adds `certifi`, for a CA bundle. Without it the system store is used.

Run the tests from `apps/tui`: `python -m unittest discover -q`.

## Configuration

| Setting | Meaning |
|---|---|
| `TASKHUB_URL` | Hub address. Required. |
| `TASKHUB_TOKEN` | Board token as text. Wins over the next two. |
| `TASKHUB_TOKEN_FILE` | Path to a file that holds the board token. |
| `~/.config/taskhub/config.json` | JSON file. Key `token_file` names the token file. |
| `TASKHUB_STATE_DIR` | Folder for the cache, the last board and the error log. Default `~/.local/state/taskhub`. |
| `NTKANBAN_MOUSE` | Set to `0` to turn mouse and VT input off (keyboard only). |
| `SSL_CERT_FILE` | CA bundle for TLS. Wins over `certifi` and the system store. |

The board token comes from `TASKHUB_TOKEN`, then `TASKHUB_TOKEN_FILE`, then `token_file` in `config.json`.

## Auth and pairing

Two tokens can be in use:

- The **board token** reads and moves tasks. A device token is enough.
- The **owner token** does device and admin work. ntkanban reads it from the file that `token_file` names in `config.json`. Without it, the Devices and Admin screens are read only, and a device can only revoke itself.

To pair a device, press `D`, then `a`. Type a name and pick a scope. The hub returns the new token once.

- ntkanban shows the token once and keeps it in memory only. It never writes it to disk or to a log.
- `c` copies the token. `u` copies the hub URL. Both use OSC 52, and not every terminal passes it on.
- `v` shows a QR code of the token (half-block glyphs). It needs the optional `segno` package. The QR holds the token only. Type the hub URL in the new app.
- `R` checks if the new device made its first call. Enter or Esc closes the view and clears the token.

Scopes and routes: see `../../docs/api.md`.

## Keys

Press `?` on any screen for the keys of that screen. Esc closes it.

| Screen | Keys |
|---|---|
| Board | `h l` column, `j k` card, `Enter` open, `H L` move card, `1 2 3` Section, Priority, Agents, `Tab` `Shift+Tab` next and previous view, `p` filter all, work, personal, `i` show ideas, `s` start run, `d` delegate, `D` devices, `,` admin, `r` sync, `#NNN` then `Enter` jump to card, `q` quit |
| Mouse | Drag a card to a column to move it. Click selects. Click the selected card to open it. The wheel scrolls. |
| Task detail | `Tab` `Shift+Tab` `[` `]` `1`-`6` tabs, `j k` `^d` `^u` `Space` `PgUp` `PgDn` `g` `G` scroll, `m` more fields, `e` edit, `,` `.` pick file or run, `R` runs of this task, `d` delegate, `a` accept, `w` answer, `Esc` `q` close |
| Runs | `j k` select, `f` filter, `a` accept, `x` reject, `w` answer, `r` retry, `c` cancel, `Esc` back |
| Devices | `j k` select, `a` pair, `r` rotate, `x` revoke, `R` refresh, `Esc` back |
| Pair | `Tab` name or scope, `j k` scope, `Enter` mint (owner scope: press twice), `c` `u` `v` `R` as above |
| Admin | `j k` menu or row, `Enter` open, `x` archive row (owner), `r` reload, `Esc` back |

The footer shows at most five hints. The last one is `? more`.

## Terminal support

- Windows Terminal: full support, including the mouse.
- Other ConPTY terminals: work if they pass VT input and SGR mouse reports.
- The layout fits 80 by 24. Narrow terminals use short labels.
- If the mouse does nothing, set `NTKANBAN_MOUSE=0` and use the keys.
- `tools/mousecheck.py` is a dev probe for mouse events. It prints the raw input for 15 seconds.

## Security

- The token goes in the `Authorization` header only. ntkanban never prints it or writes it to a log.
- The cache file `ntkanban-cache.json` holds task data. On POSIX it is mode `0600`.
- On POSIX, ntkanban warns when the token file is readable by other users. Run `chmod 600` on it. Windows has no such check: protect the token file with a folder ACL yourself.
- See `../../docs/threat-model.md` and `../../SECURITY.md`.

## Files

`ntkanban.py` (hub calls, boards, main loop), `tui.py` (drawing helpers), `detail_ui.py`, `devices_ui.py`, `admin_ui.py`, `runs_ui.py` (screens). Tests are `test_*.py`.
