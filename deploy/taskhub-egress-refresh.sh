#!/bin/sh
set -eu

PRINT_ONLY=0
if [ "$#" -eq 1 ]; then
    if [ "$1" = "--print" ]; then
        PRINT_ONLY=1
    else
        echo "usage: $0 [--print]" >&2
        exit 2
    fi
elif [ "$#" -gt 1 ]; then
    echo "usage: $0 [--print]" >&2
    exit 2
fi

is_ipv4() {
    case "$1" in
        ""|.*|*.|*..*|*[!0-9.]*) return 1 ;;
    esac
    OLD_IFS=$IFS
    IFS=.
    set -- $1
    IFS=$OLD_IFS
    [ "$#" -eq 4 ] || return 1
    for octet in "$1" "$2" "$3" "$4"; do
        case "$octet" in
            ""|0[0-9]*) return 1 ;;
        esac
        [ "$octet" -ge 0 ] && [ "$octet" -le 255 ] || return 1
    done
    return 0
}

refresh_set() {
    SET_NAME=$1
    shift
    ELEMS=""
    for HOST in "$@"; do
        IPS=$(getent ahostsv4 "$HOST" | awk '{print $1}' | sort -u)
        if [ -z "$IPS" ]; then
            echo "error: no IPv4 addresses resolved for $HOST" >&2
            exit 1
        fi
        for ip in $IPS; do
            if ! is_ipv4 "$ip"; then
                echo "error: invalid IPv4 address: $ip" >&2
                exit 1
            fi
            if [ -z "$ELEMS" ]; then
                ELEMS="$ip"
            else
                ELEMS="$ELEMS, $ip"
            fi
        done
    done
    if [ -z "$ELEMS" ]; then
        echo "error: empty IPv4 element list for $SET_NAME" >&2
        exit 1
    fi
    if [ "$PRINT_ONLY" -eq 1 ]; then
        printf 'nft flush set inet taskhub %s\n' "$SET_NAME"
        printf 'nft add element inet taskhub %s "{ %s }"\n' "$SET_NAME" "$ELEMS"
        return 0
    fi
    nft flush set inet taskhub "$SET_NAME"
    nft add element inet taskhub "$SET_NAME" "{ $ELEMS }"
}

refresh_set anthropic_v4 api.anthropic.com
if nft list set inet taskhub google_v4 >/dev/null 2>&1; then
    refresh_set google_v4 daily-cloudcode-pa.googleapis.com oauth2.googleapis.com
fi
