"""Manually run the self-heal watchdog (ensure_alive.py) in this session.

The real keep-alive mechanism is the Scheduled Task `WecomReaderWatch`
(+ Startup folder VBS) which runs ensure_alive.py every minute and starts
live_daemon / viewer_server when missing.
"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

if __name__ == "__main__":
    import ensure_alive
    ensure_alive.main()
    print("ensure_alive done")
