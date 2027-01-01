#!/usr/bin/env bash
# HushCore launcher for macOS and Linux. It works when started from any folder.
#
# Usage: ./run.sh [options]
#   --rebuild   Rebuild the dashboard and the native engine even when they already exist.
#   --help      Show this help and exit.
#
# Without options: the dashboard is built when backend/static is missing or older than frontend, venv is created
# once (and again when its Python no longer runs), backend/requirements.lock is installed again only
# when it changes.
# The native audio engine is built with cargo only when no engine binary exists yet or the existing
# one is from before HQ AI was part of it, or with --rebuild. An engine in backend/bin takes precedence over a built one, so --rebuild renames it to
# hushcore-engine.old-N after a successful build. Without Rust the Python engine is used.
set -euo pipefail

ENGINE_NAME="hushcore-engine"
VENV_PY="venv/bin/python"

FLAG_REBUILD=0

usage() {
    cat <<'EOF'
Usage: ./run.sh [--rebuild] [--help]

  --rebuild   Rebuild the dashboard and the native engine even when they already exist.
  --help      Show this help and exit.
EOF
}

fail() {
    echo "[ERROR] $1" >&2
    exit 1
}

for arg in "$@"; do
    case "$arg" in
        -h|--help) usage; exit 0 ;;
        --rebuild) FLAG_REBUILD=1 ;;
        # Shortcuts made for older versions may still pass these.
        --ai|--no-ai) echo "HQ AI is part of the native engine now, so $arg is not needed any more." ;;
        *)
            echo "[ERROR] Unknown option: $arg" >&2
            echo 'Run "./run.sh --help" to see the available options.' >&2
            exit 1
            ;;
    esac
done

cd "$(dirname "$0")"

build_dashboard() {
    [ -f frontend/package.json ] || fail "The frontend folder was not found in $(pwd)."
    if ! command -v node >/dev/null 2>&1 || ! command -v npm >/dev/null 2>&1; then
        fail "Node.js 20.19 or newer is required to build the dashboard. Install it from https://nodejs.org/ (it is only needed to build the dashboard)."
    fi
    # The locked Vite requires ^20.19.0 || >=22.12.0 (Node 21 and 22.0-22.11 are not supported).
    if ! node -e "const [a,b]=process.versions.node.split('.').map(Number);process.exit((a===20&&b>=19)||(a===22&&b>=12)||a>22?0:1)"; then
        fail "Node.js 20.19+ or 22.12+ is required to build the dashboard (found $(node -v)). Install it from https://nodejs.org/ (it is only needed to build the dashboard)."
    fi

    cd frontend
    if [ ! -f package-lock.json ]; then
        echo "Installing frontend dependencies..."
        npm install || fail "npm install failed."
    # The stamp is written after a complete install, so an interrupted one or a new lock file is redone.
    elif ! cmp -s package-lock.json node_modules/.hushcore-lock 2>/dev/null; then
        echo "Installing frontend dependencies..."
        npm ci || fail "npm install failed."
        cp package-lock.json node_modules/.hushcore-lock
    fi
    echo "Compiling the dashboard with Vite..."
    npm run build || fail "Vite build failed."
    cd ..
}

# Runs it instead of looking for the file: venv breaks when the Python it was made from is removed,
# and an interrupted creation leaves one without pip.
venv_works() {
    "$VENV_PY" -c "import sys, pip; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1
}

engine_present() {
    [ -f "backend/bin/$ENGINE_NAME" ] || [ -f "engine/target/release/$ENGINE_NAME" ]
}

# Says what is wrong with the engine, if anything. One that has HQ AI ends without an error here, because its
# input is empty; an older one ends with 1, and any other status means that the system could not run it.
engine_problem() {
    local engine="engine/target/release/$ENGINE_NAME" status=0
    [ ! -f "backend/bin/$ENGINE_NAME" ] || engine="backend/bin/$ENGINE_NAME"
    [ -f "$engine" ] || return 0
    "$engine" denoise </dev/null >/dev/null 2>&1 || status=$?
    case "$status" in
        0) ;;
        1) echo "The native engine is from an older version without HQ AI." ;;
        *)
            echo "The native engine in $engine does not run on this system."
            if [ "$(uname -s)" = Darwin ]; then
                echo "macOS may have blocked it: allow it in System Settings > Privacy & Security, then start HushCore again."
            else
                echo "It needs PulseAudio's client library: sudo apt install libpulse0"
            fi
            ;;
    esac
}

# The backend prefers backend/bin, so an engine there would hide the one just built.
set_aside_old_engine() {
    [ -f "backend/bin/$ENGINE_NAME" ] || return 0
    local n=1
    while [ -e "backend/bin/$ENGINE_NAME.old-$n" ]; do
        n=$((n + 1))
    done
    if mv "backend/bin/$ENGINE_NAME" "backend/bin/$ENGINE_NAME.old-$n"; then
        echo "The engine that was in backend/bin is now $ENGINE_NAME.old-$n, so the new build is used."
    else
        echo "[WARNING] backend/bin/$ENGINE_NAME could not be renamed. It is still used instead of the new build."
    fi
}

echo "==================================================="
echo "            HUSHCORE VOICE INITIALIZER"
echo "==================================================="

# The backend uses "X | Y" annotations at runtime, which need Python 3.10 or newer.
if ! command -v python3 >/dev/null 2>&1 || ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)" >/dev/null 2>&1; then
    fail "Python 3.10 or newer is required and must be available as python3. On macOS use Homebrew (brew install python) or https://www.python.org/; on Debian or Ubuntu use sudo apt install python3 python3-venv."
fi

echo
echo "[1/3] Dashboard"
if [ "$FLAG_REBUILD" = 1 ] || [ ! -f backend/static/index.html ]; then
    build_dashboard
elif ! python3 scripts/dashboard_is_current.py; then
    echo "The dashboard in backend/static is older than its source."
    (build_dashboard) || echo "[WARNING] The dashboard could not be built again. The older one is used, which may not know every feature."
else
    echo "Already built in backend/static. Use --rebuild to build it again."
fi

echo
echo "[2/3] Python environment"
if ! venv_works; then
    if [ -d venv ]; then
        echo "The virtual environment in venv does not work, for example because its Python was removed."
        echo "Deleting and creating it again."
    fi
    echo "Creating virtual environment in venv..."
    python3 -m venv --clear venv || fail "Could not create the virtual environment in venv. On Debian or Ubuntu install python3-venv."
    "$VENV_PY" -m pip install --quiet --upgrade pip || echo "[WARNING] Could not upgrade pip. Continuing with the bundled version."
fi

# The lock holds the exact packages this version was tested with. They may have no build for a newer Python.
requirements=backend/requirements.lock
if ! "$VENV_PY" -c "import sys; sys.exit(0 if sys.version_info < (3, 16) else 1)"; then
    requirements=backend/requirements.txt
    echo "[WARNING] HushCore was tested with Python 3.10 to 3.15. The newest packages are used with this Python."
fi
# The stamp is a copy of that file kept inside venv, so pip runs only after a change.
if ! cmp -s "$requirements" venv/.deps-installed 2>/dev/null; then
    echo "Installing core dependencies..."
    "$VENV_PY" -m pip install --quiet -r "$requirements" || fail "Installing $requirements failed."
    cp "$requirements" venv/.deps-installed
fi

if ! "$VENV_PY" -c "import sounddevice" >/dev/null 2>&1; then
    echo "[WARNING] sounddevice cannot load PortAudio, which the Python engine needs."
    echo "          On Linux install it with: sudo apt install libportaudio2"
fi

echo
echo "Native audio engine (optional)"
old_engine=0
problem=$(engine_problem 2>/dev/null)
if [ -n "$problem" ]; then
    old_engine=1
    echo "$problem"
fi
if [ "$FLAG_REBUILD" = 1 ] || [ "$old_engine" = 1 ] || ! engine_present; then
    if command -v cargo >/dev/null 2>&1; then
        echo "Building the native engine with cargo (release)..."
        # The backend looks in engine/target, whatever CARGO_TARGET_DIR or a cargo config says.
        if cargo build --release --manifest-path engine/Cargo.toml --target-dir engine/target; then
            set_aside_old_engine
        else
            echo "[WARNING] Native engine build failed. HushCore uses an engine built earlier, or else the Python engine."
        fi
    elif engine_present; then
        echo "[WARNING] Rust (cargo) was not found, so the native engine was not rebuilt."
        [ "$old_engine" = 0 ] || echo "[WARNING] HQ AI needs a working, current engine. Fix it as described above, download it (see README.md), or install Rust from https://rustup.rs/."
    else
        echo "Rust (cargo) was not found, so the Python engine will be used, without HQ AI."
        echo "Install Rust from https://rustup.rs/ to enable the native engine. This is optional."
    fi
fi

echo
echo "[3/3] Starting HushCore backend..."
export HUSHCORE_PORT="${HUSHCORE_PORT:-8000}"
echo "Dashboard: http://127.0.0.1:${HUSHCORE_PORT} (set HUSHCORE_PORT to change the port)"
echo "==================================================="
if ! "$VENV_PY" backend/main.py; then
    fail "The backend stopped with an error. Check the log above."
fi
