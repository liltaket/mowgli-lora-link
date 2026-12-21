"""Monte Carlo simulation of the RTCM correction link in a garden.

Simulation only: every result depends on the propagation, receiver and
traffic assumptions documented in docs/research/RF_SIMULATION.md.  Calibrate
with ``range_probe`` field logs (``python -m tools.rf_sim fit``) before relying
on any number.
"""
