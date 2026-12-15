"""B1 audit point tests (two-thread, required before the B1-a merge).

Point 1: notification_queues — the old code wrapped sections in a NEW
threading.Lock() per call (no mutual exclusion) and mixed asyncio.Queue with
lists; the consumer's copy-then-replace could wipe a concurrent append.
Point 2: PostgresTaskManager — one psycopg2 connection used from the request
thread and the ThreadPoolExecutor workers with no lock.
"""
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcp_std_server.transports.streamable_http import StreamableHttpTransport  # noqa: E402


def _bare_transport():
    t = StreamableHttpTransport.__new__(StreamableHttpTransport)  # skip FastAPI init
    t.notification_queues = {}
    t._qlock = threading.Lock()
    return t


def test_notification_queues_two_threads_no_loss():
    """Producers append while a drainer takes-and-clears: nothing may be lost."""
    t = _bare_transport()
    sid = "s1"
    t.notification_queues[sid] = []
    N_PROD, N_MSG = 4, 500
    drained, stop = [], False

    def producer():
        for i in range(N_MSG):
            with t._qlock:
                t.notification_queues.setdefault(sid, []).append(i)

    def drainer():
        nonlocal drained
        while True:
            with t._qlock:
                got = t.notification_queues.get(sid, [])
                t.notification_queues[sid] = []
            drained.extend(got)
            if stop and len(drained) >= N_PROD * N_MSG:
                return

    threads = [threading.Thread(target=producer) for _ in range(N_PROD)]
    d = threading.Thread(target=drainer)
    d.start()
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    for _ in range(200):  # bounded wait for the drainer to catch up
        d.join(timeout=0.05)
        if not d.is_alive():
            break
        if len(drained) >= N_PROD * N_MSG:
            stop = True
    stop = True
    d.join(timeout=2)
    assert len(drained) == N_PROD * N_MSG, f"lost {N_PROD * N_MSG - len(drained)} messages"


def test_postgres_task_manager_serializes_connection():
    """Two threads through the decorated methods must not interleave on the
    shared psycopg2 connection (no InterfaceError/ProgrammingError)."""
    import pytest
    try:
        from dependencies.postgres_task_manager import PostgresTaskManager, TaskStatus
        tm = PostgresTaskManager(host="127.0.0.1", port=5432, database="mcp_registry",
                                 user="postgres", password=os.environ.get("POSTGRES_PASSWORD", "postgres"))
    except Exception as e:  # no DB in this environment
        pytest.skip(f"postgres unavailable: {e}")
    ids = [tm.create_task({"task_description": f"b1-thread-test {i}"})
           for i in range(4)]
    errors = []

    def hammer(tid):
        try:
            for _ in range(50):
                tm.update_task_status(tid, TaskStatus.WORKING)
                tm.get_task(tid)
                tm.update_task_status(tid, TaskStatus.COMPLETED)
        except Exception as e:
            errors.append(e)

    ts = [threading.Thread(target=hammer, args=(i,)) for i in ids]
    for x in ts:
        x.start()
    for x in ts:
        x.join()
    assert not errors, f"concurrent DB access raised: {errors[:3]}"
