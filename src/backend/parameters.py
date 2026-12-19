"""Step-local BatchML assignments and the supported MTP 1.x scalar profile."""

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import math
import re
import struct

from asyncua import ua

from .mtp_models import Instance
from .mtp_units import getUnit


# Type comes from the assembly behind RefID, never from a channel's generic default.
TYPES = {
    "DIntServParam": ("DINT", ua.VariantType.Int32),
    "AnaServParam": ("REAL", ua.VariantType.Float),
    "BinServParam": ("BOOL", ua.VariantType.Boolean),
}
_INTEGER_BITS = {"integer": None, "short": 16, "int": 32, "long": 64}
_DECIMAL = r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)"
_UNITS = {
    "sekunde": "second", "liter pro stunde": "liter per hour",
    "grad celsius": "degree celsius", "prozent": "percent",
}


def assembly_of(parameter):
    if parameter.parameter_type != "ProcedureParameter":
        raise ValueError(f"{parameter.name}: not a ProcedureParameter ({parameter.parameter_type})")
    assembly = parameter.parameter_class or (parameter.data_assembly_path or "").rsplit("/", 1)[-1]
    if assembly not in TYPES:
        raise ValueError(f"{parameter.name}: unsupported parameter assembly {assembly!r}")
    return assembly


def binary32(number):
    try:
        result = struct.unpack("!f", struct.pack("!f", number))[0]
    except (OverflowError, struct.error) as exc:
        raise ValueError("outside REAL range") from exc
    if not math.isfinite(result) or (number and not result):
        raise ValueError("non-finite REAL or underflow")
    return result


def convert(raw, dtype, target):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("missing or invalid ValueString")
    text = raw.strip()
    if dtype == "boolean" and target == "BOOL":
        if text not in ("true", "false", "1", "0"):
            raise ValueError("invalid boolean")
        return text in ("true", "1")
    if dtype in _INTEGER_BITS and target in ("DINT", "REAL"):
        if not re.fullmatch(r"[+-]?[0-9]+", text):
            raise ValueError("invalid integer")
        value = int(text)
        bits = _INTEGER_BITS[dtype]
        if bits and not -(2 ** (bits - 1)) <= value < 2 ** (bits - 1):
            raise ValueError(f"outside {dtype} range")
        if target == "DINT":
            if not -(2**31) <= value < 2**31:
                raise ValueError("outside DINT range")
            return value
        result = binary32(value)
        if result != value:
            raise ValueError("integer not exactly representable as REAL")
        return result
    if dtype in ("decimal", "float", "double") and target == "REAL":
        pattern = _DECIMAL if dtype == "decimal" else _DECIMAL + r"(?:[eE][+-]?[0-9]+)?"
        if not re.fullmatch(pattern, text):
            raise ValueError(f"invalid {dtype}")
        try:
            return binary32(Decimal(text))
        except InvalidOperation as exc:
            raise ValueError("invalid REAL exponent") from exc
    raise ValueError(f"unsupported conversion {dtype!r} to {target}")


def check_scalar(value, variant):
    if variant == ua.VariantType.Boolean:
        valid = type(value) is bool
    elif variant == ua.VariantType.Float:
        valid = type(value) is float and math.isfinite(value) and binary32(value) == value
    else:
        bits = 32 if variant == ua.VariantType.Int32 else 16
        valid = type(value) is int and -(2 ** (bits - 1)) <= value < 2 ** (bits - 1)
    if not valid:
        raise ValueError(f"invalid {variant.name} scalar {value!r}")
    return value


def check_bounds(value, minimum, maximum):
    for key, bound in (("VMin", minimum), ("VMax", maximum)):
        if bound is None:
            continue
        if type(bound) not in (int, float) or not math.isfinite(bound):
            raise ValueError(f"invalid {key}={bound!r}")
        if type(value) is float:
            bound = binary32(bound)
        elif int(bound) != bound or not -(2**31) <= bound < 2**31:
            raise ValueError(f"invalid DINT {key}={bound}")
        if (key == "VMin" and value < bound) or (key == "VMax" and value > bound):
            raise ValueError(f"{value} violates {key}={bound}")


def check_unit(unit, name, code):
    if code is not None:
        name = getUnit(code)
        if name is None and code != 0:
            raise ValueError(f"unknown VUnit={code}")
    if name is None and code is None:
        return  # No declared unit. A linked VUnit is checked online.
    key = unit.strip().casefold()
    if _UNITS.get(key, key) != (name or "").casefold():
        raise ValueError(f"unit {unit!r} incompatible with VUnit={code} ({name!r})")


@dataclass(frozen=True)
class ParameterAssignment:
    recipe_parameter_id: str
    step_id: str
    parameter: Instance
    raw: str
    dtype: str
    unit: str
    assembly: str
    value: int | float | bool

    @property
    def mtp_type(self):
        return TYPES[self.assembly][0]

    def __iter__(self):
        # Preserve the existing (instance, configured ValueString) view.
        return iter((self.parameter, self.raw))


def assign(procedure, element):
    assignments = []
    used = set()
    for recipe in element.getParameter():
        step = element.getId()
        key = (recipe.id or "").rsplit(":", 1)[-1]
        candidates = procedure.params if procedure else ()
        matches = [p for p in candidates if key and key in (p.id, p.element_id)]
        context = (f"Step {step!r}, parameter {recipe.id!r}, "
                   f"ValueString={recipe.value!r}, DataType={recipe.dtype!r}")
        if len(matches) != 1:
            raise ValueError(f"{context}: expected one ProcedureParameter, found {len(matches)}")
        parameter, = matches
        if parameter.id in used:
            raise ValueError(f"{context}: duplicate assignment for {parameter.id}")
        used.add(parameter.id)
        try:
            assembly = assembly_of(parameter)
            target, _ = TYPES[assembly]
            context += f", {parameter.name} ({parameter.id}), expected {assembly}/{target}"
            value = convert(recipe.value, recipe.dtype, target)
            if parameter.invalid_limits:
                raise ValueError(f"invalid AML metadata: {sorted(parameter.invalid_limits)}")
            if target == "BOOL":
                if recipe.unit.strip():
                    raise ValueError("boolean requires an empty unit")
            else:
                check_bounds(value, parameter.min, parameter.max)
                check_unit(recipe.unit, parameter.unit, parameter.unitval)
        except ValueError as exc:
            raise ValueError(f"{context}: {exc}") from exc
        assignments.append(ParameterAssignment(recipe.id, step, parameter, recipe.value,
                                               recipe.dtype, recipe.unit, assembly, value))
    return assignments
