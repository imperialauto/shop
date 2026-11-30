"""Readings on inspection items: tire tread in 32nds, brake pad and rotor thickness in mm, a battery test, and on
semis steer, drive and trailer tread plus air-brake pushrod stroke in inches.

A reading is kept on its inspection row (RoInspectionItem.measurements, JSON text). Each area that takes readings
suggests its own status from them, worst reading wins; the tech can still pick any status by hand.
Nothing here texts anyone or changes a price.
"""
import json
from dataclasses import dataclass
from typing import Optional

GOOD, WATCH, NOW = "good", "watch", "now"
_RANK = {NOW: 0, WATCH: 1, GOOD: 2}

# Where readings say "replace" or "watch". Change these numbers to move the lines.
TREAD_NOW, TREAD_WATCH = 2, 4          # 32nds: 2/32 or less needs attention, 3-4/32 keep an eye on it
PAD_NOW, PAD_WATCH = 3.0, 5.0          # mm of pad left: 3 mm or less needs attention, up to 5 mm keep an eye on it
CCA_NOW, CCA_WATCH = 0.75, 0.90        # tested CCA as a share of rated CCA
VOLTS_WATCH = 12.4                     # resting voltage under this is low
STEER_NOW, STEER_WATCH = 4, 6          # semi steer tires: 4/32 or less needs attention (4/32 is the legal floor)
STROKE_WATCH = 0.25                    # pushrod stroke within 1/4 in of the chamber's limit: keep an eye on it


@dataclass(frozen=True)
class Field:
    key: str
    label: str        # shop form label
    short: str        # customer view label
    unit: str         # "32", "mm", "CCA", "V", or "" for a choice
    low: float
    high: float
    whole: bool = False
    choices: tuple = ()
    step: str = ""    # form input step; blank means 1 for whole numbers, else 0.1


TIRES = (
    Field("tread_lf", "LF", "Left front", "32", 0, 32, whole=True),
    Field("tread_rf", "RF", "Right front", "32", 0, 32, whole=True),
    Field("tread_lr", "LR", "Left rear", "32", 0, 32, whole=True),
    Field("tread_rr", "RR", "Right rear", "32", 0, 32, whole=True),
)
BRAKES = (
    Field("pad_lf", "Pad LF", "Left front pad", "mm", 0, 30),
    Field("pad_rf", "Pad RF", "Right front pad", "mm", 0, 30),
    Field("pad_lr", "Pad LR", "Left rear pad", "mm", 0, 30),
    Field("pad_rr", "Pad RR", "Right rear pad", "mm", 0, 30),
    Field("rotor_f", "Rotor F", "Front rotors", "mm", 0, 80),
    Field("rotor_f_min", "F min", "Front rotor minimum", "mm", 0, 80),
    Field("rotor_r", "Rotor R", "Rear rotors", "mm", 0, 80),
    Field("rotor_r_min", "R min", "Rear rotor minimum", "mm", 0, 80),
)
BATTERY = (
    Field("cca_rated", "CCA rated", "Rated", "CCA", 0, 3000, whole=True),
    Field("cca_tested", "CCA tested", "Tested", "CCA", 0, 3000, whole=True),
    Field("volts", "Volts", "Voltage", "V", 0, 30),
    Field("battery_result", "Test result", "Test result", "", 0, 0,
          choices=(("pass", "Pass"), ("recharge", "Recharge and retest"), ("fail", "Fail / replace"))),
)

# Semis: lowest tire on each side of each position, and pushrod stroke at each brake against the chamber's limit.
SEMI_TIRES = (
    Field("tread_steer_l", "Steer L", "Left steer", "32", 0, 32, whole=True),
    Field("tread_steer_r", "Steer R", "Right steer", "32", 0, 32, whole=True),
    Field("tread_drive_l", "Drive L", "Left drive (lowest)", "32", 0, 32, whole=True),
    Field("tread_drive_r", "Drive R", "Right drive (lowest)", "32", 0, 32, whole=True),
    Field("tread_trailer_l", "Trailer L", "Left trailer (lowest)", "32", 0, 32, whole=True),
    Field("tread_trailer_r", "Trailer R", "Right trailer (lowest)", "32", 0, 32, whole=True),
)
SEMI_BRAKES = (
    Field("stroke_limit", "Stroke limit", "Adjustment limit", "in", 0, 6, step="0.001"),
    Field("stroke_steer_l", "Steer L", "Left steer brake stroke", "in", 0, 6, step="0.001"),
    Field("stroke_steer_r", "Steer R", "Right steer brake stroke", "in", 0, 6, step="0.001"),
    Field("stroke_drive_l", "Drive L", "Left drive brake stroke (longest)", "in", 0, 6, step="0.001"),
    Field("stroke_drive_r", "Drive R", "Right drive brake stroke (longest)", "in", 0, 6, step="0.001"),
    Field("stroke_trailer_l", "Trailer L", "Left trailer brake stroke (longest)", "in", 0, 6, step="0.001"),
    Field("stroke_trailer_r", "Trailer R", "Right trailer brake stroke (longest)", "in", 0, 6, step="0.001"),
)

# Area name (as on the checklist) -> its reading fields.
# "Batteries and charging" is the semi checklist's name for the same battery test.
GROUPS = {"Tires and tread": TIRES, "Brakes": BRAKES, "Battery and charging": BATTERY,
          "Batteries and charging": BATTERY, "Steer, drive and trailer tires": SEMI_TIRES,
          "Brakes, chambers and slack adjusters": SEMI_BRAKES}
_FIELDS = {f.key: f for group in GROUPS.values() for f in group}


def fields_for(area: str) -> tuple:
    return GROUPS.get(area, ())


def parse(area: str, form) -> dict:
    """Reads m_<key> form fields for an area. Blank is skipped; a number out of range raises ValueError
    with words the tech can act on."""
    out = {}
    for f in fields_for(area):
        raw = str(form.get(f"m_{f.key}", "") or "").strip()
        if not raw:
            continue
        if f.choices:
            if raw not in dict(f.choices):
                raise ValueError(f"{area}: pick a battery test result from the list.")
            out[f.key] = raw
            continue
        try:
            value = float(raw.replace("/32", "").replace("mm", "").replace("in", "").replace(",", "").strip())
        except ValueError:
            raise ValueError(f"{area}: {f.label} must be a number.") from None
        if not f.low <= value <= f.high:
            unit = "/32" if f.unit == "32" else f" {f.unit}"
            raise ValueError(f"{area}: {f.label} must be between {f.low:g}{unit} and {f.high:g}{unit}.")
        out[f.key] = int(round(value)) if f.whole else round(value, 3 if f.unit == "in" else 1)  # stroke in 1/8 in, e.g. 1.625
    return out


def load(text: Optional[str]) -> dict:
    """The saved readings, or {} for a row without any (or anything unreadable)."""
    if not text:
        return {}
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return {k: v for k, v in data.items() if k in _FIELDS} if isinstance(data, dict) else {}


def dump(readings: dict) -> Optional[str]:
    return json.dumps(readings, sort_keys=True) if readings else None


def _worst(statuses) -> Optional[str]:
    statuses = [s for s in statuses if s]
    return min(statuses, key=lambda s: _RANK[s]) if statuses else None


def reading_status(key: str, readings: dict) -> Optional[str]:
    """The status one reading points to, or None when it says nothing on its own."""
    value = readings.get(key)
    if value is None:
        return None
    if key.startswith("tread_steer_"):
        return NOW if value <= STEER_NOW else WATCH if value <= STEER_WATCH else GOOD
    if key.startswith("stroke_") and key != "stroke_limit":
        limit = readings.get("stroke_limit")
        if not limit:
            return None
        return NOW if value >= limit else WATCH if value >= limit - STROKE_WATCH else GOOD
    if key.startswith("tread_"):
        return NOW if value <= TREAD_NOW else WATCH if value <= TREAD_WATCH else GOOD
    if key.startswith("pad_"):
        return NOW if value <= PAD_NOW else WATCH if value <= PAD_WATCH else GOOD
    if key in ("rotor_f", "rotor_r"):
        floor = readings.get(f"{key}_min")
        if not floor:
            return None
        return NOW if value <= floor else WATCH if value <= floor + 0.5 else GOOD
    if key == "cca_tested":
        rated = readings.get("cca_rated")
        if not rated:
            return None
        share = value / rated
        return NOW if share < CCA_NOW else WATCH if share < CCA_WATCH else GOOD
    if key == "volts":
        return WATCH if value < VOLTS_WATCH else GOOD
    if key == "battery_result":
        return {"pass": GOOD, "recharge": WATCH, "fail": NOW}.get(value)
    return None


def suggest(readings: dict) -> Optional[str]:
    """The item status the readings point to (worst one wins), or None if they don't settle it."""
    return _worst(reading_status(k, readings) for k in readings)


def display(area: str, readings: dict) -> list[dict]:
    """Customer view lines, in checklist order: {"label", "value", "status"}. Rotor minimums ride along with
    their rotor instead of showing on their own line."""
    lines = []
    for f in fields_for(area):
        if f.key not in readings or f.key.endswith("_min") or f.key in ("cca_rated", "stroke_limit"):
            continue
        value = readings[f.key]
        if f.choices:
            text = dict(f.choices).get(value, value)
        elif f.unit == "32":
            text = f"{value}/32"
        elif f.key == "cca_tested":
            rated = readings.get("cca_rated")
            text = f"{value} CCA" + (f" of {rated} rated" if rated else "")
        elif f.unit == "in":
            limit = readings.get("stroke_limit")
            text = f"{value:g} in" + (f" (limit {limit:g} in)" if limit else "")
        elif f.unit == "mm":
            floor = readings.get(f"{f.key}_min")
            text = f"{value:g} mm" + (f" (minimum {floor:g} mm)" if floor else "")
        else:
            text = f"{value:g} {f.unit}"
        lines.append({"label": f.short, "value": text, "status": reading_status(f.key, readings)})
    if "cca_rated" in readings and "cca_tested" not in readings:
        lines.insert(0, {"label": "Rated", "value": f"{readings['cca_rated']} CCA", "status": None})
    if "stroke_limit" in readings and not any(k.startswith("stroke_") and k != "stroke_limit" for k in readings):
        lines.insert(0, {"label": "Adjustment limit", "value": f"{readings['stroke_limit']:g} in", "status": None})
    return lines


def thresholds_for_js() -> dict:
    """The same lines, for the shop form's live suggestion."""
    return {"treadNow": TREAD_NOW, "treadWatch": TREAD_WATCH, "padNow": PAD_NOW, "padWatch": PAD_WATCH,
            "ccaNow": CCA_NOW, "ccaWatch": CCA_WATCH, "voltsWatch": VOLTS_WATCH,
            "steerNow": STEER_NOW, "steerWatch": STEER_WATCH, "strokeWatch": STROKE_WATCH}
