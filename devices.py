#!/usr/bin/env python3
"""
devices.py - Accessory implementations that read sensors and publish readings to Redis.

This module updates:
- Redis hash "thermos:temps" with room -> temperature_F
- Redis hash "thermos:humidities" with room -> relative_humidity
- Redis hash "thermos:last_seen" with room -> epoch_seconds
and updates HomeKit CurrentTemperature (C) and CurrentRelativeHumidity.
"""
import json
import time
import logging
import requests

from datetime import datetime
from RPi import GPIO
from pyhap.accessory import Accessory
from pyhap.const import CATEGORY_THERMOSTAT, CATEGORY_SENSOR
from w1thermsensor import W1ThermSensor, NoSensorFoundError

import redis

try:
    import board
    import adafruit_dht
except ImportError:
    board = None
    adafruit_dht = None

LOG = logging.getLogger("devices")
LOG.setLevel(logging.INFO)

# Load redis config
try:
    with open("config/config.json") as f:
        _cfg = json.load(f)
    _ctrl = _cfg.get("controller", {})
    REDIS_HOST = _ctrl.get("redis_host", "localhost")
    REDIS_PORT = _ctrl.get("redis_port", 6379)
except Exception:
    REDIS_HOST = "localhost"
    REDIS_PORT = 6379

R = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)

LAST_POWER_CYCLE_TIME = 0

def power_cycle_sensors(power_pin):
    """Power cycle 1-wire sensors by pulling the VCC control pin LOW, then HIGH."""
    global LAST_POWER_CYCLE_TIME
    now = time.time()
    if now - LAST_POWER_CYCLE_TIME < 300:  # 5-minute rate limit
        LOG.info("1-Wire power cycle requested, but skipped due to rate-limit")
        return
    LOG.warning("Power cycling 1-wire sensors on BCM GPIO %s", power_pin)
    try:
        if GPIO.getmode() is None:
            GPIO.setmode(GPIO.BCM)
        GPIO.setup(power_pin, GPIO.OUT)
        GPIO.output(power_pin, GPIO.LOW)
        time.sleep(1.5)
        GPIO.output(power_pin, GPIO.HIGH)
        LAST_POWER_CYCLE_TIME = now
        LOG.info("1-Wire power cycle completed successfully")
    except Exception as e:
        LOG.error("Failed to power cycle 1-wire sensors: %s", e)


class Thermostat(Accessory):
    category = CATEGORY_THERMOSTAT

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # HomeKit service (C)
        service = self.add_preload_service("Thermostat")
        self.current_temp = service.get_characteristic("CurrentTemperature")
        self.target_temp = service.get_characteristic("TargetTemperature")
        self.target_state = service.get_characteristic("TargetHeatingCoolingState")
        service.configure_char("TemperatureDisplayUnits", value=1)

        # Set HomeKit Callbacks
        self.target_temp.setter_callback = self.target_temp_changed
        self.target_state.setter_callback = self.target_state_changed

        # Load zone config (expects temp_id present)
        with open("config/config.json") as f:
            cfg = json.load(f)

        if self.display_name not in cfg:
            raise RuntimeError(f"No config entry for {self.display_name}")

        zone_cfg = cfg[self.display_name]
        self.temp_id = zone_cfg.get("temp_id")
        if not self.temp_id:
            raise RuntimeError(f"No temp_id for zone {self.display_name}")

        self.extra_sensor = zone_cfg.get("extra_sensor")  # optional http fallback

        ctrl = cfg.get("controller", {})
        self.sensor_power_pin = ctrl.get("sensor_power_pin", 22)

        # Initialize Redis placeholders and sync HomeKit targets
        try:
            R.hset("thermos:temps", self.display_name, "0")
            R.hset("thermos:last_seen", self.display_name, "0")

            state = R.get(self.display_name)
            if state:
                obj = json.loads(state)
            else:
                obj = {}
            
            # Default HomeKit target values if not present
            if "target_temp" not in obj:
                obj["target_temp"] = 21.1  # ~70F in Celsius
            if "target_state" not in obj:
                obj["target_state"] = 0  # Off
            
            R.set(self.display_name, json.dumps(obj))
            self.target_temp.set_value(obj["target_temp"])
            self.target_state.set_value(obj["target_state"])
        except Exception:
            LOG.exception("Failed to initialize state in Redis/HomeKit for %s", self.display_name)

    def current_temp_changed(self, value):
        LOG.info("%s: HomeKit current temp changed: %s", self.display_name, value)

    def target_temp_changed(self, value):
        # Store to zone key in redis to preserve HomeKit-set targets
        try:
            state = R.get(self.display_name)
            if state:
                obj = json.loads(state)
            else:
                obj = {}
            obj["target_temp"] = value
            R.set(self.display_name, json.dumps(obj))
            LOG.info("%s: Target temp updated in Redis: %.2fC", self.display_name, value)
        except Exception:
            LOG.exception("Failed storing target_temp for %s", self.display_name)

    def target_state_changed(self, value):
        # Store to zone key in redis to preserve HomeKit-set state
        try:
            state = R.get(self.display_name)
            if state:
                obj = json.loads(state)
            else:
                obj = {}
            obj["target_state"] = value
            R.set(self.display_name, json.dumps(obj))
            LOG.info("%s: Target state updated in Redis: %s", self.display_name, value)
        except Exception:
            LOG.exception("Failed storing target_state for %s", self.display_name)

    @Accessory.run_at_interval(3)
    async def run(self):
        """Read the local sensor (or extra_sensor HTTP endpoint); update HomeKit (C), Redis (F)"""
        try:
            temp_c = None
            if self.extra_sensor:
                try:
                    resp = requests.get(self.extra_sensor, timeout=3)
                    resp.raise_for_status()
                    temp_c = float(resp.json().get("temp_c"))
                except Exception:
                    LOG.warning("%s: extra_sensor http read failed; falling back to local", self.display_name)

            if temp_c is None:
                temp_c = self._read_local_sensor()

            # update HomeKit (C)
            try:
                self.current_temp.set_value(temp_c)
            except Exception:
                LOG.exception("Failed updating HomeKit temp for %s", self.display_name)

            temp_f = round(temp_c * 9.0/5.0 + 32, 2)
            ts = time.time()

            # update Redis
            try:
                R.hset("thermos:temps", self.display_name, f"{temp_f}")
                R.hset("thermos:last_seen", self.display_name, f"{ts}")
            except Exception:
                LOG.exception("Failed writing redis temps for %s", self.display_name)

            LOG.info("%s: read %.2fF", self.display_name, temp_f)

        except Exception as e:
            LOG.error("%s: Sensor read error: %s", self.display_name, e)

    def _read_local_sensor(self):
        """Prefer w1thermsensor; fallback to sysfs file read if needed."""
        temp_c = None
        # Try w1thermsensor enumeration
        try:
            for s in W1ThermSensor.get_available_sensors():
                if s.id == self.temp_id:
                    temp_c = s.get_temperature()
                    break
        except Exception:
            pass

        if temp_c is None:
            # sysfs fallback
            path = f"/sys/bus/w1/devices/{self.temp_id}/w1_slave"
            try:
                with open(path, "r") as f:
                    lines = f.readlines()
                if "YES" in lines[0]:
                    raw = lines[1].split("t=")[1].strip()
                    temp_c = float(raw) / 1000.0
            except Exception as e:
                LOG.warning("%s: sysfs fallback read failed: %s", self.display_name, e)

        # Basic range sanity check (-40C to 110C)
        if temp_c is None or temp_c < -40.0 or temp_c > 110.0:
            power_cycle_sensors(self.sensor_power_pin)
            raise Exception(f"Invalid or missing temperature reading: {temp_c}")

        return temp_c

    def stop(self):
        LOG.info("%s: stopping", self.display_name)


class DHTSensorAccessory(Accessory):
    category = CATEGORY_SENSOR

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        # Add Temperature Service
        serv_temp = self.add_preload_service('TemperatureSensor')
        self.char_temp = serv_temp.configure_char('CurrentTemperature')

        # Add Humidity Service
        serv_hum = self.add_preload_service('HumiditySensor')
        self.char_hum = serv_hum.configure_char('CurrentRelativeHumidity')

        # Load DHT config
        with open("config/config.json") as f:
            cfg = json.load(f)

        dht_cfg = cfg.get("dht22", {})
        self.pin = dht_cfg.get("pin", 4)
        self.sensor_name = dht_cfg.get("name", "Hallway")

        self.dht_device = None
        if adafruit_dht and board:
            try:
                pin_attr = f"D{self.pin}"
                if hasattr(board, pin_attr):
                    board_pin = getattr(board, pin_attr)
                    self.dht_device = adafruit_dht.DHT22(board_pin, use_pulseio=False)
                    LOG.info("Initialized DHT22 on GPIO %s", self.pin)
                else:
                    LOG.error("Pin BCM %s not found on board module", self.pin)
            except Exception as e:
                LOG.exception("Failed to initialize DHT22 sensor: %s", e)
        else:
            LOG.warning("adafruit_dht or board library not available. DHT22 running in fallback mock mode.")

    @Accessory.run_at_interval(5)
    async def run(self):
        temp_c = None
        humidity = None

        if self.dht_device:
            try:
                temp_c = self.dht_device.temperature
                humidity = self.dht_device.humidity
            except RuntimeError as e:
                # DHT sensors often fail, this is normal behavior for single-wire bit-banging
                LOG.warning("DHT22 read error (expected occasionally): %s", e)
            except Exception as e:
                LOG.error("Severe DHT22 read error: %s", e)
        else:
            # Fallback mock readings to prevent crash when testing without physical sensor
            temp_c = 22.8  # ~73F
            humidity = 45.0

        if temp_c is not None and humidity is not None:
            try:
                self.char_temp.set_value(temp_c)
                self.char_hum.set_value(humidity)
            except Exception:
                LOG.exception("Failed to update HomeKit characteristics for DHT22")

            temp_f = round(temp_c * 9.0/5.0 + 32, 2)
            ts = time.time()

            try:
                R.hset("thermos:temps", self.sensor_name, f"{temp_f}")
                R.hset("thermos:humidities", self.sensor_name, f"{humidity}")
                R.hset("thermos:last_seen", self.sensor_name, f"{ts}")
            except Exception:
                LOG.exception("Failed writing DHT22 readings to Redis")
            LOG.info("DHT22 (%s): %.1fF, Humidity: %.1f%%", self.sensor_name, temp_f, humidity)

    def stop(self):
        LOG.info("Stopping DHT22 accessory")
        if self.dht_device:
            try:
                self.dht_device.exit()
            except Exception:
                pass
