"""Input-safety tests for interceptions/interceptor.py with a fake Interception driver.

  A. every stroke that was received is forwarded, even when a stop arrives mid-stream
  B. on stop, the filter is removed (destroy) promptly even while a replay is sleeping
  C. with sim_input off, input is still passed through (never swallowed)
  D. the heartbeat goes active, beats, and ends in STATE_STOPPED
  E. a keyboard on device 0 is read and does not starve the mouse
  F. using only the mouse past the detection timeout keeps the session running
  G. no input at all from either device still ends the session
  H. a custom stop key works, and F4 / numpad keys sharing its scan code do not stop
  I. each stroke is forwarded before it is queued for the log (the log writers must not delay the game)

Run from the repo root:  python -m tests.test_interceptor_safety
"""
import sys
import json
import queue
import sys
import tempfile
import threading
import time
from pathlib import Path


from tests.fake_interception import FakeContext, KeyStroke, MouseStroke  # noqa: E402  (installs the fakes)
from interceptions.interceptor import Interceptor  # noqa: E402
from interceptions.logger import StopController  # noqa: E402
from utils.input_guard import Heartbeat, STATE_STOPPED  # noqa: E402


def make(tmp, **kw):
    ev = threading.Event()
    it = Interceptor(stop_event=ev, stop_controller=StopController(ev), agent_data=queue.Queue(),
                     log_path=str(tmp), **kw)
    return it, ev, FakeContext.instances[-1]


def test_forward_all(tmp):
    it, ev, ctx = make(tmp / "a")
    # both devices known up front so detection timeout is irrelevant
    ctx.kb_q.put(KeyStroke(30, 0))
    ctx.ms_q.put(MouseStroke(0, 0, 0, 1, 1))
    it.start()
    for i in range(300):
        ctx.kb_q.put(KeyStroke(17, i % 2))
        if i % 3 == 0:
            ctx.ms_q.put(MouseStroke(0, 0, 0, 1, -1))
        if i == 150:
            it.stop_controller.request_stop("screen_io_error")  # stop from another component
        time.sleep(0.0005)
    it.join()
    ok = ctx.received == len(ctx.sent) and not ctx.filtered
    print(f"A forward-all: received={ctx.received} sent={len(ctx.sent)} filter_removed={not ctx.filtered}", ok)
    return ok


def test_destroy_while_replaying(tmp):
    logdir = tmp / "replay_src"
    logdir.mkdir(parents=True)
    with (logdir / "keyboard_log.jsonl").open("w") as f:
        for i in range(3):  # events 30 s apart: replay thread sleeps a long time
            f.write(json.dumps({"type": "keyboard", "t_ns": i * 30_000_000_000, "seq": i, "scan_code": 17,
                                "flags": 0}) + "\n")
    it, ev, ctx = make(tmp / "b", inactivity_timeout=0.2, replay_log_path=str(logdir))
    ctx.kb_q.put(KeyStroke(30, 0))
    ctx.ms_q.put(MouseStroke(0, 0, 0, 1, 1))
    it.start()
    time.sleep(1.0)  # replay starts after 0.2 s idle and then sleeps ~30 s
    replaying = it.agent_active
    t_stop = time.perf_counter()
    it.stop_controller.request_stop("user_stop")
    it.join()
    dt = ctx.destroyed_at - t_stop
    ok = replaying and dt < 0.5
    print(f"B destroy during replay: replay_active={replaying} destroy_after={dt * 1000:.0f}ms", ok)
    return ok


def test_passthrough_without_sim(tmp):
    it, ev, ctx = make(tmp / "c", sim_input=False)
    ctx.kb_q.put(KeyStroke(30, 0))
    ctx.ms_q.put(MouseStroke(0, 0, 0, 1, 1))
    it.start()
    for i in range(20):
        ctx.kb_q.put(KeyStroke(17, i % 2))
    time.sleep(0.3)
    it.stop_controller.request_stop("user_stop")
    it.join()
    ok = ctx.received == len(ctx.sent) == 22
    print(f"C sim_input=False passthrough: received={ctx.received} sent={len(ctx.sent)}", ok)
    return ok


def test_heartbeat(tmp):
    it, ev, ctx = make(tmp / "d")
    hb = Heartbeat.create()
    it.heartbeat = hb
    ctx.kb_q.put(KeyStroke(30, 0))
    ctx.ms_q.put(MouseStroke(0, 0, 0, 1, 1))
    it.start()
    time.sleep(0.3)
    t1, s1 = hb.read()
    age_ms = (time.perf_counter_ns() - t1) / 1e6
    it.stop_controller.request_stop("user_stop")
    it.join()
    _, s2 = hb.read()
    hb.close()
    ok = s1 == 1 and age_ms < 50 and s2 == STATE_STOPPED
    print(f"D heartbeat: active={s1 == 1} age={age_ms:.1f}ms final_state={s2}", ok)
    return ok


def test_keyboard_device_zero(tmp):
    # The first keyboard is device 0 on a real machine; it must not read as "no input".
    FakeContext.kb_id = 0
    try:
        it, ev, ctx = make(tmp / "e")
    finally:
        FakeContext.kb_id = 1
    ctx.kb_q.put(KeyStroke(30, 0))
    it.start()
    for i in range(20):
        ctx.ms_q.put(MouseStroke(0, 0, 0, 1, -1))
    time.sleep(0.3)
    forwarded = len(ctx.sent)
    it.stop_controller.request_stop("user_stop")
    it.join()
    ok = ctx.received == forwarded == 21 and it.keyboard_device_id == 0
    print(f"E keyboard on device 0: received={ctx.received} sent={forwarded} kb_id={it.keyboard_device_id}", ok)
    return ok


def test_mouse_only_keeps_running(tmp):
    # Moving only the mouse for longer than the detection timeout must not stop the session.
    it, ev, ctx = make(tmp / "f")
    it.device_timeout = 0.3
    it.start()
    for i in range(400):
        ctx.ms_q.put(MouseStroke(0, 0, 0, 1, -1))
        time.sleep(0.002)
    running = not ev.is_set()
    it.stop_controller.request_stop("user_stop")
    it.join()
    ok = running and ctx.received == len(ctx.sent)
    print(f"F mouse only past detection timeout: still_running={running} received={ctx.received}", ok)
    return ok


def test_no_input_times_out(tmp):
    it, ev, ctx = make(tmp / "g")
    it.device_timeout = 0.3
    it.start()
    it.join()  # nothing ever arrives: stops by itself
    reason = it.stop_controller.snapshot()["stop_reason"]
    ok = reason == "device_detection_timeout" and not ctx.filtered
    print(f"G no input at all: reason={reason}", ok)
    return ok


def test_custom_stop_key(tmp):
    # A chosen stop key ends the session; F4 then is an ordinary key, and numpad 7 (same scan
    # code as Home, without the E0 flag) must not count as Home.
    it, ev, ctx = make(tmp / "h", stop_key="home")
    ctx.kb_q.put(KeyStroke(30, 0))
    ctx.ms_q.put(MouseStroke(0, 0, 0, 1, 1))
    it.start()
    ctx.kb_q.put(KeyStroke(62, 0))  # F4
    ctx.kb_q.put(KeyStroke(62, 1))
    ctx.kb_q.put(KeyStroke(71, 0))  # numpad 7
    ctx.kb_q.put(KeyStroke(71, 1))
    time.sleep(0.3)
    still_running = not ev.is_set()
    ctx.kb_q.put(KeyStroke(71, 2))  # Home (E0)
    it.join()
    reason = it.stop_controller.snapshot()["stop_reason"]
    ok = still_running and reason == "user_stop" and len(ctx.sent) == 6
    print(f"H custom stop key: ran_through_f4_and_numpad={still_running} reason={reason} forwarded={len(ctx.sent)}",
          ok)
    return ok


def test_forward_before_log(tmp):
    it, ev, ctx = make(tmp / "i")
    order = []
    orig_send, orig_put = ctx.send, it.keyboard_queue.put_nowait

    def send(dev, stroke):
        order.append("send")
        return orig_send(dev, stroke)

    def put(item):
        order.append("log")
        return orig_put(item)

    ctx.send, it.keyboard_queue.put_nowait = send, put
    it.start()
    for i in range(20):
        ctx.kb_q.put(KeyStroke(30, i % 2))
        time.sleep(0.002)
    time.sleep(0.05)
    it.stop_controller.request_stop("test_done")
    it.join()
    pairs = [order[k:k + 2] for k in range(0, len(order) - 1, 2)]
    ok = len(pairs) >= 20 and all(p == ["send", "log"] for p in pairs[:20])
    print(f"I forward before log: first events {order[:6]} pairs={len(pairs)}", ok)
    return ok


def test_input_thread_priority(tmp):
    import interceptions.interceptor as mod
    seen = []
    orig = mod._raise_input_thread_priority
    mod._raise_input_thread_priority = lambda: seen.append(threading.current_thread().name) or True
    try:
        it, ev, ctx = make(tmp / "j")
        it.start()
        ctx.kb_q.put(KeyStroke(30, 0))
        time.sleep(0.05)
        it.stop_controller.request_stop("test_done")
        it.join()
    finally:
        mod._raise_input_thread_priority = orig
    ok = seen == ["interceptor_main"] and it._stats.get("input_thread_time_critical") is True and len(ctx.sent) >= 1
    print(f"J input loop raises its own thread priority: threads={seen}", ok)
    return ok


def main():
    tmp = Path(tempfile.mkdtemp(prefix="millicap_safety_"))
    results = [f(tmp) for f in (test_forward_all, test_destroy_while_replaying, test_passthrough_without_sim, test_forward_before_log, test_input_thread_priority,
                                test_heartbeat, test_keyboard_device_zero, test_mouse_only_keeps_running,
                                test_no_input_times_out, test_custom_stop_key)]
    print("RESULT:", "OK" if all(results) else "FAIL")
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
