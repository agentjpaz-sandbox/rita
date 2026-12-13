"""Exit codes of the review CLI. Callers program against these; only 0 is a pass.

The pipeline numbers (2, 3, 4, 6, 7) and the verdict numbers (0, 10, 5) are the source pipeline's
and its gate adapter's, kept so existing callers do not need a new table.
"""

CLEAN = 0  # complete, verdict clean, receipt written
NOTHING_TO_REVIEW = 2  # the diff is empty; no verdict, no receipt
INCOMPLETE = 3  # a lens, the synthesizer, a verifier batch or the signer did not finish; no verdict, no receipt
TIMEOUTS_DO_NOT_FIT = 4  # the per-lens caps add up to more than the run timeout; nothing ran
BAD_REQUEST = 5  # bad arguments or configuration (unknown lens, no signing key, same-session reviewer)
NO_SLOT = 6  # reserved: no review slot within the wait (admission is not ported)
BATCH_PENDING = 7  # reserved: incremental batch done, lenses pending (incremental mode is not ported)
BLOCKING = 10  # complete, verdict blocking, receipt written
RECEIPT_INVALID = 11  # verify-receipt: the receipt must not be relied on

MEANING = {
    CLEAN: "clean",
    NOTHING_TO_REVIEW: "nothing to review",
    INCOMPLETE: "incomplete",
    TIMEOUTS_DO_NOT_FIT: "timeouts do not fit the run timeout",
    BAD_REQUEST: "bad request",
    NO_SLOT: "no review slot (reserved)",
    BATCH_PENDING: "batch pending (reserved)",
    BLOCKING: "blocking findings",
    RECEIPT_INVALID: "receipt invalid",
}
