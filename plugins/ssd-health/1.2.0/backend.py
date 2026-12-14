# -*- coding: utf-8 -*-
"""Drive health, read from Windows.

What this reads and what it needs:

    Get-PhysicalDisk                no rights needed  - name, type, size, health
    Get-Partition                   no rights needed  - which volume sits on which disk
    Get-Volume                      no rights needed  - how full a volume is
    Get-StorageReliabilityCounter   administrator     - wear, hours, temperature

The last one is refused without elevation, so it is asked for separately and
its absence is reported rather than hidden: a drive panel that silently leaves
out the wear figure is worse than one that says it cannot read it.

All four run in a single PowerShell call. Starting PowerShell costs about two
seconds, so one call per query made the tab take seven seconds to fill.
"""

import json
import subprocess
import time

HOST = None
_CACHE = {"at": 0.0, "data": None}
# SMART counters read once with administrator rights (on request), by disk
# number. Kept for the session so every later read can show them too.
_ADMIN_WEAR = {}
_TTL = 600.0         # disks don't change from one minute to the next
_TIMEOUT = 30

# Output explicitly in UTF-8: the error about missing rights is German on a
# German Windows, and with the default encoding reading it fails - on exactly
# the message that explains what is missing.
SCRIPT = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$ErrorActionPreference = 'Stop'
$out = @{ disks = @(); volumes = @(); partitions = @(); wear = @(); wear_error = '' }
try {
  $out.disks = @(Get-PhysicalDisk | Select-Object DeviceId,FriendlyName,MediaType,
                 BusType,HealthStatus,OperationalStatus,Size,SerialNumber,FirmwareVersion)
} catch { $out.disk_error = $_.Exception.Message }
try {
  $out.partitions = @(Get-Partition | Where-Object DriveLetter |
                      Select-Object DiskNumber,DriveLetter,Size)
} catch { }
try {
  $out.volumes = @(Get-Volume | Where-Object DriveLetter |
                   Select-Object DriveLetter,FileSystemLabel,FileSystem,HealthStatus,
                                 OperationalStatus,Size,SizeRemaining)
} catch { }
try {
  $out.wear = @(Get-PhysicalDisk | Get-StorageReliabilityCounter |
                Select-Object DeviceId,Wear,Temperature,TemperatureMax,PowerOnHours,
                              StartStopCycleCount,ReadErrorsTotal,ReadErrorsCorrected,
                              ReadErrorsUncorrected,WriteErrorsTotal,
                              WriteErrorsUncorrected,FlushLatencyMax,LoadUnloadCycleCount)
} catch { $out.wear_error = $_.Exception.Message }
$out | ConvertTo-Json -Depth 4 -Compress
"""


def setup(host):
    global HOST
    HOST = host


def _liste(x):
    return x if isinstance(x, list) else ([x] if x else [])


def _abfragen():
    p = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", SCRIPT],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=_TIMEOUT, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    roh = (p.stdout or "").strip()
    if not roh:
        raise RuntimeError((p.stderr or "PowerShell lieferte nichts").strip()[:200])
    d = json.loads(roh)
    if d.get("disk_error"):
        raise RuntimeError(str(d["disk_error"])[:200])

    wear = {str(w.get("DeviceId")): w for w in _liste(d.get("wear"))}
    for kennung, w in _ADMIN_WEAR.items():
        wear.setdefault(kennung, w)
    # Drive letter -> disk number. Get-PhysicalDisk.DeviceId and
    # Get-Partition.DiskNumber are the same number, that is how they are
    # matched; without it nothing says which drive sits on which disk -
    # exactly the question one has with several disks.
    platte_von = {}
    for part in _liste(d.get("partitions")):
        letter = str(part.get("DriveLetter") or "").strip()
        if letter:
            platte_von[letter] = str(part.get("DiskNumber"))

    volumes = []
    for v in _liste(d.get("volumes")):
        letter = str(v.get("DriveLetter") or "").strip()
        volumes.append({
            "letter": letter,
            "label": v.get("FileSystemLabel") or "",
            "filesystem": v.get("FileSystem") or "",
            "health": v.get("HealthStatus") or "",
            "operational": v.get("OperationalStatus") or "",
            "size": v.get("Size") or 0,
            "free": v.get("SizeRemaining") or 0,
            "disk": platte_von.get(letter, ""),
        })

    disks = []
    for disk in _liste(d.get("disks")):
        kennung = str(disk.get("DeviceId"))
        w = wear.get(kennung) or {}
        disks.append({
            "id": kennung,
            "name": disk.get("FriendlyName") or "?",
            "media": disk.get("MediaType") or "",
            "bus": disk.get("BusType") or "",
            "health": disk.get("HealthStatus") or "",
            "operational": disk.get("OperationalStatus") or "",
            "size": disk.get("Size") or 0,
            "serial": (disk.get("SerialNumber") or "").strip(),
            "firmware": (disk.get("FirmwareVersion") or "").strip(),
            "volumes": [v["letter"] for v in volumes if v["disk"] == kennung],
            "smart": {
                "wear": w.get("Wear"),
                "temperature": w.get("Temperature"),
                "temperature_max": w.get("TemperatureMax"),
                "hours": w.get("PowerOnHours"),
                "power_cycles": w.get("StartStopCycleCount"),
                "read_errors": w.get("ReadErrorsTotal"),
                "read_errors_corrected": w.get("ReadErrorsCorrected"),
                "read_errors_uncorrected": w.get("ReadErrorsUncorrected"),
                "write_errors": w.get("WriteErrorsTotal"),
                "write_errors_uncorrected": w.get("WriteErrorsUncorrected"),
            } if w else {},
        })

    return {
        "disks": disks,
        "volumes": volumes,
        "smart_available": bool(wear),
        "smart_error": str(d.get("wear_error") or "")[:200],
        "source": "Get-PhysicalDisk / Get-Volume",
        "at": time.time(),
    }


# The reliability counters alone, for the elevated read. Written to a file,
# because an elevated process can't hand its output back through a pipe.
_ADMIN_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
@(Get-PhysicalDisk | Get-StorageReliabilityCounter |
  Select-Object DeviceId,Wear,Temperature,TemperatureMax,PowerOnHours,
                StartStopCycleCount,ReadErrorsTotal,ReadErrorsCorrected,
                ReadErrorsUncorrected,WriteErrorsTotal,WriteErrorsUncorrected) |
  ConvertTo-Json -Depth 3 -Compress | Out-File -Encoding utf8 -FilePath '%s'
"""


def _smart_mit_admin():
    """Read the SMART counters once with administrator rights.

    Windows asks (UAC) - only when the user presses the button for it. The
    elevated PowerShell runs a fixed script, nothing from the page, and
    writes its result to a file in a fresh temp folder of this user."""
    import base64
    import os
    import tempfile
    ordner = tempfile.mkdtemp(prefix="csb-smart-")
    ziel = os.path.join(ordner, "smart.json")
    innen = _ADMIN_SCRIPT % ziel.replace("'", "''")
    kodiert = base64.b64encode(innen.encode("utf-16-le")).decode("ascii")
    aussen = ("$p = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden "
              "-ArgumentList '-NoProfile','-NonInteractive','-EncodedCommand','%s'; "
              "exit $p.ExitCode" % kodiert)
    try:
        p = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", aussen],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if not os.path.exists(ziel):
            # Cancelled at the UAC prompt, or refused by policy.
            raise RuntimeError((p.stderr or "").strip()[:200] or "cancelled")
        with open(ziel, encoding="utf-8-sig") as fh:
            roh = fh.read().strip()
        for w in _liste(json.loads(roh) if roh else []):
            _ADMIN_WEAR[str(w.get("DeviceId"))] = w
    finally:
        try:
            if os.path.exists(ziel):
                os.remove(ziel)
            os.rmdir(ordner)
        except OSError:
            pass
    _CACHE["data"] = None          # the next read merges the new counters
    return {"disks": len(_ADMIN_WEAR)}


def call(method, args):
    if method == "smart_admin":
        return _smart_mit_admin()
    if method == "drives":
        jetzt = time.time()
        if args.get("force") or not _CACHE["data"] or jetzt - _CACHE["at"] > _TTL:
            _CACHE["data"] = _abfragen()
            _CACHE["at"] = jetzt
        return _CACHE["data"]
    raise ValueError("unknown method: %s" % method)
