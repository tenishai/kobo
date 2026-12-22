"""kobo's MCP tool modules (MCP server arc, Task 7 onward): `read.py`
carries the read-only tools; `write.py` carries the mutating ones -- see
each module's own docstring for its current tool count and roster, never
duplicated here where a later wave would have to remember to update both
places in lockstep. Each module exposes its own `register(offers, app)`,
which declares its functions as operations on a `kobo_api.mcp.offer.
Registry` -- `kobo_api.mcp.offer.install` calls both in turn, then adds the
operations declared on routes and puts the tools on the server. No
aggregator function lives here on purpose: two flat `register` calls are
already the whole wiring story, and a wrapper around them would only hide
which operations came from which module.
"""

from __future__ import annotations
