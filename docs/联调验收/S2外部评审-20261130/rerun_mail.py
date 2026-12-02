"""Re-run the S2 delivery observations without writing to an existing work or product checkout."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


def main():
    evidence = Path(__file__).resolve().parent
    repo = Path(sys.argv[1]).resolve()
    fixture = repo / "cmd/cardcolony/rundrive_journal_test.go"
    with tempfile.TemporaryDirectory(prefix="s2mail-") as scratch:
        temp = Path(scratch)
        source = fixture.read_text(encoding="utf-8")
        # The stock ACC fixture writes to a fixed directory under work_073.
        # Override only its scratch destination in a build overlay. Refuse
        # to run if the declaration changed or contains ambiguous matches.
        prefix = "const rundriveScratchRoot = "
        declarations = [line for line in source.splitlines() if line.startswith(prefix)]
        if len(declarations) != 1:
            raise SystemExit("cannot safely redirect the ACC test fixture scratch directory")
        destination = temp / "scratch"
        virtual_fixture = temp / fixture.name
        virtual_fixture.write_text(
            source.replace(declarations[0], prefix + json.dumps(str(destination))),
            encoding="utf-8",
        )
        additions = {
            repo / "cmd/cardcolony/external_mail_test.go": evidence / "mail_test.go.txt",
            repo / "components/s2port/external_mail_test.go": evidence / "mail_port_test.go.txt",
            fixture: virtual_fixture,
        }
        overlay = temp / "overlay.json"
        overlay.write_text(json.dumps({"Replace": {str(k): str(v) for k, v in additions.items()}}),
                           encoding="utf-8")
        command = [
            "go", "test", "-count=1", "-v", "-overlay", str(overlay),
            "-run", "^TestAudit(AcceptedIsNotTaken|ContinuePersistsPayload|MessageCanEnterRunPath)$",
            "./components/s2port", "./cmd/cardcolony",
        ]
        return subprocess.run(command, cwd=repo, env={**os.environ, "GOPROXY": "off"}).returncode


if __name__ == "__main__":
    sys.exit(main())
