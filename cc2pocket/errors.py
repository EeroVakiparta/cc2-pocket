"""Short names for the error codes the printer shows. Titles follow Elegoo's wiki
(wiki.elegoo.com, Centauri Carbon 2 error codes); two are from own experience."""

CODES = {
    101: "Bed heating fault",
    102: "Bed temperature sensor disconnected",
    103: "Hotend heater fault",
    104: "Nozzle temperature sensor disconnected",
    109: "Filament run out",
    205: "Chamber temperature sensor disconnected",
    206: "Chamber temperature sensor shorted",
    304: "Z-axis motor error",
    605: "Pressure sensor data error",
    701: "Mainboard fan error",
    702: "Heat-break fan error",
    703: "Part-cooling fan error",
    704: "Auto-levelling failed",
    705: "Auxiliary fan error",
    706: "Chamber fan error",
    707: "Toolhead front cover detached",
    801: "Toolhead board connection error",
    802: "Levelling sensor connection error",
    803: "Critical system error, restart the printer (unofficial)",
    1026: "Bed levelling data missing",
    1101: "Exhaust vent failed to open",
    1102: "Exhaust vent failed to close",
    1211: "CANVAS filament run out",
    1220: "Filament stuck in extruder, unload by hand",
    1231: "Filament cut failed",
    1241: "Filament loading error",
    1242: "CANVAS feed to extruder failed",
    1243: "Extrusion failed, possible clog",
    1251: "Unload failed, jammed in CANVAS",
    1252: "Unload failed, stuck in extruder",
    1263: "Extrusion failed, spool tangle or jam",
    1265: "Filament detection failed, jammed",
    1266: "Abnormal filament trigger at toolhead",
    1267: "Abnormal filament trigger at toolhead",
    1301: "Printer paused itself: obstruction or print fault detected (unofficial)",
    2002: "Cloud access failed",
    2003: "Cloud start-up failed",
}


def explain(code) -> str:
    try:
        return CODES.get(int(code), "Unknown error")
    except (TypeError, ValueError):
        return "Unknown error"
