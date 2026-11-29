#!/usr/bin/env python3
"""Generate a daed configuration from a router's live passwall2 setup.

Runs on a workstation that can ssh to the source router.  Everything is read
over ssh and written to a local directory; nothing is changed on the router
and nothing is sent anywhere else.

    python3 passwall2-to-daed.py home-router
    python3 passwall2-to-daed.py -i ~/.ssh/key root@192.168.100.1 -o out

Output files:
    routing.dae   paste into daed -> Routing
    dns.dae       paste into daed -> DNS
    nodes.txt     share links to import in daed, listed per group (SECRET)
    dnsmasq-setup.sh  copies the source router's dnsmasq forwarding rules
    README.txt    what to do with the files, and what could not be converted

Limits of daed 1.27.0 that shape the output:
  * Hysteria2 links are parsed without obfuscation, so a Hysteria2 node that
    uses salamander cannot work.  Such a node is replaced by a VLESS node on
    the same server address when one exists.
  * VLESS is exported for raw TCP with TLS or REALITY (xtls-rprx-vision ok).
"""
import argparse
import json
import os
import subprocess
import sys
from urllib.parse import quote

CHUNK = 6
DOMAIN_PREFIX = {"domain": "suffix", "full": "full", "keyword": "keyword"}


def fetch(ssh_args, config):
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"] + ssh_args + [
        "ubus call uci get '{\"config\":\"%s\"}'" % config
    ]
    out = subprocess.run(cmd, capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit("ssh failed reading %s: %s" % (config, out.stderr.strip()))
    values = json.loads(out.stdout)["values"]
    return sorted(values.values(), key=lambda s: s.get(".index", 0))


def lines(value):
    """Entries of a passwall2 list option (newline text or uci list)."""
    if value is None:
        return []
    items = value if isinstance(value, list) else str(value).split("\n")
    return [i.strip() for i in items if i.strip() and not i.strip().startswith("#")]


def domain_item(entry):
    if entry.startswith("geosite:"):
        return entry
    head, sep, rest = entry.partition(":")
    if sep and head == "regexp":
        return "regex: '%s'" % rest
    if sep and head in DOMAIN_PREFIX:
        return "%s: %s" % (DOMAIN_PREFIX[head], rest)
    return "keyword: %s" % entry  # a bare string is a substring match in Xray


def emit(out, func, items, outbound):
    uniq = list(dict.fromkeys(items))
    for i in range(0, len(uniq), CHUNK):
        out.append("    %s(%s) -> %s" % (func, ", ".join(uniq[i:i + CHUNK]), outbound))


def is_hy2(node):
    return node.get("type") == "Hysteria2" or node.get("protocol") == "hysteria2"


def host_port(node):
    host = node.get("address", "")
    if ":" in host and not host.startswith("["):
        host = "[%s]" % host
    return "%s:%s" % (host, node.get("port", ""))


def vless_link(node):
    """vless:// link for raw TCP with TLS/REALITY, or None when unsupported."""
    if node.get("protocol") != "vless" or node.get("transport", "raw") not in ("raw", "tcp"):
        return None
    if node.get("tls") != "1":
        return None
    q = [("type", "tcp")]
    if node.get("reality") == "1":
        q += [("security", "reality"), ("pbk", node.get("reality_publicKey", "")),
              ("sid", node.get("reality_shortId", "")), ("spx", node.get("reality_spiderX", ""))]
    else:
        q += [("security", "tls"), ("alpn", node.get("alpn", ""))]
    q += [("fp", node.get("fingerprint", "") or "chrome"), ("sni", node.get("tls_serverName", "")),
          ("flow", node.get("flow", ""))]
    query = "&".join("%s=%s" % (k, quote(v, safe="")) for k, v in q if v)
    return "vless://%s@%s?%s#%s" % (
        quote(node.get("uuid", ""), safe=""), host_port(node), query,
        quote(node.get("remarks", node[".name"]), safe=""))


def hy2_link(node):
    """hysteria2:// link, or None when the node needs obfuscation."""
    if node.get("hysteria2_obfs_type") or node.get("hysteria2_obfs"):
        return None
    q = [("sni", node.get("tls_serverName", "")),
         ("insecure", "1" if node.get("tls_allowInsecure") == "1" else "")]
    query = "&".join("%s=%s" % (k, quote(v, safe="")) for k, v in q if v)
    return "hysteria2://%s@%s?%s#%s" % (
        quote(node.get("hysteria2_auth_password", ""), safe=""), host_port(node), query,
        quote(node.get("remarks", node[".name"]), safe=""))


def is_cgnat(addr):
    """True for 100.64.0.0/10, the range NetBird assigns peer addresses from."""
    parts = addr.split(".")
    return len(parts) == 4 and parts[0] == "100" and parts[1].isdigit() and 64 <= int(parts[1]) <= 127


def link_for(node):
    return hy2_link(node) if is_hy2(node) else vless_link(node)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-i", dest="identity", help="ssh identity file")
    ap.add_argument("-o", dest="outdir", default="daed-config", help="output directory")
    ap.add_argument("target", help="ssh target of the source router, e.g. home-router")
    args = ap.parse_args()
    ssh_args = (["-i", os.path.expanduser(args.identity)] if args.identity else []) + [args.target]

    pw = fetch(ssh_args, "passwall2")
    by_name = {s[".name"]: s for s in pw}
    nodes = [s for s in pw if s[".type"] == "nodes"]
    rules = [s for s in pw if s[".type"] == "shunt_rules"]
    glob = next(s for s in pw if s[".type"] == "global")
    shunt = by_name.get(glob.get("node", ""))
    if not shunt or shunt.get("protocol") != "_shunt":
        sys.exit("The active passwall2 node is not a shunt node; nothing to convert.")

    notes = []
    default = shunt.get("default_node", "_direct")

    # Which rules send traffic to which proxy node.
    users = {}
    for rule in rules:
        target = shunt.get(rule[".name"], "")
        if target == "_default":
            target = default
        if target in by_name:
            users.setdefault(target, []).append(rule[".name"])
    if default in by_name:
        users.setdefault(default, []).append("fallback")

    # One daed group per proxy node; name it after its only rule, else "proxy".
    group_of, taken = {}, set()
    for node_id, used_by in users.items():
        name = used_by[0].lower() if len(used_by) == 1 else "proxy"
        name = "".join(c if c.isalnum() else "_" for c in name)
        base, n = name, 2
        while name in taken:
            name, n = "%s%d" % (base, n), n + 1
        taken.add(name)
        group_of[node_id] = name

    def outbound(target):
        if target == "_default":
            target = default
        if target == "_direct":
            return "direct"
        if target == "_blackhole":
            return "block"
        return group_of.get(target)

    # Pick the node daed will actually use for every group.
    group_links = {}
    for node_id, group in group_of.items():
        node = by_name[node_id]
        chosen, link = node, link_for(node)
        if link is None and is_hy2(node):
            same = [n for n in nodes if n.get("address") == node.get("address") and vless_link(n)]
            # Several VLESS ports may exist on one server; prefer 443.
            same.sort(key=lambda n: n.get("port") != "443")
            if same:
                chosen, link = same[0], vless_link(same[0])
                notes.append("Group %s: passwall2 uses Hysteria2 node '%s' with obfuscation, which daed "
                             "1.27.0 cannot dial. Replaced by VLESS node '%s' on the same server."
                             % (group, node.get("remarks", node_id), chosen.get("remarks", chosen[".name"])))
        if link is None:
            notes.append("Group %s: node '%s' could not be converted. Put a working node into this "
                         "group by hand." % (group, node.get("remarks", node_id)))
        group_links[group] = (chosen.get("remarks", chosen[".name"]), link)

    # passwall2 evaluates shunt rules in section order.
    converted = []  # (rule name, outbound, domain items, ip items)
    for rule in rules:
        target = shunt.get(rule[".name"], "")
        if not target:
            continue  # rule not used by this shunt node
        out = outbound(target)
        if out is None:
            notes.append("Rule %s points at unknown node %s; skipped." % (rule[".name"], target))
            continue
        domains = [domain_item(e) for e in lines(rule.get("domain_list"))]
        # dae's grammar needs IPv6 literals quoted.
        ips = ["'%s'" % e if ":" in e and not e.startswith("geoip:") else e
               for e in lines(rule.get("ip_list"))]
        if domains or ips:
            converted.append((rule[".name"], out, domains, ips))
    fallback = outbound(default) or "direct"

    # Trailing rules that send traffic where the fallback sends it anyway only
    # cost memory (geosite:cn and geoip:cn are the largest sets), so drop them.
    kept = list(converted)
    while kept and kept[-1][1] == fallback:
        notes.append("Rule %s was left out: it matches the fallback (%s), so the result is the same "
                     "and its lists need not be loaded." % (kept[-1][0], fallback))
        kept.pop()

    # routing.dae; daed wraps the text in "routing { ... }" itself.
    routing = []
    for name, out, domains, ips in kept:
        routing.append("# %s" % name)
        emit(routing, "domain", domains, out)
        emit(routing, "dip", ips, out)
        routing.append("")
    routing.append("    fallback: %s" % fallback)
    routing = [line[4:] if line.startswith("    ") else line for line in routing]

    # dns.dae: domain-specific dnsmasq upstreams stay with dnsmasq.
    dhcp = fetch(ssh_args, "dhcp")
    dnsmasq = next((s for s in dhcp if s[".type"] == "dnsmasq"), {})
    local_domains, china_dns = [], None
    for entry in lines(dnsmasq.get("server")):
        if entry.startswith("/"):
            local_domains.append(entry.split("/")[1])
        elif china_dns is None and "#" not in entry and not entry.startswith("127."):
            china_dns = entry
    for entry in lines(dnsmasq.get("address")):
        if entry.startswith("/"):
            local_domains.append(entry.split("/")[1])
    for key in ("local", "domain"):
        value = str(dnsmasq.get(key, "")).strip("/")
        if value:
            local_domains.append(value.lower())
    local_domains = list(dict.fromkeys(d for d in local_domains if d))
    china_dns = china_dns or "223.5.5.5"
    remote_dns = glob.get("remote_dns", "1.1.1.1").split(":")[0] or "1.1.1.1"

    # Body of the dns section; daed adds the "dns { ... }" wrapper.
    dns = ["    upstream {",
           "        china: 'udp://%s:53'" % china_dns,
           "        remote: 'tcp://%s:53'" % remote_dns,
           "        dnsmasq: 'udp://127.0.0.1:53'",
           "    }", "    routing {", "        request {"]
    for i in range(0, len(local_domains), CHUNK):
        dns.append("            qname(%s) -> dnsmasq"
                   % ", ".join("suffix: %s" % d for d in local_domains[i:i + CHUNK]))
    # Resolve a name where its traffic goes: proxied domains through the proxy,
    # everything else at the domestic resolver. Trailing domestic rules equal
    # the fallback and are skipped, which keeps geosite:cn out of memory.
    dns_rules = [(domains, "china" if out in ("direct", "block") else "remote")
                 for _, out, domains, _ in converted if domains]
    while dns_rules and dns_rules[-1][1] == "china":
        dns_rules.pop()
    for domains, upstream in dns_rules:
        lines_out = []
        emit(lines_out, "qname", domains, upstream)
        dns += ["        " + line for line in lines_out]
    dns += ["            fallback: china",
            "        }", "        response {",
            "            fallback: accept",
            "        }", "    }"]
    dns = [line[4:] for line in dns]

    # dnsmasq-setup.sh: replay the forwarding rules on the target router.
    setup = [
        "#!/bin/sh",
        "# dnsmasq forwarding rules copied from %s. Run on the target router." % args.target,
        "# Safe to run again: every entry is removed before it is added.",
        "set -e",
        "cp /etc/config/dhcp /etc/config/dhcp.bak-daed-$(date +%Y%m%d-%H%M%S)",
        "WT_IP=$(ip -4 -o addr show wt0 2>/dev/null | awk '{print $4}' | cut -d/ -f1)",
        "add() {",
        "\tuci -q del_list dhcp.@dnsmasq[0].$1=\"$2\" || true",
        "\tuci add_list dhcp.@dnsmasq[0].$1=\"$2\"",
        "}",
        "",
    ]
    for entry in lines(dnsmasq.get("server")):
        parts = entry.split("/")
        if entry.startswith("/") and len(parts) == 3 and is_cgnat(parts[2]):
            # A NetBird address is the source router's own resolver; use ours.
            # NetBird serves DNS on the wt0 address, or on 127.0.0.153 when
            # that port was taken at its start, so list both.
            setup += ["add server '/%s/127.0.0.153'" % parts[1],
                      "if [ -n \"$WT_IP\" ]; then",
                      "\tadd server \"/%s/$WT_IP\"" % parts[1],
                      "else",
                      "\techo 'wt0 has no address: run again once NetBird is up'",
                      "fi"]
        else:
            setup.append("add server '%s'" % entry)
    for key in ("rebind_domain", "address"):
        setup += ["add %s '%s'" % (key, e) for e in lines(dnsmasq.get(key))]
    # dnsmasq must not bind wt0: NetBird's resolver listens on that address,
    # and forwarding to it would otherwise loop back into dnsmasq.
    setup.append("add notinterface 'wt0'")
    if dnsmasq.get("noresolv") == "1":
        setup.append("uci set dhcp.@dnsmasq[0].noresolv='1'")
    setup += ["", "uci commit dhcp", "/etc/init.d/dnsmasq restart", "echo 'dnsmasq updated'"]

    # nodes.txt: links per group first, then every other convertible node.
    used = {link for _, link in group_links.values() if link}
    node_out = []
    for group, (name, link) in group_links.items():
        node_out += ["# group: %s   (node: %s)" % (group, name), link or "# NOT CONVERTED", ""]
    node_out.append("# other nodes (optional spares)")
    for node in nodes:
        link = link_for(node) if node.get("protocol") != "_shunt" else None
        if link and link not in used:
            node_out.append(link)
    skipped = sum(1 for n in nodes if n.get("protocol") != "_shunt" and link_for(n) is None)
    if skipped:
        notes.append("%d node(s) were not exported (Hysteria2 with obfuscation, or a transport "
                     "daed 1.27.0 cannot dial)." % skipped)

    readme = [
        "daed configuration generated from passwall2 on %s" % args.target,
        "",
        "nodes.txt contains credentials. Keep it private and delete it after importing.",
        "",
        "Steps on the target router:",
        "  1. /usr/sbin/c2000max-update-geo     (same geosite/geoip source as passwall2)",
        "  2. Make sure passwall2 is disabled, then enable daed in LuCI and open :2023.",
        "  3. Import the links from nodes.txt. Create these groups and put the node",
        "     listed under each '# group:' header into it:",
    ] + ["       - %s  <- %s" % (g, n) for g, (n, _) in group_links.items()] + [
        "  4. Config: lan_interface = br-lan, wan_interface = empty, dial_mode = domain.",
        "     An empty wan_interface keeps the router's own traffic (NetBird included)",
        "     out of daed, like passwall2 with localhost proxy off.",
        "  5. Paste dns.dae into DNS and routing.dae into Routing, then apply.",
        "     (The files hold the section bodies only; daed adds the outer braces.)",
        "  Steps 3-5 can be done by: python3 daed-import.py <this directory>",
        "",
        "dns.dae hands these domains to the local dnsmasq. Run dnsmasq-setup.sh on the",
        "target router first (before step 2) so that it forwards them the same way:",
        "  ssh root@<target> sh -s < dnsmasq-setup.sh",
    ] + ["  %s" % d for d in local_domains] + ["", "Notes:"] + (["  - %s" % n for n in notes] or ["  none"])

    os.makedirs(args.outdir, exist_ok=True)
    for name, content, mode in (("routing.dae", routing, 0o644), ("dns.dae", dns, 0o644),
                                ("nodes.txt", node_out, 0o600), ("README.txt", readme, 0o644),
                                ("dnsmasq-setup.sh", setup, 0o755)):
        path = os.path.join(args.outdir, name)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode), "w", encoding="utf-8") as fh:
            fh.write("\n".join(content) + "\n")
    print("\n".join(readme))
    print("\nWrote %s/{routing.dae,dns.dae,nodes.txt,dnsmasq-setup.sh,README.txt}" % args.outdir)


if __name__ == "__main__":
    main()
