# 065 · What he saw: his page records the colony, second by second

**Status:** superseded: the colony left Command Bridge, and with it `/page/frames` and `command-bridge frames`. Tokens Not Included records the same thing itself: `GET http://127.0.0.1:8790/frames?t=<epoch>`, `&image=1` for the JPEG.

## Why

JJ: *"there should be a way for you [magnus] and Vela to screenshot and view what I'm viewing, real time. Specific photograms with timestamps ... so that you can correlate the timings of the things I'm saying to what's happening in the colony."*

Until now an agent had two weak options:
- `shot` opens its own headless page, which shows what's on disk, not what he saw.
- `spectate` probes see now, not the moment he spoke.

So "Rigel is near a door" could only be guessed at, minutes later.

## What

- **FR1 · The page records.** While the colony view is open, his page (not a mock or spectate page, unless `?frames=1`) appends one **state frame** per second. Each frame holds:
  - `t`, his clock (epoch) and `ui_sig`;
  - per agent: where the model puts it (`at`, `waiting`, `meet`) and where it's drawn (`pose`, `floor`, `walking`, `talking`, screen `x`/`y`).
- **FR2 · Pictures.** Every 5 s the page also takes a **JPEG** of the colony: at most 960 px wide, quality 0.6, about 30–60 KB, rendered in the same task so the WebGL buffer is intact.
- **FR3 · Sent.** Every 10 s the frames and pictures go to `POST /page/frames`, with the page's own token (`withSession`).
- **FR4 · Kept briefly.** The server keeps the last **15 minutes** in memory, never on disk. A restart forgets them.
- **FR5 · Read by time.** `GET /page/frames?at=|since=&until=[&agent=][&image=1]`, behind the token:
  - no query: the newest frame;
  - `at`: the nearest frame;
  - `since`/`until`: every frame in the range;
  - `agent`: only that worker in each frame;
  - `image`: the nearest JPEG, with its own time.
- **FR6 · The command.** `command-bridge frames [--at HH:MM:SS] [--since … --until …] [--agent NAME] [--image] [--out PATH]`:
  - times are today's local clock, the turn log's;
  - frames come back with an `at` clock string;
  - `--image` writes the JPEG (default `<sessions>/frames/frame-HHMMSS.jpg`) and returns `{path, at, off_by_s}`.

## Acceptance

- `tests/test_page_frames.py`:
  - nearest frame by time, range, agent filter, newest by default;
  - the nearest image comes back with its own time;
  - only 15 minutes are kept;
  - a bad post gets 400; no token gets 403;
  - the page posts to `/page/frames`.
- `scripts/office.py` AC6: a `?frames=1` page posts timestamped frames, where each agent is meant to be and is drawn, and a real JPEG (FF D8, 3–300 KB) every 5 s.

## Out of scope

- Disk persistence and longer history.
- Recording other views (sunflower, tree).
- Video. Pictures every 5 s plus state every second are enough to line a turn up with the colony.
