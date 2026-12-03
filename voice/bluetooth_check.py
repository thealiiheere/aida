"""Says, step by step, what stands between this computer and answering a phone's calls.

    uv run --group bluetooth python -m voice.bluetooth_check

Each line is OK or FAIL, and a FAIL says what to do. Nothing is changed.
"""

import asyncio
import shutil
import sys

from .config import VoiceSettings

HFP_AG = "0000111f-0000-1000-8000-00805f9b34fb"  # a phone offering hands-free calls
steps: list[tuple[bool | None, str, str]] = []


def step(ok: bool | None, name: str, detail: str = "") -> bool:
    steps.append((ok, name, detail))
    print(f"  {'OK  ' if ok else 'FAIL' if ok is False else '--  '}  {name}" + (f": {detail}" if detail else ""))
    return bool(ok)


def phones(objects: dict) -> list[tuple[str, bool, bool]]:
    """(name, paired, connected) of each Bluetooth device that offers hands-free calls."""
    found = []
    for properties in objects.values():
        device = properties.get("org.bluez.Device1")
        if not device:
            continue
        uuids = [str(u).lower() for u in getattr(device.get("UUIDs"), "value", device.get("UUIDs")) or []]
        if HFP_AG in uuids:
            value = lambda k: getattr(device.get(k), "value", device.get(k))
            found.append((str(value("Alias") or value("Address")), bool(value("Paired")), bool(value("Connected"))))
    return found


async def run() -> int:
    settings = VoiceSettings()
    step(settings.voice_engine == "gemini_live" and bool(settings.gemini_api_key) or settings.voice_engine != "gemini_live",
         "keys", "Gemini Live with a key" if settings.voice_engine == "gemini_live" else f"engine {settings.voice_engine}; run check.py for its keys")
    for tool in ("pactl", "parec", "pacat"):
        step(shutil.which(tool) is not None, f"{tool} installed", "" if shutil.which(tool) else "sudo apt install pulseaudio-utils")
    try:
        from dbus_fast import BusType
        from dbus_fast.aio import MessageBus
    except ImportError:
        step(False, "dbus-fast", "uv sync --group bluetooth")
        return report()
    try:
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    except Exception as exc:  # noqa: BLE001
        step(False, "system D-Bus", f"{type(exc).__name__}. Is this Linux with D-Bus running?")
        return report()
    step(True, "system D-Bus")

    async def proxy(service: str, path: str, interface: str):
        introspection = await bus.introspect(service, path)
        return bus.get_proxy_object(service, path, introspection).get_interface(interface)

    try:
        objects = await (await proxy("org.bluez", "/", "org.freedesktop.DBus.ObjectManager")).call_get_managed_objects()
    except Exception:  # noqa: BLE001
        step(False, "BlueZ (bluetoothd)", "sudo systemctl enable --now bluetooth")
        objects = {}
    if objects:
        adapters = [p["org.bluez.Adapter1"] for p in objects.values() if "org.bluez.Adapter1" in p]
        if not step(bool(adapters), "Bluetooth adapter", "" if adapters else "none found: plug in a USB adapter, or sudo rfkill unblock bluetooth"):
            return report()
        step(bool(getattr(adapters[0]["Powered"], "value", adapters[0]["Powered"])), "adapter is on", "bluetoothctl power on")
        found = phones(objects)
        step(bool(found), "a phone that offers calls is known", ", ".join(f"{n} (paired={p}, connected={c})" for n, p, c in found) or "pair it: bluetoothctl, scan on, pair, trust, connect")
        step(any(c for _, _, c in found) if found else False, "the phone is connected", "bluetoothctl connect <address>; on the phone allow calls")
    try:
        modems = list(await (await proxy("org.ofono", "/", "org.ofono.Manager")).call_get_modems())
    except Exception:  # noqa: BLE001
        step(False, "oFono", "sudo systemctl enable --now ofono")
        modems = []
    if modems or objects:
        from .bluetooth import modems_to_wake, pick_modem

        ready = pick_modem(modems)
        if step(ready is not None, "oFono has a phone that takes calls", ready or "none yet"):
            pass
        elif modems:
            todo = modems_to_wake(modems)
            step(False, "the phone's modem is off", f"{todo}: the phone line switches it on by itself when it starts" if todo else "paired but not offering calls: allow phone calls for this device on the phone")
        else:
            step(False, "oFono sees no modem", "check the phone is connected and the hands-free profile is allowed")
    process = await asyncio.create_subprocess_exec("pactl", "info", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL) if shutil.which("pactl") else None
    if process:
        out, _ = await process.communicate()
        step(process.returncode == 0, "PulseAudio or PipeWire answers", out.decode(errors="replace").split("Server Name:")[-1].splitlines()[0].strip() if process.returncode == 0 else "start it: systemctl --user start pulseaudio (or pipewire-pulse)")
    step(None, "call audio", "appears only while a call is answered; the phone line waits up to 8 s for it")
    return report()


def report() -> int:
    bad = [name for ok, name, _ in steps if ok is False]
    print("\n" + ("Ready: ring the phone from another one." if not bad else f"Fix first: {bad[0]}"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
