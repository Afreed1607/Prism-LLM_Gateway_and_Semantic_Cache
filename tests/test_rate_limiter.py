import threading

from prism.core.rate_limiter import SlidingWindowRateLimiter


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_admits_up_to_limit_then_rejects():
    limiter = SlidingWindowRateLimiter(clock=FakeClock())
    decisions = [limiter.try_acquire("k", 3) for _ in range(5)]
    assert [d.allowed for d in decisions] == [True, True, True, False, False]
    assert decisions[2].remaining == 0
    assert decisions[3].retry_after_seconds == 60


def test_window_slides_rather_than_resetting_per_minute():
    clock = FakeClock()
    limiter = SlidingWindowRateLimiter(clock=clock)
    assert limiter.try_acquire("k", 2).allowed      # t=0
    clock.now += 30
    assert limiter.try_acquire("k", 2).allowed      # t=30
    assert not limiter.try_acquire("k", 2).allowed  # t=30, window full
    clock.now += 30.001
    assert limiter.try_acquire("k", 2).allowed      # t=60: the t=0 request left the window
    assert not limiter.try_acquire("k", 2).allowed  # t=30 one is still inside


def test_keys_are_independent():
    limiter = SlidingWindowRateLimiter(clock=FakeClock())
    assert limiter.try_acquire("a", 1).allowed
    assert limiter.try_acquire("b", 1).allowed
    assert not limiter.try_acquire("a", 1).allowed


def test_no_over_admission_under_heavy_thread_concurrency():
    """200 threads race for 10 slots; exactly 10 must win (no read-then-write race)."""
    limiter = SlidingWindowRateLimiter()
    admitted, barrier = [], threading.Barrier(200)

    def worker():
        barrier.wait()
        if limiter.try_acquire("hot-key", 10).allowed:
            admitted.append(1)

    threads = [threading.Thread(target=worker) for _ in range(200)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(admitted) == 10
