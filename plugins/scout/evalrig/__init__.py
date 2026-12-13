"""The scenario rig: a small agent, a fake model and the grader. A test rig, not on the event path."""
import os
import sys

SCOUT_DIR = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if SCOUT_DIR not in sys.path:
    sys.path.insert(0, SCOUT_DIR)
