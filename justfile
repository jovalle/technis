set shell := ["bash", "-euo", "pipefail", "-c"]
set positional-arguments

[private]
default:
    @just --list

# Build web (logo), home, status, docs or all sites.
[arg("target", pattern="base|home|site|web|www|docs|status|sites|all")]
build target="all":
    @just _sites build "$1"

# Serve linked loopback previews, or one site on an optional port.
[arg("port", pattern="[0-9]{0,5}")]
[arg("target", pattern="base|home|site|web|www|docs|status|sites|all")]
serve target="all" port="":
    @just _sites serve "$1" "$2"

# Validate local builds, or use "live" to check the public sites.
[arg("target", pattern="base|home|site|web|www|docs|status|sites|live|all")]
check target="all":
    @just _sites check "$1"

# Compare with production (plan), run a preview or publish to production.
[arg("environment", pattern="plan|preview|production")]
[arg("target", pattern="base|home|site|web|www|docs|status|sites|all")]
deploy target="all" environment="plan":
    @just _sites deploy "$1" "$2"

_sites action target *args:
    #!/usr/bin/env bash
    set -euo pipefail
    if [[ ! -f private/justfile ]]; then
      echo 'Initialize the sites with git submodule update --init -- private' >&2
      exit 1
    fi
    case "$2" in
      web|site) target=base ;;
      www) target=home ;;
      sites) target=all ;;
      *) target=$2 ;;
    esac
    exec just --justfile private/justfile "$1" "$target" "${@:3}"

# List Compose projects on local (Colima), mothership or nexus. Use -q for names only.
[arg("quiet", long, short="q", value="--quiet", help="Print only project names.")]
stacks host quiet="":
    @just -- _compose "$1" ls "" "" ${2:+"$2"}

# Show Compose containers. Sort by project, service, name or status (problems first).
[arg("reverse", long, short="r", value="yes", help="Reverse the sort order.")]
[arg("health", long, pattern="healthy|unhealthy|starting|none|", help="Filter by Docker health check result.")]
[arg("sort", long, short="s", pattern="project|service|name|status", help="Sort by column.")]
show host stack="" service="" sort="project" reverse="no" health="":
    #!/usr/bin/env bash
    set -euo pipefail
    rows=$(just -- _compose "$1" ps "$2" "$3" ${6:+--filter "health=$6"})
    if [[ -z $rows ]]; then
      echo "No matching Compose containers on $1. Run 'just stacks $1' to list projects." >&2
      exit 1
    fi
    case "$4" in
      status) key=1 ;;
      project) key=2 ;;
      service) key=3 ;;
      name) key=4 ;;
    esac
    order=(-t $'\t')
    if [[ $5 == yes ]]; then order+=(-r); fi
    color=0
    if [[ -z ${NO_COLOR+x} && ${TERM:-} != dumb && ${JSH_COLOR:-} != never && ( -t 1 || ${JSH_COLOR:-} == always ) ]]; then
      color=1
    fi
    {
      printf 'PROJECT\tSERVICE\tNAME\tSTATUS\n'
      awk -F '\t' -v color="$color" '
        {
          if ($6 == "unhealthy" || $5 ~ /^(dead|exited)$/) { rank=1; code=31 }
          else if ($5 != "running" || $6 == "starting") { rank=2; code=33 }
          else if ($6 == "healthy") { rank=4; code=32 }
          else { rank=3; code=36 }
          status = color ? sprintf("\033[%dm%s\033[0m", code, $4) : $4
          printf "%d\t%s\t%s\t%s\t%s\n", rank, $1, $2, $3, status
        }
      ' <<< "$rows" | LC_ALL=C sort "${order[@]}" -k"$key,$key" -k2,4 | cut -f2-
    } | column -t -s $'\t'

[private]
alias status := show

# Show recent logs. Use -f to follow, -n to limit lines and -t for timestamps.
[arg("since", long, help="Start at a timestamp or relative duration, e.g. 30m.")]
[arg("until", long, help="End at a timestamp or relative duration, e.g. 5m.")]
[arg("follow", long, short="f", value="--follow", help="Stream new lines until Ctrl+C.")]
[arg("tail", long, short="n", pattern="[0-9]+|all", help="Lines per container; use 0 for new lines only with -f.")]
[arg("no_color", long="no-color", value="--no-color", help="Disable log colors.")]
[arg("timestamps", long, short="t", value="--timestamps", help="Include timestamps.")]
[arg("no_prefix", long="no-log-prefix", value="--no-log-prefix", help="Hide container prefixes.")]
logs host stack service="" $follow="" $tail="100" $timestamps="" $since="" $until="" $no_color="" $no_prefix="":
    @just -- _compose "$1" logs "$2" "$3" --tail "$tail" \
        ${follow:+"$follow"} ${timestamps:+"$timestamps"} \
        ${since:+--since="$since"} ${until:+--until="$until"} \
        ${no_color:+"$no_color"} ${no_prefix:+"$no_prefix"}

# Show resource usage for a host, stack or service. Use -f for live updates.
[arg("follow", long, short="f", value="", help="Stream resource usage until Ctrl+C.")]
stats host stack="" service="" follow="--no-stream":
    @just -- _compose "$1" stats "$2" "$3" ${4:+"$4"}

# List running processes in a stack or service.
top host stack service="":
    @just -- _compose "$1" top "$2" "$3"

# Start existing containers without recreating them.
[arg("wait", long, short="w", value="--wait", help="Wait for containers to be running or healthy.")]
[confirm]
start host stack service="" wait="":
    @just -- _compose "$1" start "$2" "$3" ${4:+"$4"}

# Stop a stack or one service without removing containers.
[arg("timeout", long, short="t", pattern="[0-9]+|", help="Shutdown timeout in seconds.")]
[confirm]
stop host stack service="" timeout="":
    @just -- _compose "$1" stop "$2" "$3" ${4:+--timeout "$4"}

# Restart a stack or just the selected service.
[arg("timeout", long, short="t", pattern="[0-9]+|", help="Shutdown timeout in seconds.")]
[confirm]
restart host stack service="" timeout="":
    @just -- _compose "$1" restart "$2" "$3" ${4:+--timeout "$4"}

[arg("action", pattern="ls|ps|logs|stats|top|start|stop|restart")]
[arg("host", pattern="local|mothership|nexus")]
[arg("service", pattern="[a-zA-Z0-9][a-zA-Z0-9_.-]*|")]
_compose host action stack service *options:
    #!/usr/bin/env bash
    set -euo pipefail
    context=$1
    if [[ $context == local ]]; then context=colima; fi
    docker=(docker --context "$context")
    if [[ -z $3 && -n $4 ]]; then
      echo 'Specify a stack before selecting a service.' >&2
      exit 2
    fi
    if [[ $2 == ls ]]; then exec "${docker[@]}" compose ls --all "${@:5}"; fi
    if [[ $2 == stats && -z $3 ]]; then exec "${docker[@]}" compose stats --all-projects "${@:5}"; fi
    if [[ $2 == ps ]]; then
      filters=(--filter "label=com.docker.compose.project${3:+=$3}")
      if [[ -n $4 ]]; then filters+=(--filter "label=com.docker.compose.service=$4"); fi
      exec "${docker[@]}" ps --all "${filters[@]}" "${@:5}" --format '{{{{.Label "com.docker.compose.project"}}\t{{{{.Label "com.docker.compose.service"}}\t{{{{.Names}}\t{{{{.Status}}\t{{{{.State}}\t{{{{.HealthStatus}}'
    fi
    if [[ ! $3 =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
      echo 'Specify a valid Compose project name from just stacks.' >&2
      exit 2
    fi
    args=("$2" "${@:5}")
    if [[ $2 == restart && -n $4 ]]; then args+=(--no-deps); fi
    exec "${docker[@]}" compose --project-name "$3" "${args[@]}" ${4:+"$4"}
