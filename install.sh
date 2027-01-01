#!/bin/sh
# Installs Parlens on macOS and Linux. You don't need Python for it.
#
#   curl -LsSf https://raw.githubusercontent.com/abdullah-enes-ceylan/parlens/main/install.sh | sh
#
# 1. It says what it will do, and asks.
# 2. It installs uv (https://docs.astral.sh/uv), a tool that installs Python programs, unless you have it.
# 3. uv installs Parlens, with a Python of its own that nothing else uses.
# 4. `parlens init` asks which folders and apps you want to use.
#
# It needs no administrator rights. With PARLENS_YES=1 it doesn't ask, and leaves out step 4.
# Other ways to install: https://github.com/abdullah-enes-ceylan/parlens#quick-start

set -eu

fail() {
    printf '\nParlens was not installed: %s\n' "$1" >&2
    printf 'Other ways: https://github.com/abdullah-enes-ceylan/parlens#quick-start\n' >&2
    exit 1
}

# This script comes through a pipe, so questions have to go to the terminal itself.
has_terminal() {
    (: < /dev/tty) 2> /dev/null
}

get_uv() {
    file=$(mktemp) || fail "no temporary file can be made."
    trap 'rm -f "$file"' EXIT
    url=https://astral.sh/uv/install.sh
    if command -v curl > /dev/null; then
        curl --proto '=https' --tlsv1.2 -LsSf "$url" -o "$file" || fail "$url could not be loaded."
    elif command -v wget > /dev/null; then
        wget -qO "$file" "$url" || fail "$url could not be loaded."
    else
        fail "curl is missing."
    fi
    UV_INSTALL_DIR=$uv_dir sh "$file" || fail "uv could not be installed."
}

# Not from the current folder, which could have a parlens.py of its own. On a Mac without the
# developer tools the system's python3 only opens a window that offers them.
pip_parlens() {
    if [ "$(command -v python3)" = /usr/bin/python3 ] && command -v xcode-select > /dev/null; then
        xcode-select -p > /dev/null 2>&1 || return 1
    fi
    (cd / && python3 -m parlens --version) 2> /dev/null
}

main() {
    [ -z "${SUDO_USER:-}" ] || fail "please run it without sudo."
    uv_dir=${UV_INSTALL_DIR:-$HOME/.local/bin}

    for there in "$(command -v parlens || true)" "$HOME/.local/bin/parlens" "$HOME/.parlens-venv/bin/parlens"; do
        if [ -n "$there" ] && [ -e "$there" ]; then
            echo "You already have Parlens: $("$there" --version 2> /dev/null || echo "but it doesn't start") ($there)"
            echo "To update it, run: $there update"
            return
        fi
    done
    if there=$(pip_parlens); then
        echo "You already have Parlens: $there. To update it, run: python3 -m parlens update"
        return
    fi

    uv=$(command -v uv || true)
    [ -n "$uv" ] || [ ! -x "$uv_dir/uv" ] || uv=$uv_dir/uv

    echo "This installs Parlens for your user account:"
    [ -n "$uv" ] || echo "  - uv, which installs Python programs, to $uv_dir"
    echo "  - Parlens, with a Python of its own"
    echo "Then it asks which folders and apps you want to use."
    if [ -z "${PARLENS_YES:-}" ]; then
        has_terminal || fail "there is no terminal to ask in. To install without questions, set PARLENS_YES=1."
        printf 'Go on? [Y/n]: ' > /dev/tty
        read -r answer < /dev/tty || answer=n
        case $answer in [nN]*) echo "Nothing was changed."; return ;; esac
    fi

    if [ -z "$uv" ]; then
        get_uv
        uv=$uv_dir/uv
    fi
    # Not the Python of the system: it can be too old, and it can change or go away.
    UV_PYTHON_PREFERENCE=only-managed "$uv" tool install --python 3.13 parlens || fail "uv reported an error, see above."
    bin=$("$uv" tool dir --bin) || fail "your uv is too old. Update it: uv self update"
    parlens=$bin/parlens
    "$parlens" --version || fail "$parlens doesn't start."

    new_terminal=
    case ":$PATH:" in
        *":$bin:"*) ;;
        *)
            new_terminal=1
            [ -n "${UV_NO_MODIFY_PATH:-}" ] || "$uv" tool update-shell > /dev/null 2>&1 || echo "Please add this folder to your PATH: $bin"
            PATH=$bin:$PATH
            export PATH
            ;;
    esac

    if [ -n "${PARLENS_YES:-}" ]; then
        echo "Parlens is installed. Next: parlens init"
    elif [ -e "${PARLENS_CONFIG:-$HOME/.parlens/config.json}" ]; then
        echo "Parlens is installed. It uses your settings from before."
    else
        echo
        "$parlens" init < /dev/tty || echo "Parlens is installed, but not set up yet. Later: parlens init"
    fi
    [ -z "$new_terminal" ] || echo "If \`parlens\` is not found, open a new terminal."
}

main "$@"
