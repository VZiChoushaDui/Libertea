#!/bin/bash
# PID 1 stays in this script so existing HUP callers still work. Camouflage
# settings are written to a separate file and the HAProxy master is asked to
# reload with SIGUSR2, which keeps current connections. A failed DNS lookup or
# an unreadable list must not replace a running configuration.
set -u

export STATIC_RESOURCE_UUID="${STATIC_RESOURCE_UUID:-static}"

lists=/haproxy-files/lists
config=/usr/local/etc/haproxy/haproxy.cfg
run_dir=/run/libertea-haproxy
environment=$run_dir/environment.cfg
pidfile=/var/run/haproxy.pid

trim() {
    local value=$1
    value=${value//$'\r'/}
    value=${value#"${value%%[![:space:]]*}"}
    value=${value%"${value##*[![:space:]]}"}
    printf '%s' "$value"
}

config_safe_token() {
    local value=$1
    [[ -n $value && ${#value} -le 253 ]] || return 1
    # setenv takes one token. Reject anything that would split or escape the line.
    [[ $value =~ [[:space:]\'\"\$\`\\\;\#\|\&\<\>] ]] && return 1
    return 0
}

prepare_config() {
    local phase=$1
    local host="" port="" ip="" override=true
    local host_line="" port_line=""

    if [[ -r $lists/camouflage-hosts.lst ]]; then
        host_line=$(head -n 1 "$lists/camouflage-hosts.lst" || true)
        host=$(trim "$host_line")
    elif [[ $phase != start ]]; then
        echo "Cannot read camouflage host; keeping the running configuration" >&2
        return 1
    fi
    if [[ -r $lists/camouflage-port.lst ]]; then
        port_line=$(head -n 1 "$lists/camouflage-port.lst" || true)
        port=$(trim "$port_line")
    elif [[ $phase != start ]]; then
        echo "Cannot read camouflage port; keeping the running configuration" >&2
        return 1
    fi

    port=${port:-443}
    if [[ -z $host ]]; then
        host=127.0.0.1
        port=25898
    fi
    if ! config_safe_token "$host" || ! [[ $port =~ ^[0-9]{1,5}$ ]] ||
       (( 10#$port < 1 || 10#$port > 65535 )); then
        echo "Invalid camouflage host or port" >&2
        if [[ $phase != start ]]; then
            return 1
        fi
        host=127.0.0.1
        ip=127.0.0.1
        port=25898
        override=false
    elif [[ $host == localhost || $host == 127.0.0.1 ]]; then
        ip=127.0.0.1
        override=false
    elif [[ $host =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
        ip=$host
        override=false
    else
        ip=$(dig +time=2 +tries=1 +short -q "$host" -t A |
             awk '/^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ { print; exit }')
        if [[ -z $ip ]]; then
            if [[ $phase != start ]]; then
                echo "Camouflage DNS lookup failed; keeping the running configuration" >&2
                return 1
            fi
            echo "Could not resolve $host; using the local camouflage fallback" >&2
            host=127.0.0.1
            ip=127.0.0.1
            port=25898
            override=false
        fi
    fi

    local candidate
    candidate=$(mktemp "$run_dir/environment.XXXXXX") || return 1
    if ! printf 'global\n    setenv CAMOUFLAGE_HOST %s\n    setenv CAMOUFLAGE_IP %s\n    setenv CAMOUFLAGE_PORT %s\n    setenv CAMOUFLAGE_OVERRIDE_HOST %s\n' \
        "$host" "$ip" "$port" "$override" > "$candidate" ||
       ! haproxy -c -q -f "$candidate" -f "$config" ||
       ! mv -f -- "$candidate" "$environment"; then
        rm -f -- "$candidate"
        if [[ $phase == start ]]; then
            echo "HAProxy candidate rejected" >&2
        else
            echo "HAProxy candidate rejected; keeping the running configuration" >&2
        fi
        return 1
    fi
    CAMOUFLAGE_HOST=$host
    CAMOUFLAGE_IP=$ip
    CAMOUFLAGE_PORT=$port
    CAMOUFLAGE_OVERRIDE_HOST=$override
    export CAMOUFLAGE_HOST CAMOUFLAGE_IP CAMOUFLAGE_PORT CAMOUFLAGE_OVERRIDE_HOST
}

run_haproxy() {
    install -d -m 0700 "$run_dir" || exit 1
    reload_requested=0
    stopping=0
    stop_signal=TERM
    # The image stop signal is SIGUSR1. Trap it before any slow startup work so
    # docker stop drains HAProxy instead of killing this wrapper.
    trap 'reload_requested=1' HUP
    trap 'stopping=1; stop_signal=TERM' TERM INT
    trap 'stopping=1; stop_signal=USR1' USR1
    if [[ ${1:-} == --check ]]; then
        prepare_config check
        exit $?
    fi
    prepare_config start || exit 1
    if (( stopping )); then
        exit 0
    fi

    # A private FIFO wakes the wait loop promptly when a signal arrives.
    local workdir master
    workdir=$(mktemp -d "$run_dir/wait.XXXXXX") || exit 1
    mkfifo "$workdir/wake" || exit 1
    exec 3<>"$workdir/wake"
    rm -f -- "$workdir/wake"
    rmdir "$workdir"

    echo "Starting haproxy..."
    echo "  CAMOUFLAGE_HOST: $CAMOUFLAGE_HOST"
    echo "  CAMOUFLAGE_IP: $CAMOUFLAGE_IP"
    echo "  CAMOUFLAGE_PORT: $CAMOUFLAGE_PORT"
    echo "  CAMOUFLAGE_OVERRIDE_HOST: $CAMOUFLAGE_OVERRIDE_HOST"

    # Close the wake FIFO in the child. -W -db keeps the master in the foreground.
    haproxy -W -db -f "$environment" -f "$config" -p "$pidfile" 3>&- &
    master=$!
    while kill -0 "$master" 2>/dev/null; do
        if (( stopping )); then
            trap '' HUP TERM INT USR1
            kill -s "$stop_signal" "$master" 2>/dev/null || true
            break
        fi
        if (( reload_requested )); then
            reload_requested=0
            if prepare_config reload; then
                echo "Reloading haproxy configuration"
                kill -USR2 "$master" || break
            fi
        fi
        IFS= read -r -t 1 -u 3 _ || true
    done
    trap '' TERM INT HUP USR1
    wait "$master"
    exit $?
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    run_haproxy "$@"
fi
