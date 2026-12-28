# AW Watcher AFK Prompt

[![PyPI - Version](https://img.shields.io/pypi/v/aw-watcher-afk-prompt.svg)](https://pypi.org/project/aw-watcher-afk-prompt)
[![PyPI - Python Version](https://img.shields.io/pypi/pyversions/aw-watcher-afk-prompt.svg)](https://pypi.org/project/aw-watcher-afk-prompt)

---

This [ActivityWatch](https://activitywatch.net) "watcher" prompts you with a dialog when you return from an AFK (away from keyboard) break, asking what you were doing.

## Installation

Install through pip or pipx or clone the repository and install using the Makefile:

```console
git clone https://github.com/tobixen/aw-watcher-afk-prompt.git
cd aw-watcher-afk-prompt
make install
```

For a complete setup including systemd service:
```console
make install-all
```

### A note on which Python you install against

This is a Tk application, so it needs a Python whose Tk is built with **Xft**
(`python3 -c "import tkinter; print(tkinter.Tk().tk.call('::tk::pkgconfig','get','fontsystem'))"`
should print `xft`). Distro Pythons are fine. The interpreters `uv` downloads
(python-build-standalone) are **not**: their bundled Tk has no Xft, which means
the dialogs are drawn in the bitmap `fixed` font and you cannot type non-ASCII
characters (æøå, ü, …) into them.

`make install` therefore asks uv for a system Python (`--no-managed-python`). If
you install by hand, do the same — and if a dialog ever shows up in an ugly
bitmap font, that is the symptom; the watcher logs a warning about it at startup.

## Running

### Recommended: Using aw-qt

The recommended way to run this watcher is through [aw-qt](https://github.com/ActivityWatch/aw-qt), which manages both the server and watchers automatically. After installing aw-watcher-afk-prompt, aw-qt should detect and start it automatically.

### Alternative: Manual Start

If not using aw-qt, you can run it manually:
```console
aw-watcher-afk-prompt
```

Make sure `aw-server` is running first, along with whatever writes the
`aw-watcher-afk` bucket — `aw-watcher-afk` itself, or `aw-watcher-window-wayland`,
which reports AFK status too. That feed is the *only* source of AFK periods: this
watcher finds them in the gaps between its not-afk events, so without it there is
nothing to prompt about. If that feed is dead at a moment when it must have
something to say — this watcher starting, the machine resuming, you answering a
prompt, aw-watcher-lid seeing you arrive — you get a dialog saying so rather than
silence. See `feed_stale`.

### Alternative: systemd (Linux)

For users not using aw-qt who want automatic startup via systemd:

**Quick setup with Makefile:**
```console
make enable-service
```

**For Wayland users, also run:**
```console
make setup-wayland
```

This automatically configures your compositor to import the WAYLAND_DISPLAY environment variable.

## Configuration

The watcher can be configured via a config file or command-line arguments. Command-line arguments override config file settings.

### Config File

Configuration is stored in the ActivityWatch standard location:
```
~/.config/activitywatch/aw-watcher-afk-prompt/aw-watcher-afk-prompt.toml
```

The config file is created automatically with default values on first run if it doesn't exist.

### Command-line Arguments

You can override config file settings using command-line arguments:
```console
aw-watcher-afk-prompt --depth 15 --frequency 10 --length 3
```

Available options:
- `--depth`: Minutes to look into the past for events (default: from config or 10)
- `--frequency`: Seconds between AFK event checks (default: from config or 5)
- `--length`: Minimum AFK minutes before prompting (default: from config or 5)
- `--prompt-timeout`: Minutes before an unanswered prompt hides itself and is
  re-asked later, so it can't be buried under other windows and forgotten
  (default: from config or 5; `0` disables). Typing restarts the countdown, and
  the live "still AFK" dialog only starts it once you are back at the keyboard.
- `--feed-stale`: How many minutes the AFK feed gets to report something after a
  moment when it had to — this watcher starting, the machine resuming, you
  answering a prompt, aw-watcher-lid seeing you arrive, or another watcher
  reporting activity (see `--presence-bucket`) — before it is declared dead in the
  log and in a dialog (default: from config or 10; `0` disables). No feed means no
  prompts at all, however long you are away. This is deliberately not a general
  staleness timeout: the feed is *supposed* to be silent while you are away, so
  its silence only means anything measured against one of those moments.
- `--presence-timeout`: Seconds a not-afk event keeps meaning you are present
  after it stopped growing (default: from config or 300). A live AFK watcher
  keeps extending its newest event, so once one stops growing you have either
  left or the watcher has died. Raise it if your feed goes quiet for long
  stretches while you are actually at the keyboard — too short, and the live
  "still AFK" dialog appears in front of someone who is demonstrably there.
- `--presence-bucket`: Bucket name (substring) whose events prove a human is
  around, used only to tell a dead AFK feed from an ordinary absence. Repeatable;
  overrides the config `presence_buckets` list, which is **empty by default**.
  Only name watchers that stay silent while you are away. Check before you trust
  one: on the setup this was written for, `aw-watcher-web-chrome` turned out to
  emit an event every 90 seconds all night on a sleeping machine, which is quite
  enough to convict a perfectly healthy feed.
- `--display-wait`: Minutes to wait for the display server at startup before
  giving up (default: from config or 15). Started with the graphical session, this
  watcher can easily be up before the compositor is.
- `--call-merge`, `--call-activity`: Video calls and media players, see
  [Video Calls and Films](#video-calls-and-films). The patterns themselves
  (`passive_patterns`) are set in the config file only.
- `--testing`: Run in testing mode
- `--verbose`: Enable verbose logging

### Lid Watcher Integration (Optional)

This watcher can integrate with [aw-watcher-lid](https://github.com/tobixen/aw-watcher-lid) to also prompt you about laptop lid closures and system suspends, not just regular AFK periods.

**Why use both watchers?**

Lid events may sometimes be more accurate than the ordinary afk watcher (particularly for short-lived afk events), but won't catch cases where the laptop is left with the lid open, as well as when someone leaves the desktop computer.

**Setup:**
1. Install aw-watcher-lid: `pipx install aw-watcher-lid`
2. Start it (see [aw-watcher-lid README](https://github.com/tobixen/aw-watcher-lid#readme) for setup)
3. aw-watcher-afk-prompt will automatically detect and use it

**To disable lid integration:**
I.e. if having an external keyboard it's possible to close the lid without being AFK.  Set `enable_lid_events = false` in your config file - or skip installing the aw-watcher-lid.

## Features

### Split AFK Periods

Quite often one ends up doing multiple tasks in my afk periods, for instance it could be "lunch" for 20 minutes and "phone call" for 10 minutes.  The pop-up dialog has a **Split** button for splitting the afk time on multiple event lines.  You can add as many lines as needed and then edit either the start time or the duration of the event lines.  Tick **Lock** on a line to keep its duration when other durations change; **Distribute equally** shares the rest of the time evenly among the lines that aren't locked.  Typing a start time still moves the time between that line and the one before it, locked or not.  Left alone for `prompt_timeout` minutes (no typing or clicking), the split dialog snoozes like the ordinary prompt; the next prompt for that period says so, and **Split** brings back the lines you had.

### Video Calls and Films

Sitting in a video call or watching a film looks like an absence to the AFK
feed: minutes without touching the keyboard, a wiggle of the mouse, minutes
more. Each of those would be its own prompt, popping up in the middle of the
call or the film.

Such a "passive activity" is recognised from the window in focus (its title and
application name, from the window watcher) or from the browser's active tab (its
title and URL, from the [aw-watcher-web](https://github.com/ActivityWatch/aw-watcher-web)
extension, which reports it even while another window has the focus; a tab in an
unfocused browser only counts while it makes a sound). A glance at another
window of up to `call_glance` seconds (default 90) does not end it.

- **No prompt about the current absence while it goes on**, for up to 90
  minutes. Prompts about older, unrelated absences still show, as do the
  warnings (server unreachable, AFK feed dead); **Escape** snoozes any prompt.
- **One prompt per call or film afterwards**, covering its absences (those of
  the same kind at most `call_merge` minutes apart, default 15), with the
  activity its pattern suggests already filled in. The answer is posted for
  each absence separately, so the bucket still holds away time only; **Split**
  starts with one line per absence, so you can answer "coffee" for one of them.
- **An absence of more than 90 minutes is asked about on its own**, with nothing
  filled in: the film may have ended and you gone to bed. Nor is anything
  filled in once one film or call adds up to more than four hours away.
- With `call_activity = "log"`, the suggested activity is posted without asking,
  except for those with nothing filled in.

Each absence posted this way also carries the title of the window or tab it was
recognised by, under `passive` (titles can name a meeting or a customer).

The default `passive_patterns` recognise Jitsi Meet rooms, Google Meet, Zoom
meetings and webinars, Microsoft Teams meetings and calls and Slack huddles
(`video-call`), and MPlayer, mpv, VLC, YouTube and Netflix (`watching-video`).
Each entry is `[regular expression, suggested activity]`, searched for
case-insensitively. The default activities are single words, as answers may be
read as space-separated keywords. Only the Jitsi titles have been checked
against real data; titles differ between versions and languages, so check what
yours say while in a call. An empty list turns the feature off. For a platform
it does not know, press **Call/video…** in the prompt: it suggests a pattern
for the window you were in (the browser tab's host, the application's name, or
for a browser or terminal the window title), and keeps what you confirm in
`passive_patterns.json` next to `abbreviations.json`.

## Contributing

Here are some helpful links:

- [How to create an ActivityWatch watcher](https://docs.activitywatch.net/en/latest/examples/writing-watchers.html).
- ["Manually tracking away/offline-time" forum discussion](https://forum.activitywatch.net/t/manually-tracking-away-offline-time/284)

## History

This project was originally created by [Jeremiah England](https://github.com/Jeremiah-England) as `aw-watcher-ask-away`. It was forked and renamed by [Tobias Brox](https://github.com/tobixen) to `aw-watcher-afk-prompt` in 2026 due to inactive maintainer of the original project (see https://github.com/Jeremiah-England/aw-watcher-ask-away/issues/8).

## License

`aw-watcher-afk-prompt` is distributed under the terms of the [MIT](https://spdx.org/licenses/MIT.html) license.
