#!/bin/sh
# Executed INSIDE jobs; GNU date is supplied by the Debian base on every host OS.
set -eu
python /app/docker/fixture-history.py
python -m gridcast train --source synthetic
python -m gridcast batch --fixtures --source synthetic
python -m gridcast batch --fixtures --source synthetic
