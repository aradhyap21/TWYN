"""Log the energy and CO2e of one run of the test suite, for the Sustainability Log.

    pip install -e ".[dev,carbon]"
    python -m tests.trials.carbon --out ../../docs/evidence/carbon.csv

CodeCarbon adds one line per run. Without access to the processor's energy counters it estimates
from the processor's rated power; the ``tracking_mode`` and ``cpu_model`` columns say what it used.
Works offline, with India's average grid intensity.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from codecarbon import OfflineEmissionsTracker


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--out", required=True)
    out = Path(p.parse_args().out).resolve()
    tracker = OfflineEmissionsTracker(
        country_iso_code="IND",
        project_name="twyn-backend-tests",
        output_dir=str(out.parent),
        output_file=out.name,
        log_level="error",
    )
    tracker.start()
    try:
        code = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:warnings"]
        ).returncode
    finally:
        kg = tracker.stop()
    e = tracker.final_emissions_data
    print(f"{e.duration:.0f} s, {e.energy_consumed:.6f} kWh, {kg * 1000:.3f} g CO2e")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
