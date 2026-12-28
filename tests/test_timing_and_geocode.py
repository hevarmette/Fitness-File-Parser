from __future__ import annotations

import logging
from unittest.mock import patch

import requests

from parse_fit_watch import reverse_geocode
from timing_log import StageTimer, configure_logging, is_timing_enabled


def test_reverse_geocode_timeout_passed_and_handled() -> None:
    """Verify that reverse_geocode specifies a timeout and gracefully handles timeouts."""
    with patch("requests.get") as mock_get, patch("time.sleep"):
        mock_get.side_effect = requests.Timeout("Connection timed out")

        city, county = reverse_geocode(37.7749, -122.4194)

        assert city is None
        assert county is None
        mock_get.assert_called_once()
        assert mock_get.call_args.kwargs.get("timeout") == 5


def test_timing_log_disabled_by_default() -> None:
    """Verify that StageTimer is a no-op when verbose is not enabled."""
    configure_logging(verbose=False)
    assert not is_timing_enabled()

    with patch("faulthandler.dump_traceback_later") as mock_dump:
        timer = StageTimer("test.fit", watch_hangs=True)
        elapsed = timer.lap("some_stage", rows=100)
        timer.finish()

        assert elapsed == 0.0
        mock_dump.assert_not_called()


def test_timing_log_enabled_verbose() -> None:
    """Verify that configure_logging(verbose=True) enables StageTimer diagnostics."""
    configure_logging(level=logging.DEBUG, verbose=True)
    assert is_timing_enabled()

    timer = StageTimer("test.fit", watch_hangs=False)
    elapsed = timer.lap("some_stage", rows=10)
    assert elapsed >= 0.0
    timer.finish()

    # Reset back to False so subsequent tests aren't affected
    configure_logging(verbose=False)
    assert not is_timing_enabled()
