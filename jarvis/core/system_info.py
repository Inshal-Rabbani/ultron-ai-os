"""Live system telemetry (CPU, RAM, GPU) and one-shot environment inspection."""
from __future__ import annotations

import platform
import sys
from dataclasses import dataclass

import psutil

try:
    import pynvml

    pynvml.nvmlInit()
    _NVML = True
except Exception:  # no NVIDIA driver / library
    _NVML = False


@dataclass
class SystemStatus:
    cpu: float
    ram_used_gb: float
    ram_total_gb: float
    gpu_name: str | None = None
    gpu_util: float | None = None
    vram_used_gb: float | None = None
    vram_total_gb: float | None = None
    gpu_temp: float | None = None
    battery: float | None = None
    plugged: bool | None = None


def gpu_info() -> dict | None:
    if not _NVML:
        return None
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
        name = pynvml.nvmlDeviceGetName(h)
        if isinstance(name, bytes):
            name = name.decode()
        mem = pynvml.nvmlDeviceGetMemoryInfo(h)
        util = pynvml.nvmlDeviceGetUtilizationRates(h)
        try:
            temp = pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
        except Exception:
            temp = None
        return {
            "name": name,
            "util": float(util.gpu),
            "vram_used_gb": mem.used / 1024**3,
            "vram_total_gb": mem.total / 1024**3,
            "temp": temp,
        }
    except Exception:
        return None


def snapshot() -> SystemStatus:
    vm = psutil.virtual_memory()
    st = SystemStatus(
        cpu=psutil.cpu_percent(interval=None),
        ram_used_gb=(vm.total - vm.available) / 1024**3,
        ram_total_gb=vm.total / 1024**3,
    )
    g = gpu_info()
    if g:
        st.gpu_name, st.gpu_util = g["name"], g["util"]
        st.vram_used_gb, st.vram_total_gb, st.gpu_temp = g["vram_used_gb"], g["vram_total_gb"], g["temp"]
    try:
        b = psutil.sensors_battery()
        if b:
            st.battery, st.plugged = b.percent, b.power_plugged
    except Exception:
        pass
    return st


def environment_report() -> dict:
    g = gpu_info()
    return {
        "os": f"{platform.system()} {platform.release()} ({platform.version()})",
        "python": sys.version.split()[0],
        "cpu": platform.processor(),
        "cores": psutil.cpu_count(logical=True),
        "ram_gb": round(psutil.virtual_memory().total / 1024**3, 1),
        "gpu": g["name"] if g else None,
        "vram_gb": round(g["vram_total_gb"], 1) if g else None,
    }


def cuda_available_for_ctranslate2() -> bool:
    try:
        import ctranslate2

        return ctranslate2.get_cuda_device_count() > 0
    except Exception:
        return False
