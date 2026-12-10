#!/bin/bash

# Entrypoint for the backend Flask API
# Used by docker to import environment variables into a docker container without baking them into the image.
# Used when runtime environment variables are not enough, for example, when a config file needs to be written.

# List of variables to substitute
ENV_VARS_TO_FILL='$BACKEND_HOST,$BACKEND_PORT'

# Substitute variables and save whole file to variable, sponge is not available to buffer.
SUBBED=`envsubst "$ENV_VARS_TO_FILL" < src/pywps.cfg`
# Overwrite original file.
echo "$SUBBED" > src/pywps.cfg

# Activate python virtual environment
source /venv/bin/activate
# Lagloire, 2026-12-10: no control socket. Gunicorn 25.1.0 starts a control-socket thread before
# it forks its worker; when that thread holds a lock at the fork, the worker hangs on its first log
# line ("Booting worker" never comes, the backend stays unhealthy). Seen on the twin three times in
# a night (py-spy: the worker stuck in Arbiter.spawn_worker -> logging StreamHandler.emit); a known
# 25.1.0 regression, whose workaround is --no-control-socket (the twin does not use gunicornc).
# Older gunicorns have no such option: it is only passed where it exists.
EXTRA_OPTIONS=""
if gunicorn --help 2>/dev/null | grep -q -- "--no-control-socket"; then
  EXTRA_OPTIONS="--no-control-socket"
fi
# Run production HTTP server with threads (gevent) with an extended timeout
gunicorn --bind 0.0.0.0:5000 --timeout 600 -k gevent $EXTRA_OPTIONS src.eddie_antartica.app:app


