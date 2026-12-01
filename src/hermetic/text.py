"""Text that came from outside, made safe to print."""

from __future__ import annotations


def printable(text: str) -> str:
    """`text` with every character a terminal would act on written as its escape.

    A spec, a compose file, a service's log and a tool's error are all text someone else chose,
    and a control sequence in any of them could redraw or rename the terminal it is shown on.
    One rule for all of them, so none is escaped differently.
    """
    return "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode("ascii") for c in text
    )
