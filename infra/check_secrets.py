import json
import subprocess  # nosec B404
import sys
from pathlib import Path


def main(paths: list[str]) -> int:
    if not paths:
        return 0
    scanner = Path(sys.executable).with_name("detect-secrets-hook")
    scan = subprocess.run(  # noqa: S603  # nosec B603
        [scanner, "--no-verify", "--json", "--", *paths],
        capture_output=True,
        check=False,
    )
    if scan.returncode == 0:
        return 0
    if scan.returncode != 1 or not scan.stdout:
        sys.exit("Не удалось проверить файлы на наличие секретов")
    allowed = json.loads(Path(".secrets.baseline").read_text(encoding="utf-8"))
    findings = json.loads(scan.stdout)["results"]
    failed = False
    for path, entries in findings.items():
        for entry in entries:
            detector = entry["type"]
            if entry["hashed_secret"] not in allowed.get(path, {}).get(detector, []):
                sys.stderr.write(f"{path}:{entry['line_number']}: {detector}\n")
                failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
