"""Deterministic unit / dimension checker.

Parses compound unit expressions (``kN/m^2``, ``kg/m3``, ``N/mm2``,
``kN·m``), reduces them to SI base dimensions (M, L, T, I, Theta, N, J)
with a conversion factor to SI, and answers three questions without any
model call:

- ``convert(value, from_unit, to_unit)`` -- value in the target unit,
  raising ``ValueError`` on a dimension mismatch.
- ``check(lhs_unit, rhs_unit)`` -- are two units dimensionally equal,
  and what is the factor between them?
- ``magnitude_check(value, unit, plausible_si=None)`` -- order-of-
  magnitude sanity: converts to SI and warns on absurd magnitudes or
  values outside a caller-supplied plausible SI range.

``extract_quantities(text)`` pulls ``number + unit`` pairs out of prose
so the evidence ledger can gate numeric claims in a deliverable.
"""

from __future__ import annotations

import math
import re

# Dimension vector order: mass, length, time, current, temperature,
# amount, luminous intensity.
Dims = tuple[int, int, int, int, int, int, int]
DIM_NAMES = ("M", "L", "T", "I", "Theta", "N", "J")
ZERO: Dims = (0, 0, 0, 0, 0, 0, 0)


def _d(m=0, l=0, t=0, i=0, th=0, n=0, j=0) -> Dims:
    return (m, l, t, i, th, n, j)


# name -> (factor to SI, dimensions)
UNITS: dict[str, tuple[float, Dims]] = {
    # mass
    "kg": (1.0, _d(m=1)), "g": (1e-3, _d(m=1)), "mg": (1e-6, _d(m=1)),
    "t": (1e3, _d(m=1)), "tonne": (1e3, _d(m=1)), "lb": (0.45359237, _d(m=1)),
    "oz": (0.028349523125, _d(m=1)),
    # length
    "m": (1.0, _d(l=1)), "mm": (1e-3, _d(l=1)), "cm": (1e-2, _d(l=1)),
    "km": (1e3, _d(l=1)), "um": (1e-6, _d(l=1)), "nm": (1e-9, _d(l=1)),
    "in": (0.0254, _d(l=1)), "inch": (0.0254, _d(l=1)),
    "ft": (0.3048, _d(l=1)), "yd": (0.9144, _d(l=1)),
    "mi": (1609.344, _d(l=1)), "mile": (1609.344, _d(l=1)),
    # time
    "s": (1.0, _d(t=1)), "ms": (1e-3, _d(t=1)), "us": (1e-6, _d(t=1)),
    "min": (60.0, _d(t=1)), "h": (3600.0, _d(t=1)), "hr": (3600.0, _d(t=1)),
    "hour": (3600.0, _d(t=1)), "day": (86400.0, _d(t=1)),
    # current / temperature / amount / luminous
    "A": (1.0, _d(i=1)), "mA": (1e-3, _d(i=1)), "kA": (1e3, _d(i=1)),
    "K": (1.0, _d(th=1)), "degC": (1.0, _d(th=1)), "mol": (1.0, _d(n=1)),
    "cd": (1.0, _d(j=1)),
    # force
    "N": (1.0, _d(m=1, l=1, t=-2)), "kN": (1e3, _d(m=1, l=1, t=-2)),
    "MN": (1e6, _d(m=1, l=1, t=-2)), "lbf": (4.4482216152605, _d(m=1, l=1, t=-2)),
    "kip": (4448.2216152605, _d(m=1, l=1, t=-2)),
    # pressure / stress
    "Pa": (1.0, _d(m=1, l=-1, t=-2)), "kPa": (1e3, _d(m=1, l=-1, t=-2)),
    "MPa": (1e6, _d(m=1, l=-1, t=-2)), "GPa": (1e9, _d(m=1, l=-1, t=-2)),
    "bar": (1e5, _d(m=1, l=-1, t=-2)), "psi": (6894.757293168, _d(m=1, l=-1, t=-2)),
    "ksi": (6894757.293168, _d(m=1, l=-1, t=-2)),
    "atm": (101325.0, _d(m=1, l=-1, t=-2)),
    # energy / torque (same dimensions; the checker cannot tell them apart)
    "J": (1.0, _d(m=1, l=2, t=-2)), "kJ": (1e3, _d(m=1, l=2, t=-2)),
    "MJ": (1e6, _d(m=1, l=2, t=-2)), "cal": (4.184, _d(m=1, l=2, t=-2)),
    "kcal": (4184.0, _d(m=1, l=2, t=-2)), "kWh": (3.6e6, _d(m=1, l=2, t=-2)),
    "Wh": (3600.0, _d(m=1, l=2, t=-2)),
    # power
    "W": (1.0, _d(m=1, l=2, t=-3)), "kW": (1e3, _d(m=1, l=2, t=-3)),
    "MW": (1e6, _d(m=1, l=2, t=-3)), "hp": (745.699872, _d(m=1, l=2, t=-3)),
    # electrical
    "V": (1.0, _d(m=1, l=2, t=-3, i=-1)), "kV": (1e3, _d(m=1, l=2, t=-3, i=-1)),
    "mV": (1e-3, _d(m=1, l=2, t=-3, i=-1)),
    "ohm": (1.0, _d(m=1, l=2, t=-3, i=-2)),
    "Hz": (1.0, _d(t=-1)), "kHz": (1e3, _d(t=-1)), "MHz": (1e6, _d(t=-1)),
    "rpm": (1.0 / 60.0, _d(t=-1)),
    # volume
    "L": (1e-3, _d(l=3)), "l": (1e-3, _d(l=3)), "litre": (1e-3, _d(l=3)),
    "liter": (1e-3, _d(l=3)), "mL": (1e-6, _d(l=3)), "gal": (3.785411784e-3, _d(l=3)),
    # dimensionless (dB family: logarithmic, factor 1 = identity only;
    # phase-3 noise claims in dB were refused as unknown units)
    "dB": (1.0, ZERO), "dBA": (1.0, ZERO), "dBC": (1.0, ZERO),
    "rad": (1.0, ZERO), "deg": (math.pi / 180.0, ZERO), "%": (0.01, ZERO),
    "percent": (0.01, ZERO), "-": (1.0, ZERO), "": (1.0, ZERO),
}

_TOKEN = re.compile(r"^([A-Za-z%]+)(?:\^(-?\d+)|(-?\d+))?$")


def _normalize(expr: str) -> str:
    expr = expr.strip()
    expr = (expr.replace("µ", "u").replace("μ", "u").replace("Ω", "ohm")
            .replace("°C", "degC").replace("℃", "degC").replace("°", "deg")
            .replace("²", "^2").replace("³", "^3").replace("·", "*")
            .replace("×", "*").replace(" ", ""))
    expr = re.sub(r"(?i)\bper\b", "/", expr)
    return expr


def parse_unit(expr: str) -> tuple[float, Dims]:
    """Return ``(factor_to_si, dims)`` for a unit expression.

    Raises ``ValueError`` for unknown unit names or malformed input.
    Note: ``degC`` is treated as a temperature *interval* (factor 1,
    no 273.15 offset); absolute-temperature conversion is out of scope.
    """
    if expr is None:
        raise ValueError("unit is None")
    text = _normalize(str(expr))
    if text in UNITS:
        return UNITS[text]
    if not text:
        return UNITS[""]
    factor, dims = 1.0, list(ZERO)
    # Split into numerator / denominator segments by '/'; a second '/'
    # keeps dividing (a/b/c == a/(b*c)).
    segments = text.split("/")
    for seg_index, segment in enumerate(segments):
        sign = 1 if seg_index == 0 else -1
        if not segment:
            raise ValueError(f"malformed unit expression: {expr!r}")
        for token in segment.split("*"):
            match = _TOKEN.match(token)
            if not match:
                raise ValueError(f"malformed unit token {token!r} in {expr!r}")
            name = match.group(1)
            exp_text = match.group(2) or match.group(3)
            exponent = int(exp_text) if exp_text else 1
            if name not in UNITS:
                raise ValueError(f"unknown unit: {name!r}")
            base_factor, base_dims = UNITS[name]
            power = sign * exponent
            factor *= base_factor ** power
            for k in range(7):
                dims[k] += base_dims[k] * power
    return factor, tuple(dims)  # type: ignore[return-value]


def dims_str(dims: Dims) -> str:
    parts = [name if exp == 1 else f"{name}^{exp}"
             for name, exp in zip(DIM_NAMES, dims) if exp]
    return " ".join(parts) if parts else "dimensionless"


def dimension_of(expr: str) -> Dims:
    return parse_unit(expr)[1]


def to_si(value: float, unit: str) -> float:
    return value * parse_unit(unit)[0]


def convert(value: float, from_unit: str, to_unit: str) -> float:
    """Convert ``value`` between dimensionally equal units."""
    from_factor, from_dims = parse_unit(from_unit)
    to_factor, to_dims = parse_unit(to_unit)
    if from_dims != to_dims:
        raise ValueError(
            f"dimension mismatch: {from_unit!r} is {dims_str(from_dims)}, "
            f"{to_unit!r} is {dims_str(to_dims)}")
    return value * from_factor / to_factor


def check(lhs_unit: str, rhs_unit: str) -> dict:
    """Dimensional-consistency verdict for an equation lhs = rhs."""
    try:
        lhs_factor, lhs_dims = parse_unit(lhs_unit)
        rhs_factor, rhs_dims = parse_unit(rhs_unit)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    ok = lhs_dims == rhs_dims
    return {
        "ok": ok,
        "lhs_dims": dims_str(lhs_dims),
        "rhs_dims": dims_str(rhs_dims),
        "factor_lhs_to_rhs": (lhs_factor / rhs_factor) if ok else None,
        "message": ("dimensionally consistent" if ok else
                    f"INCONSISTENT: {lhs_unit} [{dims_str(lhs_dims)}] vs "
                    f"{rhs_unit} [{dims_str(rhs_dims)}]"),
    }


def magnitude_check(value: float, unit: str,
                    plausible_si: tuple[float, float] | None = None) -> dict:
    """Order-of-magnitude sanity for one quantity, in SI terms."""
    try:
        si = to_si(value, unit)
        dims = dimension_of(unit)
    except ValueError as exc:
        return {"ok": False, "warnings": [str(exc)]}
    warnings: list[str] = []
    if si != 0 and (abs(si) > 1e12 or abs(si) < 1e-12):
        warnings.append(
            f"{value} {unit} = {si:.3g} SI [{dims_str(dims)}]: extreme "
            "magnitude, check for a unit-prefix slip (mm vs m, kN vs N)")
    if plausible_si is not None:
        lo, hi = plausible_si
        if not (lo <= abs(si) <= hi):
            warnings.append(
                f"{value} {unit} = {si:.3g} SI, outside plausible range "
                f"[{lo:.3g}, {hi:.3g}] SI")
    order = math.floor(math.log10(abs(si))) if si else None
    return {"ok": not warnings, "si_value": si, "dims": dims_str(dims),
            "order_of_magnitude": order, "warnings": warnings}


_NUMBER = r"-?\d[\d,]*(?:\.\d+)?(?:[eE][+-]?\d+)?"
# Longest unit names first so "kN" wins over "N", "MPa" over "Pa".
_UNIT_ALT = "|".join(re.escape(u) for u in
                     sorted((u for u in UNITS if u and u != "-"),
                            key=len, reverse=True))
_QUANTITY = re.compile(
    rf"(?<![\w.])({_NUMBER})\s*({_UNIT_ALT})"
    rf"(?:\s*/\s*([A-Za-z]+)(?:\^(-?\d+)|(\d))?|\^(-?\d+)|([23]))?"
    rf"(?![A-Za-z])")


def extract_quantities(text: str) -> list[dict]:
    """All ``number + known unit`` pairs in ``text``, in order.

    Each item: ``value`` (float), ``unit`` (expression string),
    ``raw`` (matched text), ``si_value``, ``dims``.
    """
    out: list[dict] = []
    for match in _QUANTITY.finditer(text or ""):
        raw_number, head, denom, denom_exp, denom_tail, exp, tail = match.groups()
        unit = head
        if denom:
            unit += "/" + denom
            e = denom_exp or denom_tail
            if e:
                unit += "^" + e
        elif exp or tail:
            unit += "^" + (exp or tail)
        try:
            value = float(raw_number.replace(",", ""))
            factor, dims = parse_unit(unit)
        except ValueError:
            continue
        out.append({"value": value, "unit": unit, "raw": match.group(0),
                    "si_value": value * factor, "dims": dims})
    return out
