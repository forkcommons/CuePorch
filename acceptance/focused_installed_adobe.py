"""Run the original Express round trip on the existing installed package."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from focused_installed_drive import digest, installed_workspace
from test_adobe_express import check_adobe_express


def main(launcher, package, report):
    evidence = {}
    with TemporaryDirectory(prefix="cueporch-adobe-") as scratch:
        root = Path(scratch)

        @contextmanager
        def workspace(panel_origin):
            with installed_workspace(root, launcher, {
                "CUEPORCH_ADOBE_EXPRESS_ADDON_ORIGINS": panel_origin, "CUEPORCH_PUBLIC_URL": "",
            }) as (base, operator, home):
                yield base, operator, home / "institution.sqlite", home / "collection"

        check_adobe_express(root, launcher.parent / "integrations" / "adobe-express", workspace,
                            lambda key, value: evidence.update({key: value}))
    report.write_text(json.dumps(dict(evidence,
        execution=os.getenv("CUEPORCH_FOCUSED_EXECUTION", "signed-build-layout"),
        candidate="76dd1576ccb2a4eb427b766720e5c6d120c7ef13",
        installer_sha256=digest(package), launcher_sha256=digest(launcher)), indent=2) + "\n")


if __name__ == "__main__":
    main(*(Path(arg).resolve() for arg in sys.argv[1:]))
