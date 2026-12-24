# -*- coding: utf-8 -*-
# tm1637_display.py
# Thread-safe, non-blocking TM1637 4-digit 7-segment display driver
# Uses gpiozero shared PinFactory (LGPIO on Raspberry Pi 5) to avoid RPi.GPIO conflicts.

import threading
import time
from gpiozero import Device


class TM1637:
    """
    Driver for the TM1637 4-digit 7-segment display.
    - Uses gpiozero's active PinFactory (compatible with Raspberry Pi 5 lgpio)
      so it never conflicts with Button / DigitalOutputDevice in coin_dispenser.py.
    - Runs 2-wire bit-banging on a dedicated background daemon thread so calling
      show(), show_number(), or clear() from GPIO interrupt callbacks or Kivy UI
      threads returns in microseconds without blocking pulse detection.
    - Enforces proper clock setup/hold delay (5 us) required by TM1637 on fast
      Raspberry Pi 5 CPUs.
    """

    BIT_DELAY = 0.000005  # 5 microseconds (< 250 kHz max TM1637 clock)

    _SEGMENTS = {
        '0': 0x3F, '1': 0x06, '2': 0x5B, '3': 0x4F,
        '4': 0x66, '5': 0x6D, '6': 0x7D, '7': 0x07,
        '8': 0x7F, '9': 0x6F, '-': 0x40, ' ': 0x00,
        '_': 0x08,
        'A': 0x77, 'B': 0x7C, 'C': 0x39, 'D': 0x5E,
        'E': 0x79, 'F': 0x71, 'G': 0x3D, 'H': 0x76,
        'I': 0x06, 'J': 0x1E, 'L': 0x38, 'N': 0x54,
        'O': 0x3F, 'P': 0x73, 'Q': 0x6B, 'R': 0x50,
        'S': 0x6D, 'T': 0x78, 'U': 0x3E, 'Y': 0x6E,
        'Z': 0x5B,
        'a': 0x77, 'b': 0x7C, 'c': 0x58, 'd': 0x5E,
        'e': 0x79, 'f': 0x71, 'h': 0x74, 'i': 0x04,
        'l': 0x38, 'n': 0x54, 'o': 0x5C, 'p': 0x73,
        'r': 0x50, 't': 0x78, 'u': 0x1C, 'y': 0x6E,
    }

    def __init__(self, clk_pin, dio_pin, brightness=7):
        self.CLK_PIN = int(clk_pin)
        self.DIO_PIN = int(dio_pin)
        self.brightness = max(0, min(int(brightness), 7))

        Device.ensure_pin_factory()
        self._factory = Device.pin_factory
        self._clk = self._factory.pin(self.CLK_PIN)
        self._dio = self._factory.pin(self.DIO_PIN)

        self._clk.function = 'output'
        self._clk.state = True
        self._dio.function = 'output'
        self._dio.state = True

        self._io_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._closed = False

        self._desired_segments = [0x00, 0x00, 0x00, 0x00]
        self._desired_brightness = self.brightness
        self._last_written_segments = None
        self._last_written_brightness = None
        self._dirty = True

        self._flush_hardware([0x00, 0x00, 0x00, 0x00], self.brightness)
        self._last_written_segments = [0x00, 0x00, 0x00, 0x00]
        self._last_written_brightness = self.brightness
        self._dirty = False

        self._worker = threading.Thread(
            target=self._render_loop,
            name="TM1637DisplayWorker",
            daemon=True,
        )
        self._worker.start()

    def _delay(self):
        time.sleep(self.BIT_DELAY)

    def _set_dio_output(self, state):
        if self._dio.function != 'output':
            self._dio.function = 'output'
        self._dio.state = bool(state)

    def _start(self):
        self._set_dio_output(True)
        self._clk.state = True
        self._delay()
        self._set_dio_output(False)
        self._delay()
        self._clk.state = False
        self._delay()

    def _stop(self):
        self._clk.state = False
        self._set_dio_output(False)
        self._delay()
        self._clk.state = True
        self._delay()
        self._set_dio_output(True)
        self._delay()

    def _write_byte(self, data):
        val = int(data) & 0xFF
        for _ in range(8):
            self._clk.state = False
            self._set_dio_output(bool(val & 0x01))
            self._delay()
            self._clk.state = True
            self._delay()
            val >>= 1

        self._clk.state = False
        self._dio.function = 'input'
        try:
            self._dio.pull = 'up'
        except Exception:
            pass
        self._delay()
        self._clk.state = True
        self._delay()
        ack = not bool(self._dio.state)
        self._clk.state = False
        self._set_dio_output(False)
        self._delay()
        return ack

    def _write_command(self, cmd):
        self._start()
        self._write_byte(cmd)
        self._stop()

    def _flush_hardware(self, segments, brightness):
        with self._io_lock:
            if self._closed:
                return
            self._write_command(0x40)
            self._start()
            self._write_byte(0xC0)
            for seg in segments[:4]:
                self._write_byte(seg)
            self._stop()
            self._write_command(0x88 + (int(brightness) & 0x07))

    def _render_loop(self):
        while not self._closed:
            self._wake_event.wait(timeout=0.5)
            self._wake_event.clear()
            if self._closed:
                break

            with self._state_lock:
                if not self._dirty:
                    continue
                target_seg = list(self._desired_segments)
                target_bri = self._desired_brightness
                self._dirty = False

            if (
                target_seg == self._last_written_segments
                and target_bri == self._last_written_brightness
            ):
                continue

            try:
                self._flush_hardware(target_seg, target_bri)
                self._last_written_segments = target_seg
                self._last_written_brightness = target_bri
            except Exception as e:
                print(f"[TM1637] Hardware write error: {e}")

    def _queue_segments(self, segments, sync=False):
        seg_list = [int(x) & 0xFF for x in list(segments)[:4]]
        while len(seg_list) < 4:
            seg_list.insert(0, 0x00)

        if sync:
            with self._state_lock:
                self._desired_segments = list(seg_list)
                self._dirty = False
                bri = self._desired_brightness
            try:
                self._flush_hardware(seg_list, bri)
                self._last_written_segments = list(seg_list)
                self._last_written_brightness = bri
            except Exception as e:
                print(f"[TM1637] Sync write error: {e}")
            return

        with self._state_lock:
            if (
                seg_list == self._desired_segments
                and not self._dirty
                and seg_list == self._last_written_segments
            ):
                return
            self._desired_segments = seg_list
            self._dirty = True
        self._wake_event.set()

    def set_brightness(self, brightness):
        """Set display brightness (0-7)."""
        new_bri = max(0, min(int(brightness), 7))
        with self._state_lock:
            self.brightness = new_bri
            self._desired_brightness = new_bri
            self._dirty = True
        self._wake_event.set()

    def write(self, segments, colon=False, sync=False):
        """Queue raw 4-byte segments to the display."""
        display_segments = list(segments)[:4]
        while len(display_segments) < 4:
            display_segments.insert(0, 0x00)
        if colon:
            display_segments[1] |= 0x80
        self._queue_segments(display_segments, sync=sync)

    def encode_string(self, string, colon=False):
        """Encode up to 4 characters (with optional decimal points) into 4 segment bytes."""
        s = str(string).strip()
        segments = [0x00, 0x00, 0x00, 0x00]
        display_pos = 3
        dot_pending = False

        for char in reversed(s):
            if display_pos < 0:
                break
            if char == '.':
                dot_pending = True
                continue
            segment = self._SEGMENTS.get(char, 0x00)
            if dot_pending:
                segment |= 0x80
                dot_pending = False
            segments[display_pos] = segment
            display_pos -= 1

        if colon:
            segments[1] |= 0x80
        return segments

    def show(self, string, colon=False, sync=False):
        """Display a string or number of up to 4 characters (non-blocking)."""
        segments = self.encode_string(string, colon=colon)
        self._queue_segments(segments, sync=sync)

    def show_number(self, num, colon=False, sync=False):
        """Display an integer or float number formatted automatically for 4 digits."""
        if not isinstance(num, (int, float)):
            self.show("None", colon=colon, sync=sync)
            return

        if isinstance(num, float):
            if abs(num) >= 1000:
                s = str(int(round(num, 0)))
            elif abs(num) >= 100:
                s = "{:.1f}".format(num)
            else:
                s = "{:.2f}".format(num)
        else:
            s = str(num)

        digit_count = sum(1 for c in s if c.isdigit())
        negative_extra = 1 if s.startswith('-') else 0
        if digit_count + negative_extra > 4:
            self.show("----", colon=colon, sync=sync)
            return

        self.show(s, colon=colon, sync=sync)

    def clear(self, sync=True):
        """Clear all 4 digits."""
        self._queue_segments([0x00, 0x00, 0x00, 0x00], sync=sync)

    def cleanup(self):
        """Blank the display and release ONLY the TM1637 CLK/DIO pins."""
        if self._closed:
            return
        try:
            self.clear(sync=True)
        except Exception:
            pass

        self._closed = True
        self._wake_event.set()
        if self._worker.is_alive():
            self._worker.join(timeout=0.5)

        with self._io_lock:
            for pin in (self._clk, self._dio):
                try:
                    pin.close()
                except Exception:
                    pass
