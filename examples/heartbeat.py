"""Tiny demo script: prints a heartbeat every 10 seconds.

Try it:  autolaunch add examples/heartbeat.py --wait-for-network --start
"""
import time

n = 0
while True:
    n += 1
    print(f"heartbeat {n}", flush=True)
    time.sleep(10)
