# -*- coding: utf-8 -*-
# coin_dispenser.py
# Hardware controller for WashLover Coin Exchange Machine (Raspberry Pi 5)
# Version 5.7.3 — 100% Matched to server.py MQTT Accounting Logic
#
# Root-Cause Fix for 2x Server Coin Deduction (verified directly against server.py):
# - In `server.py` (`on_message`), if a payload contains `"coin_stock"`, `server.py` first
#   sets `stats_device["coin_inventory"] = data["coin_stock"]` (e.g. 100 -> 90), AND THEN
#   also checks `if "coins_dispensed_actual" in data:` and subtracts `coins_out` AGAIN
#   (`coin_inventory -= 10` -> 90 - 10 = 80)!
# - Therefore, `exchange/success` and `exchange/error` MUST NEVER include `"coin_stock"`
#   or `"config"` alongside `"coins_dispensed_actual"`. Omitting `"coin_stock"` from
#   dispense event payloads ensures `server.py` deducts `coins_dispensed_actual` ONCE
#   (100 -> 90 on 100 THB cash, and 80 -> 78 when only 2 coins exit before timeout).
# - For QR payments from unmodified `app.py` (which sends `coins_dispensed: 0` in
#   `payment/success`), `coin_dispenser.py` publishes `exchange/success` with
#   `bill_value_received: 0` and `coins_dispensed_actual: <actual>` (no `"coin_stock"`),
#   so `server.py` deducts the QR coins once without double-counting cash revenue.
# - For remote Admin MQTT dispense (`command: "dispense"`), preserves `"comment": "Admin"`
#   so `server.py` classifies it under `manual_dispense_*` and `machine_dispense_history`.

import fcntl
import json
import os
import queue
import socket
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime

import paho.mqtt.client as mqtt
import pytz
from gpiozero import Button, DigitalOutputDevice

from tm1637_display import TM1637

# --- Global Configurations ---
APP_VERSION = "5.7.3"
bangkok_tz = pytz.timezone('Asia/Bangkok')
APP_BASE_PATH = os.environ.get('COIN_APP_BASE_PATH', '/home/pi5/application')


def get_raspberry_serial_number():
    try:
        with open('/sys/firmware/devicetree/base/serial-number', 'r') as f:
            serial_number = f.read().strip().replace('\u0000', '')
            if serial_number:
                return serial_number
    except Exception:
        pass
    try:
        with open('/proc/cpuinfo', 'r') as f:
            for line in f:
                if line.startswith('Serial'):
                    serial = line.split(':')[1].strip()
                    if serial:
                        return serial
    except Exception:
        pass
    return "unknown_pi"


DEVICE_ID = get_raspberry_serial_number()
MQTT_BROKER = '141.98.19.212'
MQTT_PORT = 1883
MQTT_CLIENT_ID = f"coin_dispenser_hw_{DEVICE_ID}"
MQTT_TOPIC_STATUS = f"coin_machine/{DEVICE_ID}/status"
MQTT_TOPIC_EXCHANGE_SUCCESS = f"coin_machine/{DEVICE_ID}/exchange/success"
MQTT_TOPIC_EXCHANGE_ERROR = f"coin_machine/{DEVICE_ID}/exchange/error"
MQTT_TOPIC_COMMAND = f"coin_machine/{DEVICE_ID}/command"
MQTT_TOPIC_RESPONSE = f"coin_machine/{DEVICE_ID}/response"


def get_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0.2)
    try:
        s.connect(("10.254.254.254", 1))
        ip_address = s.getsockname()[0]
    except Exception:
        ip_address = "127.0.0.1"
    finally:
        s.close()
    return ip_address


def get_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            return round(int(f.read()) / 1000.0, 1)
    except Exception:
        return "N/A"


def now_bangkok_str():
    return datetime.now(bangkok_tz).strftime('%Y-%m-%d %H:%M:%S')


@contextmanager
def cross_process_file_lock(lock_path):
    """
    Acquire an exclusive OS-level flock across processes (e.g. root api.py and pi5 app.py).
    Ensures 0o666 permissions on the lockfile so neither user hits PermissionError.
    """
    lock_dir = os.path.dirname(lock_path)
    if lock_dir:
        os.makedirs(lock_dir, exist_ok=True)

    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o666)
    try:
        try:
            os.fchmod(fd, 0o666)
        except Exception:
            pass
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def atomic_write_json(target_path, data):
    """
    Write JSON to a temporary file in the same directory, set 0o666 permissions
    so both root (api.py) and pi5 (app.py) can read/write it, fsync, and atomically
    replace target_path so readers never observe a 0-byte or half-written file.
    """
    target_dir = os.path.dirname(target_path) or "."
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=target_dir)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp_path, 0o666)
        except Exception:
            pass
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        raise


sending_status = {
    "coin_stock": 0,
    "status": "ready",
    "coins_to_dispense_target": 0,
    "coins_dispensed_count": 0,
    "bill_pulse_count": 0,
    "comment": "พร้อมใช้งาน",
    "message": None,
}


class CoinDispenserManager:
    def __init__(self, base_path=None):
        self.base_path = base_path or APP_BASE_PATH
        self.RUN_STATUS = sending_status

        # --- File Paths ---
        self.CONFIG_SYSTEM_FILE = os.path.join(self.base_path, 'config.json')
        self.COIN_CONFIG_FILE = os.path.join(self.base_path, 'config_coin.json')
        self.TRANSACTION_LOG_FILE = os.path.join(self.base_path, 'transactions.json')
        self.RUN_STATUS_FILE = os.path.join(self.base_path, 'run_status.json')
        self._COIN_LOCK_FILE = os.path.join(self.base_path, '.coin_state.lock')
        self._TXN_LOCK_FILE = os.path.join(self.base_path, '.transactions.lock')
        self._INSTANCE_LOCK_FILE = os.path.join(self.base_path, '.dispenser_instance.lock')

        # Acquire single-instance OS lock so two processes never run simultaneously
        self._instance_lock_fd = None
        self._acquire_single_instance_lock()

        # --- Thread Synchronization & Queues ---
        self._state_lock = threading.RLock()
        self._worker_queue = queue.Queue()
        self._dispense_queue = queue.Queue()
        self._shutdown_event = threading.Event()
        self._progress_flush_queued = False
        self._published_tx_uids = set()

        # Delta counters for cross-process safe stock accounting
        self._unflushed_stock_delta = 0
        self._unflushed_credit_delta = 0
        self._unflushed_error_delta = 0
        self._last_synced_coin_mtime = 0.0
        self._last_known_stock_snapshot = 0

        # --- Load System Config ---
        self.load_system_config()

        # --- Runtime Dispensing States ---
        self.message = "พร้อมใช้งาน"
        self.current_source_type = "biller"
        self.current_ordered_by = ""
        self.current_tx_uid = ""
        self.coins_to_dispense_target = 0
        self.coins_dispensed_count = 0
        self.is_dispensing_active = False
        self.bill_pulse_count = 0
        self.last_bill_pulse_time = 0.0
        self.current_transaction_bill_value = 0
        self.relay_start_time = 0.0
        self.last_coin_activity_time = 0.0
        self.retry_attempt = 0

        # Optical Coin Sensor Filtering State
        self._coin_pulse_start_mono = None
        self._last_valid_coin_mono = 0.0
        self._ignore_coin_sensor_until = 0.0

        # Biller Sensor Pulse Filtering State
        self._bill_pulse_start_mono = None
        self._last_valid_bill_pulse_mono = 0.0
        self._ignore_biller_sensor_until = 0.0

        # --- Hardware Objects ---
        self.relay = DigitalOutputDevice(
            self.GPIO_RELAY,
            active_high=self.RELAY_ACTIVE_HIGH,
            initial_value=False,
        )
        self.relay_reload = DigitalOutputDevice(
            self.GPIO_RELAY_REVERT,
            active_high=self.RELAY_ACTIVE_HIGH,
            initial_value=False,
        )
        self.biller_sensor = Button(self.BILER_SENSOR_PIN, pull_up=True, bounce_time=None)
        self.coin_sensor = Button(self.COIN_SENSOR_PIN, pull_up=True, bounce_time=None)

        self.biller_power = DigitalOutputDevice(
            self.BILER_POWER_PIN,
            active_high=self.BILLER_POWER_ACTIVE_HIGH,
            initial_value=False,
        )

        self.display = self._setup_tm1637()
        self.TM = self.display is not None

        # Detect resting state of sensors while motor & biller are OFF
        self._coin_idle_is_pressed = bool(self.coin_sensor.is_pressed)
        self._bill_idle_is_pressed = bool(self.biller_sensor.is_pressed)

        if not self._coin_idle_is_pressed:
            self.coin_sensor.when_pressed = self._on_coin_pulse_leading
            self.coin_sensor.when_released = self._on_coin_pulse_trailing
        else:
            print("[Hardware] Coin sensor detected resting-LOW polarity; inverting leading/trailing edges.")
            self.coin_sensor.when_released = self._on_coin_pulse_leading
            self.coin_sensor.when_pressed = self._on_coin_pulse_trailing

        if not self._bill_idle_is_pressed:
            self.biller_sensor.when_pressed = self._on_biller_pulse_leading
            self.biller_sensor.when_released = self._on_biller_pulse_trailing
        else:
            print("[Hardware] Biller sensor detected resting-LOW polarity; inverting leading/trailing edges.")
            self.biller_sensor.when_released = self._on_biller_pulse_leading
            self.biller_sensor.when_pressed = self._on_biller_pulse_trailing

        self.mqtt_client = None

        # --- Initial State Load ---
        self.COIN_CONFIG = {
            "datetime": now_bangkok_str(),
            "status": True,
            "active": True,
            "error": 0,
            "coin_stock": 0,
            "current_credit": 0.0,
            "bill_pulse_count": 0,
            "coins_dispensed_count": 0,
        }
        self.load_coin_config()
        self.set_relay_state(False)
        self.show_number_on_display(0)

        # --- Background Threads ---
        self.io_worker_thread = threading.Thread(
            target=self._io_worker_loop,
            name="CoinDispenserIOWorker",
            daemon=True,
        )
        self.dispense_queue_thread = threading.Thread(
            target=self._dispense_queue_loop,
            name="CoinDispenserQueueWorker",
            daemon=True,
        )
        self.biller_process_thread = threading.Thread(
            target=self._process_biller_pulses,
            name="BillerPulseProcessor",
            daemon=True,
        )
        self.relay_monitor_thread = threading.Thread(
            target=self._monitor_relay_timeout,
            name="RelayWatchdogMonitor",
            daemon=True,
        )

        self.io_worker_thread.start()
        self.dispense_queue_thread.start()
        self.biller_process_thread.start()
        self.relay_monitor_thread.start()

        # --- MQTT Client ---
        self.mqtt_client = self._setup_mqtt()

        # Set Biller Power according to initial stock
        self._update_biller_power_state()
        print(
            f"[Hardware] System Ready (v{APP_VERSION}). Stock={self.COIN_CONFIG.get('coin_stock', 0)}, "
            f"BillerPower={'ON' if self.biller_power.is_active else 'OFF'}"
        )

    def _acquire_single_instance_lock(self):
        """Prevent two Python processes from running CoinDispenserManager simultaneously."""
        try:
            os.makedirs(self.base_path, exist_ok=True)
            fd = os.open(self._INSTANCE_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o666)
            try:
                os.fchmod(fd, 0o666)
            except Exception:
                pass
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode('utf-8'))
            self._instance_lock_fd = fd
        except BlockingIOError:
            print("[CRITICAL] Another CoinDispenserManager instance is already running! Aborting duplicate instance.")
            raise RuntimeError("CoinDispenserManager is already running in another process.")
        except Exception as e:
            print(f"[Lock] Warning acquiring instance lock: {e}")

    def _release_single_instance_lock(self):
        if self._instance_lock_fd is not None:
            try:
                fcntl.flock(self._instance_lock_fd, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                os.close(self._instance_lock_fd)
            except Exception:
                pass
            self._instance_lock_fd = None

    # =========================================================================
    # 1. CONFIGURATION & ATOMIC STATE PERSISTENCE
    # =========================================================================
    def load_system_config(self):
        """Load hardware pins and dispensing timing parameters from config.json."""
        self.BILER_SENSOR_PIN = 25
        self.COIN_SENSOR_PIN = 12
        self.GPIO_RELAY = 26
        self.GPIO_RELAY_REVERT = 21
        self.BILER_POWER_PIN = 13
        self.TM_CLK = 2
        self.TM_DIO = 3

        self.RELAY_ACTIVE_HIGH = True
        self.BILLER_POWER_ACTIVE_HIGH = True
        self.USE_DRV8871_HARD_BRAKE = True
        self.BRAKE_DURATION_SEC = 0.05

        self.BILL_PULSE_MAPPING = {2: 20, 5: 50, 10: 100, 50: 500, 100: 1000}
        self.BILL_PULSE_TIMEOUT = 0.6
        self.RELAY_MAX_ACTIVE_TIME = 5.0
        self.COIN_PER_BAHT_RATIO = 10
        self.MAX_RETRY_ATTEMPTS = 1

        # Signal Filtering Thresholds
        self.COIN_MIN_PULSE_SEC = 0.008
        self.COIN_MAX_PULSE_SEC = 1.200
        self.COIN_COOLDOWN_SEC = 0.045
        self.BILL_MIN_PULSE_SEC = 0.008
        self.BILL_COOLDOWN_SEC = 0.025
        self.MIN_STOCK_FOR_BILLER = 2

        self.MQTT_BROKER_HOST = MQTT_BROKER
        self.MQTT_BROKER_PORT = MQTT_PORT

        if os.path.exists(self.CONFIG_SYSTEM_FILE):
            try:
                with open(self.CONFIG_SYSTEM_FILE, 'r', encoding='utf-8') as f:
                    sys_config = json.load(f)

                hw = sys_config.get('hardware', {})
                self.BILER_SENSOR_PIN = int(hw.get('biller_sensor_pin', self.BILER_SENSOR_PIN))
                self.COIN_SENSOR_PIN = int(hw.get('coin_sensor_pin', self.COIN_SENSOR_PIN))
                self.GPIO_RELAY = int(hw.get('gpio_relay', self.GPIO_RELAY))
                self.GPIO_RELAY_REVERT = int(hw.get('gpio_relay_revert', self.GPIO_RELAY_REVERT))
                self.BILER_POWER_PIN = int(hw.get('biller_power_pin', self.BILER_POWER_PIN))
                self.TM_CLK = int(hw.get('tm_clk', self.TM_CLK))
                self.TM_DIO = int(hw.get('tm_dio', self.TM_DIO))

                self.RELAY_ACTIVE_HIGH = bool(hw.get('relay_active_high', self.RELAY_ACTIVE_HIGH))
                self.BILLER_POWER_ACTIVE_HIGH = bool(
                    hw.get('biller_power_active_high', self.BILLER_POWER_ACTIVE_HIGH)
                )
                self.USE_DRV8871_HARD_BRAKE = bool(
                    hw.get('use_drv8871_hard_brake', self.USE_DRV8871_HARD_BRAKE)
                )
                self.BRAKE_DURATION_SEC = float(
                    hw.get('brake_duration_sec', self.BRAKE_DURATION_SEC)
                )

                mqtt_cfg = sys_config.get('mqtt', {})
                self.MQTT_BROKER_HOST = mqtt_cfg.get('broker', self.MQTT_BROKER_HOST)
                self.MQTT_BROKER_PORT = int(mqtt_cfg.get('port', self.MQTT_BROKER_PORT))

                raw_mapping = sys_config.get('BILL_PULSE_MAPPING', self.BILL_PULSE_MAPPING)
                self.BILL_PULSE_MAPPING = {int(k): int(v) for k, v in raw_mapping.items()}

                cfg_bill_timeout = float(sys_config.get('BILL_PULSE_TIMEOUT', self.BILL_PULSE_TIMEOUT))
                self.BILL_PULSE_TIMEOUT = max(0.5, cfg_bill_timeout)

                self.RELAY_MAX_ACTIVE_TIME = max(
                    0.5, float(sys_config.get('RELAY_MAX_ACTIVE_TIME', self.RELAY_MAX_ACTIVE_TIME))
                )
                self.COIN_PER_BAHT_RATIO = max(
                    1, int(sys_config.get('coin_per_baht_ratio', self.COIN_PER_BAHT_RATIO))
                )
                self.MAX_RETRY_ATTEMPTS = max(
                    1, int(sys_config.get('max_retry_attempts', self.MAX_RETRY_ATTEMPTS))
                )

                self.COIN_MIN_PULSE_SEC = float(
                    sys_config.get('coin_min_pulse_sec', self.COIN_MIN_PULSE_SEC)
                )
                self.COIN_COOLDOWN_SEC = float(
                    sys_config.get('coin_cooldown_sec', self.COIN_COOLDOWN_SEC)
                )
                self.BILL_MIN_PULSE_SEC = float(
                    sys_config.get('bill_min_pulse_sec', self.BILL_MIN_PULSE_SEC)
                )
                self.BILL_COOLDOWN_SEC = float(
                    sys_config.get('bill_cooldown_sec', self.BILL_COOLDOWN_SEC)
                )

                min_bill_baht = min(self.BILL_PULSE_MAPPING.values()) if self.BILL_PULSE_MAPPING else 20
                default_min_stock = max(1, min_bill_baht // self.COIN_PER_BAHT_RATIO)
                self.MIN_STOCK_FOR_BILLER = int(
                    sys_config.get('min_stock_for_biller', default_min_stock)
                )
            except Exception as e:
                print(f"[Config] Error loading config.json: {e}")

    def _default_coin_config(self):
        return {
            "datetime": now_bangkok_str(),
            "status": True,
            "active": True,
            "error": 0,
            "coin_stock": 0,
            "current_credit": 0.0,
            "bill_pulse_count": 0,
            "coins_dispensed_count": 0,
        }

    def load_coin_config(self):
        """
        Thread-safe and process-safe read of config_coin.json.
        Preserves any unflushed live coin deltas in RAM so mid-dispense reads never revert stock.
        """
        with self._state_lock:
            if not os.path.exists(self.COIN_CONFIG_FILE):
                self.COIN_CONFIG = self._default_coin_config()
                self._last_known_stock_snapshot = 0
                self.RUN_STATUS['coin_stock'] = 0
                self.save_coin_config()
                return self.COIN_CONFIG

            try:
                with cross_process_file_lock(self._COIN_LOCK_FILE):
                    with open(self.COIN_CONFIG_FILE, 'r', encoding='utf-8') as f:
                        loaded = json.load(f)
                if isinstance(loaded, dict) and 'coin_stock' in loaded:
                    base = self._default_coin_config()
                    base.update(loaded)
                    disk_stock = int(base.get('coin_stock', 0))
                    effective_stock = max(0, disk_stock + self._unflushed_stock_delta)
                    base['coin_stock'] = effective_stock
                    base['current_credit'] = float(base.get('current_credit', 0.0)) + self._unflushed_credit_delta
                    base['error'] = int(base.get('error', 0)) + self._unflushed_error_delta

                    self.COIN_CONFIG.update(base)
                    self._last_known_stock_snapshot = effective_stock
                    self.RUN_STATUS['coin_stock'] = effective_stock
                    try:
                        self._last_synced_coin_mtime = os.path.getmtime(self.COIN_CONFIG_FILE)
                    except Exception:
                        pass
            except Exception as e:
                print(f"[Config] Error loading config_coin.json: {e}")

            return self.COIN_CONFIG

    def sync_coin_config_if_modified(self):
        """Check if another process (e.g. api.py web panel) modified config_coin.json."""
        try:
            if not os.path.exists(self.COIN_CONFIG_FILE):
                return
            mtime = os.path.getmtime(self.COIN_CONFIG_FILE)
            if mtime != self._last_synced_coin_mtime:
                self.load_coin_config()
                self._update_biller_power_state()
        except Exception:
            pass

    def save_coin_config(self, explicit_stock=None):
        """
        Atomically merge pending deltas into local config_coin.json under an OS flock.
        """
        with self._state_lock:
            direct_assigned_stock = None
            ram_stock = int(self.COIN_CONFIG.get('coin_stock', 0))
            if explicit_stock is not None:
                direct_assigned_stock = max(0, int(explicit_stock))
            elif ram_stock != self._last_known_stock_snapshot:
                direct_assigned_stock = max(0, ram_stock)

            stock_delta = self._unflushed_stock_delta
            credit_delta = self._unflushed_credit_delta
            error_delta = self._unflushed_error_delta

            try:
                with cross_process_file_lock(self._COIN_LOCK_FILE):
                    disk_data = self._default_coin_config()
                    if os.path.exists(self.COIN_CONFIG_FILE):
                        try:
                            with open(self.COIN_CONFIG_FILE, 'r', encoding='utf-8') as f:
                                loaded = json.load(f)
                            if isinstance(loaded, dict) and loaded.get('status') != 'error':
                                disk_data.update(loaded)
                        except Exception as read_err:
                            print(f"[Config] Warning reading existing coin config, using RAM state: {read_err}")
                            disk_data.update(self.COIN_CONFIG)

                    if direct_assigned_stock is not None:
                        new_stock = direct_assigned_stock
                    else:
                        new_stock = max(0, int(disk_data.get('coin_stock', 0)) + stock_delta)

                    disk_data['datetime'] = now_bangkok_str()
                    disk_data['coin_stock'] = new_stock
                    disk_data['current_credit'] = float(disk_data.get('current_credit', 0.0)) + credit_delta
                    disk_data['error'] = max(0, int(disk_data.get('error', 0)) + error_delta)
                    disk_data['bill_pulse_count'] = int(self.COIN_CONFIG.get('bill_pulse_count', 0))
                    disk_data['coins_dispensed_count'] = int(self.COIN_CONFIG.get('coins_dispensed_count', 0))
                    disk_data['status'] = True
                    disk_data['active'] = True

                    atomic_write_json(self.COIN_CONFIG_FILE, disk_data)

                    self._unflushed_stock_delta = 0
                    self._unflushed_credit_delta = 0
                    self._unflushed_error_delta = 0
                    self.COIN_CONFIG.update(disk_data)
                    self._last_known_stock_snapshot = new_stock
                    self.RUN_STATUS['coin_stock'] = new_stock
                    try:
                        self._last_synced_coin_mtime = os.path.getmtime(self.COIN_CONFIG_FILE)
                    except Exception:
                        pass
            except Exception as e:
                print(f"[Config] Error saving config_coin.json: {e}")

        self._update_biller_power_state()

    def set_coin_stock(self, new_stock):
        """Explicitly set coin_stock to an exact non-negative integer."""
        with self._state_lock:
            val = max(0, int(new_stock))
            self._unflushed_stock_delta = 0
            self.COIN_CONFIG['coin_stock'] = val
            self._last_known_stock_snapshot = val
            self.RUN_STATUS['coin_stock'] = val
            self.save_coin_config(explicit_stock=val)
            return self.COIN_CONFIG['coin_stock']

    def adjust_coin_stock(self, delta):
        """Atomically add or subtract coins from the latest persisted coin_stock."""
        with self._state_lock:
            self._unflushed_stock_delta += int(delta)
            self._last_known_stock_snapshot = max(0, self._last_known_stock_snapshot + int(delta))
            self.COIN_CONFIG['coin_stock'] = self._last_known_stock_snapshot
            self.RUN_STATUS['coin_stock'] = self._last_known_stock_snapshot
            self.save_coin_config()
            return self.COIN_CONFIG['coin_stock']

    def _reset_counters(self):
        """Reset error, credit, and pulse counters while preserving coin_stock."""
        with self._state_lock:
            self._unflushed_credit_delta = 0
            self._unflushed_error_delta = 0
            try:
                with cross_process_file_lock(self._COIN_LOCK_FILE):
                    disk_data = self._default_coin_config()
                    if os.path.exists(self.COIN_CONFIG_FILE):
                        try:
                            with open(self.COIN_CONFIG_FILE, 'r', encoding='utf-8') as f:
                                loaded = json.load(f)
                            if isinstance(loaded, dict):
                                disk_data.update(loaded)
                        except Exception:
                            disk_data.update(self.COIN_CONFIG)

                    disk_data['error'] = 0
                    disk_data['current_credit'] = 0.0
                    disk_data['bill_pulse_count'] = 0
                    disk_data['coins_dispensed_count'] = 0
                    disk_data['datetime'] = now_bangkok_str()
                    atomic_write_json(self.COIN_CONFIG_FILE, disk_data)
                    self.COIN_CONFIG.update(disk_data)
                    self._last_known_stock_snapshot = int(disk_data.get('coin_stock', 0))
                    self.RUN_STATUS['coin_stock'] = self._last_known_stock_snapshot
            except Exception as e:
                print(f"[Config] Error resetting counters: {e}")

    # =========================================================================
    # 2. TRANSACTION LOGGING (DEDUPLICATED FOR QR & PARTIAL/FAILED PAYOUTS)
    # =========================================================================
    def save_transaction_log(self, data):
        """
        Thread-safe and process-safe write to local transactions.json.
        Updates matching pre-logged QR records in-place with actual dispensed coin count
        so local /sales dashboard never double-counts QR transactions.
        """
        entry = dict(data)
        if 'timestamp' not in entry:
            entry['timestamp'] = now_bangkok_str()

        ref_candidate = entry.get('refId') or entry.get('comment')
        is_qr_source = entry.get('source') == 'qr_payment' or entry.get('type') == 'qr_payment'

        try:
            with cross_process_file_lock(self._TXN_LOCK_FILE):
                logs = []
                if os.path.exists(self.TRANSACTION_LOG_FILE):
                    try:
                        with open(self.TRANSACTION_LOG_FILE, 'r', encoding='utf-8') as f:
                            loaded = json.load(f)
                        if isinstance(loaded, list):
                            logs = loaded
                    except Exception:
                        logs = []

                matched_qr_entry = None
                if entry.get('error_msg') != 'over_dispense':
                    if (
                        ref_candidate
                        and ref_candidate not in ("Biller", "Admin", "Workplace", "พร้อมใช้งาน")
                    ):
                        for existing in reversed(logs[-20:]):
                            if not isinstance(existing, dict):
                                continue
                            if existing.get('type') == 'qr_payment' and (
                                existing.get('refId') == ref_candidate
                                or existing.get('transaction_id') == ref_candidate
                            ):
                                matched_qr_entry = existing
                                break
                    elif is_qr_source and logs:
                        latest = logs[-1]
                        if (
                            isinstance(latest, dict)
                            and latest.get('type') == 'qr_payment'
                            and 'coins_dispensed' not in latest
                        ):
                            matched_qr_entry = latest

                if matched_qr_entry is not None:
                    actual_coins = int(entry.get('coins_dispensed', 0))
                    target_coins = int(entry.get('coins_target', matched_qr_entry.get('coins', actual_coins)))
                    matched_qr_entry['status'] = entry.get('status', 'success')
                    matched_qr_entry['coins'] = actual_coins
                    matched_qr_entry['coins_target'] = target_coins
                    matched_qr_entry['coins_dispensed'] = actual_coins
                    matched_qr_entry['coin_stock'] = entry.get('coin_stock', self.COIN_CONFIG.get('coin_stock', 0))
                    if 'coins_shortage' in entry:
                        matched_qr_entry['coins_shortage'] = entry['coins_shortage']
                    if 'error_msg' in entry:
                        matched_qr_entry['error_msg'] = entry['error_msg']
                        matched_qr_entry['message'] = entry.get('message', matched_qr_entry.get('message'))
                    if 'retry_count' in entry:
                        matched_qr_entry['retry_count'] = entry['retry_count']
                    entry['_merged_amount'] = matched_qr_entry.get('amount', entry.get('amount', 0))
                    entry['_was_qr_merged'] = True
                else:
                    logs.append(entry)
                    if len(logs) > 500:
                        logs = logs[-500:]

                atomic_write_json(self.TRANSACTION_LOG_FILE, logs)
                print(
                    f"[Log] Transaction saved ({entry.get('type')}, status={entry.get('status')}, "
                    f"dispensed={entry.get('coins_dispensed')}/{entry.get('coins_target')})"
                )
        except Exception as e:
            print(f"[Log] Error saving transaction: {e}")

        return entry

    def save_run_status(self):
        try:
            with self._state_lock:
                snapshot = dict(self.RUN_STATUS)
            atomic_write_json(self.RUN_STATUS_FILE, snapshot)
        except Exception as e:
            print(f"[Status] Saving run_status.json error: {e}")

    # =========================================================================
    # 3. DISPLAY, BILLER INHIBIT & MOTOR RELAY / DRV8871 CONTROL
    # =========================================================================
    def _setup_tm1637(self):
        try:
            display = TM1637(clk_pin=self.TM_CLK, dio_pin=self.TM_DIO, brightness=7)
            print("TM1637 display initialized (async gpiozero mode).")
            return display
        except Exception as e:
            print(f"[TM1637] Initialization failed: {e}. Display disabled.")
            return None

    def show_number_on_display(self, no):
        if self.TM and self.display:
            try:
                self.display.show(str(no), sync=False)
            except Exception as e:
                print(f"[TM1637] Error displaying '{no}': {e}")

    def _update_biller_power_state(self):
        """
        Enable bill acceptor ONLY when:
        1. System is NOT currently dispensing coins and dispense queue is empty.
        2. Remaining coin_stock >= self.MIN_STOCK_FOR_BILLER.
        Applies a 1.0s pulse-blanking window on OFF -> ON transition to ignore boot self-test pulses.
        """
        if self._shutdown_event.is_set():
            if self.biller_power.is_active:
                self.biller_power.off()
            return

        with self._state_lock:
            stock = int(self.COIN_CONFIG.get('coin_stock', 0))
            busy = self.is_dispensing_active or (not self._dispense_queue.empty())
            should_enable = (not busy) and (stock >= self.MIN_STOCK_FOR_BILLER)

        if should_enable and not self.biller_power.is_active:
            self._ignore_biller_sensor_until = time.monotonic() + 1.0
            self._bill_pulse_start_mono = None
            self.biller_power.on()
            print(f"[Hardware] Biller Power ON (stock={stock} >= min={self.MIN_STOCK_FOR_BILLER}).")
        elif not should_enable and self.biller_power.is_active:
            self.biller_power.off()
            self._bill_pulse_start_mono = None
            reason = "dispensing active" if busy else f"low stock ({stock} < {self.MIN_STOCK_FOR_BILLER})"
            print(f"[Hardware] Biller Power OFF ({reason}).")

    def _apply_instant_motor_brake_nonblocking(self):
        if self.USE_DRV8871_HARD_BRAKE and self.RELAY_ACTIVE_HIGH:
            self.relay.on()
            self.relay_reload.on()
        else:
            self.relay.off()
            self.relay_reload.off()

    def _release_motor_coast(self):
        self.relay.off()
        self.relay_reload.off()

    def set_relay_state(self, state):
        with self._state_lock:
            if state:
                now_mono = time.monotonic()
                self.relay_reload.off()
                self.relay.on()
                self.relay_start_time = now_mono
                self.last_coin_activity_time = now_mono
                self.is_dispensing_active = True
                print("[Relay] Motor ON.")
            else:
                was_active = self.relay.is_active or self.is_dispensing_active
                self.is_dispensing_active = False
                self.relay_start_time = 0.0
                self.last_coin_activity_time = 0.0

        if state:
            self._update_biller_power_state()
        else:
            if was_active:
                if self.USE_DRV8871_HARD_BRAKE and self.RELAY_ACTIVE_HIGH:
                    self.relay.on()
                    self.relay_reload.on()
                    time.sleep(self.BRAKE_DURATION_SEC)
                self._release_motor_coast()
                print("[Relay] Motor OFF (Braked & Released).")
            else:
                self._release_motor_coast()
            self.show_number_on_display(0)
            self._update_biller_power_state()

    # =========================================================================
    # 4. OPTICAL COIN SENSOR CALLBACKS (TRAILING-EDGE + REAL-TIME DEDUCTION)
    # =========================================================================
    def _on_coin_pulse_leading(self):
        now = time.monotonic()
        if now < self._ignore_coin_sensor_until:
            return
        self._coin_pulse_start_mono = now

    def _on_coin_pulse_trailing(self):
        now = time.monotonic()
        if now < self._ignore_coin_sensor_until:
            self._coin_pulse_start_mono = None
            return

        start = self._coin_pulse_start_mono
        self._coin_pulse_start_mono = None

        if start is None:
            return

        pulse_width = now - start
        if pulse_width < self.COIN_MIN_PULSE_SEC:
            print(f"[Coin Filter] Rejected short noise spike ({pulse_width * 1000:.2f} ms)")
            return

        if pulse_width > self.COIN_MAX_PULSE_SEC:
            print(f"[Coin Filter] Ignored stuck-beam release ({pulse_width * 1000:.1f} ms)")
            return

        if (now - self._last_valid_coin_mono) < self.COIN_COOLDOWN_SEC:
            print(
                f"[Coin Filter] Rejected double-bounce ({(now - self._last_valid_coin_mono) * 1000:.2f} ms after prior coin)"
            )
            return

        self._last_valid_coin_mono = now
        self._handle_verified_coin(now)

    def _coin_sensor_callback(self):
        self._handle_verified_coin(time.monotonic())

    def _handle_verified_coin(self, now_mono):
        """
        Deducts 1 coin from stock in RAM immediately on every physical coin exit,
        and queues a non-blocking SAVE_PROGRESS flush to local config_coin.json.
        """
        finalize_snapshot = None
        over_dispense_snapshot = None
        should_queue_progress_flush = False
        display_val = None

        with self._state_lock:
            self._unflushed_stock_delta -= 1
            current_stock = max(0, int(self.COIN_CONFIG.get('coin_stock', 0)) - 1)
            self.COIN_CONFIG['coin_stock'] = current_stock
            self._last_known_stock_snapshot = current_stock
            self.RUN_STATUS['coin_stock'] = current_stock

            if self.is_dispensing_active:
                self.coins_dispensed_count += 1
                self.last_coin_activity_time = now_mono
                self._unflushed_credit_delta += 1
                self.COIN_CONFIG['current_credit'] = float(self.COIN_CONFIG.get('current_credit', 0.0)) + 1.0
                self.COIN_CONFIG['coins_dispensed_count'] = self.coins_dispensed_count

                self.RUN_STATUS['status'] = 'dispensed'
                self.RUN_STATUS['coins_dispensed_count'] = self.coins_dispensed_count
                self.RUN_STATUS['coins_to_dispense_target'] = self.coins_to_dispense_target
                self.RUN_STATUS['message'] = self.message

                remaining = max(0, self.coins_to_dispense_target - self.coins_dispensed_count)
                display_val = remaining

                if self.coins_dispensed_count >= self.coins_to_dispense_target:
                    self.is_dispensing_active = False
                    self.relay_start_time = 0.0
                    self.last_coin_activity_time = 0.0
                    self._apply_instant_motor_brake_nonblocking()

                    finalize_snapshot = {
                        "tx_uid": self.current_tx_uid,
                        "source_type": self.current_source_type,
                        "comment": self.message,
                        "ordered_by": self.current_ordered_by,
                        "coin_stock": current_stock,
                        "amount": self.current_transaction_bill_value,
                        "coins_target": self.coins_to_dispense_target,
                        "coins_dispensed": self.coins_dispensed_count,
                        "retry_count": self.retry_attempt,
                        "timestamp": now_bangkok_str(),
                    }

                    self.current_transaction_bill_value = 0
                    self.coins_dispensed_count = 0
                    self.coins_to_dispense_target = 0
                    self.retry_attempt = 0
                    self.current_ordered_by = ""

                    self.RUN_STATUS['status'] = 'success'
                    self.RUN_STATUS['comment'] = finalize_snapshot['source_type']
                    self.RUN_STATUS['message'] = "การจ่ายเหรียญ สำเร็จ"
                    self.RUN_STATUS['bill_pulse_count'] = 0
                    self.RUN_STATUS['coins_dispensed_count'] = 0
                    self.RUN_STATUS['coins_to_dispense_target'] = 0
                else:
                    if not self._progress_flush_queued:
                        self._progress_flush_queued = True
                        should_queue_progress_flush = True
            else:
                over_dispense_snapshot = {
                    "coin_stock": current_stock,
                    "timestamp": now_bangkok_str(),
                }
                self.RUN_STATUS['comment'] = 'over_dispense'
                self.RUN_STATUS['message'] = "เหรียญจ่ายเกิน (ไหลตกเอง/มอเตอร์เบรกไม่ทัน)"

        if display_val is not None:
            self.show_number_on_display(display_val)

        if finalize_snapshot is not None:
            print(
                f"[Coin] Target reached ({finalize_snapshot['coins_dispensed']}/{finalize_snapshot['coins_target']}). "
                f"Motor brake engaged. Stock left: {finalize_snapshot['coin_stock']}"
            )
            self._worker_queue.put(("FINALIZE_SUCCESS", finalize_snapshot))
        elif over_dispense_snapshot is not None:
            print(f"[Coin] Warning: Extra coin detected (Over-dispense)! Stock left: {over_dispense_snapshot['coin_stock']}")
            self._worker_queue.put(("OVER_DISPENSE", over_dispense_snapshot))
        else:
            print(
                f"[Coin] Counted: {self.RUN_STATUS['coins_dispensed_count']} / "
                f"{self.RUN_STATUS['coins_to_dispense_target']} (Stock: {self.RUN_STATUS['coin_stock']})"
            )
            if should_queue_progress_flush:
                self._worker_queue.put(("SAVE_PROGRESS", None))

    # =========================================================================
    # 5. BACKGROUND I/O & SERVER-MATCHED MQTT WORKER
    # =========================================================================
    def _mark_tx_published_once(self, tx_uid):
        if not tx_uid:
            return True
        with self._state_lock:
            if tx_uid in self._published_tx_uids:
                return False
            self._published_tx_uids.add(tx_uid)
            if len(self._published_tx_uids) > 200:
                self._published_tx_uids.clear()
                self._published_tx_uids.add(tx_uid)
            return True

    def _io_worker_loop(self):
        while not self._shutdown_event.is_set():
            try:
                event_type, snap = self._worker_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            try:
                if event_type == "SAVE_PROGRESS":
                    with self._state_lock:
                        self._progress_flush_queued = False
                    self.save_coin_config()
                    self.save_run_status()

                elif event_type == "FINALIZE_SUCCESS":
                    if self.USE_DRV8871_HARD_BRAKE and self.RELAY_ACTIVE_HIGH:
                        time.sleep(self.BRAKE_DURATION_SEC)
                    with self._state_lock:
                        self._progress_flush_queued = False
                        if not self.is_dispensing_active:
                            self._release_motor_coast()
                    self.show_number_on_display(0)

                    self.save_coin_config()
                    self.save_run_status()

                    source_type = snap['source_type']
                    txn_type = "qr_payment" if source_type == "qr_payment" else "dispense"
                    log_data = {
                        "type": txn_type,
                        "source": source_type,
                        "status": "success",
                        "message": "การจ่ายเหรียญ สำเร็จ",
                        "comment": snap.get('ordered_by') or snap['comment'],
                        "coin_stock": self.COIN_CONFIG.get('coin_stock', snap['coin_stock']),
                        "amount": snap['amount'],
                        "coins": snap['coins_dispensed'],
                        "coins_target": snap['coins_target'],
                        "coins_dispensed": snap['coins_dispensed'],
                        "retry_count": snap['retry_count'],
                        "timestamp": snap['timestamp'],
                    }
                    if source_type == "qr_payment" and snap['comment']:
                        log_data['refId'] = snap['comment']

                    saved_entry = self.save_transaction_log(log_data)
                    is_qr = (source_type == "qr_payment") or bool(saved_entry.get('_was_qr_merged'))

                    if self._mark_tx_published_once(snap.get('tx_uid')):
                        # Match server.py accounting rules:
                        # 1. NEVER send "coin_stock" or "config" here, because server.py does BOTH:
                        #    `if "coin_stock" in data: coin_inventory = coin_stock` AND
                        #    `coin_inventory -= coins_dispensed_actual`!
                        # 2. For QR payment, unmodified app.py already sent `payment/success` with
                        #    `amount` (transfer revenue) and `coins_dispensed: 0` (0 coins deducted).
                        #    Sending `bill_value_received: 0` here lets server.py deduct the actual
                        #    dispensed coins ONCE while adding 0 to `total_cash_value`!
                        # 3. For Admin MQTT dispense, `comment` MUST be `"Admin"` so server.py sets
                        #    `is_admin_dispense = True` and logs to `machine_dispense_history`.
                        mqtt_cash_received = 0 if is_qr else int(snap['amount'])
                        mqtt_comment = "Admin" if source_type == "admin" else snap['comment']

                        self._publish_mqtt_message(
                            MQTT_TOPIC_EXCHANGE_SUCCESS,
                            {
                                "version": APP_VERSION,
                                "device_id": DEVICE_ID,
                                "action": "bill_exchange_success",
                                "comment": mqtt_comment,
                                "status": "success",
                                "message": f"จ่ายเหรียญ จำนวน  {snap['coins_dispensed']} สำเร็จ",
                                "type": "biller",
                                "temp": get_temp(),
                                "ip_address": get_ip(),
                                "amount": mqtt_cash_received,
                                "bill_value_received": mqtt_cash_received,
                                "coins_dispensed_target": snap['coins_target'],
                                "coins_dispensed_actual": snap['coins_dispensed'],
                                "timestamp": snap['timestamp'],
                            },
                        )

                    self._update_biller_power_state()

                elif event_type == "OVER_DISPENSE":
                    self.save_coin_config()
                    self.save_run_status()
                    log_data = {
                        "type": "dispense",
                        "source": "over_dispense",
                        "status": "error",
                        "error_msg": "over_dispense",
                        "message": "เหรียญจ่ายเกิน (ไหลตกเอง/มอเตอร์เบรกไม่ทัน)",
                        "amount": 0,
                        "coins": 1,
                        "coins_target": 0,
                        "coins_dispensed": 1,
                        "coin_stock": self.COIN_CONFIG.get('coin_stock', snap['coin_stock']),
                        "timestamp": snap['timestamp'],
                    }
                    self.save_transaction_log(log_data)
                    # Omit "coin_stock" and send coins_dispensed_actual=1 so server.py deducts 1 coin cleanly!
                    self._publish_mqtt_message(
                        MQTT_TOPIC_EXCHANGE_ERROR,
                        {
                            "version": APP_VERSION,
                            "device_id": DEVICE_ID,
                            "action": "over_dispense",
                            "status": "error",
                            "bill_value_received": 0,
                            "coins_dispensed_target": 0,
                            "coins_dispensed_actual": 1,
                            "over_dispense": 1,
                            "message": "ตรวจพบเหรียญจ่ายเกิน (มอเตอร์เบรกไม่ทัน หรือไหลตกลงมาเอง)",
                            "type": "coin_sensor_error",
                            "temp": get_temp(),
                            "ip_address": get_ip(),
                            "timestamp": snap['timestamp'],
                        },
                    )
                    self._update_biller_power_state()

                elif event_type == "BILLER_GLITCH":
                    log_data = {
                        "type": "biller_error",
                        "source": "biller",
                        "status": "error",
                        "error_msg": "invalid_bill_pulses",
                        "message": f"พัลส์ธนบัตรไม่ตรงค่าที่ตั้งไว้ ({snap['pulses']} พัลส์)",
                        "bill_pulses": snap['pulses'],
                        "amount": 0,
                        "coins": 0,
                        "coins_target": 0,
                        "coins_dispensed": 0,
                        "coin_stock": self.COIN_CONFIG.get('coin_stock', 0),
                        "timestamp": snap['timestamp'],
                    }
                    self.save_transaction_log(log_data)
                    self._publish_mqtt_message(
                        MQTT_TOPIC_EXCHANGE_ERROR,
                        {
                            "version": APP_VERSION,
                            "device_id": DEVICE_ID,
                            "action": "invalid_bill_pulses",
                            "status": "error",
                            "bill_pulse_count": snap['pulses'],
                            "bill_value_received": 0,
                            "coins_dispensed_target": 0,
                            "coins_dispensed_actual": 0,
                            "message": f"ตรวจพบจำนวนพัลส์ธนบัตรผิดปกติ: {snap['pulses']} พัลส์",
                            "type": "biller_sensor_error",
                            "temp": get_temp(),
                            "ip_address": get_ip(),
                            "timestamp": snap['timestamp'],
                        },
                    )
            except Exception as e:
                print(f"[IOWorker] Error handling {event_type}: {e}")
            finally:
                self._worker_queue.task_done()

    # =========================================================================
    # 6. BILL VALIDATOR PULSE FILTERING & SAFE DISPENSE QUEUE
    # =========================================================================
    def _on_biller_pulse_leading(self):
        now = time.monotonic()
        if now < self._ignore_biller_sensor_until:
            return
        self._bill_pulse_start_mono = now

    def _on_biller_pulse_trailing(self):
        now = time.monotonic()
        if now < self._ignore_biller_sensor_until:
            self._bill_pulse_start_mono = None
            return

        start = self._bill_pulse_start_mono
        self._bill_pulse_start_mono = None
        if start is None:
            return

        pulse_width = now - start
        if pulse_width < self.BILL_MIN_PULSE_SEC:
            print(f"[Biller Filter] Rejected short noise pulse ({pulse_width * 1000:.2f} ms)")
            return

        if (now - self._last_valid_bill_pulse_mono) < self.BILL_COOLDOWN_SEC:
            return

        self._last_valid_bill_pulse_mono = now
        self._record_biller_pulse(now)

    def _biler_sensor_callback(self):
        self._record_biller_pulse(time.monotonic())

    def _record_biller_pulse(self, now_mono):
        with self._state_lock:
            self.bill_pulse_count += 1
            self.last_bill_pulse_time = now_mono
            count = self.bill_pulse_count
            self.COIN_CONFIG['bill_pulse_count'] = count
            self.RUN_STATUS['bill_pulse_count'] = count

        if not self.is_dispensing_active:
            self.show_number_on_display(count)
        print(f"[Biller] Pulse Detected! Current count: {count}")

    def _process_biller_pulses(self):
        while not self._shutdown_event.is_set():
            pulses_to_process = 0
            now_mono = time.monotonic()

            with self._state_lock:
                if (
                    self.bill_pulse_count > 0
                    and self.last_bill_pulse_time > 0
                    and (now_mono - self.last_bill_pulse_time) > self.BILL_PULSE_TIMEOUT
                ):
                    pulses_to_process = self.bill_pulse_count
                    self.bill_pulse_count = 0
                    self.last_bill_pulse_time = 0.0
                    self.COIN_CONFIG['bill_pulse_count'] = 0

            if pulses_to_process > 0:
                print(f"[Biller Processor] Pulse train finished. Total pulses: {pulses_to_process}")
                self.sync_coin_config_if_modified()

                detected_bill_value = self.BILL_PULSE_MAPPING.get(pulses_to_process)
                if detected_bill_value:
                    num_coins = detected_bill_value // self.COIN_PER_BAHT_RATIO
                    self.enqueue_dispense(
                        num_coins=num_coins,
                        message="Biller",
                        amount=detected_bill_value,
                        source_type="biller",
                    )
                else:
                    print(f"[Biller Processor] Unmapped pulse count: {pulses_to_process}. Logging error.")
                    self.show_number_on_display("Err")
                    self._worker_queue.put(
                        ("BILLER_GLITCH", {"pulses": pulses_to_process, "timestamp": now_bangkok_str()})
                    )
                    time.sleep(0.8)
                    if not self.is_dispensing_active:
                        self.show_number_on_display(0)

            time.sleep(0.02)

    def enqueue_dispense(self, num_coins, message="Biller", amount=0, source_type="biller", ordered_by=""):
        if num_coins <= 0:
            return False
        job = {
            "num_coins": int(num_coins),
            "message": message,
            "amount": amount,
            "source_type": source_type,
            "ordered_by": ordered_by,
        }
        self._dispense_queue.put(job)
        self._update_biller_power_state()
        print(
            f"[Queue] Enqueued dispense job: {num_coins} coins, amount={amount}, source={source_type}, ref={message}"
        )
        return True

    def _dispense_queue_loop(self):
        while not self._shutdown_event.is_set():
            try:
                job = self._dispense_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            try:
                while self.is_dispensing_active and not self._shutdown_event.is_set():
                    time.sleep(0.05)

                if not self._shutdown_event.is_set():
                    self.start_dispensing(
                        num_coins=job['num_coins'],
                        message=job['message'],
                        amount=job['amount'],
                        source_type=job['source_type'],
                        ordered_by=job.get('ordered_by', ''),
                    )
            except Exception as e:
                print(f"[Queue] Error starting queued dispense: {e}")
            finally:
                self._dispense_queue.task_done()

    # =========================================================================
    # 7. START DISPENSING & PER-COIN WATCHDOG / ANTI-JAM RETRY
    # =========================================================================
    def start_dispensing(
        self,
        num_coins,
        message=None,
        amount=None,
        source_type=None,
        ordered_by="",
        _is_retry=False,
    ):
        num_coins = int(num_coins)
        if num_coins <= 0:
            print("[Dispenser] Number of coins to dispense must be > 0.")
            return False

        resolved_source = source_type
        if resolved_source is None:
            if str(message or "").strip() == "Workplace":
                resolved_source = "workplace"
            elif str(message or "").strip() == "Biller":
                resolved_source = "biller"
            elif str(message or "").strip() == "Admin":
                resolved_source = "admin"
            else:
                resolved_source = "qr_payment"

        resolved_msg = str(message) if message is not None and str(message) != "" else (
            "Payment" if resolved_source == "qr_payment" else "Biller"
        )

        with self._state_lock:
            if self.is_dispensing_active and not _is_retry:
                print("[Dispenser] Already dispensing; queueing request instead of dropping.")
                inferred_amount = (
                    amount
                    if amount is not None
                    else (num_coins * self.COIN_PER_BAHT_RATIO if resolved_source == "qr_payment" else 0)
                )
                self.enqueue_dispense(
                    num_coins=num_coins,
                    message=resolved_msg,
                    amount=inferred_amount,
                    source_type=resolved_source,
                    ordered_by=ordered_by,
                )
                return True

            if not _is_retry:
                self.sync_coin_config_if_modified()
                self.message = resolved_msg
                self.current_source_type = resolved_source
                self.current_ordered_by = str(ordered_by or "")
                self.current_tx_uid = uuid.uuid4().hex[:12]

                if amount is not None:
                    self.current_transaction_bill_value = amount
                elif self.current_source_type == "qr_payment":
                    self.current_transaction_bill_value = num_coins * self.COIN_PER_BAHT_RATIO
                elif self.current_source_type == "workplace":
                    self.current_transaction_bill_value = 0

                self.coins_dispensed_count = 0
                self.coins_to_dispense_target = num_coins
                self.retry_attempt = 0

            self.is_dispensing_active = True
            now_mono = time.monotonic()
            self.relay_start_time = now_mono
            self.last_coin_activity_time = now_mono

            remaining = max(0, self.coins_to_dispense_target - self.coins_dispensed_count)
            self.RUN_STATUS['comment'] = "start_dispensing"
            self.RUN_STATUS['message'] = self.message
            self.RUN_STATUS['status'] = 'start'
            self.RUN_STATUS['bill_pulse_count'] = self.bill_pulse_count
            self.RUN_STATUS['coins_dispensed_count'] = self.coins_dispensed_count
            self.RUN_STATUS['coins_to_dispense_target'] = self.coins_to_dispense_target

            if self.biller_power.is_active:
                self.biller_power.off()
            self.relay_reload.off()
            self.relay.on()

        self.show_number_on_display(remaining)
        self.save_run_status()
        print(
            f"[Dispenser] Dispensing target={self.coins_to_dispense_target} "
            f"(remaining={remaining}, source={self.current_source_type}, ref={self.message})"
        )
        return True

    def _monitor_relay_timeout(self):
        print("[Relay Watchdog] Thread started.")
        last_idle_sync = 0.0

        while not self._shutdown_event.is_set():
            now_mono = time.monotonic()
            timed_out = False

            with self._state_lock:
                if self.is_dispensing_active and self.last_coin_activity_time > 0:
                    idle_elapsed = now_mono - self.last_coin_activity_time
                    total_elapsed = now_mono - self.relay_start_time if self.relay_start_time > 0 else 0.0
                    safety_max_total = max(30.0, self.coins_to_dispense_target * 2.5)
                    if idle_elapsed > self.RELAY_MAX_ACTIVE_TIME or total_elapsed > safety_max_total:
                        timed_out = True

            if timed_out:
                self._handle_dispense_timeout()
            else:
                if not self.is_dispensing_active and (now_mono - last_idle_sync) >= 1.0:
                    last_idle_sync = now_mono
                    self.sync_coin_config_if_modified()

            time.sleep(0.05)

    def _handle_dispense_timeout(self):
        with self._state_lock:
            if not self.is_dispensing_active:
                return
            self._release_motor_coast()
            if self.coins_dispensed_count >= self.coins_to_dispense_target:
                self.is_dispensing_active = False
                return

            dispensed = self.coins_dispensed_count
            target = self.coins_to_dispense_target
            can_retry = self.retry_attempt < self.MAX_RETRY_ATTEMPTS
            if can_retry:
                self.retry_attempt += 1
                attempt_num = self.retry_attempt
                self._ignore_coin_sensor_until = time.monotonic() + 0.65
            else:
                self.is_dispensing_active = False
                self.relay_start_time = 0.0
                self.last_coin_activity_time = 0.0
                shortage = max(0, target - dispensed)
                self._unflushed_error_delta += shortage
                self.COIN_CONFIG['error'] = int(self.COIN_CONFIG.get('error', 0)) + shortage
                self.COIN_CONFIG['coins_dispensed_count'] = dispensed

                fail_snapshot = {
                    "tx_uid": self.current_tx_uid,
                    "source_type": self.current_source_type,
                    "comment": self.message,
                    "ordered_by": self.current_ordered_by,
                    "amount": self.current_transaction_bill_value,
                    "coins_target": target,
                    "coins_dispensed": dispensed,
                    "coins_shortage": shortage,
                    "retry_count": self.retry_attempt,
                    "timestamp": now_bangkok_str(),
                }

                self.current_transaction_bill_value = 0
                self.coins_dispensed_count = 0
                self.coins_to_dispense_target = 0
                self.retry_attempt = 0
                self.current_ordered_by = ""

                self.RUN_STATUS['status'] = 'error'
                self.RUN_STATUS['comment'] = 'timeout_incomplete_dispense'
                self.RUN_STATUS['message'] = f"จ่ายเหรียญไม่ครบ ({dispensed}/{target})"
                self.RUN_STATUS['coins_dispensed_count'] = dispensed
                self.RUN_STATUS['coins_to_dispense_target'] = target

        if can_retry:
            print(
                f"[Relay Watchdog] Idle timeout at {dispensed}/{target} coins. "
                f"Flushing partial coin deduction & running anti-jam retry {attempt_num}/{self.MAX_RETRY_ATTEMPTS}..."
            )
            self.save_coin_config()
            self.save_run_status()

            time.sleep(0.15)
            self.relay_reload.on()
            time.sleep(0.22)
            self.relay_reload.off()
            time.sleep(0.18)

            with self._state_lock:
                self._coin_pulse_start_mono = None
                self._ignore_coin_sensor_until = time.monotonic() + 0.03
                if self.coins_dispensed_count < self.coins_to_dispense_target:
                    now_resume = time.monotonic()
                    self.is_dispensing_active = True
                    self.relay_start_time = now_resume
                    self.last_coin_activity_time = now_resume
                    self.relay_reload.off()
                    self.relay.on()
            return

        print(
            f"[Relay Watchdog] Dispense failed ({fail_snapshot['coins_dispensed']}/{fail_snapshot['coins_target']}). "
            f"Deducted {fail_snapshot['coins_dispensed']} dispensed coins; new stock={self.COIN_CONFIG.get('coin_stock', 0)}."
        )
        self.show_number_on_display("Err")
        self.save_coin_config()
        self.save_run_status()

        source_type = fail_snapshot['source_type']
        txn_type = "qr_payment" if source_type == "qr_payment" else "dispense"
        log_data = {
            "type": txn_type,
            "source": source_type,
            "status": "error",
            "error_msg": "timeout_incomplete_dispense",
            "message": (
                f"จ่ายเหรียญไม่สำเร็จ จ่ายออกจริง {fail_snapshot['coins_dispensed']}/{fail_snapshot['coins_target']} เหรียญ"
            ),
            "comment": fail_snapshot.get('ordered_by') or fail_snapshot['comment'],
            "coin_stock": self.COIN_CONFIG.get('coin_stock', 0),
            "amount": fail_snapshot['amount'],
            "coins": fail_snapshot['coins_dispensed'],
            "coins_target": fail_snapshot['coins_target'],
            "coins_dispensed": fail_snapshot['coins_dispensed'],
            "coins_shortage": fail_snapshot['coins_shortage'],
            "retry_count": fail_snapshot['retry_count'],
            "timestamp": fail_snapshot['timestamp'],
        }
        if source_type == "qr_payment" and fail_snapshot['comment']:
            log_data['refId'] = fail_snapshot['comment']

        saved_entry = self.save_transaction_log(log_data)
        is_qr = (source_type == "qr_payment") or bool(saved_entry.get('_was_qr_merged'))

        if self._mark_tx_published_once(fail_snapshot.get('tx_uid')):
            # CRITICAL FOR server.py:
            # Omit "coin_stock" here! Because server.py sets `coin_inventory = coin_stock` AND THEN
            # subtracts `coins_dispensed_actual` (which previously caused double deduction on error too!).
            # Without "coin_stock", server.py subtracts `coins_dispensed_actual` ONCE (e.g. 80 - 2 = 78)!
            mqtt_cash_received = 0 if is_qr else int(fail_snapshot['amount'])
            mqtt_comment = "Admin" if source_type == "admin" else fail_snapshot['comment']

            self._publish_mqtt_message(
                MQTT_TOPIC_EXCHANGE_ERROR,
                {
                    "version": APP_VERSION,
                    "device_id": DEVICE_ID,
                    "action": "bill_exchange_error",
                    "type": "dispense",
                    "comment": mqtt_comment,
                    "temp": get_temp(),
                    "ip_address": get_ip(),
                    "status": "error",
                    "message": (
                        f"เกิดข้อผิดพลาด: จ่ายเหรียญไม่ครบ "
                        f"({fail_snapshot['coins_dispensed']}/{fail_snapshot['coins_target']}) หลังจากการลองใหม่"
                    ),
                    "bill_value_received": mqtt_cash_received,
                    "coins_dispensed_target": fail_snapshot['coins_target'],
                    "coins_dispensed_actual": fail_snapshot['coins_dispensed'],
                    "timestamp": fail_snapshot['timestamp'],
                },
            )
        self._update_biller_power_state()

    # =========================================================================
    # 8. MQTT COMMANDS & STATUS REPORTING
    # =========================================================================
    def _setup_mqtt(self):
        try:
            try:
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=MQTT_CLIENT_ID)
            except AttributeError:
                client = mqtt.Client(client_id=MQTT_CLIENT_ID)
            client.on_connect = self._on_connect
            client.on_message = self._on_message
            will_payload = {
                "version": APP_VERSION,
                "status": "offline",
                "datetime": now_bangkok_str(),
                "ip_address": get_ip(),
                "temp": get_temp(),
            }
            client.will_set(
                MQTT_TOPIC_STATUS,
                payload=json.dumps(will_payload),
                qos=1,
                retain=True,
            )
            client.connect_async(self.MQTT_BROKER_HOST, self.MQTT_BROKER_PORT, 60)
            client.loop_start()
            print("[CoinDispenser] [MQTT] Connecting asynchronously...")
            return client
        except Exception as e:
            print(f"[CoinDispenser] [MQTT] Error setting up client: {e}")
            return None

    def _on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            client.subscribe(MQTT_TOPIC_COMMAND, qos=1)
            print(f"[CoinDispenser] [MQTT] Subscribed to {MQTT_TOPIC_COMMAND}")
            # Send "config" with "coin_stock" ONLY on connect (no "coins_dispensed_actual")
            payload = {
                "version": APP_VERSION,
                "status": "online",
                "datetime": now_bangkok_str(),
                "ip_address": get_ip(),
                "temp": get_temp(),
                "config": self.COIN_CONFIG,
            }
            try:
                client.publish(
                    MQTT_TOPIC_STATUS,
                    json.dumps(payload, ensure_ascii=False),
                    qos=1,
                    retain=True,
                )
            except Exception as e:
                print(f"[CoinDispenser] [MQTT] Error publishing online status: {e}")
        else:
            print(f"[CoinDispenser] [MQTT] Failed to connect, return code {rc}")

    def _on_message(self, client, userdata, msg):
        topic = msg.topic
        try:
            payload = json.loads(msg.payload.decode('utf-8'))
            if getattr(msg, 'retain', False) and payload.get("command") in ("dispense", "reboot"):
                print(f"[CoinDispenser] [MQTT] Ignored stale retained command: {payload}")
                return
            print(f"[CoinDispenser] [MQTT] Message on {topic}: {payload}")
            if topic == MQTT_TOPIC_COMMAND:
                self._handle_command(payload)
        except json.JSONDecodeError:
            print(f"[CoinDispenser] [MQTT] Non-JSON message on {topic}")
        except Exception as e:
            print(f"[CoinDispenser] [MQTT] Error processing message: {e}")

    def _publish_mqtt_message(self, topic, payload):
        if self.mqtt_client and self.mqtt_client.is_connected():
            try:
                self.mqtt_client.publish(topic, json.dumps(payload, ensure_ascii=False), qos=0)
                print(f"[CoinDispenser] [MQTT] Published once to '{topic}'")
            except Exception as e:
                print(f"[CoinDispenser] [MQTT] Publish error: {e}")
        else:
            print(f"[CoinDispenser] [MQTT] Offline; skipped publish to '{topic}'")

    def _handle_command(self, command_payload):
        command = command_payload.get("command")
        if command in ("status", "get_status"):
            return self._send_status()
        elif command == "display":
            return self.show_number_on_display(command_payload.get("value"))
        elif command == "coin_stock":
            # Note: app.py local UI ("ตั้งค่าเหรียญหน้าตู้") sends BOTH action="add"/"set" AND
            # "value" already equal to the final computed app.coin_stock. Use "value" directly
            # whenever "message" == "ตั้งค่าเหรียญหน้าตู้" or "value" is explicitly provided on set,
            # so we never double-add `val` on top of `value`, while still publishing MQTT_TOPIC_RESPONSE
            # with `coin_stock` so server.py syncs the new inventory immediately.
            action = command_payload.get("action", "set")
            if command_payload.get("message") == "ตั้งค่าเหรียญหน้าตู้" and "value" in command_payload:
                self.set_coin_stock(int(command_payload.get("value", 0)))
            elif action == "add" and "val" in command_payload and "value" not in command_payload:
                self.adjust_coin_stock(int(command_payload.get("val", 0)))
            elif action == "sub" and "val" in command_payload and "value" not in command_payload:
                self.adjust_coin_stock(-abs(int(command_payload.get("val", 0))))
            elif action == "clear":
                self.set_coin_stock(0)
            else:
                self.set_coin_stock(int(command_payload.get("value", 0)))

            return self._publish_mqtt_message(
                MQTT_TOPIC_RESPONSE,
                {
                    "status": "success",
                    "type": "coin_stock",
                    "value": self.COIN_CONFIG.get("coin_stock", 0),
                    "coin_stock": self.COIN_CONFIG.get("coin_stock", 0),
                    "data": self.COIN_CONFIG,
                    "message": "อัพเดทเหรียญ",
                },
            )
        elif command == "reset":
            self._reset_counters()
            self._publish_mqtt_message(
                MQTT_TOPIC_RESPONSE,
                {"status": "success", "data": self.COIN_CONFIG, "message": "รีเซ็ตข้อมูล"},
            )
        elif command == "reboot":
            self._publish_mqtt_message(
                MQTT_TOPIC_RESPONSE,
                {"status": "success", "message": "รีสตาร์ทเครื่อง"},
            )
            time.sleep(1)
            os.system('sudo reboot')
        elif command == "dispense":
            value = command_payload.get("value")
            transaction_id = command_payload.get("by") or "Admin"
            try:
                val_int = int(value)
            except (TypeError, ValueError):
                val_int = 0
            if val_int > 0:
                self.dispense_coins_mqtt(val_int, transaction_id)
            else:
                self._publish_mqtt_message(
                    MQTT_TOPIC_RESPONSE,
                    {"status": "error", "message": "ค่า value ไม่ถูกต้อง"},
                )
        else:
            self._publish_mqtt_message(
                MQTT_TOPIC_RESPONSE,
                {"status": "error", "command": command, "message": "คำสั่งไม่ถูกต้อง"},
            )

    def _send_status(self):
        self.load_coin_config()
        # Contains "coin_stock" (for status sync) and NO "coins_dispensed_actual" / "coins_dispensed"
        payload = {
            "status": "online",
            "device_id": DEVICE_ID,
            "ip_address": get_ip(),
            "message": "เรียกดูสถานะ",
            "temp": get_temp(),
            "is_dispensing_active": self.is_dispensing_active,
            "coins_dispensed_count": self.coins_dispensed_count,
            "coins_to_dispense_target": self.coins_to_dispense_target,
            "current_credit": self.COIN_CONFIG.get('current_credit', 0),
            "coin_stock": self.COIN_CONFIG.get('coin_stock', 0),
            "error": self.COIN_CONFIG.get('error', 0),
            "biller_enabled": bool(self.biller_power.is_active),
            "timestamp": now_bangkok_str(),
        }
        self._publish_mqtt_message(MQTT_TOPIC_RESPONSE, payload)
        return payload

    def dispense_coins_mqtt(self, value, transaction_id):
        with self._state_lock:
            if self.is_dispensing_active:
                message = "ไม่สามารถทำรายการได้: เครื่องกำลังจ่ายเหรียญอยู่"
                print(f"[MQTT Dispense] {message}")
                self._publish_mqtt_message(
                    MQTT_TOPIC_RESPONSE,
                    {
                        "status": "error",
                        "command": "dispense",
                        "message": message,
                        "transaction_id": transaction_id,
                    },
                )
                return

        self.load_coin_config()
        num_coins_to_dispense = int(value) // self.COIN_PER_BAHT_RATIO
        if num_coins_to_dispense <= 0:
            self._publish_mqtt_message(
                MQTT_TOPIC_RESPONSE,
                {
                    "status": "error",
                    "command": "dispense",
                    "message": f"ยอดเงิน {value} น้อยกว่าอัตราส่วนเหรียญ ({self.COIN_PER_BAHT_RATIO} บาท/เหรียญ)",
                    "transaction_id": transaction_id,
                },
            )
            return

        current_stock = int(self.COIN_CONFIG.get('coin_stock', 0))
        if current_stock < num_coins_to_dispense:
            message = f"เหรียญในตู้ไม่พอ (ต้องการ {num_coins_to_dispense} เหรียญ, คงเหลือ {current_stock} เหรียญ)"
            print(f"[MQTT Dispense] {message}")
            self._publish_mqtt_message(
                MQTT_TOPIC_RESPONSE,
                {
                    "status": "error",
                    "command": "dispense",
                    "message": message,
                    "transaction_id": transaction_id,
                    "coin_stock": current_stock,
                },
            )
            return

        # Keep message="Admin" so server.py detects `is_admin_dispense = (data.get("comment") == "Admin")`!
        ordered_by = str(transaction_id) if transaction_id else "Admin"
        if self.start_dispensing(
            num_coins=num_coins_to_dispense,
            message="Admin",
            amount=int(value),
            source_type="admin",
            ordered_by=ordered_by,
        ):
            print(f"[MQTT Dispense] Started dispensing {num_coins_to_dispense} coins (ordered_by={ordered_by})")
        else:
            message = "ไม่สามารถเริ่มการจ่ายเหรียญได้"
            self._publish_mqtt_message(
                MQTT_TOPIC_RESPONSE,
                {
                    "status": "error",
                    "command": "dispense",
                    "message": message,
                    "transaction_id": transaction_id,
                    "coin_stock": current_stock,
                },
            )

    def check_status(self):
        self.save_run_status()
        return self.RUN_STATUS

    def shutdown(self):
        """Cleanly stop hardware, threads, display, MQTT, and release instance lock."""
        self._shutdown_event.set()
        try:
            self.set_relay_state(False)
        except Exception:
            pass
        try:
            if hasattr(self, 'biller_power'):
                self.biller_power.off()
        except Exception:
            pass
        try:
            if self.mqtt_client:
                self.mqtt_client.loop_stop()
                self.mqtt_client.disconnect()
        except Exception:
            pass
        try:
            if self.display:
                self.display.cleanup()
        except Exception:
            pass
        self._release_single_instance_lock()

    def run(self):
        try:
            from signal import pause
            print("Running coin_dispenser.py directly for testing...")
            print("Press Ctrl+C to exit.")
            pause()
        except KeyboardInterrupt:
            print("\nExiting program.")
        except Exception as e:
            print(f"A critical error occurred: {e}")
            self.shutdown()
            time.sleep(3)
            os.system("sudo reboot")
        finally:
            self.shutdown()
            print("Program terminated.")


if __name__ == '__main__':
    manager = CoinDispenserManager()
    manager.run()
