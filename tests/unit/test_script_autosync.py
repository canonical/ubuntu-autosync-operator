import errno
import importlib.util
import io
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

SCRIPT_PATH = Path(__file__).resolve().parents[2] / "src" / "script" / "autosync"


class FakeStdout:
    def detach(self):
        return self

    def writable(self):
        return True

    def seekable(self):
        return False

    def readable(self):
        return False

    @property
    def closed(self):
        return False

    def flush(self):
        return None

    def close(self):
        return None


class FakeLogFile:
    def __init__(self):
        self.closed = False

    def write(self, data):
        return len(data)

    def flush(self):
        return None

    def close(self):
        self.closed = True


def load_script_module(monkeypatch):
    apt_pkg = ModuleType("apt_pkg")
    apt_pkg.init = lambda: None
    apt_pkg.TagFile = object
    apt_pkg.parse_depends = lambda value: []
    apt_pkg.version_compare = lambda left, right: 0
    monkeypatch.setitem(sys.modules, "apt_pkg", apt_pkg)

    debian = ModuleType("debian")
    debian.deb822 = object()
    monkeypatch.setitem(sys.modules, "debian", debian)

    # Mirror the real hierarchy: neither inherits from OSError.
    httplib2 = ModuleType("httplib2")
    httplib2.HttpLib2Error = type("HttpLib2Error", (Exception,), {})
    httplib2_socks = ModuleType("httplib2.socks")
    httplib2_socks.ProxyError = type("ProxyError", (Exception,), {})
    httplib2.socks = httplib2_socks
    monkeypatch.setitem(sys.modules, "httplib2", httplib2)
    monkeypatch.setitem(sys.modules, "httplib2.socks", httplib2_socks)

    launchpadlib = ModuleType("launchpadlib")
    launchpadlib_launchpad = ModuleType("launchpadlib.launchpad")

    class FakeLaunchpad:
        @staticmethod
        def login_with(*args, **kwargs):
            return None

    launchpadlib_launchpad.Launchpad = FakeLaunchpad
    monkeypatch.setitem(sys.modules, "launchpadlib", launchpadlib)
    monkeypatch.setitem(sys.modules, "launchpadlib.launchpad", launchpadlib_launchpad)

    lazr = ModuleType("lazr")
    restfulclient = ModuleType("lazr.restfulclient")
    restfulclient_errors = ModuleType("lazr.restfulclient.errors")
    restfulclient_errors.ServerError = type("ServerError", (Exception,), {})
    monkeypatch.setitem(sys.modules, "lazr", lazr)
    monkeypatch.setitem(sys.modules, "lazr.restfulclient", restfulclient)
    monkeypatch.setitem(sys.modules, "lazr.restfulclient.errors", restfulclient_errors)

    ubuntutools = ModuleType("ubuntutools")
    ubuntutools_archive = ModuleType("ubuntutools.archive")
    ubuntutools_archive.DownloadError = type("DownloadError", (Exception,), {})
    ubuntutools_archive.SourcePackage = object
    monkeypatch.setitem(sys.modules, "ubuntutools", ubuntutools)
    monkeypatch.setitem(sys.modules, "ubuntutools.archive", ubuntutools_archive)

    lputils = ModuleType("lputils")
    lputils.setup_location = lambda *args, **kwargs: None
    monkeypatch.setitem(sys.modules, "lputils", lputils)

    loader = SourceFileLoader("script_autosync", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def configure_script_main(monkeypatch, script_autosync, fake_log_file):
    owner = object()
    launchpad = SimpleNamespace(me=owner, people={"katie": object()})

    def fake_setup_location(location, default_pocket=None):
        if default_pocket is not None:
            location.series = SimpleNamespace(name="questing")
            location.archive = SimpleNamespace(owner=owner, participants=[])

    monkeypatch.setattr(script_autosync.sys, "stdout", FakeStdout())
    monkeypatch.setattr(script_autosync.sys, "argv", ["autosync", "--log-directory", "/logs"])
    monkeypatch.setattr(script_autosync.apt_pkg, "init", lambda: None)
    # Don't leak a process-wide socket timeout into other tests.
    monkeypatch.setattr(script_autosync.socket, "setdefaulttimeout", lambda timeout: None)
    monkeypatch.setattr(
        script_autosync.Launchpad,
        "login_with",
        lambda *args, **kwargs: launchpad,
    )
    monkeypatch.setattr(script_autosync.lputils, "setup_location", fake_setup_location)
    monkeypatch.setattr(script_autosync, "sync_differences", lambda options: None)
    monkeypatch.setattr(script_autosync.time, "gmtime", lambda: object())
    monkeypatch.setattr(
        script_autosync.time,
        "strftime",
        lambda fmt, now=None: {"%F": "2026-09-25", "%T": "07:34:30"}[fmt],
    )
    monkeypatch.setattr(script_autosync.os.path, "isdir", lambda path: True)
    monkeypatch.setattr(script_autosync.os, "makedirs", lambda path: None)
    monkeypatch.setattr(
        script_autosync,
        "open",
        lambda *args, **kwargs: fake_log_file,
        raising=False,
    )


def test_main_updates_top_level_current_log_symlink(monkeypatch):
    """Regression test for LP: #2129941 after PR #75 moved logs under series."""
    script_autosync = load_script_module(monkeypatch)
    fake_log_file = FakeLogFile()

    configure_script_main(monkeypatch, script_autosync, fake_log_file)

    symlink_calls = []
    monkeypatch.setattr(
        script_autosync.os,
        "unlink",
        lambda path: (_ for _ in ()).throw(OSError(errno.ENOENT, "missing")),
    )
    monkeypatch.setattr(
        script_autosync.os,
        "symlink",
        lambda target, link_name: symlink_calls.append((target, link_name)),
    )

    script_autosync.main()

    assert fake_log_file.closed
    assert symlink_calls == [
        (
            "questing/2026-09-25/07:34:30.log",
            "/logs/current.log",
        )
    ]


def test_main_updates_current_log_symlink_before_run_starts(monkeypatch):
    """current.log must point at this run's log before sync_differences runs.

    This ensures the symlink reflects the most recent attempt even if the
    run later crashes or is killed partway through, instead of staying
    stuck on the last run that happened to complete successfully.
    """
    script_autosync = load_script_module(monkeypatch)
    fake_log_file = FakeLogFile()

    configure_script_main(monkeypatch, script_autosync, fake_log_file)

    call_order = []
    monkeypatch.setattr(
        script_autosync.os,
        "unlink",
        lambda path: (_ for _ in ()).throw(OSError(errno.ENOENT, "missing")),
    )
    monkeypatch.setattr(
        script_autosync.os,
        "symlink",
        lambda target, link_name: call_order.append("symlink"),
    )

    def tracking_sync_differences(options):
        call_order.append("sync_differences")

    monkeypatch.setattr(script_autosync, "sync_differences", tracking_sync_differences)

    script_autosync.main()

    assert call_order == ["symlink", "sync_differences"]


def test_main_updates_current_log_symlink_even_if_run_crashes(monkeypatch):
    """current.log should be created even when the run fails."""
    script_autosync = load_script_module(monkeypatch)
    fake_log_file = FakeLogFile()

    configure_script_main(monkeypatch, script_autosync, fake_log_file)

    symlink_calls = []
    monkeypatch.setattr(
        script_autosync.os,
        "unlink",
        lambda path: (_ for _ in ()).throw(OSError(errno.ENOENT, "missing")),
    )
    monkeypatch.setattr(
        script_autosync.os,
        "symlink",
        lambda target, link_name: symlink_calls.append((target, link_name)),
    )

    def raise_boom(options):
        raise ValueError("boom")

    monkeypatch.setattr(script_autosync, "sync_differences", raise_boom)

    with pytest.raises(ValueError, match="boom"):
        script_autosync.main()

    assert fake_log_file.closed
    assert symlink_calls == [
        (
            "questing/2026-09-25/07:34:30.log",
            "/logs/current.log",
        )
    ]


def test_main_sets_socket_and_launchpad_timeouts(monkeypatch):
    """Launchpad calls must not be able to block forever.

    Regression test: a sync run hung for hours in a blocking read() on a
    Launchpad webservice connection, since httplib2 has no timeout by
    default.  Both our own session and the process-wide socket default
    (used by ubuntutools' internal Launchpad session) must be bounded.
    """
    script_autosync = load_script_module(monkeypatch)
    fake_log_file = FakeLogFile()
    configure_script_main(monkeypatch, script_autosync, fake_log_file)
    monkeypatch.setattr(script_autosync.os, "unlink", lambda path: None)
    monkeypatch.setattr(script_autosync.os, "symlink", lambda target, link_name: None)

    default_timeouts = []
    monkeypatch.setattr(script_autosync.socket, "setdefaulttimeout", default_timeouts.append)
    login_kwargs = []
    original_login_with = script_autosync.Launchpad.login_with

    def recording_login_with(*args, **kwargs):
        login_kwargs.append(kwargs)
        return original_login_with(*args, **kwargs)

    monkeypatch.setattr(script_autosync.Launchpad, "login_with", recording_login_with)

    script_autosync.main()

    assert default_timeouts == [script_autosync.LAUNCHPAD_TIMEOUT]
    assert login_kwargs[0]["timeout"] == script_autosync.LAUNCHPAD_TIMEOUT


def test_run_sync_differences_logs_traceback_to_stdout_and_flushes(monkeypatch):
    script_autosync = load_script_module(monkeypatch)

    class TrackingStdout(io.StringIO):
        def __init__(self):
            super().__init__()
            self.flushed = False

        def flush(self):
            self.flushed = True
            super().flush()

    output = TrackingStdout()
    options = SimpleNamespace(log_directory="/tmp/autosync-logs")

    def raise_boom(_):
        raise ValueError("boom")

    monkeypatch.setattr(script_autosync, "sync_differences", raise_boom)
    monkeypatch.setattr(script_autosync.sys, "stdout", output)

    with pytest.raises(ValueError, match="boom"):
        script_autosync.run_sync_differences(options)

    logged_output = output.getvalue()
    assert "Sync run failed with an unhandled exception:" in logged_output
    assert "Traceback (most recent call last):" in logged_output
    assert "ValueError: boom" in logged_output
    assert output.flushed is True


def test_retry_errors_retries_connection_error_then_succeeds(monkeypatch):
    """Transient connection drops (e.g. RemoteDisconnected) should retry."""
    script_autosync = load_script_module(monkeypatch)
    monkeypatch.setattr(script_autosync.time, "sleep", lambda seconds: None)

    attempts = []

    def flaky():
        attempts.append(None)
        if len(attempts) < 3:
            raise ConnectionError("Remote end closed connection")
        return "ok"

    assert script_autosync.retry_errors(flaky) == "ok"
    assert len(attempts) == 3


def test_retry_errors_retries_server_error_then_succeeds(monkeypatch):
    """Transient Launchpad webservice errors (e.g. 503) should retry."""
    script_autosync = load_script_module(monkeypatch)
    monkeypatch.setattr(script_autosync.time, "sleep", lambda seconds: None)

    attempts = []

    def flaky():
        attempts.append(None)
        if len(attempts) < 2:
            raise script_autosync.ServerError("503 Service Unavailable")
        return "ok"

    assert script_autosync.retry_errors(flaky) == "ok"
    assert len(attempts) == 2


def test_retry_errors_gives_up_after_max_retries(monkeypatch):
    """retry_errors should stop retrying and re-raise after enough failures."""
    script_autosync = load_script_module(monkeypatch)
    monkeypatch.setattr(script_autosync.time, "sleep", lambda seconds: None)

    attempts = []

    def always_fails():
        attempts.append(None)
        raise ConnectionError("still down")

    with pytest.raises(ConnectionError, match="still down"):
        script_autosync.retry_errors(always_fails)

    assert len(attempts) == 7


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda m: m.ProxyError((500, b"Internal Server Error")),
        lambda m: m.HttpLib2Error("Unable to find the server"),
        lambda m: TimeoutError("timed out"),
    ],
    ids=["proxy-error", "httplib2-error", "timeout"],
)
def test_retry_errors_retries_proxy_httplib2_and_timeout_errors(monkeypatch, error_factory):
    """Errors seen from the egress proxy / httplib2 / timeouts should retry.

    Regression test: a "500 Internal Server Error" from the HTTP proxy
    (httplib2.socks.HTTPError, a ProxyError) was not retried at all.
    """
    script_autosync = load_script_module(monkeypatch)
    monkeypatch.setattr(script_autosync.time, "sleep", lambda seconds: None)

    attempts = []

    def flaky():
        attempts.append(None)
        if len(attempts) < 2:
            raise error_factory(script_autosync)
        return "ok"

    assert script_autosync.retry_errors(flaky) == "ok"
    assert len(attempts) == 2


def test_retry_errors_does_not_retry_programming_errors(monkeypatch):
    """Non-transient errors (bugs) must propagate immediately."""
    script_autosync = load_script_module(monkeypatch)
    monkeypatch.setattr(script_autosync.time, "sleep", lambda seconds: None)

    attempts = []

    def buggy():
        attempts.append(None)
        raise KeyError("oops")

    with pytest.raises(KeyError):
        script_autosync.retry_errors(buggy)

    assert len(attempts) == 1


def test_sync_one_difference_skips_package_when_retries_exhausted(monkeypatch):
    """A package that keeps failing transiently is skipped, not fatal.

    Regression test: once retries were exhausted, errors other than
    DownloadError/SSLError propagated out of sync_one_difference and
    aborted the whole sync run instead of just skipping that package.
    """
    script_autosync = load_script_module(monkeypatch)
    monkeypatch.setattr(script_autosync.time, "sleep", lambda seconds: None)

    class FailingSourcePackage:
        def __init__(self, package, version):
            self.distribution = None

        @property
        def dsc(self):
            raise script_autosync.ProxyError((500, b"Internal Server Error"))

    monkeypatch.setattr(script_autosync, "GenericSourcePackage", FailingSourcePackage)

    options = SimpleNamespace(source=SimpleNamespace(distribution=SimpleNamespace(name="debian")))
    difference = SimpleNamespace(
        sourcepackagename="0c-ime", parent_source_version="0.2.13+ds-1", source_version=None
    )
    source_names = []

    assert script_autosync.sync_one_difference(options, {}, difference, source_names) is False
    assert source_names == []


def test_already_in_target_series_retries_transient_launchpad_error(monkeypatch):
    """already_in_target_series should recover from a transient LP failure.

    Regression test: a RemoteDisconnected/ServerError from Launchpad part
    way through a sync run used to crash the whole script (and, before the
    current.log fix, leave the dashboard pointing at a stale run).
    """
    script_autosync = load_script_module(monkeypatch)
    monkeypatch.setattr(script_autosync.time, "sleep", lambda seconds: None)

    calls = []

    def flaky_get_published_sources(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise ConnectionError("Remote end closed connection")
        return []

    archive = SimpleNamespace(getPublishedSources=flaky_get_published_sources)
    options = SimpleNamespace(
        target=SimpleNamespace(series=SimpleNamespace(name="questing"), archive=archive)
    )
    difference = SimpleNamespace(sourcepackagename="hello", parent_source_version="2.0")

    assert script_autosync.already_in_target_series(options, difference) is False
    assert len(calls) == 2
