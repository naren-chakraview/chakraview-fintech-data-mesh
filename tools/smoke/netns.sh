# Shared helpers for the live containment checks. Sourced, not run.
#
# The agents are one-shot containers: they exit after their run, and a stopped container's network namespace is released,
# so there is nothing to exec into or to share. Each agent is on exactly one network (compose asserts it), so a probe
# container on that same network, with the agent's own image, has the reachability the agent has.

is_agent() {  # is_agent <container> -> true for the agent containers the probes run as
  case "$1" in chakra-agent|chakra-onboarding-agent) return 0 ;; *) return 1 ;; esac
}

target_ip() {  # target_ip <network> <name> -> the address the name has, preferring one on <network>
  local network="$1" name="$2" container
  case "$name" in
    opa-*) container="chakra-boundary-${name#opa-}" ;;  # opa-<d> lives in the boundary-<d> namespace
    *) container="chakra-$name" ;;
  esac
  local lines ip
  lines="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{$v.IPAddress}}{{"\n"}}{{end}}' \
    "$container" 2>/dev/null)" || return 2
  ip="$(printf '%s\n' "$lines" | awk -v n="$network" '$1 == n && $2 != "" {print $2; exit}')"
  [ -n "$ip" ] || ip="$(printf '%s\n' "$lines" | awk 'NF==2 && $2!="" {print $2; exit}')"
  [ -n "$ip" ] && echo "$ip" || return 2
}

# Runs python (the script on stdin) as the agent would be placed: on the agent's own network, as the agent's image.
# netns_python <agent container> <target name> [args...]
# Exit codes: the script's own (0 accepted, 1 refused), 2 when the agent has no network or no address is known, and 125
# for a docker error. The target name is mapped to its address for the probe, so the probe needs no resolver.
netns_python() {
  local agent="$1" target="$2"; shift 2
  local network image ip
  network="$(docker inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{"\n"}}{{end}}' "$agent" \
    | head -1)" || return 2
  [ -n "$network" ] || { echo "$agent has no network to probe from" >&2; return 2; }
  image="$(docker inspect -f '{{.Config.Image}}' "$agent")" || return 2
  ip="$(target_ip "$network" "$target")" || { echo "no address known for $target" >&2; return 2; }
  docker run --rm -i --network "$network" -e "NETNS_HOSTS=$target=$ip" --entrypoint python3 "$image" - "$@"
}

# Runs python in a running container: docker exec. Exit codes as above, and 2 when the container is not running.
exec_python() {  # exec_python <container> [args...]
  local c="$1"; shift
  if [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" != "true" ]; then
    echo "$c is not running, so it cannot be probed" >&2
    return 2
  fi
  docker exec -i "$c" python - "$@"
}
