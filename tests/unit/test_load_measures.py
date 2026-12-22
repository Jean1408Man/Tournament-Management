"""Medidas de la Fase 3 en load.py: p99, recursos por proceso y tiempo de recuperación."""

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("load_tool", ROOT / "experiments/tools/load.py")
load = importlib.util.module_from_spec(spec)
spec.loader.exec_module(load)


def test_summary_includes_p99():
    values = [float(n) for n in range(1, 101)]
    result = load.summary(values)
    assert (result["n"], result["p50"], result["p95"], result["p99"]) == (100, 51, 95, 99)


def test_resources_reads_docker_and_local_samples(tmp_path):
    (tmp_path / "docker_stats.log").write_text(
        "1793496585\n"
        "tm-coordinator-1 68MiB / 1GiB 80.5%\n"
        "tm-coordinator-1 1GiB / 2GiB 20.5%\n"
        "1793496590\n", encoding="utf-8")
    (tmp_path / "local_stats.log").write_text(
        "1793589535\ncoordinator cpu=16.0% rss_kib=102400\n", encoding="utf-8")
    result = load.resources(tmp_path)
    assert result["tm-coordinator-1"] == {
        "samples": 2, "cpu_pct_mean": 50.5, "cpu_pct_max": 80.5,
        "memory_mib_mean": 546.0, "memory_mib_max": 1024.0,
    }
    assert result["coordinator"]["memory_mib_max"] == 100.0


def test_recovery_measures_from_the_fault_to_what_the_client_receives(tmp_path):
    lines = [
        {"at": 99.0, "kind": "event", "event": {"event_type": "result.accepted"}},
        {"at": 104.0, "kind": "event", "event": {"event_type": "attempt.issued"}},
        {"at": 112.5, "kind": "event", "event": {"event_type": "result.accepted"}},
    ]
    (tmp_path / "client.jsonl").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    (tmp_path / "faults.txt").write_text("100.0 worker-kill tm-worker-1\n", encoding="utf-8")
    assert load.recovery(tmp_path) == [{
        "fault": "worker-kill tm-worker-1", "at": 100.0, "next_event_s": 4.0,
        "next_accepted_s": 12.5, "next_created_s": None,
    }]


def test_no_faults_means_no_recovery(tmp_path):
    assert load.recovery(tmp_path) == []


def test_storm_compares_the_fault_window_with_before():
    spec = importlib.util.spec_from_file_location("storm", ROOT / "experiments/tools/storm.py")
    storm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(storm)
    records = [{"start": float(t), "end": t + 0.1, "status": 200, "tries": 0} for t in range(10)]
    records += [{"start": 10.0, "end": 14.0, "status": 200, "tries": 6},
                {"start": 11.0, "end": 14.0, "status": 200, "tries": 3}]
    result = storm.summarize(records, fault=10.0, window=5)
    assert result["before_fault"]["amplification"] == 1.0
    assert result["fault_window"]["operations"] == 2
    assert result["fault_window"]["amplification"] == 5.5
    assert (result["max_tries"], result["slowest_s"], result["all"]["failed"]) == (6, 4.0, 0)
