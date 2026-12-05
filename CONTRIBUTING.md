# Contributing — PDF to DXF Converter for LibreCAD

Convert PDF vector drawings to **DXF** for LibreCAD and other DXF CAD. This host is **2D**. Do not advertise fake 3D TEXT; the 3D Text choice must state the 2D host limit. Accuracy over speed hacks; no dropped geometry. Do not drop this host or merge it into another importer runtime.

This repository is [BlueCollar-Systems/PDF-Importer-LibreCAD](https://github.com/BlueCollar-Systems/PDF-Importer-LibreCAD). Local folder: `C:\1PDF-Importer-LibreCAD`. Org: **BlueCollar-Systems** (this repo, and the private BlueCollar Tag Logic repo, a separate product).

Read **[AGENTS.md](AGENTS.md)** for worktree, text-mode fidelity, release, and privacy rules.

## Full private pack (not in git)

The authoritative handoff is `MASTER_HANDOFF_ALL_7_REPOS_2026-10-27.md` in the owner's Desktop `PDFTest Files\Q&A` folder. Read newer owner instructions and the latest entries in `Q&A\Achived Q&A\WORKER_STATUS_LOG.md` before claiming a task. Older `START_HERE.md`, `ONBOARDING.md`, and `COMMUNICATION.md` are archived there.

Ask the owner for the hub and Desktop `PDFTest Files` (import outputs live there, e.g. `LC_<sheet>_Imports`). **Do not copy shop PDFs into git.** Communicate in the Q&A hub and with GitHub PRs/issues on this repo. No Slack/Discord.

## Standing rules

- Requested text mode is the deliverable. Wrong position/angle/size is an in-mode transform bug — do not switch representation to hide it. Read `README.md`, `COMPATIBILITY.md`, and `AGENTS.md`.
- Website badges = **GitHub Releases**, not feature branches.
- Branding: **BlueCollar Systems**. On the shop machine, if `C:\BlueCollar-Shared\bin\bc_lock.py` exists, take the shared `native-cad` lock with it before native CAD runs; otherwise run only one heavy job at a time. Do not kill another worker's host.
- Default: no commit/push/release without owner **GO** in the Q&A hub.

```powershell
python -m pytest tests/ -v
```

The installed-package test builds a wheel in a fresh Python build environment.
For a disconnected test machine, stage the build requirements from
`pyproject.toml` while the package index is available, or copy a wheelhouse
prepared with the same Python version. The test environment also needs the
usual runtime dependencies and pytest.

```powershell
$wheelhouse = Join-Path $env:TEMP 'librecad-build-wheels'
$buildRequirements = python -c "import tomllib; print(*tomllib.load(open('pyproject.toml','rb'))['build-system']['requires'], sep='\n')"
python -m pip download --only-binary=:all: --dest $wheelhouse $buildRequirements
```

In the offline test shell, point pip at that directory. The isolated build
installs the declared backend from those wheels, including its dependencies.

```powershell
$env:PIP_NO_INDEX = '1'
$wheelhouse = Join-Path $env:TEMP 'librecad-build-wheels'
$env:PIP_FIND_LINKS = ([uri](Get-Item $wheelhouse).FullName).AbsoluteUri
python -m pytest tests/test_installed_package.py -q
```
