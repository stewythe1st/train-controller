#!/usr/bin/env python

import flask
import flask_cors
import gpiod
import json
import os
import paho.mqtt.client as mqtt
import threading
import time

# help with docker
# docker build -t stewythe1st/train-controller .
# docker tag stewythe1st/train-controller:latest stewythe1st/train-controller:v0.0.x
# docker push stewythe1st/train-controller:v0.0.x

# https://hub.libre.computer/t/how-to-enable-and-control-pwm-on-aml-s905x-cc/243
# https://hub.libre.computer/t/how-to-read-and-control-pwm-fan-speed-on-aml-s905x-cc-le-potato/541
pwms = {
    "a": {"chip": 0, "channel": 0, "pin": 33},
    "e": {"chip": 0, "channel": 1, "pin": 32},
    "f": {"chip": 1, "channel": 1, "pin": 35},
}

outputs = {
    3:  {"chip": 0, "line":  5},
    5:  {"chip": 0, "line":  4},
    7:  {"chip": 1, "line": 98},
    8:  {"chip": 1, "line": 91},
    10: {"chip": 1, "line": 92},
    11: {"chip": 0, "line":  8},  # doesn't seem to work
    12: {"chip": 0, "line":  6},
    13: {"chip": 0, "line":  9},
    15: {"chip": 0, "line": 10},
    16: {"chip": 1, "line": 93},
    18: {"chip": 1, "line": 94},
    19: {"chip": 1, "line": 87},
    21: {"chip": 1, "line": 88},
    22: {"chip": 1, "line": 79},
    23: {"chip": 1, "line": 90},
    24: {"chip": 1, "line": 89},
    26: {"chip": 1, "line": 80},
    29: {"chip": 1, "line": 96},
    31: {"chip": 1, "line": 97},
    32: {"chip": 1, "line": 95},
    33: {"chip": 1, "line": 85},
    35: {"chip": 1, "line": 86},
    36: {"chip": 1, "line": 81},
    37: {"chip": 1, "line": 84},
    38: {"chip": 1, "line": 82},
    40: {"chip": 1, "line": 83},
}

app = flask.Flask(__name__)
client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
mqtt_stop = threading.Event()
device_unique_id = "living-room-train"
mutex = threading.Lock()
device = {
    "identifiers": device_unique_id,
    "name": "Living Room Train",
    "model": "train",
    "manufacturer": "Stuart",
}
flask_cors.CORS(app)
switches = {}
tracks = {}


class Output:
    pin = -1
    line = []
    invert = False

    def __init__(self, pin):
        self.pin = pin
        if pin in outputs:
            chip = outputs[pin]["chip"]
            line = outputs[pin]["line"]
            chip = gpiod.Chip("gpiochip" + str(chip))
            self.line = chip.get_line(line)
            self.line.request(consumer="train",
                              type=gpiod.LINE_REQ_DIR_OUT)
            self.line.set_value(1)
        else:
            print(f"Unknown pin: {pin}")

    def __exit__(self):
        self.off()
        self.line.release()

    def on(self):
        try:
            self.line.set_value(0 if self.invert else 1)
            return True
        except Exception as ex:
            print(f"Error turning on output pin {self.pin}: {ex}")
            return False

    def off(self):
        try:
            self.line.set_value(1 if self.invert else 0)
            return True
        except Exception as ex:
            print(f"Error turning off output pin {self.pin}: {ex}")
            return False

    def cooledDown(self):
        self.isCoolDown = False
        self.timer.cancel()


class PulsedOutput(Output):
    timer = []
    isCoolDown = False
    isOn = False
    onTime = 0.500
    offTime = 0.300

    def on(self):
        if not self.isCoolDown and not self.isOn:
            self.timer = threading.Timer(self.onTime, self.off)
            self.timer.start()
            self.isOn = True
            return super(PulsedOutput, self).on()
        else:
            return False

    def off(self):
        self.timer.cancel()
        self.isCoolDown = True
        self.isOn = False
        self.timer = threading.Timer(self.offTime, self.cooledDown)
        self.timer.start()
        return super(PulsedOutput, self).off()

    def cooledDown(self):
        self.isCoolDown = False
        self.timer.cancel()


class Switch:
    name = ""
    leftOutput = []
    rightOutput = []
    direction = ""

    def __init__(self, name, leftPin, rightPin):
        self.name = name
        self.leftOutput = PulsedOutput(leftPin)
        self.leftOutput.invert = True
        self.rightOutput = PulsedOutput(rightPin)
        self.rightOutput.invert = True

    def left(self):
        if not self.rightOutput.isOn and not self.rightOutput.isCoolDown:
            print(f"Setting switch {self.name} to left")
            if self.leftOutput.on():
                self.direction = "left"
                self.report()
                return True
        return False

    def right(self):
        if not self.leftOutput.isOn and not self.leftOutput.isCoolDown:
            print(f"Setting switch {self.name} to right")
            if self.rightOutput.on():
                self.direction = "right"
                self.report()
                return True
        return False

    def register(self):
        print(f"Registering switch \"{self.name}\" with Home Assistant")
        for direction in {"left", "right"}:
            unique_id = f"{device_unique_id}-switch-{self.name}-{direction}"
            topic = f"homeassistant/button/{unique_id}/config"
            data = {
                "name": f"{self.name.capitalize()} Switch {direction.capitalize()}",
                "icon": "mdi:source-branch",
                "unique_id": unique_id,
                "object_id": unique_id,
                "command_topic": f"homeassistant/{device_unique_id}/switch/{self.name}/command",
                "availability_topic": f"homeassistant/{device_unique_id}/available",
                "payload_press": direction,
                "device": device,
            }
            client.publish(topic, json.dumps(data))
        self.report()

    def report(self):
        topic = f"homeassistant/{device_unique_id}/switch/{self.name}/state"
        data = self.direction
        client.publish(topic, data)


class PWM:
    chip = -1
    channel = -1
    basePath = ""
    path = ""

    def __init__(self, pwm):
        if pwm in pwms:
            self.chip = pwms[pwm]["chip"]
            self.channel = pwms[pwm]["channel"]
            self.basePath = f"/sys/class/pwm/pwmchip{str(self.chip)}"
            self.path = f"{self.basePath}/pwm{str(self.channel)}"
            if not os.path.exists(self.path):
                self.writeFile(f"{self.basePath}/export", str(self.channel))
                time.sleep(0.1)
        else:
            print(f"Unknown PWM: {pwm}")

    def __exit__(self):
        self.set(0, 0)
        if os.path.exists(self.path):
            self.writeFile(f"{self.basePath}/unexport", str(self.channel))

    def set(self, frequency, dutyCycle):  # hz, percent
        success = True
        if dutyCycle < 0 or dutyCycle > 100:
            success = False
        elif frequency == 0 or dutyCycle == 0:
            success = self.writeFile(f"{self.path}/enable", 0)
        else:
            period = int(1_000_000_000 / frequency)  # ns
            dutyCycleTime = int(period * dutyCycle / 100)  # ns
            success &= self.writeFile(f"{self.path}/period", period)
            success &= self.writeFile(f"{self.path}/duty_cycle", dutyCycleTime)
            success &= self.writeFile(f"{self.path}/enable", 1)
        return success

    def writeFile(self, path, value):
        with open(path, "w") as file:
            try:
                file.write(str(value))
                return True
            except Exception as ex:
                print(f"Error writing file: {path}")
                return False


class Track:
    name = ""
    pwm = []
    outputA = []
    outputB = []
    frequency = 10000  # hz
    threshold = 40  # percent
    dutyCycle = 0  # percent

    def __init__(self, name, pwm, pinA, pinB):
        self.name = name
        self.pwm = PWM(pwm)
        self.outputA = Output(pinA)
        self.outputB = Output(pinB)
        self.set(0)

    def set(self, dutyCycle):
        print(f"Setting track {self.name} to {dutyCycle}")
        # Scale +/- (0 <-> 100) to +/- (threshold <-> 100)
        adjustedDutyCycle = int(abs(dutyCycle) / 100 *
                                (100 - self.threshold) + self.threshold) * (-1 if dutyCycle < 0 else 1)
        success = True
        if dutyCycle < -100 or dutyCycle > 100:
            success = False
        elif dutyCycle > 0:
            success &= self.pwm.set(self.frequency, adjustedDutyCycle)
            success &= self.outputA.on()
            success &= self.outputB.off()
        elif dutyCycle < 0:
            success &= self.pwm.set(self.frequency, -1 * adjustedDutyCycle)
            success &= self.outputA.off()
            success &= self.outputB.on()
        else:
            success &= self.pwm.set(self.frequency, 0)
            success &= self.outputA.off()
            success &= self.outputB.off()
        if success:
            self.dutyCycle = dutyCycle
        else:
            self.dutyCycle = 0
        self.report()
        return success

    def register(self):
        print(f"Registering track \"{self.name}\" with Home Assistant")
        unique_id = f"{device_unique_id}-track-{self.name}"
        topic = f"homeassistant/number/{unique_id}/config"
        data = {
            "name": f"{self.name.capitalize()} Track",
            "icon": "mdi:train",
            "unique_id": unique_id,
            "object_id": unique_id,
            "state_topic": f"homeassistant/{device_unique_id}/track/{self.name}/state",
            "command_topic": f"homeassistant/{device_unique_id}/track/{self.name}/command",
            "availability_topic": f"homeassistant/{device_unique_id}/available",
            "min": -100,
            "max": 100,
            "step": 1,
            "unit_of_measurement": "%",
            "device": device,
        }
        client.publish(topic, json.dumps(data))
        unique_id = f"{device_unique_id}-track-{self.name}-off"
        topic = f"homeassistant/button/{unique_id}/config"
        data = {
            "name": f"{self.name.capitalize()} Track Off",
            "icon": "mdi:train",
            "unique_id": unique_id,
            "object_id": unique_id,
            "payload_press": "0",
            "command_topic": f"homeassistant/{device_unique_id}/track/{self.name}/command",
            "availability_topic": f"homeassistant/{device_unique_id}/available",
            "device": device,
        }
        client.publish(topic, json.dumps(data))
        self.report()

    def report(self):
        topic = f"homeassistant/{device_unique_id}/track/{self.name}/state"
        data = str(self.dutyCycle)
        client.publish(topic, data)


@app.route("/api/<path:text>", methods=["POST"])
def handle(text):
    success = False
    data = flask.request.get_data(as_text=True)
    parts = text.lower().split("/")
    mutex.acquire()
    # /api/switch  "left" or "right"
    if len(parts) >= 2 and parts[0] == "switch":
        if parts[1] in switches:
            switch = switches[parts[1]]
            if data == "left":
                success = switch.left()
            elif data == "right":
                success = switch.right()
    # /api/track  "50" (duty cycle 0-100)
    elif len(parts) >= 2 and parts[0] == "track":
        if parts[1] in tracks:
            track = tracks[parts[1]]
            success = track.set(int(data))
    mutex.release()
    if success:
        return "OK", 200
    else:
        return "Error", 400


def on_connect(client, userdata, flags, rc, properties=None):
    if rc == 0:
        print("Connected")
        client.subscribe("#")
        mqtt_register()
    else:
        print("Error connecting (%i)" % rc)


def on_message(client, userdata, msg):
    if msg.topic.startswith(f"homeassistant/{device_unique_id}/"):
        parts = msg.topic.split("/")
        data = str(msg.payload.decode("utf-8", "ignore"))
        if len(parts) >= 5 and parts[4] == "command":
            mutex.acquire()
            if parts[2] == "track":
                if parts[3] in tracks:
                    tracks[parts[3]].set(int(data))
            elif parts[2] == "switch":
                if parts[3] in switches:
                    if data.lower() == "left":
                        switches[parts[3]].left()
                    elif data.lower() == "right":
                        switches[parts[3]].right()
            mutex.release()
    elif msg.topic == "homeassistant/register":
        print("Re-registering all...")
        mqtt_register()


def mqtt_register():
    client.publish(f"homeassistant/{device_unique_id}/available", "online")
    mutex.acquire()
    for switch in switches:
        switches[switch].register()
    for track in tracks:
        tracks[track].register()
    mutex.release()
    client.publish(f"homeassistant/{device_unique_id}/available", "online")


def run_mqtt():
    client.on_connect = on_connect
    client.on_message = on_message
    connected = False
    while not connected and not mqtt_stop.is_set():
        try:
            client.connect("192.168.1.9", 1883)
        except ConnectionRefusedError:
            print("Unable to connect... retrying...")
            time.sleep(2)
        else:
            connected = True
    while not mqtt_stop.is_set():
        client.loop(timeout=1.0)


def main():
    # MQTT setup
    mqtt_thread = threading.Thread(target=run_mqtt)
    mqtt_thread.start()
    # Hardware setup
    mutex.acquire()
    switches["outer"] = Switch("outer", 18, 22)
    switches["inner"] = Switch("inner", 24, 26)
    switches["siding"] = Switch("siding", 32, 36)
    tracks["outer"] = Track("outer", "a", 3, 5)
    tracks["inner"] = Track("inner", "f", 8, 10)
    mutex.release()
    # Web API setup
    try:
        app.run(debug=False, host="0.0.0.0", port=4567)
    finally:
        mutex.acquire()
        for track in tracks:
            tracks[track].set(0)
        mutex.release()
        client.publish(
            f"homeassistant/{device_unique_id}/available", "offline")
        mqtt_stop.set()
        mqtt_thread.join()
        client.disconnect()


if __name__ == "__main__":
    main()
