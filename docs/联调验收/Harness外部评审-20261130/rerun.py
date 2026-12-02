"""Run external review tests against a CardColony source tree without editing it."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    repo = Path(sys.argv[1]).resolve()
    evidence = Path(__file__).resolve().parent
    package = repo / "components" / "harness"
    additions = {
        str(package / ("external_review_" + filename.removesuffix(".txt"))): str(evidence / filename)
        for filename in ("source_test.go.txt", "route_test.go.txt",
                         "closure_test.go.txt", "engine_test.go.txt", "restart_test.go.txt")
    }
    with tempfile.TemporaryDirectory() as temp:
        overlay = Path(temp) / "overlay.json"
        overlay.write_text(json.dumps({"Replace": additions}), encoding="utf-8")
        test_pattern = sys.argv[2] if len(sys.argv) > 2 else "^TestExternalReview"
        command = ["go", "test", "-count=1", "-v", "-overlay", str(overlay),
                   "./components/harness", "-run", test_pattern]
        return subprocess.run(command, cwd=repo,
                              env={**os.environ, "GOPROXY": "off"}).returncode


if __name__ == "__main__":
    sys.exit(main())
