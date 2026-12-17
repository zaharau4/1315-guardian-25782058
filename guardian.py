import csv
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import yaml
from netmiko import ConnectHandler

PLAYBOOK = "deploy_golden.yaml"
INVENTORY_FILE = "inventory.yaml"
POLICY_FILE = "desired_state.yaml"

def load_policy():
    with open(POLICY_FILE, "r") as f:
        return yaml.safe_load(f)

def load_devices():
    with open(INVENTORY_FILE, "r") as f:
        inv = yaml.safe_load(f)["all"]

    base_vars = inv.get("vars", {})
    devices = []
    for role, group in [("router", "routers"), ("switch", "switches")]:
        hosts = inv.get("children", {}).get(group, {}).get("hosts", {})
        for name, hvars in hosts.items():
            merged = {**base_vars, **(hvars or {})}
            devices.append({
                "name": name,
                "role": role,
                "netmiko": {
                    "device_type": "cisco_ios",
                    "host": merged["ansible_host"],
                    "username": merged["ansible_user"],
                    "password": merged["ansible_password"],
                    "secret": merged.get("ansible_become_password", merged["ansible_password"]),
                },
            })
    return devices

def check_hostname(prompt, name, xyz):
    expected = f"{name}-{xyz}"
    actual = prompt.strip().rstrip("#>")
    status = "COMPLIANT" if actual == expected else "DRIFT"
    return ("GS-01", "hostname", expected, actual, status)

def check_syslog(run_cfg, syslog_ip):
    expected = f"logging host {syslog_ip}"
    found = re.search(rf"^logging host {re.escape(syslog_ip)}\b", run_cfg, re.MULTILINE)
    actual = "present" if found else "missing"
    status = "COMPLIANT" if found else "DRIFT"
    return ("GS-02", "syslog", expected, actual, status)

def check_loopback(ip_brief, run_lo, lo_policy):
    lo_name = lo_policy["name"]
    expected = f"up + {lo_policy['ip']} + {lo_policy['description']}"
    up_ok = bool(re.search(rf"^{re.escape(lo_name)}\s+.*\bup\s+up", ip_brief, re.MULTILINE | re.IGNORECASE))
    ip_ok = f"ip address {lo_policy['ip']} {lo_policy['mask']}" in run_lo
    desc_ok = f"description {lo_policy['description']}" in run_lo

    if up_ok and ip_ok and desc_ok:
        return ("GS-03", lo_name, expected, "OK", "COMPLIANT")

    reasons = []
    if not up_ok:
        reasons.append("shutdown")
    if not ip_ok:
        reasons.append("wrong/missing ip")
    if not desc_ok:
        m = re.search(r"description\s+(.+)", run_lo)
        reasons.append(f"desc={m.group(1).strip()}" if m else "missing desc")
    return ("GS-03", lo_name, expected, ", ".join(reasons), "DRIFT")

def check_vlan(vlan_out, vlan_policy):
    vid = str(vlan_policy["id"])
    vname = vlan_policy["name"]
    expected = vname
    m = re.search(rf"^{vid}\s+(\S+)", vlan_out, re.MULTILINE)
    if not m:
        return ("GS-04", f"VLAN {vid}", expected, "missing", "DRIFT")
    actual = m.group(1)
    if actual == vname:
        return ("GS-04", f"VLAN {vid}", expected, actual, "COMPLIANT")
    return ("GS-04", f"VLAN {vid}", expected, f"renamed to {actual}", "DRIFT")

def poll_device(dev, policy):
    name = dev["name"]
    xyz = str(policy["npm_xyz"])
    try:
        with ConnectHandler(**dev["netmiko"]) as conn:
            conn.enable()
            prompt = conn.find_prompt()
            run_cfg = conn.send_command("show running-config | include logging host")

            checks = [
                check_hostname(prompt, name, xyz),
                check_syslog(run_cfg, policy["syslog_server"]),
            ]

            if dev["role"] == "router":
                lo = policy["router_policy"]["loopback"]
                ip_brief = conn.send_command("show ip interface brief")
                run_lo = conn.send_command(f"show running-config interface {lo['name']}")
                checks.append(check_loopback(ip_brief, run_lo, lo))
            else:

                vlan_out = conn.send_command("show vlan brief")
                checks.append(check_vlan(vlan_out, policy["switch_policy"]["critical_vlan"]))

            return (name, checks, None)
    except Exception as e:

        return (name, [], str(e))

def poll_all(devices, policy):
    with ThreadPoolExecutor(max_workers=len(devices)) as pool:
        return list(pool.map(lambda d: poll_device(d, policy), devices))

def run_ansible(hosts):
    limit_str = ",".join(sorted(hosts))
    cmd = ["ansible-playbook", "-i", INVENTORY_FILE, PLAYBOOK, "--limit", limit_str]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        out = p.stdout + "\n" + p.stderr
        if "PLAY RECAP" in out:
            recap = "PLAY RECAP" + out.split("PLAY RECAP")[-1].strip()
        else:
            recap = out.strip()
        return p.returncode, recap
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT after 300s"

def init_csv(csv_file):
    if not os.path.exists(csv_file):
        with open(csv_file, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp", "cycle", "device", "code", "item", "expected", "actual", "status", "action"])

def append_report(report_file, text):
    with open(report_file, "a") as f:
        f.write(text + "\n")

def main():
    policy = load_policy()
    devices = load_devices()
    xyz = str(policy["npm_xyz"])
    interval = policy["guardian"]["poll_interval"]
    max_attempts = policy["guardian"]["max_heal_attempts"]
    csv_file = f"monitoring_log_{xyz}.csv"
    report_file = f"incident_report_{xyz}.md"
    init_csv(csv_file)

    dev_names = ", ".join(d["name"] for d in devices)
    print(f"[GUARDIAN-{xyz}] monitoring {dev_names} every {interval}s")

    cycle = 0
    incident = None
    incident_counter = 0

    while True:
        cycle += 1
        now_ts = time.time()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        now_hms = datetime.now().strftime("%H:%M:%S")
        print(f"\n[{now_str}] === cycle {cycle} ===")

        t0 = time.time()
        results = poll_all(devices, policy)
        elapsed = time.time() - t0

        drifted_rows = []
        drifted_hosts = set()
        any_unreachable = False
        parsed_rows = []

        for name, checks, err in results:
            if err:
                any_unreachable = True
                print(f"  [UNREACHABLE] {name}: {err}")
                parsed_rows.append([now_str, cycle, name, "CONN", "ssh", "reachable", "UNREACHABLE", "UNREACHABLE", "NONE"])
                continue
            for code, item, expected, actual, status in checks:
                if status == "COMPLIANT":
                    print(f"  [OK] {name} {code} {item}")
                else:
                    print(f"  [DRIFT] {name} {code} {item}: expected {expected}, actual {actual}")
                    drifted_rows.append((name, code, item, actual))
                    drifted_hosts.add(name)
                parsed_rows.append([now_str, cycle, name, code, item, expected, actual, status, "NONE"])

        print(f"  polled {len(devices)} devices in {elapsed:.1f}s")

        drift_action = "NONE"
        recovered_keys = set()

        if drifted_rows:
            if incident is None:
                incident_counter += 1
                incident = {
                    "id": incident_counter,
                    "start_ts": now_ts,
                    "attempts": 0,
                    "escalated": False,
                    "drifted_keys": set(),
                }
                lines = [f"\n## Incident #{incident['id']} - detected {now_str}", "| Device | Code | Item | Actual |", "|---|---|---|---|"]
                for d_name, d_code, d_item, d_act in drifted_rows:
                    lines.append(f"| {d_name} | {d_code} | {d_item} | {d_act} |")
                append_report(report_file, "\n".join(lines))

            for d_name, d_code, _, _ in drifted_rows:
                incident["drifted_keys"].add((d_name, d_code))

            if incident["attempts"] < max_attempts:
                incident["attempts"] += 1
                limit_list = sorted(drifted_hosts)
                print(f"  [AUTO-HEAL] attempt {incident['attempts']}/{max_attempts}: {PLAYBOOK} --limit {','.join(limit_list)}")
                rc, recap = run_ansible(limit_list)
                for line in recap.splitlines():
                    print(f"    {line}")
                append_report(
                    report_file,
                    f"\n### Remediation attempt {incident['attempts']}\n`ansible-playbook -i {INVENTORY_FILE} {PLAYBOOK} --limit {','.join(limit_list)}` -> exit {rc}\n```\n{recap}\n```",
                )
                drift_action = "TRIGGER_ANSIBLE"
            else:
                print("  [ESCALATE] auto-heal limit reached, waiting for a human")
                if not incident["escalated"]:
                    incident["escalated"] = True
                    append_report(
                        report_file,
                        f"\n### Escalation ({now_str})\nStill drifting after {max_attempts} remediation attempts.",
                    )
                drift_action = "ESCALATE_HUMAN"

        elif incident is not None and not any_unreachable:
            ttr = int(round(now_ts - incident["start_ts"]))
            print(f"  [RECOVERED] incident #{incident['id']} closed, time to recover {ttr}s")
            append_report(
                report_file,
                f"\n### Verified recovered ({now_hms})\nTime to recover: {ttr} s after {incident['attempts']} attempt(s).",
            )
            recovered_keys = incident["drifted_keys"]
            incident = None

        for row in parsed_rows:
            r_dev, r_code, r_status = row[2], row[3], row[7]
            if r_status == "DRIFT":
                row[8] = drift_action
            elif (r_dev, r_code) in recovered_keys:
                row[8] = "VERIFIED_RECOVERED"

        with open(csv_file, "a", newline="") as f:
            csv.writer(f).writerows(parsed_rows)

        time.sleep(interval)

if __name__ == "__main__":
    main()

