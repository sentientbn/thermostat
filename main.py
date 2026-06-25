#!/usr/bin/env python3
"""
main.py - Central controller and Prometheus metrics owner.

Responsibilities:
- Define all Prometheus metrics (single registry)
- Start Prometheus HTTP server
- Create HomeKit accessories from devices.Thermostat and devices.DHTSensorAccessory
- Run central Controller thread which:
    - reads temps and humidities from Redis (thermos:temps, thermos:humidities, thermos:last_seen)
    - performs per-sensor stale checking and zone exclusions
    - calculates indoor dew point from DHT22
    - enforces dew point safety (condensation cutoff using pipe temperature)
    - runs cooling logic (heat pump compressor, reversing valve, fan, circulation pump)
    - handles post-run fan delay
    - sends SMTP alerts via configured relay
"""
import json
import time
import signal
import logging
import threading
import smtplib
import math
from email.message import EmailMessage
from datetime import datetime

import redis
from prometheus_client import start_http_server, Gauge, Counter
from pyhap.accessory import Bridge
from pyhap.accessory_driver import AccessoryDriver
from RPi import GPIO

from devices import Thermostat, DHTSensorAccessory, power_cycle_sensors

# Logging
logging.basicConfig(level=logging.INFO, format="[%(module)s] %(asctime)s %(message)s", datefmt='%Y-%m-%d %H:%M:%S')
LOG = logging.getLogger("main")

# Load config
with open("config/config.json") as f:
    CFG = json.load(f)

CTRL = CFG.get("controller", {})
ZONES = CFG.get("zones", [])

# Controller pin defaults (BCM numbering)
COMPRESSOR_PIN = CTRL.get("heat_pump_compressor_pin", 26)
REVERSING_VALVE_PIN = CTRL.get("heat_pump_reversing_valve_pin", 20)
FAN_PIN = CTRL.get("air_handler_fan_pin", 21)
PUMP_PIN = CTRL.get("circulation_pump_pin", 16)
SENSOR_POWER_PIN = CTRL.get("sensor_power_pin", 22)

# Timing & thresholds
DECISION_INTERVAL = CTRL.get("decision_interval_s", 90)
SENSOR_ACTIVE_SECONDS = CTRL.get("sensor_active_seconds", 180)
STALE_TIMEOUT_S = CTRL.get("stale_timeout_s", 600)  # 10 minutes default
SMTP_RELAY = CTRL.get("smtp_relay", "10.0.2.20")
ALERT_FROM = CTRL.get("alert_from", "thermos@local")
ALERT_TO = CTRL.get("alert_to", [])

# Cooling specific config
COOLING_CONTROL_SENSOR = CTRL.get("cooling_control_sensor", "DHT22")
COOLING_CONTROL_ZONE = CTRL.get("cooling_control_zone", "LivingRoom") # Fallback target owner
COOLING_HYSTERESIS_F = CTRL.get("cooling_hysteresis_f", 1.0)
DEW_POINT_SAFETY_MARGIN_F = CTRL.get("dew_point_safety_margin_f", 3.0)
PIPE_TEMP_SENSOR_ID = CTRL.get("pipe_temp_sensor_id", None)

# Redis
REDIS_HOST = CTRL.get("redis_host", "localhost")
REDIS_PORT = CTRL.get("redis_port", 6379)
R = redis.Redis(host=REDIS_HOST, port=REDIS_PORT, decode_responses=True)

# === Prometheus metrics (single owner) ===
per_sensor_temp = Gauge("thermos_sensor_temperature_f", "Temperature for each sensor (F)", ["sensor"])
per_sensor_humidity = Gauge("thermos_sensor_humidity_percent", "Humidity for DHT22 sensor", ["sensor"])
per_sensor_last_seen = Gauge("thermos_sensor_last_seen_timestamp", "Unix timestamp last seen", ["sensor"])

avg_temp_gauge = Gauge("thermos_average_temperature_f", "Average temperature across active sensors (F)")
indoor_humidity_gauge = Gauge("thermos_indoor_humidity_percent", "Primary indoor relative humidity (%)")
dew_point_gauge = Gauge("thermos_indoor_dew_point_f", "Calculated indoor dew point (F)")
target_temp_gauge = Gauge("thermos_target_temperature_f", "Configured target temperature (F)")
relay_state = Gauge("thermos_relay_state", "HVAC relay on/off (1: On, 0: Off)", ["relay"])
condensation_risk_active = Gauge("thermos_condensation_risk_active", "Condensation cutoff active (1: Active, 0: Normal)")
fail_safe_active = Gauge("thermos_fail_safe_active", "Fail-safe status (1 active, 0 inactive)")
fail_safe_trigger_counter = Counter("thermos_fail_safe_trigger_total", "Fail-safe triggers", ["reason"])
controller_errors = Counter("thermos_controller_errors_total", "Controller loop exceptions")

# Start Prometheus HTTP endpoint
PROM_PORT = CTRL.get("prometheus_port", 8080)
start_http_server(PROM_PORT)
LOG.info("Prometheus metrics server started on port %d", PROM_PORT)

# HomeKit accessories setup
def get_bridge(driver):
    bridge = Bridge(driver, 'ThermosBridge')
    
    # Add room thermostats (DS18B20 zones)
    for zone in ZONES:
        bridge.add_accessory(Thermostat(driver, zone))
        
    # Add DHT22 sensor accessory if enabled
    dht_cfg = CFG.get("dht22", {})
    if dht_cfg.get("enabled", True):
        bridge.add_accessory(DHTSensorAccessory(driver, dht_cfg.get("name", "Hallway")))
        
    return bridge

driver = AccessoryDriver(port=51826, persist_file='./config/accessory.state')
driver.add_accessory(accessory=get_bridge(driver))

# GPIO Setup
GPIO.setwarnings(False)
GPIO.setmode(GPIO.BCM)
for pin_name, pin in (
    ("compressor", COMPRESSOR_PIN),
    ("reversing_valve", REVERSING_VALVE_PIN),
    ("fan", FAN_PIN),
    ("pump", PUMP_PIN),
    ("sensor_power", SENSOR_POWER_PIN)
):
    GPIO.setup(pin, GPIO.OUT)
    if pin_name == "sensor_power":
        GPIO.output(pin, GPIO.HIGH) # Keep 1-wire powered
    else:
        GPIO.output(pin, GPIO.LOW)
    relay_state.labels(relay=pin_name).set(1 if GPIO.input(pin) else 0)


class Controller(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.fan_off_time = None
        self.fail_active = False
        self.last_stale_alerted = set()
        self.lock = threading.Lock()

    def send_email(self, subject, body, rate_limit_key=None):
        if not ALERT_TO:
            LOG.info("No alert recipients configured; skipping email")
            return
        if rate_limit_key:
            last = float(R.get(f"thermos:alert:{rate_limit_key}") or 0)
            now = time.time()
            if now - last < 3600: # 1-hour rate limit per category
                LOG.info("Skipping email %s due to rate limit", subject)
                return
            R.set(f"thermos:alert:{rate_limit_key}", now)
            
        msg = EmailMessage()
        msg["From"] = ALERT_FROM
        msg["To"] = ", ".join(ALERT_TO)
        msg["Subject"] = subject
        msg.set_content(body)
        try:
            with smtplib.SMTP(SMTP_RELAY, timeout=10) as s:
                s.send_message(msg)
            LOG.info("Sent email: %s", subject)
        except Exception:
            LOG.exception("Failed sending email: %s", subject)

    def read_telemetry_from_redis(self):
        """Read thermos:temps, thermos:humidities and thermos:last_seen from Redis."""
        temps = R.hgetall("thermos:temps") or {}
        humidities = R.hgetall("thermos:humidities") or {}
        last_seen = R.hgetall("thermos:last_seen") or {}
        
        telemetry = {}
        for sensor, v in temps.items():
            try:
                temp_f = float(v)
            except Exception:
                continue
            ts = float(last_seen.get(sensor, 0))
            humidity = None
            if sensor in humidities:
                try:
                    humidity = float(humidities[sensor])
                except Exception:
                    pass
            telemetry[sensor] = {
                "temp_f": temp_f,
                "humidity": humidity,
                "last_seen": ts
            }
        return telemetry

    def calculate_dew_point(self, temp_f, relative_humidity):
        """Calculate dew point in Fahrenheit using Magnus-Tetens formula."""
        if temp_f is None or relative_humidity is None:
            return None
        # Convert to Celsius
        temp_c = (temp_f - 32.0) * 5.0 / 9.0
        
        a = 17.27
        b = 237.7
        try:
            alpha = ((a * temp_c) / (b + temp_c)) + math.log(relative_humidity / 100.0)
            dew_point_c = (b * alpha) / (a - alpha)
            # Convert back to Fahrenheit
            return round((dew_point_c * 9.0 / 5.0) + 32.0, 2)
        except Exception:
            LOG.exception("Failed to calculate dew point")
            return None

    def set_relays(self, compressor=False, reversing_valve=False, fan=False, pump=False):
        """Set physical BCM relay outputs."""
        GPIO.output(COMPRESSOR_PIN, GPIO.HIGH if compressor else GPIO.LOW)
        GPIO.output(REVERSING_VALVE_PIN, GPIO.HIGH if reversing_valve else GPIO.LOW)
        GPIO.output(FAN_PIN, GPIO.HIGH if fan else GPIO.LOW)
        GPIO.output(PUMP_PIN, GPIO.HIGH if pump else GPIO.LOW)
        
        relay_state.labels(relay="compressor").set(1 if compressor else 0)
        relay_state.labels(relay="reversing_valve").set(1 if reversing_valve else 0)
        relay_state.labels(relay="fan").set(1 if fan else 0)
        relay_state.labels(relay="pump").set(1 if pump else 0)
        
        LOG.info("Relays set => Compressor:%s RevValve:%s Fan:%s Pump:%s", 
                 compressor, reversing_valve, fan, pump)

    def trigger_fail_safe(self, reason, details=""):
        fail_safe_trigger_counter.labels(reason=reason).inc()
        fail_safe_active.set(1)
        self.set_relays(False, False, False, False)
        LOG.error("FAIL-SAFE triggered: %s. Details: %s", reason, details)
        body = f"Thermos FAIL-SAFE triggered at {datetime.utcnow().isoformat()}\nReason: {reason}\nDetails: {details}\n\nSystem shutdown forced."
        self.send_email("Thermos Fail-Safe Triggered", body, rate_limit_key="fail_safe")
        self.fail_active = True

    def clear_fail_safe(self):
        if self.fail_active:
            LOG.info("Clearing FAIL-SAFE and resuming HVAC control")
            fail_safe_active.set(0)
            self.send_email("Thermos Fail-Safe Cleared", f"Thermos fail-safe cleared at {datetime.utcnow().isoformat()}")
            self.fail_active = False

    def get_cooling_targets(self):
        """Get target temp (F) and state from Redis for the primary zone."""
        try:
            state = R.get(COOLING_CONTROL_ZONE)
            if state:
                obj = json.loads(state)
                target_c = float(obj.get("target_temp", 21.1))
                target_f = (target_c * 9.0 / 5.0) + 32.0
                target_state = int(obj.get("target_state", 0))
                return target_f, target_state
        except Exception:
            LOG.exception("Failed to read cooling targets from Redis for %s", COOLING_CONTROL_ZONE)
        return None, 0

    def run(self):
        LOG.info("Controller loop started")
        while True:
            try:
                now = time.time()
                telemetry = self.read_telemetry_from_redis()
                
                # Check sensor freshness
                active_rooms = {}
                stale_rooms = []
                dht_name = CFG.get("dht22", {}).get("name", "Hallway")
                
                for sensor_name, data in telemetry.items():
                    temp_f = data["temp_f"]
                    ts = data["last_seen"]
                    age = now - ts
                    
                    # Update individual metrics
                    per_sensor_temp.labels(sensor=sensor_name).set(temp_f)
                    per_sensor_last_seen.labels(sensor=sensor_name).set(ts)
                    if data["humidity"] is not None:
                        per_sensor_humidity.labels(sensor=sensor_name).set(data["humidity"])
                        
                    if age > STALE_TIMEOUT_S:
                        stale_rooms.append(sensor_name)
                        if sensor_name not in self.last_stale_alerted:
                            LOG.warning("Sensor %s is stale (age: %d seconds)", sensor_name, int(age))
                            self.send_email(
                                f"Thermos Alert: Sensor {sensor_name} Stale", 
                                f"Sensor {sensor_name} has not reported data in {int(age)} seconds.",
                                rate_limit_key=f"stale_{sensor_name}"
                            )
                            self.last_stale_alerted.add(sensor_name)
                    else:
                        active_rooms[sensor_name] = data
                        if sensor_name in self.last_stale_alerted:
                            LOG.info("Sensor %s recovered", sensor_name)
                            self.last_stale_alerted.remove(sensor_name)

                # Determine control variables
                indoor_temp = None
                indoor_humidity = None
                
                # Primary DHT22 control sensor evaluation
                dht_active = dht_name in active_rooms
                if COOLING_CONTROL_SENSOR == "DHT22" and dht_active:
                    indoor_temp = active_rooms[dht_name]["temp_f"]
                    indoor_humidity = active_rooms[dht_name]["humidity"]
                else:
                    # Fallback to average of active room DS18B20 sensors
                    room_temps = [data["temp_f"] for name, data in active_rooms.items() if name != dht_name and name not in [PIPE_TEMP_SENSOR_ID, "outdoor_temp_id"]]
                    if room_temps:
                        indoor_temp = sum(room_temps) / len(room_temps)
                        LOG.debug("DHT22 inactive/stale; falling back to room average: %.2fF", indoor_temp)
                
                # Update general sensors dashboard metrics
                if indoor_temp is not None:
                    avg_temp_gauge.set(round(indoor_temp, 2))
                if indoor_humidity is not None:
                    indoor_humidity_gauge.set(indoor_humidity)
                    
                # Calculate dew point
                dew_point = self.calculate_dew_point(indoor_temp, indoor_humidity)
                if dew_point is not None:
                    dew_point_gauge.set(dew_point)

                # Retrieve pipe temp (DS18B20 clamped to hydronic exchanger inlet)
                pipe_temp = None
                if PIPE_TEMP_SENSOR_ID and PIPE_TEMP_SENSOR_ID in active_rooms:
                    pipe_temp = active_rooms[PIPE_TEMP_SENSOR_ID]["temp_f"]

                # Check fail-safe triggers
                if indoor_temp is None:
                    if not self.fail_active:
                        self.trigger_fail_safe("no_indoor_temperature_data", "DHT22 and room average fallback both failed.")
                    time.sleep(DECISION_INTERVAL)
                    continue
                else:
                    self.clear_fail_safe()

                # Get Target settings
                target_f, target_state = self.get_cooling_targets()
                target_temp_gauge.set(target_f if target_f else 0.0)
                
                LOG.info("IndoorTemp:%.1fF (Hum: %s%%, DewPoint: %sF) Target:%.1fF Mode:%d PipeTemp: %sF",
                         indoor_temp, 
                         f"{indoor_humidity:.1f}" if indoor_humidity else "N/A",
                         f"{dew_point:.1f}" if dew_point else "N/A",
                         target_f if target_f else 0.0, 
                         target_state,
                         f"{pipe_temp:.1f}" if pipe_temp else "N/A")

                # COOLING MODE EXECUTION
                if target_state == 2:  # HomeKit mode 2 = COOL
                    # Check for condensation safety cutoff
                    condensation_risk = False
                    if dew_point is not None and pipe_temp is not None:
                        safety_limit = dew_point + DEW_POINT_SAFETY_MARGIN_F
                        if pipe_temp <= safety_limit:
                            condensation_risk = True

                    if condensation_risk:
                        condensation_risk_active.set(1)
                        LOG.warning("CONDENSATION SAFETY ACTIVE: Pipe Temp (%.1fF) <= Dew Point (%.1fF) + Margin (%.1fF)", 
                                    pipe_temp, dew_point, DEW_POINT_SAFETY_MARGIN_F)
                        # Cut compressor and pump immediately to prevent condensation, run fan only
                        self.set_relays(compressor=False, reversing_valve=True, fan=True, pump=False)
                        self.fan_off_time = None
                    else:
                        condensation_risk_active.set(0)
                        
                        # Cooling target evaluation
                        if indoor_temp >= target_f + COOLING_HYSTERESIS_F:
                            # Start/keep cooling active
                            self.set_relays(compressor=True, reversing_valve=True, fan=True, pump=True)
                            self.fan_off_time = None
                        elif indoor_temp <= target_f - COOLING_HYSTERESIS_F:
                            # Target met: cut cooling outputs, keep fan running for post-run delay
                            if GPIO.input(COMPRESSOR_PIN):
                                LOG.info("Cooling satisfied. Post-run fan delay initiated.")
                            
                            if self.fan_off_time is None:
                                self.fan_off_time = time.time() + 120  # 2 minutes fan overrun
                                
                            if time.time() < self.fan_off_time:
                                self.set_relays(compressor=False, reversing_valve=True, fan=True, pump=False)
                            else:
                                self.set_relays(compressor=False, reversing_valve=True, fan=False, pump=False)
                        else:
                            # Within hysteresis band: maintain current state
                            is_compressing = bool(GPIO.input(COMPRESSOR_PIN))
                            is_fan = bool(GPIO.input(FAN_PIN))
                            if is_compressing:
                                self.set_relays(compressor=True, reversing_valve=True, fan=True, pump=True)
                                self.fan_off_time = None
                            else:
                                if self.fan_off_time and time.time() < self.fan_off_time:
                                    self.set_relays(compressor=False, reversing_valve=True, fan=True, pump=False)
                                else:
                                    self.set_relays(compressor=False, reversing_valve=True, fan=False, pump=False)

                else:
                    # Mode is OFF, HEAT, or AUTO (not supported for physical execution yet)
                    condensation_risk_active.set(0)
                    
                    # Stop active heating/cooling; allow fan overrun if recently active
                    if GPIO.input(COMPRESSOR_PIN):
                        self.fan_off_time = time.time() + 120
                        
                    if self.fan_off_time and time.time() < self.fan_off_time:
                        self.set_relays(compressor=False, reversing_valve=False, fan=True, pump=False)
                    else:
                        self.set_relays(compressor=False, reversing_valve=False, fan=False, pump=False)

            except Exception:
                controller_errors.inc()
                LOG.exception("Controller loop exception")
                
            time.sleep(DECISION_INTERVAL)

# Start controller thread
controller = Controller()
controller.start()

# Graceful shutdown handler
def cleanup(signum, frame):
    LOG.info("SIGTERM/SIGINT received. Cleaning up BCM outputs.")
    try:
        GPIO.cleanup()
    except Exception:
        pass
    driver.signal_handler(signum, frame)

signal.signal(signal.SIGTERM, cleanup)
signal.signal(signal.SIGINT, cleanup)

# Start HAP server (blocks)
driver.start()
