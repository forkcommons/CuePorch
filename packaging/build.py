"""Build a native CuePorch layout on the target OS, then wrap it in an OS installer."""

import argparse
import hashlib
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from package_receipt import build_inputs, sha256, source_identity, write_json, write_package_receipt
from linux_encoder import stage_linux_encoder
from release_identity import ROOT
from windows_signing import windows_signature

DIST = ROOT / "dist"
WINDOWS = sys.platform == "win32"
MAC = sys.platform == "darwin"
APP = DIST / "layout"
LAYOUT_RECEIPT = DIST / "layout-receipt.json"
GUIDES = ("LICENSE", "NOTICES.md", "README.md", "USER-MANUAL.md", "OPERATIONS.md")


def copy_companion_files(destination):
    for name in GUIDES:
        shutil.copy2(ROOT / name, destination / name)
    # Include only committed partner files. Local authoring credentials, test
    # captures and vendor dependency trees must never enter a station installer.
    paths = subprocess.check_output(["git", "ls-files", "-z", "--", "integrations"], cwd=ROOT)
    if not paths:
        raise RuntimeError("Missing tracked CuePorch companion integrations")
    for path in paths.decode("utf8").rstrip("\0").split("\0"):
        target = destination / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / path, target)


def run(*cmd, env=None):
    subprocess.run(list(map(str, cmd)), cwd=ROOT, check=True, env=env)


def layout_hash():
    entries = [
        (path.relative_to(APP).as_posix(), ["link", os.readlink(path)] if path.is_symlink() else ["file", sha256(path)])
        for path in sorted(APP.rglob("*"))
        if path.is_symlink() or path.is_file()
    ]
    return hashlib.sha256(json.dumps(entries).encode("utf8")).hexdigest()


def build():
    import imageio_ffmpeg

    LAYOUT_RECEIPT.unlink(missing_ok=True)
    source = source_identity(ROOT)
    npm = "npm.cmd" if WINDOWS else "npm"
    run(npm, "--prefix", ROOT / "ui", "ci", "--ignore-scripts", "--no-audit")
    run(npm, "--prefix", ROOT / "ui", "run", "build")
    run(
        "cargo",
        "build",
        "--locked",
        "--release",
        "--manifest-path",
        ROOT / "native/Cargo.toml",
    )
    scratch = ROOT / "build/media-tools"
    scratch.mkdir(parents=True, exist_ok=True)
    if not WINDOWS and not MAC:
        machine = platform.machine().lower()
        if machine not in ("x86_64", "amd64"):
            raise RuntimeError(f"Unsupported Linux architecture for bundled FFmpeg: {machine}")
        stage_linux_encoder(scratch)
    else:
        shutil.copy2(
            imageio_ffmpeg.get_ffmpeg_exe(),
            scratch / ("ffmpeg.exe" if WINDOWS else "ffmpeg"),
        )
    run(
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name",
        "cueporch-service",
        "--distpath",
        ROOT / "build/frozen",
        "--workpath",
        ROOT / "build/freezer",
        "--specpath",
        ROOT / "build",
        "--copy-metadata",
        "http-ece",
        "--copy-metadata",
        "py-vapid",
        "--collect-all",
        "tzdata",
        "--collect-all",
        "pypdfium2_raw",
        "--collect-data",
        "onelogin.saml2",
        "--copy-metadata",
        "pypdfium2",
        "--copy-metadata",
        "Pillow",
        "--add-data",
        str(ROOT / "deploy/compose.yml") + ":deploy",
        "--add-data",
        str(ROOT / "templates") + ":templates",
        "--add-data",
        str(ROOT / "static") + ":static",
        "--add-data",
        str(ROOT / "docs/assets/fonts") + ":static/fonts",
        "--add-data",
        str(ROOT / "live_caption_worker.py") + ":.",
        "--add-binary",
        str(scratch / ("ffmpeg.exe" if WINDOWS else "ffmpeg")) + ":media-tools",
        ROOT / "desktop_service.py",
    )
    if APP.exists():
        if APP.resolve() != ROOT / "dist" / "layout":
            raise RuntimeError("Refusing to replace a native layout outside the build directory")
        shutil.rmtree(APP)
    APP.mkdir(parents=True)
    shutil.copytree(
        ROOT / "build/frozen/cueporch-service",
        APP / "service",
        symlinks=True,
    )
    shutil.copy2(
        ROOT / "native/target/release" / ("cueporch.exe" if WINDOWS else "cueporch"),
        APP / ("CuePorch.exe" if WINDOWS else "CuePorch"),
    )
    copy_companion_files(APP)
    if not WINDOWS and not MAC:
        shutil.copy2(scratch / "FFMPEG-LICENSE.txt", APP / "FFMPEG-LICENSE.txt")
    if source != source_identity(ROOT):
        raise RuntimeError("Source identity changed during the native build. Rebuild the layout.")
    write_json(LAYOUT_RECEIPT, {**source, **build_inputs(ROOT), "layout_sha256": layout_hash()})


def windows_package(version, signing_script, iscc_options, staging):
    iscc = (
        os.environ.get("ISCC")
        or shutil.which("iscc")
        or str(Path(os.environ["LOCALAPPDATA"]) / "Programs/Inno Setup 6/ISCC.exe")
    )
    iss = ROOT / "packaging/windows.iss"
    artifact = staging / f"CuePorch-{version}-Windows-x64-Setup.exe"
    version_arg = f"/DCuePorchVersion={version}"
    if not signing_script:
        run(iscc, *iscc_options, version_arg, f"/O{staging}", iss)
        return artifact, {"mode": "development"}

    state = ROOT / "build/windows-signing"
    state.mkdir(parents=True, exist_ok=True)
    layout = staging / "layout"
    receipts_dir = staging / "receipts"
    receipts_dir.mkdir()
    shutil.copytree(APP, layout)
    env = {
        **os.environ,
        "CUEPORCH_SIGNING_SCRIPT": str(signing_script),
        "CUEPORCH_SIGNING_VERSION": version,
        "CUEPORCH_SIGNING_STATE": str(state),
        "CUEPORCH_SIGNING_RECEIPTS": str(receipts_dir),
    }
    signer = ROOT / "packaging/windows_signing.py"
    run(
        iscc, version_arg, f"/DCuePorchLayout={layout}", "/DSigned",
        f"/O{staging}", f"/Sowner=$q{sys.executable}$q $q{signer}$q $f", iss, env=env,
    )
    for executable in (artifact, layout / "CuePorch.exe", layout / "service/cueporch-service.exe"):
        windows_signature(executable)
        if not (receipts_dir / f"{sha256(executable)}.json").is_file():
            raise RuntimeError(f"Missing Azure signing receipt for {executable.name}")
    receipts = [json.loads(path.read_text(encoding="utf8")) for path in sorted(receipts_dir.glob("*.json"))]
    if not any(receipt["file"].startswith("uninst") for receipt in receipts):
        raise RuntimeError("Missing Azure signing receipt for the Inno uninstaller")
    return artifact, {"mode": "azure", "executables": receipts}


def package_staged(version, signing_script, iscc_options, staging):
    signatures = None
    if WINDOWS:
        return windows_package(version, signing_script, iscc_options, staging)
    elif MAC:
        root = staging / "macroot"
        contents = root / "Applications/CuePorch.app/Contents"
        resources = contents / "Resources"
        shutil.copytree(
            APP / "service", resources / "service", dirs_exist_ok=True, symlinks=True
        )
        shutil.copytree(APP / "integrations", resources / "integrations", dirs_exist_ok=True)
        for name in GUIDES:
            shutil.copy2(APP / name, resources / name)
        binaries = contents / "MacOS"
        binaries.mkdir(parents=True, exist_ok=True)
        shutil.copy2(APP / "CuePorch", binaries / "CuePorch")
        (binaries / "service").symlink_to(
            "../Resources/service", target_is_directory=True
        )
        with (contents / "Info.plist").open("wb") as f:
            plistlib.dump(
                dict(
                    CFBundleExecutable="CuePorch",
                    CFBundleIdentifier="org.forkcommons.cueporch",
                    CFBundleName="CuePorch",
                    CFBundlePackageType="APPL",
                    CFBundleVersion=version,
                    CFBundleShortVersionString=version,
                ),
                f,
            )
        run("codesign", "--force", "--sign", "-", contents.parent)
        run("codesign", "--verify", "--strict", contents.parent)
        artifact = staging / f"CuePorch-{version}-macOS-{platform.machine()}.pkg"
        run(
            "pkgbuild",
            "--root",
            root,
            "--install-location",
            "/",
            "--identifier",
            "org.forkcommons.cueporch",
            "--version",
            version,
            artifact,
        )
    else:
        root = staging / "debroot"
        shutil.copytree(APP, root / "opt/cueporch", dirs_exist_ok=True, symlinks=True)
        (root / "DEBIAN").mkdir(exist_ok=True)
        arch = subprocess.check_output(
            ["dpkg", "--print-architecture"], text=True
        ).strip()
        (root / "DEBIAN/control").write_text(
            f"Package: cueporch\nVersion: {version}\nArchitecture: {arch}\nMaintainer: ForkCommons\nDescription: Station and exhibition video publishing\n"
        )
        entries = root / "usr/share/applications"
        entries.mkdir(parents=True, exist_ok=True)
        (entries / "cueporch.desktop").write_text(
            "[Desktop Entry]\nType=Application\nName=CuePorch\nExec=/opt/cueporch/CuePorch\nCategories=AudioVideo;\nTerminal=false\n"
        )
        artifact = staging / f"cueporch_{version}_{arch}.deb"
        run(
            "dpkg-deb",
            "--root-owner-group",
            "--build",
            root,
            artifact,
        )
    return artifact, signatures


def package(signing_script, iscc_options):
    if not LAYOUT_RECEIPT.is_file():
        raise RuntimeError("Missing native layout receipt. Run packaging/build.py build first.")
    inputs = json.loads(LAYOUT_RECEIPT.read_text(encoding="utf8"))
    source = source_identity(ROOT)
    if any(inputs[key] != value for key, value in source.items()) or inputs["layout_sha256"] != layout_hash():
        raise RuntimeError("Source identity or layout changed since the native build. Rebuild the layout.")
    if signing_script and (source["source_dirty"] or not signing_script.is_file()):
        raise RuntimeError("Windows release signing requires a clean source tree and the Azure sign.py helper.")
    with tempfile.TemporaryDirectory(dir=DIST) as directory:
        artifact, signatures = package_staged(source["version"], signing_script, iscc_options, Path(directory))
        if source != source_identity(ROOT):
            raise RuntimeError("Source identity changed during packaging. Rebuild the layout.")
        (DIST / "package-receipt.json").unlink(missing_ok=True)
        artifact = artifact.replace(DIST / artifact.name)
        write_package_receipt(DIST, inputs, artifact, signatures)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build", help="Build the native application layout.")
    package_args = commands.add_parser("package", help="Package the built layout and record its receipt.")
    package_args.add_argument("--signing-script", type=Path, help="Path to the Windows Azure sign.py helper.")
    args, iscc_options = parser.parse_known_args()
    if args.command == "build":
        if iscc_options:
            parser.error("The build command does not take additional options.")
        build()
    else:
        if args.signing_script and not WINDOWS:
            parser.error("--signing-script requires Windows.")
        if iscc_options and (not WINDOWS or args.signing_script):
            parser.error("Additional Inno Setup options are only supported for Windows development packages.")
        package(args.signing_script.resolve() if args.signing_script else None, iscc_options)
