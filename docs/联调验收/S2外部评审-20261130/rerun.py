"""Run the external S2 probes with virtual Go files and isolated test storage."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    source = Path(sys.argv[1]).resolve()
    package = sys.argv[2]
    probe = Path(__file__).resolve().parent / sys.argv[3]
    virtual_path = source / package / ("external_s2_review_" + probe.name.removesuffix(".txt"))
    with tempfile.TemporaryDirectory() as temp:
        overlay = Path(temp) / "overlay.json"
        overlay.write_text(json.dumps({"Replace": {str(virtual_path): str(probe)}}), encoding="utf-8")
        result = subprocess.run(["go", "test", "-count=1", "-v", "-overlay", str(overlay),
                                 "./" + package, "-run", sys.argv[4]], cwd=source,
                                env={**os.environ, "GOPROXY": "off"})
        return result.returncode


if __name__ == "__main__":
    sys.exit(main())
