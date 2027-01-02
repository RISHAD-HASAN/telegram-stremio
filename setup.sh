#!/bin/sh
# Installs or updates Telegram Stremio with Docker:
#   sh -c "$(curl -fsSL https://raw.githubusercontent.com/RISHAD-HASAN/telegram-stremio/master/setup.sh)"
set -eu
image=ghcr.io/rishad-hasan/telegram-stremio
folder="${FOLDER:-$HOME/telegram-stremio}"
sudo=""
[ "$(id -u)" = 0 ] || sudo=sudo

if ! docker compose version >/dev/null 2>&1; then
    if [ "$(uname)" != Linux ]; then
        echo "Install Docker Desktop first, start it, and run this again: https://www.docker.com/products/docker-desktop"
        exit 1
    fi
    printf "Docker is needed. Install it now from https://get.docker.com? [Y/n] "
    read -r answer
    case "$answer" in [nN]*) exit 1 ;; esac
    curl -fsSL https://get.docker.com | $sudo sh
fi
docker="docker"
docker info >/dev/null 2>&1 || docker="$sudo docker"

mkdir -p "$folder"
cd "$folder"
curl -fsSL -o compose.yaml https://raw.githubusercontent.com/RISHAD-HASAN/telegram-stremio/master/compose.yaml
$docker pull "$image"
if [ ! -f config.env ]; then
    $docker run --rm -it -u "$(id -u):$(id -g)" -v "$folder:/setup" "$image" python /app/configure.py /setup docker
fi
$docker compose up -d

printf "Starting"
for _ in $(seq 60); do
    if curl -fs -o /dev/null http://127.0.0.1:8000/status; then
        address="$(sed -n 's/^BASE_URL=//p' config.env)"
        echo
        echo "It runs. Open ${address:-http://127.0.0.1:8000} and log in as admin."
        echo "Your settings are in $folder. To update, run this setup again."
        exit 0
    fi
    printf .
    sleep 1
done
echo
echo "It did not start. This is what it says:"
$docker compose logs --tail 20 telegram-stremio
exit 1
