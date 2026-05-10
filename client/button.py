"""
GPIO button handler for the NDI Recorder client.

Provides an abstraction layer that works on both Raspberry Pi (gpiozero)
and OrangePi (OPi.GPIO) boards, with a keyboard fallback for development.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)

# Callbacks receive no arguments
ButtonCallback = Callable[[], None]


# ──────────────────────────────────────────────
# Abstract base
# ──────────────────────────────────────────────

class BaseButtonHandler:
    """Common interface for all button backends."""

    def __init__(self, on_press: ButtonCallback, debounce_seconds: float = 0.5) -> None:
        self.on_press = on_press
        self.debounce_seconds = debounce_seconds
        self._last_press: float = 0.0
        self._running = False

    def _debounced_press(self) -> None:
        """Fire callback only if enough time has passed since the last press."""
        now = time.monotonic()
        if now - self._last_press >= self.debounce_seconds:
            self._last_press = now
            logger.info("Button pressed — triggering callback")
            try:
                self.on_press()
            except Exception:
                logger.exception("Error in button callback")

    def start(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        self._running = False


# ──────────────────────────────────────────────
# gpiozero backend (Raspberry Pi)
# ──────────────────────────────────────────────

class GpiozeroButtonHandler(BaseButtonHandler):
    """Button handler using ``gpiozero`` (Raspberry Pi)."""

    def __init__(
        self,
        gpio_pin: int,
        on_press: ButtonCallback,
        debounce_seconds: float = 0.5,
        led_pin: int = 0,
    ) -> None:
        super().__init__(on_press, debounce_seconds)
        self.gpio_pin = gpio_pin
        self.led_pin = led_pin
        self._button = None
        self._led = None

    def start(self) -> None:
        from gpiozero import Button, LED

        self._button = Button(self.gpio_pin, bounce_time=self.debounce_seconds)
        self._button.when_pressed = lambda: self._debounced_press()

        if self.led_pin > 0:
            self._led = LED(self.led_pin)
            self._led.on()  # solid = ready

        self._running = True
        logger.info("gpiozero button handler started on GPIO %d", self.gpio_pin)

    def stop(self) -> None:
        super().stop()
        if self._led:
            self._led.off()
        if self._button:
            self._button.close()
        logger.info("gpiozero button handler stopped")

    def flash_led(self, duration: float = 1.0, blinks: int = 3) -> None:
        """Flash the LED to indicate an event (e.g. clip saved)."""
        if self._led is None:
            return
        threading.Thread(
            target=self._do_flash,
            args=(duration, blinks),
            daemon=True,
        ).start()

    def _do_flash(self, duration: float, blinks: int) -> None:
        if self._led is None:
            return
        interval = duration / (blinks * 2)
        for _ in range(blinks):
            self._led.off()
            time.sleep(interval)
            self._led.on()
            time.sleep(interval)


# ──────────────────────────────────────────────
# OPi.GPIO backend (OrangePi)
# ──────────────────────────────────────────────

class OrangePiButtonHandler(BaseButtonHandler):
    """Button handler using ``OPi.GPIO`` for OrangePi boards."""

    def __init__(
        self,
        gpio_pin: int,
        on_press: ButtonCallback,
        debounce_seconds: float = 0.5,
        led_pin: int = 0,
    ) -> None:
        super().__init__(on_press, debounce_seconds)
        self.gpio_pin = gpio_pin
        self.led_pin = led_pin
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        import OPi.GPIO as GPIO

        GPIO.setmode(GPIO.BOARD)
        GPIO.setup(self.gpio_pin, GPIO.IN, pull_up_down=GPIO.PUD_UP)

        if self.led_pin > 0:
            GPIO.setup(self.led_pin, GPIO.OUT)
            GPIO.output(self.led_pin, GPIO.HIGH)

        self._running = True
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="opi-button")
        self._thread.start()
        logger.info("OrangePi button handler started on pin %d", self.gpio_pin)

    def _poll_loop(self) -> None:
        import OPi.GPIO as GPIO

        prev_state = GPIO.HIGH
        while self._running:
            state = GPIO.input(self.gpio_pin)
            if prev_state == GPIO.HIGH and state == GPIO.LOW:
                self._debounced_press()
            prev_state = state
            time.sleep(0.02)  # 50 Hz polling

    def stop(self) -> None:
        super().stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        try:
            import OPi.GPIO as GPIO
            GPIO.cleanup()
        except Exception:
            pass
        logger.info("OrangePi button handler stopped")


# ──────────────────────────────────────────────
# Keyboard fallback (development / testing)
# ──────────────────────────────────────────────

class KeyboardButtonHandler(BaseButtonHandler):
    """
    Simulates a button via keyboard Enter key.

    Useful for development and testing without GPIO hardware.
    """

    def __init__(self, on_press: ButtonCallback, debounce_seconds: float = 0.5) -> None:
        super().__init__(on_press, debounce_seconds)
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._running = True
        self._thread = threading.Thread(target=self._input_loop, daemon=True, name="kbd-button")
        self._thread.start()
        logger.info("Keyboard button handler started (press Enter to trigger)")

    def _input_loop(self) -> None:
        while self._running:
            try:
                line = sys.stdin.readline()
                if not line:
                    break
                self._debounced_press()
            except (EOFError, OSError):
                break

    def stop(self) -> None:
        super().stop()
        logger.info("Keyboard button handler stopped")


# ──────────────────────────────────────────────
# Factory
# ──────────────────────────────────────────────

def create_button_handler(
    on_press: ButtonCallback,
    gpio_pin: int = 17,
    led_pin: int = 0,
    debounce_seconds: float = 0.5,
    backend: str = "auto",
) -> BaseButtonHandler:
    """
    Create the appropriate button handler for the current platform.

    Args:
        on_press: Callback fired on button press.
        gpio_pin: BCM/BOARD pin number.
        led_pin: LED pin (0 = disabled).
        debounce_seconds: Minimum interval between presses.
        backend: ``"auto"``, ``"gpiozero"``, ``"orangepi"``, or ``"keyboard"``.

    Returns:
        A :class:`BaseButtonHandler` subclass instance.
    """
    if backend == "keyboard":
        return KeyboardButtonHandler(on_press, debounce_seconds)

    if backend == "auto":
        # Try gpiozero first (RPi), then OPi.GPIO, fall back to keyboard
        try:
            import gpiozero  # noqa: F401
            backend = "gpiozero"
        except ImportError:
            try:
                import OPi.GPIO  # noqa: F401
                backend = "orangepi"
            except ImportError:
                logger.warning("No GPIO library found — falling back to keyboard input")
                return KeyboardButtonHandler(on_press, debounce_seconds)

    if backend == "gpiozero":
        return GpiozeroButtonHandler(gpio_pin, on_press, debounce_seconds, led_pin)
    elif backend == "orangepi":
        return OrangePiButtonHandler(gpio_pin, on_press, debounce_seconds, led_pin)
    else:
        raise ValueError(f"Unknown button backend: {backend}")
