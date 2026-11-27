#!/bin/sh
# Start script for the production image (see Dockerfile).
#
# The profiles folder is usually a bind mount from the host, which hides the image's
# own copy. The setup wizard and the scorer read the template profile from that folder,
# so it is copied in from the image on every start. Template updates then arrive with
# each new image, and the user's own profiles are never touched.
set -eu

app_dir="${APP_DIR:-/app}"
profiles_dir="${PROFILES_DIR:-$app_dir/profiles}"

mkdir -p "$profiles_dir" "${DATA_DIR:-$app_dir/data}" "$app_dir/reports" "$app_dir/logs"
rm -rf "$profiles_dir/example"
cp -R "$app_dir/defaults/profiles/example" "$profiles_dir/example"

exec "$@"
