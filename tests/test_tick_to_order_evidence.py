"""The tick-to-order evidence record must re-derive from its own samples.

The committed files under ``evidence/tick-to-order/<date>/`` are the citation for the
software-path claim: quantiles are nearest-rank over the chronological samples, the
traffic accounting closes, and the committed run meets the targets recorded in its
``config.json`` (p50 <= 2,000 ns, p99.9 <= 20,000 ns).
"""
import json
import math
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence" / "tick-to-order"


def _run_dir():
    dirs = sorted(path.parent for path in EVIDENCE.glob("*/run.json"))
    assert dirs, "no tick-to-order evidence committed"
    return dirs[-1]


def _load():
    directory = _run_dir()
    record = json.loads((directory / "run.json").read_text(encoding="utf-8"))
    samples = json.loads((directory / "samples.json").read_text(encoding="utf-8"))
    config = json.loads((directory / "config.json").read_text(encoding="utf-8"))
    throughput = json.loads((directory / "throughput.json").read_text(encoding="utf-8"))
    return directory, record, samples, config, throughput


def test_record_is_a_measured_software_path_with_its_limitations_stated():
    _, record, _, _, _ = _load()
    assert record["claim_kind"] == "measured"
    assert record["status"] == "valid"
    assert record["workload"]["id"] == "apex.ull.tick_to_order.software_path"
    assert record["platform"]["transport_backend"] == "in_memory"
    assert record["platform"]["backend_status"] == "simulated"
    assert record["evidence"]["validation"] == "none"
    assert any("no NIC" in line for line in record["limitations"])


def test_sample_count_and_traffic_accounting_close():
    _, record, samples, _, throughput = _load()
    assert len(samples) == record["measurement"]["sample_count"]
    traffic = record["traffic"]
    assert traffic["offered_count"] == len(samples) == traffic["completed_count"]
    assert traffic["orders_accepted"] + traffic["orders_rejected"] == len(samples)
    assert throughput["completed_count"] == len(samples)


def test_quantiles_re_derive_from_the_samples():
    _, record, samples, _, throughput = _load()
    ordered = sorted(samples)
    metrics = {metric["id"]: metric["value"] for metric in record["metrics"]}
    for statistic, probability in (
        ("p50", 0.5),
        ("p99", 0.99),
        ("p99.9", 0.999),
        ("p99.99", 0.9999),
    ):
        expected = ordered[max(0, math.ceil(probability * len(ordered)) - 1)]
        assert metrics["tick_to_order." + statistic] == expected
    elapsed = throughput["elapsed_ns"]
    assert metrics["tick_to_order.amortised_mean"] == elapsed / len(samples)
    assert metrics["tick_to_order.rate"] == len(samples) / (elapsed / 1e9)


def test_the_committed_run_meets_the_declared_targets():
    _, record, _, config, _ = _load()
    targets = config["targets_ns"]
    metrics = {metric["id"]: metric["value"] for metric in record["metrics"]}
    assert metrics["tick_to_order.p50"] <= targets["p50"]
    assert metrics["tick_to_order.p99.9"] <= targets["p99_9"]
