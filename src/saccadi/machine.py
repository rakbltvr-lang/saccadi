"""What this computer is doing: disk, memory, GPU and battery, and when to warn."""

import asyncio
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from saccadi.i18n import t

DISK_FREE_PERCENT = 5
GPU_CELSIUS = 88
BATTERY_PERCENT = 20
BATTERY_STATES = {
    "Charging": "charging",
    "Discharging": "not plugged in",
    "Full": "full",
    "Not charging": "plugged in, not charging",
}
RUN_SECONDS = 60.0


@dataclass(frozen=True)
class Reading:
    disk_free_gb: float
    disk_free_percent: float
    memory_used_percent: float
    load: float
    gpu: tuple[int, int, int, int] | None  # temperature, use %, memory used MB, memory MB
    battery: tuple[int, str] | None  # percent, status

    def text(self) -> str:
        lines = [
            t(
                "💾 Disk: {free:.0f} GB free ({percent:.0f}%)",
                free=self.disk_free_gb,
                percent=self.disk_free_percent,
            ),
            t(
                "🧠 Memory: {percent:.0f}% used · load {load:.1f}",
                percent=self.memory_used_percent,
                load=self.load,
            ),
        ]
        if self.gpu:
            heat, use, used, total = self.gpu
            lines.append(
                t(
                    "🎮 GPU: {heat}°C · {use}% · {used:.1f}/{total:.1f} GB",
                    heat=heat,
                    use=use,
                    used=used / 1024,
                    total=total / 1024,
                )
            )
        if self.battery:
            state = t(BATTERY_STATES.get(self.battery[1], self.battery[1]))
            lines.append(
                t("🔋 Battery: {percent}% ({state})", percent=self.battery[0], state=state)
            )
        return "\n".join(lines)

    def alarms(self) -> dict[str, str]:
        found = {}
        if self.disk_free_percent < DISK_FREE_PERCENT:
            found["disk"] = t("Only {free:.1f} GB is left on the disk.", free=self.disk_free_gb)
        if self.gpu and self.gpu[0] >= GPU_CELSIUS:
            found["gpu"] = t("The GPU is at {heat}°C.", heat=self.gpu[0])
        if self.battery and self.battery[1] == "Discharging" and self.battery[0] < BATTERY_PERCENT:
            found["battery"] = t(
                "The battery is at {percent}% and not plugged in.", percent=self.battery[0]
            )
        return found


async def run(
    *command: str, cwd: Path | None = None, seconds: float = RUN_SECONDS
) -> tuple[int, str]:
    """Exit code and output of a program; 127 when it is not installed, 124 when it hangs."""
    try:
        process = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except FileNotFoundError:
        return 127, ""
    try:
        output, _ = await asyncio.wait_for(process.communicate(), seconds)
    except TimeoutError:
        return 124, ""
    finally:  # also when the caller is cancelled
        if process.returncode is None:
            process.kill()
            await process.wait()
    return process.returncode or 0, output.decode(errors="replace")


async def git(*command: str, cwd: Path) -> tuple[int, str]:
    """Like run(), without the program that a repository's own settings may name as a monitor."""
    return await run("git", "-c", "core.fsmonitor=false", *command, cwd=cwd)


async def git_state(cwd: Path) -> str | None:
    """Changes with every commit and changed file of the repository; None outside of one."""
    _, about = await git("rev-parse", "--show-toplevel", "HEAD", cwd=cwd)
    root, _, head = about.rstrip("\n").rpartition("\n")
    if not root:
        return None
    # Without the lock, which could make a git command of Claude fail.
    status = ("--no-optional-locks", "status", "--porcelain", "-z", "--no-renames", "-uall")
    code, listed = await git(*status, cwd=cwd)
    if code != 0:
        return None

    def state() -> str:
        lines = [head]
        for entry in listed.split("\0")[:-1]:
            try:  # a file listed before may have changed further
                about = os.lstat(Path(root, entry[3:]))
                lines.append(f"{entry} {about.st_mtime_ns} {about.st_size}")
            except OSError:  # deleted
                lines.append(entry)
        return "\0".join(lines)

    return await asyncio.to_thread(state)


class Awake:
    """Keeps the computer from sleeping by itself; closing the lid still sends it to sleep."""

    COMMAND = ("systemd-inhibit", "--what=idle", "--who=saccadi", "--why=Claude is working")

    def __init__(self) -> None:
        self._holder: asyncio.subprocess.Process | None = None

    async def keep(self, wanted: bool) -> None:
        held = self._holder is not None and self._holder.returncode is None
        if wanted and not held:
            if self.COMMAND and shutil.which(self.COMMAND[0]) is None:
                return  # without systemd; the computer may go to sleep then
            self._holder = await asyncio.create_subprocess_exec(
                *self.COMMAND, "sleep", "infinity", stdin=asyncio.subprocess.DEVNULL
            )
        elif held and not wanted and self._holder:
            self._holder.terminate()
            await self._holder.wait()


async def read() -> Reading:
    disk = shutil.disk_usage(Path.home())
    memory = {
        line.split(":")[0]: int(line.split()[1])
        for line in Path("/proc/meminfo").read_text().splitlines()[:3]
    }
    code, output = await run(
        "nvidia-smi",
        "--query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total",
        "--format=csv,noheader,nounits",
    )
    gpu = None
    if code == 0:
        values = output.splitlines()[0].split(",")
        if all(v.strip().isdigit() for v in values):
            gpu = (int(values[0]), int(values[1]), int(values[2]), int(values[3]))
    battery = None
    for supply in sorted(Path("/sys/class/power_supply").glob("BAT*")):
        battery = (
            int((supply / "capacity").read_text()),
            (supply / "status").read_text().strip(),
        )
        break
    return Reading(
        disk_free_gb=disk.free / 1e9,
        disk_free_percent=100 * disk.free / disk.total,
        memory_used_percent=100 * (1 - memory["MemAvailable"] / memory["MemTotal"]),
        load=float(Path("/proc/loadavg").read_text().split()[0]),
        gpu=gpu,
        battery=battery,
    )
