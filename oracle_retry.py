"""Keeps asking Oracle Cloud (Always Free) for the ScalX server until one is free.

Run every few minutes by the scheduled task "ScalXOracleRetry". Each run:
  - stops at once if the server already exists (its IP is in .cache/oracle_server.json),
  - makes sure a network with a public subnet exists (ports 22, 80, 443 open),
  - tries to create scalx-server (Ubuntu 22.04, VM.Standard.A1.Flex, 2 OCPU / 12 GB = Always Free)
    in each Frankfurt availability domain; "Out of capacity" -> try again next run.
Log: .cache/oracle_retry.log. Only the free A1 shape is ever requested.
"""
import json
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
CACHE = HERE / ".cache"
OUT = CACHE / "oracle_server.json"
LOG = CACHE / "oracle_retry.log"
NAME = "scalx-server"
SSH_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGiJV29cbexgtPts5jJ1oR9RBM5Xd6IaaqTd/ZDZrxL5 scalx-server"


def log(msg):
    CACHE.mkdir(exist_ok=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    if msg.startswith("SERVER READY"):
        tell(msg)


def tell(msg):
    """Server is ready: ScalX bell alert + Windows popup, so the user knows without checking."""
    try:
        with open(CACHE / "alerts_feed.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "bot": "Market Desk", "title": "Oracle server READY",
                                "body": f"{msg} - say 'cloud run' to move the bots"}) + "\n")
    except Exception:
        pass
    try:
        import subprocess
        subprocess.Popen(["msg", "*", f"ScalX: Oracle server is ready ({msg}). Tell Claude 'cloud run'."])
    except Exception:
        pass


def public_ip(cfg, inst, comp):
    cc = oci.core.ComputeClient(cfg)
    vn = oci.core.VirtualNetworkClient(cfg)
    for a in cc.list_vnic_attachments(comp, instance_id=inst.id).data:
        v = vn.get_vnic(a.vnic_id).data
        if v.public_ip:
            return v.public_ip
    return None


def ensure_subnet(cfg, comp):
    vn = oci.core.VirtualNetworkClient(cfg)
    for s in vn.list_subnets(comp).data:
        if s.lifecycle_state == "AVAILABLE" and not s.prohibit_public_ip_on_vnic:
            vcn = vn.get_vcn(s.vcn_id).data
            _open_ports(vn, vcn, comp)
            return s.id
    vcn = vn.create_vcn(oci.core.models.CreateVcnDetails(compartment_id=comp, cidr_block="10.0.0.0/16",
                                                          display_name="scalx-vcn", dns_label="scalx")).data
    vcn = oci.wait_until(vn, vn.get_vcn(vcn.id), "lifecycle_state", "AVAILABLE").data
    igw = vn.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
        compartment_id=comp, vcn_id=vcn.id, is_enabled=True, display_name="scalx-igw")).data
    oci.wait_until(vn, vn.get_internet_gateway(igw.id), "lifecycle_state", "AVAILABLE")
    vn.update_route_table(vcn.default_route_table_id, oci.core.models.UpdateRouteTableDetails(route_rules=[
        oci.core.models.RouteRule(destination="0.0.0.0/0", destination_type="CIDR_BLOCK", network_entity_id=igw.id)]))
    _open_ports(vn, vcn, comp)
    sn = vn.create_subnet(oci.core.models.CreateSubnetDetails(compartment_id=comp, vcn_id=vcn.id, cidr_block="10.0.0.0/24",
                                                               display_name="scalx-subnet", dns_label="pub")).data
    sn = oci.wait_until(vn, vn.get_subnet(sn.id), "lifecycle_state", "AVAILABLE").data
    log("network created")
    return sn.id


def _open_ports(vn, vcn, comp):
    sl = vn.get_security_list(vcn.default_security_list_id).data
    have = {(r.tcp_options.destination_port_range.min if r.tcp_options and r.tcp_options.destination_port_range else None)
            for r in sl.ingress_security_rules}
    rules = list(sl.ingress_security_rules)
    for port in (22, 80, 443):
        if port not in have:
            rules.append(oci.core.models.IngressSecurityRule(protocol="6", source="0.0.0.0/0", tcp_options=oci.core.models.TcpOptions(
                destination_port_range=oci.core.models.PortRange(min=port, max=port))))
    if len(rules) != len(sl.ingress_security_rules):
        vn.update_security_list(sl.id, oci.core.models.UpdateSecurityListDetails(ingress_security_rules=rules))


def main():
    if OUT.exists():
        return
    cfg = oci.config.from_file(str(Path.home() / ".oci" / "config"))
    comp = cfg["tenancy"]
    cc = oci.core.ComputeClient(cfg)
    for inst in cc.list_instances(comp).data:
        if inst.display_name == NAME and inst.lifecycle_state not in ("TERMINATED", "TERMINATING"):
            ip = public_ip(cfg, inst, comp)
            if inst.lifecycle_state == "RUNNING" and ip:
                OUT.write_text(json.dumps({"ip": ip, "id": inst.id, "at": datetime.now().isoformat()}), encoding="utf-8")
                log(f"SERVER READY {ip}")
            return
    subnet = ensure_subnet(cfg, comp)
    imgs = cc.list_images(comp, operating_system="Canonical Ubuntu", operating_system_version="22.04",
                          shape="VM.Standard.A1.Flex", sort_by="TIMECREATED", sort_order="DESC").data
    if not imgs:
        log("no Ubuntu 22.04 ARM image found"); return
    ads = oci.identity.IdentityClient(cfg).list_availability_domains(comp).data
    # Oracle allows about 3 tries per run (the 4th gets 429), so each run asks for ONE size and the next run for the other
    size = ((2, 12), (1, 6))[int(time.time() // 300) % 2]
    for ad, (cpu, mem) in [(a, size) for a in ads]:
        try:
            inst = cc.launch_instance(oci.core.models.LaunchInstanceDetails(
                compartment_id=comp, availability_domain=ad.name, display_name=NAME, shape="VM.Standard.A1.Flex",
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=cpu, memory_in_gbs=mem),
                source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=imgs[0].id, boot_volume_size_in_gbs=50),
                create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=subnet, assign_public_ip=True),
                metadata={"ssh_authorized_keys": SSH_KEY})).data
        except oci.exceptions.ServiceError as e:
            log(f"{ad.name[-4:]} {cpu}cpu: {e.status} {e.code} {str(e.message)[:80]}")
            if e.status == 429:
                return
            continue
        log(f"LAUNCHED in {ad.name} -> {inst.id}")
        oci.wait_until(cc, cc.get_instance(inst.id), "lifecycle_state", "RUNNING", max_wait_seconds=900)
        time.sleep(20)
        ip = public_ip(cfg, inst, comp)
        OUT.write_text(json.dumps({"ip": ip, "id": inst.id, "at": datetime.now().isoformat()}), encoding="utf-8")
        log(f"SERVER READY {ip}")
        return


if __name__ == "__main__":
    sys.path.insert(0, str(HERE / ".pylib"))       # Oracle SDK lives in the bot folder (visible to Task Scheduler)
    try:
        import oci
    except ImportError:
        log("oci SDK missing: python -m pip install --user oci"); sys.exit(1)
    try:
        main()
    except Exception as e:
        log(f"error: {type(e).__name__} {str(e)[:200]}")
