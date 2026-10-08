from types import SimpleNamespace

from rtd_logger.clock_sync import ClockSyncChecker


def test_systemd_marker_confirms_sync_without_starting_timedatectl(tmp_path):
    marker = tmp_path / "synchronized"
    marker.touch()
    calls = []
    checker = ClockSyncChecker(marker_path=marker, monotonic=lambda: 0.0,
                               run=lambda *args, **kwargs: calls.append(args))

    assert checker.is_synchronized() is True
    assert calls == []


def test_timedatectl_result_is_cached_and_checked_again_after_expiry(tmp_path):
    now = [0.0]
    results = [SimpleNamespace(returncode=0, stdout="yes\n"),
               SimpleNamespace(returncode=0, stdout="no\n")]
    calls = []

    def run(*args, **kwargs):
        calls.append((args, kwargs))
        return results.pop(0)

    checker = ClockSyncChecker(marker_path=tmp_path / "missing", cache_seconds=30,
                               monotonic=lambda: now[0], run=run)
    assert checker.is_synchronized() is True
    now[0] = 10
    assert checker.is_synchronized() is True
    assert len(calls) == 1
    now[0] = 31
    assert checker.is_synchronized() is False
    assert len(calls) == 2
    assert tuple(calls[0][0][0]) == ("timedatectl", "show", "--property=NTPSynchronized", "--value")
