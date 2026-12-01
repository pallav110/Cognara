#!/usr/bin/env sh
# Run from the repository root before `docker compose up` on a deployment host.
set -eu

config_path="deploy/rabbitmq/rabbitmq.conf"
if [ ! -f "$config_path" ]; then
  echo "ERROR: $config_path must be a regular file, not a directory or missing path." >&2
  exit 1
fi

if ! grep -Eq '^[[:space:]]*consumer_timeout[[:space:]]*=[[:space:]]*9000000[[:space:]]*$' "$config_path"; then
  echo "ERROR: $config_path must set consumer_timeout = 9000000." >&2
  exit 1
fi

echo "RabbitMQ configuration preflight passed: $config_path"
