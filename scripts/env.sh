#!/bin/sh
# Generate only local demo values. A persistent database needs the same password.
set -eu
umask 077
for name in DB_PASSWORD JWT_SECRET DJANGO_SECRET_KEY DEMO_ADMIN_PASSWORD DEMO_VIEWER_PASSWORD; do
    value=$(openssl rand -hex 32)
    printf '%s=%s\n' "$name" "$value"
done
