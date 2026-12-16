"""`python -m agy_lens` still works after the rename: it runs Parlens."""

from parlens.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
