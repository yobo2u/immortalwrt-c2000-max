#!/usr/bin/env python3
"""Clone a router's passwall2 configuration for a router without Hysteria.

Runs on a workstation that can ssh to the source router and only reads from
it. Writes one shell script that installs the configuration on the target:

    python3 passwall2-clone.py home-router -o passwall2-setup.sh
    ssh root@<target> sh -s < passwall2-setup.sh

The copy is exact except for the exits of the active shunt node: a node of
type "Hysteria2" needs the hysteria program, which the C2000-MAX image does
not ship, so each such exit is switched to a VLESS node on the same server
(port 443 preferred). The output embeds node credentials: keep it private.
"""
import argparse
import json
import os
import subprocess
import sys

MARK = "PASSWALL2_CLONE_EOF"


def ssh(ssh_args, command):
    out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"] + ssh_args + [command],
                         capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit("ssh failed: %s" % out.stderr.strip())
    return out.stdout


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-i", dest="identity", help="ssh identity file")
    ap.add_argument("-o", dest="output", default="passwall2-setup.sh", help="script to write")
    ap.add_argument("target", help="ssh target of the source router, e.g. home-router")
    args = ap.parse_args()
    ssh_args = (["-i", os.path.expanduser(args.identity)] if args.identity else []) + [args.target]

    sections = json.loads(ssh(ssh_args, "ubus call uci get '{\"config\":\"passwall2\"}'"))["values"]
    export = ssh(ssh_args, "uci export passwall2")
    if MARK in export:
        sys.exit("The configuration contains the heredoc marker; refusing to embed it.")

    glob = next(s for s in sections.values() if s[".type"] == "global")
    shunt = sections.get(glob.get("node", ""))
    if not shunt or shunt.get("protocol") != "_shunt":
        sys.exit("The active passwall2 node is not a shunt node; nothing to adapt.")
    nodes = [s for s in sections.values() if s[".type"] == "nodes"]
    rule_names = [s[".name"] for s in sections.values() if s[".type"] == "shunt_rules"]

    def substitute(node):
        """VLESS node on the same server, port 443 first, or None."""
        same = [n for n in nodes if n.get("address") == node.get("address")
                and n.get("protocol") == "vless" and n.get("type") != "Hysteria2"]
        same.sort(key=lambda n: n.get("port") != "443")
        return same[0] if same else None

    changes, report = [], []
    for option in rule_names + ["default_node"]:
        node = sections.get(shunt.get(option, ""))
        if not node or node.get("type") != "Hysteria2":
            continue
        new = substitute(node)
        if new is None:
            sys.exit("Exit '%s' (%s) is Hysteria2 and its server has no VLESS node; "
                     "add one on the source router first." % (node.get("remarks"), option))
        changes.append("uci set passwall2.%s.%s='%s'" % (shunt[".name"], option, new[".name"]))
        report.append("%-18s %s  ->  %s" % (option, node.get("remarks"), new.get("remarks")))

    script = [
        "#!/bin/sh",
        "# passwall2 configuration cloned from %s. Contains credentials." % args.target,
        "set -e",
        "[ -f /etc/config/passwall2 ] && cp /etc/config/passwall2 "
        "/etc/config/passwall2.bak-$(date +%Y%m%d-%H%M%S)",
        "cat > /etc/config/passwall2 <<'%s'" % MARK,
        export.rstrip("\n"),
        MARK,
    ] + changes + [
        "uci set passwall2.@global[0].enabled='1'",
        "uci commit passwall2",
        "/etc/init.d/passwall2 restart",
        "echo 'passwall2 configured and restarted'",
    ]
    with open(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        fh.write("\n".join(script) + "\n")

    print("Exits switched from Hysteria2 to VLESS:" if report else "No exit needed changing.")
    for line in report:
        print("  " + line)
    print("Wrote %s (contains credentials)" % args.output)


if __name__ == "__main__":
    main()
