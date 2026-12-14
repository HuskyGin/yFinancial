"""Prepare and apply the Actions artifact without copying unlisted paths."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from datetime import date
from hashlib import sha256
from pathlib import Path
from typing import Any

HISTORY_PATH = Path("state/tw_chips_history.json")
HISTORY_MAX_DAYS = 20


def _read_objects(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _report_from_bundle(bundle: Path) -> tuple[Path, str]:
    metadata = _read_objects(bundle / "notification.json")
    mode = metadata["run_meta"]["mode"]
    day = date.fromisoformat(metadata["run_meta"]["trade_date_tst"]).isoformat()
    if mode not in {"premarket", "postmarket"}:
        raise ValueError("Invalid report mode")
    path = Path("reports") / day[:4] / day[5:7] / f"{day}-{mode}.md"
    if path.as_posix() != metadata["relative_report_path"]:
        raise ValueError("Invalid report path in artifact")
    return path, metadata["report_sha256"]


def _copy_report(source: Path, destination: Path, checksum: str) -> None:
    if sha256(source.read_text(encoding="utf-8").encode("utf-8")).hexdigest() != checksum:
        raise ValueError("Report checksum does not match notification metadata")
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def prepare_bundle(bundle: Path) -> Path:
    path, checksum = _report_from_bundle(bundle)
    _copy_report(path, bundle / path, checksum)
    current = _read_objects(HISTORY_PATH)
    if current:
        baseline = json.loads(subprocess.check_output(
            ["git", "show", f"HEAD:{HISTORY_PATH.as_posix()}"], encoding="utf-8",
        ))
        delta = {
            day: {key: value for key, value in fields.items() if value != baseline.get(day, {}).get(key)}
            for day, fields in current.items()
        }
        delta = {day: fields for day, fields in delta.items() if fields}
        if delta:
            target = bundle / HISTORY_PATH
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(delta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def apply_bundle(bundle: Path) -> Path:
    path, checksum = _report_from_bundle(bundle)
    _copy_report(bundle / path, path, checksum)
    delta = _read_objects(bundle / HISTORY_PATH)
    if delta:
        history = _read_objects(HISTORY_PATH)
        for day, fields in delta.items():
            history.setdefault(day, {}).update(fields)
        history = {day: history[day] for day in sorted(history)[-HISTORY_MAX_DAYS:]}
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        HISTORY_PATH.write_text(json.dumps(history, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "apply"))
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    path = prepare_bundle(args.bundle) if args.phase == "prepare" else apply_bundle(args.bundle)
    print(path.as_posix())


if __name__ == "__main__":
    main()
