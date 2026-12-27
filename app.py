# -*- coding: utf-8 -*-
# app.py
# Hybrid Version (Dynamic QR Price Stock Guard + History Overview + Coin Reset)

APP_VERSION = "5.7.3"
import os
import sys
import platform
import subprocess
import socket
import json
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime
import pytz
import requests

try:
    import fcntl
except ImportError:
    fcntl = None

from kivy.config import Config

# Graphics Config
Config.set('graphics', 'width', '1024')
Config.set('graphics', 'height', '600')
Config.set('graphics', 'fullscreen', 'auto')
Config.set('graphics', 'show_cursor', '0')
Config.set('graphics', 'resizable', '1')
Config.set('input', 'mouse', 'mouse,multitouch_on_demand')
Config.write()

# Kivy Imports
os.environ['KIVY_NO_CONSOLELOG'] = '1'
import kivy
from kivy.app import App
from kivy.lang import Builder
from kivy.uix.screenmanager import ScreenManager, Screen, FadeTransition, NoTransition
from kivy.core.window import Window
from kivy.clock import Clock
from kivy.properties import StringProperty, NumericProperty, ObjectProperty, BooleanProperty, ListProperty
from kivy.core.text import LabelBase
from kivy.uix.behaviors import ButtonBehavior
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.gridlayout import GridLayout
from kivy.uix.anchorlayout import AnchorLayout
from kivy.uix.recycleview import RecycleView
from kivy.uix.recycleview.views import RecycleDataViewBehavior
from kivy.uix.recycleboxlayout import RecycleBoxLayout
from kivy.uix.label import Label
from kivy.uix.button import Button
from kivy.uix.popup import Popup
from kivy.uix.widget import Widget
from kivy.metrics import dp
from kivy.graphics.transformation import Matrix
from kivy.graphics import Color, RoundedRectangle, Rectangle, Line, BoxShadow, Ellipse
from kivy.animation import Animation
from kivy.factory import Factory
from kivy.uix.textinput import TextInput
from kivy.uix.scrollview import ScrollView

# Hardware & Network Imports
from gpiozero.pins.lgpio import LGPIOFactory
import paho.mqtt.client as mqtt

# =============================================================================
# 1. SYSTEM & CONFIGURATION
# =============================================================================

APP_BASE_PATH = os.environ.get('COIN_APP_BASE_PATH', '/home/pi5/application')
SUDO_PASSWORD = os.environ.get('COIN_SUDO_PASSWORD', '123456')
bangkok_tz = pytz.timezone('Asia/Bangkok')

if platform.system() == 'Linux':
    Window.fullscreen = 'auto'
    Window.show_cursor = False
else:
    Window.size = (1024, 600)

# Font Configuration
THAI_FONT_FILE = os.path.join(APP_BASE_PATH, 'fonts', 'Mali-Bold.ttf')
if os.path.exists(THAI_FONT_FILE):
    LabelBase.register(name='AppFont', fn_regular=THAI_FONT_FILE)
    APP_FONT = 'AppFont'
else:
    APP_FONT = 'Roboto'


def get_raspberry_serial_number():
    try:
        with open('/sys/firmware/devicetree/base/serial-number', 'r') as f:
            serial = f.read().strip().replace('\u0000', '')
            if serial:
                return serial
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
    return "unknown_device"


def get_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(0)
    try:
        s.connect(('10.254.254.254', 1))
        ip_addr = s.getsockname()[0]
    except Exception:
        ip_addr = '127.0.0.1'
    finally:
        s.close()
    return ip_addr


def run_sudo_command(cmd_args, timeout=30):
    """
    รันคำสั่งด้วย sudo แบบส่งรหัสผ่านอัตโนมัติผ่าน stdin (sudo -S -p '')
    ทำงานได้แม้รันจาก Autostart (Terminal=false) โดยไม่ค้างถามรหัสผ่าน
    """
    args_list = list(cmd_args)
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        return subprocess.run(args_list, capture_output=True, text=True, timeout=timeout)

    sudo_pwd = str(APP_CONFIG.get("sudo_password") or SUDO_PASSWORD)
    full_cmd = ["sudo", "-S", "-p", ""] + args_list
    return subprocess.run(
        full_cmd,
        input=f"{sudo_pwd}\n",
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def trigger_system_reboot():
    """สั่งรีบูตเครื่องพร้อมส่งรหัสผ่าน sudo อัตโนมัติ"""
    try:
        res = run_sudo_command(["reboot"], timeout=10)
        if res.returncode != 0:
            run_sudo_command(["/usr/sbin/reboot"], timeout=10)
    except Exception as e:
        print(f"[System] Reboot error: {e}")


@contextmanager
def cross_process_file_lock(lock_path):
    if fcntl is None:
        yield
        return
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


# --- Config Class ---
class Config:
    SYSTEM_CONFIG_FILE = os.path.join(APP_BASE_PATH, 'config.json')
    COIN_STATE_FILE = os.path.join(APP_BASE_PATH, 'config_coin.json')
    TRANSACTION_LOG_FILE = os.path.join(APP_BASE_PATH, 'transactions.json')
    COIN_LOCK_FILE = os.path.join(APP_BASE_PATH, '.coin_state.lock')
    TXN_LOCK_FILE = os.path.join(APP_BASE_PATH, '.transactions.lock')
    SERAIL_ID = get_raspberry_serial_number() or "unknown_device"

    PAYMENT_API_BASE = "http://141.98.19.212:5560/api-pay"
    API_KEY = "F8C04-06726831FD"
    USERNAME = SERAIL_ID
    PASSWORD = "242424"

    MQTT_BROKER = '141.98.19.212'
    MQTT_PORT = 1883
    MQTT_CLIENT_ID = f"coin_machine_client_{SERAIL_ID}"
    MQTT_TOPIC_PAYMENT_SUCCESS = f"coin_machine/{SERAIL_ID}/payment/success"
    MQTT_TOPIC_PAYMENT_ERROR = f"coin_machine/{SERAIL_ID}/payment/error"
    MQTT_TOPIC_LOGS = f"coin_machine/{SERAIL_ID}/logs"
    MQTT_TOPIC_RESPONSE = f"coin_machine/{SERAIL_ID}/response"
    MQTT_TOPIC_COMMAND = f"coin_machine/{SERAIL_ID}/command"

    SELECT_AMOUNT = [20, 40, 50, 60, 70, 80, 90, 100, 120, 130, 140, 150]
    payment_timeout_seconds = 120


# Global Config Dictionary for UI binding
APP_CONFIG = {
    "api_key": Config.API_KEY,
    "username": Config.USERNAME,
    "admin_password": Config.PASSWORD,
    "sudo_password": SUDO_PASSWORD,
    "coin_per_baht_ratio": 10,
    "payment_timeout_seconds": 120,
    "background_color": [1, 1, 1, 1],
    "show_setting_button": True,
    "auto_reboot": False,
    "contact_title": "ติดต่อเจ้าหน้าที่",
    "contact_text": "@ไลน์แอด",
    "SELECT_AMOUNT": Config.SELECT_AMOUNT,
    "BILL_PULSE_MAPPING": {"2": 20, "5": 50, "10": 100, "50": 500, "100": 1000},
    "BILL_PULSE_TIMEOUT": 0.5,
    "RELAY_MAX_ACTIVE_TIME": 5
}


# --- Utils ---
def check_internet_connection(host="8.8.8.8", port=53, timeout=1):
    try:
        socket.setdefaulttimeout(timeout)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.connect((host, port))
        finally:
            s.close()
        return True
    except (socket.error, OSError):
        return False


def _calculate_coins_from_amount(amount_string: str) -> int:
    try:
        main_amount = int(float(amount_string))
        return main_amount // max(1, int(APP_CONFIG["coin_per_baht_ratio"]))
    except Exception:
        return 0


def get_coin_ratio() -> int:
    try:
        return max(1, int(float(APP_CONFIG.get("coin_per_baht_ratio", 10))))
    except Exception:
        return 10


def get_min_selectable_coins() -> int:
    """คำนวณจำนวนเหรียญขั้นต่ำของปุ่มราคาที่น้อยที่สุดใน SELECT_AMOUNT"""
    amounts = Config.SELECT_AMOUNT or APP_CONFIG.get("SELECT_AMOUNT") or [20]
    valid_coins = [
        _calculate_coins_from_amount(str(a))
        for a in amounts
        if _calculate_coins_from_amount(str(a)) > 0
    ]
    return min(valid_coins) if valid_coins else 1


def get_live_coin_stock() -> int:
    """
    ดึงจำนวนเหรียญคงเหลือล่าสุดจาก c_gpio (RAM + ซิงค์ไฟล์หากมีการแก้จากเว็บ api.py) เป็นหลัก
    และ fallback ไปอ่าน config_coin.json เพื่อให้ยอดตรงกับของจริงทุกเสี้ยววินาที
    """
    global c_gpio
    if c_gpio is not None:
        try:
            if hasattr(c_gpio, 'sync_coin_config_if_modified') and not getattr(c_gpio, 'is_dispensing_active', False):
                c_gpio.sync_coin_config_if_modified()
            if hasattr(c_gpio, 'COIN_CONFIG') and isinstance(c_gpio.COIN_CONFIG, dict):
                return max(0, int(c_gpio.COIN_CONFIG.get('coin_stock', 0)))
        except Exception:
            pass

    if os.path.exists(Config.COIN_STATE_FILE):
        try:
            with open(Config.COIN_STATE_FILE, 'r', encoding='utf-8') as f:
                coin_data = json.load(f)
            if isinstance(coin_data, dict):
                return max(0, int(coin_data.get('coin_stock', 0)))
        except Exception:
            pass

    app = App.get_running_app()
    return max(0, int(app.coin_stock)) if app else 0


def read_transaction_logs():
    if not os.path.exists(Config.TRANSACTION_LOG_FILE):
        return []
    try:
        with cross_process_file_lock(Config.TXN_LOCK_FILE):
            with open(Config.TRANSACTION_LOG_FILE, 'r', encoding='utf-8') as f:
                logs = json.load(f)
        return logs if isinstance(logs, list) else []
    except Exception as e:
        print(f"[App] Error reading transactions.json: {e}")
        return []


def log_transaction(data):
    try:
        with cross_process_file_lock(Config.TXN_LOCK_FILE):
            logs = []
            if os.path.exists(Config.TRANSACTION_LOG_FILE):
                try:
                    with open(Config.TRANSACTION_LOG_FILE, 'r', encoding='utf-8') as f:
                        loaded = json.load(f)
                    if isinstance(loaded, list):
                        logs = loaded
                except Exception:
                    logs = []

            log_entry = data.copy()
            log_entry['timestamp'] = datetime.now(bangkok_tz).strftime('%Y-%m-%d %H:%M:%S')
            log_entry['type'] = 'qr_payment'

            logs.append(log_entry)
            if len(logs) > 500:
                logs = logs[-500:]

            atomic_write_json(Config.TRANSACTION_LOG_FILE, logs)
    except Exception as e:
        print(f"[App] Error writing transactions.json: {e}")


def clear_transaction_logs():
    with cross_process_file_lock(Config.TXN_LOCK_FILE):
        atomic_write_json(Config.TRANSACTION_LOG_FILE, [])


def summarize_transactions(raw_logs):
    """
    คำนวณภาพรวมยอดเงินแลกทั้งหมด (แยกเงินสด / สแกน QR), จำนวนเหรียญที่จ่ายออกจริงทั้งหมด
    และแปลงข้อมูลเป็นรายการสำหรับแสดงผลในหน้าประวัติโดยไม่เกิด TypeError/ValueError ใน Kivy RecycleView
    """
    if not isinstance(raw_logs, list):
        raw_logs = []

    qr_entries_by_ref = {}
    for entry in raw_logs:
        if not isinstance(entry, dict):
            continue
        if entry.get('type') == 'qr_payment':
            ref = str(entry.get('refId') or entry.get('transaction_id') or '').strip()
            if ref and ref not in ('Payment', 'Biller', 'Admin', 'Workplace'):
                qr_entries_by_ref[ref] = entry

    merged_logs = []
    for entry in raw_logs:
        if not isinstance(entry, dict):
            continue
        txn_type = str(entry.get('type', '')).strip()
        comment_ref = str(entry.get('comment', '')).strip()
        try:
            raw_amt = float(entry.get('amount', 0) or 0)
        except (TypeError, ValueError):
            raw_amt = 0.0

        if (
            txn_type == 'dispense'
            and raw_amt == 0
            and comment_ref
            and comment_ref in qr_entries_by_ref
        ):
            target_qr = qr_entries_by_ref[comment_ref]
            if 'coins_dispensed' not in target_qr:
                disp = entry.get('coins_dispensed', entry.get('coins', 0))
                target_qr['_legacy_dispensed'] = disp
                target_qr['_legacy_status'] = entry.get('status', target_qr.get('status', 'success'))
            continue

        merged_logs.append(entry)

    total_baht = 0.0
    cash_baht = 0.0
    qr_baht = 0.0
    total_coins = 0
    customer_coins = 0
    admin_coins = 0
    success_count = 0
    error_count = 0
    shortage_coins = 0
    rv_rows = []

    for idx, item in enumerate(reversed(merged_logs)):
        ts_raw = str(item.get('timestamp') or item.get('datetime') or item.get('log_timestamp') or '-')
        time_str = ts_raw.replace('T', ' ')[:19]

        txn_type = str(item.get('type', 'dispense')).strip()
        source = str(item.get('source', '')).strip().lower()
        comment = str(item.get('comment', '')).strip()
        error_msg = str(item.get('error_msg', '')).strip()
        status = str(item.get('status', item.get('_legacy_status', 'success'))).strip().lower()

        try:
            amt = float(item.get('amount', item.get('credit', item.get('insert_money', 0))) or 0)
        except (TypeError, ValueError):
            amt = 0.0

        if '_legacy_dispensed' in item:
            raw_coins = item.get('_legacy_dispensed', 0)
        elif 'coins_dispensed' in item:
            raw_coins = item.get('coins_dispensed', 0)
        elif 'coins_dispensed_actual' in item:
            raw_coins = item.get('coins_dispensed_actual', 0)
        else:
            raw_coins = item.get('coins', item.get('dispense', 0))

        try:
            coins_out = max(0, int(float(raw_coins or 0)))
        except (TypeError, ValueError):
            coins_out = 0

        try:
            coins_target = max(0, int(float(item.get('coins_target', coins_out) or 0)))
        except (TypeError, ValueError):
            coins_target = coins_out

        is_over_dispense = (error_msg == 'over_dispense') or (source == 'over_dispense')
        is_biller_glitch = (txn_type == 'biller_error') or (error_msg == 'invalid_bill_pulses')
        is_admin = (source in ('admin', 'workplace')) or (comment in ('Admin', 'Workplace'))
        is_qr = (txn_type == 'qr_payment') or (source == 'qr_payment')

        total_coins += coins_out
        if is_admin:
            admin_coins += coins_out
        else:
            customer_coins += coins_out
            if not is_over_dispense and not is_biller_glitch and amt > 0:
                total_baht += amt
                if is_qr:
                    qr_baht += amt
                else:
                    cash_baht += amt

        if status == 'success' and not is_over_dispense and not is_biller_glitch:
            success_count += 1
        else:
            error_count += 1
            if not is_over_dispense and not is_biller_glitch and coins_target > coins_out:
                shortage_coins += (coins_target - coins_out)

        if is_over_dispense:
            badge_text = "เหรียญเกิน"
            badge_color = [0.85, 0.35, 0.35, 1]
            detail_text = "เหรียญไหลเกิน 1 เหรียญ"
        elif is_biller_glitch:
            badge_text = "พัลส์ผิดพลาด"
            badge_color = [0.85, 0.35, 0.35, 1]
            pulses = item.get('bill_pulses', '-')
            detail_text = f"สัญญาณธนบัตรผิดปกติ ({pulses} พัลส์)"
        elif is_admin:
            badge_text = "แอดมิน/เทสต์"
            badge_color = [0.55, 0.38, 0.78, 1] if status == 'success' else [0.85, 0.35, 0.35, 1]
            detail_text = f"สั่งจ่ายเหรียญ ({comment or 'Admin'})"
        elif is_qr:
            badge_text = "สแกน QR"
            badge_color = [0.20, 0.60, 0.85, 1] if status == 'success' else [0.85, 0.35, 0.35, 1]
            ref_txt = str(item.get('refId') or comment or 'PromptPay')
            detail_text = f"สำเร็จ ({ref_txt[:14]})" if status == 'success' else f"จ่ายไม่ครบ ({coins_out}/{coins_target})"
        else:
            badge_text = "เงินสด"
            badge_color = [0.92, 0.55, 0.15, 1] if status == 'success' else [0.85, 0.35, 0.35, 1]
            detail_text = "รับธนบัตรสำเร็จ" if status == 'success' else f"จ่ายไม่ครบ ({coins_out}/{coins_target})"

        if amt == int(amt):
            amount_str = f"{int(amt):,} บ."
        else:
            amount_str = f"{amt:,.2f} บ."

        if status != 'success' and coins_target > 0 and not is_over_dispense and not is_biller_glitch:
            coins_str = f"{coins_out:,}/{coins_target:,} เหรียญ"
        else:
            coins_str = f"{coins_out:,} เหรียญ"

        rv_rows.append({
            "row_index": idx,
            "time_text": time_str,
            "badge_text": badge_text,
            "detail_text": detail_text,
            "amount_text": amount_str,
            "coins_text": coins_str,
            "status_color": badge_color,
        })

    return {
        "total_baht": total_baht,
        "cash_baht": cash_baht,
        "qr_baht": qr_baht,
        "total_coins": total_coins,
        "customer_coins": customer_coins,
        "admin_coins": admin_coins,
        "success_count": success_count,
        "error_count": error_count,
        "shortage_coins": shortage_coins,
        "total_records": len(rv_rows),
        "rows": rv_rows,
    }


def load_config():
    global APP_CONFIG

    if os.path.exists(Config.SYSTEM_CONFIG_FILE):
        try:
            with open(Config.SYSTEM_CONFIG_FILE, 'r', encoding='utf-8') as f:
                sys_data = json.load(f)

                app_data = sys_data.get('app', {})
                Config.PASSWORD = app_data.get('admin_password', Config.PASSWORD)
                APP_CONFIG["sudo_password"] = str(app_data.get('sudo_password', APP_CONFIG.get("sudo_password", SUDO_PASSWORD)))

                mqtt_data = sys_data.get('mqtt', {})
                Config.MQTT_BROKER = mqtt_data.get('broker', Config.MQTT_BROKER)
                Config.MQTT_PORT = mqtt_data.get('port', Config.MQTT_PORT)

                pay_data = sys_data.get('payment', {})
                Config.PAYMENT_API_BASE = pay_data.get('api_base', Config.PAYMENT_API_BASE)
                Config.API_KEY = pay_data.get('api_key', Config.API_KEY)
                Config.payment_timeout_seconds = pay_data.get('timeout_seconds', Config.payment_timeout_seconds)

                Config.SELECT_AMOUNT = sys_data.get('SELECT_AMOUNT', Config.SELECT_AMOUNT)

                ui_data = sys_data.get('ui', {})
                APP_CONFIG["background_color"] = ui_data.get('background_color', APP_CONFIG["background_color"])
                APP_CONFIG["show_setting_button"] = ui_data.get('show_setting_button', APP_CONFIG["show_setting_button"])
                APP_CONFIG["contact_title"] = ui_data.get('contact_title', APP_CONFIG["contact_title"])
                APP_CONFIG["contact_text"] = ui_data.get('contact_text', APP_CONFIG["contact_text"])

                APP_CONFIG["api_key"] = Config.API_KEY
                APP_CONFIG["admin_password"] = Config.PASSWORD
                APP_CONFIG["coin_per_baht_ratio"] = sys_data.get('coin_per_baht_ratio', APP_CONFIG["coin_per_baht_ratio"])
                APP_CONFIG["auto_reboot"] = app_data.get('auto_reboot', APP_CONFIG["auto_reboot"])
                APP_CONFIG["SELECT_AMOUNT"] = Config.SELECT_AMOUNT
                APP_CONFIG["BILL_PULSE_MAPPING"] = sys_data.get('BILL_PULSE_MAPPING', APP_CONFIG["BILL_PULSE_MAPPING"])
                APP_CONFIG["BILL_PULSE_TIMEOUT"] = sys_data.get('BILL_PULSE_TIMEOUT', APP_CONFIG["BILL_PULSE_TIMEOUT"])
                APP_CONFIG["RELAY_MAX_ACTIVE_TIME"] = sys_data.get('RELAY_MAX_ACTIVE_TIME', APP_CONFIG["RELAY_MAX_ACTIVE_TIME"])

        except Exception as e:
            print(f"[App] Error loading config.json: {e}")
    else:
        save_system_config()

    app = App.get_running_app()
    if app:
        app.min_required_coins = get_min_selectable_coins()

    if os.path.exists(Config.COIN_STATE_FILE) or c_gpio is not None:
        if app:
            app.coin_stock = get_live_coin_stock()
    else:
        if app:
            app.coin_stock = 0
        save_coin_state()


def save_system_config():
    if not os.path.exists(Config.SYSTEM_CONFIG_FILE):
        sys_data = {
            "app": {"version": APP_VERSION, "base_path": APP_BASE_PATH, "admin_password": APP_CONFIG["admin_password"], "auto_reboot": APP_CONFIG["auto_reboot"]},
            "mqtt": {"broker": Config.MQTT_BROKER, "port": Config.MQTT_PORT},
            "hardware": {"biller_sensor_pin": 25, "coin_sensor_pin": 12, "gpio_relay": 26, "gpio_relay_revert": 21, "tm_clk": 2, "tm_dio": 3},
            "payment": {"api_base": Config.PAYMENT_API_BASE, "api_key": APP_CONFIG["api_key"], "timeout_seconds": APP_CONFIG["payment_timeout_seconds"]},
            "ui": {"background_color": APP_CONFIG["background_color"], "show_setting_button": APP_CONFIG["show_setting_button"], "contact_title": APP_CONFIG["contact_title"], "contact_text": APP_CONFIG["contact_text"]},
            "coin_per_baht_ratio": APP_CONFIG["coin_per_baht_ratio"],
            "BILL_PULSE_TIMEOUT": APP_CONFIG["BILL_PULSE_TIMEOUT"],
            "RELAY_MAX_ACTIVE_TIME": APP_CONFIG["RELAY_MAX_ACTIVE_TIME"],
            "SELECT_AMOUNT": APP_CONFIG["SELECT_AMOUNT"],
            "BILL_PULSE_MAPPING": APP_CONFIG["BILL_PULSE_MAPPING"]
        }
    else:
        try:
            with open(Config.SYSTEM_CONFIG_FILE, 'r', encoding='utf-8') as f:
                sys_data = json.load(f)
        except Exception:
            sys_data = {}

        if "app" not in sys_data:
            sys_data["app"] = {}
        sys_data["app"]["admin_password"] = APP_CONFIG.get("admin_password", "242424")

        if "payment" not in sys_data:
            sys_data["payment"] = {}
        sys_data["payment"]["api_key"] = APP_CONFIG.get("api_key", "F8C04-06726831FD")

        sys_data["coin_per_baht_ratio"] = APP_CONFIG.get("coin_per_baht_ratio", 10)
        sys_data["SELECT_AMOUNT"] = APP_CONFIG.get("SELECT_AMOUNT", Config.SELECT_AMOUNT)

    Config.SELECT_AMOUNT = APP_CONFIG.get("SELECT_AMOUNT", Config.SELECT_AMOUNT)
    app = App.get_running_app()
    if app:
        app.min_required_coins = get_min_selectable_coins()

    try:
        atomic_write_json(Config.SYSTEM_CONFIG_FILE, sys_data)
    except Exception as e:
        print(f"[App] Error saving config.json: {e}")


def save_coin_state(raise_error=False, reset_counters=False):
    app = App.get_running_app()
    stock = max(0, int(app.coin_stock)) if app else 0

    coin_data = {
        "datetime": datetime.now(bangkok_tz).strftime('%Y-%m-%d %H:%M:%S'),
        "status": True,
        "active": True,
        "error": 0,
        "coin_stock": stock,
        "current_credit": 0.0,
        "bill_pulse_count": 0,
        "coins_dispensed_count": 0
    }
    try:
        with cross_process_file_lock(Config.COIN_LOCK_FILE):
            if os.path.exists(Config.COIN_STATE_FILE):
                try:
                    with open(Config.COIN_STATE_FILE, 'r', encoding='utf-8') as f:
                        old_data = json.load(f)
                    if isinstance(old_data, dict):
                        old_data["coin_stock"] = stock
                        old_data["datetime"] = coin_data["datetime"]
                        if reset_counters:
                            old_data["error"] = 0
                            old_data["current_credit"] = 0.0
                            old_data["bill_pulse_count"] = 0
                            old_data["coins_dispensed_count"] = 0
                        coin_data = old_data
                except Exception:
                    pass

            atomic_write_json(Config.COIN_STATE_FILE, coin_data)
    except Exception as e:
        print(f"[App] Error saving config_coin.json: {e}")
        if raise_error:
            raise e


def save_config():
    save_system_config()
    save_coin_state()


# --- MQTT Setup ---
mqtt_client = None
import coin_dispenser


def on_connect(client, userdata, flags, rc):
    if rc == 0:
        print("[MQTT] Connected successfully!")


def setup_mqtt():
    global mqtt_client
    if Config.SERAIL_ID == "unknown_device":
        return None
    try:
        try:
            client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION1, client_id=Config.MQTT_CLIENT_ID, clean_session=True)
        except AttributeError:
            client = mqtt.Client(client_id=Config.MQTT_CLIENT_ID, clean_session=True)
        client.on_connect = on_connect
        client.connect_async(Config.MQTT_BROKER, Config.MQTT_PORT, 60)
        return client
    except Exception as e:
        print(f"[MQTT] Error: {e}")
        return None


def publish_mqtt_message(topic, payload):
    if mqtt_client and mqtt_client.is_connected():
        try:
            payload_str = json.dumps(payload, ensure_ascii=False)
            mqtt_client.publish(topic, payload_str, qos=1)
        except Exception:
            pass


# =============================================================================
# 2. CUSTOM WIDGETS & DEBOUNCE LOGIC
# =============================================================================

class DebounceMixin:
    _last_touch_time = 0
    DEBOUNCE_DELAY = 0.3

    def check_debounce(self):
        current_time = time.time()
        if current_time - self._last_touch_time < self.DEBOUNCE_DELAY:
            return False
        self._last_touch_time = current_time
        return True


class Card(BoxLayout):
    pass


class SafeButton(Button, DebounceMixin):
    def on_touch_down(self, touch):
        if self.collide_point(*touch.pos):
            if not self.check_debounce():
                return True
        return super().on_touch_down(touch)


class SoftButton(ButtonBehavior, BoxLayout, DebounceMixin):
    text = StringProperty("")
    bg_color = ListProperty([0.2, 0.6, 0.85, 1])
    text_color = ListProperty([1, 1, 1, 1])
    radius = ListProperty([20, ])
    font_size = NumericProperty('20sp')
    locked = BooleanProperty(False)

    def on_touch_down(self, touch):
        if self.collide_point(*touch.pos):
            if self.disabled or self.locked:
                return True
            if not self.check_debounce():
                return True
        elif self.disabled or self.locked:
            return False
        return super().on_touch_down(touch)

    def on_touch_up(self, touch):
        if self.disabled or self.locked:
            if touch.grab_current is self:
                touch.ungrab(self)
            return False
        return super().on_touch_up(touch)

    def on_press(self):
        if not self.disabled and not self.locked:
            Animation(opacity=0.7, duration=0.1).start(self)

    def on_release(self):
        if not self.disabled and not self.locked:
            Animation(opacity=1, duration=0.1).start(self)


class CircleButton(ButtonBehavior, BoxLayout, DebounceMixin):
    text = StringProperty("")
    bg_color = ListProperty([0.2, 0.6, 0.85, 1])
    scale = NumericProperty(1.0)

    def on_touch_down(self, touch):
        if self.collide_point(*touch.pos):
            if not self.check_debounce():
                return True
        return super().on_touch_down(touch)

    def on_press(self):
        Animation(scale=0.9, duration=0.05).start(self)

    def on_release(self):
        Animation(scale=1.0, duration=0.05).start(self)


class StatCard(BoxLayout):
    title_text = StringProperty("")
    value_text = StringProperty("")
    sub_text = StringProperty("")
    bg_color = ListProperty([0.93, 0.97, 0.99, 1])
    accent_color = ListProperty([0.2, 0.6, 0.85, 1])


class HistoryItem(RecycleDataViewBehavior, BoxLayout):
    row_index = NumericProperty(0)
    time_text = StringProperty("")
    badge_text = StringProperty("")
    detail_text = StringProperty("")
    amount_text = StringProperty("")
    coins_text = StringProperty("")
    status_color = ListProperty([0.3, 0.75, 0.45, 1])

    def refresh_view_attrs(self, rv, index, data):
        safe_data = {
            "row_index": int(data.get("row_index", index)),
            "time_text": str(data.get("time_text", "")),
            "badge_text": str(data.get("badge_text", "")),
            "detail_text": str(data.get("detail_text", "")),
            "amount_text": str(data.get("amount_text", "")),
            "coins_text": str(data.get("coins_text", "")),
            "status_color": list(data.get("status_color", [0.3, 0.75, 0.45, 1])),
        }
        return super(HistoryItem, self).refresh_view_attrs(rv, index, safe_data)


class WifiItem(RecycleDataViewBehavior, BoxLayout, DebounceMixin):
    ssid = StringProperty("")
    signal = StringProperty("")
    index = None

    def refresh_view_attrs(self, rv, index, data):
        self.index = index
        safe_data = {
            "ssid": str(data.get('ssid', 'Unknown')),
            "signal": str(data.get('signal', 0)) + "%",
        }
        return super(WifiItem, self).refresh_view_attrs(rv, index, safe_data)

    def on_touch_down(self, touch):
        if self.collide_point(*touch.pos):
            if not self.check_debounce():
                return True
            app = App.get_running_app()
            screen = app.root.get_screen('wifi_settings')
            screen.prompt_password(self.ssid)
            return True
        return super(WifiItem, self).on_touch_down(touch)


Factory.register('Card', cls=Card)
Factory.register('SoftButton', cls=SoftButton)
Factory.register('CircleButton', cls=CircleButton)
Factory.register('StatCard', cls=StatCard)
Factory.register('HistoryItem', cls=HistoryItem)
Factory.register('WifiItem', cls=WifiItem)
Factory.register('SafeButton', cls=SafeButton)


# =============================================================================
# 3. KV DESIGN
# =============================================================================

class SelectAmountEditor(BoxLayout):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.orientation = 'vertical'
        self.spacing = dp(15)
        self.padding = [dp(10), dp(10), dp(10), 0]
        self.size_hint_y = 1

        header = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(30))
        header.add_widget(Label(text="ตั้งค่าปุ่มราคาหน้าตู้ (SELECT AMOUNT)", font_size='24sp', bold=True, color=[0.1, 0.4, 0.8, 1], halign='left', text_size=(None, None)))

        btn_add = SoftButton(text='+ เพิ่มราคา', size_hint_x=None, width=dp(160), bg_color=[0.9, 0.35, 0.35, 1], font_size='20sp', radius=[15])
        btn_add.bind(on_release=self.add_new_row)
        header.add_widget(btn_add)
        self.add_widget(header)

        self.scroll = ScrollView(size_hint=(1, 1), do_scroll_x=False)
        self.list_layout = GridLayout(cols=1, spacing=dp(10), size_hint_y=None)
        self.list_layout.bind(minimum_height=self.list_layout.setter('height'))
        self.list_layout.padding = [dp(5), dp(5)]

        self.scroll.add_widget(self.list_layout)
        self.add_widget(self.scroll)

        self.load_data()

    def load_data(self):
        self.list_layout.clear_widgets()
        amounts = APP_CONFIG.get("SELECT_AMOUNT", [20, 40, 50, 60, 70, 80, 90, 100, 120, 130, 140, 150])
        for amount in amounts:
            self.list_layout.add_widget(SelectAmountRow(amount, self.remove_row))

    def add_new_row(self, instance):
        self.list_layout.add_widget(SelectAmountRow("", self.remove_row))

    def remove_row(self, row_widget):
        self.list_layout.remove_widget(row_widget)

    def get_amounts_data(self):
        new_amounts = []
        for row in self.list_layout.children:
            val = row.amount_input.text.strip()
            if val and val.isdigit():
                new_amounts.append(int(val))
        return sorted(list(set(new_amounts)))


class NumpadPopup(Popup):
    def __init__(self, target_widget, **kwargs):
        super().__init__(**kwargs)
        self.title = "ระบุจำนวนเงิน (บาท)"
        self.title_font = APP_FONT
        self.title_align = 'center'
        self.title_size = '24sp'
        self.size_hint = (0.5, 0.85)
        self.target_widget = target_widget
        self.background_color = [0, 0, 0, 0.85]
        self.separator_color = [0.2, 0.6, 0.85, 1]

        layout = BoxLayout(orientation='vertical', spacing=dp(15), padding=dp(15))

        display_box = BoxLayout(size_hint_y=0.25)
        with display_box.canvas.before:
            Color(0.95, 0.95, 0.95, 1)
            self.rect = RoundedRectangle(pos=display_box.pos, size=display_box.size, radius=[15])
        display_box.bind(pos=self.update_rect, size=self.update_rect)

        self.display_label = Label(text=self.target_widget.text, font_size='60sp', bold=True, color=[0.1, 0.4, 0.8, 1])
        display_box.add_widget(self.display_label)
        layout.add_widget(display_box)

        grid = GridLayout(cols=3, spacing=dp(10), size_hint_y=0.55)

        for i in range(1, 10):
            btn = SoftButton(text=str(i), bg_color=[0.3, 0.4, 0.5, 1], font_size='36sp', radius=[15])
            btn.bind(on_release=lambda x, num=str(i): self.add_digit(num))
            grid.add_widget(btn)

        btn_clear = SoftButton(text='C', bg_color=[0.9, 0.35, 0.35, 1], font_size='36sp', radius=[15])
        btn_clear.bind(on_release=lambda x: self.clear_display())
        grid.add_widget(btn_clear)

        btn_0 = SoftButton(text='0', bg_color=[0.3, 0.4, 0.5, 1], font_size='36sp', radius=[15])
        btn_0.bind(on_release=lambda x: self.add_digit('0'))
        grid.add_widget(btn_0)

        btn_del = SoftButton(text='<-', bg_color=[0.9, 0.6, 0.2, 1], font_size='36sp', radius=[15])
        btn_del.bind(on_release=lambda x: self.del_digit())
        grid.add_widget(btn_del)

        layout.add_widget(grid)

        action_layout = BoxLayout(size_hint_y=0.2, spacing=dp(15))
        btn_cancel = SoftButton(text='ยกเลิก', bg_color=[0.6, 0.6, 0.6, 1], font_size='26sp', radius=[15])
        btn_cancel.bind(on_release=self.dismiss)

        btn_ok = SoftButton(text='ตกลง', bg_color=[0.3, 0.75, 0.45, 1], font_size='26sp', radius=[15])
        btn_ok.bind(on_release=self.confirm)

        action_layout.add_widget(btn_cancel)
        action_layout.add_widget(btn_ok)

        layout.add_widget(action_layout)
        self.content = layout

    def update_rect(self, instance, value):
        self.rect.pos = instance.pos
        self.rect.size = instance.size

    def add_digit(self, digit):
        if self.display_label.text == "0" or self.display_label.text == "":
            self.display_label.text = digit
        else:
            self.display_label.text += digit

    def clear_display(self):
        self.display_label.text = ""

    def del_digit(self):
        self.display_label.text = self.display_label.text[:-1]

    def confirm(self, instance):
        if self.display_label.text.strip():
            self.target_widget.text = self.display_label.text.strip()
        self.dismiss()


class SelectAmountRow(BoxLayout):
    def __init__(self, amount_val, remove_callback, **kwargs):
        super().__init__(**kwargs)
        self.orientation = 'horizontal'
        self.size_hint_y = None
        self.height = dp(80)
        self.spacing = dp(20)
        self.padding = [dp(20), dp(10), dp(20), dp(10)]

        with self.canvas.before:
            Color(0.95, 0.95, 0.95, 1)
            self.rect = RoundedRectangle(pos=self.pos, size=self.size, radius=[15])
        self.bind(pos=self.update_rect, size=self.update_rect)

        self.amount_input = SoftButton(
            text=str(amount_val), font_size='32sp', size_hint_x=0.5,
            bg_color=[0.2, 0.6, 0.85, 1], radius=[15]
        )
        self.amount_input.bind(on_release=self.open_numpad)
        self.add_widget(self.amount_input)

        self.add_widget(Label(text="บาท", font_size='26sp', size_hint_x=0.2, color=[0.2, 0.2, 0.2, 1], bold=True))

        btn_remove = SoftButton(
            text="ลบ", bg_color=[0.9, 0.35, 0.35, 1],
            size_hint_x=0.3, font_size='22sp', radius=[15]
        )
        btn_remove.bind(on_release=lambda x: remove_callback(self))
        self.add_widget(btn_remove)

    def update_rect(self, instance, value):
        self.rect.pos = instance.pos
        self.rect.size = instance.size

    def open_numpad(self, instance):
        popup = NumpadPopup(target_widget=self.amount_input)
        popup.open()


KV_CODE = f"""
#:import hex kivy.utils.get_color_from_hex

# --- Color Palette ---
#:set c_bg (0.92, 0.96, 0.99, 1)
#:set c_white (1, 1, 1, 1)
#:set c_primary (0.2, 0.6, 0.85, 1)
#:set c_primary_dark (0.1, 0.4, 0.6, 1)
#:set c_red (0.9, 0.35, 0.35, 1)
#:set c_green (0.3, 0.75, 0.45, 1)
#:set c_shadow (0, 0, 0, 0.08)
#:set app_font '{APP_FONT}'

<Label>:
    font_name: app_font
    color: c_primary_dark

<Card>:
    padding: [dp(20), dp(20), dp(20), dp(20)]
    canvas.before:
        Color:
            rgba: c_shadow
        BoxShadow:
            pos: self.pos
            size: self.size
            offset: 0, -4
            blur_radius: 12
            spread_radius: [-4, -4]
        Color:
            rgba: c_white
        RoundedRectangle:
            pos: self.pos
            size: self.size
            radius: [20,]

<SafeButton>:
    font_name: app_font
    bold: True

<SoftButton>:
    orientation: 'vertical'
    padding: [dp(10), dp(10)]
    spacing: dp(5)
    alignment: 'center'
    canvas.before:
        Color:
            rgba: c_shadow
        BoxShadow:
            pos: self.x, self.y - 4
            size: self.width, self.height
            offset: 0, -2
            blur_radius: 8
            spread_radius: [-2, -2]
        Color:
            rgba: root.bg_color
        RoundedRectangle:
            pos: self.pos
            size: self.size
            radius: root.radius
    Label:
        text: root.text
        font_size: root.font_size
        bold: True
        color: root.text_color
        halign: 'center'
        valign: 'middle'

<CircleButton>:
    size_hint: None, None
    size: '80dp', '80dp'
    canvas.before:
        PushMatrix
        Scale:
            origin: self.center
            x: self.scale
            y: self.scale
        Color:
            rgba: c_shadow
        BoxShadow:
            pos: self.x, self.y - 3
            size: self.width, self.height
            offset: 0, -2
            blur_radius: 8
            spread_radius: [-2, -2]
        Color:
            rgba: root.bg_color
        Ellipse:
            pos: self.pos
            size: self.size
    canvas.after:
        PopMatrix
    Label:
        text: root.text
        font_size: '30sp'
        bold: True
        color: c_white
        center: root.center

<StatCard>:
    orientation: 'vertical'
    padding: [dp(14), dp(8), dp(14), dp(8)]
    spacing: dp(2)
    canvas.before:
        Color:
            rgba: root.bg_color
        RoundedRectangle:
            pos: self.pos
            size: self.size
            radius: [14,]
        Color:
            rgba: root.accent_color
        RoundedRectangle:
            pos: self.x, self.y + dp(8)
            size: dp(5), max(dp(10), self.height - dp(16))
            radius: [3,]
    Label:
        text: root.title_text
        font_size: '16sp'
        bold: True
        color: (0.35, 0.42, 0.50, 1)
        size_hint_y: None
        height: '22dp'
        halign: 'left'
        valign: 'middle'
        text_size: self.size
    Label:
        text: root.value_text
        font_size: '28sp'
        bold: True
        color: root.accent_color
        size_hint_y: None
        height: '42dp'
        halign: 'left'
        valign: 'middle'
        text_size: self.size
    Label:
        text: root.sub_text
        font_size: '14sp'
        color: (0.45, 0.50, 0.56, 1)
        size_hint_y: None
        height: '22dp'
        halign: 'left'
        valign: 'middle'
        text_size: self.size

<HistoryItem>:
    size_hint_y: None
    height: '52dp'
    padding: [dp(12), dp(6)]
    spacing: dp(8)
    canvas.before:
        Color:
            rgba: (0.96, 0.98, 1.0, 1) if root.row_index % 2 == 0 else c_white
        RoundedRectangle:
            pos: self.pos
            size: self.size
            radius: [8,]
    Label:
        text: root.time_text
        size_hint_x: 0.27
        halign: 'left'
        valign: 'middle'
        text_size: self.size
        font_size: '16sp'
        color: (0.32, 0.36, 0.42, 1)
    BoxLayout:
        size_hint_x: 0.16
        padding: [dp(4), dp(6)]
        canvas.before:
            Color:
                rgba: root.status_color
            RoundedRectangle:
                pos: self.pos
                size: self.size
                radius: [8,]
        Label:
            text: root.badge_text
            color: c_white
            bold: True
            font_size: '14sp'
            halign: 'center'
            valign: 'middle'
            text_size: self.size
    Label:
        text: root.detail_text
        size_hint_x: 0.25
        halign: 'left'
        valign: 'middle'
        text_size: self.size
        font_size: '15sp'
        color: (0.35, 0.40, 0.46, 1)
    Label:
        text: root.amount_text
        size_hint_x: 0.16
        halign: 'right'
        valign: 'middle'
        text_size: self.size
        bold: True
        font_size: '18sp'
        color: (0.16, 0.62, 0.36, 1)
    Label:
        text: root.coins_text
        size_hint_x: 0.16
        halign: 'right'
        valign: 'middle'
        text_size: self.size
        bold: True
        font_size: '18sp'
        color: c_primary

<WifiItem>:
    size_hint_y: None
    height: '70dp'
    padding: [dp(20), dp(10)]
    canvas.before:
        Color:
            rgba: c_white
        Rectangle:
            pos: self.pos
            size: self.size
        Color:
            rgba: (0.9, 0.9, 0.9, 1)
        Line:
            points: [self.x, self.y, self.x + self.width, self.y]
            width: 1
    BoxLayout:
        orientation: 'vertical'
        size_hint_x: 0.8
        Label:
            text: root.ssid
            font_size: '22sp'
            bold: True
            halign: 'left'
            text_size: self.size
            color: c_primary_dark
    Label:
        text: root.signal
        size_hint_x: 0.2
        color: c_green

# --- Screens ---

<BaseScreen@Screen>:
    canvas.before:
        Color:
            rgba: c_bg
        Rectangle:
            pos: self.pos
            size: self.size

<WelcomeScreen>:
    BaseScreen:
    SafeButton:
        size_hint: None, None
        size: '80dp', '80dp'
        text: "v "+app.APP_VERSION
        pos_hint: {{'top': 1, 'right': 1}}
        background_color: 0,0,0,0
        on_release: app.root.current = 'admin_login'
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(20), dp(20)]
        spacing: dp(10)
        alignment: 'center'
        Image:
            source: 'images/duck.png'
            size_hint_y:0.5
            fit_mode: 'contain'
        BoxLayout:
            orientation: 'vertical'
            size_hint_y: None
            height: '50dp'
            Label:
                text: "บริการแลกเหรียญ"
                font_size: '28sp'
                bold: True
                color: c_primary
            Label:
                text: "Wash Lover Coin Exchange"
                font_size: '24sp'
                color: c_primary_dark
        Label:
            text: "ขออภัย เหรียญหมดชั่วคราว" if app.coin_stock <= 0 else "ขออภัย เหรียญในตู้ไม่พอให้บริการขั้นต่ำ"
            font_size: '28sp'
            bold: True
            color: c_red
            size_hint_y: None
            height: '34dp'
            opacity: 1 if app.coin_stock < app.min_required_coins else 0

        SoftButton:
            text: "แตะเพื่อเริ่มใช้งาน"
            font_size: '32sp'
            size_hint_y: None
            height: '100dp'
            radius: [50,]
            disabled: app.coin_stock < app.min_required_coins
            bg_color: c_primary if app.coin_stock >= app.min_required_coins else (0.7, 0.7, 0.7, 1)
            on_release: root.start_process()

<SelectAmountScreen>:
    BaseScreen:
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(15), dp(15)]
        spacing: dp(10)
        BoxLayout:
            size_hint_y: None
            height: '60dp'
            spacing: dp(10)
            Label:
                text: "เลือกจำนวนเงิน"
                font_size: '30sp'
                bold: True
                size_hint_x: 0.37
                halign: 'left'
                valign: 'middle'
                text_size: self.size
            Label:
                id: stock_hint_lbl
                text: "พร้อมแลกสูงสุด: " + str(int(app.coin_stock) * int(app.coin_ratio)) + " บ. (" + str(int(app.coin_stock)) + " เหรียญ)"
                font_size: '19sp'
                bold: True
                color: c_primary
                size_hint_x: 0.45
                halign: 'right'
                valign: 'middle'
                text_size: self.size
            AnchorLayout:
                size_hint_x: None
                width: '125dp'
                anchor_x: 'right'
                SoftButton:
                    text: "ย้อนกลับ"
                    bg_color: c_red
                    size_hint_y: None
                    height: '50dp'
                    radius: [25,]
                    on_release: app.root.current = 'welcome'
        ScrollView:
            GridLayout:
                id: grid_prices
                cols: 3
                spacing: dp(15)
                padding: [dp(5), dp(5)]
                size_hint_y: None
                height: self.minimum_height
                row_default_height: '95dp'
                row_force_default: True

<PaymentScreen>:
    BaseScreen:
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(30), dp(20)]
        spacing: dp(15)
        alignment: 'center'
        Label:
            text: "ยอดชำระ " + str(root.amount_to_pay) + " บาท"
            font_size: '48sp'
            bold: True
            color: c_primary
            size_hint_y: None
            height: '60dp'
        Card:
            orientation: 'vertical'
            size_hint: None, None
            size: '380dp', '400dp'
            pos_hint: {{'center_x': 0.5}}
            padding: [dp(10), dp(10)]
            Label:
                id: status_label
                text: "กำลังเชื่อมต่อ..."
                color: (0.4, 0.4, 0.4, 1)
                font_size: '24sp'
                size_hint_y: None
                height: '40dp'
            AnchorLayout:
                anchor_x: 'center'
                anchor_y: 'center'
                AsyncImage:
                    id: qr_image
                    source: ''
                    opacity: 0
                    keep_ratio: True
                    size_hint: None, None
                    size: '260dp', '260dp'
            Label:
                id: timer_label
                text: ""
                color: c_red
                font_size: '26sp'
                bold: True
                size_hint_y: None
                height: '40dp'
        Widget:
            size_hint_y: 1
        SoftButton:
            text: "ยกเลิกรายการ"
            bg_color: c_red
            size_hint_y: None
            height: '70dp'
            radius: [35]
            on_release: root.cancel_payment()

<PointCollectionPromptScreen>:
    BaseScreen:
    AnchorLayout:
        anchor_x: 'center'
        anchor_y: 'center'
        Card:
            orientation: 'vertical'
            size_hint: None, None
            size: '700dp', '350dp'
            padding: [dp(20), dp(30)]
            spacing: dp(15)
            Label:
                text: "แลกเหรียญสำเร็จ!"
                font_size: '48sp'
                bold: True
                color: c_green
                size_hint_y: None
                height: '60dp'
            Label:
                text: "คุณต้องการสะสมคะแนน\\nจากการทำรายการครั้งนี้หรือไม่?"
                font_size: '28sp'
                color: c_primary_dark
                halign: 'center'
                valign: 'middle'
            Widget:
                size_hint_y: None
                height: '10dp'
            BoxLayout:
                size_hint_y: None
                height: '70dp'
                spacing: dp(20)
                SoftButton:
                    text: "ไม่ต้องการ"
                    bg_color: (0.6, 0.6, 0.6, 1)
                    font_size: '26sp'
                    radius: [20]
                    on_release: root.skip()
                SoftButton:
                    text: "สะสมคะแนน"
                    bg_color: c_primary
                    font_size: '26sp'
                    radius: [20]
                    on_release: root.go_to_phone_input()
            Label:
                id: timeout_lbl
                text: ""
                color: c_red
                font_size: '20sp'
                size_hint_y: None
                height: '30dp'

<PhoneInputScreen>:
    BaseScreen:
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(15), dp(15), dp(15), dp(15)]
        spacing: dp(15)

        Label:
            text: "ระบุเบอร์โทรศัพท์เพื่อสะสมคะแนน"
            font_size: '32sp'
            bold: True
            color: c_primary
            size_hint_y: None
            height: '40dp'

        BoxLayout:
            size_hint_y: None
            height: '70dp'
            size_hint_x: None
            width: '450dp'
            pos_hint: {{'center_x': 0.5}}
            canvas.before:
                Color:
                    rgba: c_white
                RoundedRectangle:
                    pos: self.pos
                    size: self.size
                    radius: [15]
                Color:
                    rgba: c_primary
                Line:
                    rounded_rectangle: [self.x, self.y, self.width, self.height, 15]
                    width: 1.5
            Label:
                text: root.display_text
                font_size: '46sp'
                bold: True
                color: c_primary_dark
                halign: 'center'
                valign: 'middle'
                text_size: self.size

        AnchorLayout:
            GridLayout:
                id: phone_keypad_grid
                cols: 3
                spacing: dp(10)
                size_hint: None, None
                width: '400dp'
                height: '280dp'

        BoxLayout:
            size_hint_y: None
            height: '70dp'
            size_hint_x: None
            width: '400dp'
            pos_hint: {{'center_x': 0.5}}
            spacing: dp(20)
            SoftButton:
                text: "ข้าม"
                bg_color: (0.6, 0.6, 0.6, 1)
                font_size: '26sp'
                radius: [15]
                on_release: root.skip()
            SoftButton:
                text: "ยืนยัน"
                bg_color: c_green if len(root.phone_number) == 10 else (0.7, 0.7, 0.7, 1)
                font_size: '26sp'
                radius: [15]
                disabled: len(root.phone_number) < 10
                on_release: root.submit()

<SuccessScreen>:
    BaseScreen:
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(40), dp(40)]
        spacing: dp(30)
        alignment: 'center'
        Widget:
            id: success_icon
            size_hint: None, None
            size: '180dp', '180dp'
            pos_hint: {{'center_x': 0.5}}
            canvas:
                Color:
                    rgba: c_green
                Line:
                    circle: (self.center_x, self.center_y, self.width/2)
                    width: 6
                Line:
                    points: [self.center_x - 40, self.center_y, self.center_x - 10, self.center_y - 30, self.center_x + 50, self.center_y + 40]
                    width: 10
                    cap: 'round'
                    joint: 'round'
        Label:
            text: "ขอบคุณที่ใช้บริการ!"
            font_size: '50sp'
            bold: True
            color: c_green
            size_hint_y: None
            height: '70dp'
        Label:
            text: "โปรดรอรับเหรียญที่ช่องจ่าย"
            font_size: '28sp'
            color: (0.5, 0.5, 0.5, 1)

<ErrorScreen>:
    BaseScreen:
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(40), dp(40)]
        spacing: dp(30)
        alignment: 'center'
        Widget:
            id: error_icon
            size_hint: None, None
            size: '180dp', '180dp'
            pos_hint: {{'center_x': 0.5}}
            canvas:
                Color:
                    rgba: c_red
                Line:
                    circle: (self.center_x, self.center_y, self.width/2)
                    width: 6
                Line:
                    points: [self.center_x - 40, self.center_y - 40, self.center_x + 40, self.center_y + 40]
                    width: 10
                    cap: 'round'
                Line:
                    points: [self.center_x + 40, self.center_y - 40, self.center_x - 40, self.center_y + 40]
                    width: 10
                    cap: 'round'
        Label:
            text: "ขออภัย"
            font_size: '50sp'
            bold: True
            color: c_red
            size_hint_y: None
            height: '70dp'
        Label:
            id: error_msg
            text: "เกิดข้อผิดพลาด"
            font_size: '28sp'
            color: (0.5, 0.5, 0.5, 1)
        SoftButton:
            text: "กลับหน้าหลัก"
            bg_color: c_red
            size_hint_y: None
            height: '80dp'
            radius: [40,]
            on_release: app.root.current = 'welcome'

<AdminLoginScreen>:
    BaseScreen:
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(20), dp(10)]
        spacing: dp(5)
        AnchorLayout:
            size_hint_y: None
            height: '60dp'
            anchor_x: 'right'
            SafeButton:
                text: "X"
                font_size: '32sp'
                bold: True
                color: c_primary_dark
                background_color: 0,0,0,0
                size_hint: None, None
                size: '60dp', '60dp'
                on_release: app.root.current = 'welcome'
        BoxLayout:
            orientation: 'vertical'
            size_hint_y: None
            height: '100dp'
            spacing: dp(15)
            Label:
                text: "ยืนยันตัวตน"
                font_size: '42sp'
                bold: True
                size_hint_y: None
                height: '50dp'
            Label:
                text: "*" * len(root.pin_text) if root.pin_text else "_ _ _ _ _ _"
                font_size: '42sp'
                color: c_primary
                size_hint_y: None
                height: '50dp'
                font_name: 'Roboto'
        AnchorLayout:
            anchor_x: 'center'
            anchor_y: 'center'
            size_hint: 1, 1
            GridLayout:
                id: keypad_grid
                cols: 3
                spacing: dp(10)
                size_hint: None, None
                width: self.minimum_width
                height: self.minimum_height

<AdminDashboardScreen>:
    BaseScreen:
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(10), dp(10)]
        spacing: dp(10)
        BoxLayout:
            size_hint_y: None
            height: '60dp'
            Label:
                text: "Id: " + app.SERAIL_ID
                halign: 'left'
                text_size: self.size
                bold: True
                font_size: '20sp'
            Label:
                text: "IP:" + app.GET_IP
                halign: 'left'
                text_size: self.size
                bold: True
                font_size: '20sp'
            SoftButton:
                text: "Wi-Fi"
                bg_color: [0.2, 0.5, 0.8, 1]
                size_hint_x: None
                width: '100dp'
                font_size: '18sp'
                on_release: app.root.current = 'wifi_settings'
            Widget:
                size_hint_x: None
                width: '10dp'
            SoftButton:
                text: "รีสตารท์"
                bg_color: (0.3, 0.3, 0.3, 1)
                size_hint_x: None
                width: '100dp'
                font_size: '14sp'
                on_release: root.reboot_system()
            SoftButton:
                text: "ปิดโปรแกรม"
                bg_color: (0.3, 0.3, 0.3, 1)
                size_hint_x: None
                width: '100dp'
                font_size: '14sp'
                on_release: root.shutdown_system()
            Widget:
                size_hint_x: None
                width: '10dp'
            SoftButton:
                text: "Logout"
                bg_color: c_red
                size_hint_x: None
                width: '80dp'
                font_size: '16sp'
                on_release: app.logout()
        BoxLayout:
            size_hint_y: None
            height: '70dp'
            spacing: dp(15)
            canvas.before:
                Color:
                    rgba: c_white
                RoundedRectangle:
                    pos: self.pos
                    size: self.size
                    radius: [15,]
            ToggleButton:
                text: "จำนวนเหรียญ"
                group: 'admin_tabs'
                state: 'down'
                font_name: app_font
                font_size: '20sp'
                bold: True
                background_normal: ''
                background_down: ''
                background_color: (0,0,0,0)
                color: c_primary if self.state == 'down' else (0.6,0.6,0.6,1)
                on_press: root.current_tab = 'stock'
            ToggleButton:
                text: "ตั้งค่า"
                group: 'admin_tabs'
                font_name: app_font
                font_size: '20sp'
                bold: True
                background_normal: ''
                background_down: ''
                background_color: (0,0,0,0)
                color: c_primary if self.state == 'down' else (0.6,0.6,0.6,1)
                on_press: root.current_tab = 'settings'
            ToggleButton:
                text: "ประวัติ"
                group: 'admin_tabs'
                font_name: app_font
                font_size: '20sp'
                bold: True
                background_normal: ''
                background_down: ''
                background_color: (0,0,0,0)
                color: c_primary if self.state == 'down' else (0.6,0.6,0.6,1)
                on_press: root.current_tab = 'history'
            ToggleButton:
                text: "เวอร์ชั้น"
                group: 'admin_tabs'
                font_name: app_font
                font_size: '20sp'
                bold: True
                background_normal: ''
                background_down: ''
                background_color: (0,0,0,0)
                color: c_primary if self.state == 'down' else (0.6,0.6,0.6,1)
                on_press: root.current_tab = 'update'
        Card:
            id: content_area
            orientation: 'vertical'
            padding: [dp(20), dp(16)]

<WifiScreen>:
    BaseScreen:
    BoxLayout:
        orientation: 'vertical'
        padding: [dp(20), dp(20)]
        spacing: dp(10)
        BoxLayout:
            size_hint_y: None
            height: '60dp'
            Label:
                text: "ตั้งค่า Wi-Fi"
                font_size: '32sp'
                bold: True
                halign: 'left'
                text_size: self.size
            SoftButton:
                text: "สแกน"
                bg_color: c_primary
                size_hint_x: None
                width: '100dp'
                on_release: root.scan_wifi()
            Widget:
                size_hint_x: None
                width: '10dp'
            SoftButton:
                text: "กลับ"
                bg_color: c_red
                size_hint_x: None
                width: '100dp'
                on_release: app.root.current = 'admin_dashboard'
        Label:
            id: status_label
            text: "พร้อมใช้งาน"
            size_hint_y: None
            height: '40dp'
            color: (0.4,0.4,0.4,1)
        RecycleView:
            id: rv_wifi
            viewclass: 'WifiItem'
            RecycleBoxLayout:
                default_size: None, dp(80)
                default_size_hint: 1, None
                size_hint_y: None
                height: self.minimum_height
                orientation: 'vertical'
                spacing: dp(5)

<PasswordPopupContent>:
    orientation: 'vertical'
    padding: dp(15)
    spacing: dp(15)
    Label:
        text: "เชื่อมต่อ: " + root.ssid_name
        size_hint_y: None
        height: '40dp'
        font_size: '24sp'
        color: c_white
        bold: True
    TextInput:
        id: input_pass
        multiline: False
        password: False
        font_size: '32sp'
        size_hint_y: None
        height: '60dp'
        readonly: True
    GridLayout:
        cols: 10
        spacing: dp(8)
        id: keyboard_grid
    BoxLayout:
        size_hint_y: None
        height: '70dp'
        spacing: dp(15)
        SoftButton:
            text: "ยกเลิก"
            bg_color: c_red
            radius: [15]
            font_size: '24sp'
            on_release: root.cancel()
        SoftButton:
            text: "เชื่อมต่อ"
            bg_color: c_green
            radius: [15]
            font_size: '24sp'
            on_release: root.confirm(input_pass.text)
"""


# =============================================================================
# 4. PYTHON LOGIC
# =============================================================================

c_gpio = None


class WelcomeScreen(Screen):
    def on_pre_enter(self, *args):
        app = App.get_running_app()
        if app:
            app.coin_stock = get_live_coin_stock()
            app.coin_ratio = get_coin_ratio()
            app.min_required_coins = get_min_selectable_coins()

    def start_process(self):
        app = App.get_running_app()
        live_stock = get_live_coin_stock()
        if app:
            app.coin_stock = live_stock
            app.min_required_coins = get_min_selectable_coins()
        if live_stock < get_min_selectable_coins():
            return

        if check_internet_connection():
            self.manager.current = 'select_amount'
        else:
            self.manager.get_screen('error').set_error("ไม่สามารถเชื่อมต่ออินเทอร์เน็ตได้")
            self.manager.current = 'error'


class SelectAmountScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._price_buttons = []
        self._stock_bind_uid = None

    def on_pre_enter(self, *args):
        load_config()
        app = App.get_running_app()
        if app:
            app.coin_stock = get_live_coin_stock()
            app.coin_ratio = get_coin_ratio()
            app.min_required_coins = get_min_selectable_coins()
        self._rebuild_price_buttons()
        if app and self._stock_bind_uid is None:
            self._stock_bind_uid = app.fbind('coin_stock', self._on_live_stock_changed)

    def on_enter(self, *args):
        # อัปเดตสถานะซ้ำอีกครั้งหลังจบ Transition เพื่อให้มั่นใจว่าปุ่มถูกล็อคตรงตามเหรียญล่าสุด 100%
        live_stock = get_live_coin_stock()
        app = App.get_running_app()
        if app and int(app.coin_stock) != live_stock:
            app.coin_stock = live_stock
        self._on_live_stock_changed(app, live_stock)

    def on_leave(self, *args):
        app = App.get_running_app()
        if app and self._stock_bind_uid is not None:
            try:
                app.unbind_uid('coin_stock', self._stock_bind_uid)
            except Exception:
                pass
            self._stock_bind_uid = None

    def _is_amount_allowed(self, amount_val, needed_coins, current_stock):
        ratio = get_coin_ratio()
        available_baht = current_stock * ratio
        try:
            amt_num = float(amount_val)
        except Exception:
            return False
        return (needed_coins > 0) and (current_stock >= needed_coins) and (amt_num <= available_baht)

    def _rebuild_price_buttons(self):
        if not self.ids or 'grid_prices' not in self.ids:
            return
        grid = self.ids.grid_prices
        grid.clear_widgets()
        self._price_buttons = []
        current_stock = get_live_coin_stock()
        app = App.get_running_app()
        if app:
            app.coin_stock = current_stock
            app.coin_ratio = get_coin_ratio()

        amounts = APP_CONFIG.get("SELECT_AMOUNT") or Config.SELECT_AMOUNT or []
        for amount in amounts:
            needed_coins = _calculate_coins_from_amount(str(amount))
            btn = SoftButton(font_size='22sp')
            btn.bind(on_release=lambda inst, a=amount: self._on_price_button_tapped(inst, a))
            self._apply_button_stock_state(btn, amount, needed_coins, current_stock)
            grid.add_widget(btn)
            self._price_buttons.append((btn, amount, needed_coins))

    def _on_price_button_tapped(self, btn_instance, amount):
        if getattr(btn_instance, 'locked', False) or getattr(btn_instance, 'disabled', False):
            return
        self.select_amount(amount)

    def _apply_button_stock_state(self, btn, amount, needed_coins, current_stock):
        if self._is_amount_allowed(amount, needed_coins, current_stock):
            btn.text = f"{amount} บาท\n({needed_coins} เหรียญ)"
            btn.bg_color = [0.2, 0.6, 0.85, 1]
            btn.text_color = [1, 1, 1, 1]
            btn.locked = False
            btn.disabled = False
            btn.opacity = 1.0
        else:
            btn.text = f"{amount} บาท\n(เหรียญไม่พอ)"
            btn.bg_color = [0.78, 0.81, 0.85, 1]
            btn.text_color = [0.42, 0.46, 0.52, 1]
            btn.locked = True
            btn.opacity = 0.85

    def _on_live_stock_changed(self, instance, new_stock):
        st = max(0, int(new_stock))
        for btn, amount, needed_coins in self._price_buttons:
            self._apply_button_stock_state(btn, amount, needed_coins, st)
        if st < get_min_selectable_coins() and self.manager and self.manager.current == 'select_amount':
            self.manager.current = 'welcome'

    def select_amount(self, amount):
        current_stock = get_live_coin_stock()
        app = App.get_running_app()
        if app:
            app.coin_stock = current_stock
        needed_coins = _calculate_coins_from_amount(str(amount))

        if not self._is_amount_allowed(amount, needed_coins, current_stock):
            self._rebuild_price_buttons()
            return

        if check_internet_connection():
            payment_screen = self.manager.get_screen('payment')
            payment_screen.set_amount(amount)
            self.manager.current = 'payment'
        else:
            self.manager.get_screen('error').set_error("ไม่สามารถเชื่อมต่ออินเทอร์เน็ตได้")
            self.manager.current = 'error'


class PaymentScreen(Screen):
    amount_to_pay = NumericProperty(0)

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._cancel_event = threading.Event()
        self.countdown_event = None
        self.payment_succeeded = False

    def set_amount(self, amount):
        self.amount_to_pay = amount

    def on_enter(self, *args):
        self._cancel_event.clear()
        self.payment_succeeded = False
        self.ids.qr_image.source = ''
        self.ids.qr_image.opacity = 0
        self.ids.timer_label.text = ""

        live_stock = get_live_coin_stock()
        app = App.get_running_app()
        if app:
            app.coin_stock = live_stock
        needed_coins = _calculate_coins_from_amount(str(self.amount_to_pay))
        available_baht = live_stock * get_coin_ratio()
        if needed_coins <= 0 or live_stock < needed_coins or float(self.amount_to_pay) > available_baht:
            self.fail_transaction(f"ขออภัย เหรียญในตู้ไม่เพียงพอ (เหลือ {live_stock} เหรียญ / {available_baht} บาท)")
            return

        self.ids.status_label.text = "กำลังสร้าง QR Code..."
        threading.Thread(target=self._call_payment_api, daemon=True).start()

    def _call_payment_api(self):
        try:
            params = {
                "amount": self.amount_to_pay,
                "secretKey": Config.API_KEY,
                "username": Config.USERNAME,
                "device": "OD0445560V7002081BQ",
                "type": "tung"
            }
            response = requests.get(Config.PAYMENT_API_BASE, params=params, timeout=10)
            if self._cancel_event.is_set():
                return
            response.raise_for_status()
            data = response.json()
            if data and data.get('qrcode'):
                Clock.schedule_once(lambda dt: self._update_qr_and_start_timers(data.get('image2'), data.get('url_check')))
            else:
                Clock.schedule_once(lambda dt: self.fail_transaction("API Error"))
        except Exception as e:
            if not self._cancel_event.is_set():
                Clock.schedule_once(lambda dt: self.fail_transaction(str(e)))

    def _update_qr_and_start_timers(self, qr_img_url, check_url):
        if self._cancel_event.is_set():
            return
        self.ids.qr_image.source = qr_img_url
        self.ids.qr_image.opacity = 1
        self.ids.status_label.text = "กรุณาสแกน PromptPay"
        self.countdown_time = APP_CONFIG["payment_timeout_seconds"]
        if self.countdown_event:
            self.countdown_event.cancel()
        self.countdown_event = Clock.schedule_interval(self.update_countdown, 1)
        threading.Thread(target=self._check_payment_status_loop, args=(check_url,), daemon=True).start()

    def update_countdown(self, dt):
        self.countdown_time -= 1
        self.ids.timer_label.text = f"เหลือเวลา: {self.countdown_time} วินาที"
        if self.countdown_time <= 0:
            self.cancel_payment()

    def _check_payment_status_loop(self, check_url):
        while not self._cancel_event.is_set() and not self.payment_succeeded:
            try:
                response = requests.get(check_url, timeout=3)
                data = response.json()
                status = data.get('data', {}).get('status')
                if status == "success":
                    self.payment_succeeded = True
                    Clock.schedule_once(lambda dt, d=data: self.payment_successful(d))
                    break
                elif status == "failed":
                    Clock.schedule_once(lambda dt: self.fail_transaction("การชำระเงินล้มเหลว"))
                    break
            except Exception:
                pass
            time.sleep(3)

    def payment_successful(self, transaction_data):
        self._cleanup()

        transaction_details = transaction_data.get('data', {})
        amount_str = transaction_details.get('amount', '0.00')
        coins_to_dispense = _calculate_coins_from_amount(amount_str)

        log_data = {
            "status": "success",
            "amount": amount_str,
            "coins": coins_to_dispense,
            "device_id": Config.SERAIL_ID,
            "message": "ชำระเงินผ่าน Payment สำเร็จ",
            "refId": transaction_details.get('refId', "Payment"),
            "transaction_id": transaction_details.get('ref1', transaction_details.get('refId', "Payment"))
        }
        log_transaction(log_data)

        mqtt_payload = {
            "status": "success",
            "action": "payment",
            "amount": amount_str,
            "coins_to_dispense": coins_to_dispense,
            "coins_dispensed": 0,
            "message": "ชำระเงินผ่าน Payment สำเร็จ",
            "refId": transaction_details.get('refId', "Payment"),
            "coins": coins_to_dispense,
            "device_id": Config.SERAIL_ID,
            "version": APP_VERSION
        }
        publish_mqtt_message(Config.MQTT_TOPIC_PAYMENT_SUCCESS, mqtt_payload)

        app = App.get_running_app()
        app.last_transaction_ref = transaction_details.get('refId', "Payment")
        app.last_transaction_amount = amount_str

        if coins_to_dispense > 0 and c_gpio:
            c_gpio.start_dispensing(coins_to_dispense, transaction_details.get('refId'))
        if c_gpio:
            print(c_gpio.check_status())

        self.manager.current = 'point_prompt'

    def fail_transaction(self, msg):
        self._cleanup()
        self.manager.get_screen('error').set_error(msg)
        self.manager.current = 'error'

    def cancel_payment(self):
        self._cleanup()
        self._cancel_event.set()
        self.manager.current = 'welcome'

    def _cleanup(self):
        if self.countdown_event:
            self.countdown_event.cancel()
            self.countdown_event = None


# ==========================================
# หน้าจอถามเพื่อเก็บคะแนน (Point Collection)
# ==========================================
class PointCollectionPromptScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.timeout_event = None
        self.countdown_time = 15

    def on_enter(self):
        self.countdown_time = 15
        self.ids.timeout_lbl.text = f"ข้ามอัตโนมัติใน {self.countdown_time} วินาที"
        if self.timeout_event:
            self.timeout_event.cancel()
        self.timeout_event = Clock.schedule_interval(self.update_timeout, 1)

    def update_timeout(self, dt):
        self.countdown_time -= 1
        self.ids.timeout_lbl.text = f"ข้ามอัตโนมัติใน {self.countdown_time} วินาที"
        if self.countdown_time <= 0:
            self.skip()

    def on_leave(self):
        if self.timeout_event:
            self.timeout_event.cancel()
            self.timeout_event = None

    def skip(self):
        if self.timeout_event:
            self.timeout_event.cancel()
        self.manager.current = 'success'

    def go_to_phone_input(self):
        if self.timeout_event:
            self.timeout_event.cancel()
        self.manager.current = 'phone_input'


# ==========================================
# หน้าจอกรอกเบอร์โทรศัพท์ (มี API ยิงขอคะแนนหลังบ้าน)
# ==========================================
class PhoneInputScreen(Screen):
    phone_number = StringProperty("")
    display_text = StringProperty("_ _ _ _ _ _ _ _ _ _")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.timeout_event = None
        self.countdown_time = 30

    def on_enter(self):
        self.phone_number = ""
        self.build_keypad()
        self.countdown_time = 30
        if self.timeout_event:
            self.timeout_event.cancel()
        self.timeout_event = Clock.schedule_interval(self.update_timeout, 1)

    def on_phone_number(self, instance, value):
        self.update_display()

    def update_display(self):
        p = self.phone_number
        p_padded = p + "_" * (10 - len(p))
        self.display_text = p_padded

    def update_timeout(self, dt):
        self.countdown_time -= 1
        if self.countdown_time <= 0:
            self.skip()

    def on_leave(self):
        if self.timeout_event:
            self.timeout_event.cancel()
            self.timeout_event = None

    def build_keypad(self):
        grid = self.ids.phone_keypad_grid
        grid.clear_widgets()
        for i in range(1, 10):
            btn = SoftButton(text=str(i), bg_color=[0.2, 0.6, 0.85, 1], font_size='36sp', radius=[15])
            btn.bind(on_release=lambda x, num=str(i): self.add_digit(num))
            grid.add_widget(btn)

        btn_c = SoftButton(text='C', bg_color=[0.9, 0.35, 0.35, 1], font_size='36sp', radius=[15])
        btn_c.bind(on_release=lambda x: self.clear_input())
        grid.add_widget(btn_c)

        btn_0 = SoftButton(text='0', bg_color=[0.2, 0.6, 0.85, 1], font_size='36sp', radius=[15])
        btn_0.bind(on_release=lambda x: self.add_digit('0'))
        grid.add_widget(btn_0)

        btn_del = SoftButton(text='<-', bg_color=[0.9, 0.6, 0.2, 1], font_size='36sp', radius=[15])
        btn_del.bind(on_release=lambda x: self.del_digit())
        grid.add_widget(btn_del)

    def add_digit(self, digit):
        self.countdown_time = 30
        if len(self.phone_number) < 10:
            self.phone_number += digit

    def del_digit(self):
        self.countdown_time = 30
        if len(self.phone_number) > 0:
            self.phone_number = self.phone_number[:-1]

    def clear_input(self):
        self.countdown_time = 30
        self.phone_number = ""

    def submit(self):
        if len(self.phone_number) == 10:
            app = App.get_running_app()
            amount_str = app.last_transaction_amount
            try:
                points_exp = int(float(amount_str))
            except Exception:
                points_exp = 0

            phone_to_send = self.phone_number

            payload_mqtt = {
                "phone": phone_to_send,
                "amount": amount_str,
                "refId": app.last_transaction_ref,
                "timestamp": datetime.now(bangkok_tz).isoformat()
            }
            publish_mqtt_message(Config.MQTT_TOPIC_LOGS + "/points", payload_mqtt)

            self.phone_number = ""

            def _send_api():
                url = "http://45.144.166.198:8000/api/admin/users/topup_by_phone"
                headers = {
                    "Content-Type": "application/json",
                    "x-api-key": "WASHLOVER_IOT_SECRET_2026"
                }
                payload_api = {
                    "phone": phone_to_send,
                    "balance": 0,
                    "points": points_exp,
                    "exp": points_exp,
                    "transaction_type": "ตู้แลกเหรียญ",
                    "details": "เก็บคะแนนผ่านตู้แลกเหรียญ"
                }
                try:
                    response = requests.post(url, json=payload_api, headers=headers, timeout=5)
                    if response.status_code == 200:
                        print("ทำรายการสะสมคะแนนสำเร็จ")
                        Clock.schedule_once(lambda dt: setattr(self.manager, 'current', 'success'))
                    else:
                        print("ไม่พบเบอร์โทรศัพท์กรุณาสมัครสมาชิกผ่านแอป")
                        Clock.schedule_once(lambda dt: self.show_phone_error())
                except Exception as e:
                    print(f"API Error: {e}")
                    Clock.schedule_once(lambda dt: setattr(self.manager, 'current', 'success'))

            threading.Thread(target=_send_api, daemon=True).start()

    def show_phone_error(self):
        theme_color = [0.9, 0.35, 0.35, 1]
        layout = BoxLayout(orientation='vertical', padding=dp(20), spacing=dp(20))
        lbl = Label(
            text="ไม่พบเบอร์โทรศัพท์\nกรุณาสมัครสมาชิกผ่านแอป",
            font_size='24sp',
            bold=True,
            color=theme_color,
            halign='center',
            valign='middle'
        )
        lbl.bind(size=lbl.setter('text_size'))
        layout.add_widget(lbl)

        btn_close = SoftButton(text='ตกลง', bg_color=theme_color, size_hint_y=None, height=dp(60), radius=[15])
        layout.add_widget(btn_close)

        popup = Popup(
            title="แจ้งเตือน",
            title_font=APP_FONT,
            title_size='24sp',
            title_align='center',
            content=layout,
            size_hint=(0.5, 0.4),
            separator_color=theme_color,
            auto_dismiss=False
        )

        def on_close(instance):
            popup.dismiss()
            self.manager.current = 'success'

        btn_close.bind(on_release=on_close)
        popup.open()

    def skip(self):
        self.phone_number = ""
        self.manager.current = 'success'


class SuccessScreen(Screen):
    def on_enter(self):
        icon = self.ids.success_icon
        anim = Animation(size=(dp(220), dp(220)), duration=0.2, t='out_back')
        anim += Animation(size=(dp(180), dp(180)), duration=0.1)
        anim.start(icon)
        Clock.schedule_once(lambda dt: setattr(self.manager, 'current', 'welcome'), 5)


class ErrorScreen(Screen):
    def set_error(self, msg):
        self.ids.error_msg.text = msg


class AdminLoginScreen(Screen):
    pin_text = StringProperty("")

    def on_enter(self):
        self.pin_text = ""
        grid = self.ids.keypad_grid
        grid.clear_widgets()
        for i in range(1, 10):
            btn = CircleButton(text=str(i))
            btn.bind(on_release=lambda x, num=str(i): self.add_pin(num))
            grid.add_widget(btn)
        btn_c = CircleButton(text='C', bg_color=[0.9, 0.35, 0.35, 1])
        btn_c.bind(on_release=lambda x: self.clear_pin())
        grid.add_widget(btn_c)
        btn_0 = CircleButton(text='0')
        btn_0.bind(on_release=lambda x: self.add_pin('0'))
        grid.add_widget(btn_0)
        btn_go = CircleButton(text='>', bg_color=[0.3, 0.75, 0.45, 1])
        btn_go.bind(on_release=lambda x: self.submit_pin())
        grid.add_widget(btn_go)

    def add_pin(self, num):
        if len(self.pin_text) < 6:
            self.pin_text += num

    def clear_pin(self):
        self.pin_text = ""

    def submit_pin(self):
        if self.pin_text == APP_CONFIG["admin_password"]:
            self.manager.current = 'admin_dashboard'
        else:
            self.pin_text = ""


class AdminDashboardScreen(Screen):
    current_tab = StringProperty('stock')
    stock_input = StringProperty("0")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._stock_bind_uid = None

    def on_current_tab(self, instance, value):
        self.load_tab_content(value)

    def on_enter(self):
        self.load_tab_content(self.current_tab)

    def _unbind_stock_observer(self):
        app = App.get_running_app()
        if app and self._stock_bind_uid is not None:
            try:
                app.unbind_uid('coin_stock', self._stock_bind_uid)
            except Exception:
                pass
            self._stock_bind_uid = None

    def load_tab_content(self, tab_name):
        if not self.ids or 'content_area' not in self.ids:
            return

        self._unbind_stock_observer()
        container = self.ids.content_area
        container.clear_widgets()
        app = App.get_running_app()

        if tab_name == 'stock':
            self.stock_input = "0"
            main_layout = BoxLayout(orientation='horizontal', spacing=dp(20))

            left_col = BoxLayout(orientation='vertical', spacing=dp(20), size_hint_x=0.55, padding=[0, dp(10), 0, 0])

            top_box = BoxLayout(orientation='vertical', size_hint_y=None, height=dp(80))
            top_box.add_widget(Label(text="จำนวนเหรียญในเครื่องปัจจุบัน:", font_size='22sp', halign='center', color=[0.4, 0.4, 0.4, 1]))
            stock_val = Label(text=str(app.coin_stock if app else 0), font_size='60sp', bold=True, color=[0.2, 0.6, 0.85, 1])
            if app:
                self._stock_bind_uid = app.fbind('coin_stock', lambda i, v: setattr(stock_val, 'text', str(v)))
            top_box.add_widget(stock_val)
            left_col.add_widget(top_box)

            input_box = BoxLayout(orientation='vertical', size_hint_y=None, height=dp(80))
            input_box.add_widget(Label(text="ระบุจำนวนเหรียญ:", font_size='20sp', halign='center', color=[0.5, 0.5, 0.5, 1]))
            input_label = Label(text=self.stock_input, font_size='48sp', color=[0.2, 0.2, 0.2, 1], bold=True)
            self.bind(stock_input=input_label.setter('text'))
            input_box.add_widget(input_label)
            left_col.add_widget(input_box)

            action_box = BoxLayout(size_hint_y=None, height=dp(65), spacing=dp(10))

            btn_add = SoftButton(text="เพิ่ม (+)", bg_color=[0.3, 0.75, 0.45, 1], font_size='20sp', radius=[15])
            btn_add.bind(on_release=lambda x: self.execute_stock_action('add'))

            btn_set = SoftButton(text="ตั้งค่า (=)", bg_color=[0.2, 0.6, 0.85, 1], font_size='20sp', radius=[15])
            btn_set.bind(on_release=lambda x: self.execute_stock_action('set'))

            btn_clr_stock = SoftButton(text="เคลียร์ (0)", bg_color=[0.9, 0.35, 0.35, 1], font_size='20sp', radius=[15])
            btn_clr_stock.bind(on_release=lambda x: self.execute_stock_action('clear'))

            action_box.add_widget(btn_add)
            action_box.add_widget(btn_set)
            action_box.add_widget(btn_clr_stock)
            left_col.add_widget(action_box)

            left_col.add_widget(Widget())
            main_layout.add_widget(left_col)

            right_col = AnchorLayout(anchor_x='center', anchor_y='center', size_hint_x=0.45, padding=[dp(10), dp(10), dp(10), dp(10)])

            pad_grid = GridLayout(cols=3, spacing=dp(10), size_hint=(1, 0.85))
            for i in range(1, 10):
                btn = SoftButton(text=str(i), bg_color=[0.3, 0.4, 0.5, 1], font_size='36sp', radius=[15])
                btn.bind(on_release=lambda x, n=str(i): self.add_stock_digit(n))
                pad_grid.add_widget(btn)

            btn_c = SoftButton(text='C', bg_color=[0.9, 0.35, 0.35, 1], font_size='36sp', radius=[15])
            btn_c.bind(on_release=lambda x: self.clear_stock_input())
            pad_grid.add_widget(btn_c)

            btn_0 = SoftButton(text='0', bg_color=[0.3, 0.4, 0.5, 1], font_size='36sp', radius=[15])
            btn_0.bind(on_release=lambda x: self.add_stock_digit('0'))
            pad_grid.add_widget(btn_0)

            btn_del = SoftButton(text='-', bg_color=[0.9, 0.6, 0.2, 1], font_size='36sp', radius=[15])
            btn_del.bind(on_release=lambda x: self.del_stock_digit())
            pad_grid.add_widget(btn_del)

            right_col.add_widget(pad_grid)
            main_layout.add_widget(right_col)

            container.add_widget(main_layout)

        elif tab_name == 'settings':
            layout = BoxLayout(orientation='vertical', spacing=dp(10))
            self.amount_editor = SelectAmountEditor()
            layout.add_widget(self.amount_editor)

            btn_save = SoftButton(text='บันทึกยอดเงิน', bg_color=[0.2, 0.6, 0.85, 1], size_hint_y=None, height=dp(60), font_size='20sp')
            btn_save.bind(on_release=lambda x: self.save_settings())

            save_box = BoxLayout(size_hint_y=None, height=dp(100), padding=[dp(20), dp(10), dp(20), dp(10)])
            save_box.add_widget(btn_save)

            layout.add_widget(save_box)
            container.add_widget(layout)

        elif tab_name == 'history':
            self._build_history_tab(container)

        elif tab_name == 'update':
            layout = BoxLayout(orientation='vertical', padding=dp(20), spacing=dp(15))

            self.lbl_current_version = Label(text=f"เวอร์ชันปัจจุบัน: {APP_VERSION}", font_size='24sp', color=[0.4, 0.4, 0.4, 1], size_hint_y=None, height=dp(40))
            self.lbl_latest_version = Label(text="เวอร์ชันล่าสุด: กำลังตรวจสอบ...", font_size='24sp', color=[0.2, 0.6, 0.85, 1], bold=True, size_hint_y=None, height=dp(40))
            self.lbl_update_status = Label(text="", font_size='20sp', color=[0.9, 0.6, 0.2, 1], size_hint_y=None, height=dp(40))

            layout.add_widget(self.lbl_current_version)
            layout.add_widget(self.lbl_latest_version)
            layout.add_widget(self.lbl_update_status)

            btn_layout = BoxLayout(size_hint_y=None, height=dp(70), spacing=dp(20))

            self.btn_check = SoftButton(text="ตรวจสอบอัพเดท", bg_color=[0.2, 0.6, 0.85, 1])
            self.btn_check.bind(on_release=lambda x: self.check_update())

            self.btn_do_update = SoftButton(text="ดาวน์โหลดอัพเดท", bg_color=[0.3, 0.75, 0.45, 1], disabled=True, opacity=0.5)
            self.btn_do_update.bind(on_release=lambda x: self.start_update())

            self.btn_restart = SoftButton(text="รีสตาร์ทระบบ", bg_color=[0.9, 0.35, 0.35, 1], disabled=True, opacity=0.5)
            self.btn_restart.bind(on_release=lambda x: self.reboot_system())

            btn_layout.add_widget(self.btn_check)
            btn_layout.add_widget(self.btn_do_update)
            btn_layout.add_widget(self.btn_restart)

            layout.add_widget(btn_layout)
            layout.add_widget(Widget())
            container.add_widget(layout)

            self.check_update()

    # =========================================================================
    # หน้าประวัติ & ภาพรวมยอดแลกเหรียญ + ปุ่มรีเซ็ตเหรียญ
    # =========================================================================
    def _build_history_tab(self, container):
        app = App.get_running_app()
        current_stock = int(app.coin_stock) if app else 0
        ratio = max(1, int(APP_CONFIG.get("coin_per_baht_ratio", 10)))

        raw_logs = read_transaction_logs()
        summary = summarize_transactions(raw_logs)

        root_box = BoxLayout(orientation='vertical', spacing=dp(10))

        top_bar = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(46), spacing=dp(10))
        lbl_title = Label(
            text=f"ภาพรวมการแลกเหรียญ ({summary['total_records']} รายการ)",
            font_size='22sp',
            bold=True,
            color=[0.1, 0.4, 0.6, 1],
            halign='left',
            valign='middle',
        )
        lbl_title.bind(size=lbl_title.setter('text_size'))
        top_bar.add_widget(lbl_title)

        btn_refresh = SoftButton(
            text="รีเฟรช",
            bg_color=[0.2, 0.6, 0.85, 1],
            size_hint_x=None,
            width=dp(115),
            font_size='18sp',
            radius=[12],
        )
        btn_refresh.bind(on_release=lambda x: self.load_tab_content('history'))

        btn_reset = SoftButton(
            text="รีเซ็ตเหรียญ",
            bg_color=[0.9, 0.35, 0.35, 1],
            size_hint_x=None,
            width=dp(165),
            font_size='18sp',
            radius=[12],
        )
        btn_reset.bind(on_release=lambda x: self.open_reset_coins_popup())

        top_bar.add_widget(btn_refresh)
        top_bar.add_widget(btn_reset)
        root_box.add_widget(top_bar)

        cards_row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(104), spacing=dp(12))

        total_baht = summary['total_baht']
        cash_baht = summary['cash_baht']
        qr_baht = summary['qr_baht']
        baht_str = f"{int(total_baht):,} บาท" if total_baht == int(total_baht) else f"{total_baht:,.2f} บาท"
        cash_str = f"{int(cash_baht):,}" if cash_baht == int(cash_baht) else f"{cash_baht:,.2f}"
        qr_str = f"{int(qr_baht):,}" if qr_baht == int(qr_baht) else f"{qr_baht:,.2f}"

        card_money = StatCard(
            title_text="แลกเหรียญไปทั้งหมด (ยอดเงิน)",
            value_text=baht_str,
            sub_text=f"เงินสด {cash_str} บ.  |  สแกน QR {qr_str} บ.",
            bg_color=[0.91, 0.98, 0.93, 1],
            accent_color=[0.16, 0.62, 0.36, 1],
        )

        if summary['admin_coins'] > 0:
            coins_sub = f"ลูกค้า {summary['customer_coins']:,}  |  แอดมิน {summary['admin_coins']:,} เหรียญ"
        elif summary['shortage_coins'] > 0:
            coins_sub = f"สำเร็จ {summary['success_count']} รายการ  |  ค้างจ่าย {summary['shortage_coins']} เหรียญ"
        else:
            coins_sub = f"ทำรายการสำเร็จ {summary['success_count']} รายการ"

        card_coins = StatCard(
            title_text="จ่ายเหรียญไปทั้งหมด",
            value_text=f"{summary['total_coins']:,} เหรียญ",
            sub_text=coins_sub,
            bg_color=[0.91, 0.95, 0.99, 1],
            accent_color=[0.15, 0.52, 0.82, 1],
        )

        stock_accent = [0.88, 0.50, 0.12, 1] if current_stock > 0 else [0.88, 0.30, 0.30, 1]
        stock_bg = [0.99, 0.95, 0.89, 1] if current_stock > 0 else [0.99, 0.91, 0.91, 1]
        card_stock = StatCard(
            title_text="เหรียญคงเหลือในตู้ปัจจุบัน",
            value_text=f"{current_stock:,} เหรียญ",
            sub_text=f"มูลค่าคงเหลือ {current_stock * ratio:,} บาท",
            bg_color=stock_bg,
            accent_color=stock_accent,
        )

        if app:
            def _on_live_stock_change(inst, val):
                st = int(val)
                card_stock.value_text = f"{st:,} เหรียญ"
                card_stock.sub_text = f"มูลค่าคงเหลือ {st * ratio:,} บาท"
                card_stock.accent_color = [0.88, 0.50, 0.12, 1] if st > 0 else [0.88, 0.30, 0.30, 1]
                card_stock.bg_color = [0.99, 0.95, 0.89, 1] if st > 0 else [0.99, 0.91, 0.91, 1]

            self._stock_bind_uid = app.fbind('coin_stock', _on_live_stock_change)

        cards_row.add_widget(card_money)
        cards_row.add_widget(card_coins)
        cards_row.add_widget(card_stock)
        root_box.add_widget(cards_row)

        header_row = BoxLayout(
            orientation='horizontal',
            size_hint_y=None,
            height=dp(32),
            padding=[dp(12), 0],
            spacing=dp(8),
        )
        with header_row.canvas.before:
            Color(0.92, 0.95, 0.98, 1)
            hdr_rect = RoundedRectangle(pos=header_row.pos, size=header_row.size, radius=[8])
        header_row.bind(
            pos=lambda inst, val: setattr(hdr_rect, 'pos', val),
            size=lambda inst, val: setattr(hdr_rect, 'size', val),
        )

        columns = [
            ("วัน-เวลา", 0.27, 'left'),
            ("ช่องทาง", 0.16, 'center'),
            ("สถานะ / รายละเอียด", 0.25, 'left'),
            ("ยอดเงิน", 0.16, 'right'),
            ("เหรียญที่จ่าย", 0.16, 'right'),
        ]
        for col_title, hint_x, align in columns:
            lbl = Label(
                text=col_title,
                size_hint_x=hint_x,
                font_size='15sp',
                bold=True,
                color=[0.30, 0.38, 0.48, 1],
                halign=align,
                valign='middle',
            )
            lbl.bind(size=lbl.setter('text_size'))
            header_row.add_widget(lbl)

        root_box.add_widget(header_row)

        if summary['rows']:
            rv = RecycleView(viewclass='HistoryItem', size_hint=(1, 1), do_scroll_x=False)
            rb = RecycleBoxLayout(
                default_size=(None, dp(52)),
                default_size_hint=(1, None),
                size_hint_y=None,
                orientation='vertical',
                spacing=dp(4),
            )
            rb.bind(minimum_height=rb.setter('height'))
            rv.add_widget(rb)
            rv.data = summary['rows']
            root_box.add_widget(rv)
        else:
            empty_box = AnchorLayout(anchor_x='center', anchor_y='center', size_hint=(1, 1))
            empty_lbl = Label(
                text="ยังไม่มีประวัติการแลกเหรียญในรอบนี้",
                font_size='22sp',
                bold=True,
                color=[0.55, 0.60, 0.66, 1],
            )
            empty_box.add_widget(empty_lbl)
            root_box.add_widget(empty_box)

        container.add_widget(root_box)

    def open_reset_coins_popup(self):
        app = App.get_running_app()
        current_stock = int(app.coin_stock) if app else 0

        content = BoxLayout(orientation='vertical', padding=dp(20), spacing=dp(14))

        desc = Label(
            text=(
                f"เลือกรูปแบบการรีเซ็ตข้อมูลเหรียญ\n"
                f"(เหรียญคงเหลือในตู้ปัจจุบัน: {current_stock:,} เหรียญ)"
            ),
            font_size='21sp',
            bold=True,
            color=[1, 1, 1, 1],
            halign='center',
            valign='middle',
            size_hint_y=None,
            height=dp(70),
        )
        desc.bind(size=desc.setter('text_size'))
        content.add_widget(desc)

        btn_reset_history = SoftButton(
            text=f"รีเซ็ตยอดแลกสะสม (คงเหรียญในตู้ {current_stock:,} เหรียญ)",
            bg_color=[0.92, 0.55, 0.15, 1],
            size_hint_y=None,
            height=dp(64),
            font_size='20sp',
            radius=[15],
        )

        btn_reset_all = SoftButton(
            text="รีเซ็ตยอดสะสม + เคลียร์เหรียญในตู้เป็น 0",
            bg_color=[0.90, 0.32, 0.32, 1],
            size_hint_y=None,
            height=dp(64),
            font_size='20sp',
            radius=[15],
        )

        btn_cancel = SoftButton(
            text="ยกเลิก",
            bg_color=[0.50, 0.54, 0.58, 1],
            size_hint_y=None,
            height=dp(56),
            font_size='20sp',
            radius=[15],
        )

        popup = Popup(
            title="ยืนยันการรีเซ็ตเหรียญ",
            title_font=APP_FONT,
            title_size='24sp',
            title_align='center',
            content=content,
            size_hint=(0.68, 0.62),
            separator_color=[0.9, 0.35, 0.35, 1],
            auto_dismiss=False,
        )

        def _do_history_only(inst):
            popup.dismiss()
            self.execute_history_and_coin_reset(clear_stock=False)

        def _do_reset_all(inst):
            popup.dismiss()
            self.execute_history_and_coin_reset(clear_stock=True)

        btn_reset_history.bind(on_release=_do_history_only)
        btn_reset_all.bind(on_release=_do_reset_all)
        btn_cancel.bind(on_release=popup.dismiss)

        content.add_widget(btn_reset_history)
        content.add_widget(btn_reset_all)
        content.add_widget(btn_cancel)
        popup.open()

    def execute_history_and_coin_reset(self, clear_stock=False):
        app = App.get_running_app()
        if app:
            app.is_updating_stock = True

        try:
            clear_transaction_logs()

            global c_gpio
            if clear_stock:
                if app:
                    app.coin_stock = 0
                save_coin_state(raise_error=True, reset_counters=True)
                if c_gpio:
                    if hasattr(c_gpio, 'set_coin_stock'):
                        c_gpio.set_coin_stock(0)
                    else:
                        if hasattr(c_gpio, 'COIN_CONFIG'):
                            c_gpio.COIN_CONFIG['coin_stock'] = 0
                        if hasattr(c_gpio, 'RUN_STATUS'):
                            c_gpio.RUN_STATUS['coin_stock'] = 0
                    if hasattr(c_gpio, '_reset_counters'):
                        c_gpio._reset_counters()
                    elif hasattr(c_gpio, 'save_coin_config'):
                        c_gpio.save_coin_config()

                publish_mqtt_message(
                    Config.MQTT_TOPIC_COMMAND,
                    {
                        "by": "Admin",
                        "type": "coin_stock",
                        "command": "coin_stock",
                        "action": "clear",
                        "val": 0,
                        "value": 0,
                        "message": "ตั้งค่าเหรียญหน้าตู้",
                    },
                )
            else:
                save_coin_state(raise_error=True, reset_counters=True)
                if c_gpio:
                    if hasattr(c_gpio, '_reset_counters'):
                        c_gpio._reset_counters()
                    elif hasattr(c_gpio, 'COIN_CONFIG'):
                        c_gpio.COIN_CONFIG['error'] = 0
                        c_gpio.COIN_CONFIG['current_credit'] = 0.0
                        c_gpio.COIN_CONFIG['bill_pulse_count'] = 0
                        c_gpio.COIN_CONFIG['coins_dispensed_count'] = 0
                        if hasattr(c_gpio, 'save_coin_config'):
                            c_gpio.save_coin_config()

                current_st = int(app.coin_stock) if app else 0
                publish_mqtt_message(
                    Config.MQTT_TOPIC_RESPONSE,
                    {
                        "status": "success",
                        "type": "reset",
                        "coin_stock": current_st,
                        "message": "รีเซ็ตข้อมูลยอดสะสมหน้าตู้",
                    },
                )

            if self.current_tab == 'history':
                self.load_tab_content('history')

            if clear_stock:
                self.show_alert("สำเร็จ", "รีเซ็ตยอดประวัติและเคลียร์เหรียญในตู้เป็น 0 แล้ว!")
            else:
                st_now = int(app.coin_stock) if app else 0
                self.show_alert("สำเร็จ", f"รีเซ็ตยอดแลกสะสมแล้ว (คงเหลือ {st_now:,} เหรียญ)")

        except Exception as e:
            self.show_alert("ข้อผิดพลาด", f"ไม่สามารถรีเซ็ตข้อมูลได้:\n{e}", is_error=True)
        finally:
            if app:
                Clock.schedule_once(lambda dt: setattr(app, 'is_updating_stock', False), 1.5)

    def check_update(self):
        self.lbl_latest_version.text = "เวอร์ชันล่าสุด: กำลังตรวจสอบ..."
        self.lbl_update_status.text = ""
        threading.Thread(target=self._thread_check_update, daemon=True).start()

    def _thread_check_update(self):
        try:
            res = requests.get("http://141.98.19.190:4000/api/coin_machine_hybrid", timeout=5)
            res.raise_for_status()
            data = res.json()
            self.latest_api_data = data
            latest_ver = data.get("version", "Unknown")
            Clock.schedule_once(lambda dt: self._update_version_ui(latest_ver))
        except Exception:
            Clock.schedule_once(lambda dt: setattr(self.lbl_latest_version, 'text', "ข้อผิดพลาด: ไม่สามารถเชื่อมต่อ API ได้"))

    def _update_version_ui(self, latest_ver):
        self.lbl_latest_version.text = f"เวอร์ชันล่าสุด: {latest_ver}"
        if latest_ver != APP_VERSION and latest_ver != "Unknown":
            self.btn_do_update.disabled = False
            self.btn_do_update.opacity = 1
            self.lbl_update_status.text = "มีอัพเดทใหม่! กดปุ่มดาวน์โหลดเพื่อติดตั้ง"
            self.lbl_update_status.color = [0.2, 0.6, 0.85, 1]
        else:
            self.btn_do_update.disabled = True
            self.btn_do_update.opacity = 0.5
            self.lbl_update_status.text = "ระบบของคุณเป็นเวอร์ชันล่าสุดแล้ว"
            self.lbl_update_status.color = [0.3, 0.75, 0.45, 1]

    def start_update(self):
        if hasattr(self, 'latest_api_data'):
            self.btn_do_update.disabled = True
            self.btn_do_update.opacity = 0.5
            self.btn_check.disabled = True
            self.btn_check.opacity = 0.5
            self.lbl_update_status.color = [0.9, 0.6, 0.2, 1]
            self.lbl_update_status.text = "กำลังดาวน์โหลดไฟล์... กรุณาอย่าปิดเครื่อง!"
            threading.Thread(target=self._thread_do_update, args=(self.latest_api_data,), daemon=True).start()

    def _thread_do_update(self, api_data):
        files_to_download = api_data.get("data", [])
        total = len(files_to_download)
        success_count = 0

        for i, item in enumerate(files_to_download):
            try:
                file_url = item.get("url")
                file_path = item.get("path")
                file_name = item.get("file")

                if not file_url or not file_path or not file_name:
                    continue

                if not os.path.exists(file_path):
                    os.makedirs(file_path, exist_ok=True)

                full_path = os.path.join(file_path, file_name)

                Clock.schedule_once(lambda dt, f=file_name, c=i + 1, t=total: setattr(self.lbl_update_status, 'text', f"ดาวน์โหลด ({c}/{t}): {f}"))

                res = requests.get(file_url, timeout=15)
                res.raise_for_status()

                with open(full_path, 'wb') as f:
                    f.write(res.content)

                success_count += 1
            except Exception as e:
                print(f"[Update] Error downloading {item.get('file')}: {e}")

        Clock.schedule_once(lambda dt: self._update_finished(success_count, total))

    def _update_finished(self, success_count, total):
        self.btn_check.disabled = False
        self.btn_check.opacity = 1

        if success_count == total and total > 0:
            self.lbl_update_status.text = f"อัพเดทสำเร็จ ({success_count}/{total} ไฟล์)! กรุณากดปุ่มรีสตาร์ท"
            self.lbl_update_status.color = [0.3, 0.75, 0.45, 1]
            self.btn_restart.disabled = False
            self.btn_restart.opacity = 1
        else:
            self.lbl_update_status.text = f"ดาวน์โหลดไม่สมบูรณ์ ({success_count}/{total} ไฟล์) โปรดลองใหม่อีกครั้ง"
            self.lbl_update_status.color = [0.9, 0.35, 0.35, 1]
            self.btn_do_update.disabled = False
            self.btn_do_update.opacity = 1

    def reboot_system(self):
        if hasattr(self, 'lbl_update_status'):
            self.lbl_update_status.text = "กำลังรีสตาร์ทระบบ..."
        threading.Thread(target=trigger_system_reboot, daemon=True).start()

    def add_stock_digit(self, digit):
        if self.stock_input == "0":
            self.stock_input = digit
        else:
            self.stock_input += digit

    def clear_stock_input(self):
        self.stock_input = "0"

    def del_stock_digit(self):
        if len(self.stock_input) > 1:
            self.stock_input = self.stock_input[:-1]
        else:
            self.stock_input = "0"

    def execute_stock_action(self, action):
        app = App.get_running_app()
        app.is_updating_stock = True

        try:
            val = int(self.stock_input)
        except Exception:
            val = 0

        if action == 'add':
            app.coin_stock = max(0, int(app.coin_stock) + val)
        elif action == 'set':
            app.coin_stock = max(0, val)
        elif action == 'clear':
            app.coin_stock = 0

        self.stock_input = "0"

        try:
            save_coin_state(raise_error=True)
        except PermissionError:
            try:
                run_sudo_command(["chmod", "-R", "777", APP_BASE_PATH], timeout=10)
                save_coin_state(raise_error=True)
            except Exception as e:
                if hasattr(self, 'show_alert'):
                    self.show_alert("เซฟไฟล์ไม่เข้า!", f"ไม่สามารถปลดล็อคสิทธิ์ไฟล์อัตโนมัติได้\nError: {e}", is_error=True)
                Clock.schedule_once(lambda dt: setattr(app, 'is_updating_stock', False), 1.5)
                return
        except Exception as e:
            if hasattr(self, 'show_alert'):
                self.show_alert("เซฟไฟล์ไม่เข้า!", f"เกิดข้อผิดพลาดในการบันทึกไฟล์\nError: {e}", is_error=True)
            Clock.schedule_once(lambda dt: setattr(app, 'is_updating_stock', False), 1.5)
            return

        global c_gpio
        if c_gpio:
            if hasattr(c_gpio, 'set_coin_stock'):
                c_gpio.set_coin_stock(app.coin_stock)
            else:
                if hasattr(c_gpio, 'COIN_CONFIG'):
                    c_gpio.COIN_CONFIG['coin_stock'] = app.coin_stock
                if hasattr(c_gpio, 'RUN_STATUS'):
                    c_gpio.RUN_STATUS['coin_stock'] = app.coin_stock
                if hasattr(c_gpio, 'save_coin_config'):
                    c_gpio.save_coin_config()

        Clock.schedule_once(lambda dt: setattr(app, 'is_updating_stock', False), 1.5)

        mqtt_payload = {
            "by": "Admin",
            "type": "coin_stock",
            "command": "coin_stock",
            "action": action,
            "val": val,
            "value": app.coin_stock,
            "message": "ตั้งค่าเหรียญหน้าตู้"
        }
        publish_mqtt_message(Config.MQTT_TOPIC_COMMAND, mqtt_payload)

        if hasattr(self, 'show_alert'):
            self.show_alert("สำเร็จ", f"อัปเดตสต็อกเหรียญเป็น {app.coin_stock} แล้ว!")

    def show_alert(self, title, message, is_error=False):
        theme_color = [0.9, 0.35, 0.35, 1] if is_error else [0.3, 0.75, 0.45, 1]
        layout = BoxLayout(orientation='vertical', padding=dp(20), spacing=dp(20))
        lbl = Label(text=message, font_size='22sp', bold=True, color=theme_color, halign='center', valign='middle')
        lbl.bind(size=lbl.setter('text_size'))
        layout.add_widget(lbl)
        btn_close = SoftButton(text='ตกลง', bg_color=theme_color, size_hint_y=None, height=dp(60), radius=[15])
        layout.add_widget(btn_close)
        popup = Popup(
            title=title,
            title_font=APP_FONT,
            title_size='24sp',
            title_align='center',
            content=layout,
            size_hint=(0.55, 0.42),
            separator_color=theme_color
        )
        btn_close.bind(on_release=popup.dismiss)
        popup.open()

    def save_settings(self):
        try:
            if hasattr(self, 'amount_editor'):
                updated_amounts = self.amount_editor.get_amounts_data()
                if updated_amounts:
                    APP_CONFIG["SELECT_AMOUNT"] = updated_amounts
                    Config.SELECT_AMOUNT = updated_amounts

            save_system_config()
            self.show_alert("สำเร็จ", "บันทึกยอดเงินเรียบร้อยแล้ว!")
        except Exception as e:
            self.show_alert("ข้อผิดพลาด", f"การบันทึกล้มเหลว:\n{e}", is_error=True)

    def test_dispense(self, amount):
        coins = _calculate_coins_from_amount(str(amount))
        if coins > 0 and c_gpio:
            c_gpio.start_dispensing(coins, "Workplace")

    def shutdown_system(self):
        App.get_running_app().stop()


class PasswordPopupContent(BoxLayout):
    ssid_name = StringProperty("")

    def __init__(self, ssid, confirm_callback, cancel_callback, **kwargs):
        super().__init__(**kwargs)
        self.ssid_name = ssid
        self.confirm_callback = confirm_callback
        self.cancel_callback = cancel_callback
        self.build_keyboard()

    def build_keyboard(self):
        chars = "1234567890qwertyuiopasdfghjklzxcvbnm@_+-"
        grid = self.ids.keyboard_grid
        grid.clear_widgets()

        for char in chars:
            btn = SoftButton(text=char, font_size='24sp', bg_color=[0.3, 0.4, 0.5, 1], radius=[10])
            btn.bind(on_release=lambda x: self.add_char(x.text))
            grid.add_widget(btn)

        btn_del = SoftButton(text="<-", font_size='24sp', bg_color=[0.9, 0.35, 0.35, 1], radius=[10])
        btn_del.bind(on_release=lambda x: self.del_char())
        grid.add_widget(btn_del)

        btn_upper = SoftButton(text="Shift", font_size='20sp', bg_color=[0.2, 0.6, 0.85, 1], radius=[10])
        btn_upper.bind(on_release=lambda x: self.toggle_upper(x))
        grid.add_widget(btn_upper)

    def add_char(self, char):
        self.ids.input_pass.text += char

    def del_char(self):
        self.ids.input_pass.text = self.ids.input_pass.text[:-1]

    def toggle_upper(self, btn):
        grid = self.ids.keyboard_grid
        is_upper = False

        for child in grid.children:
            if len(child.text) == 1 and child.text.isalpha():
                if child.text.islower():
                    child.text = child.text.upper()
                    is_upper = True
                else:
                    child.text = child.text.lower()
                    is_upper = False

        if is_upper:
            btn.bg_color = [0.4, 0.75, 1.0, 1]
        else:
            btn.bg_color = [0.2, 0.6, 0.85, 1]

    def confirm(self, password):
        self.confirm_callback(self.ssid_name, password)

    def cancel(self):
        self.cancel_callback()


class WifiScreen(Screen):
    def on_enter(self):
        self.scan_wifi()

    def scan_wifi(self):
        self.ids.status_label.text = "กำลังสแกน..."
        self.ids.rv_wifi.data = []
        threading.Thread(target=self._scan_thread, daemon=True).start()

    def _scan_thread(self):
        try:
            result = run_sudo_command(["nmcli", "-t", "-f", "SSID,SIGNAL", "dev", "wifi", "list", "--rescan", "yes"], timeout=25)

            if result.returncode != 0:
                Clock.schedule_once(lambda dt: self.update_status(f"Scan Fail: {result.stderr}"))
                return

            lines = result.stdout.strip().split('\n')
            wifi_list = []
            seen = set()

            for line in lines:
                if not line.strip():
                    continue
                parts = line.rsplit(':', 1)
                if len(parts) < 2:
                    continue

                ssid = parts[0].replace('\\:', ':')
                signal = parts[1]

                if not ssid:
                    continue
                if ssid not in seen:
                    seen.add(ssid)
                    wifi_list.append({'ssid': ssid, 'signal': signal})

            wifi_list.sort(key=lambda x: int(x['signal']) if x['signal'].isdigit() else 0, reverse=True)
            Clock.schedule_once(lambda dt: self.update_list(wifi_list))
        except Exception as e:
            Clock.schedule_once(lambda dt: self.update_status(f"Error: {e}"))

    def update_list(self, wifi_list):
        self.ids.rv_wifi.data = wifi_list
        self.ids.status_label.text = f"พบ {len(wifi_list)} เครือข่าย"

    def update_status(self, text):
        self.ids.status_label.text = text

    def prompt_password(self, ssid):
        content = PasswordPopupContent(ssid, self.connect_wifi, self.dismiss_popup)
        self.popup = Popup(
            title="ใส่รหัสผ่าน Wi-Fi",
            title_font=APP_FONT,
            content=content,
            size_hint=(0.8, 0.8),
            auto_dismiss=False
        )
        self.popup.open()

    def dismiss_popup(self):
        if hasattr(self, 'popup'):
            self.popup.dismiss()

    def connect_wifi(self, ssid, password):
        self.dismiss_popup()
        self.ids.status_label.text = f"กำลังเชื่อมต่อ {ssid}..."
        threading.Thread(target=self._connect_thread, args=(ssid, password), daemon=True).start()

    def _connect_thread(self, ssid, password):
        try:
            result = run_sudo_command(["nmcli", "dev", "wifi", "connect", ssid, "password", password], timeout=60)

            if result.returncode == 0:
                Clock.schedule_once(lambda dt: self.update_status(f"เชื่อมต่อ {ssid} สำเร็จ!"))
                time.sleep(2)
                if check_internet_connection():
                    Clock.schedule_once(lambda dt: self.update_status("Internet OK"))
                else:
                    Clock.schedule_once(lambda dt: self.update_status("เชื่อมต่อแล้ว แต่ไม่มีเน็ต"))
            else:
                err = result.stderr.strip()
                msg = "รหัสผ่านผิด" if "Secrets were required" in err else "เชื่อมต่อไม่ได้"
                Clock.schedule_once(lambda dt: self.update_status(f"{msg} ({err[:20]}...)"))
        except Exception as e:
            Clock.schedule_once(lambda dt: self.update_status(f"Error: {str(e)}"))


class CoinMachineApp(App):
    SERAIL_ID = StringProperty(Config.SERAIL_ID)
    config = APP_CONFIG
    coin_stock = NumericProperty(0)
    coin_ratio = NumericProperty(10)
    min_required_coins = NumericProperty(2)
    GET_IP = StringProperty(get_ip())
    APP_VERSION = StringProperty(APP_VERSION)

    last_transaction_ref = StringProperty("")
    last_transaction_amount = StringProperty("")

    is_updating_stock = BooleanProperty(False)

    def build(self):
        load_config()
        self.min_required_coins = get_min_selectable_coins()
        global mqtt_client, c_gpio
        mqtt_client = setup_mqtt()
        if mqtt_client:
            mqtt_client.loop_start()

        c_gpio = coin_dispenser.CoinDispenserManager()
        self.coin_stock = get_live_coin_stock()
        self.coin_ratio = get_coin_ratio()
        self.min_required_coins = get_min_selectable_coins()

        from kivy.metrics import Metrics
        from kivy.core.window import Window

        def adjust_scale(instance, width, height):
            target_w, target_h = 1024.0, 600.0
            if width > 0 and height > 0:
                scale = min(width / target_w, height / target_h)
                Metrics.density = scale

        Window.bind(on_resize=adjust_scale)
        adjust_scale(Window, Window.width, Window.height)

        Builder.load_string(KV_CODE)
        sm = ScreenManager(transition=FadeTransition(duration=0.2))
        sm.add_widget(WelcomeScreen(name='welcome'))
        sm.add_widget(SelectAmountScreen(name='select_amount'))
        sm.add_widget(PaymentScreen(name='payment'))
        sm.add_widget(PointCollectionPromptScreen(name='point_prompt'))
        sm.add_widget(PhoneInputScreen(name='phone_input'))
        sm.add_widget(SuccessScreen(name='success'))
        sm.add_widget(ErrorScreen(name='error'))
        sm.add_widget(AdminLoginScreen(name='admin_login'))
        sm.add_widget(AdminDashboardScreen(name='admin_dashboard'))
        sm.add_widget(WifiScreen(name='wifi_settings'))

        Clock.schedule_interval(self.sync_stock_from_file, 1)

        return sm

    def sync_stock_from_file(self, dt):
        if self.is_updating_stock:
            return

        try:
            self.coin_stock = get_live_coin_stock()
            self.coin_ratio = get_coin_ratio()
        except Exception:
            pass

    def logout(self):
        self.root.current = 'welcome'

    def on_stop(self):
        if mqtt_client:
            try:
                mqtt_client.loop_stop()
                mqtt_client.disconnect()
            except Exception:
                pass
        if c_gpio:
            if hasattr(c_gpio, 'shutdown'):
                c_gpio.shutdown()
            else:
                c_gpio.set_relay_state(False)
                if c_gpio.display:
                    c_gpio.display.clear()

        if APP_CONFIG.get("auto_reboot", False):
            time.sleep(3)


if __name__ == '__main__':
    try:
        print("Starting Application")
        CoinMachineApp().run()
    except KeyboardInterrupt:
        print("Close By App")
    except Exception as e:
        print(f"Critical Error: {e}")
    finally:
        if c_gpio:
            try:
                if hasattr(c_gpio, 'shutdown'):
                    c_gpio.shutdown()
                else:
                    c_gpio.set_relay_state(False)
                    if c_gpio.display:
                        c_gpio.display.clear()
            except Exception:
                pass

        print('Application has closed.')
        if APP_CONFIG.get("auto_reboot", False) is True:
            time.sleep(3)
            trigger_system_reboot()
