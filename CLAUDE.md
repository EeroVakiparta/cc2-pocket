# CLAUDE.md: cc2-pocket

Phone page for the Elegoo Centauri Carbon 2. Read `README.md` first.

## Rules

- **This repo is public.** Never commit a real address, serial number, access code, PIN
  code, Tailscale address, host name, person's name or camera picture. Real settings live
  in `~/.config/cc2-pocket/` on the machine that runs it. Examples use `192.168.x.x`.
- **The method list in `cc2pocket/printer.py` (`METHODS`) is the safety line.** Do not add
  temperature, motion, fan, file-delete, upload or firmware methods without the owner
  asking for that exact feature. Every button's guard is checked on the server.
- **Bed levelling stays off in the start request.** It is run from the touchscreen.
- **Heater: off only.** No code path may switch it on. Its first message holds Wi-Fi
  settings: never log or return it.
- Standard library only (it runs on a 32-bit Pi Zero 2 W). Pillow is allowed in
  `tools/fake_printer.py` only, and optional there.
- Run `python -m unittest discover -s tests` after the last edit. Tests use the pretend
  printer, never a real one.
- Pressing start / pause / stop on a real printer from a session needs the owner's yes for
  that action.
- Plain English in user-facing text, no emojis.
