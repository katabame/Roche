#!/usr/bin/env bash
# Check the environment and prepare Roche. Safe to run again.
# Prints INSTALL OK, or INSTALL FAILED with the reason.
set -euo pipefail
DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
HOME_DIR="${ROCHE_HOME:-$HOME/.roche}"
CONN_DIR="$HOME/workspace/custom-connectors/custom.discord-bot"

fail() { echo "INSTALL FAILED: $*"; exit 1; }

command -v python3 >/dev/null || fail "python3 is not installed"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' \
    || fail "Python 3.12 or newer is needed (found $(python3 -V 2>&1))"
python3 -m compileall -q "$DIR/roche" >/dev/null || fail "the package does not compile"
chmod +x "$DIR/bin/roche" "$DIR/hooks/"*.sh

mkdir -p "$HOME_DIR"
chmod 700 "$HOME_DIR"

# Muse finds custom connectors in ~/workspace/custom-connectors/<id>/.
if [ "$(readlink -f "$CONN_DIR" 2>/dev/null || true)" != "$DIR" ]; then
    if [ -e "$CONN_DIR" ]; then
        echo "NOTE: $CONN_DIR exists and is not this package; leaving it alone"
    else
        mkdir -p "$(dirname "$CONN_DIR")"
        ln -s "$DIR" "$CONN_DIR"
        echo "linked $CONN_DIR -> $DIR"
    fi
fi

if [ "${1:-}" = "--test" ]; then
    (cd "$DIR/tests" && python3 -W ignore -m unittest -q test_core test_gateway test_attachments test_speed test_autostart test_network test_reactions test_presence test_trace test_update test_review test_features test_memory test_slash_config test_embeds test_persona test_news test_extras) \
        || fail "the self-test failed"
fi
echo "INSTALL OK: package $DIR, data $HOME_DIR"
