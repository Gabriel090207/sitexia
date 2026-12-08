"""Real isolated workers, synthetic media and simulated downloader transport."""
import asyncio
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import httpcore

from app.services import image_validation as images, image_validation_executor as executor, media_download
from test_image_validation import fixture
from test_media_download import ADDRESS, LIMITS, POLICY, URL, ip_address, response


VALIDATION = images.ImageValidationPolicy(max_frames=8, max_total_pixels=64_000_000)
EXECUTION = executor.ImageExecutionPolicy(max_seconds=5, shutdown_grace_seconds=0.1)
PRIVATE = "private-path /tmp/sensitive-bearer"


class ImageExecutorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.media = self.file(fixture("png"))
        self.processes = []
        spawn = executor._spawn

        async def record(limit):
            process = await spawn(limit)
            self.processes.append(process)
            return process

        self.enterContext(patch.object(executor, "_spawn", side_effect=record))

    def file(self, data):
        path = self.scratch / "private-input-image"
        path.write_bytes(data)
        return media_download.DownloadedMedia(path, len(data), hashlib.sha256(data).hexdigest(), "private-mime")

    def run_worker(self, *, media=None, execution=EXECUTION):
        return executor.validate_image_isolated(media or self.media, validation=VALIDATION, execution=execution)

    def script(self, source):
        return patch.object(executor, "_worker_command", return_value=(
            sys.executable, "-I", "-B", "-c", source, str(executor._BACKEND_ROOT),
        ))

    def assert_reaped(self):
        self.assertTrue(self.processes)
        for process in self.processes:
            self.assertIsNotNone(process.returncode)
            with self.assertRaises(ProcessLookupError):
                os.kill(process.pid, 0)

    async def fails(self, code, *, execution=EXECUTION):
        with self.assertRaises(executor.ImageExecutionError) as caught:
            await self.run_worker(execution=execution)
        self.assertEqual(caught.exception.code, code)
        self.assertEqual(str(caught.exception), code)

    async def test_real_worker_metadata_and_original_bytes(self):
        for name in ("jpeg", "png", "webp", "gif", "bmp", "avif"):
            with self.subTest(format=name):
                data = fixture(name)
                downloaded = self.file(data)
                # Compare with the same existing validator. Hosts with an absent codec
                # are expected to preserve the existing controlled error instead.
                try:
                    expected = images.validate_image(downloaded, policy=VALIDATION)
                except images.ImageValidationError as error:
                    self.assertEqual(error.code, "decoder_unavailable")
                    with self.assertRaises(images.ImageValidationError) as caught:
                        await self.run_worker(media=downloaded)
                    self.assertEqual(caught.exception.code, error.code)
                else:
                    self.assertEqual(await self.run_worker(media=downloaded), expected)
                self.assertEqual(downloaded.path.read_bytes(), data)
                self.assertEqual(hashlib.sha256(downloaded.path.read_bytes()).hexdigest(), downloaded.sha256)
        self.assert_reaped()

    async def test_preserves_image_validation_errors(self):
        downloaded = self.file(b"private diagnostic")
        with self.assertRaises(images.ImageValidationError) as caught:
            await self.run_worker(media=downloaded)
        self.assertEqual(str(caught.exception), "invalid_signature")
        self.assert_reaped()

    async def test_timeout_kills_real_ignoring_child_and_does_not_block_event_loop(self):
        source = '''import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
while True:
    time.sleep(1)
'''
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        running = asyncio.create_task(ticker())
        try:
            with self.script(source):
                await self.fails("validation_timeout", execution=replace(EXECUTION, max_seconds=0.4))
        finally:
            running.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await running
        self.assertGreater(ticks, 3)
        self.assertEqual(self.processes[-1].returncode, -9)
        self.assert_reaped()

    async def test_cancellation_during_spawn_reaps_before_propagating(self):
        # Delay publication of the Process object to exercise cancellation during launch.
        started = asyncio.Event()
        release_launch = asyncio.Event()
        spawn = executor._spawn

        async def delayed(limit):
            process = await spawn(limit)
            started.set()
            await release_launch.wait()
            return process

        with self.script("import time; time.sleep(60)"), patch.object(executor, "_spawn", side_effect=delayed):
            running = asyncio.create_task(self.run_worker())
            await asyncio.wait_for(started.wait(), 2)
            running.cancel()
            await asyncio.sleep(0)
            self.assertFalse(running.done())
            running.cancel()
            release_launch.set()
            with self.assertRaises(executor.ImageExecutionCancelled) as caught:
                await running
        self.assertEqual(caught.exception.code, "cancelled")
        self.assert_reaped()

    async def test_cancellation_of_running_worker_waits_for_forced_exit(self):
        marker = self.scratch / "running"
        source = f"""import pathlib, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
pathlib.Path({str(marker)!r}).touch()
time.sleep(60)
"""

        async def wait_for_marker():
            while not marker.exists():
                await asyncio.sleep(0.01)

        with self.script(source):
            task = asyncio.create_task(self.run_worker())
            try:
                await asyncio.wait_for(wait_for_marker(), 3)
            finally:
                task.cancel()
                with self.assertRaises(executor.ImageExecutionCancelled) as caught:
                    await task
        self.assertEqual(caught.exception.code, "cancelled")
        self.assertEqual(self.processes[-1].returncode, -9)
        self.assert_reaped()

    async def test_absent_invalid_and_excessive_responses_are_controlled(self):
        for source, code in [
            ("pass", "missing_response"),
            (f"print({PRIVATE!r})", "invalid_response"),
            ("print('{\"validation_error\":\"empty_file\",\"validation_error\":\"empty_file\"}')", "invalid_response"),
            ("print('{\"validation_error\":\"arbitrary\"}')", "invalid_response"),
            ("print('{\"image\":{\"format\":\"PNG\",\"private\":true}}')", "invalid_response"),
            ("print('x'*100000, flush=True); import time; time.sleep(60)", "output_limit_exceeded"),
        ]:
            with self.subTest(code=code), self.script(source):
                await self.fails(code, execution=replace(EXECUTION, max_output_bytes=512))
        self.assert_reaped()

    async def test_rejects_metadata_with_wrong_mime_size_or_policy_values(self):
        valid = {"format": "PNG", "mime": "image/png", "extension": "png", "size_bytes": self.media.size_bytes,
                 "width": 2, "height": 3, "pixels": 6, "frame_count": 1}
        for invalid in ({"mime": "image/jpeg"}, {"size_bytes": 1}, {"width": True},
                        {"pixels": 5}, {"frame_count": 99}, {"private": PRIVATE}):
            payload = json.dumps({"image": {**valid, **invalid}})
            with self.subTest(invalid=invalid), self.script(f"print({payload!r})"):
                await self.fails("invalid_response")
        self.assert_reaped()

    async def test_unexpected_signal_and_start_failure_are_distinct(self):
        with self.script("import os, signal; os.kill(os.getpid(), signal.SIGKILL)"):
            await self.fails("unexpected_exit")
        self.assert_reaped()
        with patch.object(asyncio, "create_subprocess_exec", side_effect=OSError(PRIVATE)):
            await self.fails("start_failed")
        self.assertEqual(len(self.processes), 1)

    async def test_environment_is_empty_and_worker_does_not_initialize_services(self):
        source = '''
import json, os, sys
assert set(os.environ) <= {'LC_CTYPE', '__CF_USER_TEXT_ENCODING'}
sys.path.insert(0, sys.argv[1])
from app.services.image_validation_worker import _validate_request
result = _validate_request()
assert 'firebase_admin' not in sys.modules
assert 'app.services.deepswap' not in sys.modules
assert 'app.services.generation_credits' not in sys.modules
print(json.dumps(result))
'''
        with patch.dict(os.environ, {"FIREBASE_CREDENTIALS_JSON": PRIVATE, "DEEPSWAP_SECRET_KEY": PRIVATE,
                                    "MERCADO_PAGO_ACCESS_TOKEN": PRIVATE, "PYTHONPATH": PRIVATE}), self.script(source):
            result = await self.run_worker()
        self.assertEqual(result.format, "PNG")
        self.assert_reaped()

    async def test_real_cpu_limit_ends_a_busy_worker(self):
        source = '''
import resource, sys
sys.path.insert(0, sys.argv[1])
from app.services.image_validation_worker import _apply_limits
_apply_limits(None, 1)
assert resource.getrlimit(resource.RLIMIT_CPU) == (1, 2)
assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)
while True:
    pass
'''
        with self.script(source):
            await self.fails("resource_limit_exceeded", execution=replace(EXECUTION, max_cpu_seconds=1))
        self.assert_reaped()

    @unittest.skipUnless(sys.platform == "linux", "Linux RLIMIT_AS enforcement requires Linux")
    async def test_linux_address_space_limit_rejects_mapping_above_cap(self):
        source = '''
import json, mmap, resource, sys
sys.path.insert(0, sys.argv[1])
from app.services.image_validation_worker import _apply_limits
cap = 128 * 1024 * 1024
_apply_limits(cap, None)
assert resource.getrlimit(resource.RLIMIT_AS) == (cap, cap)
try:
    mmap.mmap(-1, 2 * cap)
except (OSError, MemoryError):
    print(json.dumps({"validation_error": "resource_limit_exceeded"}))
else:
    raise AssertionError("mapping unexpectedly allowed")
'''
        with self.script(source), self.assertRaises(images.ImageValidationError) as caught:
            await self.run_worker(execution=replace(EXECUTION, max_memory_bytes=128 * 1024 * 1024))
        self.assertEqual(str(caught.exception), "resource_limit_exceeded")
        self.assert_reaped()

    async def test_required_memory_limit_on_unsupported_platform_stops_before_launch(self):
        with patch.object(executor.sys, "platform", "darwin"), patch.object(executor, "_spawn") as spawn:
            await self.fails("protection_unavailable", execution=replace(EXECUTION, max_memory_bytes=128 * 1024 * 1024))
        spawn.assert_not_called()

    async def test_failed_process_limit_configuration_fails_closed_in_worker(self):
        source = '''
import sys
sys.path.insert(0, sys.argv[1])
from app.services import image_validation_worker as worker
def unavailable(*args):
    raise OSError("private diagnostic")
worker.resource.setrlimit = unavailable
worker.main()
'''
        with self.script(source):
            await self.fails("protection_unavailable", execution=replace(EXECUTION, max_cpu_seconds=1))
        self.assert_reaped()

    async def test_download_context_cleans_only_after_worker_has_finished_or_been_killed(self):
        data = fixture("png")
        limits = replace(LIMITS, max_bytes=len(data), max_temporary_bytes=len(data))
        for timeout in (False, True):
            wire = response(data)
            with patch.object(media_download, "_resolve_addresses", AsyncMock(return_value=[ip_address(ADDRESS)])), \
                 patch.object(httpcore.AnyIOBackend, "connect_tcp", AsyncMock(return_value=wire)):
                async with media_download.download_media(URL, policy=POLICY, limits=limits,
                                                         temporary_parent=self.scratch) as downloaded:
                    self.assertEqual(downloaded.path.stat().st_mode & 0o777, 0o600)
                    self.assertGreater(wire.closed, 0)
                    if timeout:
                        source = '''import json, pathlib, time, sys
assert pathlib.Path(json.load(sys.stdin)["path"]).is_file()
time.sleep(60)
'''
                        with self.script(source), self.assertRaises(executor.ImageExecutionError) as caught:
                            await self.run_worker(media=downloaded, execution=replace(EXECUTION, max_seconds=0.3))
                        self.assertEqual(caught.exception.code, "validation_timeout")
                    else:
                        self.assertEqual((await self.run_worker(media=downloaded)).format, "PNG")
                    self.assert_reaped()
                    self.assertEqual(hashlib.sha256(downloaded.path.read_bytes()).hexdigest(), downloaded.sha256)
                self.assertFalse(downloaded.path.exists())
                self.assertFalse(downloaded.path.parent.exists())

    def test_execution_limits_validate_configuration(self):
        for values in ({"max_seconds": 0}, {"shutdown_grace_seconds": float("inf")}, {"max_output_bytes": 2**20},
                       {"max_cpu_seconds": True}, {"max_memory_bytes": 0}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                replace(EXECUTION, **values)
