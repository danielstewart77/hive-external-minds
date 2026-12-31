#!/usr/bin/env bash
# hive-edge-minds setup — scaffold a mind and emit its installer.
#
# Interactive by default; every answer can be provided as a flag for
# unattended runs:
#
#   ./setup.sh --name atlas --owner alex --profile standard --role operator \
#              --deployment systemd --harness claude_cli --provider anthropic \
#              --surfaces telegram --port 8421 --key <the mind's one key>
#
# --key is the mind's one key: the single value the person pasted into the
# hive console when the mind was made. It is written once to a file of its own
# (mode 0600, in ~/.config/hive-edge-minds/<name>/key, named by MIND_KEY_FILE in
# .env) and never printed; inference, the gateway, memory, tools, the surfaces
# and the hooks all read it from there, and a replaced key is placed in that file
# by hand with no restart. Left out, it is asked for
# without echo (an unattended run with no terminal skips it, and says so).
# A flag is visible in the process list while setup runs; type it at the
# prompt on a shared machine. Running setup again leaves a key file already
# there alone.
#
# --owner is the user the mind belongs to (their hive console username). It
# is required: comms refuses to register a mind it has never seen that names
# no owner.
#
# Harness and provider are orthogonal: a harness runs against any provider
# its CLI speaks. The harness picks the CLI new conversations start on
# (claude, codex or dsh — the mind server runs all three, and a conversation
# can switch between them); the provider picks where its inference goes
# (anthropic, openai, or ollama).
#
# What it does:
#   1. Scaffolds minds/<name>/ (runtime.yaml) and souls/<name>.md. The
#      harness adapters run from mind_templates/ as they are.
#   2. Creates .env from .env.example (if absent) and stamps
#      MIND_NAME / MIND_ID / MIND_SERVER_PORT.
#   3. Emits the installer for the chosen deployment into deploy/:
#      systemd unit, docker-compose.yml, or a Windows scheduled-task
#      PowerShell installer.
#
# It never runs sudo and never starts anything — it prints the install
# commands and leaves the moment to you.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

NAME="" OWNER="" PROFILE="" ROLE="" DEPLOYMENT="" HARNESS="" PROVIDER="" SURFACES="" PORT="" KEY=""

# The rotation threshold a newly scaffolded mind starts with: the percentage
# of its conversation model's context window at which a conversation is
# handed over. A runtime.yaml with no line means 100, which is no early
# rotation at all, so a new mind is always written one. Daniel, 2026-11-17:
# thirty "for now" - this is the script's one copy of the figure, assigned
# here and never taken from the environment, because anything but a bare
# whole number from 1 to 100 turns rotation off. The others, which change
# with it: the line in minds/example/runtime.yaml here and in hive-mind, the
# constant of the same name in the console (hive, src/configuration_data.py)
# and in the hive installer (hive-mind, installer/steps.py), and the
# create-mind and add-mind skills in the hivemind plugin. Two documents show
# the line as well: README.md here and docs/multi-mind-architecture.md in
# hive-mind.
NEW_MIND_ROTATION_THRESHOLD_PERCENT=30

usage() {
    sed -n '2,/^$/p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

while [ $# -gt 0 ]; do
    case "$1" in
        --name)       NAME="$2"; shift 2 ;;
        --owner)      OWNER="$2"; shift 2 ;;
        --profile)    PROFILE="$2"; shift 2 ;;
        --role)       ROLE="$2"; shift 2 ;;
        --deployment) DEPLOYMENT="$2"; shift 2 ;;
        --harness)    HARNESS="$2"; shift 2 ;;
        --provider)   PROVIDER="$2"; shift 2 ;;
        --surfaces)   SURFACES="$2"; shift 2 ;;
        --port)       PORT="$2"; shift 2 ;;
        --key)        [ $# -ge 2 ] || { echo "--key needs a value" >&2; exit 1; }; KEY="$2"; shift 2 ;;
        -h|--help)    usage ;;
        *) echo "Unknown flag: $1" >&2; usage 1 ;;
    esac
done

ask() { # ask VAR "prompt" "default"
    local var="$1" prompt="$2" default="$3" answer=""
    if [ -z "${!var}" ]; then
        # An unattended run has no stdin to read: `read` fails, and under
        # `set -e` that would abort the script instead of taking the default.
        read -r -p "$prompt [$default]: " answer || answer=""
        printf -v "$var" '%s' "${answer:-$default}"
    fi
}

ask NAME       "Mind name (lowercase, [a-z0-9_-])" "example"
ask OWNER      "Owner (the hive console username this mind belongs to)" ""
ask PROFILE    "Profile: standard or sentinel" "standard"
ask ROLE       "Role: operator (full host access) or sandboxed" "sandboxed"
ask DEPLOYMENT "Deployment: systemd, container, or windows-task" "systemd"
ask HARNESS    "Default harness: claude_cli, codex_cli or dsh_cli" "claude_cli"
ask PROVIDER   "Provider: anthropic, openai, or ollama" \
               "$([ "$HARNESS" = codex_cli ] && echo openai || echo anthropic)"
ask SURFACES   "Surfaces (comma-separated: telegram,discord — or none)" "telegram"
ask PORT       "Mind server port" "8421"

case "$NAME" in
    (*[!a-z0-9_-]*|"") echo "Invalid name: '$NAME' (want [a-z0-9_-]+)" >&2; exit 1 ;;
esac
# Every mind has exactly one owner. Comms refuses a first registration that
# names none, so a scaffold without one is a mind that can never register.
OWNER="$(printf '%s' "$OWNER" | tr '[:upper:]' '[:lower:]')"
case "$OWNER" in
    "") echo "An owner is required (--owner <username>): comms refuses a mind with none" >&2
        exit 1 ;;
    (*[!a-z0-9._@-]*) echo "Invalid owner: '$OWNER'" >&2; exit 1 ;;
esac
case "$PROFILE" in
    standard|sentinel) ;;
    *) echo "Invalid profile: '$PROFILE'" >&2; exit 1 ;;
esac
# `satellite` is the Hive console's word for the same posture. Accept it so a
# command copied from the console installs, but write `sandboxed` — one
# spelling reaches runtime.yaml.
[ "$ROLE" = "satellite" ] && ROLE="sandboxed"
case "$ROLE" in
    operator|sandboxed) ;;
    *) echo "Invalid role: '$ROLE'" >&2; exit 1 ;;
esac
case "$DEPLOYMENT" in
    systemd|container|windows-task) ;;
    *) echo "Invalid deployment: '$DEPLOYMENT'" >&2; exit 1 ;;
esac
case "$HARNESS" in
    claude_cli|codex_cli|dsh_cli) ;;
    *) echo "Unknown harness: '$HARNESS' (want claude_cli, codex_cli or dsh_cli)" >&2
       exit 1 ;;
esac
case "$PROVIDER" in
    anthropic|openai|ollama) ;;
    *) echo "Invalid provider: '$PROVIDER' (want anthropic, openai, or ollama)" >&2
       exit 1 ;;
esac
# Each CLI speaks one first-party dialect; ollama is the shared alternative.
# dsh speaks to the inference proxy only, which serves every provider.
case "$HARNESS:$PROVIDER" in
    claude_cli:openai)
        echo "claude_cli cannot use the openai provider (want anthropic or ollama)" >&2
        exit 1 ;;
    codex_cli:anthropic)
        echo "codex_cli cannot use the anthropic provider (want openai or ollama)" >&2
        exit 1 ;;
esac
case "$PORT" in
    (*[!0-9]*|"") echo "Invalid port: '$PORT'" >&2; exit 1 ;;
esac

# A starting model the chosen provider can actually serve. Swap it in
# runtime.yaml (and config.yaml) once the mind is up — nothing here is pinned.
case "$PROVIDER" in
    anthropic) DEFAULT_MODEL="claude-sonnet-5" ;;
    openai)    DEFAULT_MODEL="gpt-5.4" ;;
    ollama)    DEFAULT_MODEL="qwen3:8b" ;;
esac

# The browser terminal runs every harness's CLI inside tmux — a systemd mind
# without it fails at the worst place: the moment a tile opens.
if [ "$DEPLOYMENT" = "systemd" ] && ! command -v tmux >/dev/null 2>&1; then
    echo "tmux is required for the browser terminal (apt install tmux)" >&2
    exit 1
fi

# An existing .env MIND_ID is this mind's identity — every memory write in
# the hive carries it. Reuse it; minting a second one would split the mind.
MIND_ID=""
if [ -f .env ]; then
    MIND_ID="$(sed -n 's/^MIND_ID=//p' .env | head -1)"
fi
if [ -z "$MIND_ID" ]; then
    MIND_ID="$(command -v uuidgen >/dev/null 2>&1 && uuidgen \
               || python3 -c 'import uuid; print(uuid.uuid4())')"
fi

# ---------------------------------------------------------------------------
# 1. Mind scaffold
# ---------------------------------------------------------------------------
if [ -d "minds/$NAME" ] && [ "$NAME" != "example" ]; then
    echo "minds/$NAME already exists — leaving it untouched."
else
    mkdir -p "minds/$NAME"
fi
[ -f "minds/$NAME/__init__.py" ] || : > "minds/$NAME/__init__.py"

SURFACES_YAML=""
if [ -n "$SURFACES" ] && [ "$SURFACES" != "none" ]; then
    IFS=',' read -r -a _surf <<< "$SURFACES"
    for s in "${_surf[@]}"; do
        SURFACES_YAML+="  - ${s// /}"$'\n'
    done
fi
if [ ! -f "minds/$NAME/runtime.yaml" ] || [ "$NAME" = "example" ]; then
    cat > "minds/$NAME/runtime.yaml" <<EOF
name: $NAME
mind_id: $MIND_ID
owner: $OWNER
description: "$NAME — Hive Edge Mind."
profile: $PROFILE
role: $ROLE
deployment: $DEPLOYMENT
harness: $HARNESS
provider: $PROVIDER
default_model: $DEFAULT_MODEL
mind_server_port: $PORT
surfaces:
${SURFACES_YAML:-  []}
soul_file: souls/$NAME.md

# Percentage of the conversation model's context window at which
# the next safe check may begin the existing handover.
rotation_threshold_percent: $NEW_MIND_ROTATION_THRESHOLD_PERCENT
EOF
    echo "Wrote minds/$NAME/runtime.yaml"
fi
if [ ! -f "souls/$NAME.md" ]; then
    cp souls/example.md "souls/$NAME.md"
    echo "Wrote souls/$NAME.md — edit it before first registration."
fi

# ---------------------------------------------------------------------------
# 2. .env
# ---------------------------------------------------------------------------
if [ ! -f .env ]; then
    cp .env.example .env
    chmod 600 .env
fi
stamp_env() { # stamp_env KEY VALUE — replace or append
    local key="$1" value="$2"
    if grep -q "^${key}=" .env; then
        sed -i.bak "s|^${key}=.*|${key}=${value}|" .env && rm -f .env.bak
    else
        printf '%s=%s\n' "$key" "$value" >> .env
    fi
}
stamp_env MIND_NAME "$NAME"
grep -q "^MIND_ID=.\+" .env || stamp_env MIND_ID "$MIND_ID"
stamp_env MIND_SERVER_PORT "$PORT"
# Where this checkout lives. Repo-shipped skills carry their own scripts and
# resolve repo content (data-class specs, tools) through this rather than a
# path baked in at authoring time — a skill that names one install's
# directory is a skill no other mind can run.
stamp_env HIVE_PROJECT_DIR "$(pwd)"
# Every harness this mind can be switched onto gets a home of its own inside
# this install. Codex's and dsh's defaults (~/.codex, ~/.dsh) are shared by
# every mind on the machine, so a skill rendered there is another mind's
# skill changing under it. A home already declared is left alone.
#
# dsh's is declared by its directory, not by a line here: dsh reads the .env
# of the directory it starts in — this install, for a mind's turns — and
# refuses to start at all if that file sets any DSH_ variable.
grep -q "^CODEX_HOME=.\+" .env || stamp_env CODEX_HOME "$(pwd)/minds/$NAME/.codex"
mkdir -p "minds/$NAME/.dsh"

# The mind's one key, in a FILE of its own (mode 0600) in a folder only this
# mind reads, never in .env: `MIND_KEY_FILE` in .env names it, and the mind
# re-reads it at each request, so a key replaced on the hive console is placed
# in this file by hand and takes effect with no restart. The folder is outside
# this checkout (MIND_KEY_DIR, default ~/.config/hive-edge-minds/<name>), the
# file is written through a temp file renamed into place so a reader never sees
# half a key, and the key is never echoed or passed through sed. (Given with
# --key it is on setup's own command line while setup runs, as the header says;
# the prompt is the way that keeps it off one.) A key file already there is this mind's key; setup does
# not replace it. A MIND_KEY line an older setup left in .env is moved into the
# file (the file wins; the line is removed).
KEY_DIR="${MIND_KEY_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/hive-edge-minds/$NAME}"
KEY_FILE="$KEY_DIR/key"
if [ -s "$KEY_FILE" ]; then
    [ -n "$KEY" ] && echo "NOTE: $KEY_FILE already holds this mind's key; setup does not replace it. Replace the file by hand to change it." >&2
    KEY=""
    KEY_STATE="kept (already in $KEY_FILE)"
else
    if [ -z "$KEY" ] && grep -q "^MIND_KEY=[^[:space:]]" .env; then
        # An older setup wrote the key into .env: it moves into the file.
        KEY="$(grep "^MIND_KEY=" .env | tail -n 1)"; KEY="${KEY#MIND_KEY=}"
    fi
    if [ -z "$KEY" ] && [ -t 0 ]; then
        read -r -s -p "The mind's one key (pasted from the hive console; Enter to skip): " KEY || KEY=""
        echo
    fi
    KEY="${KEY//[$'\r\n']/}"
    KEY="${KEY#"${KEY%%[![:space:]]*}"}"; KEY="${KEY%"${KEY##*[![:space:]]}"}"
    # The hive console accepts only token characters, so only they are
    # accepted here: what a mind reads from its file is the shape it was given.
    case "$KEY" in
        (--*|-h) echo "The key starts with dashes, so it looks like a flag rather than a key; paste the key exactly as the console shows it." >&2; exit 1 ;;
        # A tilde at the start of a value, or after a colon, is expanded by a shell that sources .env.
        (\~*|*:\~*) echo "The key starts with a tilde or has a colon followed by a tilde, which a shell reading .env would expand; paste the key exactly as the console shows it." >&2; exit 1 ;;
        (*[!A-Za-z0-9._~+/=-]*) echo "The key has characters a mind key cannot hold (letters, digits and . _ ~ + / = - only); paste the key exactly as the console shows it." >&2; exit 1 ;;
    esac
    if [ -n "$KEY" ] && [ "${#KEY}" -lt 8 ]; then
        echo "That is too short to be a mind's key; paste the key exactly as the console shows it." >&2; exit 1
    fi
    if [ -n "$KEY" ]; then
        mkdir -p "$KEY_DIR" && chmod 700 "$KEY_DIR"
        ( umask 077; printf '%s\n' "$KEY" > "$KEY_DIR/.key.tmp" ) && chmod 600 "$KEY_DIR/.key.tmp" \
            && mv -f "$KEY_DIR/.key.tmp" "$KEY_FILE"
        # A MIND_KEY line an older setup wrote goes: the file is the key.
        if grep -q "^MIND_KEY=" .env; then
            chmod 600 .env
            ( umask 077; grep -v "^MIND_KEY=" .env > .env.tmp || true )
            mv .env.tmp .env
        fi
        KEY_STATE="written to $KEY_FILE"
    else
        KEY_STATE="not set - put the key in $KEY_FILE (mode 0600) before starting"
    fi
fi
KEY=""
stamp_env MIND_KEY_FILE "$KEY_FILE"
echo "Stamped .env (MIND_NAME, MIND_ID, MIND_SERVER_PORT, HIVE_PROJECT_DIR, harness homes); the mind's one key: $KEY_STATE"

[ -f config.yaml ] || cp config.yaml.example config.yaml

# ---------------------------------------------------------------------------
# 2b. Native skills
# ---------------------------------------------------------------------------
# The repo carries the skills a mind cannot be a mind without. The harness
# reads a different directory entirely, so without this step a fresh clone
# starts with none of them and the operator has no way to know: a mind with
# no /remember does not announce that it has no /remember, it just quietly
# stops remembering.
#
# `specs/skills/` holds one harness-neutral reference per skill. Each lands
# in this mind's own references, and from there is rendered into every
# harness the mind can switch to — so a conversation moved from claude to
# codex or dsh keeps its skills.
#
# Nothing a mind already has is replaced. A skill it holds a reference for
# is kept; a skill installed in a harness with no reference yet is this
# mind's own tuning and is adopted as the reference; the shipped copy lands
# only where neither exists. The console's skill sync is where you compare
# the two and decide, and clobbering that here would make setup.sh a thing
# you cannot re-run.
env_value() { sed -n "s/^$1=//p" .env | tail -n 1; }
CLAUDE_HOME_FOR_MIND="$(env_value CLAUDE_CONFIG_DIR)"
CLAUDE_HOME_FOR_MIND="${CLAUDE_HOME_FOR_MIND:-$HOME/.claude}"
DSH_HOME_FOR_MIND="$(pwd)/minds/$NAME/.dsh"
render() { # render ARGS... — skill_render.py under this mind's declared homes
    MIND_NAME="$NAME" CLAUDE_CONFIG_DIR="$CLAUDE_HOME_FOR_MIND" \
        CODEX_HOME="$(env_value CODEX_HOME)" DSH_HOME="$DSH_HOME_FOR_MIND" \
        python3 tools/stateless/skill_render/skill_render.py "$@" >/dev/null 2>&1
}
SKILL_SRC="specs/skills"
SKILL_DST="minds/$NAME/reference/skills"

if [ -d "$SKILL_SRC" ]; then
    mkdir -p "$SKILL_DST"
    installed=0 kept=0 adopted=0 held=0
    for skill in "$SKILL_SRC"/*/; do
        [ -d "$skill" ] || continue
        name="$(basename "$skill")"
        if [ -e "$SKILL_DST/$name" ]; then
            kept=$((kept + 1))
            continue
        fi
        tuned=""
        for pair in "claude:$CLAUDE_HOME_FOR_MIND" "codex:$(env_value CODEX_HOME)" "dsh:$DSH_HOME_FOR_MIND"; do
            home="${pair#*:}"
            if [ -n "$home" ] && [ -f "$home/skills/$name/SKILL.md" ]; then
                tuned="${pair%%:*}"
                break
            fi
        done
        if [ -n "$tuned" ]; then
            if render adopt --kind skill --name "$name" --harness "$tuned"; then
                adopted=$((adopted + 1))
            else
                held=$((held + 1))
            fi
            continue
        fi
        cp -a "$skill" "$SKILL_DST/$name"
        installed=$((installed + 1))
    done
    echo "Skills: took $installed into $SKILL_DST, adopted $adopted already installed, left $kept already present"
    [ "$held" -eq 0 ] || echo "  $held installed skill(s) could not be adopted; settle them from the console"
    # Rendering needs only PyYAML; a host without it renders at mind start.
    if render check; then
        echo "  rendered into every harness"
    else
        echo "  rendered into every harness at the mind's first start"
    fi
    echo "  (compare and sync the rest from the mind's page in the hive console)"
fi

# ---------------------------------------------------------------------------
# 3. Installer
# ---------------------------------------------------------------------------
mkdir -p deploy

emit_systemd() {
    # PATH for the unit: wherever the harness CLI actually resolves, plus the
    # standard system dirs. No hardcoded homes, no pinned node versions.
    local harness_bin="claude"
    [ "$HARNESS" = "codex_cli" ] && harness_bin="codex"
    [ "$HARNESS" = "dsh_cli" ] && harness_bin="${DSH_BIN:-dsh}"
    local bin_dir=""
    if command -v "$harness_bin" >/dev/null 2>&1; then
        bin_dir="$(dirname "$(command -v "$harness_bin")")"
    else
        echo "WARNING: '$harness_bin' not on PATH — install it, then re-run." >&2
        bin_dir="$HOME/.local/bin"
    fi
    local node_dir=""
    command -v node >/dev/null 2>&1 && node_dir="$(dirname "$(command -v node)")"
    local service_user="${USER:-$(id -un)}"
    local path_line="$bin_dir"
    [ -n "$node_dir" ] && [ "$node_dir" != "$bin_dir" ] && path_line+=":$node_dir"
    path_line+=":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
    local service_user="${USER:-$(id -un)}"

    cat > "deploy/$NAME.service" <<EOF
[Unit]
Description=$NAME — Hive Edge Mind ($ROLE), bare-metal Linux service
After=network.target

[Service]
Type=simple
User=$service_user
WorkingDirectory=$ROOT
EnvironmentFile=$ROOT/.env
Environment=PATH=$path_line
ExecStart=$ROOT/.venv/bin/python3 launch_mind_server_and_bots.py
Restart=no
KillSignal=SIGTERM
TimeoutStopSec=20

[Install]
WantedBy=multi-user.target
EOF
    echo "Wrote deploy/$NAME.service"

    if [ ! -x "$ROOT/.venv/bin/python3" ]; then
        echo "Building venv at $ROOT/.venv ..."
        python3 -m venv "$ROOT/.venv"
        # `python -m pip`, never the `pip` shim: that script carries an
        # absolute shebang written when the venv was built, so a checkout that
        # has been moved or renamed has a `pip` reporting "required file not
        # found" beside an interpreter that works.
        "$ROOT/.venv/bin/python3" -m pip install --quiet --upgrade pip
        "$ROOT/.venv/bin/python3" -m pip install --quiet -r requirements.txt
        # A fresh venv gets the current `main` of the surfaces core. The
        # requirements line alone would not: it tracks `main`, the version
        # never changes between commits, and pip compares versions — so once
        # a copy is installed, re-running that install moves nothing and says
        # nothing. An existing venv is upgraded by running the script
        # directly, which is what Next steps below names.
        "$ROOT/scripts/upgrade-surfaces.sh" "$ROOT/.venv"
    fi

    cat <<EOF

Next steps:
  0. On an existing venv, install the surfaces version requirements.txt names:
       scripts/upgrade-surfaces.sh
     (to move to a newer version, edit the one hive-surfaces line first.)
  1. Fill in the rest of .env (MIND_KEY_FILE names the mind's key file; put the key in it if setup did not write it, the surface
     bot tokens) and config.yaml (allowlists).
  2. Edit souls/$NAME.md.
  3. Install and start:
       sudo cp deploy/$NAME.service /etc/systemd/system/$NAME.service
       sudo systemctl daemon-reload
       sudo systemctl start $NAME.service
  4. Register the mind with your hive (hive-mind repo: /add-mind).
EOF
}

emit_container() {
    local operator_block=""
    if [ "$ROLE" = "operator" ]; then
        operator_block="$(cat <<'YAML'
    # Operator posture: the entire host root filesystem, live read-write, at
    # /host — and the Docker socket through it. Deliberately un-hardened;
    # remove this mount (and switch role to sandboxed) if that is not what
    # you want this mind to be.
    volumes:
      - /:/host
YAML
)"
    else
        operator_block="$(cat <<'YAML'
    volumes:
      - .:/usr/src/app:rw
YAML
)"
    fi

    # Codex installs to a hivemind-owned NPM_CONFIG_PREFIX (see Dockerfile).
    # Mounting a named volume there lets every codex-harness container on
    # this host share one codex install: `npm install -g @openai/codex@latest`
    # run in any one of them updates it for all of them, no rebuild needed.
    # The volume is local to this host's Docker daemon on purpose — edge minds
    # on other hosts each get their own, updated separately (see
    # tools/stateless/update_codex/).
    local codex_volume_line="" codex_volumes_block=""
    if [ "$HARNESS" = "codex_cli" ]; then
        codex_volume_line="      - codex-global:/home/hivemind/.npm-global
"
        codex_volumes_block="
volumes:
  codex-global:
    external: true
    name: codex-global
"
    fi

    # The mind's key folder, read-only, at a fixed place; MIND_KEY_FILE in .env
    # names the host path, so the compose names the in-container one over it.
    # Long form, quoted, so a folder path with a space or a colon is one path
    # and not a broken line. A double quote or backslash in it is refused.
    case "$KEY_DIR" in
        (*\"*|*\\*) echo "The key folder path has a quote or backslash, which the compose file cannot hold: set MIND_KEY_DIR to another folder." >&2; exit 1 ;;
    esac
    operator_block="$operator_block
      - type: bind
        source: \"$KEY_DIR\"
        target: /run/mind-key
        read_only: true"
    # The container runs as hivemind (uid 1000). The folder is mode 700, so a
    # mind started from a folder owned by another uid would start with no key.
    if [ "$(id -u)" != "1000" ]; then
        echo "WARNING: this container reads the key as uid 1000 but setup ran as uid $(id -u); the key folder $KEY_DIR is mode 700, so the mind will start with no key unless that folder is owned by uid 1000 (chown -R 1000 \"$KEY_DIR\")." >&2
    fi

    cat > docker-compose.yml <<EOF
# $NAME — Hive Edge Mind ($ROLE) as a container.
# Publishes the Mind API on the selected host port. Hive service endpoints
# come from .env so this deployment also works on a different machine.
services:
  $NAME:
    build:
      context: .
      dockerfile: Dockerfile
    container_name: hive-edge-mind-$NAME
    restart: unless-stopped
    working_dir: /usr/src/app
    env_file:
      - .env
    environment:
      MIND_KEY_FILE: /run/mind-key/key
    ports:
      - "$PORT:$PORT"
$operator_block
$codex_volume_line
    extra_hosts:
      - "host.docker.internal:host-gateway"
    logging:
      driver: json-file
      options:
        max-size: "20m"
        max-file: "5"
$codex_volumes_block
EOF
    echo "Wrote docker-compose.yml"
    if [ "$HARNESS" = "codex_cli" ]; then
        cat <<EOF
Note: this mind shares codex updates with sibling codex-harness containers
on this host via the codex-global volume. Create it once per host before
first start:
  docker volume create codex-global
EOF
    fi
    cat <<EOF

Next steps:
  0. On an existing venv, install the surfaces version requirements.txt names:
       scripts/upgrade-surfaces.sh
     (to move to a newer version, edit the one hive-surfaces line first.)
  1. Fill in the rest of .env (MIND_KEY_FILE names the mind's key file; put the key in it if setup did not write it, the surface
     bot tokens) and config.yaml (allowlists).
  2. Edit souls/$NAME.md.
  3. Build and start:  docker compose up -d --build
  4. Register the mind with your hive (hive-mind repo: /add-mind).
EOF
}

emit_windows_task() {
    cat > "deploy/setup-task.ps1" <<EOF
# Registers the $NAME Hive Edge Mind as a logon-triggered scheduled task.
# Run on the Windows box AS THE USER the mind should run under:
#   powershell -ExecutionPolicy Bypass -File deploy\\setup-task.ps1
\$ErrorActionPreference = "Stop"
\$root = Split-Path -Parent (Split-Path -Parent \$MyInvocation.MyCommand.Path)
\$pythonw = Join-Path \$root ".venv\\Scripts\\pythonw.exe"
if (-not (Test-Path \$pythonw)) {
    Write-Error "No venv at \$root\\.venv — run: python -m venv .venv; .venv\\Scripts\\pip install -r requirements.txt"
}
\$action = New-ScheduledTaskAction -Execute \$pythonw \`
    -Argument (Join-Path \$root "launch_windows.py") -WorkingDirectory \$root
\$trigger = New-ScheduledTaskTrigger -AtLogOn -User \$env:USERNAME
\$settings = New-ScheduledTaskSettingsSet \`
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries \`
    -StartWhenAvailable -MultipleInstances IgnoreNew \`
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) \`
    -ExecutionTimeLimit ([TimeSpan]::Zero)
Register-ScheduledTask -TaskName "${NAME}Bot" -Action \$action \`
    -Trigger \$trigger -Settings \$settings -Force
Write-Host "Registered scheduled task ${NAME}Bot (starts at logon of \$env:USERNAME)."
Write-Host "Start now with: schtasks /run /tn ${NAME}Bot"
EOF
    echo "Wrote deploy/setup-task.ps1"
    cat <<EOF

Next steps (on the Windows box):
  1. python -m venv .venv ; .venv\\Scripts\\python -m pip install -r requirements.txt
     (and bash scripts/upgrade-surfaces.sh .venv to install the named surfaces version)
  2. Fill in .env (put the key in MIND_KEY_FILE's file if not written; bot tokens; WINDOWS_PATH_PREPEND if codex.exe is standalone)
     and config.yaml. Edit souls/$NAME.md.
  3. powershell -ExecutionPolicy Bypass -File deploy\\setup-task.ps1
  4. Register the mind with your hive (hive-mind repo: /add-mind).
EOF
}

case "$DEPLOYMENT" in
    systemd)      emit_systemd ;;
    container)    emit_container ;;
    windows-task) emit_windows_task ;;
esac
