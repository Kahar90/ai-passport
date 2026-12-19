import unittest

from bridge.motion import Spring, Ticker


class SpringTests(unittest.TestCase):
    def test_reaches_target_without_passing_it(self):
        spring = Spring(0.0)
        spring.to(100.0, 0.0)
        path = [spring.at(step / 60) for step in range(90)]
        self.assertEqual(path, sorted(path))
        self.assertLessEqual(max(path), 100.0)
        self.assertTrue(spring.settled(1.5, 0.5))

    def test_retarget_midway_keeps_place_and_speed(self):
        spring = Spring(0.0)
        spring.to(100.0, 0.0)
        before = spring.at(0.099), spring.at(0.1)
        spring.to(0.0, 0.1)
        after = spring.at(0.1), spring.at(0.101)
        self.assertAlmostEqual(before[1], after[0], places=6)
        self.assertAlmostEqual(before[1] - before[0], after[1] - after[0], delta=0.08)

    def test_delay_holds_the_start(self):
        spring = Spring(0.0)
        spring.to(1.0, 0.0, delay=0.1)
        self.assertEqual(spring.at(0.1), 0.0)
        self.assertGreater(spring.at(0.2), 0.0)


class FakeRoot:
    def __init__(self):
        self.jobs = {}
        self.delays = []

    def after(self, delay, callback):
        self.delays.append(delay)
        self.jobs[len(self.delays)] = callback
        return len(self.delays)

    def after_cancel(self, job):
        self.jobs.pop(job, None)

    def run(self):
        _, callback = self.jobs.popitem()
        callback()


class TickerTests(unittest.TestCase):
    def test_runs_until_step_returns_zero(self):
        root = FakeRoot()
        rates = [60, 30, 0]
        ticker = Ticker(root, lambda now: rates.pop(0), clock=lambda: 0.0)
        ticker.wake()
        root.run()
        root.run()
        self.assertFalse(ticker.running)
        self.assertEqual(root.delays, [16, 33])

    def test_waking_twice_keeps_one_loop(self):
        root = FakeRoot()
        ticker = Ticker(root, lambda now: 60, clock=lambda: 0.0)
        ticker.wake()
        ticker.wake()
        self.assertEqual(len(root.jobs), 1)
        ticker.stop()
        self.assertEqual(len(root.jobs), 0)
