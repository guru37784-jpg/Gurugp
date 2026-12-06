#include <Wire.h>
#include <Adafruit_PWMServoDriver.h>

// ==================================================
// AI SMART DUSTBIN - PCA9685 SERVOS + 3 ULTRASONIC SENSORS
// YOLO runs on Jetson Nano; Arduino drives servos and reports distances.
//
// PCA9685: SDA -> A4, SCL -> A5 (Uno/Nano), VCC -> 5V
//          V+  -> external 5-6V servo supply (common GND with Arduino)
// Motor 1 (Paper)   -> PCA9685 Channel 0
// Motor 2 (Plastic) -> PCA9685 Channel 1
//
// Serial commands (9600 baud, newline terminated, case-insensitive):
//   PING            -> ARDUINO ONLINE
//   M1 <angle>      -> move channel 0
//   M2 <angle>      -> move channel 1
//   BOTH <angle>    -> move both
//   CENTER          -> both to 90
//   SWEEP           -> sweep both 0..180..0
//   OFF             -> cut PWM to both channels
//   READ            -> S1:<cm>,S2:<cm>,S3:<cm>   (-1 = no echo)
//   HELP            -> command list
// ==================================================

Adafruit_PWMServoDriver pwm = Adafruit_PWMServoDriver(0x40);

const int SERVO_FREQ = 50;

// Pulse range in PCA9685 ticks (4096 per 20 ms period)
// 102 ticks ~ 0.5 ms, 512 ticks ~ 2.5 ms
// Copy these from your PCA9685 test sketch if you calibrated different values
const int SERVOMIN = 102;
const int SERVOMAX = 512;

const int MOTOR1_CHANNEL = 0;   // Paper
const int MOTOR2_CHANNEL = 1;   // Plastic

// HC-SR04 sensors: S1 (garbage), S2 (paper bin), S3 (plastic bin)
const int trigPins[3] = {4, 6, 8};
const int echoPins[3] = {5, 7, 9};

int currentAngle[2] = {90, 90};

// ==================================================
// SERVO HELPERS
// ==================================================

int angleToPulse(int angle) {
  angle = constrain(angle, 0, 180);
  return map(angle, 0, 180, SERVOMIN, SERVOMAX);
}

void moveServo(int channel, int angle, bool report = true) {
  angle = constrain(angle, 0, 180);
  pwm.setPWM(channel, 0, angleToPulse(angle));

  if (channel == MOTOR1_CHANNEL) currentAngle[0] = angle;
  if (channel == MOTOR2_CHANNEL) currentAngle[1] = angle;

  if (report) {
    Serial.print("Channel ");
    Serial.print(channel);
    Serial.print(" moved to ");
    Serial.print(angle);
    Serial.println(" degrees");
  }
}

void servoOff(int channel) {
  // Full OFF bit: no pulses, servo goes limp
  pwm.setPWM(channel, 0, 4096);
}

// ==================================================
// ULTRASONIC
// ==================================================

float readDistance(int index) {
  digitalWrite(trigPins[index], LOW);
  delayMicroseconds(3);
  digitalWrite(trigPins[index], HIGH);
  delayMicroseconds(10);
  digitalWrite(trigPins[index], LOW);

  unsigned long duration = pulseIn(echoPins[index], HIGH, 30000UL);
  if (duration == 0) return -1.0;

  return duration * 0.0343 / 2.0;
}

void readAllSensors() {
  float d[3];

  for (int i = 0; i < 3; i++) {
    d[i] = readDistance(i);
    delay(30);   // let echoes die down before next sensor
  }

  Serial.print("S1:");
  Serial.print(d[0], 1);
  Serial.print(",S2:");
  Serial.print(d[1], 1);
  Serial.print(",S3:");
  Serial.println(d[2], 1);
}

// ==================================================
// HELP
// ==================================================

void printHelp() {
  Serial.println("COMMANDS: PING | M1 <0-180> | M2 <0-180> | BOTH <0-180> | CENTER | SWEEP | OFF | READ | HELP");
}

// ==================================================
// SETUP
// ==================================================

void setup() {
  Serial.begin(9600);
  Serial.setTimeout(150);

  pwm.begin();
  pwm.setOscillatorFrequency(27000000);
  pwm.setPWMFreq(SERVO_FREQ);
  delay(10);

  for (int i = 0; i < 3; i++) {
    pinMode(trigPins[i], OUTPUT);
    pinMode(echoPins[i], INPUT);
    digitalWrite(trigPins[i], LOW);
  }

  // Start with PWM off; the Jetson script sends the closed angles on startup
  servoOff(MOTOR1_CHANNEL);
  servoOff(MOTOR2_CHANNEL);

  Serial.println("AI SMART DUSTBIN READY");
  Serial.println("PCA9685 SERVO DRIVER - CH0 PAPER, CH1 PLASTIC");
  Serial.println("3 ULTRASONIC SENSORS READY");
}

// ==================================================
// LOOP
// ==================================================

void loop() {
  if (!Serial.available()) return;

  String command = Serial.readStringUntil('\n');
  command.trim();
  command.toUpperCase();

  if (command.length() == 0) return;

  if (command == "PING") {
    Serial.println("ARDUINO ONLINE");
  }
  else if (command == "READ") {
    readAllSensors();
  }
  else if (command.startsWith("M1 ")) {
    moveServo(MOTOR1_CHANNEL, command.substring(3).toInt());
  }
  else if (command.startsWith("M2 ")) {
    moveServo(MOTOR2_CHANNEL, command.substring(3).toInt());
  }
  else if (command.startsWith("BOTH ")) {
    int angle = command.substring(5).toInt();
    moveServo(MOTOR1_CHANNEL, angle, false);
    moveServo(MOTOR2_CHANNEL, angle, false);
    Serial.print("Both motors moved to ");
    Serial.print(constrain(angle, 0, 180));
    Serial.println(" degrees");
  }
  else if (command == "CENTER") {
    moveServo(MOTOR1_CHANNEL, 90, false);
    moveServo(MOTOR2_CHANNEL, 90, false);
    Serial.println("Both motors centered");
  }
  else if (command == "SWEEP") {
    for (int a = 0; a <= 180; a += 10) {
      moveServo(MOTOR1_CHANNEL, a, false);
      moveServo(MOTOR2_CHANNEL, a, false);
      delay(150);
    }
    for (int a = 180; a >= 0; a -= 10) {
      moveServo(MOTOR1_CHANNEL, a, false);
      moveServo(MOTOR2_CHANNEL, a, false);
      delay(150);
    }
    Serial.println("SWEEP COMPLETE");
  }
  else if (command == "OFF") {
    servoOff(MOTOR1_CHANNEL);
    servoOff(MOTOR2_CHANNEL);
    Serial.println("PWM OFF");
  }
  else if (command == "HELP") {
    printHelp();
  }
  else {
    Serial.print("Invalid command: ");
    Serial.println(command);
  }
}
