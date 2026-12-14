#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Serial -> LSL bridge for the STM32 ADS112C04 BioAmp firmware.

Frame:  C7 7C  frame_counter  [per channel: DCNT(u8)? value(int16 BE) error(u32 BE)]  01
  - DCNT is present unless the firmware was built with ADS_ENABLE_DCNT=0.
  - value is a SIGNED int16 (no +32768 offset).
  - error != 0 means the sample is invalid (the value is a retained old one).
The STM32 streams on its own: this bridge sends NO commands.
"""

import math
import struct
import time
import serial
from pylsl import StreamInfo, StreamOutlet

# ---------- CONFIGURE THIS ----------
PORT = "COM12"
BAUD = 2000000             # firmware default
NUM_CHANNELS = 8           # must equal EMG_CHANNELS in the firmware
DCNT_ENABLED = True        # False only if the firmware has ADS_ENABLE_DCNT=0
SAMPLE_RATE = 1000.0       # nominal LSL rate: replace with the measured frames/s printed below
CONVERT_TO_MV = True       # True: push mV (count * 0.0625). False: push signed counts.
NO_DATA_WARN_S = 3.0
# ------------------------------------

SYNC = b"\xc7\x7c"
END_BYTE = 0x01
MV_PER_COUNT = 0.0625      # Vref 2.048 V, gain 1; does not include the BioAmp analog gain

CH_FMT = ("BhI" if DCNT_ENABLED else "hI")
CH_STRIDE = 3 if DCNT_ENABLED else 2
PAYLOAD = struct.Struct(">" + CH_FMT * NUM_CHANNELS)
PACKET_LEN = 3 + PAYLOAD.size + 1       # 4 + 7N with DCNT, 4 + 6N without


def extract_packets(buf: bytearray):
    """Return all complete valid frames from buf (modified in place)."""
    packets = []
    while True:
        i = buf.find(SYNC)
        if i < 0:
            if len(buf) > 1:
                del buf[:-1]          # keep the last byte: it may be a split sync
            break
        if i > 0:
            del buf[:i]
        if len(buf) < PACKET_LEN:
            break
        if buf[PACKET_LEN - 1] == END_BYTE:
            packets.append(bytes(buf[:PACKET_LEN]))
            del buf[:PACKET_LEN]
        else:
            del buf[:1]               # false header: resync one byte later
    return packets


def decode(packet: bytes):
    counter = packet[2]
    fields = PAYLOAD.unpack(packet[3:-1])
    offset = 1 if DCNT_ENABLED else 0
    raw_values = fields[offset::CH_STRIDE]
    errors = fields[CH_STRIDE - 1::CH_STRIDE]
    factor = MV_PER_COUNT if CONVERT_TO_MV else 1.0
    # Invalid samples become NaN so retained old values are never mistaken for data.
    values = [float("nan") if e else float(v) * factor for v, e in zip(raw_values, errors)]
    return counter, values, errors


def main():
    print(f"Opening {PORT} at {BAUD} baud ({NUM_CHANNELS} ch, DCNT {'on' if DCNT_ENABLED else 'off'}, "
          f"{PACKET_LEN} bytes/frame)...")
    ser = serial.Serial(PORT, BAUD, timeout=0.02)
    ser.reset_input_buffer()

    unit = "mV" if CONVERT_TO_MV else "counts"
    info = StreamInfo("EMG_Stream", "EMG", NUM_CHANNELS, SAMPLE_RATE, "float32", "stm32-ads112c04")
    chans = info.desc().append_child("channels")
    for i in range(NUM_CHANNELS):
        ch = chans.append_child("channel")
        ch.append_child_value("label", f"EMG{i + 1}")
        ch.append_child_value("unit", unit)
        ch.append_child_value("type", "EMG")
    outlet = StreamOutlet(info)
    print(f"LSL stream 'EMG_Stream' created ({NUM_CHANNELS} ch, {SAMPLE_RATE} Hz nominal, {unit}). "
          "Waiting for frames (no START command needed)...")

    buf = bytearray()
    total = 0
    frame_gaps = 0
    invalid = [0] * NUM_CHANNELS
    last_counter = None
    last_packet_time = time.time()
    last_report = time.time()
    count_at_report = 0

    try:
        while True:
            data = ser.read(min(65536, max(1, ser.in_waiting)))
            now = time.time()
            if data:
                buf.extend(data)
                for packet in extract_packets(buf):
                    counter, values, errors = decode(packet)
                    if last_counter is not None:
                      missed = (counter - last_counter - 1) & 0xFF
                      for _ in range(missed):
                          outlet.push_sample([float("nan")] * NUM_CHANNELS)
                      frame_gaps += missed
                    last_counter = counter
                    outlet.push_sample(values)
                    total += 1
                    last_packet_time = now
                    if last_counter is not None:
                        frame_gaps += (counter - last_counter - 1) & 0xFF
                    last_counter = counter
                    for ch, e in enumerate(errors):
                        if e:
                            invalid[ch] += 1

            if now - last_report >= 1.0:
                if now - last_packet_time > NO_DATA_WARN_S:
                    print("!! No valid frames. Check port/baud, that no other program holds the port, "
                          "and that NUM_CHANNELS / DCNT_ENABLED match the firmware "
                          f"(expected {PACKET_LEN} bytes per frame).")
                else:
                    rate = (total - count_at_report) / (now - last_report)
                    bad = ", ".join(f"CH{i + 1}:{n}" for i, n in enumerate(invalid) if n) or "none"
                    print(f"  pushed {total} frames (~{rate:.0f}/s), serial frame gaps >= {frame_gaps}, "
                          f"invalid samples: {bad}")
                count_at_report = total
                last_report = now
    finally:
        ser.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopping bridge.")
