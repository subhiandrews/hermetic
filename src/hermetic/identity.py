"""What names an identity, and the fixture that acts as one: shared by the run and the generator."""

from __future__ import annotations

import re

DEFAULT_IDENTITY = "default"  # what `--auth` gives, and what `hermetic_client` sends
FIXTURE = "hermetic_as"  # the fixture that gives a test another identity's client
# The names `--identity` takes. The access file also takes DEFAULT_IDENTITY, which it may list
# as allowed, and which no `--identity` can be called.
NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}\Z")
