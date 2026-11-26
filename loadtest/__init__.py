# Standalone HTTP concurrency and load-test harness; it touches the system under test only through public pages and JSON endpoints.
"""Black-box HTTP test harness for the Hero Hotel project.

The package talks to a running Flask instance over HTTP. It never imports the
application except in :mod:`loadtest.serve_app`, which is only a local server
launcher with a larger database pool for the load runs.
"""
