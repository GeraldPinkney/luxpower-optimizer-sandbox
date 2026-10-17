#!/bin/bash
# Stage 0 trial logger: logs the last completed operating day (02:00 -> 02:00)
# against the optimizer's published expectation. READ-ONLY w.r.t. the inverter.
/opt/hermes/.venv/bin/python3 /opt/data/scripts/luxpower_optimizer_trial_log.py
