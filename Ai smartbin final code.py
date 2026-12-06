"""
AI SMART DUSTBIN - GUI DEPLOY (Dustbin3)
Jetson Orin + YOLO + Arduino (PCA9685 servos + 3x HC-SR04)

Arduino sketch: Smart_Dustbin_PCA9685.ino
  M1 <angle>  -> PCA9685 CH0 (Paper lid)
  M2 <angle>  -> PCA9685 CH1 (Plastic lid)
  READ        -> S1:x,S2:y,S3:z
  OFF         -> PWM off

S1 = garbage distance, S2 = paper bin level, S3 = plastic bin level
Sorting happens only when S1 sees garbage AND YOLO confirms paper/plastic.

Requires: sudo apt install python3-tk   (Pillow comes with ultralytics)
Keys: F11 = fullscreen, Esc = exit fullscreen
"""

# ==================================================
# 0. QUIET STARTUP (must run before torch / cv2 imports)
# ==================================================

import os
import warnings

warnings.filterwarnings("ignore", message=".*compute capability.*")
warnings.filterwarnings("ignore", message=".*No published PyTorch CUDA builds.*")

os.environ.setdefault("QT_LOGGING_RULES", "qt.qpa.*=false")

import cv2
import glob
import queue
import re
import serial
import threading
import time
import tkinter as tk
from tkinter import ttk

import torch
from PIL import Image, ImageTk
from ultralytics import YOLO

# ==================================================
# 1. CONFIGURATION
# ==================================================

MODEL_PATH = "/home/intrino/garbage_classifier/Old.pt"
CAMERA_ID = 0

BAUD_RATE = 9600
ARDUINO_PORT = None              # None = auto-detect, or "/dev/ttyACM0"

DEVICE = 0 if torch.cuda.is_available() else "cpu"
CONFIDENCE_LIMIT = 0.50

# Only these classes are detected and drawn (model classes: paper, plastic_bottle)
PAPER_KEYWORDS = ["paper"]
PLASTIC_KEYWORDS = ["plastic"]

# Detection
YOLO_EVERY_N_FRAMES = 1          # raise to 2-3 if FPS is low
CONFIRM_DETECTIONS = 3           # consecutive hits before sorting

# Sensors
S1_TRIGGER_DISTANCE = 15.0       # cm, garbage present
S2_FULL_DISTANCE = 8.0           # cm, paper bin full
S3_FULL_DISTANCE = 8.0           # cm, plastic bin full
BIN_EMPTY_DISTANCE = 30.0        # cm, sensor reading when a bin is empty (set to bin depth)
SENSOR_POLL_INTERVAL = 0.5
SENSOR_TIMEOUT = 2.0

# Servos (PCA9685)
M1_CLOSED_ANGLE = 90             # Paper lid
M1_OPEN_ANGLE = 150
M2_CLOSED_ANGLE = 90             # Plastic lid
M2_OPEN_ANGLE = 150
LID_OPEN_TIME = 2.0              # seconds before auto-close
PWM_OFF_ON_EXIT = True

# GUI
VIDEO_WIDTH = 800                # camera panel width in pixels
GUI_REFRESH_MS = 30

# ==================================================
# 2. SHARED STATE
# ==================================================

running = True
auto_mode = threading.Event()
auto_mode.set()

distances = {"S1": -1.0, "S2": -1.0, "S3": -1.0}
last_sensor_update = 0.0

serial_lock = threading.Lock()
lid_lock = threading.Lock()
state_lock = threading.Lock()

lid_open = {"m1": False, "m2": False}
lid_timers = {"m1": None, "m2": None}

LID_ANGLES = {
    "m1": (M1_CLOSED_ANGLE, M1_OPEN_ANGLE),
    "m2": (M2_CLOSED_ANGLE, M2_OPEN_ANGLE),
}

# Written by vision thread, read by GUI
vision_state = {
    "frame_rgb": None,
    "state_text": "STARTING...",
    "detection": "-",
    "confidence": 0.0,
    "fps": 0.0,
    "paper_count": 0,
    "plastic_count": 0,
}

log_queue = queue.Queue()


def log(message):
    stamp = time.strftime("%H:%M:%S")
    print(message)
    log_queue.put(f"{stamp}  {message}")

# ==================================================
# 3. ARDUINO
# ==================================================

if ARDUINO_PORT:
    ports = [ARDUINO_PORT]
else:
    ports = glob.glob("/dev/ttyACM*") + glob.glob("/dev/ttyUSB*")

if not ports:
    raise SystemExit("ERROR: Arduino not detected")

try:
    arduino = serial.Serial(ports[0], BAUD_RATE, timeout=0.1)
except serial.SerialException as error:
    raise SystemExit(f"ERROR: Could not open {ports[0]}: {error}")

time.sleep(2)                    # Arduino resets on port open
arduino.reset_input_buffer()

log(f"Arduino connected on {ports[0]}")

# ==================================================
# 4. YOLO MODEL
# ==================================================

print("Loading YOLO model...")
model = YOLO(MODEL_PATH)


def classify_label(label):
    label = label.lower()

    if any(word in label for word in PAPER_KEYWORDS):
        return "paper"

    if any(word in label for word in PLASTIC_KEYWORDS):
        return "plastic"

    return None


TARGET_CLASS_IDS = [
    class_id
    for class_id, name in model.names.items()
    if classify_label(str(name)) is not None
]

if not TARGET_CLASS_IDS:
    raise SystemExit(
        f"ERROR: no model class matches PAPER/PLASTIC keywords. "
        f"Model classes: {model.names}"
    )

log(f"YOLO on {'GPU' if DEVICE == 0 else 'CPU'} - detecting: "
    f"{', '.join(model.names[c] for c in TARGET_CLASS_IDS)}")

# ==================================================
# 5. SERIAL + LID CONTROL
# ==================================================

def serial_send(command, quiet=False):
    with serial_lock:
        arduino.write((command + "\n").encode())
        arduino.flush()

    if not quiet:
        print("SENT:", command)


def set_motor_angle(motor, angle):
    angle = max(0, min(180, int(angle)))
    serial_send(f"{motor.upper()} {angle}")


def close_lid(motor):
    with lid_lock:
        if lid_timers[motor] is not None:
            lid_timers[motor].cancel()
        lid_timers[motor] = None

    set_motor_angle(motor, LID_ANGLES[motor][0])

    with lid_lock:
        lid_open[motor] = False


def open_lid(motor):
    set_motor_angle(motor, LID_ANGLES[motor][1])

    with lid_lock:
        lid_open[motor] = True

        if lid_timers[motor] is not None:
            lid_timers[motor].cancel()

        timer = threading.Timer(LID_OPEN_TIME, close_lid, args=(motor,))
        timer.daemon = True
        lid_timers[motor] = timer
        timer.start()


def any_lid_open():
    with lid_lock:
        return lid_open["m1"] or lid_open["m2"]


def lid_status():
    with lid_lock:
        return dict(lid_open)


def close_all_lids():
    close_lid("m1")
    close_lid("m2")

# ==================================================
# 6. SENSOR THREADS
# ==================================================

def sensor_poller():
    while running:
        try:
            serial_send("READ", quiet=True)
        except Exception as error:
            if running:
                log(f"SENSOR POLL ERROR: {error}")

        time.sleep(SENSOR_POLL_INTERVAL)


def serial_reader():
    global distances, last_sensor_update

    pattern = re.compile(r"S1:([-0-9.]+),S2:([-0-9.]+),S3:([-0-9.]+)")

    while running:
        try:
            raw = arduino.readline()
            if not raw:
                continue

            line = raw.decode("utf-8", errors="ignore").strip()
            if not line:
                continue

            match = pattern.search(line)

            if match:
                distances = {
                    "S1": float(match.group(1)),
                    "S2": float(match.group(2)),
                    "S3": float(match.group(3)),
                }
                last_sensor_update = time.time()
                continue

            # Servo acknowledgements are frequent; keep them out of the GUI log
            if line.startswith("Channel"):
                print("ARDUINO:", line)
            else:
                log(f"ARDUINO: {line}")

        except Exception as error:
            if running:
                log(f"SERIAL ERROR: {error}")
            time.sleep(0.2)

# ==================================================
# 7. HELPERS
# ==================================================

def sensors_valid():
    return time.time() - last_sensor_update < SENSOR_TIMEOUT


def bin_state(distance, full_limit):
    if distance < 0:
        return "CHECK"
    if distance <= full_limit:
        return "FULL"
    return "OK"


def fill_percent(distance, full_limit):
    if distance < 0:
        return None

    span = BIN_EMPTY_DISTANCE - full_limit
    if span <= 0:
        return None

    percent = (BIN_EMPTY_DISTANCE - distance) / span * 100.0
    return max(0.0, min(100.0, percent))


def run_yolo(frame):
    """Returns (annotated_frame, waste_type, label, confidence)."""

    result = model.predict(
        source=frame,
        device=DEVICE,
        conf=CONFIDENCE_LIMIT,
        classes=TARGET_CLASS_IDS,
        verbose=False
    )[0]

    best_type, best_label, best_conf = None, None, 0.0

    for box in result.boxes:
        label = str(model.names[int(box.cls[0])]).lower()
        confidence = float(box.conf[0])
        waste_type = classify_label(label)

        if waste_type and confidence > best_conf:
            best_type, best_label, best_conf = waste_type, label, confidence

    return result.plot(), best_type, best_label, best_conf


def sort_waste(waste_type, label, confidence, paper_state, plastic_state):
    """Opens the matching lid. Returns True if a lid was opened."""

    if waste_type == "paper":
        if paper_state == "FULL":
            log(f"PAPER detected ({confidence:.2f}) - bin FULL, lid not opened")
            return False
        open_lid("m1")

    elif waste_type == "plastic":
        if plastic_state == "FULL":
            log(f"PLASTIC detected ({confidence:.2f}) - bin FULL, lid not opened")
            return False
        open_lid("m2")

    else:
        return False

    log(f"SORTED {waste_type.upper()} ({label}, {confidence:.2f})")
    return True

# ==================================================
# 8. VISION THREAD (camera + YOLO + sorting)
# ==================================================

def vision_worker():
    """Restarts the vision loop if anything inside it raises."""

    while running:
        try:
            vision_loop()
        except Exception as error:
            log(f"VISION ERROR: {error} - restarting")
            with state_lock:
                vision_state["state_text"] = "VISION ERROR - RESTARTING"
            time.sleep(1.0)


def vision_loop():

    frame_count = 0
    confirm_type = None
    confirm_count = 0
    last_annotated = None
    fps = 0.0
    last_time = time.time()

    while running:

        ok, frame = camera.read()

        if not ok:
            with state_lock:
                vision_state["state_text"] = "CAMERA ERROR"
            time.sleep(0.2)
            continue

        frame_count += 1

        # ---------- sensors ----------
        s1, s2, s3 = distances["S1"], distances["S2"], distances["S3"]
        valid = sensors_valid()
        garbage_near = valid and 0 < s1 <= S1_TRIGGER_DISTANCE

        if valid:
            paper_state = bin_state(s2, S2_FULL_DISTANCE)
            plastic_state = bin_state(s3, S3_FULL_DISTANCE)
        else:
            paper_state = plastic_state = "CHECK"

        auto = auto_mode.is_set()

        # ---------- YOLO ----------
        detection = None

        if frame_count % YOLO_EVERY_N_FRAMES == 0:

            annotated, waste_type, label, confidence = run_yolo(frame)
            last_annotated = annotated

            if waste_type:
                detection = (label, confidence)

            if waste_type and auto and not any_lid_open():

                if waste_type == confirm_type:
                    confirm_count += 1
                else:
                    confirm_type, confirm_count = waste_type, 1

                # Sort only when S1 sees garbage AND camera confirms it
                if garbage_near and confirm_count >= CONFIRM_DETECTIONS:

                    if sort_waste(waste_type, label, confidence,
                                  paper_state, plastic_state):
                        with state_lock:
                            vision_state[f"{waste_type}_count"] += 1

                    confirm_type, confirm_count = None, 0
            else:
                confirm_type, confirm_count = None, 0

        else:
            annotated = last_annotated if last_annotated is not None else frame

        # ---------- status text ----------
        if not auto:
            state_text = "AUTO PAUSED"
        elif any_lid_open():
            state_text = "LID OPEN - SORTING"
        elif not valid:
            state_text = "SENSOR DATA LOST - SORTING BLOCKED"
        elif confirm_count:
            if garbage_near:
                state_text = (f"DETECTING {confirm_type.upper()} "
                              f"{confirm_count}/{CONFIRM_DETECTIONS}")
            else:
                state_text = f"{confirm_type.upper()} SEEN - BRING CLOSER"
        elif garbage_near:
            state_text = "OBJECT AT S1 - NOT PAPER/PLASTIC"
        else:
            state_text = "WAITING FOR GARBAGE"

        # ---------- FPS ----------
        now = time.time()
        dt = now - last_time
        last_time = now
        if dt > 0:
            fps = 0.9 * fps + 0.1 * (1.0 / dt) if fps else 1.0 / dt

        # ---------- prepare frame for GUI ----------
        height, width = annotated.shape[:2]
        scale = VIDEO_WIDTH / width
        resized = cv2.resize(annotated, (VIDEO_WIDTH, int(height * scale)))
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)

        with state_lock:
            vision_state["frame_rgb"] = rgb
            vision_state["state_text"] = state_text
            vision_state["fps"] = fps
            if detection:
                vision_state["detection"] = detection[0]
                vision_state["confidence"] = detection[1]

# ==================================================
# 9. GUI
# ==================================================

BG = "#14181f"
PANEL = "#1e242e"
FG = "#e6e9ef"
MUTED = "#8a93a3"
GREEN = "#2ecc71"
RED = "#e74c3c"
AMBER = "#f39c12"
BLUE = "#3498db"
GREY = "#4a5263"

FONT = "DejaVu Sans"


class DustbinGUI:

    def __init__(self, root):

        self.root = root
        self.root.title("AI Smart Dustbin")
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.root.bind("<F11>", lambda e: self.root.attributes(
            "-fullscreen", not self.root.attributes("-fullscreen")))
        self.root.bind("<Escape>", lambda e: self.root.attributes(
            "-fullscreen", False))

        self.photo = None

        style = ttk.Style()
        style.theme_use("clam")

        for name, color in (("Green", GREEN), ("Amber", AMBER), ("Red", RED)):
            style.configure(
                f"{name}.Horizontal.TProgressbar",
                troughcolor=GREY,
                background=color,
                bordercolor=PANEL,
                lightcolor=color,
                darkcolor=color,
                thickness=22
            )

        # ---------- header ----------
        header = tk.Frame(root, bg=BG)
        header.pack(fill="x", padx=12, pady=(10, 4))

        tk.Label(header, text="AI SMART DUSTBIN", bg=BG, fg=FG,
                 font=(FONT, 18, "bold")).pack(side="left")

        self.fps_label = tk.Label(header, text="FPS --", bg=BG, fg=MUTED,
                                  font=(FONT, 11))
        self.fps_label.pack(side="right")

        self.device_label = tk.Label(
            header, text=f"YOLO: {'GPU' if DEVICE == 0 else 'CPU'}   ",
            bg=BG, fg=MUTED, font=(FONT, 11))
        self.device_label.pack(side="right")

        # ---------- status banner ----------
        self.status_label = tk.Label(root, text="STARTING...", bg=GREY, fg=FG,
                                     font=(FONT, 16, "bold"), pady=8)
        self.status_label.pack(fill="x", padx=12, pady=(0, 8))

        # ---------- body: video + side panel ----------
        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True, padx=12)

        self.video_label = tk.Label(body, bg="black")
        self.video_label.pack(side="left", anchor="n")

        side = tk.Frame(body, bg=BG, width=340)
        side.pack(side="left", fill="y", padx=(12, 0))

        # Detection
        card = self.card(side, "DETECTION")
        self.detect_label = tk.Label(card, text="-", bg=PANEL, fg=FG,
                                     font=(FONT, 16, "bold"), anchor="w")
        self.detect_label.pack(fill="x")
        self.conf_label = tk.Label(card, text="Confidence: -", bg=PANEL,
                                   fg=MUTED, font=(FONT, 11), anchor="w")
        self.conf_label.pack(fill="x")

        # S1
        card = self.card(side, "S1 - GARBAGE SENSOR")
        self.s1_label = tk.Label(card, text="-- cm", bg=PANEL, fg=FG,
                                 font=(FONT, 16, "bold"), anchor="w")
        self.s1_label.pack(fill="x")
        self.s1_state = tk.Label(card, text="", bg=PANEL, fg=MUTED,
                                 font=(FONT, 11), anchor="w")
        self.s1_state.pack(fill="x")

        # Bins
        card = self.card(side, "BIN LEVELS")
        self.paper_bar, self.paper_text = self.bin_row(card, "Paper (S2)")
        self.plastic_bar, self.plastic_text = self.bin_row(card, "Plastic (S3)")

        # Lids
        card = self.card(side, "LIDS")
        lid_row = tk.Frame(card, bg=PANEL)
        lid_row.pack(fill="x")
        self.m1_lamp = self.lamp(lid_row, "PAPER")
        self.m2_lamp = self.lamp(lid_row, "PLASTIC")

        # Counters
        card = self.card(side, "SORTED")
        count_row = tk.Frame(card, bg=PANEL)
        count_row.pack(fill="x")
        self.paper_count = self.counter(count_row, "Paper")
        self.plastic_count = self.counter(count_row, "Plastic")

        # Controls
        card = self.card(side, "MANUAL CONTROL")
        grid = tk.Frame(card, bg=PANEL)
        grid.pack(fill="x")

        self.button(grid, "Open Paper", BLUE,
                    lambda: self.manual(open_lid, "m1")).grid(row=0, column=0, sticky="ew", padx=2, pady=2)
        self.button(grid, "Close Paper", GREY,
                    lambda: self.manual(close_lid, "m1")).grid(row=0, column=1, sticky="ew", padx=2, pady=2)
        self.button(grid, "Open Plastic", BLUE,
                    lambda: self.manual(open_lid, "m2")).grid(row=1, column=0, sticky="ew", padx=2, pady=2)
        self.button(grid, "Close Plastic", GREY,
                    lambda: self.manual(close_lid, "m2")).grid(row=1, column=1, sticky="ew", padx=2, pady=2)
        self.button(grid, "Close All", GREY,
                    lambda: self.manual(close_all_lids)).grid(row=2, column=0, sticky="ew", padx=2, pady=2)

        self.auto_button = self.button(grid, "AUTO: ON", GREEN, self.toggle_auto)
        self.auto_button.grid(row=2, column=1, sticky="ew", padx=2, pady=2)

        grid.columnconfigure(0, weight=1)
        grid.columnconfigure(1, weight=1)

        # ---------- log ----------
        log_frame = tk.Frame(root, bg=BG)
        log_frame.pack(fill="x", padx=12, pady=(8, 12))

        tk.Label(log_frame, text="EVENT LOG", bg=BG, fg=MUTED,
                 font=(FONT, 10, "bold"), anchor="w").pack(fill="x")

        self.log_text = tk.Text(log_frame, height=7, bg=PANEL, fg=FG,
                                font=("DejaVu Sans Mono", 10), relief="flat",
                                state="disabled", wrap="none")
        self.log_text.pack(fill="x")

        self.refresh()

    # ---------- widget builders ----------

    def card(self, parent, title):
        outer = tk.Frame(parent, bg=PANEL, padx=10, pady=8)
        outer.pack(fill="x", pady=(0, 8))
        tk.Label(outer, text=title, bg=PANEL, fg=MUTED,
                 font=(FONT, 9, "bold"), anchor="w").pack(fill="x")
        return outer

    def bin_row(self, parent, name):
        row = tk.Frame(parent, bg=PANEL)
        row.pack(fill="x", pady=3)
        top = tk.Frame(row, bg=PANEL)
        top.pack(fill="x")
        tk.Label(top, text=name, bg=PANEL, fg=FG, font=(FONT, 11),
                 anchor="w").pack(side="left")
        text = tk.Label(top, text="--", bg=PANEL, fg=MUTED, font=(FONT, 11))
        text.pack(side="right")
        bar = ttk.Progressbar(row, maximum=100, style="Green.Horizontal.TProgressbar")
        bar.pack(fill="x", pady=(2, 0))
        return bar, text

    def lamp(self, parent, name):
        label = tk.Label(parent, text=f"{name}\nCLOSED", bg=GREY, fg=FG,
                         font=(FONT, 11, "bold"), width=12, pady=6)
        label.pack(side="left", expand=True, fill="x", padx=2)
        return label

    def counter(self, parent, name):
        box = tk.Frame(parent, bg=PANEL)
        box.pack(side="left", expand=True, fill="x")
        value = tk.Label(box, text="0", bg=PANEL, fg=FG, font=(FONT, 22, "bold"))
        value.pack()
        tk.Label(box, text=name, bg=PANEL, fg=MUTED, font=(FONT, 10)).pack()
        return value

    def button(self, parent, text, color, command):
        return tk.Button(parent, text=text, command=command, bg=color, fg="white",
                         activebackground=color, activeforeground="white",
                         relief="flat", font=(FONT, 11, "bold"), pady=6,
                         cursor="hand2")

    # ---------- actions ----------

    def manual(self, func, *args):
        # Serial writes in a thread so the GUI never blocks
        threading.Thread(target=func, args=args, daemon=True).start()
        name = func.__name__.replace("_", " ").upper()
        target = {"m1": "PAPER", "m2": "PLASTIC"}.get(args[0], "") if args else ""
        log(f"MANUAL: {name} {target}".strip())

    def toggle_auto(self):
        if auto_mode.is_set():
            auto_mode.clear()
            self.auto_button.configure(text="AUTO: OFF", bg=RED, activebackground=RED)
            log("AUTO MODE OFF - manual control only")
        else:
            auto_mode.set()
            self.auto_button.configure(text="AUTO: ON", bg=GREEN, activebackground=GREEN)
            log("AUTO MODE ON")

    def on_close(self):
        global running
        running = False
        self.root.after(150, self.root.destroy)

    # ---------- periodic refresh ----------

    def refresh(self):

        if not running:
            return

        with state_lock:
            frame = vision_state["frame_rgb"]
            state_text = vision_state["state_text"]
            detection = vision_state["detection"]
            confidence = vision_state["confidence"]
            fps = vision_state["fps"]
            paper_count = vision_state["paper_count"]
            plastic_count = vision_state["plastic_count"]

        # Video
        if frame is not None:
            self.photo = ImageTk.PhotoImage(Image.fromarray(frame))
            self.video_label.configure(image=self.photo)

        # Status banner
        if "OPEN" in state_text:
            color = BLUE
        elif "LOST" in state_text or "ERROR" in state_text or "PAUSED" in state_text:
            color = RED
        elif "DETECTING" in state_text or "SEEN" in state_text or "NOT PAPER" in state_text:
            color = AMBER
        else:
            color = GREEN
        self.status_label.configure(text=state_text, bg=color)

        self.fps_label.configure(text=f"FPS {fps:.1f}")

        # Detection
        self.detect_label.configure(text=detection.upper())
        self.conf_label.configure(
            text=f"Confidence: {confidence:.2f}" if confidence else "Confidence: -")

        # Sensors
        s1, s2, s3 = distances["S1"], distances["S2"], distances["S3"]
        valid = sensors_valid()

        if not valid:
            self.s1_label.configure(text="-- cm", fg=MUTED)
            self.s1_state.configure(text="NO SENSOR DATA", fg=RED)
        elif s1 < 0:
            self.s1_label.configure(text="no echo", fg=MUTED)
            self.s1_state.configure(text="CLEAR", fg=MUTED)
        elif s1 <= S1_TRIGGER_DISTANCE:
            self.s1_label.configure(text=f"{s1:.1f} cm", fg=FG)
            self.s1_state.configure(text="GARBAGE PRESENT", fg=AMBER)
        else:
            self.s1_label.configure(text=f"{s1:.1f} cm", fg=FG)
            self.s1_state.configure(text="CLEAR", fg=MUTED)

        self.update_bin(self.paper_bar, self.paper_text, s2, S2_FULL_DISTANCE, valid)
        self.update_bin(self.plastic_bar, self.plastic_text, s3, S3_FULL_DISTANCE, valid)

        # Lids
        lids = lid_status()
        for lamp, key, name in ((self.m1_lamp, "m1", "PAPER"),
                                (self.m2_lamp, "m2", "PLASTIC")):
            if lids[key]:
                lamp.configure(text=f"{name}\nOPEN", bg=BLUE)
            else:
                lamp.configure(text=f"{name}\nCLOSED", bg=GREY)

        # Counters
        self.paper_count.configure(text=str(paper_count))
        self.plastic_count.configure(text=str(plastic_count))

        # Log
        self.drain_log()

        self.root.after(GUI_REFRESH_MS, self.refresh)

    def update_bin(self, bar, text, distance, full_limit, valid):

        if not valid:
            bar.configure(value=0, style="Amber.Horizontal.TProgressbar")
            text.configure(text="no data", fg=MUTED)
            return

        percent = fill_percent(distance, full_limit)

        if percent is None:
            bar.configure(value=0, style="Amber.Horizontal.TProgressbar")
            text.configure(text="check sensor", fg=AMBER)
            return

        state = bin_state(distance, full_limit)

        if state == "FULL":
            style, color, label = "Red.Horizontal.TProgressbar", RED, "FULL"
        elif percent >= 75:
            style, color, label = "Amber.Horizontal.TProgressbar", AMBER, f"{percent:.0f}%"
        else:
            style, color, label = "Green.Horizontal.TProgressbar", FG, f"{percent:.0f}%"

        bar.configure(value=percent, style=style)
        text.configure(text=f"{label}  ({distance:.1f} cm)", fg=color)

    def drain_log(self):

        lines = []
        while True:
            try:
                lines.append(log_queue.get_nowait())
            except queue.Empty:
                break

        if not lines:
            return

        self.log_text.configure(state="normal")
        for line in lines:
            self.log_text.insert("end", line + "\n")

        # Keep the last 300 lines
        excess = int(self.log_text.index("end-1c").split(".")[0]) - 300
        if excess > 0:
            self.log_text.delete("1.0", f"{excess + 1}.0")

        self.log_text.see("end")
        self.log_text.configure(state="disabled")

# ==================================================
# 10. START
# ==================================================

camera = cv2.VideoCapture(CAMERA_ID)

if not camera.isOpened():
    arduino.close()
    raise SystemExit("ERROR: Webcam not detected")

log("Camera connected")

threading.Thread(target=serial_reader, daemon=True).start()
threading.Thread(target=sensor_poller, daemon=True).start()

close_all_lids()

vision_thread = threading.Thread(target=vision_worker, daemon=True)
vision_thread.start()

log("System ready - waiting for garbage")

try:
    root = tk.Tk()
    DustbinGUI(root)
    root.mainloop()

# ==================================================
# 11. SHUTDOWN
# ==================================================

finally:
    running = False
    vision_thread.join(timeout=3)

    try:
        if arduino.is_open:
            close_all_lids()
            time.sleep(0.5)

            if PWM_OFF_ON_EXIT:
                serial_send("OFF")
                time.sleep(0.2)
    except Exception as error:
        print("SHUTDOWN ERROR:", error)

    camera.release()

    if arduino.is_open:
        arduino.close()

    print("\nAI SMART DUSTBIN STOPPED")
