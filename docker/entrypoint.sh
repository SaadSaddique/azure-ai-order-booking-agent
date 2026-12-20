#!/bin/sh
# Menu Agent container start-up: prepare the data folder, then start the app (CMD).
# /app/data is a link to /home/data: a volume locally, App Service's persistent /home on Azure.
set -eu

DATA=/home/data
mkdir -p "$DATA/vector_store" "$DATA/runtime-runs"

if [ ! -w "$DATA" ]; then
    echo "menu-agent: $DATA is not writable by $(id -un); sessions and orders could not be saved." >&2
    exit 1
fi

backend=$(printf '%s' "${MENU_AGENT_STORAGE_BACKEND:-}" | tr '[:upper:]' '[:lower:]')
if [ "$backend" = "sqlite" ] && [ ! -f "$DATA/local_catalogue_and_orders.db" ]; then
    echo "menu-agent: SQLite mode but no $DATA/local_catalogue_and_orders.db; a small seed catalogue will be used." >&2
fi

echo "menu-agent: data in $DATA, storage backend: ${backend:-fabric}"
exec "$@"
