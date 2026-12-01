import os
from unittest import mock

import pytest

from girder_worker.docker import tasks
from girder_worker.docker.transforms import TemporaryVolume, VolumePath
from girder_worker.docker.tasks import ( # noqa F401
    DockerTask,
    _docker_run,
    _handle_streaming_args,
    _pull_image,
    _run_container,
    _run_select_loop,
    docker_run
)


class _ImmediateThread:
    """Run the cleanup thread's target synchronously so tests can observe it."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        self._target(*self._args, **self._kwargs)


@pytest.fixture
def temp_root(tmp_path, monkeypatch):
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    import tempfile
    tempfile.tempdir = None
    with tasks._pending_temp_volumes_lock:
        del tasks._pending_temp_volumes[:]
    yield str(tmp_path)
    tempfile.tempdir = None
    with tasks._pending_temp_volumes_lock:
        del tasks._pending_temp_volumes[:]


def _run_docker_task(temp_root, **kwargs):
    """Run docker_run with docker mocked out; return the task temp volume path."""
    created = []
    real_make_paths = tasks._RequestDefaultTemporaryVolume._make_paths

    def record_make_paths(self, *args, **kw):
        real_make_paths(self, *args, **kw)
        created.append(self.host_path)

    with mock.patch('girder_worker.docker.tasks._run_container'), \
            mock.patch('girder_worker.docker.tasks._run_select_loop'), \
            mock.patch('girder_worker.docker.tasks.threading.Thread', _ImmediateThread), \
            mock.patch('girder_worker.docker.tasks.time.sleep') as sleep, \
            mock.patch('girder_worker.docker.utils.chmod_writable') as chmod, \
            mock.patch.object(tasks._RequestDefaultTemporaryVolume, '_make_paths',
                              record_make_paths):
        docker_run.push_request()
        try:
            docker_run(image='test', pull_image=False, **kwargs)
        finally:
            docker_run.pop_request()
    assert len(created) == 1
    assert os.path.dirname(created[0]) == temp_root
    return created[0], chmod, sleep


def test_DockerTask_removes_unused_default_temp_volume(temp_root):
    # Nothing in this task references TemporaryVolume.default, yet the
    # directory is always created, so it must still be removed.
    host_path, chmod, sleep = _run_docker_task(temp_root)
    assert not os.path.exists(host_path)
    assert os.listdir(temp_root) == []
    chmod.assert_not_called()
    sleep.assert_not_called()


def test_DockerTask_removes_used_default_temp_volume(temp_root):
    host_path, chmod, sleep = _run_docker_task(
        temp_root, container_args=[VolumePath('out.txt')])
    assert not os.path.exists(host_path)
    assert os.listdir(temp_root) == []
    chmod.assert_not_called()


def test_DockerTask_removes_explicit_temp_volume(temp_root):
    volume = TemporaryVolume(host_dir=os.path.join(temp_root, 'explicit'))
    host_path, chmod, sleep = _run_docker_task(temp_root, volumes=[volume])
    assert not os.path.exists(host_path)
    assert not os.path.exists(volume.host_path)
    assert os.listdir(os.path.join(temp_root, 'explicit')) == []


def test_DockerTask_retries_after_delay(temp_root):
    attempts = []
    real_remove = tasks.utils.remove_temp_volume

    def flaky_remove(host_path):
        attempts.append(host_path)
        # Still being written to on the first attempt
        if len(attempts) == 1:
            return False
        return real_remove(host_path)

    with mock.patch('girder_worker.docker.utils.remove_temp_volume', side_effect=flaky_remove):
        host_path, chmod, sleep = _run_docker_task(temp_root)
    assert attempts == [host_path, host_path]
    sleep.assert_called_once_with(tasks.CLEANUP_RETRY_DELAYS[0])
    assert not os.path.exists(host_path)
    assert tasks._pending_temp_volumes == []


def test_DockerTask_queues_leftover_for_a_later_task(temp_root):
    with mock.patch('girder_worker.docker.utils.remove_temp_volume', return_value=False):
        host_path, chmod, sleep = _run_docker_task(temp_root)
    assert os.path.isdir(host_path)
    assert sleep.call_count == len(tasks.CLEANUP_RETRY_DELAYS)
    assert tasks._pending_temp_volumes == [host_path]

    # The next task's cleanup removes what the earlier one could not
    second_path, chmod, sleep = _run_docker_task(temp_root)
    assert not os.path.exists(host_path)
    assert not os.path.exists(second_path)
    assert os.listdir(temp_root) == []
    assert tasks._pending_temp_volumes == []


def test_retry_pending_temp_volumes_requeues_failures(temp_root):
    tasks._queue_temp_volumes(['/gone/a', '/gone/b', '/gone/a', '/gone/c'])
    assert tasks._pending_temp_volumes == ['/gone/a', '/gone/b', '/gone/c']
    with mock.patch('girder_worker.docker.utils.remove_temp_volume',
                    side_effect=lambda path: path == '/gone/a') as remove:
        assert tasks._retry_pending_temp_volumes(exclude=['/gone/c']) == ['/gone/c', '/gone/b']
    assert remove.call_args_list == [mock.call('/gone/a'), mock.call('/gone/b')]
    assert tasks._pending_temp_volumes == ['/gone/c', '/gone/b']


# TODO: test _docker_run
@pytest.mark.skip
def test__docker_run():
    pass


@pytest.mark.parametrize('canceled', [True, False])
def test__docker_run_canceled_skips_result_hooks(canceled):
    def select_loop(task, *args):
        # the select loop checks for a cancel while the container runs
        task.canceled

    hook = mock.Mock()
    with mock.patch('girder_worker.task.is_revoked', return_value=canceled), \
            mock.patch('girder_worker.docker.tasks._run_container'), \
            mock.patch('girder_worker.docker.tasks._run_select_loop',
                       side_effect=select_loop):
        docker_run.push_request(girder_result_hooks=[hook])
        try:
            docker_run(image='test', pull_image=False)
        finally:
            docker_run.pop_request()

    # a canceled container never wrote its outputs, so they must not be uploaded
    if canceled:
        hook.transform.assert_not_called()
    else:
        hook.transform.assert_called_once()
    hook.exception.assert_not_called()


# TODO: test _handle_streaming_args
@pytest.mark.skip
def test__handle_streaming_args():
    pass


# TODO: test _pull_image
@pytest.mark.skip
def test__pull_image():
    pass


# TODO: test _run_container
@pytest.mark.skip
def test__run_container():
    pass


# TODO: test _run_select_loop
@pytest.mark.skip
def test__run_select_loop():
    pass


# TODO: test docker_run
@pytest.mark.skip
def test_docker_run():
    pass
