from XRPLib.imu import IMU
from XRPLib.board import Board
from machine import Pin
import time

# The IMU knows when the robot is sitting still. While it is at rest, the heading
# is held steady so that it cannot drift, and the gyro is quietly recalibrated.
# It takes about 1.5 seconds of stillness for the robot to count as at rest.
#
# This example shows that on the LED. Pick the robot up, turn it, set it down,
# and watch the LED and the printed heading. The motors are never driven.
#
#                             moving    quiet, not yet at rest    at rest
#   Boards with an RGB LED:   red       yellow                    green
#   XRP Beta (no RGB LED):    LED off   LED blinking              LED on

imu = IMU.get_default_imu()
board = Board.get_default_board()

# The XRP Beta has no RGB LED, so it uses the plain LED instead
has_rgb_led = hasattr(Pin.board, "BOARD_NEOPIXEL")

MOVING = 0
QUIET = 1
AT_REST = 2

def get_rest_state():
    if imu.is_at_rest():
        return AT_REST
    if imu.is_quiet():
        return QUIET
    return MOVING

def show_rest_state(state):
    if has_rgb_led:
        # Max brightness is blinding, so these colors are kept dim
        if state == AT_REST:
            board.set_rgb_led(0, 40, 0)
        elif state == QUIET:
            board.set_rgb_led(30, 18, 0)
        else:
            board.set_rgb_led(40, 0, 0)
    else:
        if state == AT_REST:
            board.led_on()
        elif state == QUIET:
            board.led_blink(5)
        else:
            board.led_off()

def stop_rest_demo():
    # Turn the LEDs off again
    if has_rgb_led:
        board.set_rgb_led(0, 0, 0)
    board.led_off()

def run_rest_demo():
    last_state = None
    last_at_rest = None
    try:
        while True:
            state = get_rest_state()
            # Only update the LED when the state changes
            if state != last_state:
                show_rest_state(state)
                last_state = state
            # Only print when the robot comes to rest or leaves it
            at_rest = state == AT_REST
            if at_rest != last_at_rest:
                if at_rest:
                    # Round first, then wrap, so that 359.99 prints as 0.0 and not 360.0
                    heading = round(imu.get_heading(), 1) % 360
                    print("At rest. Heading held at", heading, "degrees")
                else:
                    print("Moving")
                last_at_rest = at_rest
            time.sleep(0.02)
    finally:
        stop_rest_demo()

run_rest_demo()
