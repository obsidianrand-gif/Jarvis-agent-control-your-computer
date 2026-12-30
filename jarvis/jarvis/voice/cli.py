"""Allow ``python -m jarvis.voice.cli`` as an alternative to ``jarvis-voice``."""

from jarvis.cli import main

__all__ = ["main"]


if __name__ == "__main__":
    raise SystemExit(main())
