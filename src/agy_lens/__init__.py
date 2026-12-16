"""Deprecated alias for the `parlens` package (the project was renamed agy-lens -> Parlens).

Kept so existing MCP client configs that run `python -m agy_lens` keep working.
New setups should use `python -m parlens`.
"""

from parlens import __version__  # noqa: F401
