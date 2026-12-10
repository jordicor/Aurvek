"""Recoverable native voice failures with safe, public error codes."""


class LiveContinuityError(RuntimeError):
    code = "live_continuity_unconfirmed"


class LiveCaptureRetentionError(LiveContinuityError):
    code = "live_capture_retention_failed"
