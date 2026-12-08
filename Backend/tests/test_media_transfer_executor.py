import asyncio
import threading
import unittest

from app.services.media_transfer_executor import RetryPolicy
from app.services.media_transfer_threads import drained_thread


class ExecutorPolicyTests(unittest.IsolatedAsyncioTestCase):
    def test_exponential_delay_and_ceiling(self):
        policy = RetryPolicy(3, 2, 5, 0)
        self.assertEqual([policy.delay(i).total_seconds() for i in range(1, 5)], [2, 4, 5, 5])
        with self.assertRaises(ValueError):
            RetryPolicy(attempts=0)

    async def test_repeated_cancellation_still_drains_thread(self):
        entered, release = threading.Event(), threading.Event()
        diagnostics = []
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _, context: diagnostics.append(context))
        self.addCleanup(loop.set_exception_handler, previous_handler)

        def slow():
            entered.set()
            release.wait(5)
            raise RuntimeError("private diagnostic")

        task = asyncio.create_task(drained_thread(slow))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            for _ in range(2):
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(diagnostics, [])
