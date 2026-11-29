#!/usr/bin/env python3
"""Load a passwall2-to-daed.py output directory into a running daed.

    python3 daed-import.py daed-config --url http://192.168.61.1:2023

Asks for the daed panel login, then: imports the nodes, creates the groups
named in nodes.txt (each ends up holding exactly its node), sets the options, adds the DNS and routing
texts as new entries, selects them and restarts the proxy. Existing entries
are kept, and the previous DNS/routing selection is restored if that fails.
"""
import argparse
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import unquote

Q_TOKEN = "query($u: String!, $p: String!) { token(username: $u, password: $p) }"
Q_USERS = "query { numberUsers }"
M_USER = "mutation($u: String!, $p: String!) { createUser(username: $u, password: $p) }"
Q_STATE = """query {
  nodes(first: 2000) { edges { id name link } }
  groups { id name nodes { id name } }
  configs { id name selected }
  dnss { id name selected }
  routings { id name selected }
}"""
M_IMPORT = """mutation($args: [ImportArgument!]!) {
  importNodes(rollbackError: false, args: $args) { link error node { id name } }
}"""
M_GROUP = "mutation($name: String!) { createGroup(name: $name, policy: min_moving_avg) { id name } }"
M_GROUP_ADD = "mutation($id: ID!, $nodes: [ID!]!) { groupAddNodes(id: $id, nodeIDs: $nodes) }"
M_GROUP_DEL = "mutation($id: ID!, $nodes: [ID!]!) { groupDelNodes(id: $id, nodeIDs: $nodes) }"
M_CONFIG_NEW = "mutation($g: globalInput) { createConfig(name: \"c2000max\", global: $g) { id } }"
M_CONFIG_SET = "mutation($id: ID!, $g: globalInput!) { updateConfig(id: $id, global: $g) { id } }"
M_CONFIG_SEL = "mutation($id: ID!) { selectConfig(id: $id) }"
M_DNS_NEW = "mutation($name: String, $text: String) { createDns(name: $name, dns: $text) { id } }"
M_DNS_SEL = "mutation($id: ID!) { selectDns(id: $id) }"
M_ROUTING_NEW = "mutation($name: String, $text: String) { createRouting(name: $name, routing: $text) { id } }"
M_ROUTING_SEL = "mutation($id: ID!) { selectRouting(id: $id) }"
M_RUN = "mutation { run(dry: false) }"
M_STOP = "mutation { run(dry: true) }"

# An empty wan_interface keeps the router's own traffic out of daed.
# Per-connection info logging costs CPU and flash writes on a small router.
GLOBAL = {"lanInterface": ["br-lan"], "wanInterface": [], "dialMode": "domain", "logLevel": "warn"}
# Loading a rule set can take minutes on a two-core router under memory pressure.
RUN_TIMEOUT = 900


class Daed:
    def __init__(self, url):
        self.url = url.rstrip("/") + "/graphql"
        self.token = None

    def call(self, query, variables=None, timeout=120):
        body = json.dumps({"query": query, "variables": variables or {}}).encode()
        req = urllib.request.Request(self.url, body, {"Content-Type": "application/json"})
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                reply = json.load(resp)
        except TimeoutError:
            raise RuntimeError("no answer from daed within %d s" % timeout)
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, TimeoutError):
                raise RuntimeError("no answer from daed within %d s" % timeout)
            sys.exit("Cannot reach daed at %s: %s" % (self.url, exc))
        if reply.get("errors"):
            raise RuntimeError("; ".join(e.get("message", "?") for e in reply["errors"]))
        return reply["data"]


def read_nodes(path):
    """[(group or None, name, link)] from nodes.txt."""
    out, group = [], None
    for line in open(path, encoding="utf-8"):
        line = line.strip()
        if line.startswith("# group:"):
            group = line.split(":", 1)[1].split("(")[0].strip()
        elif line.startswith("#"):
            group = None
        elif line:
            out.append((group, unquote(line.rsplit("#", 1)[-1]), line))
            group = None
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("directory", help="output directory of passwall2-to-daed.py")
    ap.add_argument("--url", default="http://192.168.61.1:2023", help="daed panel address")
    ap.add_argument("--user", help="daed user name (asked when omitted)")
    args = ap.parse_args()

    wanted = read_nodes(os.path.join(args.directory, "nodes.txt"))
    texts = {}
    for name in ("dns.dae", "routing.dae"):
        with open(os.path.join(args.directory, name), encoding="utf-8") as fh:
            texts[name] = fh.read()

    daed = Daed(args.url)
    try:
        fresh = daed.call(Q_USERS)["numberUsers"] == 0
    except RuntimeError as exc:
        sys.exit("daed does not answer: %s" % exc)
    if fresh:
        print("This daed has no account yet; one is created with what you enter now.")
    user = args.user or input("daed user: ")
    password = getpass.getpass("daed password: ")
    try:
        if fresh:
            daed.token = daed.call(M_USER, {"u": user, "p": password})["createUser"]
        else:
            daed.token = daed.call(Q_TOKEN, {"u": user, "p": password})["token"]
    except RuntimeError as exc:
        sys.exit("Login failed: %s" % exc)

    state = daed.call(Q_STATE)
    node_id = {n["name"]: n["id"] for n in state["nodes"]["edges"]}

    # Nodes: import what is not there yet (matched by name).
    new = [{"link": link, "tag": name} for _, name, link in wanted if name not in node_id]
    if new:
        for res in daed.call(M_IMPORT, {"args": new})["importNodes"]:
            if res["error"] or not res["node"]:
                print("  node not imported: %s" % (res["error"] or "unknown error"))
            else:
                node_id[res["node"]["name"]] = res["node"]["id"]
    print("nodes: %d imported, %d already present" % (len(new), len(wanted) - len(new)))

    # Groups named in nodes.txt, each with its node.
    groups = {g["name"]: g for g in state["groups"]}
    for group, name, _ in wanted:
        if not group:
            continue
        if name not in node_id:
            sys.exit("Group %s needs node '%s', which is missing. Nothing was applied." % (group, name))
        if group not in groups:
            created = daed.call(M_GROUP, {"name": group})["createGroup"]
            groups[group] = {"id": created["id"], "nodes": []}
        members = groups[group]["nodes"]
        if name not in [n["name"] for n in members]:
            daed.call(M_GROUP_ADD, {"id": groups[group]["id"], "nodes": [node_id[name]]})
        # The group must hold exactly this node, or daed may pick another one.
        others = [n for n in members if n["name"] != name]
        if others:
            daed.call(M_GROUP_DEL, {"id": groups[group]["id"], "nodes": [n["id"] for n in others]})
        print("group %s <- %s%s" % (group, name,
                                    "  (removed from group: %s)" % ", ".join(n["name"] for n in others)
                                    if others else ""))

    # Global options on the selected config, or on a new one.
    selected = [c for c in state["configs"] if c["selected"]]
    if selected:
        daed.call(M_CONFIG_SET, {"id": selected[0]["id"], "g": GLOBAL})
    else:
        cid = daed.call(M_CONFIG_NEW, {"g": GLOBAL})["createConfig"]["id"]
        daed.call(M_CONFIG_SEL, {"id": cid})
    print("config: lan_interface=br-lan, wan_interface empty, dial_mode=domain, log_level=warn")

    # DNS and routing as new entries; remember the old selection for rollback.
    stamp = time.strftime("%m%d-%H%M")
    old_dns = [d["id"] for d in state["dnss"] if d["selected"]]
    old_routing = [r["id"] for r in state["routings"] if r["selected"]]
    try:
        dns_id = daed.call(M_DNS_NEW, {"name": "home-" + stamp, "text": texts["dns.dae"]})["createDns"]["id"]
        routing_id = daed.call(M_ROUTING_NEW, {"name": "home-" + stamp,
                                               "text": texts["routing.dae"]})["createRouting"]["id"]
    except RuntimeError as exc:
        sys.exit("daed rejected the DNS or routing text; nothing was switched: %s" % exc)
    # Stop first: a reload keeps the old rule set in memory while the new one
    # loads, which a 512 MiB router cannot afford.
    try:
        daed.call(M_STOP, timeout=RUN_TIMEOUT)
    except RuntimeError as exc:
        print("Stopping the proxy failed (%s); continuing." % exc)
    daed.call(M_DNS_SEL, {"id": dns_id})
    daed.call(M_ROUTING_SEL, {"id": routing_id})

    print("starting daed with the new rules, this can take a few minutes...")
    try:
        daed.call(M_RUN, timeout=RUN_TIMEOUT)
    except RuntimeError as exc:
        print("Start failed: %s" % exc)
        if old_dns and old_routing:
            daed.call(M_DNS_SEL, {"id": old_dns[0]})
            daed.call(M_ROUTING_SEL, {"id": old_routing[0]})
            try:
                daed.call(M_RUN, timeout=RUN_TIMEOUT)
                print("Restored the previous DNS and routing selection.")
            except RuntimeError as exc2:
                print("Restoring the previous selection also failed: %s" % exc2)
        sys.exit(1)
    print("daed is running with DNS and routing 'home-%s'." % stamp)


if __name__ == "__main__":
    main()
