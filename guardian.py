import csv
import os
import re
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
        reasons.append("shutdown/down")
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

def init_csv(csv_file):
    if not os.path.exists(csv_file):
        with open(csv_file, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp", "cycle", "device", "code", "item", "expected", "actual", "status", "action"])

def main():
    policy = load_policy()
    devices = load_devices()
    xyz = str(policy["npm_xyz"])
    interval = policy["guardian"]["poll_interval"]
    csv_file = f"monitoring_log_{xyz}.csv"
    init_csv(csv_file)

    dev_names = ", ".join(d["name"] for d in devices)
    print(f"[GUARDIAN-{xyz}] monitoring {dev_names} every {interval}s")

    cycle = 0
    while True:
        cycle += 1
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{now_str}] === cycle {cycle} ===")

        t0 = time.time()
        results = poll_all(devices, policy)
        elapsed = time.time() - t0

        csv_rows = []
        for name, checks, err in results:
            if err:
                print(f"  [UNREACHABLE] {name}: {err}")
                csv_rows.append([now_str, cycle, name, "CONN", "ssh", "reachable", "UNREACHABLE", "UNREACHABLE", "NONE"])
                continue
            for code, item, expected, actual, status in checks:
                if status == "COMPLIANT":
                    print(f"  [OK] {name} {code} {item}")
                else:
                    print(f"  [DRIFT] {name} {code} {item}: expected {expected}, actual {actual}")
                csv_rows.append([now_str, cycle, name, code, item, expected, actual, status, "NONE"])

        print(f"  polled {len(devices)} devices in {elapsed:.1f}s")

        with open(csv_file, "a", newline="") as f:
            csv.writer(f).writerows(csv_rows)

        time.sleep(interval)

if __name__ == "__main__":
    main()

