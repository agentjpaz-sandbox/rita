"""One spend ledger: every model call becomes one meter row, priced from one table.

Missing data is never headroom: an unknown model has a null cost (never zero), and a budget
check with stale, missing or unpriced spend answers "over budget".
"""
