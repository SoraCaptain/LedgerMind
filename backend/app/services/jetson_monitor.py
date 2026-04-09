"""
Jetson Orin hardware monitor.

Wraps python-jetson-stats (jtop) and provides graceful degradation
when running outside of Jetson hardware or when the library is not installed.
"""

import structlog

logger = structlog.get_logger()


def get_jetson_stats() -> dict:
    """
    Return current Jetson Orin hardware stats.

    On non-Jetson systems or when jtop is unavailable, returns
    {"available": False, "reason": "..."} so callers can handle gracefully.
    """
    try:
        from jtop import jtop  # type: ignore[import]

        with jtop(interval=0.5) as jetson:
            # Wait for at least one stats update
            if not jetson.ok():
                return {"available": False, "reason": "jtop not ready"}

            stats = jetson.stats
            cpu_usage = _extract_cpu(jetson)
            gpu_usage = stats.get("GPU", 0)
            temperature = _extract_temperature(jetson)
            ram_info = jetson.memory.get("RAM", {})
            ram_percent = 0.0
            if isinstance(ram_info, dict) and ram_info.get("tot", 0):
                ram_percent = round(
                    100.0 * ram_info.get("used", 0) / ram_info["tot"], 1
                )

            return {
                "available": True,
                "cpu_percent": cpu_usage,
                "gpu_percent": gpu_usage,
                "temperature_c": temperature,
                "ram_percent": ram_percent,
            }

    except ImportError:
        logger.debug("jetson_stats_unavailable", reason="python-jetson-stats not installed")
        return {"available": False, "reason": "python-jetson-stats not installed"}

    except Exception as exc:
        logger.warning("jetson_stats_error", error=str(exc))
        return {"available": False, "reason": str(exc)}


def _extract_cpu(jetson) -> float:
    """Average CPU utilisation across all cores."""
    try:
        cpu_data = jetson.cpu
        if isinstance(cpu_data, dict):
            usages = [
                core.get("val", 0)
                for core in cpu_data.values()
                if isinstance(core, dict) and "val" in core
            ]
            return round(sum(usages) / len(usages), 1) if usages else 0.0
    except Exception:
        pass
    return 0.0


def _extract_temperature(jetson) -> float:
    """CPU temperature in °C."""
    try:
        temps = jetson.temperature
        if isinstance(temps, dict):
            # Try common Jetson temperature keys
            for key in ("CPU", "cpu", "CPU0", "AO", "GPU"):
                if key in temps:
                    val = temps[key]
                    return round(val.get("temp", val) if isinstance(val, dict) else val, 1)
    except Exception:
        pass
    return 0.0
