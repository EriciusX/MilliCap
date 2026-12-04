/* millicap_input: native keyboard/mouse input loop for the MilliCap recorder.
 *
 * A plain C DLL (no Python C API), loaded from Python with ctypes, so one build works
 * for every Python version. It runs the time-critical part of input capture on its own
 * native thread:
 *
 *   Interception backend: wait on the driver -> QPC timestamp -> start/stop key decision
 *     -> forward the stroke -> push the event into a lock-free ring buffer.
 *     The thread also writes the input guard's heartbeat, so a stalled Python process
 *     can no longer freeze the machine's keyboard and mouse (strokes keep being forwarded;
 *     only logging falls behind).
 *   Raw Input backend: hidden message-only window -> QPC timestamp on WM_INPUT -> ring.
 *   Fake backend (tests, also builds on Linux): strokes injected with ni_fake_inject go
 *     through exactly the same decision/forward/push code as the Interception backend.
 *
 * Python drains the ring with ni_read() (ctypes releases the GIL during the call) and
 * writes the logs. Timestamps use the same clock and arithmetic as time.perf_counter_ns().
 *
 * Build: native/build.sh (MinGW-w64, x64 Windows DLL) or any C11 compiler.
 */
#ifndef _WIN32
#define _POSIX_C_SOURCE 200809L
#endif
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdatomic.h>

#ifdef _WIN32
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <winioctl.h>
#define NI_EXPORT __declspec(dllexport)
#else
#include <pthread.h>
#include <time.h>
#include <errno.h>
#define NI_EXPORT __attribute__((visibility("default")))
#endif

#define NI_VERSION 1

/* ---- event record shared with Python (interceptions/native_input.py) ---------------- */
enum { NI_KEY = 1, NI_MOUSE = 2, NI_START = 3, NI_STOP = 4, NI_ERROR = 5 };
enum { NI_BACKEND_NONE = 0, NI_BACKEND_INTERCEPTION = 1, NI_BACKEND_RAWINPUT = 2, NI_BACKEND_FAKE = 3 };

typedef struct {
    int64_t t_ns;
    int32_t kind;
    int32_t device;
    int32_t a, b, c, d, e; /* key: a=scan code, b=flags. mouse: a=x, b=y, c=flags, d=button_flags, e=button_data */
    int32_t info;          /* ExtraInformation of the stroke */
} ni_event;                /* 40 bytes */

/* ---- portability: clock, auto-reset signal, threads ------------------------------- */
#ifdef _WIN32
static int64_t g_qpf;
static int64_t qpc_ns(void) {
    LARGE_INTEGER c;
    QueryPerformanceCounter(&c);
    int64_t t = c.QuadPart, f = g_qpf; /* same as CPython's _PyTime_MulDiv(ticks, 1e9, freq) */
    return (t / f) * 1000000000LL + (t % f) * 1000000000LL / f;
}
typedef HANDLE ni_signal;
static ni_signal sig_new(void) { return CreateEventW(NULL, FALSE, FALSE, NULL); }
static void sig_set(ni_signal s) { SetEvent(s); }
static void sig_wait(ni_signal s, int ms) { WaitForSingleObject(s, ms < 0 ? INFINITE : (DWORD)ms); }
typedef HANDLE ni_thread;
typedef DWORD(WINAPI *ni_thread_fn)(LPVOID);
#define NI_THREAD_RET DWORD WINAPI
static int thread_start(ni_thread *t, ni_thread_fn fn) {
    *t = CreateThread(NULL, 0, fn, NULL, 0, NULL);
    return *t != NULL;
}
static void thread_join(ni_thread t) { if (t) { WaitForSingleObject(t, INFINITE); CloseHandle(t); } }
static int raise_priority(void) { return SetThreadPriority(GetCurrentThread(), THREAD_PRIORITY_TIME_CRITICAL) ? 1 : 0; }
#else
static int64_t qpc_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts); /* time.perf_counter_ns() on Linux */
    return (int64_t)ts.tv_sec * 1000000000LL + ts.tv_nsec;
}
typedef struct { pthread_mutex_t m; pthread_cond_t c; int set; } *ni_signal;
static ni_signal sig_new(void) {
    ni_signal s = calloc(1, sizeof(*s));
    pthread_mutex_init(&s->m, NULL);
    pthread_cond_init(&s->c, NULL);
    return s;
}
static void sig_set(ni_signal s) {
    pthread_mutex_lock(&s->m);
    s->set = 1;
    pthread_cond_signal(&s->c);
    pthread_mutex_unlock(&s->m);
}
static void sig_wait(ni_signal s, int ms) {
    pthread_mutex_lock(&s->m);
    if (!s->set) {
        if (ms < 0) {
            while (!s->set) pthread_cond_wait(&s->c, &s->m);
        } else {
            struct timespec ts;
            clock_gettime(CLOCK_REALTIME, &ts);
            ts.tv_sec += ms / 1000;
            ts.tv_nsec += (long)(ms % 1000) * 1000000L;
            if (ts.tv_nsec >= 1000000000L) { ts.tv_sec++; ts.tv_nsec -= 1000000000L; }
            while (!s->set && pthread_cond_timedwait(&s->c, &s->m, &ts) != ETIMEDOUT) {}
        }
    }
    s->set = 0;
    pthread_mutex_unlock(&s->m);
}
typedef pthread_t ni_thread;
typedef void *(*ni_thread_fn)(void *);
#define NI_THREAD_RET void *
static int thread_start(ni_thread *t, ni_thread_fn fn) { return pthread_create(t, NULL, fn, NULL) == 0; }
static void thread_join(ni_thread t) { pthread_join(t, NULL); }
static int raise_priority(void) { return 0; }
#endif

/* ---- global state (one capture per process) ------------------------------------- */
static ni_event *g_ring;
static uint64_t g_mask;
static _Atomic uint64_t g_head, g_tail;
static ni_signal g_data_sig;
static ni_thread g_thread;
static int g_thread_live;
static _Atomic int g_running;   /* loop thread is running */
static _Atomic int g_stop_req;  /* ni_stop asked the loop to end */
static int g_backend;
static char g_error[256];

static _Atomic int64_t st_pushed, st_dropped, st_read_err, st_send_err, st_max_depth, st_drained, st_priority_ok;

/* start/stop keys and forwarding (Interception and fake backends) */
static int g_has_start, g_start_scan, g_start_e0, g_has_stop, g_stop_scan, g_stop_e0;
static int g_sim_input, g_recording, g_start_down;
static int g_first_kb = -1, g_first_ms = -1;

static void set_error(const char *msg) { snprintf(g_error, sizeof(g_error), "%s", msg); }

static int ring_alloc(int capacity_log2) {
    if (capacity_log2 < 10) capacity_log2 = 10;
    if (capacity_log2 > 24) capacity_log2 = 24;
    uint64_t cap = 1ULL << capacity_log2;
    g_ring = (ni_event *)calloc((size_t)cap, sizeof(ni_event));
    if (!g_ring) { set_error("out of memory for the event ring"); return 0; }
    g_mask = cap - 1;
    atomic_store(&g_head, 0);
    atomic_store(&g_tail, 0);
    return 1;
}

/* Producer side (loop thread only). A full ring drops the record but never blocks forwarding. */
static void push(const ni_event *ev) {
    uint64_t h = atomic_load_explicit(&g_head, memory_order_relaxed);
    uint64_t t = atomic_load_explicit(&g_tail, memory_order_acquire);
    uint64_t depth = h - t;
    if (depth > g_mask) {
        atomic_fetch_add(&st_dropped, 1);
    } else {
        g_ring[h & g_mask] = *ev;
        atomic_store_explicit(&g_head, h + 1, memory_order_release);
        atomic_fetch_add(&st_pushed, 1);
        if ((int64_t)depth + 1 > atomic_load(&st_max_depth)) atomic_store(&st_max_depth, (int64_t)depth + 1);
    }
    sig_set(g_data_sig);
}

static void push_simple(int kind, int64_t t_ns) {
    ni_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.kind = kind;
    ev.t_ns = t_ns;
    ev.device = -1;
    push(&ev);
}

/* ---- heartbeat for utils/input_guard.py (two int64: t_ns, state) ------------------ */
static volatile int64_t *g_hb;
#ifdef _WIN32
static HANDLE g_hb_map;
#endif
static void hb_beat(void) { if (g_hb) g_hb[0] = qpc_ns(); }  /* aligned 8-byte stores, as in Heartbeat */
static void hb_state(int64_t state) { if (g_hb) { g_hb[0] = qpc_ns(); g_hb[1] = state; } }
static int hb_open(const wchar_t *name) {
    if (!name || !name[0]) return 1;
#ifdef _WIN32
    g_hb_map = OpenFileMappingW(FILE_MAP_WRITE | FILE_MAP_READ, FALSE, name);
    if (!g_hb_map) { set_error("cannot open the heartbeat shared memory"); return 0; }
    g_hb = (volatile int64_t *)MapViewOfFile(g_hb_map, FILE_MAP_WRITE | FILE_MAP_READ, 0, 0, 16);
    if (!g_hb) { CloseHandle(g_hb_map); g_hb_map = NULL; set_error("cannot map the heartbeat shared memory"); return 0; }
#endif
    return 1;
}
static void hb_close(void) {
#ifdef _WIN32
    if (g_hb) UnmapViewOfFile((LPCVOID)g_hb);
    if (g_hb_map) CloseHandle(g_hb_map);
    g_hb_map = NULL;
#endif
    g_hb = NULL;
}

/* ---- start/stop keys: same rules as Interceptor._hotkey ------------------------- */
enum { HOT_NONE = 0, HOT_STOP, HOT_SWALLOW, HOT_RELEASE };
static int is_key(int has, int scan, int e0, int code, int flags) {
    return has && code == scan && (((flags & 0x2) != 0) == (e0 != 0));
}
static int hotkey(int code, int flags, int64_t t_ns) {
    int down = !(flags & 0x1);
    int on_start = is_key(g_has_start, g_start_scan, g_start_e0, code, flags);
    if (down && is_key(g_has_stop, g_stop_scan, g_stop_e0, code, flags) && (g_recording || !on_start)) return HOT_STOP;
    if (!on_start) return HOT_NONE;
    if (down) {
        if (!g_start_down) {
            g_start_down = 1;
            if (!g_recording) {
                g_recording = 1;
                push_simple(NI_START, t_ns);
            }
        }
        return HOT_SWALLOW;
    }
    if (g_start_down) { g_start_down = 0; return HOT_SWALLOW; }
    return HOT_RELEASE;
}

/* ---- stroke layout (MOUSE_INPUT_DATA 24 bytes / KEYBOARD_INPUT_DATA 12 bytes) ------ */
#define KB_STROKE 12
#define MS_STROKE 24
static int is_keyboard_dev(int dev) { return dev >= 0 && dev < 10; }
static uint16_t rd16(const uint8_t *p) { uint16_t v; memcpy(&v, p, 2); return v; }
static int32_t rd32(const uint8_t *p) { int32_t v; memcpy(&v, p, 4); return v; }
static void wr16(uint8_t *p, uint16_t v) { memcpy(p, &v, 2); }
static void wr32(uint8_t *p, int32_t v) { memcpy(p, &v, 4); }

static void build_key(uint8_t *s, int code, int flags) {
    memset(s, 0, KB_STROKE);
    wr16(s + 2, (uint16_t)code);
    wr16(s + 4, (uint16_t)flags);
}
static void build_mouse(uint8_t *s, int flags, int bflags, int bdata, int x, int y) {
    memset(s, 0, MS_STROKE);
    wr16(s + 2, (uint16_t)flags);
    wr16(s + 4, (uint16_t)bflags);
    wr16(s + 6, (uint16_t)bdata);
    wr32(s + 12, x);
    wr32(s + 16, y);
}

typedef int (*forward_fn)(int dev, const uint8_t *stroke, int len);
static forward_fn g_forward;

/* Decide, forward, then push (forward before logging, as in Interceptor). Returns 1 when the stop key ended the loop. */
static int handle_stroke(int dev, const uint8_t *s, int64_t t_ns) {
    ni_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.t_ns = t_ns;
    ev.device = dev;
    if (is_keyboard_dev(dev)) {
        int code = rd16(s + 2), flags = rd16(s + 4);
        if (g_first_kb < 0) g_first_kb = dev;
        int hot = hotkey(code, flags, t_ns);
        if (hot == HOT_STOP) { push_simple(NI_STOP, t_ns); return 1; }
        if (hot == HOT_SWALLOW) return 0;
        if (hot == HOT_RELEASE) {
            if (!g_forward(dev, s, KB_STROKE)) atomic_fetch_add(&st_send_err, 1);
            return 0;
        }
        int ok;
        if (g_sim_input) {
            uint8_t sim[KB_STROKE];
            build_key(sim, code, flags);
            ok = g_forward(g_first_kb, sim, KB_STROKE) || g_forward(dev, s, KB_STROKE);
        } else {
            ok = g_forward(dev, s, KB_STROKE);
        }
        if (!ok) atomic_fetch_add(&st_send_err, 1);
        ev.kind = NI_KEY;
        ev.a = code;
        ev.b = flags;
        ev.info = rd32(s + 8);
    } else {
        int flags = rd16(s + 2), bflags = rd16(s + 4), bdata = rd16(s + 6), x = rd32(s + 12), y = rd32(s + 16);
        if (g_first_ms < 0) g_first_ms = dev;
        int ok;
        if (g_sim_input) {
            uint8_t sim[MS_STROKE];
            build_mouse(sim, flags, bflags, bdata, x, y);
            ok = g_forward(g_first_ms, sim, MS_STROKE) || g_forward(dev, s, MS_STROKE);
        } else {
            ok = g_forward(dev, s, MS_STROKE);
        }
        if (!ok) atomic_fetch_add(&st_send_err, 1);
        ev.kind = NI_MOUSE;
        ev.a = x;
        ev.b = y;
        ev.c = flags;
        ev.d = bflags;
        ev.e = bdata; /* USHORT, unsigned as logged by interception-python */
        ev.info = rd32(s + 20);
    }
    push(&ev);
    return 0;
}

static void reset_common(void) {
    atomic_store(&st_pushed, 0);
    atomic_store(&st_dropped, 0);
    atomic_store(&st_read_err, 0);
    atomic_store(&st_send_err, 0);
    atomic_store(&st_max_depth, 0);
    atomic_store(&st_drained, 0);
    atomic_store(&st_priority_ok, 0);
    atomic_store(&g_stop_req, 0);
    g_first_kb = g_first_ms = -1;
    g_start_down = 0;
    g_error[0] = 0;
}

static void set_keys(int start_scan, int start_e0, int stop_scan, int stop_e0, int sim_input) {
    g_has_start = start_scan > 0;
    g_start_scan = start_scan;
    g_start_e0 = start_e0;
    g_has_stop = stop_scan > 0;
    g_stop_scan = stop_scan;
    g_stop_e0 = stop_e0;
    g_sim_input = sim_input;
    g_recording = !g_has_start;
}

/* ---- fake backend (tests) -------------------------------------------------------- */
#define FAKE_CAP 4096
static struct { int dev; int len; uint8_t s[MS_STROKE]; } g_fake_in[FAKE_CAP], g_fake_out[FAKE_CAP];
static _Atomic int g_fake_in_head, g_fake_in_tail, g_fake_out_n;
static ni_signal g_fake_sig;
static int fake_forward(int dev, const uint8_t *s, int len) {
    int n = atomic_load(&g_fake_out_n);
    if (dev < 0 || n >= FAKE_CAP) return 0;
    g_fake_out[n].dev = dev;
    g_fake_out[n].len = len;
    memcpy(g_fake_out[n].s, s, (size_t)len);
    atomic_store(&g_fake_out_n, n + 1);
    return 1;
}
static NI_THREAD_RET fake_loop(void *arg) {
    (void)arg;
    atomic_store(&st_priority_ok, raise_priority());
    hb_state(1);
    while (!atomic_load(&g_stop_req)) {
        hb_beat();
        int t = atomic_load(&g_fake_in_tail);
        if (t == atomic_load(&g_fake_in_head)) { sig_wait(g_fake_sig, 20); continue; }
        int stop = handle_stroke(g_fake_in[t % FAKE_CAP].dev, g_fake_in[t % FAKE_CAP].s, qpc_ns());
        atomic_store(&g_fake_in_tail, t + 1);
        if (stop) break;
    }
    hb_state(2);
    atomic_store(&g_running, 0);
    sig_set(g_data_sig);
    return 0;
}

/* ---- Interception backend --------------------------------------------------------- */
#ifdef _WIN32
#define NI_CTL(fn) CTL_CODE(FILE_DEVICE_UNKNOWN, fn, METHOD_BUFFERED, FILE_ANY_ACCESS)
#define IOCTL_SET_FILTER NI_CTL(0x804)
#define IOCTL_SET_EVENT NI_CTL(0x810)
#define IOCTL_WRITE NI_CTL(0x820)
#define IOCTL_READ NI_CTL(0x840)
#define NDEV 20
static HANDLE g_dev[NDEV];
static HANDLE g_waits[NDEV + 1]; /* 20 device events + the stop event */
static HANDLE g_stop_evt;

static int icp_forward(int dev, const uint8_t *s, int len) {
    if (dev < 0 || dev >= NDEV || g_dev[dev] == INVALID_HANDLE_VALUE) return 0;
    DWORD got = 0;
    return DeviceIoControl(g_dev[dev], IOCTL_WRITE, (LPVOID)s, (DWORD)len, NULL, 0, &got, NULL) ? 1 : 0;
}
static void icp_set_filters(unsigned short kb, unsigned short ms) {
    for (int i = 0; i < NDEV; i++) {
        unsigned short f = is_keyboard_dev(i) ? kb : ms;
        DWORD got = 0;
        DeviceIoControl(g_dev[i], IOCTL_SET_FILTER, &f, sizeof(f), NULL, 0, &got, NULL);
    }
}
static void icp_close(void) {
    for (int i = 0; i < NDEV; i++) {
        if (g_dev[i] != INVALID_HANDLE_VALUE) CloseHandle(g_dev[i]);
        if (g_waits[i]) CloseHandle(g_waits[i]);
        g_dev[i] = INVALID_HANDLE_VALUE;
        g_waits[i] = NULL;
    }
    g_waits[NDEV] = NULL; /* g_stop_evt, closed by ni_stop */
}
static int icp_open(void) {
    for (int i = 0; i <= NDEV; i++) g_waits[i] = NULL;
    for (int i = 0; i < NDEV; i++) g_dev[i] = INVALID_HANDLE_VALUE;
    for (int i = 0; i < NDEV; i++) {
        char name[32];
        snprintf(name, sizeof(name), "\\\\.\\interception%02d", i);
        g_dev[i] = CreateFileA(name, GENERIC_READ, 0, NULL, OPEN_EXISTING, 0, NULL);
        g_waits[i] = CreateEventW(NULL, TRUE, FALSE, NULL);
        if (g_dev[i] == INVALID_HANDLE_VALUE || !g_waits[i]) {
            set_error("cannot open the Interception driver (installed? rebooted?)");
            icp_close();
            return 0;
        }
        HANDLE padded[2] = {g_waits[i], NULL};
        DWORD got = 0;
        if (!DeviceIoControl(g_dev[i], IOCTL_SET_EVENT, padded, sizeof(padded), NULL, 0, &got, NULL)) {
            set_error("Interception driver rejected IOCTL_SET_EVENT");
            icp_close();
            return 0;
        }
    }
    g_waits[NDEV] = g_stop_evt;
    return 1;
}
static NI_THREAD_RET icp_loop(LPVOID arg) {
    (void)arg;
    uint8_t s[MS_STROKE];
    atomic_store(&st_priority_ok, raise_priority());
    icp_set_filters(0xFFFF, 0xFFFF); /* installed right before the loop that forwards starts */
    hb_state(1);
    for (;;) {
        hb_beat();
        DWORD r = WaitForMultipleObjects(NDEV + 1, g_waits, FALSE, 50);
        if (r == WAIT_TIMEOUT) continue;
        if (r == WAIT_OBJECT_0 + NDEV) break;
        if (r >= WAIT_OBJECT_0 + NDEV) {
            push_simple(NI_ERROR, qpc_ns());
            set_error("WaitForMultipleObjects failed");
            break;
        }
        int dev = (int)(r - WAIT_OBJECT_0);
        int64_t t_ns = qpc_ns(); /* stamp first, right after the driver woke us */
        int len = is_keyboard_dev(dev) ? KB_STROKE : MS_STROKE;
        DWORD got = 0;
        /* Always read the signalled device: an unread stroke leaves its manual-reset event set. */
        if (!DeviceIoControl(g_dev[dev], IOCTL_READ, NULL, 0, s, (DWORD)len, &got, NULL)) {
            atomic_fetch_add(&st_read_err, 1);
            continue;
        }
        if ((int)got < len) continue;
        if (handle_stroke(dev, s, t_ns)) break; /* stop key: not forwarded */
    }
    /* Release keyboard and mouse, then forward whatever was still queued so no key stays down. */
    icp_set_filters(0, 0);
    for (int dev = 0; dev < NDEV; dev++) {
        int len = is_keyboard_dev(dev) ? KB_STROKE : MS_STROKE;
        for (int k = 0; k < 256; k++) {
            DWORD got = 0;
            if (!DeviceIoControl(g_dev[dev], IOCTL_READ, NULL, 0, s, (DWORD)len, &got, NULL) || (int)got < len) break;
            icp_forward(dev, s, len);
            atomic_fetch_add(&st_drained, 1);
        }
    }
    hb_state(2);
    atomic_store(&g_running, 0);
    sig_set(g_data_sig);
    return 0;
}

/* ---- Raw Input backend ------------------------------------------------------------ */
static HWND g_ri_hwnd;
static ni_signal g_ri_ready;
static int g_ri_ok;
static wchar_t g_ri_class[64];

static void ri_handle(HRAWINPUT h, int64_t t_ns) {
    RAWINPUT ri;
    UINT size = sizeof(ri);
    if (GetRawInputData(h, RID_INPUT, &ri, &size, sizeof(RAWINPUTHEADER)) == (UINT)-1) {
        atomic_fetch_add(&st_read_err, 1);
        return;
    }
    ni_event ev;
    memset(&ev, 0, sizeof(ev));
    ev.t_ns = t_ns;
    ev.device = -1;
    if (ri.header.dwType == RIM_TYPEMOUSE) {
        ev.kind = NI_MOUSE;
        ev.a = ri.data.mouse.lLastX;
        ev.b = ri.data.mouse.lLastY;
        ev.c = ri.data.mouse.usFlags;
        ev.d = ri.data.mouse.usButtonFlags;
        ev.e = ri.data.mouse.usButtonData;
        ev.info = (int32_t)ri.data.mouse.ulExtraInformation;
    } else if (ri.header.dwType == RIM_TYPEKEYBOARD) {
        if (ri.data.keyboard.VKey == 0xFF || ri.data.keyboard.MakeCode == 0) return; /* fake shifts, escapes */
        ev.kind = NI_KEY;
        ev.a = ri.data.keyboard.MakeCode;
        ev.b = ri.data.keyboard.Flags;
        ev.info = (int32_t)ri.data.keyboard.ExtraInformation;
    } else {
        return;
    }
    push(&ev);
}

static NI_THREAD_RET ri_loop(LPVOID arg) {
    (void)arg;
    atomic_store(&st_priority_ok, raise_priority());
    HINSTANCE hinst = GetModuleHandleW(NULL);
    WNDCLASSW wc;
    memset(&wc, 0, sizeof(wc));
    swprintf(g_ri_class, 64, L"IfaceNativeRawInput%lu", (unsigned long)GetCurrentThreadId());
    wc.lpfnWndProc = DefWindowProcW;
    wc.hInstance = hinst;
    wc.lpszClassName = g_ri_class;
    g_ri_ok = 0;
    if (!RegisterClassW(&wc)) { set_error("RegisterClassW failed"); sig_set(g_ri_ready); goto out; }
    g_ri_hwnd = CreateWindowExW(0, g_ri_class, L"millicap_native_rawinput", 0, 0, 0, 0, 0, HWND_MESSAGE, NULL, hinst, NULL);
    if (!g_ri_hwnd) { set_error("CreateWindowExW failed"); sig_set(g_ri_ready); goto out_class; }
    RAWINPUTDEVICE rid[2] = {{0x01, 0x02, RIDEV_INPUTSINK, g_ri_hwnd}, {0x01, 0x06, RIDEV_INPUTSINK, g_ri_hwnd}};
    if (!RegisterRawInputDevices(rid, 2, sizeof(RAWINPUTDEVICE))) {
        set_error("RegisterRawInputDevices failed");
        sig_set(g_ri_ready);
        goto out_window;
    }
    g_ri_ok = 1;
    sig_set(g_ri_ready);
    {
        HANDLE stop = g_stop_evt;
        MSG msg;
        while (!atomic_load(&g_stop_req)) {
            DWORD r = MsgWaitForMultipleObjects(1, &stop, FALSE, 50, QS_ALLINPUT);
            if (r == WAIT_OBJECT_0) break;
            while (PeekMessageW(&msg, NULL, 0, 0, PM_REMOVE)) {
                if (msg.message == WM_INPUT) ri_handle((HRAWINPUT)msg.lParam, qpc_ns()); /* stamp first */
                DispatchMessageW(&msg); /* DefWindowProc frees the WM_INPUT data */
            }
        }
        RAWINPUTDEVICE rm[2] = {{0x01, 0x02, RIDEV_REMOVE, NULL}, {0x01, 0x06, RIDEV_REMOVE, NULL}};
        RegisterRawInputDevices(rm, 2, sizeof(RAWINPUTDEVICE));
    }
out_window:
    DestroyWindow(g_ri_hwnd);
    g_ri_hwnd = NULL;
out_class:
    UnregisterClassW(g_ri_class, hinst);
out:
    atomic_store(&g_running, 0);
    sig_set(g_data_sig);
    return 0;
}
#endif /* _WIN32 */

/* ---- exported API ------------------------------------------------------------------ */
NI_EXPORT int ni_version(void) { return NI_VERSION; }
NI_EXPORT int ni_event_size(void) { return (int)sizeof(ni_event); }
NI_EXPORT int64_t ni_now_ns(void) { return qpc_ns(); }
NI_EXPORT int ni_running(void) { return atomic_load(&g_running); }
NI_EXPORT int ni_backend(void) { return g_backend; }
NI_EXPORT int ni_last_error(char *buf, int n) {
    if (!buf || n <= 0) return 0;
    snprintf(buf, (size_t)n, "%s", g_error);
    return (int)strlen(buf);
}

static int begin(int capacity_log2) {
    if (g_thread_live) { set_error("a capture is already running in this process"); return 0; }
#ifdef _WIN32
    if (!g_qpf) { LARGE_INTEGER f; QueryPerformanceFrequency(&f); g_qpf = f.QuadPart; }
#endif
    reset_common();
    free(g_ring);
    g_ring = NULL;
    if (!ring_alloc(capacity_log2)) return 0;
    if (!g_data_sig) g_data_sig = sig_new();
#ifdef _WIN32
    if (g_stop_evt) CloseHandle(g_stop_evt);
    g_stop_evt = CreateEventW(NULL, TRUE, FALSE, NULL);
    if (!g_stop_evt) { set_error("CreateEvent failed"); return 0; }
#endif
    return 1;
}

static int launch(ni_thread_fn fn, int backend) {
    g_backend = backend;
    atomic_store(&g_running, 1);
    if (!thread_start(&g_thread, fn)) {
        atomic_store(&g_running, 0);
        set_error("cannot start the input thread");
        return 0;
    }
    g_thread_live = 1;
    return 1;
}

/* Interception: start_scan/stop_scan 0 = no such key. hb_name: the input guard's shared memory (or NULL).
   Returns 0 on success, <0 on error (ni_last_error). */
NI_EXPORT int ni_start_interception(int start_scan, int start_e0, int stop_scan, int stop_e0, int sim_input,
                                    const wchar_t *hb_name, int capacity_log2) {
#ifdef _WIN32
    if (!begin(capacity_log2)) return -1;
    set_keys(start_scan, start_e0, stop_scan, stop_e0, sim_input);
    if (!hb_open(hb_name)) return -2;
    if (!icp_open()) { hb_close(); return -3; }
    g_forward = icp_forward;
    if (!launch((ni_thread_fn)icp_loop, NI_BACKEND_INTERCEPTION)) { icp_close(); hb_close(); return -4; }
    return 0;
#else
    (void)start_scan; (void)start_e0; (void)stop_scan; (void)stop_e0; (void)sim_input; (void)hb_name; (void)capacity_log2;
    set_error("Interception needs Windows");
    return -9;
#endif
}

NI_EXPORT int ni_start_rawinput(int capacity_log2) {
#ifdef _WIN32
    if (!begin(capacity_log2)) return -1;
    if (!g_ri_ready) g_ri_ready = sig_new();
    if (!launch((ni_thread_fn)ri_loop, NI_BACKEND_RAWINPUT)) return -4;
    sig_wait(g_ri_ready, 5000);
    if (!g_ri_ok) {
        thread_join(g_thread);
        g_thread_live = 0;
        return -3;
    }
    return 0;
#else
    (void)capacity_log2;
    set_error("Raw Input needs Windows");
    return -9;
#endif
}

NI_EXPORT int ni_start_fake(int start_scan, int start_e0, int stop_scan, int stop_e0, int sim_input,
                            const wchar_t *hb_name, int capacity_log2) {
    if (!begin(capacity_log2)) return -1;
    set_keys(start_scan, start_e0, stop_scan, stop_e0, sim_input);
    if (!hb_open(hb_name)) return -2;
    if (!g_fake_sig) g_fake_sig = sig_new();
    atomic_store(&g_fake_in_head, 0);
    atomic_store(&g_fake_in_tail, 0);
    atomic_store(&g_fake_out_n, 0);
    g_forward = fake_forward;
    if (!launch((ni_thread_fn)fake_loop, NI_BACKEND_FAKE)) { hb_close(); return -4; }
    return 0;
}

/* Copies up to max events; waits up to timeout_ms when none are pending. Single consumer. */
NI_EXPORT int ni_read(ni_event *out, int max, int timeout_ms) {
    if (!g_ring || !out || max <= 0) return 0;
    uint64_t t = atomic_load_explicit(&g_tail, memory_order_relaxed);
    uint64_t h = atomic_load_explicit(&g_head, memory_order_acquire);
    if (h == t && timeout_ms != 0 && atomic_load(&g_running)) {
        sig_wait(g_data_sig, timeout_ms);
        h = atomic_load_explicit(&g_head, memory_order_acquire);
    }
    int n = 0;
    while (t != h && n < max) {
        out[n++] = g_ring[t & g_mask];
        t++;
    }
    atomic_store_explicit(&g_tail, t, memory_order_release);
    return n;
}

/* Inject a stroke (replay). kind 1: a=code b=flags. kind 2: a=x b=y c=flags d=button_flags e=button_data. */
NI_EXPORT int ni_send(int device, int kind, int a, int b, int c, int d, int e) {
    if (!g_forward || !atomic_load(&g_running)) return 0;
    uint8_t s[MS_STROKE];
    if (kind == NI_KEY) {
        if (!is_keyboard_dev(device)) return 0;
        build_key(s, a, b);
        return g_forward(device, s, KB_STROKE);
    }
    if (kind == NI_MOUSE) {
        if (device < 10 || device >= 20) return 0;
        build_mouse(s, c, d, e, a, b);
        return g_forward(device, s, MS_STROKE);
    }
    return 0;
}

/* Ends the loop (removes the filter, forwards what is still queued) and closes everything.
   Events already in the ring stay readable with ni_read. */
NI_EXPORT int ni_stop(void) {
    if (!g_thread_live) return 0;
    atomic_store(&g_stop_req, 1);
#ifdef _WIN32
    if (g_stop_evt) SetEvent(g_stop_evt);
#endif
    if (g_fake_sig) sig_set(g_fake_sig);
    thread_join(g_thread);
    g_thread_live = 0;
#ifdef _WIN32
    if (g_backend == NI_BACKEND_INTERCEPTION) icp_close();
#endif
    hb_close();
    g_forward = NULL;
    atomic_store(&g_running, 0);
    return 1;
}

/* pushed, dropped, read_errors, send_errors, priority_ok, max_ring_depth, drained_on_stop, backend, running */
NI_EXPORT int ni_stats(int64_t *out, int n) {
    int64_t v[9] = {atomic_load(&st_pushed), atomic_load(&st_dropped), atomic_load(&st_read_err),
                    atomic_load(&st_send_err), atomic_load(&st_priority_ok), atomic_load(&st_max_depth),
                    atomic_load(&st_drained), g_backend, atomic_load(&g_running)};
    int k = n < 9 ? n : 9;
    for (int i = 0; i < k; i++) out[i] = v[i];
    return k;
}

/* ---- test hooks (fake backend) ------------------------------------------------------ */
NI_EXPORT int ni_fake_inject(int device, int kind, int a, int b, int c, int d, int e) {
    int h = atomic_load(&g_fake_in_head);
    if (h - atomic_load(&g_fake_in_tail) >= FAKE_CAP) return 0;
    int i = h % FAKE_CAP;
    g_fake_in[i].dev = device;
    if (kind == NI_KEY) { build_key(g_fake_in[i].s, a, b); g_fake_in[i].len = KB_STROKE; }
    else { build_mouse(g_fake_in[i].s, c, d, e, a, b); g_fake_in[i].len = MS_STROKE; }
    atomic_store(&g_fake_in_head, h + 1);
    if (g_fake_sig) sig_set(g_fake_sig);
    return 1;
}
NI_EXPORT int ni_fake_sent_count(void) { return atomic_load(&g_fake_out_n); }
/* out[7] = kind, a, b, c, d, e (same meaning as ni_send); returns the target device or -1. */
NI_EXPORT int ni_fake_sent(int idx, int32_t *out) {
    if (idx < 0 || idx >= atomic_load(&g_fake_out_n)) return -1;
    const uint8_t *s = g_fake_out[idx].s;
    memset(out, 0, 6 * sizeof(int32_t));
    if (g_fake_out[idx].len == KB_STROKE) {
        out[0] = NI_KEY; out[1] = rd16(s + 2); out[2] = rd16(s + 4);
    } else {
        out[0] = NI_MOUSE; out[1] = rd32(s + 12); out[2] = rd32(s + 16); out[3] = rd16(s + 2); out[4] = rd16(s + 4);
        out[5] = rd16(s + 6);
    }
    return g_fake_out[idx].dev;
}
