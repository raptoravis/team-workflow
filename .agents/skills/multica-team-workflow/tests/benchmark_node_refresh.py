"""Offline comparison of the admin-node portions of preview + apply, including read-back."""
import argparse
from copy import deepcopy
from pathlib import Path
from statistics import median
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import test_node_refresh
import native


def trial(delay):
    case = test_node_refresh.NodeRefresh()
    try:
        case.setUp()
        service = case.install
        case.delay = lambda: time.sleep(delay)
        results = {}
        expected = None
        for mode in ("full", "refresh"):
            case.stage_old()
            case.stage_old("Scanbot")
            service.calls.clear()
            rules = deepcopy(service.autos)
            # Bellmatrix already has a catalog. Do not charge the full path for a first scan.
            with patch.object(native, "cli", case.remote), patch.object(
                    native, "catalog_needs_bootstrap", return_value=(False, {"status": "valid"})):
                start = time.perf_counter()
                if mode == "full":
                    # The full wizard previews, rechecks on apply, pauses rules, then provisions.
                    # Omit its worker installation and team setup to avoid overstating savings.
                    service.install(False)
                    service.install(False)
                    native.pause_native(case.home, native.native_state(case.home))
                    service.install()
                else:
                    case.refresh("dispatch,scan", apply=False)
                    case.refresh("dispatch,scan")
                elapsed = time.perf_counter() - start
            case.assertEqual(service.autos, rules)
            case.assertEqual(sum(c[:2] == ("agent", "update") for c in service.calls), 2)
            if expected is not None:
                case.assertEqual(service.agents, expected)
            expected = deepcopy(service.agents)
            results[mode] = (elapsed, len(service.calls), len(case.writes()))
        return results
    finally:
        case.doCleanups()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--latency-ms", type=int, default=100)
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    if args.latency_ms < 0 or args.repeat < 1:
        parser.error("Expected non-negative latency and a positive repeat count")
    samples = [trial(args.latency_ms / 1000) for _ in range(args.repeat)]
    times = {}
    for mode in ("full", "refresh"):
        seconds, reads_and_writes, writes = zip(*(sample[mode] for sample in samples))
        times[mode] = median(seconds)
        print(f"{mode}: median={times[mode]:.3f}s calls={median(reads_and_writes)} writes={median(writes)}")
    print(f"Offline reduction: {1 - times['refresh'] / times['full']:.1%} at {args.latency_ms}ms per call")
