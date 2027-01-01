"""Map printer tool materials to OrcaSlicer filament presets for AMS-style sync."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import cast

from .jsonview import JsonObj, obj, text
from .model import ToolState


@dataclass
class FilamentPreset:
    name: str
    filament_id: str = ""
    vendor: str = ""
    type: str = ""
    compatible: bool = True


class FilamentIdResolver:
    """filament_id of a preset, read from its JSON and its inherits chain (Orca's Python API does not expose it).

    System presets inherit by name inside their vendor folder; user presets name a system parent.
    """

    def __init__(self, system_dir: str) -> None:
        self.system_dir = system_dir
        self._by_name: dict[str, str] | None = None
        self._cache: dict[str, str] = {}

    def _index(self) -> dict[str, str]:
        if self._by_name is None:
            self._by_name = {}
            try:
                vendors = os.listdir(self.system_dir)
            except OSError:
                vendors = []
            for vendor in vendors:
                folder = os.path.join(self.system_dir, vendor, "filament")
                try:
                    names = os.listdir(folder)
                except OSError:
                    continue
                for file in names:
                    if file.endswith(".json"):
                        self._by_name.setdefault(file[:-5], os.path.join(folder, file))
        return self._by_name

    @staticmethod
    def _read(path: str) -> JsonObj:
        try:
            with open(path, encoding="utf-8") as f:
                return obj(json.load(f))
        except (OSError, ValueError):
            return {}

    def resolve(self, preset_file: str) -> str:
        if preset_file in self._cache:
            return self._cache[preset_file]
        path, result = preset_file, ""
        seen: set[str] = set()
        while path and path not in seen:
            seen.add(path)
            data = self._read(path)
            if data.get("filament_id"):
                result = str(data["filament_id"])
                break
            parent: object = data.get("inherits")
            if isinstance(parent, list):
                items = cast(list[object], parent)
                parent = items[0] if items else ""
            # A sibling in the same folder first (system chains), then any vendor (user presets).
            sibling = os.path.join(os.path.dirname(path), f"{parent}.json") if parent else ""
            if sibling and os.path.isfile(sibling):
                path = sibling
            else:
                key = parent or ""
                path = self._index().get(key, "") if isinstance(key, str) else ""
        self._cache[preset_file] = result
        return result


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def match_preset(tool: ToolState, presets: Iterable[FilamentPreset]) -> FilamentPreset | None:
    """Best compatible preset: exact vendor+name, then vendor+type, then Generic <type>, then any of the type."""
    if not tool.is_loaded or not tool.material:
        return None
    material = _norm(tool.material)
    candidates = [p for p in presets if p.compatible and _norm(p.type) == material]
    if not candidates:
        return None
    vendor = _norm(tool.vendor)
    name = _norm(tool.name)

    def score(p: FilamentPreset) -> tuple[bool, bool, bool, int]:
        base = _norm(p.name.split("@", 1)[0])
        return (
            bool(vendor and name and vendor in base and name in base),
            bool(vendor and (_norm(p.vendor) == vendor or vendor in base)),
            base.startswith("generic"),
            -len(base),
        )

    return max(candidates, key=score)


def pick_connect_material(nodes: list[JsonObj], vendor: str, name: str, material_type: str, color: str = "") -> JsonObj | None:
    """Best Connect material-database entry for an Orca filament: same type, then vendor, name words and colour."""
    want_type = _norm(material_type)
    want_vendor = _norm(vendor)
    want_words = set(_norm(name).split()) - set(want_vendor.split()) - {want_type}
    want_color = (color or "").lstrip("#").upper()[:6]

    def score(node: JsonObj) -> tuple[bool, bool, int, bool, int]:
        m = obj(node, "material")
        brand = _norm(obj(m, "brand").get("name") or "")
        words = set(_norm(m.get("name") or "").split())
        return (
            _norm(m.get("abbreviation") or "") == want_type,
            bool(brand) and (brand == want_vendor or brand in want_words),
            len(want_words & (words | {brand})),
            bool(want_color) and (obj(m, "primaryColor").get("colorRgba") or "").lstrip("#").upper()[:6] == want_color,
            -len(words - want_words),
        )

    candidates = [n for n in nodes if _norm(obj(n, "material").get("abbreviation") or "") == want_type]
    return max(candidates, key=score) if candidates else None


def pick_local_material(nodes: list[JsonObj], vendor: str, name: str, material_type: str, color: str = "") -> JsonObj | None:
    """Match an exact local catalogue material without guessing between colour variants."""
    brand = _norm(vendor)
    desired = _norm(name)
    if brand and desired.startswith(brand + " "):
        desired = desired[len(brand) + 1 :]
    wanted_color = color.lstrip("#").upper()[:6]
    matches: list[JsonObj] = []
    for node in nodes:
        material = obj(node, "material")
        candidate_brand = _norm(text(obj(material, "brand"), "name"))
        candidate_name = _norm(text(material, "name"))
        if candidate_brand and candidate_name.startswith(candidate_brand + " "):
            candidate_name = candidate_name[len(candidate_brand) + 1 :]
        if (
            candidate_name != desired
            or _norm(text(material, "abbreviation")) != _norm(material_type)
            or (brand and brand != "generic" and candidate_brand != brand)
        ):
            continue
        candidate_color = text(obj(material, "primaryColor"), "colorRgba").lstrip("#").upper()[:6]
        if wanted_color and candidate_color != wanted_color:
            continue
        matches.append(node)
    return matches[0] if len(matches) == 1 else None


def tray_info_idx(tool: ToolState, preset: FilamentPreset | None) -> str:
    # Orca falls back to "Generic <type>" for an unknown non-empty id; never use a 'P'-prefixed id (Bambu-only).
    if preset and preset.filament_id:
        return preset.filament_id
    return f"PRUSA-{tool.material or 'UNKNOWN'}"
