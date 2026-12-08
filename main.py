# Pico W: USB keyboard + WiFi HTTP trigger to wake the host computer.
# Fused build: original fork's USB layer + hardened WiFi/HTTP layer.
# V2.6
# Files to copy to the board root: main.py, usb_core.py, usb_hid.py,
# usb_keyboard.py.
#
# Origins:
#  - StatusLed / BOOTSEL recovery / UsbKeyboard / parse_path / serve loop:
#    from the original project template (uses the real usb_core.py API:
#    usb_core.get().init(..., remote_wakeup=True) + USBDevice().remote_wakeup())
#  - Watchdog with configurable probe port, per-client timeout, listen
#    backlog, /status JSON, dashboard, F13 key,
#    release retries, degraded USB mode: added.
#  - Observability: _send failures are counted per device and shown on the
#    dashboard and in /status (USB serial is off in normal operation, so
#    print() alone would be invisible).
#  - Scheduled reboot: after REBOOT_AFTER_MIN of uptime the board reboots
#    itself, but ONLY while the host is awake (USB not suspended). Rebooting
#    while the host sleeps would strand the board in degraded mode: a
#    suspended host does not enumerate USB, so the keyboard would never come
#    back until the next manual reboot.
#  - sendall(): response writes use sendall instead of send -- send() does
#    not guarantee the whole buffer goes out, and its return value (bytes
#    actually sent) was never checked.
#  - recv_request(): reads until the header terminator (\r\n\r\n) instead
#    of a single recv(1024), so a request split across TCP segments is not
#    mis-parsed as a 400. Capped at MAX_REQUEST_BYTES.
#
# Host-side prerequisites for wakeup: OS must allow this HID device to wake
# the computer, BIOS must allow USB wake. TEST_MODE keeps USB off.

import gc
import json
import os
import socket
import time

import machine
import network
import rp2
import usb_core
from machine import ADC, Pin, USBDevice
from usb_keyboard import KeyboardInterface

TEST_MODE = False

WIFI_SSID = "wifi"
WIFI_PASSWORD = "password"  # TODO: rotate this password; it was shared in a chat
WIFI_RETRY_MS = 10000
WIFI_POLL_MS = 50

BOOTSEL_WINDOW_MS = 10000
BOOTSEL_POLL_MS = 20
BOOTSEL_MIN_PRESS_MS = 50
BOOTSEL_MAX_PRESS_MS = 1000

HTTP_PORT = 80
CLIENT_TIMEOUT_S = 5       # idle/half-open clients can't hang the server
LISTEN_BACKLOG = 3         # browser favicon + parallel requests
MAX_REQUEST_BYTES = 2048   # cap on a request header; anything bigger is dropped

# Watchdog: probe the gateway on this TCP port every WATCHDOG_INTERVAL_MS.
# 53 (DNS) is almost always open from LAN on RouterOS/OpenWrt; change it to
# a port your router actually listens on if 53 is closed.
WATCHDOG_PORT = 53
WATCHDOG_INTERVAL_MS = 60000
WATCHDOG_TIMEOUT_S = 3

# Scheduled reboot: once uptime passes this, reboot at the next watchdog
# tick -- but only while the host is awake (see header note).
REBOOT_AFTER_MIN = 7 * 24 * 60

LED_FLASH_MS = 100
LED_REQUEST_MS = 1000
LED_WIFI_INTERVAL_MS = 1000
LED_CONNECTED_INTERVAL_MS = 10000

KEY_CODE = 0x68  # F13 raw HID keycode (harmless key; no KeyCode import needed)
KEY_HOLD_MS = 50
RESUME_DELAY_MS = 1000    # let the host resume polling after remote wakeup
USB_RECOVER_FAST_MS = 3000
USB_RECOVER_SLOW_MS = 15000

BOOT_MS = time.ticks_ms()
TEMP_SENSOR = ADC(4)
# RP2040 USBCTRL regs base is 0x50110000 (0x50100000 is DPRAM!);
# SIE_STATUS is at offset 0x50, bit 4 = SUSPENDED.
USB_SIE_STATUS = 0x50110050
USB_SUSPENDED_BIT = 0x10


class StatusLed:
    """Show WiFi state with short pulses and requests with a long pulse."""

    def __init__(self):
        self._pin = Pin("LED", Pin.OUT)
        self._connected = False
        self._pulse_until = None
        self._request_until = None
        self._next_flash = time.ticks_add(time.ticks_ms(), LED_WIFI_INTERVAL_MS)
        self._is_on = False
        self._pin.off()

    def _set(self, is_on):
        if self._is_on != is_on:
            self._pin.value(1 if is_on else 0)
            self._is_on = is_on

    def update(self, connected):
        now = time.ticks_ms()
        if connected != self._connected:
            self._connected = connected
            interval = LED_CONNECTED_INTERVAL_MS if connected else LED_WIFI_INTERVAL_MS
            self._next_flash = time.ticks_add(now, interval)
            self._pulse_until = None

        if self._request_until is not None:
            if time.ticks_diff(self._request_until, now) > 0:
                self._set(True)
                return
            self._request_until = None
            interval = LED_CONNECTED_INTERVAL_MS if connected else LED_WIFI_INTERVAL_MS
            self._next_flash = time.ticks_add(now, interval)
            self._pulse_until = None
            self._set(False)
            return

        if self._pulse_until is not None:
            if time.ticks_diff(self._pulse_until, now) > 0:
                self._set(True)
                return
            self._pulse_until = None
            self._set(False)

        if time.ticks_diff(now, self._next_flash) >= 0:
            interval = LED_CONNECTED_INTERVAL_MS if connected else LED_WIFI_INTERVAL_MS
            self._next_flash = time.ticks_add(now, interval)
            self._pulse_until = time.ticks_add(now, LED_FLASH_MS)
            self._set(True)
        else:
            self._set(False)

    def request_flash(self):
        now = time.ticks_ms()
        self._request_until = time.ticks_add(now, LED_REQUEST_MS)
        self._pulse_until = None
        self._set(True)

    def off(self):
        self._request_until = None
        self._pulse_until = None
        self._set(False)


def connect_wifi(led):
    """Join WiFi, retrying forever; never raises."""
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    wlan.config(pm=0xa11140)  # disable Wi-Fi power saving (fastest response)
    last_attempt = None
    while not wlan.isconnected():
        led.update(False)
        now = time.ticks_ms()
        if last_attempt is None or time.ticks_diff(now, last_attempt) >= WIFI_RETRY_MS:
            print("Connecting to WiFi", WIFI_SSID)
            try:
                wlan.connect(WIFI_SSID, WIFI_PASSWORD)
            except OSError as exc:
                print("WiFi connection attempt failed:", exc)
            last_attempt = now
        time.sleep_ms(WIFI_POLL_MS)
    led.update(True)
    print("WiFi connected, IP:", wlan.ifconfig()[0])
    return wlan


def select_builtin_driver(led):
    """Allow a short BOOTSEL press at startup to enable USB serial recovery."""
    if TEST_MODE:
        return False

    bootsel_button = getattr(rp2, "bootsel_button", None)
    if bootsel_button is None:
        print("BOOTSEL detection unavailable; using builtin_driver=False.")
        return False

    print("Press and release BOOTSEL within 10 seconds for USB serial access.")
    started_at = time.ticks_ms()
    pressed_at = None

    while time.ticks_diff(time.ticks_ms(), started_at) < BOOTSEL_WINDOW_MS:
        now = time.ticks_ms()
        is_pressed = bool(bootsel_button())
        led.update(False)

        if is_pressed and pressed_at is None:
            pressed_at = now
        elif not is_pressed and pressed_at is not None:
            press_ms = time.ticks_diff(now, pressed_at)
            pressed_at = None
            if BOOTSEL_MIN_PRESS_MS <= press_ms <= BOOTSEL_MAX_PRESS_MS:
                print("BOOTSEL short press detected; enabling USB serial.")
                return True

        time.sleep_ms(BOOTSEL_POLL_MS)

    print("No BOOTSEL short press; USB serial disabled.")
    return False


class UsbKeyboard:
    """USB HID keyboard able to wake a suspended host."""

    def __init__(self, led, builtin_driver):
        self._led = led
        self._keyboard = KeyboardInterface()
        self._builtin_driver = builtin_driver
        self.send_failures = 0  # HID reports that failed after all retries
        self.wake_count = 0  # successful /wake requests handled
        usb_core.get().init(
            self._keyboard,
            builtin_driver=builtin_driver,
            remote_wakeup=True,
        )
        print("USB keyboard configured; host enumeration can finish later.")

    def is_ready(self):
        return self._keyboard.is_open()

    def _send(self, keycodes, tries=1):
        for _ in range(tries):
            try:
                if self._keyboard.send_keys(keycodes):
                    return True
            except OSError:
                pass
            time.sleep_ms(100)
        self.send_failures += 1
        print("WARN: _send failed after", tries, "tries, keycodes:", keycodes)
        return False

    def wake(self):
        """Remote-wake the host if suspended, then send one F13 keystroke."""
        if not self.is_ready():
            self._recover()
            time.sleep_ms(200)
        if self._remote_wakeup():
            time.sleep_ms(RESUME_DELAY_MS)  # host resumes polling
        self.wake_count += 1
        self._send((KEY_CODE,))
        time.sleep_ms(KEY_HOLD_MS)
        self._release()

    def _recover(self):
        """Re-init USB so the host re-enumerates and configures the keyboard."""
        try:
            usb_core.get().init(
                self._keyboard,
                builtin_driver=self._builtin_driver,
                remote_wakeup=True,
            )
        except (OSError, RuntimeError, ValueError):
            pass

    def _release(self):
        """Best-effort key release; never counted as a send failure."""
        try:
            self._keyboard.send_keys(())
        except OSError:
            pass

    def release(self):
        """Release any key that may still be reported as pressed."""
        self._send((), tries=3)

    @staticmethod
    def _remote_wakeup():
        try:
            return USBDevice().remote_wakeup()
        except OSError:
            return False


def get_status(wlan):
    reading = TEMP_SENSOR.read_u16() * (3.3 / 65535)
    temp_c = round(27.0 - (reading - 0.706) / 0.001721, 1)
    try:
        rssi = wlan.status("rssi")
    except Exception:
        rssi = 0
    uptime_min = time.ticks_diff(time.ticks_ms(), BOOT_MS) // 60000
    free_kb = gc.mem_free() // 1024
    usb_suspended = bool(machine.mem32[USB_SIE_STATUS] & USB_SUSPENDED_BIT)
    return {
        "version": "2.6",
        "temp_c": temp_c,
        "rssi": rssi,
        "uptime_min": uptime_min,
        "free_kb": free_kb,
        "pc_state": "sleeping" if usb_suspended else "awake",
    }


def render_index(wlan, server_state):
    st = get_status(wlan)
    keyboard = server_state.get("keyboard")
    pc_text = "Sleeping (USB On Hold)" if st["pc_state"] == "sleeping" else "Running"
    usb_text = ("Ready" if keyboard.is_ready() else "Waiting for host") if keyboard else "Uninitialised (TEST_MODE?)"
    fail_text = str(keyboard.send_failures) if keyboard else "No Keyboard"
    wake_text = str(keyboard.wake_count) if keyboard else "0"
    elapsed_ms = time.ticks_diff(time.ticks_ms(), BOOT_MS)
    remaining_min = max(0, (REBOOT_AFTER_MIN * 60 * 1000 - elapsed_ms) // 60000)
    reboot_text = "{} Hour {} Minute".format(remaining_min // 60, remaining_min % 60)
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>PC Wake</title></head>"
        "<body style='font-family:sans-serif;max-width:420px;margin:24px auto;padding:0 16px'>"
        "<h2>PC Remove Wake</h2>"
        "<form action='/wake' method='get'>"
        "<button type='submit' style='width:100%;padding:16px;font-size:18px;cursor:pointer'>Wake Computer</button>"
        "</form>"
        "<form action='/reboot' method='get' style='margin-top:10px'>"
        "<button type='submit' style='width:100%;padding:12px;cursor:pointer' onclick=\"return confirm('Confirm to restart Pico？records will be cleared。')\">Restart Pico</button>"
        "</form>"
        "<form action='/thonny' method='get' style='margin-top:10px'>"
        "<button type='submit' style='width:100%;padding:12px;cursor:pointer' onclick=\"return confirm('Restart to enter Thonny ？')\">Enter Thonny Mode</button>"
        "</form>"
        "<div style='margin-top:20px;line-height:1.9;background:#f5f5f5;padding:14px;border-radius:8px'>"
        f"<div><b>Computer Status：</b>{pc_text}</div>"
        f"<div><b>USB Keyboard：</b>{usb_text}</div>"
        f"<div><b>Send Fail：</b>{fail_text} 次</div>"
        f"<div><b>Wake Count：</b>{wake_text} 次</div>"
        f"<div><b>Auto-Restart Counting：</b>{reboot_text}</div>"
        f"<div><b>USB attempt to recover：</b>{server_state.get('recover_count', 0)} 次</div>"
        f"<div><b>Pico Temp：</b>{st['temp_c']} °C</div>"
        f"<div><b>Wi-Fi Strength：</b>{st['rssi']} dBm</div>"
        f"<div><b>Running：</b>{st['uptime_min']} 分钟</div>"
        f"<div><b>Available Memory：</b>{st['free_kb']} KB</div>"
        f"<div><b>FW Version：</b>2.6</div>"
        "</div></body></html>"
    )


def gateway_reachable(wlan):
    gw = wlan.ifconfig()[2]
    if not gw or gw == "0.0.0.0":
        return False
    s = socket.socket()
    try:
        s.settimeout(WATCHDOG_TIMEOUT_S)
        s.connect((gw, WATCHDOG_PORT))
        return True
    except OSError:
        return False
    finally:
        s.close()


def recv_request(conn):
    """Read a request until the header terminator, or None if oversized.

    TCP is a byte stream: a single recv() can return only part of the
    request even when the whole thing is small, so keep reading until the
    blank line that ends the headers. The client timeout bounds how long
    this waits; a client that never finishes raises OSError.
    """
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(512)
        if not chunk:
            break  # client closed before finishing the request
        data += chunk
        if len(data) > MAX_REQUEST_BYTES:
            return None
    return data


def parse_path(request):
    """Extract the URL path from a raw HTTP request, or None if malformed."""
    request_line = request.split(b"\r\n", 1)[0]
    parts = request_line.split(b" ")
    if len(parts) < 2:
        return None
    return parts[1].split(b"?")[0]


def send_response(conn, status, body):
    conn.sendall(
        f"HTTP/1.1 {status}\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        "Connection: close\r\n\r\n"
    )
    conn.sendall(body.encode())


DONE_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    "<meta http-equiv='refresh' content='2;url=/'>"
    "<title>Wake sent</title></head>"
    "<body><h2>Wake up request sent</h2>"
    "<p>Returning to the control page…</p></body></html>"
)
ERROR_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    "<title>Error</title></head>"
    "<body><h2>Request error</h2></body></html>"
)

REBOOT_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    "<title>Rebooting</title></head>"
    "<body><h2>Pico 正在重启…</h2>"
    "<p>正在等待控制页恢复…</p>"
    "<script>"
    "function _r(){fetch('/').then(function(r){if(r.ok){location.href='/';}"
    "else{setTimeout(_r,2000);}}).catch(function(){setTimeout(_r,2000);});}"
    "setTimeout(_r,3000);"
    "</script></body></html>"
)

THONNY_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'>"
    "<title>Thonny mode</title></head>"
    "<body><h2>Pico 正在重启到 Thonny 调试模式…</h2>"
    "<p>正在等待控制页恢复…</p>"
    "<script>"
    "function _r(){fetch('/').then(function(r){if(r.ok){location.href='/';}"
    "else{setTimeout(_r,2000);}}).catch(function(){setTimeout(_r,2000);});}"
    "setTimeout(_r,3000);"
    "</script></body></html>"
)


def host_is_awake():
    """True if the USB bus is not suspended (host is up and polling)."""
    return not bool(machine.mem32[USB_SIE_STATUS] & USB_SUSPENDED_BIT)


def serve_forever(server_state, led, wlan):
    """Serve HTTP requests; call server_state['on_wake']() for GET /wake."""
    while True:
        addr = socket.getaddrinfo("0.0.0.0", HTTP_PORT)[0][-1]
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(addr)
        server.listen(LISTEN_BACKLOG)
        server.settimeout(0.1)
        print("HTTP server listening on port", HTTP_PORT)
        last_check = time.ticks_ms()
        last_usb_check = time.ticks_ms()
        usb_recover_fails = 0
        recover_count = 0

        while wlan.isconnected():
            # USB self-heal: if host is awake but keyboard never opened, re-init USB
            now_ms = time.ticks_ms()
            keyboard = server_state.get("keyboard")
            if keyboard and keyboard.is_ready():
                usb_recover_fails = 0
            elif keyboard:
                interval = (
                    USB_RECOVER_FAST_MS if usb_recover_fails < 3 else USB_RECOVER_SLOW_MS
                )
                if time.ticks_diff(now_ms, last_usb_check) >= interval:
                    last_usb_check = now_ms
                    usb_recover_fails += 1
                    recover_count += 1
                    server_state["recover_count"] = recover_count
                    try:
                        usb_core.get().init(
                            keyboard._keyboard,
                            builtin_driver=server_state.get("builtin_driver", False),
                            remote_wakeup=True,
                        )
                        print("USB recovery: re-initialized, waiting for host.")
                    except (OSError, RuntimeError, ValueError) as exc:
                        print("USB recovery failed:", exc)

            # Gateway watchdog + periodic GC + scheduled reboot
            if time.ticks_diff(time.ticks_ms(), last_check) >= WATCHDOG_INTERVAL_MS:
                last_check = time.ticks_ms()
                gc.collect()
                if not gateway_reachable(wlan):
                    print("WiFi watchdog: gateway unreachable, reconnecting...")
                    break

                if time.ticks_diff(time.ticks_ms(), BOOT_MS) >= REBOOT_AFTER_MIN * 60 * 1000:
                    if host_is_awake():
                        # Host is awake: it will re-enumerate us after the
                        # reboot. Rebooting while it sleeps would strand the
                        # board in degraded mode (no keyboard until a manual
                        # power cycle), so we only reset while awake.
                        print("Scheduled reboot (host is awake).")
                        keyboard = server_state.get("keyboard")
                        if keyboard:
                            keyboard.release()
                        time.sleep_ms(200)
                        machine.reset()
                    # else: host asleep, try again at the next watchdog tick

            try:
                conn, _ = server.accept()
                conn.settimeout(CLIENT_TIMEOUT_S)
            except OSError:
                led.update(wlan.isconnected())
                continue

            try:
                request = recv_request(conn)
                path = parse_path(request) if request else None
                if path == b"/wake":
                    server_state["on_wake"]()
                    send_response(conn, "200 OK", DONE_HTML)
                elif path == b"/":
                    send_response(conn, "200 OK", render_index(wlan, server_state))
                elif path == b"/status":
                    st = get_status(wlan)
                    keyboard = server_state.get("keyboard")
                    st["usb_ok"] = bool(keyboard and keyboard.is_ready())
                    st["send_failures"] = keyboard.send_failures if keyboard else None
                    st["wake_count"] = keyboard.wake_count if keyboard else 0
                    st["recover_count"] = server_state.get("recover_count", 0)
                    conn.sendall(
                        "HTTP/1.1 200 OK\r\n"
                        "Content-Type: application/json\r\n"
                        "Connection: close\r\n\r\n"
                    )
                    conn.sendall(json.dumps(st).encode())
                elif path == b"/reboot":
                    keyboard = server_state.get("keyboard")
                    if keyboard:
                        was_asleep = not host_is_awake()
                        try:
                            keyboard.wake()
                        except OSError:
                            pass
                        if was_asleep:
                            time.sleep_ms(3000)
                    send_response(conn, "200 OK", REBOOT_HTML)
                    time.sleep_ms(500)
                    machine.reset()
                elif path == b"/thonny":
                    try:
                        with open("thonny_mode", "w") as f:
                            f.write("1")
                    except OSError:
                        pass
                    keyboard = server_state.get("keyboard")
                    if keyboard:
                        was_asleep = not host_is_awake()
                        try:
                            keyboard.wake()
                        except OSError:
                            pass
                        if was_asleep:
                            time.sleep_ms(3000)
                    send_response(conn, "200 OK", THONNY_HTML)
                    time.sleep_ms(500)
                    machine.reset()
                elif path is None:
                    send_response(conn, "400 Bad Request", ERROR_HTML)
                else:
                    send_response(conn, "404 Not Found", ERROR_HTML)
            except OSError as exc:  # client disconnected mid-request
                print("HTTP error:", exc)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass
                gc.collect()

        # Watchdog or link loss: reconnect WiFi only, never touch USB.
        server.close()
        try:
            wlan.disconnect()
        except OSError:
            pass
        wlan.active(False)
        time.sleep_ms(1000)
        wlan = connect_wifi(led)


def main():
    led = StatusLed()
    builtin_driver = False
    try:
        if "thonny_mode" in os.listdir():
            os.remove("thonny_mode")
            builtin_driver = True
            print("Thonny mode requested; USB serial enabled.")
    except OSError:
        pass
    if not builtin_driver:
        builtin_driver = select_builtin_driver(led)
    wlan = connect_wifi(led)

    keyboard = None
    if TEST_MODE:
        print("TEST_MODE enabled: USB keyboard stays off, requests only print.")
    else:
        try:
            keyboard = UsbKeyboard(led, builtin_driver)
        except (RuntimeError, OSError) as exc:
            # Keep the dashboard up if USB initialization itself fails.
            print("USB keyboard init failed:", exc)

    state = {"keyboard": keyboard, "builtin_driver": builtin_driver}

    def on_wake():
        led.request_flash()
        print("Wake up request received !")
        if keyboard:
            try:
                keyboard.wake()
            except OSError as exc:
                print("Wake failed:", exc)

    state["on_wake"] = on_wake

    try:
        serve_forever(state, led, wlan)
    except KeyboardInterrupt:
        pass
    finally:
        if keyboard:
            keyboard.release()
        led.off()
        print("Finished.")


main()

