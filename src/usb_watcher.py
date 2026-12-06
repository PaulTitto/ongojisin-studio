"""Cross-platform background USB / flashdrive watcher for Ongojisin Studio.

- Windows: WMI (`Win32_VolumeChangeEvent`) with automatic Win32 API polling fallback.
- Linux: `pyudev` netlink monitor with automatic `/proc/mounts` polling fallback.
- macOS: `/Volumes` polling fallback.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
from pathlib import Path
import queue
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Set

from src.logger import get_logger

logger = get_logger(__name__)

DRIVE_REMOVABLE = 2


@dataclass(frozen=True)
class USBDevice:
    """Metadata describing a detected removable USB drive."""

    mount_path: Path
    serial: str
    label: str
    backend: str = "unknown"


# ---------------------------------------------------------------------------
# OS-specific removable drive inspection helpers
# ---------------------------------------------------------------------------


def _win32_get_volume_info(drive_root: str) -> tuple[str, str]:
    """Return `(volume_label, volume_serial_hex)` for a Windows drive like `E:\\`."""
    vol_name_buf = ctypes.create_unicode_buffer(261)
    fs_name_buf = ctypes.create_unicode_buffer(261)
    serial_num = ctypes.c_uint32(0)
    max_comp_len = ctypes.c_uint32(0)
    fs_flags = ctypes.c_uint32(0)

    ok = ctypes.windll.kernel32.GetVolumeInformationW(  # type: ignore[attr-defined]
        ctypes.c_wchar_p(drive_root),
        vol_name_buf,
        len(vol_name_buf),
        ctypes.byref(serial_num),
        ctypes.byref(max_comp_len),
        ctypes.byref(fs_flags),
        fs_name_buf,
        len(fs_name_buf),
    )
    if not ok:
        return ("USB_DRIVE", f"WIN_{drive_root[0].upper()}")
    label = vol_name_buf.value.strip() or f"USB_{drive_root[0].upper()}"
    serial_hex = f"{serial_num.value:08X}"
    return (label, serial_hex)


def _list_windows_removable_drives(backend: str = "win32_poll") -> List[USBDevice]:
    """Enumerate all currently mounted removable drives on Windows via Kernel32."""
    devices: List[USBDevice] = []
    if os.name != "nt":
        return devices

    bitmask = ctypes.windll.kernel32.GetLogicalDrives()  # type: ignore[attr-defined]
    for idx in range(26):
        if not (bitmask & (1 << idx)):
            continue
        letter = chr(ord("A") + idx)
        drive_root = f"{letter}:\\"
        drive_type = ctypes.windll.kernel32.GetDriveTypeW(  # type: ignore[attr-defined]
            ctypes.c_wchar_p(drive_root)
        )
        if drive_type != DRIVE_REMOVABLE:
            continue
        mount_path = Path(drive_root)
        if not mount_path.exists():
            continue
        label, serial = _win32_get_volume_info(drive_root)
        devices.append(
            USBDevice(
                mount_path=mount_path,
                serial=serial,
                label=label,
                backend=backend,
            )
        )
    return devices


def _read_linux_mounts() -> Dict[str, Path]:
    """Parse `/proc/mounts` and return `{device_node: mount_path}`."""
    mounts: Dict[str, Path] = {}
    proc_mounts = Path("/proc/mounts")
    if not proc_mounts.exists():
        return mounts
    try:
        for line in proc_mounts.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            dev_node = parts[0]
            mount_point = parts[1].replace(r"\040", " ")
            if dev_node.startswith("/dev/"):
                mounts[dev_node] = Path(mount_point)
    except OSError:
        pass
    return mounts


def _list_linux_removable_drives(backend: str = "linux_poll") -> List[USBDevice]:
    """Enumerate mounted removable media on Linux under `/media`, `/run/media`, or `/mnt`."""
    devices: List[USBDevice] = []
    if not sys.platform.startswith("linux"):
        return devices

    mounts = _read_linux_mounts()
    removable_prefixes = ("/media/", "/run/media/", "/mnt/")
    for dev_node, mount_path in mounts.items():
        mount_str = str(mount_path)
        if not mount_str.startswith(removable_prefixes):
            continue
        if not mount_path.exists():
            continue
        label = mount_path.name or Path(dev_node).name
        # Derive a stable fallback identifier from /dev/disk/by-uuid if available
        serial = _resolve_linux_uuid(dev_node) or Path(dev_node).name
        devices.append(
            USBDevice(
                mount_path=mount_path,
                serial=serial,
                label=label,
                backend=backend,
            )
        )
    return devices


def _resolve_linux_uuid(dev_node: str) -> str:
    by_uuid = Path("/dev/disk/by-uuid")
    if not by_uuid.exists():
        return ""
    try:
        target = Path(dev_node).resolve()
        for link in by_uuid.iterdir():
            try:
                if link.resolve() == target:
                    return link.name
            except OSError:
                continue
    except OSError:
        pass
    return ""


def _list_macos_removable_drives(backend: str = "macos_poll") -> List[USBDevice]:
    devices: List[USBDevice] = []
    if sys.platform != "darwin":
        return devices
    volumes_dir = Path("/Volumes")
    if not volumes_dir.exists():
        return devices
    for item in volumes_dir.iterdir():
        if not item.is_dir() or item.is_symlink():
            continue
        if item.name in {"Macintosh HD", "Macintosh HD - Data"}:
            continue
        devices.append(
            USBDevice(
                mount_path=item,
                serial=f"MACVOL_{item.name}",
                label=item.name,
                backend=backend,
            )
        )
    return devices


def list_connected_usb_drives() -> List[USBDevice]:
    """List currently connected removable USB drives for the host OS."""
    if os.name == "nt":
        return _list_windows_removable_drives(backend="win32_scan")
    if sys.platform.startswith("linux"):
        return _list_linux_removable_drives(backend="linux_scan")
    if sys.platform == "darwin":
        return _list_macos_removable_drives(backend="macos_scan")
    return []


# ---------------------------------------------------------------------------
# Background USB Watcher
# ---------------------------------------------------------------------------


class USBWatcher:
    """Watches for newly inserted USB drives and triggers a callback on a worker thread."""

    def __init__(
        self,
        on_drive_detected: Callable[[USBDevice], None],
        *,
        poll_interval: float = 2.5,
        settle_seconds: float = 3.0,
        scan_existing_on_start: bool = False,
    ) -> None:
        self.on_drive_detected = on_drive_detected
        self.poll_interval = max(0.5, poll_interval)
        self.settle_seconds = max(0.0, settle_seconds)
        self.scan_existing_on_start = scan_existing_on_start

        self._stop_event = threading.Event()
        self._queue: queue.Queue[USBDevice] = queue.Queue()
        self._listener_thread: Optional[threading.Thread] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._recent_lock = threading.Lock()
        self._recent_events: Dict[str, float] = {}

    def start(self) -> None:
        """Start background USB monitor and sequential processing worker."""
        if self._listener_thread and self._listener_thread.is_alive():
            return

        self._stop_event.clear()

        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="Ongojisin-USBWorker",
            daemon=True,
        )
        self._worker_thread.start()

        if self.scan_existing_on_start:
            existing = list_connected_usb_drives()
            if existing:
                logger.info(
                    "Found %d already-connected USB drive(s) on startup.",
                    len(existing),
                )
                for dev in existing:
                    self._enqueue_device(dev)

        self._listener_thread = threading.Thread(
            target=self._listener_entry,
            name="Ongojisin-USBListener",
            daemon=True,
        )
        self._listener_thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal watcher threads to stop cleanly."""
        self._stop_event.set()
        if self._listener_thread and self._listener_thread.is_alive():
            self._listener_thread.join(timeout=timeout)
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=timeout)
        logger.info("USB watcher stopped cleanly.")

    def wait_forever(self) -> None:
        """Block the calling thread until interrupted (Ctrl+C) or stopped."""
        try:
            while not self._stop_event.is_set():
                time.sleep(0.5)
        except KeyboardInterrupt:
            logger.info("Interrupt received. Shutting down USB watcher...")
            self.stop()

    def _enqueue_device(self, device: USBDevice) -> None:
        """Debounce rapid duplicate OS mount notifications and push device to worker queue."""
        key = f"{device.mount_path}|{device.serial}"
        now = time.monotonic()
        with self._recent_lock:
            last_seen = self._recent_events.get(key, 0.0)
            if now - last_seen < 10.0:
                logger.debug("Debounced duplicate USB arrival event for %s", key)
                return
            self._recent_events[key] = now

        logger.info(
            "USB drive detected [%s]: %s (label=%r, serial=%s)",
            device.backend,
            device.mount_path,
            device.label,
            device.serial,
        )
        self._queue.put(device)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                device = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue

            try:
                if self.settle_seconds > 0:
                    logger.info(
                        "Waiting %.1fs for USB filesystem to settle (%s)...",
                        self.settle_seconds,
                        device.mount_path,
                    )
                    if self._stop_event.wait(self.settle_seconds):
                        return

                if not device.mount_path.exists():
                    logger.warning(
                        "USB drive disappeared before processing: %s",
                        device.mount_path,
                    )
                    continue

                self.on_drive_detected(device)
            except Exception as exc:
                logger.exception(
                    "Unhandled error while processing USB drive %s: %s",
                    device.mount_path,
                    exc,
                )
            finally:
                self._queue.task_done()

    def _listener_entry(self) -> None:
        if os.name == "nt":
            if not self._watch_windows_wmi():
                self._watch_polling(_list_windows_removable_drives, "Windows Win32 polling")
        elif sys.platform.startswith("linux"):
            if not self._watch_linux_pyudev():
                self._watch_polling(_list_linux_removable_drives, "Linux /proc/mounts polling")
        elif sys.platform == "darwin":
            self._watch_polling(_list_macos_removable_drives, "macOS /Volumes polling")
        else:
            logger.error("Unsupported platform for USB watching: %s", sys.platform)

    def _watch_windows_wmi(self) -> bool:
        """Listen for USB insertion events via Windows WMI (`Win32_VolumeChangeEvent`)."""
        try:
            import pythoncom  # type: ignore
            import wmi  # type: ignore
        except ImportError:
            logger.warning(
                "Python package 'wmi'/'pywin32' not installed; falling back to native Win32 polling."
            )
            return False

        pythoncom.CoInitialize()
        try:
            c = wmi.WMI()
            # EventType = 2 corresponds to Configuration Changed -> Device Arrival
            watcher = c.Win32_VolumeChangeEvent.watch_for(
                notification_type="Creation",
                EventType=2,
            )
            logger.info("USB watcher active (backend: Windows WMI Win32_VolumeChangeEvent).")
            while not self._stop_event.is_set():
                try:
                    event = watcher(timeout_ms=1500)
                except wmi.x_wmi_timed_out:
                    continue
                except Exception as exc:
                    logger.warning("WMI event read warning: %s", exc)
                    time.sleep(1.0)
                    continue

                drive_name = getattr(event, "DriveName", None)
                if not drive_name:
                    continue
                drive_root = f"{drive_name.rstrip(':\\\\')}:\\"
                drive_type = ctypes.windll.kernel32.GetDriveTypeW(  # type: ignore[attr-defined]
                    ctypes.c_wchar_p(drive_root)
                )
                if drive_type != DRIVE_REMOVABLE:
                    logger.debug(
                        "Ignoring non-removable drive arrival: %s (type=%s)",
                        drive_root,
                        drive_type,
                    )
                    continue

                label, serial = _win32_get_volume_info(drive_root)
                self._enqueue_device(
                    USBDevice(
                        mount_path=Path(drive_root),
                        serial=serial,
                        label=label,
                        backend="windows_wmi",
                    )
                )
            return True
        except Exception as exc:
            logger.warning(
                "Windows WMI watcher failed to initialize (%s); falling back to Win32 polling.",
                exc,
            )
            return False
        finally:
            try:
                pythoncom.CoUninitialize()
            except Exception:
                pass

    def _watch_linux_pyudev(self) -> bool:
        """Listen for USB partition arrival events via Linux `pyudev`."""
        try:
            import pyudev  # type: ignore
        except ImportError:
            logger.warning(
                "Python package 'pyudev' not installed; falling back to /proc/mounts polling."
            )
            return False

        try:
            context = pyudev.Context()
            monitor = pyudev.Monitor.from_netlink(context)
            monitor.filter_by(subsystem="block", device_type="partition")
            monitor.start()
            logger.info("USB watcher active (backend: Linux pyudev netlink monitor).")

            while not self._stop_event.is_set():
                device = monitor.poll(timeout=1.5)
                if device is None:
                    continue
                if device.action != "add":
                    continue
                if device.get("ID_BUS") != "usb":
                    continue

                dev_node = device.device_node
                if not dev_node:
                    continue

                mount_path = self._wait_for_linux_mount(dev_node, timeout=15.0)
                if not mount_path:
                    logger.warning(
                        "USB partition %s inserted but no mount point appeared within timeout.",
                        dev_node,
                    )
                    continue

                serial = (
                    device.get("ID_FS_UUID")
                    or device.get("ID_SERIAL_SHORT")
                    or Path(dev_node).name
                )
                label = device.get("ID_FS_LABEL") or mount_path.name or "USB"
                self._enqueue_device(
                    USBDevice(
                        mount_path=mount_path,
                        serial=str(serial),
                        label=str(label),
                        backend="linux_pyudev",
                    )
                )
            return True
        except Exception as exc:
            logger.warning(
                "Linux pyudev watcher failed (%s); falling back to /proc/mounts polling.",
                exc,
            )
            return False

    def _wait_for_linux_mount(self, dev_node: str, timeout: float = 15.0) -> Optional[Path]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stop_event.is_set():
            mounts = _read_linux_mounts()
            if dev_node in mounts and mounts[dev_node].exists():
                return mounts[dev_node]
            time.sleep(0.5)
        return None

    def _watch_polling(
        self,
        lister: Callable[[], List[USBDevice]],
        backend_label: str,
    ) -> None:
        logger.info(
            "USB watcher active (backend: %s, interval=%.1fs).",
            backend_label,
            self.poll_interval,
        )
        known: Set[str] = {f"{d.mount_path}|{d.serial}" for d in lister()}
        while not self._stop_event.is_set():
            if self._stop_event.wait(self.poll_interval):
                break
            try:
                current_devices = lister()
            except Exception as exc:
                logger.debug("USB polling error: %s", exc)
                continue

            current_keys: Set[str] = set()
            for dev in current_devices:
                key = f"{dev.mount_path}|{dev.serial}"
                current_keys.add(key)
                if key not in known:
                    self._enqueue_device(dev)
            known = current_keys
