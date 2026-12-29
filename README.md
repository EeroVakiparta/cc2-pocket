# cc2-pocket

A small phone page for the **Elegoo Centauri Carbon 2** that works on your own network,
without Elegoo's cloud or the Matrix app.

- Status: state, file, percent, layer, time left, finish time, nozzle / bed / chamber
- Printer camera and one more camera (for example a Raspberry Pi camera in the room)
- Pause, resume, stop, and start a file that is already on the printer
- CANVAS slots with colour and material
- Printer error codes in plain words
- Optional: see a BIQU Panda Breath chamber heater and switch it **off**
- "Add to Home Screen" gives it its own icon

Python 3.9 or newer, standard library only. It runs on a 32-bit Raspberry Pi Zero 2 W.

> **Status: early.** Everything here passes its tests against a pretend printer
> (`tools/fake_printer.py`). It has **not yet been run against a real printer**. Until this
> line changes, treat the start / pause / stop buttons as untested on real hardware.

## How it works

The printer runs its own MQTT broker on port 1883 and a camera stream on port 8080.
cc2-pocket sits on a small computer on the same network as the printer, talks to those two
ports, and serves one web page. Your phone only talks to cc2-pocket.

```
phone  ──(private network, e.g. Tailscale)──>  cc2-pocket  ──(LAN)──>  printer :1883, :8080
```

The link to the printer is opened when somebody opens the page and closed about 90 seconds
after the last look, so it does not hold one of the printer's few client slots all day.
Cameras run only while somebody is watching and stop after 10 minutes.

Both cameras can be watched at the same time (stacked on a phone held upright, side by
side when it is turned). Camera quality is a frame-rate choice, shown with the data it
uses right now:

| Choice | Frames | Use |
|---|---|---|
| Auto | starts at 3 a second, between 1 every 2 s and 5 a second | follows the link: slows down when frames leave slowly, speeds up again when they leave at once |
| Saver | 1 every 2 s | mobile data, weak signal |
| Normal | `camera_fps` (3 a second) | everyday |
| Smooth | `camera_max_fps` (8 a second) | Wi-Fi |

The picture itself is passed on as the camera made it. Picture size and JPEG compression
are not changed, because that needs an image library and this runs on the standard
library only. A smaller picture has to be set on the camera itself.

## There is no login. Keep it private.

Anyone who can open the page can stop or start a print. Bind it to an address only your own
devices can reach, for example the Tailscale address of the computer it runs on. **Do not
put it on the open internet**, and do not port-forward it. The printer's own camera has no
login either.

## What it can and cannot send to the printer

Only these requests exist in the code (`cc2pocket/printer.py`, `METHODS`); everything else
is refused before it reaches the network:

| Request | Why |
|---|---|
| status, attributes, file list, CANVAS status | reading |
| camera on | the camera sends nothing until it is switched on |
| pause, resume, stop | the buttons |
| start print | the start sheet |

No temperatures, no moving axes, no fans or lights, no file upload or delete, no firmware.

Guards on the buttons, all checked on the server and not only in the page:

- **Start** needs: printer idle (asked fresh), the file really on the printer, a loaded
  CANVAS slot, a plate side, and the "plate is on, empty and clean" tick. The sheet shows a
  camera picture of the plate first. Bed levelling is always sent as off.
- **Stop** needs a hold-to-confirm.
- Pause and resume are refused when the printer is not in a fitting state.
- Requests from other web pages are refused (custom header check).
- Every action is written to a log file with time and the address it came from.

## Try it without a printer

```
python tools/fake_printer.py
```

In a second terminal, make a config that points at the pretend printer:

```json
{"name": "Fake printer", "host": "127.0.0.1", "sn": "FAKE0000000001", "mqtt_port": 18830,
 "printer_camera_url": "http://127.0.0.1:18080/",
 "second_camera_url": "http://127.0.0.1:18081/stream"}
```

```
CC2_ACCESS_CODE=fake-code python -m cc2pocket --config path/to/that.json
```

Open http://127.0.0.1:8090/. A pretend print takes about three minutes. The pretend camera
draws a picture only when Pillow is installed.

## Set up for a real printer

1. Copy `config.example.json` to `~/.config/cc2-pocket/config.json` and fill in:
   - `host`: the printer's address on your network (give it a fixed address in the router)
   - `sn`: the printer's serial number (touchscreen: Settings, Device)
   - `bind`: the address to listen on. `127.0.0.1` is the safe default; use the machine's
     Tailscale address to reach it from your phone
2. Put the printer's access code in `~/.config/cc2-pocket/access-code` (one line, file mode
   600). Never put it in the config or in git.
3. `python -m cc2pocket`
4. To run it at boot: `deploy/cc2-pocket.service` is an example systemd unit.

Optional config keys: `second_camera_url` and `second_camera_name` (any MJPEG or JPEG URL),
`heater_ws_url` (`ws://<heater>/ws` for a Panda Breath), `camera_fps` (default 3), `camera_max_fps` (default 8),
`port` (default 8090), `action_log`.

### LAN Only mode or cloud mode?

The printer has two modes (touchscreen: Settings, LAN Only):

- **LAN Only on**: the documented way to use the local MQTT broker. The Elegoo Matrix app
  and the slicer's cloud connection stop working while it is on.
- **LAN Only off (cloud mode)**: port 1883 is still open, but whether a local login is
  accepted, and with which code (access code or PIN code), is **not confirmed**. If it
  works, you keep the Matrix app as well. Try it and see what the link line at the top of
  the page says.

## Tests

```
python -m unittest discover -s tests -v
```

They start the pretend printer, the cameras and the server on free local ports and press
every button through HTTP, including the guards.

## Protocol sources

- [ELEGOO-3D/elegoo-link](https://github.com/ELEGOO-3D/elegoo-link): Elegoo's own SDK (Apache-2.0)
- [danielcherubini/elegoo-homeassistant](https://github.com/danielcherubini/elegoo-homeassistant),
  `docs/CC2_PROTOCOL.md`: community protocol notes (MIT)
- Error code names follow [Elegoo's wiki](https://wiki.elegoo.com/centauri-carbon-2-combo)

This project is not affiliated with Elegoo. Use it at your own risk: it can start a machine
that gets hot.

## Licence

MIT, see `LICENSE`.
