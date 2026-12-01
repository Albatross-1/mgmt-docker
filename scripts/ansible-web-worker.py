"""VMware controller for the management Ansible workspace."""

import argparse
import fcntl
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from app.ansible_workflow import DeploymentStore, WorkflowError, pinned_source
from app.deployment_console import ConsoleSpool, spool_path

SCRIPTS = Path(__file__).resolve().parent
SERVICE_STEPS = ("postgresql", "fastapi", "nginx")
SERVICE_TARGETS = {"postgresql": ("db:db_restore", 5432), "fastapi": ("api", 8000), "nginx": ("web", 80)}
CALLBACK_STEPS = ("preflight", "prepare_hosts", "telegraf", "scap", *SERVICE_STEPS, "initial_backup")


class Blocked(RuntimeError):
    def __init__(self, code, step=None):
        super().__init__(code)
        self.step = step


def command(arguments, *, timeout=45, env=None, capture=True):
    return subprocess.run(
        arguments, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, timeout=timeout, env=env, check=True,
    ).stdout


def read_json(arguments, **options):
    return json.loads(command(arguments, **options))


def materialize(root, files):
    root.mkdir()
    root.chmod(0o755)
    for name, content in files.items():
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Invalid source path")
        destination = root / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
    for folder in root.rglob("*"):
        folder.chmod(0o755 if folder.is_dir() else 0o644)


def replace_profile(path, content):
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(content.encode())
            file.flush()
            os.fsync(file.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load_source(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Stack:
    def __init__(self, worker, stack_id):
        self.worker = worker
        self.id = stack_id
        self.config = worker.config["stacks"][stack_id]
        self.terraform = Path(self.config["terraform_root"])
        self.device = self.config["vpn_device"]
        self.transport = self.config.get("management_transport", "vpn")
        if self.transport not in {"ssm", "vpn"}:
            raise ValueError("Unsupported management transport")
        self.project = self.config["project"]
        self.region = self.config["region"]
        self.network = ipaddress.IPv4Network(self.config["vpc_cidr"])
        self.known_hosts = ""
        self.environment = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": worker.config["controller_home"],
            "AWS_CONFIG_FILE": self.config["aws_config"],
            "AWS_SHARED_CREDENTIALS_FILE": self.config["aws_credentials"],
            "AWS_REGION": self.region,
            "AWS_DEFAULT_REGION": self.region,
            "AWS_EC2_METADATA_DISABLED": "true",
            "AWS_PROFILE": self.config.get("aws_profile", "default"),
        }

    @contextmanager
    def reserve(self, wait=0):
        lock_path = Path(self.config["execution_lock"])
        with lock_path.open("a+b") as lock:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise Blocked("terraform_busy") from None
                    time.sleep(0.2)
            manual_lock = self.worker.ops / "inventory" / f".deploy-example-services-{self.id}.lock"
            with manual_lock.open("a+b") as manual:
                try:
                    fcntl.flock(manual, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise Blocked("deployment_busy") from None
                yield

    def as_controller(self, *arguments):
        return ["runuser", "-u", self.worker.config["controller_user"], "--", "env",
                *(f"{name}={value}" for name, value in self.environment.items()), *arguments]

    def aws(self, service, operation, *arguments):
        try:
            return read_json(self.as_controller("aws", service, operation, *arguments,
                                                "--region", self.region, "--output", "json", "--no-cli-pager",
                                                "--no-cli-auto-prompt", "--cli-connect-timeout", "5", "--cli-read-timeout", "10"))
        except (subprocess.SubprocessError, OSError, ValueError):
            raise Blocked("aws_lookup_failed") from None

    def state(self):
        if (self.terraform / ".terraform.tfstate.lock.info").exists():
            raise Blocked("terraform_busy")
        state = (self.terraform / "terraform.tfstate").read_bytes()
        if json.loads(state).get("lineage") != self.config["lineage"]:
            raise Blocked("terraform_scope")
        return state

    def outputs(self):
        state = self.state()
        outputs = read_json(self.as_controller("terraform", f"-chdir={self.terraform}", "output", "-json"))
        if not outputs:
            raise Blocked("terraform_outputs_missing")
        values = {name: item["value"] for name, item in outputs.items()}
        scope = values.get("management_env", {})
        vpc, endpoint = values.get("vpc_id"), values.get("client_vpn_id")
        if scope.get("AWS_REGION") != self.region or scope.get("MGMT_AWS_PROJECT") != self.project:
            raise Blocked("terraform_scope")
        if not isinstance(vpc, str) or not re.fullmatch(r"vpc-[a-f0-9]{8,17}", vpc):
            raise Blocked("terraform_outputs_missing")
        if self.transport == "vpn" and (
            not isinstance(endpoint, str) or not re.fullmatch(r"cvpn-endpoint-[a-f0-9]{8,17}", endpoint)
        ):
            raise Blocked("vpn_output_missing")
        if self.aws("sts", "get-caller-identity").get("Account") != self.config["aws_account_id"]:
            raise Blocked("terraform_scope")
        vpcs = self.aws("ec2", "describe-vpcs", "--vpc-ids", vpc).get("Vpcs", [])
        if len(vpcs) != 1 or vpcs[0].get("CidrBlock") != str(self.network) or not self.tagged(vpcs[0]):
            raise Blocked("terraform_scope")
        return state, outputs, vpc, endpoint

    def tagged(self, resource):
        return any(tag["Key"] == "Project" and tag["Value"] == self.project for tag in resource.get("Tags", []))

    def live_nodes(self):
        if self.aws("sts", "get-caller-identity").get("Account") != self.config["aws_account_id"]:
            raise Blocked("terraform_scope")
        response = self.aws(
            "ec2", "describe-instances", "--filters", f"Name=tag:Project,Values={self.project}",
            "Name=tag:Role,Values=db,db_restore,api,web",
            "Name=instance-state-name,Values=pending,running,stopping,stopped,shutting-down",
        )
        return {node["InstanceId"]: node for group in response["Reservations"] for node in group["Instances"]}

    def active_database(self, outputs, targets):
        recovery = outputs.get("database_recovery", {}).get("value")
        if not recovery:
            return next(node for node, (_, role) in targets.items() if role == "db")
        hostname = outputs["db_hostname"]["value"].rstrip(".") + "."
        result = self.aws("route53", "list-resource-record-sets", "--hosted-zone-id", recovery["hosted_zone_id"],
                          "--start-record-name", hostname, "--start-record-type", "A", "--max-items", "1")
        records = result["ResourceRecordSets"]
        if records and records[0]["Name"] == hostname and records[0]["Type"] == "A":
            values = [record["Value"] for record in records[0]["ResourceRecords"]]
            active = [node for node, (address, role) in targets.items() if role in {"db", "db_restore"} and address in values]
            if len(active) == len(values) == 1:
                return active[0]
        raise Blocked("database_target_unavailable")

    def refresh_profile(self, vpc, endpoint):
        endpoints = self.aws("ec2", "describe-client-vpn-endpoints", "--client-vpn-endpoint-ids", endpoint)
        listed = endpoints.get("ClientVpnEndpoints", [])
        if len(listed) != 1:
            raise Blocked("vpn_scope")
        item = listed[0]
        hostname = f"{endpoint}.prod.clientvpn.{self.region}.amazonaws.com"
        if (
            item.get("VpcId") != vpc or item.get("ClientVpnEndpointId") != endpoint or not self.tagged(item)
            or item.get("TransportProtocol") != "tcp" or item.get("VpnPort") != 443 or item.get("SplitTunnel") is not True
            or item.get("DnsName", "").removeprefix("*.") != hostname
        ):
            raise Blocked("vpn_scope")
        if item.get("Status", {}).get("Code") != "available":
            raise Blocked("vpn_pending")
        routes = self.aws("ec2", "describe-client-vpn-routes", "--client-vpn-endpoint-id", endpoint).get("Routes", [])
        rules = self.aws("ec2", "describe-client-vpn-authorization-rules", "--client-vpn-endpoint-id",
                         endpoint).get("AuthorizationRules", [])
        if not any(route.get("DestinationCidr") == str(self.network) and route.get("Status", {}).get("Code") == "active"
                   for route in routes) or not any(
            rule.get("DestinationCidr") == str(self.network) and rule.get("Status", {}).get("Code") == "active"
            for rule in rules
        ):
            raise Blocked("vpn_pending")
        profile = Path(self.config["vpn_profile"])
        old = profile.read_text(encoding="utf-8")
        remote = re.findall(r"^remote\s+(\S+)\s+(\d+)\s*$", old, re.M)
        if (
            len(remote) != 1 or remote[0][1] != "443"
            or not re.search(rf"^dev\s+{re.escape(self.device)}\s*$", old, re.M)
            or not re.search(r"^proto\s+tcp(?:-client)?\s*$", old, re.M)
            or not re.search(r"^remote-cert-tls\s+server\s*$", old, re.M)
        ):
            raise Blocked("vpn_profile_invalid")
        updated = re.sub(r"^remote[ \t]+[^\n]+", f"remote {hostname} 443", old, flags=re.M)
        managed = ('pull-filter ignore "route "', 'pull-filter ignore "redirect-gateway"')
        updated = "\n".join(line for line in updated.splitlines() if
                            line not in (*managed, "route-nopull") and not line.startswith("route "))
        updated += "\n" + "\n".join((*managed, f"route {self.network.network_address} {self.network.netmask}")) + "\n"
        service = f"openvpn-client@albatross-{self.id}.service"
        if updated != old:
            backup = profile.with_suffix(".conf.previous")
            replace_profile(backup, old)
            replace_profile(profile, updated)
            try:
                command(["systemctl", "restart", service], capture=False)
            except subprocess.SubprocessError:
                replace_profile(profile, old)
                command(["systemctl", "restart", service], capture=False)
                raise Blocked("vpn_start_failed") from None
        elif subprocess.run(["systemctl", "is-active", "--quiet", service]).returncode:
            command(["systemctl", "start", service], capture=False)
        return hostname, remote[0][0] != hostname

    def inventory(self, outputs, vpc, root):
        try:
            files = self.worker.sync.deployment_files(outputs, self.worker.ops)
            inventory = json.loads(files["deployment.json"])
            groups = inventory["all"]["children"]
            targets = {}
            if len(groups.get("db", {}).get("hosts", {})) != 1 or any(
                not groups.get(role, {}).get("hosts") for role in ("api", "web")
            ):
                raise ValueError("Missing workload")
            for role, group in groups.items():
                for node_id, host in group["hosts"].items():
                    address = host["ansible_host"]
                    if ipaddress.IPv4Address(address) not in self.network or host["ansible_port"] != 22:
                        raise ValueError("Invalid SSH path")
                    host["ansible_private_key_file"] = "/credentials/ssh"
                    host["ansible_ssh_common_args"] = (
                        "-o StrictHostKeyChecking=yes -o UserKnownHostsFile=/runtime/known-hosts "
                        f"-o GlobalKnownHostsFile=/dev/null -o HostKeyAlias={node_id} "
                        "-o IdentitiesOnly=yes -o BatchMode=yes -o ForwardAgent=no"
                    )
                    targets[node_id] = (address, role)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise Blocked("inventory_mismatch") from None
        live = self.live_nodes()
        if targets.keys() != live.keys() or any(
            node.get("VpcId") != vpc or not self.tagged(node) or node.get("PrivateIpAddress") != targets[node_id][0]
            or node.get("State", {}).get("Name") != "running"
            or not any(tag["Key"] == "Role" and tag["Value"] == targets[node_id][1] for tag in node.get("Tags", []))
            for node_id, node in live.items()
        ):
            raise Blocked("inventory_mismatch")
        contents = root / "deployment.json"
        contents.write_text(json.dumps(inventory), encoding="utf-8")
        contents.chmod(0o644)
        return targets

    def enroll(self, vpc, targets, root):
        location = root / "known-hosts"
        try:
            if self.known_hosts:
                location.write_text(self.known_hosts, encoding="utf-8")
            keys, _ = self.worker.enrollment.enroll_host_keys(
                location, region=self.region, project=self.project, vpc_id=vpc,
                targets=targets, environment=self.environment,
            )
            # Keep keys for the current EC2 identities across observation cycles.
            keys = keys or self.known_hosts
            self.known_hosts = "".join(line + "\n" for line in keys.splitlines() if line.split()[0] in targets)
            location.write_text(self.known_hosts, encoding="utf-8")
            location.chmod(0o644)
        except (OSError, ValueError) as exc:
            raise Blocked("ssh_keys_unavailable") from exc

    def verify_routes(self, targets):
        deadline = time.monotonic() + 90
        addresses = [address for address, _ in targets.values()]
        while time.monotonic() < deadline:
            ready = True
            for address in addresses:
                try:
                    route = read_json(["ip", "-j", "route", "get", address])
                    ready = ready and bool(route) and route[0].get("dev") == self.device
                except (subprocess.SubprocessError, OSError, ValueError):
                    ready = False
            if ready:
                for address in addresses:
                    try:
                        with socket.create_connection((address, 22), timeout=2):
                            pass
                    except OSError:
                        ready = False
                        break
            if ready:
                return
            time.sleep(3)
        raise Blocked("vpn_private_ssh_unreachable")

    @contextmanager
    def connections(self, vpc, targets, root):
        if self.transport == "vpn":
            self.verify_routes(targets)
            self.enroll(vpc, targets, root)
            yield {}
            return

        transport = self.worker.ssm
        try:
            with transport.Forwarding(self, root) as forwards:
                forwards.wait_online(targets)
                keys = {parts[0]: " ".join(parts[1:]) for line in self.known_hosts.splitlines()
                        if len(parts := line.split()) == 3 and parts[0] in targets}
                if missing := targets.keys() - keys.keys():
                    keys.update(forwards.read_host_keys(missing))
                self.known_hosts = "".join(f"{node} {keys[node]}\n" for node in sorted(targets))
                known_hosts = root / "known-hosts"
                known_hosts.write_text(self.known_hosts, encoding="utf-8")
                known_hosts.chmod(0o644)
                yield forwards.start(targets)
        except transport.TransportError as exc:
            raise Blocked(str(exc), "transport") from None


class Worker:
    def __init__(self, config):
        self.config = config
        self.ops = Path(config["ops"])
        self.console = Path(config["console_dir"])
        self.workspace = DeploymentStore(config["workspace_state"])
        workspace_id = hashlib.sha256(str(Path(config["workspace_state"]).resolve()).encode()).hexdigest()
        self.container_scope = f"io.albatross.ansible-workspace={workspace_id}"
        self.source = Path(config["ansible_source"])
        self.revision = config["source_revision"]
        self.sync = load_source("terraform_sync", SCRIPTS.parent / "sync-terraform.py")
        self.enrollment = load_source("ssh_enrollment", SCRIPTS.parent / "ssh_enrollment.py")
        self.ssm = load_source("ssm_transport", SCRIPTS / "ssm-transport.py")
        self.releases = load_source("github_release_assets", SCRIPTS / "github-release-assets.py")
        self.uid = config["container_uid"]
        os.chown(self.workspace.path, *(int(part) for part in self.uid.split(":")))
        self.workspace.path.chmod(0o660)
        self.docker = config["docker"]
        self.image = config["ansible_image"]
        self.stacks = {key: Stack(self, key) for key in config["stacks"]}
        scopes = list(self.stacks.values())
        for index, stack in enumerate(scopes):
            for other in scopes[index + 1:]:
                if stack.network.overlaps(other.network) or stack.device == other.device or stack.project == other.project:
                    raise ValueError("Ansible stack VPN scopes overlap")

    @staticmethod
    def bind(source, destination, writable=False):
        return ["-v", f"{source}:{destination}:{'rw' if writable else 'ro'}"]

    def container(self, name, network, files, env, mounts, entry, args):
        launch = [
            self.docker, "run", "--rm", "--pull", "never", "--name", name, "--network", network,
            "--user", self.uid, "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--security-opt", "label=disable", "--pids-limit", "120", "--memory", "768m", "--cpus", "2",
            "--log-driver", "none", "--label", "io.albatross.ansible-web=1",
            "--label", self.container_scope,
            "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777,size=384m",
            "-w", "/input", "-e", "HOME=/tmp", "-e", "PYTHONDONTWRITEBYTECODE=1",
            "-e", "ANSIBLE_CONFIG=/trusted/ansible.cfg", "-e", "ANSIBLE_NOCOLOR=1",
            *self.bind(files, "/input"), *self.bind(SCRIPTS / "web-deploy-ansible.cfg", "/trusted/ansible.cfg"),
        ]
        for key, value in env.items():
            launch.extend(("-e", f"{key}={value}"))
        for mount in mounts:
            launch.extend(self.bind(*mount))
        return [*launch, "--entrypoint", entry, self.image, *args]

    def remove_container(self, name):
        subprocess.run([self.docker, "rm", "-f", name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)

    def remove_abandoned_containers(self):
        containers = command([self.docker, "ps", "-aq", "--filter", f"label={self.container_scope}"]).decode()
        for ident in containers.splitlines():
            if re.fullmatch(r"[0-9a-f]{12,64}", ident):
                self.remove_container(ident)

    def exec_playbook(self, run, stack, root, dispatch, tag=None, on_tick=None, variables=None):
        snapshot = root / "source"
        recovery = Path(stack.config["vault"])
        password = Path(stack.config["vault_password"])
        artifacts = Path(self.config["artifacts"])
        inventory = root / "deployment.json"
        if dispatch == "/trusted/verify.yml" and tag != "identity" and (root / "active-db.json").exists():
            inventory = root / "active-db.json"
        mounts = [
            (inventory, "/runtime/deployment.json"), (root / "known-hosts", "/runtime/known-hosts"),
            (stack.config["ssh_key"], "/credentials/ssh"), (recovery, "/credentials/vars"),
            (password, "/credentials/password"), (root / "progress", "/runtime/progress", True),
            (snapshot / "callback_plugins", "/trusted/callback_plugins"),
            (snapshot / "verify-example-deployment.yml", "/trusted/verify.yml"),
            (SCRIPTS / "example-service-lifecycle.yml", "/trusted/lifecycle.yml"),
            (artifacts / "uv", "/assets/uv"), (artifacts / "telegraf", "/assets/telegraf"),
        ]
        if not self.config.get("github_releases"):
            mounts.extend(((self.config["web_build"], "/assets/web"), (self.config["api_source"], "/assets/api")))
        release_socket = root / "github.sock"
        if dispatch == "deploy.yml" and release_socket.is_socket():
            mounts.append((release_socket, "/runtime/github.sock"))
        env = {}
        if dispatch == "deploy.yml":
            env = {
                "ANSIBLE_CALLBACK_PLUGINS": "/trusted/callback_plugins", "ANSIBLE_CALLBACKS_ENABLED": "albatross_progress",
                "ALBATROSS_PROGRESS_DIR": "/runtime/progress", "ALBATROSS_PROGRESS_RUN_ID": run["run_id"],
                "ALBATROSS_PROGRESS_VPC_ID": run["vpc_id"], "ALBATROSS_PROGRESS_INVENTORY_SET": stack.project,
            }
        extra = {
            "api_source_dir": "/assets/api", "web_build_dir": "/assets/web",
            "api_uv_binary": "/assets/uv", "telegraf_binary": "/assets/telegraf",
            "albatross_expected_distribution": stack.config["distribution"],
            "albatross_expected_release": stack.config["release"],
            **(variables or {}),
        }
        if dispatch == "deploy.yml" and release_socket.is_socket():
            extra["github_release_socket"] = "/runtime/github.sock"
        arguments = [
            "-i", "/runtime/deployment.json", dispatch, "--vault-password-file", "/credentials/password",
            "-e", "@/credentials/vars", "-e", json.dumps(extra),
        ]
        if dispatch == "deploy.yml":
            local_inventory = root / "controller-inventory.json"
            local_inventory.write_text(json.dumps({"all": {"hosts": {"localhost": {
                "ansible_connection": "local", "ansible_remote_tmp": "/tmp/ansible-local-task",
                "ansible_python_interpreter": "{{ ansible_playbook_python }}",
            }}}}), encoding="utf-8")
            local_inventory.chmod(0o644)
            mounts.append((local_inventory, "/runtime/controller-inventory.json"))
            arguments[:0] = ["-i", "/runtime/controller-inventory.json"]
        if tag:
            arguments.extend(("--tags", tag))
        name = f"albatross-ansible-deploy-{run['run_id']}"
        launch = self.container(name, "host", snapshot, env, mounts, "ansible-playbook", arguments)
        try:
            with subprocess.Popen(launch, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL) as process:
                deadline = time.monotonic() + (self.releases.DOWNLOAD_WINDOW if dispatch == "deploy.yml" else 150)
                while process.poll() is None:
                    if on_tick:
                        on_tick()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            self.remove_container(name)
                            raise Blocked("ansible_timeout") from None
                if on_tick:
                    on_tick()
                return process.returncode
        finally:
            self.remove_container(name)

    @contextmanager
    def prepare(self, run, stack, root, record):
        record("source", "running", "source_check")
        try:
            files = pinned_source(self.source, self.revision)
        except WorkflowError as exc:
            raise Blocked(exc.code) from None
        materialize(root / "source", files)
        progress = root / "progress"
        progress.mkdir()
        os.chown(progress, *(int(part) for part in self.uid.split(":")))
        record("source", "succeeded", "source_verified")

        record("terraform", "running", "terraform_check")
        state, outputs, vpc, endpoint = stack.outputs()
        run["vpc_id"] = vpc
        if run.get("state_digest") and hashlib.sha256(state).hexdigest() != run["state_digest"]:
            raise Blocked("terraform_state_changed")
        record("terraform", "succeeded", "terraform_verified", vpc=vpc, vpn=endpoint)

        if stack.transport == "vpn":
            record("vpn", "running", "vpn_check")
            hostname, changed = stack.refresh_profile(vpc, endpoint)
            try:
                with socket.create_connection((f"mgmt-{uuid4().hex}.{hostname}", 443), timeout=8):
                    pass
            except OSError:
                raise Blocked("vpn_public_443_unreachable") from None
            record("vpn", "succeeded", "vpn_profile_refreshed" if changed else "vpn_tcp_443_verified")

        record("inventory", "running", "inventory_check")
        targets = stack.inventory(outputs, vpc, root)
        if stack.transport == "ssm":
            record("transport", "running", "ssm_check")
        with stack.connections(vpc, targets, root) as ports:
            inventory_file = root / "deployment.json"
            inventory = json.loads(inventory_file.read_bytes())
            groups = inventory["all"]["children"]
            if ports:
                for group in groups.values():
                    for ident, host in group["hosts"].items():
                        host["ansible_port"] = ports[ident]
                        host["ansible_ssh_common_args"] += " -o HostName=127.0.0.1"
                inventory_file.write_text(json.dumps(inventory), encoding="utf-8")
                record("transport", "succeeded", "ssm_transport_verified")
            if stack.state() != state:
                raise Blocked("terraform_state_changed")
            record("inventory", "succeeded", "ssm_ssh_verified" if ports else "vpn_private_22_verified")

            record("ssh", "running", "ssh_check")
            if any(not Path(stack.config[key]).is_file() for key in ("ssh_key", "vault", "vault_password")):
                raise Blocked("credentials_missing")
            artifacts = [Path(self.config["artifacts"]) / name for name in ("uv", "telegraf")]
            if not self.config.get("github_releases"):
                artifacts.extend((Path(self.config["api_source"]) / "uv.lock",
                                  Path(self.config["web_build"]) / "index.html"))
            if any(not path.is_file() for path in artifacts):
                raise Blocked("artifacts_missing")
            if self.exec_playbook(run, stack, root, "/trusted/verify.yml", tag="identity") != 0:
                raise Blocked("ssh_or_os_unverified")
            record("ssh", "succeeded", "ssh_and_os_verified")
            db = stack.active_database(outputs, targets)
            if targets[db][1] == "db_restore":
                groups["db"]["hosts"] = {db: groups["db_restore"]["hosts"][db]}
                path = root / "active-db.json"
                path.write_text(json.dumps(inventory), encoding="utf-8")
                path.chmod(0o644)
            yield state, targets, db

    @contextmanager
    def prepare_release(self, root):
        if not (settings := self.config.get("github_releases")):
            yield
            return
        try:
            assets = self.releases.PrivateReleaseAssets(settings)
            uid, gid = (int(part) for part in self.uid.split(":"))
            with self.releases.release_socket(root / "github.sock", assets, uid, gid):
                yield
        except self.releases.ReleaseError as exc:
            raise Blocked(str(exc), "source") from None

    def service(self, run, stack, root, unit, action, db):
        hosts, port = SERVICE_TARGETS[unit]
        if unit == "postgresql" and action == "start":
            hosts = db
        if self.exec_playbook(run, stack, root, "/trusted/lifecycle.yml", variables={
            "lifecycle_hosts": hosts, "lifecycle_unit": unit, "lifecycle_port": port, "lifecycle_action": action,
        }) != 0:
            raise Blocked(f"{action}_verification_failed")

    def inspect_services(self, run, stack, root, targets, db):
        required = []
        observed = []
        for unit, roles in (("postgresql", {"db", "db_restore"}), ("fastapi", {"api"}), ("nginx", {"web"})):
            self.service(run, stack, root, unit, "observe", db)
            for node, (_, role) in targets.items():
                if role in roles:
                    snapshot = json.loads((root / "progress" / f"{unit}-{node}.json").read_bytes())
                    observed.append(snapshot)
                    if unit != "postgresql" or node == db:
                        required.append(snapshot)
        installed = all(service["installed"] for service in required)
        if all(service["unit"] in {"inactive", "failed"} and not service["listening"] for service in observed):
            return ("stopped" if any(service["installed"] for service in observed) else "not_deployed"), installed
        if installed and all(service["unit"] == "active" and service["listening"] for service in required):
            return "running", installed
        return "partial", installed

    def start(self, run, stack, root, targets, db, record):
        vpc = run["vpc_id"]
        ident = run["run_id"]
        _, installed = self.inspect_services(run, stack, root, targets, db)
        if not installed:
            if targets[db][1] != "db":
                raise Blocked("database_target_unavailable")
            consumed = 0
            failed_step = None

            def follow_checkpoints():
                nonlocal consumed, failed_step
                try:
                    callback = json.loads((root / "progress" / f"{ident}.json").read_bytes())
                except (OSError, ValueError):
                    return
                if callback.get("vpc_id") != vpc or callback.get("run_id") != ident:
                    return
                for event in callback.get("events", [])[consumed:]:
                    phase, status = event.get("step"), event.get("status")
                    if phase in CALLBACK_STEPS and status in ("running", "succeeded", "failed", "skipped"):
                        if status == "failed" and failed_step is None:
                            failed_step = phase
                        record(phase, status, "ansible_" + status)
                consumed = len(callback.get("events", []))

            if self.exec_playbook(run, stack, root, "deploy.yml", on_tick=follow_checkpoints) != 0:
                raise Blocked("playbook_failed", failed_step or "deployment")

        for unit in SERVICE_STEPS:
            step = unit + "_verify"
            record(step, "running", "service_check")
            if installed:
                self.service(run, stack, root, unit, "start", db)
            if self.exec_playbook(run, stack, root, "/trusted/verify.yml", tag=unit) != 0:
                raise Blocked("service_verification_failed")
            record(step, "succeeded", unit + "_verified")

    def stop(self, run, stack, root, db, record):
        for unit in reversed(SERVICE_STEPS):
            step = unit + "_stop"
            record(step, "running", "stop_check")
            self.service(run, stack, root, unit, "stop", db)
            record(step, "succeeded", "stop_verified")

    def deploy(self, run):
        ident = run["run_id"]
        stack = self.stacks[run["stack_id"]]
        spool = ConsoleSpool(spool_path(self.console, stack.id))
        new_spool = not spool.path.exists()
        spool.initialize()
        if new_spool:
            os.chown(spool.path, *(int(part) for part in self.uid.split(":")))
        spool.append("run", tool="ansible", run_id=ident, status="running", exit_code=None)

        def record(event_step, status, code, **scope):
            self.workspace.record(ident, event_step, status, code, **scope)
            spool.append("log", tool="ansible", run_id=ident, stream="stdout",
                         text=f"{code} · {event_step} · {status} · {ident} · {run['source_revision']}")

        step = "source"
        failure = None

        def checkpoint(event_step, status, code, **scope):
            nonlocal step
            step = event_step
            record(event_step, status, code, **scope)

        try:
            if run["source_kind"] != "release" or run["source_revision"] != self.revision:
                raise Blocked("source_changed")
            with stack.reserve(wait=12), TemporaryDirectory(prefix="albatross-deploy-") as temporary:
                root = Path(temporary)
                with self.prepare(run, stack, root, checkpoint) as (state, targets, db):
                    checkpoint("deployment", "running", "playbook_started")
                    if run["action"] == "stop":
                        self.stop(run, stack, root, db, checkpoint)
                        service_state = "stopped"
                    else:
                        with self.prepare_release(root):
                            self.start(run, stack, root, targets, db, checkpoint)
                        service_state = "running"
                    if stack.state() != state:
                        raise Blocked("terraform_state_changed")
                self.workspace.observe(stack.id, hashlib.sha256(state).hexdigest(), run["vpc_id"],
                                       service_state, "services_observed")
                record("deployment", "succeeded", "deployment_succeeded", finished="succeeded")
        except Blocked as exc:
            step = exc.step or step
            failure = str(exc)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            failure = f"{step}_unavailable"
        if failure:
            record(step, "failed", failure, finished="failed")
        spool.append("run", tool="ansible", run_id=ident, status="failed" if failure else "succeeded",
                     exit_code=1 if failure else 0)

    def observe(self, stack):
        run = {"run_id": str(uuid4())}
        try:
            with stack.reserve():
                state = stack.state()
        except (Blocked, OSError, ValueError):
            return
        code = "services_observed"
        try:
            if not stack.live_nodes():
                service_state, code = "absent", "no_workload_targets"
            else:
                with TemporaryDirectory(prefix="albatross-observe-") as temporary:
                    root = Path(temporary)
                    with self.prepare(run, stack, root, lambda *args, **kwargs: None) as (_, targets, db):
                        service_state, _ = self.inspect_services(run, stack, root, targets, db)
        except Blocked as exc:
            service_state, code = "unknown", str(exc)
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            service_state, code = "unknown", "observation_failed"
        try:
            with stack.reserve():
                if stack.state() == state and not self.workspace.active(stack.id):
                    self.workspace.observe(stack.id, hashlib.sha256(state).hexdigest(), run.get("vpc_id"),
                                           service_state, code)
        except (Blocked, OSError, ValueError):
            return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    args = parser.parse_args()
    config = json.loads(args.config.read_bytes())
    state = Path(config["workspace_state"])
    os.chown(state, *(int(part) for part in config["container_uid"].split(":")))
    state.chmod(0o2770)
    with (state / "worker.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        worker = Worker(config)
        worker.remove_abandoned_containers()
        worker.workspace.interrupted()
        stopped = False

        def stop(_signum, _frame):
            nonlocal stopped
            stopped = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        with ThreadPoolExecutor(max_workers=len(worker.stacks)) as pool:
            jobs = {}
            observing = set()
            next_observation = dict.fromkeys(worker.stacks, 0)
            while not stopped:
                for name, stack in worker.stacks.items():
                    job = jobs.get(name)
                    if job and not job.done():
                        continue
                    if job:
                        job.result()
                        jobs.pop(name)
                        if name in observing:
                            observing.remove(name)
                            next_observation[name] = time.monotonic() + 30
                    if run := worker.workspace.claim_deployment(name):
                        jobs[name] = pool.submit(worker.deploy, run)
                        next_observation[name] = 0
                    elif time.monotonic() >= next_observation[name]:
                        jobs[name] = pool.submit(worker.observe, stack)
                        observing.add(name)
                time.sleep(0.4)



if __name__ == "__main__":
    main()
