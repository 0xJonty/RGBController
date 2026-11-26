"""build.py pin checks: parsing, mismatch detection, interpreter gate (runs on Linux)."""

import hashlib
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def build():
    # Load by path: a PyInstaller `build/` work dir or the PyPA `build` package must
    # not shadow the repo's build.py.
    spec = importlib.util.spec_from_file_location("rgbctl_build_script", ROOT / "build.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations via sys.modules
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(spec.name, None)


def _write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def test_parse_follows_includes_and_strips_comments_extras_markers(build, tmp_path):
    (tmp_path / "sub").mkdir()
    _write(tmp_path / "sub" / "runtime.txt", "# runtime\nnumpy==2.5.5  # wheel\n")
    reqs = build.parse_requirements(_write(tmp_path / "build.txt", "\n".join([
        "# header comment",
        "",
        "-r sub/runtime.txt",
        "--index-url https://example.invalid/simple",
        "PyInstaller == 6.13.0",
        "Pywin32_Ctypes==0.2.3 ; sys_platform == 'win32'",
        "uvicorn[standard]==0.30.0",
        "loose>=1.0",
        "wild==1.*",
        "joined==\\",
        "    2.0",
    ])))
    got = [(r.name, r.version, r.marker) for r in reqs]
    assert got == [
        ("numpy", "2.5.5", None),
        ("pyinstaller", "6.13.0", None),
        ("pywin32-ctypes", "0.2.3", "sys_platform == 'win32'"),
        ("uvicorn", "0.30.0", None),
        ("loose", None, None),
        ("wild", None, None),
        ("joined", "2.0", None),
    ]
    assert reqs[0].origin == "runtime.txt:2"


@pytest.mark.parametrize("include", ["-r a.txt", "-ra.txt", "--requirement a.txt",
                                     "--requirement=a.txt"])
def test_include_spellings(build, tmp_path, include):
    _write(tmp_path / "a.txt", "altgraph==0.17.5\n")
    reqs = build.parse_requirements(_write(tmp_path / "b.txt", include + "\n"))
    assert [(r.name, r.version) for r in reqs] == [("altgraph", "0.17.5")]


def test_recursive_include_is_rejected(build, tmp_path):
    _write(tmp_path / "a.txt", "-r b.txt\n")
    _write(tmp_path / "b.txt", "-r a.txt\n")
    with pytest.raises(ValueError, match="recursive"):
        build.parse_requirements(tmp_path / "a.txt")


def test_mismatch_missing_and_unpinned_are_all_reported(build, tmp_path):
    reqs = build.parse_requirements(_write(tmp_path / "r.txt", "\n".join([
        "numpy==2.5.5",
        "pyinstaller==6.13.0",
        "pefile==2023.2.7",
        "Pillow>=10",
        "pywin32-ctypes==0.2.3; sys_platform == 'win32'",
    ])))
    installed = {"numpy": "2.2.5", "pyinstaller": "6.13.0", "pillow": "10.4.0"}
    problems = build.find_mismatches(reqs, installed.get, marker_applies=lambda m: False)
    assert problems == [
        "numpy: pinned 2.5.5, installed 2.2.5 (r.txt:1)",
        "pefile: pinned 2023.2.7, not installed (r.txt:3)",
        "pillow: not pinned with == (r.txt:4)",
    ]
    # When the marker applies, the missing package is reported too.
    problems = build.find_mismatches(reqs, installed.get, marker_applies=lambda m: True)
    assert "pywin32-ctypes: pinned 0.2.3, not installed (r.txt:5)" in problems


def test_matching_environment_passes(build, tmp_path):
    reqs = build.parse_requirements(_write(tmp_path / "r.txt", "numpy==2.5.5\nhidapi==0.14.0.post4\n"))
    installed = {"numpy": "2.5.5", "hidapi": "0.14.0.post4"}
    assert build.find_mismatches(reqs, installed.get) == []


@pytest.mark.parametrize(("impl", "version", "plat", "bad"), [
    ("cpython", (3, 12, 7), "win-amd64", []),
    ("cpython", (3, 13, 0), "win-amd64", ["python"]),
    ("cpython", (3, 12, 7), "win32", ["platform"]),
    ("cpython", (3, 12, 7), "win-arm64", ["platform"]),
    ("pypy", (3, 12, 0), "win-amd64", ["interpreter"]),
])
def test_interpreter_gate(build, impl, version, plat, bad):
    problems = build.check_interpreter(impl, version, plat)
    assert [p.split(":")[0] for p in problems] == bad


def test_repo_build_requirements_are_exact_and_match_the_working_bundle(build):
    reqs = build.parse_requirements(ROOT / "requirements-build.txt")
    pins = {r.name: r.version for r in reqs}
    assert all(r.version for r in reqs), "every build requirement must be pinned with =="
    assert pins["numpy"] == "2.5.5"          # numpy-2.5.5.dist-info in the bundle
    assert pins["customtkinter"] == "5.2.2"  # customtkinter-5.2.2.dist-info
    assert pins["pyinstaller"] == "6.13.0"
    assert pins["pyinstaller-hooks-contrib"] == "2026.4"
    assert {"hidapi", "pystray", "pillow", "altgraph", "pefile", "pywin32-ctypes"} <= pins.keys()
    assert "pytest" not in pins  # dev-only, not needed to build


def test_transitive_bundle_and_toolchain_dependencies_are_pinned(build):
    # Shipped in the bundle (customtkinter -> darkdetect, packaging; pystray -> six) or
    # used by the PyInstaller toolchain (setuptools); unpinned they passed as verified.
    pins = {r.name: r.version for r in build.parse_requirements(ROOT / "requirements-build.txt")}
    assert pins["darkdetect"] == "0.8.0"
    assert pins["six"] == "1.17.0"
    assert pins["packaging"] == "26.1"
    assert pins["setuptools"] == "82.0.1"
    runtime = {r.name for r in build.parse_requirements(ROOT / "requirements.txt")}
    assert runtime == {"customtkinter", "numpy", "hidapi", "pystray", "pillow"}


def test_manifest_records_interpreter_and_distributions(build):
    text = build.manifest_text(pins_verified=False, module_status=build.MODULE_NOT_BUNDLED)
    assert "python: " in text and "pins-verified: NO (--allow-unpinned)" in text
    assert "SmbusPIIX4.bin: not bundled" in text
    dists = text.split("# installed distributions\n", 1)[1].splitlines()
    assert dists and all("==" in line for line in dists)
    assert any(line.lower().startswith("pytest==") for line in dists)


@pytest.mark.parametrize(("verified", "unpinned", "status"), [
    (True, [], "yes"),
    (True, ["six==1.17.0"], "partial"),
    (False, [], "NO (--allow-unpinned)"),
    (False, ["six==1.17.0"], "NO (--allow-unpinned)"),
])
def test_pins_verified_is_yes_only_when_nothing_is_unpinned(build, verified, unpinned, status):
    assert build.pins_status(verified, unpinned).startswith(status)
    text = build.manifest_text(verified, "verified sha256 " + "ab" * 32, unpinned)
    line = next(line for line in text.splitlines() if line.startswith("pins-verified: "))
    assert line.startswith(f"pins-verified: {status}")


def test_manifest_lists_installed_but_unpinned_distributions(build):
    text = build.manifest_text(True, build.MODULE_NOT_BUNDLED,
                               ["darkdetect==0.8.0", "six==1.17.0"])
    section = text.split("# installed but not pinned in requirements-build.txt\n", 1)[1]
    assert section.split("\n\n", 1)[0].splitlines() == ["darkdetect==0.8.0", "six==1.17.0"]
    assert "# installed but not pinned" not in build.manifest_text(
        True, build.MODULE_NOT_BUNDLED, [])


def test_find_unpinned_lists_installed_distributions_no_file_names(build, tmp_path):
    reqs = build.parse_requirements(_write(tmp_path / "r.txt", "\n".join([
        "customtkinter==5.2.2",
        "Pillow>=10",                                       # named, reported elsewhere
        "pywin32-ctypes==0.2.3; sys_platform == 'win32'",
    ])))
    installed = {
        "customtkinter": "customtkinter==5.2.2",
        "pillow": "Pillow==10.4.0",
        "pywin32-ctypes": "pywin32-ctypes==0.2.3",
        "darkdetect": "darkdetect==0.8.0",
        "six": "six==1.17.0",
        "pip": "pip==25.3",                                 # installer, never bundled
    }
    assert build.find_unpinned(reqs, installed) == ["darkdetect==0.8.0", "six==1.17.0"]
    assert build.find_unpinned(reqs, {"customtkinter": "customtkinter==5.2.2"}) == []


def _fake_environment(build, monkeypatch, tmp_path, installed):
    reqs = _write(tmp_path / "requirements-build.txt", "numpy==2.5.5\n")
    monkeypatch.setattr(build, "BUILD_REQUIREMENTS", reqs)
    monkeypatch.setattr(build, "check_interpreter", lambda: [])
    monkeypatch.setattr(build, "_installed_version",
                        lambda name: installed.get(name, "").partition("==")[2] or None)
    monkeypatch.setattr(build, "_distributions", lambda: dict(installed))


def test_environment_check_warns_about_unpinned_but_still_builds(build, monkeypatch,
                                                                 tmp_path, capsys):
    _fake_environment(build, monkeypatch, tmp_path,
                      {"numpy": "numpy==2.5.5", "six": "six==1.17.0", "pip": "pip==25.3"})
    # Not a dependency of numpy, so the gate must not call this environment verified...
    verified, unpinned = build._verify_environment(allow_unpinned=False)
    assert (verified, unpinned) == (True, ["six==1.17.0"])  # ...and must not abort.
    out = capsys.readouterr().out
    assert "WARNING: installed but not pinned" in out and "six==1.17.0" in out
    assert "pip==" not in out
    assert build.pins_status(verified, unpinned).startswith("partial")


def test_environment_check_clean_environment_is_verified(build, monkeypatch, tmp_path, capsys):
    _fake_environment(build, monkeypatch, tmp_path, {"numpy": "numpy==2.5.5"})
    assert build._verify_environment(allow_unpinned=False) == (True, [])
    assert "WARNING" not in capsys.readouterr().out


def test_environment_check_mismatch_aborts_unless_overridden(build, monkeypatch, tmp_path):
    _fake_environment(build, monkeypatch, tmp_path, {"numpy": "numpy==2.2.5"})
    with pytest.raises(SystemExit, match="numpy: pinned 2.5.5, installed 2.2.5"):
        build._verify_environment(allow_unpinned=False)
    assert build._verify_environment(allow_unpinned=True) == (False, [])


def test_environment_check_turns_parse_errors_into_a_clean_abort(build, monkeypatch, tmp_path):
    _fake_environment(build, monkeypatch, tmp_path, {})
    _write(build.BUILD_REQUIREMENTS, "-r requirements-build.txt\n")  # includes itself
    with pytest.raises(SystemExit, match="ABORT: .*recursive"):
        build._verify_environment(allow_unpinned=True)


# --- decoding: accept every encoding pip accepts ------------------------------------

_BODY = "# héader\nnumpy==2.5.5\r\npyinstaller==6.13.0\n"


@pytest.mark.parametrize(("encoding", "bom"), [
    ("utf-8", b""),
    ("utf-8", b"\xef\xbb\xbf"),      # Notepad / PowerShell "UTF8" output
    ("utf-16-le", b"\xff\xfe"),       # PowerShell 5 `>` redirection / Out-File default
    ("utf-16-be", b"\xfe\xff"),
    ("utf-32-le", b"\xff\xfe\x00\x00"),  # starts with the UTF-16-LE BOM
    ("utf-32-be", b"\x00\x00\xfe\xff"),
])
def test_requirements_files_are_decoded_like_pip(build, tmp_path, encoding, bom):
    path = tmp_path / "r.txt"
    path.write_bytes(bom + _BODY.encode(encoding))
    reqs = build.parse_requirements(path)
    assert [(r.name, r.version) for r in reqs] == [("numpy", "2.5.5"), ("pyinstaller", "6.13.0")]


def test_bom_in_an_included_file(build, tmp_path):
    (tmp_path / "requirements.txt").write_bytes(b"\xef\xbb\xbfcustomtkinter==5.2.2\n")
    _write(tmp_path / "b.txt", "-r requirements.txt\npyinstaller==6.13.0\n")
    reqs = build.parse_requirements(tmp_path / "b.txt")
    assert [r.name for r in reqs] == ["customtkinter", "pyinstaller"]


def test_pep263_coding_line_is_honoured_like_pip(build, tmp_path):
    path = tmp_path / "r.txt"
    path.write_bytes("# -*- coding: latin-1 -*-\n# caf\u00e9\nnumpy==2.5.5\n".encode("latin-1"))
    assert [r.name for r in build.parse_requirements(path)] == ["numpy"]


@pytest.mark.parametrize("data", [
    b"numpy==2.5.5 # caf\xe9\n",                  # latin-1 bytes, no BOM or cookie
    b"\xff\xfen\x00u\x00m",                         # truncated UTF-16 (odd length)
    b"# coding: no-such-codec\nnumpy==2.5.5\n",
    "numpy==2.5.5\n".encode("utf-16-le"),         # BOM-less UTF-16 is valid UTF-8 + NULs
])
def test_undecodable_requirements_abort_cleanly(build, tmp_path, data):
    path = tmp_path / "r.txt"
    path.write_bytes(data)
    with pytest.raises(SystemExit, match=r"ABORT: .*r\.txt: cannot decode"):
        build.parse_requirements(path)


def test_missing_include_aborts_cleanly(build, tmp_path):
    with pytest.raises(SystemExit, match="ABORT: cannot read"):
        build.parse_requirements(_write(tmp_path / "b.txt", "-r missing.txt\n"))


def test_build_refuses_non_windows(build, monkeypatch):
    monkeypatch.setattr(build.sys, "platform", "linux")
    with pytest.raises(SystemExit, match="Windows"):
        build.main([])


# --- SmbusPIIX4.bin: manifest status and sidecar parsing ----------------------------

_BLOB = b"\x00pawnio module"
_HASH = hashlib.sha256(_BLOB).hexdigest()
_NOT_HEX = "ABORT: SmbusPIIX4.bin.sha256 is not a hex SHA-256 (save it as ASCII)"


@pytest.fixture
def module(build, monkeypatch, tmp_path):
    """Point build.py at a temp modules/ dir; returns (bin path, sidecar path)."""
    modules = tmp_path / "modules"
    modules.mkdir()
    module, sidecar = modules / "SmbusPIIX4.bin", modules / "SmbusPIIX4.bin.sha256"
    monkeypatch.setattr(build, "MODULE", module)
    monkeypatch.setattr(build, "MODULE_SHA", sidecar)
    return module, sidecar


def _manifest_module_line(build, status):
    return next(line for line in build.manifest_text(True, status).splitlines()
                if line.startswith("SmbusPIIX4.bin"))


def test_module_without_sidecar_is_recorded_as_bundled_unverified(build, module, capsys):
    # modules/ is bundled whole, so the .bin ships; the app refuses it with no sidecar.
    module[0].write_bytes(_BLOB)
    status = build._verify_module()
    assert status == build.MODULE_UNVERIFIED
    assert _manifest_module_line(build, status) == (
        "SmbusPIIX4.bin: bundled UNVERIFIED (no .sha256; refused at runtime)")
    assert "no .sha256 sidecar" in capsys.readouterr().out


@pytest.mark.parametrize("sidecar_only", [False, True])
def test_absent_module_is_recorded_as_not_bundled(build, module, sidecar_only):
    if sidecar_only:
        module[1].write_text(_HASH, encoding="ascii")
    status = build._verify_module()
    assert status == build.MODULE_NOT_BUNDLED
    assert _manifest_module_line(build, status) == "SmbusPIIX4.bin: not bundled"


@pytest.mark.parametrize("text", [
    _HASH,
    _HASH.upper(),
    _HASH + "\r\n",
    f"{_HASH}  SmbusPIIX4.bin\n",       # sha256sum format: the app reads the first field
    f"{_HASH} *SmbusPIIX4.bin\n",
])
def test_matching_ascii_sidecar_is_recorded_as_verified(build, module, text):
    module[0].write_bytes(_BLOB)
    module[1].write_bytes(text.encode("ascii"))
    status = build._verify_module()
    assert status == f"verified sha256 {_HASH}"
    assert _manifest_module_line(build, status) == f"SmbusPIIX4.bin: verified sha256 {_HASH}"


def test_mismatched_module_aborts_as_tampered(build, module):
    module[0].write_bytes(_BLOB + b"!")
    module[1].write_bytes(_HASH.encode("ascii"))
    with pytest.raises(SystemExit, match=f"hash mismatch \\(expected {_HASH}, got "):
        build._verify_module()


_BOM_ENCODINGS = [
    ("utf-8", b"\xef\xbb\xbf"),          # Notepad "UTF-8 with BOM", PowerShell 5 -Encoding utf8
    ("utf-16-le", b"\xff\xfe"),           # PowerShell 5 `>` / Out-File default
    ("utf-16-be", b"\xfe\xff"),
    ("utf-32-le", b"\xff\xfe\x00\x00"),
    ("utf-32-be", b"\x00\x00\xfe\xff"),
]


@pytest.mark.parametrize(("encoding", "bom"), _BOM_ENCODINGS)
def test_bom_sidecar_is_decoded_not_reported_as_tampered(build, module, encoding, bom):
    # Previously read with the locale codec: UTF-16 crashed with UnicodeDecodeError and
    # a UTF-8 BOM aborted as a "tampered bundle". The pinned value is now compared, and
    # the BOM is rejected on its own (the app reads the sidecar as ASCII and would
    # refuse the module), so the build never records it as verified.
    module[0].write_bytes(_BLOB)
    module[1].write_bytes(bom + (_HASH + "\r\n").encode(encoding))
    assert build.read_module_hash(module[1]) == (_HASH, encoding)
    with pytest.raises(SystemExit) as exc:
        build._verify_module()
    message = str(exc.value)
    assert "matches its pinned hash" in message and encoding.upper() in message
    assert "save it as ascii" in message.lower() and "tampered" not in message


@pytest.mark.parametrize(("encoding", "bom"), _BOM_ENCODINGS)
def test_bom_sidecar_with_wrong_hash_still_aborts_as_tampered(build, module, encoding, bom):
    module[0].write_bytes(_BLOB + b"!")
    module[1].write_bytes(bom + _HASH.encode(encoding))
    with pytest.raises(SystemExit, match=f"hash mismatch \\(expected {_HASH}, got "):
        build._verify_module()


@pytest.mark.parametrize("data", [
    b"",
    b"  \r\n",
    b"not-a-hash\n",
    _HASH[:-1].encode("ascii"),                         # 63 hex digits
    (_HASH + "0").encode("ascii"),                      # 65 hex digits
    ("g" + _HASH[1:]).encode("ascii"),
    _HASH.encode("utf-16-le"),                          # BOM-less UTF-16: hex + NULs
    b"\xff\xfe" + _HASH.encode("utf-16-le")[:-1],       # truncated UTF-16 after a BOM
    _HASH.encode("ascii") + b"  caf\xe9\n",              # non-ASCII bytes, no BOM
    b"SHA256 hash of SmbusPIIX4.bin:\r\n" + _HASH.encode("ascii"),  # certutil output
])
def test_malformed_sidecar_aborts_with_a_clear_message(build, module, data):
    module[0].write_bytes(_BLOB)
    module[1].write_bytes(data)
    with pytest.raises(SystemExit) as exc:
        build._verify_module()
    assert str(exc.value) == _NOT_HEX


def test_build_writes_the_module_status_to_the_manifest(build, monkeypatch, tmp_path):
    # End to end through main(): the .bin is bundled without a sidecar, and the
    # manifest must say so rather than "not bundled".
    (tmp_path / "modules").mkdir()
    (tmp_path / "modules" / "SmbusPIIX4.bin").write_bytes(_BLOB)
    (tmp_path / "scripts").mkdir()
    for name in ("Install RGBController.cmd", "Install RGBController.ps1"):
        (tmp_path / "scripts" / name).write_text("rem\n", encoding="ascii")
    manifest = tmp_path / "dist" / "rgbctl" / "BUILD-MANIFEST.txt"
    manifest.parent.mkdir(parents=True)
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "MODULE", tmp_path / "modules" / "SmbusPIIX4.bin")
    monkeypatch.setattr(build, "MODULE_SHA", tmp_path / "modules" / "SmbusPIIX4.bin.sha256")
    monkeypatch.setattr(build, "MANIFEST", manifest)
    monkeypatch.setattr(build, "_verify_environment", lambda allow: (True, []))
    calls = []
    monkeypatch.setattr(build.subprocess, "call", lambda cmd, cwd: calls.append(cmd) or 0)
    monkeypatch.setattr(build.sys, "platform", "win32")
    assert build.main([]) == 0
    monkeypatch.undo()
    assert len(calls) == 1 and "PyInstaller" in calls[0]
    lines = manifest.read_text(encoding="utf-8").splitlines()
    assert "SmbusPIIX4.bin: bundled UNVERIFIED (no .sha256; refused at runtime)" in lines
