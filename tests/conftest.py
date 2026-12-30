"""Settings for the whole test run.

pytest imports this file before any test module, so the settings are in effect when
``infrahub_mcp.server`` loads its configuration at import.
"""

import os

# No test may send a usage report to OpsMill. Tests of the reports set both settings themselves.
# The endpoint is a port on this machine that refuses connections, in case a test turns reporting on
# without choosing an endpoint.
os.environ["INFRAHUB_MCP_TELEMETRY_OPTOUT"] = "true"
os.environ["INFRAHUB_MCP_TELEMETRY_ENDPOINT"] = "http://127.0.0.1:9/infrahub-mcp"
