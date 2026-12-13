"""Headroom router: pick a model pool for a task by live headroom.

Two separate inputs decide whether a pool takes work, and neither stands in for the other:

- the availability latch (availability.py): "is this engine known to be out?" No record means
  "not known to be out". It never means there is room.
- the capacity reading (pools.py): "is this pool known to have room?" A missing, malformed or
  stale reading means no capacity. Missing data is never headroom.
"""
