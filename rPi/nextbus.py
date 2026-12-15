#!/usr/bin/env python3
"""Polls the WMATA GTFS realtime bus feed and drives a two-tube nixie display via GPIO."""

import time
from datetime import datetime
import requests
import RPi.GPIO as GPIO

# --- Configuration -----------------------------------------------------------
WMATA_API_KEY        = '6ee4fbf9b52d4b21ac20ccd77fe1bac8'
WMATA_STOP_ID        = '1002006'
WMATA_ENDPOINT       = 'https://api.wmata.com/gtfs/bus-gtfsrt-tripupdates.pb'

POLL_INTERVAL        = 30   # seconds between API polls (the feed is ~450 KB)
REFRESH_INTERVAL     = 5    # seconds between display updates and retries after an API error
MAX_DATA_AGE         = 120  # blank the display once the last good data is older than this (seconds)
CATHODE_EX_INTERVAL  = 600  # seconds between cathode exercise cycles (10 min)
CATHODE_EX_STEP      = 0.15 # seconds each digit stays lit during the exercise (plus FRAME_GAP)

MIN_MINUTES          = 3    # ignore buses arriving sooner than this
PERIOD_WINDOW        = 15   # right period lights when another bus is within this many minutes

QUIET_START          = 1    # hour (24h) to blank display
QUIET_END            = 7    # hour (24h) to resume display

# --- GPIO --------------------------------------------------------------------
CLK_PIN  = 17
DATA_PIN = 27
NUM_BITS = 22
BIT_DELAY = 0.000010  # 10 µs half-period
FRAME_GAP = 0.05      # seconds to wait after each frame; the STM8 misses bits while updating its outputs

# Bit mapping (MSB first):
#   bit 21 = Rp   bit 20 = R9  ...  bit 11 = R0
#   bit 10 = Lp   bit  9 = L9  ...  bit  0 = L0
_RIGHT_PERIOD_BIT = 21
_LEFT_PERIOD_BIT  = 10


def number_to_code(n, right_period=False, left_period=False):
    """Convert 0-99 to a 22-bit nixie code.

    Tens digit -> left tube  (L0-L9, bits 0-9).
    Units digit -> right tube (R0-R9, bits 11-20).
    Single-digit numbers leave the left tube dark.
    """
    if not 0 <= n <= 99:
        raise ValueError(f"Number must be 0-99, got {n}")
    right_digit = n % 10
    left_digit  = n // 10
    code = 1 << (11 + right_digit)
    if left_digit:
        code |= 1 << left_digit
    if right_period:
        code |= 1 << _RIGHT_PERIOD_BIT
    if left_period:
        code |= 1 << _LEFT_PERIOD_BIT
    return code


def send_code(code):
    for i in range(NUM_BITS - 1, -1, -1):  # MSB first
        bit = (code >> i) & 1
        GPIO.output(DATA_PIN, bit)
        time.sleep(BIT_DELAY)
        GPIO.output(CLK_PIN, GPIO.HIGH)
        time.sleep(BIT_DELAY)
        GPIO.output(CLK_PIN, GPIO.LOW)
        time.sleep(BIT_DELAY)
    time.sleep(FRAME_GAP)


def cathode_exercise():
    """Light every digit one tube at a time, then both periods, then blank.

    Stepped from here rather than with the STM8's built-in exercise command
    (0x155555), so that if the STM8 resets partway (leaving only Rp lit) the
    next digit recovers it. One tube at a time keeps the supply load low.
    """
    for first_bit in (0, 11):  # L0, R0
        for d in range(10):
            send_code(1 << (first_bit + d))
            time.sleep(CATHODE_EX_STEP)
    send_code((1 << _LEFT_PERIOD_BIT) | (1 << _RIGHT_PERIOD_BIT))
    time.sleep(CATHODE_EX_STEP)
    send_code(0)


# --- WMATA -------------------------------------------------------------------
def _varint(buf, i):
    value = shift = 0
    while True:
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, i
        shift += 7


def _fields(buf):
    """Yield (field number, value) for each field of a protobuf message."""
    i = 0
    while i < len(buf):
        tag, i = _varint(buf, i)
        wire = tag & 7
        if wire == 0:
            value, i = _varint(buf, i)
        else:
            if wire == 2:
                size, i = _varint(buf, i)
            elif wire == 1:
                size = 8
            elif wire == 5:
                size = 4
            else:
                raise ValueError(f'Unsupported protobuf wire type {wire}')
            if i + size > len(buf):
                raise ValueError('Truncated protobuf message')
            value = buf[i:i + size]
            i += size
        yield tag >> 3, value


def parse_arrivals(feed, stop_id):
    """Return (feed timestamp, sorted [(arrival time, route), ...]) for one stop.

    Field numbers are from gtfs-realtime.proto. Times are Unix seconds.
    """
    stop = stop_id.encode()
    timestamp = 0
    arrivals = []
    for num, msg in _fields(feed):
        if num == 1:                              # FeedMessage.header
            timestamp = dict(_fields(msg)).get(3, 0)
        elif num == 2 and stop in msg:            # FeedMessage.entity; skip other stops cheaply
            update = dict(_fields(msg)).get(3)    # FeedEntity.trip_update
            if update is None:
                continue
            parts = list(_fields(update))
            trip = next((dict(_fields(v)) for k, v in parts if k == 1), {})
            if trip.get(4, 0) in (3, 7):          # trip CANCELED / DELETED
                continue
            route = trip.get(5, b'?').decode()
            for k, v in parts:
                if k != 2:                        # TripUpdate.stop_time_update
                    continue
                stu = dict(_fields(v))
                if stu.get(4) != stop or stu.get(5, 0) in (1, 2):  # SKIPPED / NO_DATA
                    continue
                when = (dict(_fields(stu.get(2, b''))).get(2)      # arrival.time
                        or dict(_fields(stu.get(3, b''))).get(2))  # departure.time
                if when:
                    arrivals.append((when, route))
    return timestamp, sorted(arrivals)


def fetch_arrivals():
    resp = requests.get(
        WMATA_ENDPOINT,
        headers={'api_key': WMATA_API_KEY},
        timeout=10,
    )
    resp.raise_for_status()
    timestamp, arrivals = parse_arrivals(resp.content, WMATA_STOP_ID)
    age = time.time() - timestamp
    if age > MAX_DATA_AGE:
        raise ValueError(f'Feed is stale ({age:.0f} s old)')
    return arrivals


def current_predictions(arrivals):
    """Convert arrival times to whole minutes from now, dropping departed buses."""
    now = time.time()
    return [{'RouteID': route, 'Minutes': int((when - now) // 60)}
            for when, route in arrivals if when >= now]


# --- Main loop ---------------------------------------------------------------
def main():
    GPIO.setmode(GPIO.BCM)
    GPIO.setup(DATA_PIN, GPIO.OUT, initial=GPIO.LOW)  # DATA before CLK so any CLK glitch samples 0
    GPIO.setup(CLK_PIN,  GPIO.OUT, initial=GPIO.LOW)
    time.sleep(0.1)  # let lines settle before clocking anything into the STM8
    send_code(0)     # flush any partial frame accumulated during GPIO init
    time.sleep(0.1)
    send_code(0)     # second flush for safety

    last_cathode_ex = time.monotonic()  # first exercise fires after CATHODE_EX_INTERVAL
    last_fetch = None   # time of the last successful fetch
    arrivals = []
    last_status = None

    try:
        while True:
            now = time.monotonic()

            # Blank display during quiet hours (no cathode exercise either)
            if QUIET_START <= datetime.now().hour < QUIET_END:
                send_code(0)
                time.sleep(REFRESH_INTERVAL)
                continue

            # Cathode exercise every CATHODE_EX_INTERVAL seconds
            if now - last_cathode_ex >= CATHODE_EX_INTERVAL:
                print('Running cathode exercise', flush=True)
                cathode_exercise()
                last_cathode_ex = now
                continue

            # Poll WMATA; after an error, retry on the next refresh
            if last_fetch is None or now - last_fetch >= POLL_INTERVAL:
                try:
                    arrivals = fetch_arrivals()
                    last_fetch = time.monotonic()
                except Exception as e:
                    print(f'API error: {e}', flush=True)
                    if last_fetch is None or time.monotonic() - last_fetch > MAX_DATA_AGE:
                        arrivals = []

            predictions = current_predictions(arrivals)
            next_bus = next((p for p in predictions if p['Minutes'] >= MIN_MINUTES), None)

            if next_bus is None:
                send_code(0)  # also clears the period the STM8 lights if it resets
                status = f'No bus arriving in >= {MIN_MINUTES} minutes'
            else:
                minutes = min(next_bus['Minutes'], 99)
                following_bus = next(
                    (p for p in predictions
                     if p is not next_bus and p['Minutes'] <= PERIOD_WINDOW),
                    None
                )
                right_period = next_bus['Minutes'] < PERIOD_WINDOW and following_bus is not None

                send_code(number_to_code(minutes, right_period=right_period, left_period=True))
                time.sleep(0.25)
                send_code(number_to_code(minutes, right_period=right_period, left_period=False))

                status = f'Next bus ({next_bus["RouteID"]}): {minutes} min'
                if following_bus:
                    status += f'  |  Following bus ({following_bus["RouteID"]}): {following_bus["Minutes"]} min'

            if status != last_status:
                print(status, flush=True)
                last_status = status

            time.sleep(REFRESH_INTERVAL)

    except KeyboardInterrupt:
        print('\nStopped.')
    finally:
        GPIO.cleanup()


if __name__ == '__main__':
    main()
