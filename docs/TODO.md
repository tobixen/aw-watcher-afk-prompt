# TODO List for aw-watcher-afk-prompt

This document tracks planned improvements, known issues, and future work for the aw-watcher-afk-prompt project.

## High Priority

### User Experience Improvements
- [x] Handle video calls better
  - Calls and media players are recognised from the focused window and the
    browser's active tab (`passive_patterns`); the prompt about the current
    absence waits while one goes on, and its absences are asked about once.
- [ ] Recognise calls and films no window or tab shows
  - A call in an unfocused native app (Zoom, Element, Signal) or a film in an
    unfocused player window goes unnoticed: the window watcher only reports
    the focused window. Audio/video device usage (PipeWire/PulseAudio streams
    on the microphone, camera or speakers) would catch them.
- [ ] A call window left focused after a call keeps looking like a call
  - Leave for lunch with the call window still in focus and the absence is
    taken as part of the call: asked about with `video-call` filled in, or with
    `call_activity = "log"`, logged as the call without asking. Only an
    absence of more than 90 minutes is kept out of it. The same goes for a
    window closed within `call_glance` seconds before you left, like a player
    that exits at the end of the film: the window feed does not say whether
    it was closed or only glanced away from.
- [ ] A tab that starts playing while you are away makes a film of the absence
  - A window has to come into focus within 90 seconds of the start of an
    absence to count, but an audible browser tab counts whenever it is heard: a
    video that plays by itself, or a call ringing in the browser. The same
    limit would lose real calls in a background tab, whose sound comes and
    goes.
- [ ] Multi-monitor placement under Wayland
  - The dialogs open centred on the monitor holding the mouse pointer, but
    under Wayland the pointer position comes from XWayland, which only learns
    it while the pointer is over an X11 window. With native Wayland windows
    under the pointer the position is stale, and the dialog may open on the
    monitor where the pointer last crossed an X11 window. Asking the
    compositor for the focused output (e.g. `swaymsg -t get_outputs`) would
    fix it, compositor by compositor.
  - Untested whether compositors honour the requested position at all for
    XWayland dialogs.
- [ ] Warning boxes still centre on the whole X screen
  - The "No AFK data" box (`show_warning`) and the error boxes are
    `tk_messageBox`es, which Tk places itself, so with several monitors they
    can still land on a seam.

## Medium Priority

### Manual operations

* The logic in aw-watcher-afk-prompt should possibly also be applicable when not-afk.
* aw-export-timewarrior: Should consider to ask for activity when the hints in the acticitywatcher data is weak
* Should be easy to specify that "activity with tags X today was Y".  Like, feh was used for sorting inventory, etc.

### Dialog & UI Enhancements
- [ ] Allow customizing the prompt from the prompt interface (__main__.py:25)
- [ ] Make configurable whether to show abbreviations panel by default (dialog.py:346)
- [ ] Implement easy snooze duration picker (dialog.py:372)
  - Quick buttons for common durations (5min, 15min, 30min)
  - Custom duration input

### Abbreviations System
- [ ] Link abbreviations JSON file for direct editing (dialog.py:100)
- [ ] Improve abbreviations display in settings (dialog.py:106)
  - Consider table view or searchable list
  - Show usage statistics
- [ ] Allow editing abbreviations in place (dialog.py:150)
  - Currently requires remove and re-add
  - Implement inline editing

### Code Quality
- [ ] A focus change nobody made can confirm a zero-length return
  - `_confirmed_return` takes any window change at least 1 s after a
    zero-length not-afk event as evidence the user is back. This watcher's own
    dialog taking focus (e.g. a deferred gap shown at a resume) or an app
    stealing focus passes too. Ignore the watcher's own windows in that check.
- [ ] Get request timeouts into aw-client upstream, then drop our override
  - aw-client sends every request without a timeout; `ActivityWatchClientWithTimeout`
    (core.py) copies its `_get`/`_post`/`_delete` to add one
  - aw-client is unpinned, so if those methods change upstream the copy quietly
    diverges
  - Upstream has it since 2026-12-27 (https://github.com/ActivityWatch/aw-client/pull/140,
    `request_timeout`), but not in a release yet: 0.5.15 is the latest. With the next one:
    require it in pyproject.toml, pass `request_timeout` and drop the class. Upstream takes
    one number for connect and read, while ours is (5, 20) seconds.
- [x] Start time and duration are applied on commit, not per keystroke
  - A half-typed value was parsed, logged at WARNING when it failed and
    applied when it parsed, rewriting the fields while they were typed in.
    Now applied on Enter, Tab, focus-out, OK and before lines are redrawn.
- [x] Wrap Entry widget for reuse across dialogs (dialog.py:215)
  - Created EnhancedEntry widget in widgets.py with keyboard shortcuts
  - Used in AWAskAwayDialog, BatchEditDialog, and split_dialog.py
- [x] Investigate why aw-watcher-afk uses queued=True (core.py:186)
  - queued=True enables persistent request queue for reliability
  - Bucket creation is queued and retried if server is temporarily down
  - Added queued=True to match pattern used by other watchers

## Low Priority / Future Considerations

### Data Management
- [ ] Option to add data to AFK events instead of separate bucket
  - Some users may prefer consolidated data
  - Make it configurable
  - Consider migration path

### Split dialog: pending input
- [x] "+" and "−" silently dropped a rejected start time or duration
  - They now name it and stop, as "Distribute equally" and OK do; "−" drops
    only what was typed into the line it removes.  A rejected hours value is
    also left in its field for OK and "Distribute equally" to name, instead
    of being put back.
- [x] A start time still being typed was lost when another line's start was
      committed first
  - Committing a start rewrote every line's start field, so on OK a second
    typed time was dropped, and a rejected one replaced while the error box
    still named it.  A start being typed is now kept, like a duration.

### Split Feature Enhancements
- [x] Start times can't be typed back under a 12-hour locale
  - `format_time_local` shows e.g. "2:30 PM" where the locale prefers 12-hour
    time, but the start-time field only parses `HH:MM`, so an edited time in
    that format is rejected.  Parse what is displayed (or always display 24 h).
  - `parse_time_local` (utils.py) now takes both `HH:MM` and the 12-hour form
    with the locale's AM/PM, case-insensitively, whatever the locale prefers.
- [ ] Add preset split templates
  - Common patterns like "lunch + walk" or "meeting + email"
  - User-defined templates
- [ ] Improve split validation feedback
  - More detailed error messages
  - Suggestions for fixing validation errors
- [ ] Add keyboard shortcuts in split dialog
  - Tab navigation between fields
  - Enter to add new activity
  - Delete key to remove activity

### Testing & Quality
- [ ] Add integration tests with real ActivityWatch server
  - Currently only unit tests and mocked integration tests
- [ ] Add UI automation tests
  - Test dialog interactions
  - Verify split feature workflows
- [ ] Performance testing with many events
  - Test with hundreds of recent events
  - Optimize event fetching and processing

### Documentation
- [ ] Create video tutorials
  - Basic usage walkthrough
  - Split feature demonstration
  - Configuration guide
- [ ] Add troubleshooting guide
  - Common issues and solutions
  - Debug logging instructions
- [ ] Document API for extensions
  - How to add custom dialog behaviors
  - Integration with other tools

## Completed ✓

- [x] Basic AFK period logging
- [x] Dialog with history/abbreviations
- [x] Configuration file support
- [x] Lid watcher integration (optional)
- [x] Split AFK period feature
  - [x] Split dialog UI
  - [x] Time validation and automatic calculation
  - [x] Split event metadata for export tools
  - [x] Unit and integration tests
- [x] --test-dialog flag for UI testing
- [x] Systemd service configuration
- [x] Wrap Entry widget for reuse across dialogs
  - [x] Created EnhancedEntry in widgets.py
  - [x] Added keyboard shortcuts (Ctrl+Backspace, Ctrl+w)
  - [x] Used in all dialogs for consistent behavior
- [x] Investigated and implemented queued=True for reliability

### Distribution & Installation
- [ ] Set up a website and documentation
  - Consider GitHub organization for better visibility
  - Provide installation guides and tutorials


## Ideas / Discussion Needed

### Call Detection
- How to reliably detect video calls?
  - Window title patterns (Zoom, Teams, Meet, etc.) — implemented, see
    `passive_patterns`
  - System audio/video device usage
  - Manual "in call" toggle button?

### Bucket Strategy
- Should we continue with separate bucket or merge into AFK events?
  - Pros of separate: Clean separation, doesn't pollute AFK data
  - Cons of separate: More complex queries for consumers
  - Could we support both modes?

### UI Framework
- Should we consider moving away from tkinter?
  - tkinter pros: stdlib, cross-platform
  - tkinter cons: limited styling, positioning issues
  - Alternatives: Qt (via PySide6), web-based (Electron-style)
  - Migration effort vs. benefit?

## Contributing

To work on any of these items:
1. Comment on the relevant GitHub issue or create one
2. Update this TODO with your progress
3. Submit a PR when ready

For more information, see [CONTRIBUTING.md](../CONTRIBUTING.md) (if it exists).
