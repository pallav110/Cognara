"""HyperLogLog distinct counting for field fingerprints (Metabase parity).

Metabase uses Apache DataSketches HLL with ``lg_k=16`` and pre-hashes values with
MurmurHash2 (strings/bytes) or Clojure ``hash`` before ``HllSketch.update(long)``.
Python ``datasketches`` hashes internally (MurmurHash3) when calling ``update`` on
raw ``str``/``int``/``float`` values, so sketch bytes are not cross-language
compatible. Distinct-count *estimates* on the same sampled values should match within
HLL tolerance; exact small-cardinality parity is preserved via ``lg_k=16``.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from datasketches import hll_sketch

from metakb.constants import HLL_LG_K

# Cross-language hash deviation: Metabase JVM MurmurHash2/Clojure hash vs Python
# datasketches MurmurHash3. Affects serialized sketch bytes only, not aggregate
# distinct-count estimates computed entirely in Python.
CROSS_LANGUAGE_SKETCH_COMPATIBLE = False

def canonical_distinct_key(value: Any) -> tuple[str, Any] | None:
    """Type-tagged key for distinct counting before HLL insertion."""
    if value is None:
        return None
    if isinstance(value, str):
        return ("str", value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ("bytes", bytes(value))
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int) and not isinstance(value, bool):
        return ("int", value)
    if isinstance(value, float):
        if math.isnan(value):
            return ("float", "nan")
        if math.isinf(value):
            return ("float", "inf" if value > 0 else "-inf")
        return ("float", value)
    if isinstance(value, Decimal):
        return ("decimal", str(value))
    if isinstance(value, (datetime, date)):
        return ("datetime", value.isoformat())
    return ("repr", repr(value))


def _sketch_datum(key: tuple[str, Any]) -> str | int | float:
    """Encode a canonical distinct key for datasketches ``update``."""
    tag, payload = key
    if tag == "str":
        return payload
    if tag == "int":
        return payload
    if tag == "float":
        return payload if isinstance(payload, str) else float(payload)
    if tag == "bytes":
        return f"bytes\x00{payload.hex()}"
    return f"{tag}\x00{payload}"


def create_hll_sketch(lg_k: int = HLL_LG_K) -> hll_sketch:
    """Create an empty HLL sketch (Metabase uses ``lg_k=16``)."""
    return hll_sketch(lg_k=lg_k)


def update_hll_sketch(sketch: hll_sketch, value: Any) -> None:
    """Add one sampled value to the sketch. ``None`` is excluded (nil% is separate)."""
    key = canonical_distinct_key(value)
    if key is None:
        return

    sketch.update(_sketch_datum(key))


def hll_distinct_count(sketch: hll_sketch) -> int:
    """Return rounded distinct-count estimate (Metabase uses ``Math.round``)."""
    return round(sketch.get_estimate())
