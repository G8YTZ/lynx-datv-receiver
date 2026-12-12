#!/bin/bash
# Lynx-Rx: SNMP monitoring, the same arrangement as Lynx-Tx's and Lynx Deck's.
# snmpd serves the lynxRx branch of mibs/LYNX-MIB.txt through
# tools/lynx-rx-snmp-agent.py, which reads the receiver's /api/snmp.
# Read-only, community "lynx". Safe to run again; install.sh runs it, and
# so does Update Now.
set -e
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y snmpd snmp >/dev/null
sudo install -D -m 755 "$APP_DIR/tools/lynx-rx-snmp-agent.py" /usr/local/lib/lynx-rx/lynx-rx-snmp-agent.py
sudo install -D -m 644 "$APP_DIR/mibs/LYNX-MIB.txt" /usr/share/snmp/mibs/LYNX-MIB.txt
# Debian's snmpd answers only the box itself: open it to the network.
sudo sed -i 's/^agentaddress .*/agentaddress udp:161,udp6:[::1]:161/' /etc/snmp/snmpd.conf
sudo mkdir -p /etc/snmp/snmpd.conf.d
sudo tee /etc/snmp/snmpd.conf.d/lynx-rx.conf >/dev/null <<'SNMP'
view   lynxview  included  .1.3.6.1.2.1.1
view   lynxview  included  .1.3.6.1.4.1.8072.9999.1
rocommunity lynx default -V lynxview
pass_persist .1.3.6.1.4.1.8072.9999.1.2 /usr/bin/python3 /usr/local/lib/lynx-rx/lynx-rx-snmp-agent.py
SNMP
sudo systemctl enable snmpd >/dev/null 2>&1
sudo systemctl restart snmpd
echo "SNMP on: community 'lynx', the receiver at .1.3.6.1.4.1.8072.9999.1.2 (LYNX-MIB::lynxRx)."
echo "Try:  snmpwalk -v2c -c lynx localhost .1.3.6.1.4.1.8072.9999.1.2"
