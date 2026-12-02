"""Adapt the established Azure sign-only helper to Inno Setup's SignTool."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from package_receipt import sha256, write_json


def windows_signature(executable):
    env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    env["CUEPORCH_SIGNATURE_FILE"] = str(executable)
    output = subprocess.check_output(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
         "$ErrorActionPreference='Stop';"
         "[Console]::OutputEncoding=[System.Text.UTF8Encoding]::new($false);"
         "$s=Get-AuthenticodeSignature -LiteralPath $env:CUEPORCH_SIGNATURE_FILE;"
         "@{status=[string]$s.Status; signer=[string]$s.SignerCertificate.Subject;"
         "timestamp=[string]$s.TimeStamperCertificate.Subject}|ConvertTo-Json -Compress"],
        env=env, text=True, encoding="utf8",
    )
    signature = json.loads(output)
    if (
        signature["status"] != "Valid"
        or signature["signer"].split(",", 1)[0] != "CN=Scott Converse"
        or not signature["timestamp"]
    ):
        raise ValueError(f"Invalid CuePorch Authenticode signature on {executable.name}: {signature}")
    return signature


def sign(executable, signer, version, state, receipts):
    unsigned_hash = sha256(executable)
    output = state / unsigned_hash
    intake = executable
    if executable.suffix.lower() == ".tmp":
        # Inno names its temporary uninstaller uninst.e32.tmp.
        intake = output / "intake" / executable.with_suffix(".exe").name
        intake.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(executable, intake)
    command = [sys.executable, str(signer), str(intake), "--project", "CuePorch",
               "--version", version, "--out", str(output)]
    while (result := subprocess.run(command)).returncode == 2:
        pass  # The signing helper resumes its recorded run for the same hash.
    result.check_returncode()
    signed = output / intake.name
    receipt = json.loads(signed.with_suffix(".exe.signing-receipt.json").read_text(encoding="utf-8-sig"))
    signed_hash = sha256(signed)
    if (receipt["unsigned_sha256"], receipt["signed_sha256"]) != (unsigned_hash, signed_hash):
        raise ValueError(f"Azure signing receipt hashes do not match {executable.name}")
    signature = windows_signature(signed)
    replacement = executable.with_suffix(".signed.tmp")
    shutil.copyfile(signed, replacement)
    replacement.replace(executable)
    write_json(receipts / f"{signed_hash}.json", {
        "file": executable.name, "azure": receipt, "authenticode": signature,
    })


if __name__ == "__main__":
    sign(
        Path(sys.argv[1]).resolve(),
        Path(os.environ["CUEPORCH_SIGNING_SCRIPT"]),
        os.environ["CUEPORCH_SIGNING_VERSION"],
        Path(os.environ["CUEPORCH_SIGNING_STATE"]),
        Path(os.environ["CUEPORCH_SIGNING_RECEIPTS"]),
    )
