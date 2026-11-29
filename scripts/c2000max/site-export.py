#!/usr/bin/env python3
"""Export a router's site configuration as a first-boot script.

Runs on a workstation that can ssh to the configured router and only reads
from it. Writes <outdir>/site.sh, which package c2000max-site applies on the
first boot of a freshly written image:

    python3 site-export.py -o payload -- -i ~/.ssh/key root@192.168.61.1

Everything after "--" is passed to ssh. Exported: dnsmasq forwarding and
rebind entries, the named policy routes and firewall sections listed below,
the cpufreq tunables, and passwall2's shunt rules and options.

Not exported: passwords, the LAN address, Wi-Fi, passwall2 nodes and
subscriptions, NetBird's identity. The shunt rules that pointed at a proxy
node are left unassigned; pick their exits after adding nodes.
"""
import argparse
import json
import os
import subprocess
import sys

# Named sections copied as they are.
NETWORK_SECTIONS = ["nb_own", "nb_corp"]
FIREWALL_SECTIONS = ["netbird", "lan_netbird_fwd", "corp_v6_reject"]
# passwall2 singleton sections copied option by option.
PASSWALL2_GLOBALS = ["global", "global_forwarding", "global_delay", "global_xray",
                     "global_rules", "global_other"]
SKIP_OPTIONS = {"timestamp"}


def q(value):
    """Single-quote a value for sh; newlines are fine inside single quotes."""
    return "'" + str(value).replace("'", "'\\''") + "'"


def fetch(ssh_args, config):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15"] + ssh_args + [
        "ubus call uci get '{\"config\":\"%s\"}'" % config
    ]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit("ssh failed reading %s: %s" % (config, out.stderr.strip()))
    values = json.loads(out.stdout)["values"]
    return sorted(values.values(), key=lambda s: s.get(".index", 0))


def options(section):
    return [(k, v) for k, v in section.items() if not k.startswith(".") and k not in SKIP_OPTIONS]


def set_options(out, path, section, skip=()):
    for key, value in options(section):
        if key in skip:
            continue
        if isinstance(value, list):
            out.append("uci -q delete %s.%s" % (path, key))
            out += ["uci add_list %s.%s=%s" % (path, key, q(v)) for v in value]
        else:
            out.append("uci set %s.%s=%s" % (path, key, q(value)))


def named_section(out, config, section):
    path = "%s.%s" % (config, section[".name"])
    out.append("uci -q delete %s" % path)
    out.append("uci set %s=%s" % (path, section[".type"]))
    set_options(out, path, section)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-o", dest="outdir", default="payload", help="output directory")
    ap.add_argument("ssh_args", nargs="+", help="arguments for ssh, e.g. root@192.168.61.1")
    args = ap.parse_args()
    ssh_args = args.ssh_args

    out = ["# Site configuration exported from a configured router.",
           "# Sourced once by /etc/uci-defaults/99-zz-c2000max-site.", ""]
    report = []

    # dnsmasq: forwarding, rebind and address entries. A forwarding entry for
    # a NetBird address (100.64.0.0/10) or NetBird's loopback resolver is the
    # router's own tunnel; the hotplug script fills that in at run time.
    dnsmasq = next((s for s in fetch(ssh_args, "dhcp") if s[".type"] == "dnsmasq"), {})
    d = "dhcp.@dnsmasq[0]"
    nb_domains = []
    out.append("# dnsmasq")
    for key in ("server", "rebind_domain", "address"):
        value = dnsmasq.get(key) or []
        for entry in value if isinstance(value, list) else [value]:
            parts = entry.split("/")
            if key == "server" and entry.startswith("/") and len(parts) == 3:
                octets = parts[2].split(".")
                tunnel = parts[2] == "127.0.0.153" or (
                    len(octets) == 4 and octets[0] == "100" and 64 <= int(octets[1]) <= 127)
                if tunnel:
                    nb_domains.append(parts[1])
                    continue
            out.append("uci -q del_list %s.%s=%s" % (d, key, q(entry)))
            out.append("uci add_list %s.%s=%s" % (d, key, q(entry)))
    out.append("uci -q del_list %s.notinterface='wt0'" % d)
    out.append("uci add_list %s.notinterface='wt0'" % d)
    if dnsmasq.get("noresolv") == "1":
        out.append("uci set %s.noresolv='1'" % d)
    out.append("uci commit dhcp")
    nb_domains = list(dict.fromkeys(nb_domains))
    if nb_domains:
        out.append("echo %s > /etc/c2000max-netbird-domain" % q(nb_domains[0]))
        out.append("grep -qxF /etc/c2000max-netbird-domain /etc/sysupgrade.conf 2>/dev/null ||")
        out.append("\techo /etc/c2000max-netbird-domain >> /etc/sysupgrade.conf")
    report.append("dnsmasq: %d forwarding/rebind/address lines, NetBird domain %s"
                  % (sum(1 for line in out if line.startswith("uci add_list dhcp")), nb_domains[:1] or "none"))
    out.append("")

    for config, wanted in (("network", NETWORK_SECTIONS), ("firewall", FIREWALL_SECTIONS)):
        sections = {s[".name"]: s for s in fetch(ssh_args, config)}
        out.append("# %s" % config)
        found = [n for n in wanted if n in sections]
        for name in found:
            named_section(out, config, sections[name])
        out += ["uci commit %s" % config, ""]
        report.append("%s: %s%s" % (config, ", ".join(found) or "nothing",
                                    "  (missing: %s)" % ", ".join(n for n in wanted if n not in sections)
                                    if len(found) < len(wanted) else ""))

    cpufreq = {s[".name"]: s for s in fetch(ssh_args, "cpufreq")}.get("cpufreq", {})
    out.append("# cpufreq")
    for key in ("upthreshold0", "sdfactor0"):
        if key in cpufreq:
            out.append("uci set cpufreq.cpufreq.%s=%s" % (key, q(cpufreq[key])))
    out += ["uci commit cpufreq", ""]

    # passwall2: rules and options, but no nodes. Applied only to a router that
    # does not have the shunt node yet, so a configured one is never reset.
    pw = fetch(ssh_args, "passwall2")
    by_name = {s[".name"]: s for s in pw}
    glob = next(s for s in pw if s[".type"] == "global")
    shunt = by_name.get(glob.get("node", ""))
    rules = [s for s in pw if s[".type"] == "shunt_rules"]
    node_names = {s[".name"] for s in pw if s[".type"] == "nodes"}
    out.append("# passwall2")
    # The shunt node's own name is the marker: a router that already has it
    # is configured (the factory config ships other example nodes).
    out.append("if ! uci -q get passwall2.%s >/dev/null; then" % (shunt[".name"] if shunt else "c2000max_site"))
    body = []
    body.append("for s in $(uci -q show passwall2 | grep '=shunt_rules$' | cut -d. -f2 | cut -d= -f1); do")
    body.append("\tuci -q delete passwall2.$s")
    body.append("done")
    for rule in rules:
        named_section(body, "passwall2", rule)
    unassigned = []
    if shunt and shunt.get("protocol") == "_shunt":
        proxied = [k for k, v in options(shunt) if isinstance(v, str) and v in node_names]
        unassigned = proxied
        body.append("uci -q delete passwall2.%s" % shunt[".name"])
        body.append("uci set passwall2.%s=nodes" % shunt[".name"])
        set_options(body, "passwall2.%s" % shunt[".name"], shunt, skip=proxied)
    for typ in PASSWALL2_GLOBALS:
        section = next((s for s in pw if s[".type"] == typ), None)
        if section:
            body.append("uci -q get passwall2.@%s[0] >/dev/null || uci add passwall2 %s >/dev/null" % (typ, typ))
            set_options(body, "passwall2.@%s[0]" % typ, section, skip=("enabled",))
    # No node yet: keep passwall2 off until the owner has added nodes.
    body.append("uci set passwall2.@global[0].enabled='0'")
    body.append("uci commit passwall2")
    out += ["\t" + line for line in body] + ["fi", ""]
    report.append("passwall2: %d shunt rules, shunt node %s; rules left without an exit: %s"
                  % (len(rules), shunt[".name"] if shunt else "none", ", ".join(unassigned) or "none"))

    os.makedirs(args.outdir, exist_ok=True)
    path = os.path.join(args.outdir, "site.sh")
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    print("\n".join(report))
    print("Wrote %s (%d lines)" % (path, len(out)))


if __name__ == "__main__":
    main()
