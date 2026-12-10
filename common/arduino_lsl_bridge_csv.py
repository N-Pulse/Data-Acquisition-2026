#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Serial -> LSL bridge for the BioAmp V2 / ADS112C04 Arduino Mega 2560 firmware.

Packet (20 bytes for 8 channels):
    C7 7C  counter  [uint16 big-endian] x 8  01
Encoded value = signed ADC count + 32768.
ADC count * 0.0625 = differential ADC mV.

The Mega resets when the serial port is opened and runs I2C setup for
all ADCs, so START must only be sent after a boot wait.
"""

import time
import serial
from pylsl import StreamInfo, StreamOutlet

# ---------- CONFIGURE THIS ----------
PORT = "COM14"
BAUD = 250000              # must equal SERIAL_BAUD in the firmware
NUM_CHANNELS = 8           # must equal NUM_CHANNELS in the firmware
SAMPLE_RATE = 500.0        # nominal LSL rate; set OUTPUT_HZ=500 in the firmware to match
CONVERT_TO_MV = True       # True: push mV (count * 0.0625). False: push signed counts.
BOOT_WAIT_S = 3.0          # Mega reboot + ADC configuration time after opening the port
START_RETRY_S = 2.0        # resend START if no packet has arrived for this long
NO_DATA_WARN_S = 3.0
# ------------------------------------

SYNC1, SYNC2, END_BYTE = 0xC7, 0x7C, 0x01
HEADER = bytes([SYNC1, SYNC2])
PACKET_LEN = 3 + 2 * NUM_CHANNELS + 1   # 20 for 8 channels
MIDPOINT = 32768
MV_PER_COUNT = 0.0625


def extract_packets(buf: bytearray):
    """Pull every complete, valid packet out of buf (modified in place).

    A packet is accepted only if it starts with C7 7C AND its last byte is 01,
    so a stray C7 7C inside the data does not break alignment.
    """
    packets = []
    while True:
        i = buf.find(HEADER)
        if i < 0:
            if len(buf) > 1:
                del buf[:-1]          # keep last byte: may be the start of a header
            break
        if i > 0:
            del buf[:i]               # drop garbage before the header
        if len(buf) < PACKET_LEN:
            break                     # wait for the rest of the packet
        if buf[PACKET_LEN - 1] == END_BYTE:
            packets.append(bytes(buf[:PACKET_LEN]))
            del buf[:PACKET_LEN]
        else:
            del buf[:1]               # false header, resync one byte later
    return packets


def decode(packet: bytes):
    counter = packet[2]
    values = []
    for ch in range(NUM_CHANNELS):
        raw = (packet[3 + 2 * ch] << 8) | packet[4 + 2 * ch]
        count = raw - MIDPOINT
        values.append(count * MV_PER_COUNT if CONVERT_TO_MV else float(count))
    return counter, values


def main():
    print(f"Opening {PORT} at {BAUD} baud...")
    ser = serial.Serial(PORT, BAUD, timeout=0.1)

    print(f"Waiting {BOOT_WAIT_S:.0f} s for the Mega to reboot and configure the ADCs...")
    time.sleep(BOOT_WAIT_S)
    ser.reset_input_buffer()

    unit = "mV" if CONVERT_TO_MV else "counts"
    info = StreamInfo("EMG_Stream", "EMG", NUM_CHANNELS, SAMPLE_RATE, "float32", "mega-ads112c04")
    chans = info.desc().append_child("channels")
    for i in range(NUM_CHANNELS):
        ch = chans.append_child("channel")
        ch.append_child_value("label", f"EMG{i + 1}")
        ch.append_child_value("unit", unit)
        ch.append_child_value("type", "EMG")
    outlet = StreamOutlet(info)
    print(f"LSL stream 'EMG_Stream' created ({NUM_CHANNELS} ch, {SAMPLE_RATE} Hz nominal, {unit}).")

    ser.write(b"START\n")
    ser.flush()
    print("Sent START")
    last_start = time.time()

    buf = bytearray()
    total = 0
    arduino_gaps = 0           # frames the firmware skipped/dropped (from the counter)
    last_counter = None
    last_packet_time = time.time()
    last_report = time.time()
    count_at_report = 0

    try:
        while True:
            data = ser.read(max(1, ser.in_waiting))
            now = time.time()
            if data:
                buf.extend(data)
                for packet in extract_packets(buf):
                    counter, values = decode(packet)
                    outlet.push_sample(values)
                    total += 1
                    last_packet_time = now
                    if last_counter is not None:
                        arduino_gaps += (counter - last_counter - 1) & 0xFF
                    last_counter = counter

            # Nothing received: the START may have been lost, so resend it.
            if now - last_packet_time > START_RETRY_S and now - last_start > START_RETRY_S:
                ser.write(b"START\n")
                ser.flush()
                last_start = now
                print("No packets yet - resent START")

            if now - last_report >= 1.0:
                if now - last_packet_time > NO_DATA_WARN_S:
                    print("!! No valid packets. Check port/baud, that no other program "
                          "holds the port, and that the firmware passed its ADC scan "
                          "(a fast-blinking LED means it found the wrong number of ADCs).")
                else:
                    rate = (total - count_at_report) / (now - last_report)
                    print(f"  pushed {total} samples (~{rate:.0f} Hz), firmware gaps: {arduino_gaps}")
                count_at_report = total
                last_report = now
    finally:
        try:
            ser.write(b"STOP\n")
            ser.close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopping bridge.")