#!/usr/bin/env python3
"""Execute the native tick-to-order path probe and retain an Apex evidence envelope.

One tick of a deterministic synthetic market-data stream is decoded from a wire-ordered
24-byte record, applied to the instrument's top of book, turned into a size-weighted signal,
passed through a pre-trade risk check and encoded as a 20-byte order.  The timestamps bracket
the decode and the order encode, so ``samples.json`` holds individual path durations.

This is an in-memory software path.  It is not a NIC, kernel-bypass or tick-to-trade
measurement and it says so in the record's limitations.
"""
import argparse
import hashlib
import json
import math
import os
import platform
import shlex
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

#: Declared targets for the software path, kept next to the configuration so a reader can
#: see what the probe was aiming at without reading the README.
TARGETS_NS = {"p50": 2000, "p99_9": 20000}


def dump(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + '\n')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def nearest_rank(sorted_samples, prob):
    return sorted_samples[max(0, math.ceil(prob * len(sorted_samples)) - 1)]


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--iterations', type=int, default=100000)
    parser.add_argument('--warmup', type=int, default=10000)
    parser.add_argument('--cpu', type=int, default=None)
    args = parser.parse_args(argv)
    if not 0 < args.iterations <= 100000000 or not 0 <= args.warmup <= 100000000:
        parser.error('invalid iteration/warmup bound')
    if args.output.exists() and any(args.output.iterdir()):
        parser.error('output must be absent or empty to preserve prior evidence')

    compiler = shlex.split(os.getenv('CC', 'cc'))
    flags = ['-std=c11', '-D_POSIX_C_SOURCE=200809L', '-O2', '-pthread']
    if os.getenv('SDKROOT') and platform.system() == 'Darwin':
        flags += ['-isysroot', os.environ['SDKROOT']]

    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    dirty = bool(
        subprocess.check_output(
            ['git', 'status', '--porcelain', '--untracked-files=no'], cwd=ROOT, text=True
        ).strip()
    )
    sources = ['benchmarks/tick_to_order_probe.c']
    with tempfile.TemporaryDirectory() as temp:
        executable = Path(temp) / 'tick_to_order_probe'
        subprocess.run(
            compiler + flags + [str(ROOT / sources[0]), '-o', str(executable)], check=True
        )
        run = [str(executable), str(args.iterations), str(args.warmup)]
        if args.cpu is not None:
            run.append(str(args.cpu))
        data = json.loads(subprocess.check_output(run, text=True))
        build = {
            'compiler_version': subprocess.check_output(compiler + ['--version'], text=True)
            .splitlines()[0],
            'flags': [Path(f).name if f.startswith('/') else f for f in flags],
            'sources': {p: sha(ROOT / p) for p in sources},
            'executable_sha256': sha(executable),
        }

    samples = data['samples']
    if len(samples) != args.iterations or data['elapsed_ns'] <= 0:
        raise ValueError('invalid native run')
    if data['accepted_orders'] + data['rejected_orders'] != args.iterations:
        raise ValueError('traffic accounting does not close')

    output = args.output
    output.mkdir(parents=True, exist_ok=True)

    config = {
        'iterations': args.iterations,
        'warmup': args.warmup,
        'targets_ns': TARGETS_NS,
        'boundary': 'CLOCK_MONOTONIC / mach_absolute_time before the wire decode to after the '
        'order encode of one tick',
        'build': build,
    }
    spec = {
        'id': 'apex.ull.tick_to_order.software_path',
        'version': '0.1.0',
        'boundary': 'CLOCK_MONOTONIC before tick decode to after order encode',
        'path': 'decode 24-byte wire tick -> top-of-book update -> size-weighted imbalance '
        'signal -> pre-trade risk (kill switch, collar, size cap, notional cap, position '
        'limit) -> encode 20-byte order',
        'stream': 'deterministic synthetic tick pool of 256 records seeded 0x4150504558554c4c',
        'payload': 'wire-ordered 24-byte tick records held in memory',
    }
    cpu = platform.processor() or platform.machine()
    if platform.system() == 'Darwin':
        identification = subprocess.run(
            ['sysctl', '-n', 'machdep.cpu.brand_string'], capture_output=True, text=True
        )
        cpu = identification.stdout.strip() if identification.returncode == 0 else 'unknown'
    inventory = {
        'os': platform.system(),
        'os_version': platform.release(),
        'architecture': platform.machine(),
        'cpu': cpu,
        'logical_cpus': os.cpu_count(),
        'nic': 'not used',
        'affinity': 'not pinned' if args.cpu is None else 'requested cpu %d' % args.cpu,
        'power_policy': 'not controlled',
        'timer_overhead_ns_p50': data['timer_overhead_ns'],
        'timer_overhead_ns_mean': data['timer_overhead_mean_ns'],
    }
    throughput = {
        'elapsed_ns': data['elapsed_ns'],
        'completed_count': args.iterations,
        'population': 'single-tick decode-to-order-encode software paths',
        'amortised_mean_ns': data['elapsed_ns'] / args.iterations,
        'accepted_orders': data['accepted_orders'],
        'rejected_orders': data['rejected_orders'],
    }

    files = {
        'config.json': config,
        'workload.json': spec,
        'input.json': {'iterations': args.iterations, 'tick_pool': 256, 'seed': 0x4150504558554C4C},
        'inventory.json': inventory,
        'build.json': build,
        'clock.json': {
            'name': data['clock_name'],
            'declared_resolution_ns': data['clock_resolution_ns'],
            'calibrated_uncertainty_ns': None,
            'read_overhead_ns_p50': data['timer_overhead_ns'],
            'read_overhead_ns_mean': data['timer_overhead_mean_ns'],
        },
        'schedule.json': {
            'mode': 'closed_loop_sequential',
            'warmup': args.warmup,
            'measurement_iterations': args.iterations,
            'per_iteration_ticks': 1,
        },
        'samples.json': samples,
        'throughput.json': throughput,
    }
    for name, value in files.items():
        dump(output / name, value)

    role = {
        'throughput.json': 'throughput_accounting',
        'samples.json': 'chronological_latency_samples_ns',
        'inventory.json': 'platform_inventory',
        'build.json': 'implementation',
    }
    artifacts = [
        {
            'id': name.removesuffix('.json'),
            'role': role.get(name, 'configuration'),
            'location': name,
            'sha256': sha(output / name),
            'visibility': 'public',
        }
        for name in files
    ]

    ordered = sorted(samples)
    population = 'single-tick decode-to-order-encode software paths'
    metrics = [
        {
            'id': 'tick_to_order.' + statistic,
            'value': nearest_rank(ordered, prob),
            'unit': 'ns',
            'statistic': statistic,
            'population': population,
            'direction': 'lower',
        }
        for statistic, prob in [('p50', 0.5), ('p99', 0.99), ('p99.9', 0.999), ('p99.99', 0.9999)]
    ]
    metrics.append(
        {
            'id': 'tick_to_order.rate',
            'value': args.iterations / (data['elapsed_ns'] / 1e9),
            'unit': 'events/s',
            'statistic': 'rate',
            'population': population,
            'direction': 'higher',
        }
    )
    metrics.append(
        {
            'id': 'tick_to_order.amortised_mean',
            'value': data['elapsed_ns'] / args.iterations,
            'unit': 'ns',
            'statistic': 'mean',
            'population': population,
            'direction': 'lower',
        }
    )
    metrics.append(
        {
            'id': 'clock.read_overhead.mean',
            'value': data['timer_overhead_mean_ns'],
            'unit': 'ns',
            'statistic': 'mean',
            'population': 'two back-to-back clock reads with nothing between them',
            'direction': 'lower',
        }
    )

    record = {
        'schema_version': '0.1.0',
        'run_id': 'apex-ull-tick-to-order-'
        + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'),
        'status': 'valid',
        'claim_kind': 'measured',
        'provenance': {
            'repository_url': 'https://github.com/AAH20/Apex_ULL',
            'commit': commit,
            'dirty': dirty,
            'config_sha256': sha(output / 'config.json'),
            'recorded_at': datetime.now(timezone.utc).isoformat(),
            'sources': [],
        },
        'workload': {
            'id': spec['id'],
            'version': '0.1.0',
            'kind': 'open',
            'spec_sha256': sha(output / 'workload.json'),
            'input_sha256': sha(output / 'input.json'),
            'rights': 'public_redistributable',
            'semantics': spec['boundary'],
            'frame_integrity_policy': 'not_applicable',
        },
        'platform': {
            'inventory_artifact': 'inventory',
            'implementation_artifact': 'build',
            'transport_backend': 'in_memory',
            'backend_status': 'simulated',
        },
        'evidence': {
            'implementation': 'software',
            'environment': 'cpu',
            'validation': 'none',
            'validation_receipt': None,
        },
        'measurement': {
            'method': 'software_clock',
            'start_boundary': 'before the 24-byte wire tick decode',
            'stop_boundary': 'after the 20-byte order encode',
            'clock_artifact': 'clock',
            'calibration_artifact': None,
            'resolution_ns': max(1, data['clock_resolution_ns']),
            'uncertainty_artifact': None,
            'warmup_policy': 'exclude first %d iterations' % args.warmup,
            'sampling_policy': 'all measured iterations in chronological order; nearest-rank quantiles',
            'sample_count': args.iterations,
        },
        'traffic': {
            'schedule_artifact': 'schedule',
            'offered_count': args.iterations,
            'accepted_count': args.iterations,
            'completed_count': args.iterations,
            'rejected_count': 0,
            'dropped_count': 0,
            'duplicate_output_count': 0,
            'wrong_output_count': 0,
            'unresolved_count': 0,
            'orders_accepted': data['accepted_orders'],
            'orders_rejected': data['rejected_orders'],
        },
        'metrics': metrics,
        'artifacts': artifacts,
        'limitations': [
            'In-memory software path only: no NIC, no kernel bypass and no tick-to-trade measurement.',
            'The tick stream is a deterministic synthetic 256-record pool, not a licensed feed or replay.',
            'Timer, loop and checksum overhead are included; CPU placement and power policy are uncontrolled.',
            'Declared clock resolution is not calibrated uncertainty; finite samples do not establish a global latency bound.',
            'Where a sample is below the clock resolution it reads as the resolution step, so quantiles at or below that step are upper bounds.',
            'Build recipe and binary digest are retained; binary replay requires rebuilding the identified source and toolchain.',
            'No independent validation or official STAC execution.',
        ],
    }
    dump(output / 'run.json', record)
    print(
        json.dumps(
            {'record': str(output / 'run.json'), 'run_id': record['run_id'], 'metrics': metrics},
            indent=2,
        )
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
