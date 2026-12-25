"""Compare the product detector with hand counts on real shop photos.

    python scripts/evaluate_detector.py PHOTO_FOLDER counts.csv

counts.csv has a header `file,count`, one row per photo, counted by a person.
Uses photos only; no sales data. Fine-tune the detector only if it does badly here.
"""

from __future__ import annotations

import csv
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vision import extract_vision_features  # noqa: E402


def main() -> None:
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    folder, counts_file = Path(sys.argv[1]), Path(sys.argv[2])
    ratios, errors = [], []
    with counts_file.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            true_count = int(row["count"])
            if true_count <= 0:
                continue
            found = extract_vision_features([str(folder / row["file"])])["total_product_detections"]
            ratios.append(found / true_count)
            errors.append(abs(found - true_count) / true_count)
            print(f"{row['file']:40s} hand={true_count:5d} detected={found:5d}")
    if not errors:
        raise SystemExit("No photos with a positive hand count.")
    print(
        f"\nphotos={len(errors)} median_error={statistics.median(errors):.0%} "
        f"within_25pct={sum(e <= 0.25 for e in errors) / len(errors):.0%} "
        f"median_detected_to_hand={statistics.median(ratios):.2f}"
    )


if __name__ == "__main__":
    main()
