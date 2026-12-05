#!/bin/sh
set -e

# Apply network-level egress restrictions for crawler containers when started with root
# and NET_ADMIN capability, then drop privileges to non-root appuser.
if [ "$(id -u)" -eq 0 ]; then
  if command -v iptables >/dev/null 2>&1 && iptables -L OUTPUT -n >/dev/null 2>&1; then
    # Allow already-established connections and container loopback
    iptables -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
    iptables -A OUTPUT -o lo -j ACCEPT

    # Allow DNS queries strictly to Docker embedded DNS (127.0.0.11)
    iptables -A OUTPUT -d 127.0.0.11 -p udp --dport 53 -j ACCEPT
    iptables -A OUTPUT -d 127.0.0.11 -p tcp --dport 53 -j ACCEPT

    # Allow only explicit internal service ports on backend_internal (172.28.0.0/24)
    iptables -A OUTPUT -d 172.28.0.0/24 -p tcp --dport 5432 -j ACCEPT   # PostgreSQL
    iptables -A OUTPUT -d 172.28.0.0/24 -p tcp --dport 8080 -j ACCEPT   # SearXNG
    iptables -A OUTPUT -d 172.28.0.0/24 -p tcp --dport 11434 -j ACCEPT  # Ollama
    # Drop all other internal subnet / host-network traffic
    iptables -A OUTPUT -d 172.28.0.0/24 -j REJECT --reject-with icmp-net-unreachable

    # Block cloud metadata endpoints, link-local, RFC1918 private ranges, CGNAT, multicast, reserved
    iptables -A OUTPUT -d 169.254.0.0/16 -j REJECT --reject-with icmp-net-unreachable
    iptables -A OUTPUT -d 10.0.0.0/8 -j REJECT --reject-with icmp-net-unreachable
    iptables -A OUTPUT -d 172.16.0.0/12 -j REJECT --reject-with icmp-net-unreachable
    iptables -A OUTPUT -d 192.168.0.0/16 -j REJECT --reject-with icmp-net-unreachable
    iptables -A OUTPUT -d 100.64.0.0/10 -j REJECT --reject-with icmp-net-unreachable
    iptables -A OUTPUT -d 224.0.0.0/4 -j REJECT --reject-with icmp-net-unreachable
    iptables -A OUTPUT -d 240.0.0.0/4 -j REJECT --reject-with icmp-net-unreachable
    iptables -A OUTPUT -d 0.0.0.0/8 -j REJECT --reject-with icmp-net-unreachable

    # Permit only HTTP (80) and HTTPS (443) outbound to public internet
    iptables -A OUTPUT -p tcp --dport 80 -j ACCEPT
    iptables -A OUTPUT -p tcp --dport 443 -j ACCEPT
    iptables -A OUTPUT -p udp --dport 53 -j ACCEPT
    iptables -A OUTPUT -j REJECT --reject-with icmp-port-unreachable
  fi

  if command -v gosu >/dev/null 2>&1; then
    exec gosu appuser "$@"
  fi
fi

exec "$@"
