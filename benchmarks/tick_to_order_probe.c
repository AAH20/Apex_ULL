/* SPDX-License-Identifier: AGPL-3.0-or-later */
/*
 * Tick-to-order path probe.
 *
 * One market-data tick, held in a wire-ordered 24-byte record, is decoded,
 * applied to the instrument's top of book, turned into a size-weighted
 * signal, passed through a pre-trade risk check (kill switch, price collar,
 * size cap, notional cap, position limit) and encoded as a 24-byte order.
 * Every iteration is timestamped immediately before the decode and
 * immediately after the order encode, so the samples are individual-path
 * durations in nanoseconds.
 *
 * The path is in-memory software only: no NIC, no kernel bypass, no real
 * feed protocol and no matching engine.  The clock read overhead is measured
 * separately and reported (timer_overhead_ns).
 *
 * Usage: tick_to_order_probe <iterations> <warmup> [cpu]
 * Prints one JSON object on stdout: elapsed_ns, clock_name,
 * clock_resolution_ns, timer_overhead_ns, accepted_orders, rejected_orders,
 * samples (chronological, ns).
 */
#if defined(__linux__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif
#define _POSIX_C_SOURCE 200809L

#include <inttypes.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#if defined(__APPLE__)
#include <mach/mach_time.h>

static mach_timebase_info_data_t g_timebase;

static void clock_init(void) { mach_timebase_info(&g_timebase); }
static const char *clock_name(void) { return "mach_absolute_time"; }
static uint64_t clock_resolution_ns(void) {
    /* The counter steps every numer/denom nanoseconds; round up to a whole ns. */
    return (uint64_t)((g_timebase.numer + g_timebase.denom - 1) / g_timebase.denom);
}
static inline uint64_t now_ns(void) {
    return (uint64_t)(((__uint128_t)mach_absolute_time() * g_timebase.numer) /
                      g_timebase.denom);
}
#else
static void clock_init(void) {}
static const char *clock_name(void) { return "CLOCK_MONOTONIC"; }
static uint64_t clock_resolution_ns(void) {
    struct timespec r;
    if (clock_getres(CLOCK_MONOTONIC, &r) != 0) return 1;
    return (uint64_t)r.tv_sec * 1000000000ULL + (uint64_t)r.tv_nsec;
}
static inline uint64_t now_ns(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * 1000000000ULL + (uint64_t)t.tv_nsec;
}
#endif

#if defined(__linux__)
#include <sched.h>
static int set_cpu(int cpu) {
    if (cpu < 0) return 0;
    cpu_set_t set;
    CPU_ZERO(&set);
    CPU_SET(cpu, &set);
    return sched_setaffinity(0, sizeof(set), &set);
}
#else
static int set_cpu(int cpu) {
    /* macOS offers no hard CPU pin from an unprivileged process. */
    (void)cpu;
    return 0;
}
#endif

#define TICK_POOL 256u
#define INSTRUMENTS 16
#define PRICE_SCALE_UNITS 10000LL /* fixed point: price * 10000 */
#define COLLAR_BPS 50LL           /* +/- 0.50% around the opening mid */
#define MAX_NOTIONAL 3000000000LL  /* 300,000.00 in price*quantity units */
#define BASE_MID 1000000LL        /* 100.0000 */

/* A wire tick record: 24 bytes, big-endian fields. */
typedef struct {
    uint32_t instrument;
    uint32_t seq;
    int32_t bid;
    int32_t ask;
    uint32_t bid_qty;
    uint32_t ask_qty;
} __attribute__((packed)) tick_wire_t;

/* A wire order record: 20 bytes. */
typedef struct {
    uint32_t instrument;
    uint32_t seq;
    int32_t price;
    int32_t qty;
    uint8_t side;   /* 1 buy, 2 sell, 0 not sent */
    uint8_t reason; /* 0 accepted, 1 kill switch, 2 collar, 3 position limit, 4 notional */
    uint16_t checksum;
} __attribute__((packed)) order_wire_t;

typedef struct {
    int64_t bid;
    int64_t ask;
    int64_t bid_qty;
    int64_t ask_qty;
    int64_t position;
    int64_t ref_price;
} book_t;

typedef struct {
    book_t book[INSTRUMENTS];
    int64_t position_limit;
    int32_t max_qty;
    volatile int32_t kill_switch;
} state_t;

static inline uint32_t bswap32(uint32_t v) { return __builtin_bswap32(v); }

static uint64_t g_rng = 0x4150504558554c4cULL; /* deterministic stream */

static uint64_t xorshift64(void) {
    uint64_t x = g_rng;
    x ^= x << 13;
    x ^= x >> 7;
    x ^= x << 17;
    return (g_rng = x);
}

static void make_tick_bytes(uint8_t (*ticks)[sizeof(tick_wire_t)]) {
    int32_t mid[INSTRUMENTS];
    for (int i = 0; i < INSTRUMENTS; i++) mid[i] = (int32_t)(BASE_MID + (int64_t)i * 250);
    for (unsigned k = 0; k < TICK_POOL; k++) {
        int inst = (int)(xorshift64() % (uint64_t)INSTRUMENTS);
        int32_t drift = (int32_t)(xorshift64() % 5u) - 2;
        int32_t m = mid[inst] + drift;
        mid[inst] = m;
        int32_t half = 1 + (int32_t)(xorshift64() % 3u);
        tick_wire_t w;
        w.instrument = bswap32((uint32_t)inst);
        w.seq = bswap32(k + 1u);
        w.bid = (int32_t)bswap32((uint32_t)(m - half));
        w.ask = (int32_t)bswap32((uint32_t)(m + half));
        w.bid_qty = bswap32(100u + (uint32_t)(xorshift64() % 900u));
        w.ask_qty = bswap32(100u + (uint32_t)(xorshift64() % 900u));
        memcpy(ticks[k], &w, sizeof w);
    }
}

/* The measured path.  Returns 0 when an order was encoded, otherwise the
 * rejection reason (1 kill switch, 2 collar, 3 position limit, 4 notional). */
static inline uint32_t tick_to_order(const uint8_t *msg, state_t *s, order_wire_t *o) {
    /* 1. decode the 24-byte big-endian tick record */
    tick_wire_t w;
    memcpy(&w, msg, sizeof w);
    const uint32_t inst = bswap32(w.instrument);
    const uint32_t seq = bswap32(w.seq);
    const int64_t bid = (int32_t)bswap32((uint32_t)w.bid);
    const int64_t ask = (int32_t)bswap32((uint32_t)w.ask);
    const int64_t bid_qty = bswap32(w.bid_qty);
    const int64_t ask_qty = bswap32(w.ask_qty);

    /* 2. update the instrument's top of book */
    book_t *b = &s->book[inst & (INSTRUMENTS - 1)];
    b->bid = bid;
    b->ask = ask;
    b->bid_qty = bid_qty;
    b->ask_qty = ask_qty;

    /* 3. signal: book imbalance decides the side; |imbalance| scales the size */
    const int64_t total = bid_qty + ask_qty;
    const int64_t imbalance = bid_qty - ask_qty;
    const int side = imbalance >= 0 ? 1 : -1;
    const int64_t abs_imbalance = imbalance >= 0 ? imbalance : -imbalance;
    int64_t qty = 1000 + (abs_imbalance * 1000) / total;
    const int64_t price = side > 0 ? ask : bid;

    /* 4. pre-trade risk */
    o->instrument = inst;
    o->seq = seq;
    o->price = 0;
    o->qty = 0;
    o->side = (uint8_t)(side > 0 ? 1 : 2);
    o->reason = 0;
    o->checksum = 0;

    if (s->kill_switch) {
        o->side = 0;
        o->reason = 1;
        return 1;
    }
    const int64_t ref = b->ref_price;
    const int64_t diff = price - ref;
    const int64_t abs_diff = diff >= 0 ? diff : -diff;
    if (abs_diff * PRICE_SCALE_UNITS > ref * COLLAR_BPS) {
        o->side = 0;
        o->reason = 2;
        return 2;
    }
    if (qty > s->max_qty) qty = s->max_qty;
    if (price * qty > MAX_NOTIONAL) {
        o->side = 0;
        o->reason = 4;
        return 4;
    }
    const int64_t post = b->position + (int64_t)side * qty;
    if (post > s->position_limit || post < -s->position_limit) {
        o->side = 0;
        o->reason = 3;
        return 3;
    }
    b->position = post;

    /* 5. encode the 20-byte order */
    o->price = (int32_t)price;
    o->qty = (int32_t)qty;
    o->checksum = (uint16_t)(((uint32_t)o->instrument ^ (uint32_t)o->price ^
                              (uint32_t)o->qty ^ o->seq) & 0xffffu);
    return 0;
}

static int cmp_u64(const void *a, const void *b) {
    uint64_t x = *(const uint64_t *)a, y = *(const uint64_t *)b;
    return (x > y) - (x < y);
}

int main(int argc, char **argv) {
    if (argc < 3 || argc > 4) return 2;
    const uint64_t count = strtoull(argv[1], NULL, 10);
    const uint64_t warmup = strtoull(argv[2], NULL, 10);
    const int cpu = argc == 4 ? atoi(argv[3]) : -1;
    if (!count || count > 100000000ULL || warmup > 100000000ULL) return 2;

    clock_init();
    (void)set_cpu(cpu);

    static uint8_t ticks[TICK_POOL][sizeof(tick_wire_t)];
    make_tick_bytes(ticks);

    state_t st;
    memset(&st, 0, sizeof st);
    st.position_limit = 1LL << 50;
    st.max_qty = 1000000;
    st.kill_switch = 0;
    for (int i = 0; i < INSTRUMENTS; i++) {
        st.book[i].ref_price = BASE_MID + (int64_t)i * 250;
    }

    uint64_t *samples = malloc(sizeof(uint64_t) * (size_t)count);
    if (!samples) return 2;

    order_wire_t o;
    memset(&o, 0, sizeof o);
    uint64_t sink = 0;

    for (uint64_t i = 0; i < warmup; i++) {
        (void)tick_to_order(ticks[i & (TICK_POOL - 1u)], &st, &o);
        sink ^= (uint64_t)o.price * 31u + (uint64_t)o.qty * 17u + (uint64_t)o.seq;
    }
    for (int i = 0; i < INSTRUMENTS; i++) st.book[i].position = 0;

    uint64_t accepted = 0, rejected = 0;
    const uint64_t start = now_ns();
    for (uint64_t i = 0; i < count; i++) {
        const uint8_t *m = ticks[i & (TICK_POOL - 1u)];
        const uint64_t t0 = now_ns();
        const uint32_t r = tick_to_order(m, &st, &o);
        const uint64_t t1 = now_ns();
        samples[i] = t1 - t0;
        if (r == 0) accepted++;
        else rejected++;
        sink ^= (uint64_t)o.price * 31u + (uint64_t)o.qty * 17u + (uint64_t)o.seq;
    }
    const uint64_t elapsed = now_ns() - start;

    /* Timer overhead: two back-to-back clock reads with nothing between them. */
    const size_t oh_n = 10000;
    static uint64_t oh[10000];
    uint64_t oh_sum = 0;
    for (size_t i = 0; i < oh_n; i++) {
        const uint64_t a = now_ns();
        const uint64_t b = now_ns();
        oh[i] = b - a;
        oh_sum += oh[i];
    }
    qsort(oh, oh_n, sizeof(uint64_t), cmp_u64);
    const uint64_t timer_overhead_ns = oh[oh_n / 2];
    const uint64_t timer_overhead_mean_ns = (oh_sum + oh_n / 2) / oh_n;

    volatile uint64_t keep = sink;
    (void)keep;

    printf("{\"elapsed_ns\":%" PRIu64 ",\"clock_name\":\"%s\","
           "\"clock_resolution_ns\":%" PRIu64 ",\"timer_overhead_ns\":%" PRIu64 ","
           "\"timer_overhead_mean_ns\":%" PRIu64 ","
           "\"accepted_orders\":%" PRIu64 ",\"rejected_orders\":%" PRIu64 ",\"samples\":[",
           elapsed, clock_name(), clock_resolution_ns(), timer_overhead_ns,
           timer_overhead_mean_ns, accepted, rejected);
    for (uint64_t i = 0; i < count; i++) {
        printf("%s%" PRIu64, i ? "," : "", samples[i]);
    }
    puts("]}");
    free(samples);
    return 0;
}
