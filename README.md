# presenter-dictation

Turns a Logitech Spotlight presenter into a push-to-talk button for [Hex](https://anoma.ly/hex) dictation.

Hold Back to switch between slides and dictation. In dictation mode, hold Next to talk. Hex pastes when you let go, and tapping Next sends it.

One Python file, standard library only, running as a systemd user service. Needs Hex and the Spotlight's USB receiver. Tested on Ubuntu 26.04 / GNOME 50 / Wayland.

## Install

```sh
./install.sh              # ~/.local/bin, udev rule (sudo), user service
./install.sh --uninstall
```

The udev rule lets whoever is at the computer use the Spotlight receiver and create a virtual keyboard for Enter, as Steam does for game controllers.

## Buttons

In dictation mode:

| Button          | Action                             |
|-----------------|------------------------------------|
| Hold Next       | talk; Hex pastes when you let go   |
| Tap Next        | send (Enter, once Hex has pasted)  |
| Triple-tap Next | hands-free; tap Next again to stop |
| Tap Back        | cancel dictation                   |
| Hold Back       | switch to slides                   |

Slides mode is the default: the presenter works as usual, and holding Back switches to dictation.

`presenter-dictation toggle` switches modes from a terminal or keyboard shortcut (GNOME shortcuts need the full path, `/home/<you>/.local/bin/presenter-dictation toggle`). `presenter-dictation check` shows what the presenter reports, and `journalctl --user -u presenter-dictation -f` follows the service log.

## How it works

The Spotlight reports a short press as an arrow key and a long press as a HID++ control that does nothing until software claims it. The service claims Next-hold and Back-hold (HID++ feature 0x1b04, as [Projecteur](https://github.com/jahnf/Projecteur) does), grabs the arrow keys only in dictation mode, and drives Hex with `hex dictation start`, `stop`, and `cancel`. Enter comes from a uinput keyboard once `hex status` no longer shows a dictation in progress (waiting at most 10 s).

Tests run without the presenter: `python3 -m unittest`.
