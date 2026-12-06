"""Test application imports without contacting Instagram."""
from __future__ import annotations

import io
import subprocess
import threading

import pytest

from cookbook import import_service, server


@pytest.mark.parametrize('code,status', [(0, 'succeeded'), (3, 'empty'), (1, 'failed'), (4, 'failed')])
def test_worker_outcomes_do_not_expose_scraper_output(tmp_path, monkeypatch, code, status):
    refreshed = []
    monkeypatch.setattr(import_service, 'run_import_job', lambda root, progress: import_service.JobResult(code, '', ''))
    service = import_service.ImportService(tmp_path, lambda: refreshed.append(True))
    service._run()
    assert service.status()['status'] == status
    assert refreshed == []  # nothing was imported, so there is nothing to show


@pytest.mark.parametrize('code', [0, 3, 4, 1])
def test_refresh_happens_after_any_outcome_once_posts_were_imported(tmp_path, monkeypatch, code):
    refreshed = []
    def job(root, update):
        update('imported_posts', 2)
        return import_service.JobResult(code, '', '')
    monkeypatch.setattr(import_service, 'run_import_job', job)
    service = import_service.ImportService(tmp_path, lambda: refreshed.append(True))
    service._run()
    assert refreshed == [True]
    assert service.status()['imported_posts'] == 2


def test_refresh_happens_after_a_timeout_when_posts_were_imported(tmp_path, monkeypatch):
    refreshed = []
    def job(root, update):
        update('imported_posts', 1)
        raise subprocess.TimeoutExpired('worker', 21600)
    monkeypatch.setattr(import_service, 'run_import_job', job)
    service = import_service.ImportService(tmp_path, lambda: refreshed.append(True))
    service._run()
    assert service.status()['code'] == 'timeout'
    assert refreshed == [True]


def test_worker_rejects_overlapping_requests_and_allows_retry(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def run(*args, **kwargs):
        entered.set()
        release.wait(3)
        return import_service.JobResult(3, '', '')
    monkeypatch.setattr(import_service, 'run_import_job', run)
    service = import_service.ImportService(tmp_path, lambda: None)
    assert service.start()
    assert entered.wait(2)
    assert not service.start()
    assert service.status()['status'] == 'running'
    release.set()


def test_timeout_is_reported_without_private_details(tmp_path, monkeypatch):
    def run(*args, **kwargs):
        raise subprocess.TimeoutExpired('private details', 21600)
    monkeypatch.setattr(import_service, 'run_import_job', run)
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['status'] == 'failed' and service.status()['code'] == 'timeout'
    assert 'timed out' in service.status()['message']
    assert 'private details' not in service.status()['message']


def test_import_http_status_and_duplicate_request(tmp_path, monkeypatch):
    class FakeService:
        running = False
        def __init__(self, *args): pass
        def status(self): return {'status': 'running' if self.running else 'idle', 'message': ''}
        def start(self):
            if self.running: return False
            self.running = True
            return True
    monkeypatch.setattr(server, 'ImportService', FakeService)
    handler = object.__new__(server.make_handler(tmp_path, None))
    handler.path = '/api/import-post'
    responses = []
    handler._json_response = lambda code, body: responses.append((code, body))
    handler.do_GET()
    assert responses.pop()[1]['status'] == 'idle'
    def post(body, content_type='application/json'):
        handler.headers = {'Content-Length': str(len(body)), 'Content-Type': content_type}
        handler.rfile = io.BytesIO(body)
        handler.do_POST()
        return responses.pop()[0]
    assert post(b'{}', 'text/plain') == 400
    assert post(b'{"command":"anything"}') == 400
    assert post(b'{}') == 202
    assert post(b'{}') == 409


def test_timeout_terminates_job_process_group(tmp_path, monkeypatch):
    killed = []
    class Process:
        pid = 12345
        returncode = -9
        calls = 0
        stderr = io.StringIO()
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def wait(self, timeout=None):
            self.calls += 1
            if timeout is not None:
                assert timeout == 21600
                raise subprocess.TimeoutExpired('worker', timeout)
    def popen(command, **kwargs):
        assert command[1:3] == ['-m', 'cookbook.post_import_job']
        assert kwargs['start_new_session'] is True
        assert kwargs['stdout'] == subprocess.DEVNULL and kwargs['stderr'] == subprocess.PIPE
        return Process()
    monkeypatch.setattr(import_service.subprocess, 'Popen', popen)
    monkeypatch.setattr(import_service.os, 'killpg', lambda pid, sig: killed.append(pid))
    with pytest.raises(subprocess.TimeoutExpired):
        import_service.run_import_job(tmp_path)
    assert killed == [12345]


def test_failed_import_logs_the_scraper_output_and_shows_only_the_safe_reason(tmp_path, monkeypatch, capsys):
    """Regression: a failed import gave no clue why, because the scraper's output was discarded."""
    errors = (
        "Traceback ... password=hunter2 ...\n"
        f"{import_service.REASON_PREFIX}paging_stalled\n"
    )
    monkeypatch.setattr(import_service, 'run_import_job', lambda root, progress: import_service.JobResult(4, errors, ''))
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()

    status = service.status()
    assert 'stopped before it finished' in status['message']
    assert (status['code'], status['reason_code']) == ('incomplete', 'paging_stalled')
    assert 'hunter2' not in str(status) and 'Traceback' not in str(status)
    logged = capsys.readouterr().err
    assert 'exited with code 4' in logged and 'paging_stalled' in logged


def test_unknown_reason_from_the_job_is_not_passed_to_the_page(tmp_path, monkeypatch):
    monkeypatch.setattr(import_service, 'run_import_job', lambda root, progress: import_service.JobResult(4, f"{import_service.REASON_PREFIX}password=hunter2\n", ""))
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['reason_code'] == '' and 'hunter2' not in str(service.status())


def test_every_status_carries_a_code_the_page_can_localize(tmp_path, monkeypatch):
    def run(code, errors=''):
        monkeypatch.setattr(import_service, 'run_import_job', lambda root, progress: import_service.JobResult(code, errors, ''))
        service = import_service.ImportService(tmp_path, lambda: None)
        service._run()
        return service.status()['code']
    assert [run(0), run(3), run(1), run(4)] == ['succeeded', 'empty', 'failed', 'incomplete']
    assert import_service.ImportService(tmp_path, lambda: None).status()['code'] == ''



def test_failed_import_without_a_reason_keeps_the_generic_message(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(import_service, 'run_import_job', lambda root, progress: import_service.JobResult(1, 'Traceback: boom', ''))
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()

    assert 'boom' not in service.status()['message']
    assert 'Traceback: boom' in capsys.readouterr().err


def test_run_import_job_returns_the_job_stderr(tmp_path, monkeypatch):
    class Process:
        returncode = 4
        def __enter__(self): return self
        def __exit__(self, *args): pass
        stderr = io.StringIO('reason text')
        def wait(self, timeout=None): return 4
    monkeypatch.setattr(import_service.subprocess, 'Popen', lambda command, **kwargs: Process())

    assert import_service.run_import_job(tmp_path) == (4, 'reason text', '')


def test_progress_streams_before_worker_exit_and_rejects_private_output(tmp_path, monkeypatch):
    """Use a real worker pipe: progress must arrive while the job still runs."""
    import sys

    real_popen = subprocess.Popen
    release = tmp_path / 'release-worker'
    script = (
        "import pathlib,time,sys\n"
        "print('IMPORT-PROGRESS: password=private',file=sys.stderr,flush=True)\n"
        "print('IMPORT-PROGRESS: -1',file=sys.stderr,flush=True)\n"
        "print('IMPORT-PROGRESS: 12',file=sys.stderr,flush=True)\n"
        f"while not pathlib.Path({str(release)!r}).exists(): time.sleep(.01)\n"
        "print('IMPORT-PROGRESS: 24',file=sys.stderr,flush=True)\n"
    )
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))
    observed = threading.Event()
    counts = []
    result = []
    def progress(field, value):
        counts.append((field, value))
        observed.set()
    worker = threading.Thread(target=lambda: result.append(import_service.run_import_job(tmp_path, progress)))
    worker.start()
    try:
        assert observed.wait(3)
        assert worker.is_alive()
        assert counts == [('reviewed_posts', 12)]
    finally:
        release.touch()
        worker.join(3)
    assert counts == [('reviewed_posts', 12), ('reviewed_posts', 24)]
    assert result[0][0] == 0


def test_reviewed_count_is_retained_at_completion_and_reset_for_each_job(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    def run(root, progress):
        progress('reviewed_posts', 12)
        progress('reviewed_posts', 24)
        entered.set()
        release.wait(3)
        return import_service.JobResult(3, '', '')
    monkeypatch.setattr(import_service, 'run_import_job', run)
    service = import_service.ImportService(tmp_path, lambda: None)
    assert service.status()['reviewed_posts'] == 0
    assert service.start()
    assert entered.wait(2)
    assert service.status()['reviewed_posts'] == 24
    release.set()
    # Wait for the actual worker to record its terminal status.
    import time
    deadline = time.monotonic() + 2
    while service.status()['status'] == 'running' and time.monotonic() < deadline:
        time.sleep(.01)
    assert service.status()['reviewed_posts'] == 24
    monkeypatch.setattr(import_service.threading, 'Thread', lambda **kwargs: type('Thread', (), {'start': lambda self: None})())
    assert service.start()
    assert service.status()['reviewed_posts'] == 0


def test_timeout_covers_child_stderr_after_parent_exits(tmp_path, monkeypatch):
    """A departed worker's browser child must not keep the import running forever."""
    import os
    import signal
    import sys
    import time

    real_popen = subprocess.Popen
    timeout = .4
    monkeypatch.setattr(import_service, '_JOB_TIMEOUT', timeout)
    child_pid = tmp_path / 'child-pid'
    parent_pid = tmp_path / 'parent-pid'
    script = (
        'import os,pathlib,subprocess,sys\n'
        f'pathlib.Path({str(parent_pid)!r}).write_text(str(os.getpid()))\n'
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'])\n"
        f'pathlib.Path({str(child_pid)!r}).write_text(str(child.pid))\n'
    )
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))
    groups = []
    real_killpg = os.killpg
    def killpg(pid, sig):
        groups.append((pid, sig))
        real_killpg(pid, sig)
    monkeypatch.setattr(import_service.os, 'killpg', killpg)
    started = time.monotonic()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            import_service.run_import_job(tmp_path)
        assert time.monotonic() - started < 3
        assert groups == [(int(parent_pid.read_text()), signal.SIGKILL)]
        # Killing the inherited pipe holder closes stderr; the reader cannot finish
        # until that happens. On POSIX the child may briefly remain as a zombie.
        assert child_pid.exists()
    finally:
        if parent_pid.exists():
            try:
                real_killpg(int(parent_pid.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


@pytest.mark.parametrize("marker", ["actual_Post-1", "", "bad id", "x" * 65])
def test_result_marker_is_validated_and_survives_diagnostic_tail(tmp_path, monkeypatch, marker):
    import sys
    real_popen = import_service.subprocess.Popen
    script = f"import sys; print('IMPORT-RESULT: {marker}', file=sys.stderr); print('x' * 9000, file=sys.stderr)"
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))
    code, errors, recipe_id = import_service.run_import_job(tmp_path)
    assert code == 0
    assert len(errors) <= import_service._LOG_TAIL
    assert recipe_id == (marker if marker == "actual_Post-1" else "")


@pytest.mark.parametrize("code", [0, 1, 3, 4])
def test_imported_identity_only_when_exactly_one_post_was_imported_and_the_run_succeeded(tmp_path, monkeypatch, code):
    # A stop (code 4) or failure after one import must not open a recipe while the page says "failed".
    def job(root, update):
        update('imported_posts', 1)
        return import_service.JobResult(code, '', 'actual_Post-1')
    monkeypatch.setattr(import_service, 'run_import_job', job)
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['imported_recipe_id'] == ('actual_Post-1' if code == 0 else '')
    monkeypatch.setattr(import_service.threading, 'Thread', lambda **kwargs: type('Thread', (), {'start': lambda self: None})())
    assert service.start()
    assert service.status()['imported_recipe_id'] == ''


@pytest.mark.parametrize("outcome", [0, 3, 4, 1, "timeout"])
def test_wait_seconds_is_zero_once_the_job_has_ended(tmp_path, monkeypatch, outcome):
    def job(root, update):
        update('wait_seconds', 3600)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired('worker', 21600)
        return import_service.JobResult(outcome, '', '')
    monkeypatch.setattr(import_service, 'run_import_job', job)
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['wait_seconds'] == 0


def test_several_imported_posts_withhold_the_recipe_handoff(tmp_path, monkeypatch):
    def job(root, update):
        update('imported_posts', 2)
        return import_service.JobResult(0, '', 'actual_Post-1')
    monkeypatch.setattr(import_service, 'run_import_job', job)
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    assert service.status()['imported_recipe_id'] == ''


def test_counter_lines_are_numbers_only():
    assert import_service._number_line('IMPORT-TOTAL: 1730\n') == ('total_posts', 1730)
    assert import_service._number_line('IMPORT-IMPORTED: 3\n') == ('imported_posts', 3)
    assert import_service._number_line('IMPORT-WAIT: 3600\n') == ('wait_seconds', 3600)
    assert import_service._number_line('IMPORT-WAIT: 3600 seconds\n') is None
    assert import_service._number_line('IMPORT-IMPORTED: password=private\n') is None
    assert import_service._number_line('IMPORT-TOTAL: -1\n') is None


def test_finish_line_has_codes_and_numbers_only(tmp_path, monkeypatch, capsys):
    import re
    def job(root, update):
        update('reviewed_posts', 12)
        update('total_posts', 1730)
        update('imported_posts', 3)
        return import_service.JobResult(0, '', '')
    monkeypatch.setattr(import_service, 'run_import_job', job)
    service = import_service.ImportService(tmp_path, lambda: None)
    service._run()
    finish = [line for line in capsys.readouterr().err.splitlines() if line.startswith('Import job finished')]
    assert len(finish) == 1
    assert re.fullmatch(r'Import job finished: code=[a-z_]+ seconds=[0-9.]+ reviewed=\d+ total=\d+ imported=\d+', finish[0])
    assert finish[0].endswith('reviewed=12 total=1730 imported=3')


def test_wait_seconds_counts_down_as_the_clock_moves_and_ends_at_zero(tmp_path):
    now = [1000.0]
    service = import_service.ImportService(tmp_path, lambda: None, clock=lambda: now[0])
    service._update('wait_seconds', 3600)
    first = service.status()['wait_seconds']
    now[0] += 100.0
    second = service.status()['wait_seconds']
    assert (first, second) == (3600, 3500)
    now[0] += 0.4  # a partial second rounds up, so the page never shows less time than remains
    assert service.status()['wait_seconds'] == 3500
    now[0] += 4000.0
    assert service.status()['wait_seconds'] == 0
    service._update('wait_seconds', 3600)
    service._update('wait_seconds', 0)
    assert service.status()['wait_seconds'] == 0


def test_wait_countdown_is_zero_on_the_final_status_and_restarts_cleanly(tmp_path, monkeypatch):
    now = [0.0]
    def job(root, update):
        update('wait_seconds', 3600)
        return import_service.JobResult(3, '', '')
    monkeypatch.setattr(import_service, 'run_import_job', job)
    service = import_service.ImportService(tmp_path, lambda: None, clock=lambda: now[0])
    service._run()
    now[0] += 10.0
    assert service.status()['wait_seconds'] == 0
    assert service.status()['status'] == 'empty'


def test_matching_api_lines_are_logged_as_they_arrive_and_other_lines_are_not(tmp_path, monkeypatch, capsys):
    import sys
    real_popen = subprocess.Popen
    sentinel = 'TOKEN-SENTINEL-do-not-log'
    matching = [
        'Instagram API waiting: http=429 code=- subcode=- wait=3600 requests=31 app_usage=91/-/3 buc_usage=-/-/-',
        'Instagram API usage: requests=36 app_usage=-/-/- buc_usage=7/2/9',
    ]
    other = [
        f'Instagram API usage: requests=1 app_usage={sentinel} buc_usage=-/-/-',
        f'Instagram API waiting: {sentinel}',
    ]
    script = 'import sys\n' + ''.join(f'print({line!r}, file=sys.stderr)\n' for line in matching + other)
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))

    code, _, _ = import_service.run_import_job(tmp_path)

    err = capsys.readouterr().err.splitlines()
    assert code == 0
    assert [line for line in err if line.startswith('Instagram API')] == matching
    assert sentinel not in '\n'.join(err)


def test_stopped_line_is_logged_once_when_the_job_exits_with_a_reason(tmp_path, monkeypatch, capsys):
    import sys
    real_popen = subprocess.Popen
    script = (
        'import sys\n'
        "print('Instagram API stopped: reason=rate_limited http=503 code=4 subcode=0', file=sys.stderr)\n"
        "print('IMPORT-REASON: rate_limited', file=sys.stderr)\n"
        'sys.exit(4)\n'
    )
    monkeypatch.setattr(import_service.subprocess, 'Popen',
                        lambda command, **kwargs: real_popen([sys.executable, '-c', script], **kwargs))
    service = import_service.ImportService(tmp_path, lambda: None)

    service._run()

    err = capsys.readouterr().err
    assert err.count('Instagram API stopped:') == 1
    assert service.status()['reason_code'] == 'rate_limited'


def test_operator_line_shapes_are_exact():
    pattern = import_service._OPERATOR_LINE_RE
    assert pattern.fullmatch(
        'Instagram API waiting: http=- code=- subcode=- wait=3600 requests=2 app_usage=-/-/- buc_usage=7/2/9')
    assert pattern.fullmatch('Instagram API usage: requests=0 app_usage=100000/0/5 buc_usage=-/-/-')
    assert pattern.fullmatch('Instagram API stopped: reason=token_invalid http=401 code=190 subcode=-')
    assert pattern.fullmatch('Instagram API usage: requests=1 app_usage=TOKEN-SENTINEL-do-not-log buc_usage=-/-/-') is None
    assert pattern.fullmatch('Instagram API usage: requests=1 app_usage=1000000/0/0 buc_usage=-/-/-') is None
    assert pattern.fullmatch('Instagram API waiting: http=429 code=4 wait=3600 seconds') is None
    assert pattern.fullmatch('Instagram API stopped: reason=Token http=0 code=0 subcode=0') is None
