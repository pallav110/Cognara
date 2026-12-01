"""Schema-only extraction context when SOP/docs are absent."""

SCHEMA_ONLY_CHUNK = (
    "(No SOP / business document was provided. "
    "Infer only from the available schema columns listed below. "
    "Bind every proposal to real table.column names. "
    "Do not invent tables or columns that are not listed.)"
)

__all__ = ["SCHEMA_ONLY_CHUNK"]
