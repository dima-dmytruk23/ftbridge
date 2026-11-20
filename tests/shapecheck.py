"""Compare a response with a type-only shape fixture: same keys, compatible types, at every level."""
from __future__ import annotations

import json
from pathlib import Path

SHAPES = Path(__file__).resolve().parent / "fixtures" / "shapes"


def kind(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    if isinstance(v, str):
        return "str"
    return type(v).__name__


def diff(shape, got, path: str = "") -> list:
    out: list = []
    if isinstance(shape, dict):
        if not isinstance(got, dict):
            return [f"{path}: expected an object, got {kind(got)}"]
        if set(shape) == {"*"}:                      # object with data-dependent keys
            for k, v in got.items():
                if shape["*"] != "null":
                    out += diff(shape["*"], v, f"{path}.{k}")
            return out
        out += [f"{path}.{k}: missing" for k in shape.keys() - got.keys()]
        out += [f"{path}.{k}: not in freqtrade's response" for k in got.keys() - shape.keys()]
        for k in shape.keys() & got.keys():
            out += diff(shape[k], got[k], f"{path}.{k}")
    elif isinstance(shape, list):
        if not isinstance(got, list):
            return [f"{path}: expected a list, got {kind(got)}"]
        if shape and got:
            out += diff(shape[0], got[0], f"{path}[0]")
    elif shape != "null" and got is not None and kind(got) != shape:
        out.append(f"{path}: {shape} expected, got {kind(got)}")
    return out


def load(name: str):
    return json.loads((SHAPES / f"{name}.json").read_text())
