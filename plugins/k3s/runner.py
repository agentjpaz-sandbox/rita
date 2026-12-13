"""Scratch-pod runner: one command in a throwaway pod, exit code and log tail collected, always cleaned up.

A port of a bounded one-shot Kubernetes adapter; limits and contract kept:
  * snapshot of the source directory as an immutable ConfigMap: 512 KiB compressed, 32 MiB unpacked, 1 MiB spec
  * pod: init container unpacks, `ci` runs the argv; non-root, read-only root, no capabilities, seccomp,
    no service-account token, no service links, no host namespaces, imagePullPolicy Never, deadline
  * result is the `ci` container's exit code read from pod status; deadline -> 124; no exit code -> 2
  * finally: collect the log tail, delete pod and ConfigMap; a failure there after exit 0 makes the result 2
"""
import base64
import io
import json
import os
import re
import tarfile
import time
import uuid

import infra_contract as c

MAX_ARCHIVE_BYTES = 512 * 1024
MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_SPEC_BYTES = 1024 * 1024
EXCLUDED = (".git", ".aws", ".azure", ".config", ".docker", ".kube", ".ssh")
IMAGE_FAILURES = ("ErrImageNeverPull", "ImagePullBackOff", "ErrImagePull", "InvalidImageName")


def archive_source(source):
    """tar.gz of the directory, base64: uid/gid 1000, setuid bits stripped, credential directories left out."""
    buffer, total = io.BytesIO(), 0
    with tarfile.open(fileobj=buffer, mode="w:gz", dereference=False) as archive:
        if source:
            for root, dirs, files in os.walk(source):
                dirs[:] = sorted(d for d in dirs if d not in EXCLUDED)
                for name in sorted(dirs + files):
                    path = os.path.join(root, name)
                    info = archive.gettarinfo(path, arcname=os.path.relpath(path, source))
                    total += info.size + 1024 + len(info.name.encode())
                    if total > MAX_SOURCE_BYTES:
                        raise ValueError("scratch snapshot exceeds the 32 MiB unpacked cap")
                    info.uid = info.gid = 1000
                    info.uname = info.gname = ""
                    info.mode &= 0o777
                    if info.isfile():
                        with open(path, "rb") as contents:
                            archive.addfile(info, contents)
                    else:
                        archive.addfile(info)
    if buffer.tell() > MAX_ARCHIVE_BYTES:
        raise ValueError("scratch snapshot exceeds the 512 KiB compressed cap")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def container_spec(image, name, command, mounts):
    return {
        "name": name, "image": image, "imagePullPolicy": "Never", "command": command, "volumeMounts": mounts,
        "securityContext": {
            "runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"},
        },
        "resources": {
            "requests": {"cpu": "100m", "memory": "128Mi", "ephemeral-storage": "64Mi"},
            "limits": {"cpu": "1", "memory": "512Mi", "ephemeral-storage": "128Mi"},
        },
    }


def pod_spec(name, image, command, timeout):
    workspace = {"name": "workspace", "mountPath": "/workspace"}
    unpack = container_spec(image, "unpack", ["tar", "-xzf", "/snapshot/source.tgz", "-C", "/workspace"],
                            [workspace, {"name": "snapshot", "mountPath": "/snapshot", "readOnly": True}])
    ci = container_spec(image, "ci", command, [workspace, {"name": "tmp", "mountPath": "/tmp"}])
    ci.update(workingDir="/workspace", env=[{"name": "HOME", "value": "/tmp"}])
    return {
        "restartPolicy": "Never", "activeDeadlineSeconds": timeout, "terminationGracePeriodSeconds": 1,
        "automountServiceAccountToken": False, "enableServiceLinks": False,
        "hostNetwork": False, "hostPID": False, "hostIPC": False,
        "securityContext": {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000, "fsGroup": 1000,
                            "seccompProfile": {"type": "RuntimeDefault"}},
        "volumes": [
            {"name": "snapshot", "configMap": {"name": name, "defaultMode": 0o444}},
            {"name": "workspace", "emptyDir": {"sizeLimit": "64Mi"}},
            {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}},
        ],
        "initContainers": [unpack], "containers": [ci],
    }


def render_spec(name, namespace, image, command, source, timeout):
    objects = {
        "apiVersion": "v1", "kind": "List",
        "items": [
            {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": namespace},
             "immutable": True, "binaryData": {"source.tgz": archive_source(source)}},
            {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace, "labels": {"app": "rita-scratch"}},
             "spec": pod_spec(name, image, command, timeout)},
        ],
    }
    if len(json.dumps(objects).encode()) > MAX_SPEC_BYTES:
        raise ValueError("scratch spec exceeds the 1 MiB cap")
    return objects


class CallFailed(Exception):
    pass


class ScratchPod:
    """prepare is implicit: an image that is not on the node shows up in pod status and is a failure."""

    def __init__(self, prefix, env, namespace, args, sleep=time.sleep):
        image, argv, timeout = args.get("image"), args.get("argv"), args.get("timeout_seconds", 600)
        if not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}", image):
            raise ValueError("args.image must be an image reference that is already on the node")
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv)):
            raise ValueError("args.argv must be a non-empty array of strings (no shell string)")
        if type(timeout) is not int or not 1 <= timeout <= 1800:
            raise ValueError("args.timeout_seconds must be an integer from 1 to 1800")
        source = args.get("source_dir")
        if source is not None and (not isinstance(source, str) or not os.path.isabs(source) or not os.path.isdir(source)):
            raise ValueError("args.source_dir must be the absolute path of a directory")
        self.prefix, self.env, self.namespace, self.sleep = prefix, env, namespace, sleep
        self.image, self.argv, self.timeout = image, argv, timeout
        self.name = "rita-scratch-" + uuid.uuid4().hex[:16]
        self.cleaned = False
        # Rendered before any kubectl call: an oversized snapshot is refused with nothing created.
        self.spec = render_spec(self.name, namespace, image, argv, source, timeout)

    def call(self, args, timeout=15, stdin=None):
        code, out, err = c.run_cmd([*self.prefix, *args], env=self.env, stdin=stdin, timeout=timeout,
                                   hint="install kubectl or set the target's `kubectl` to its path.")
        if code:
            raise CallFailed(f"kubectl {args[0]} failed ({code}): {(err or out)[-4096:].strip()}")
        return out

    def wait(self, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 124
            status = json.loads(self.call(["get", "pod", self.name, "-o", "json"], min(15, max(1, remaining)))).get("status", {})
            if status.get("reason") == "DeadlineExceeded":
                return 124
            for container in status.get("initContainerStatuses", []) + status.get("containerStatuses", []):
                state = container.get("state", {})
                waiting = state.get("waiting") or {}
                if waiting.get("reason") in IMAGE_FAILURES:
                    raise CallFailed(f"image {self.image!r} is not on the node ({waiting['reason']}). Fix: load it first (load-image.sh); the runner never pulls.")
                terminated = state.get("terminated")
                if container.get("name") == "ci" and terminated is not None:
                    code = terminated.get("exitCode")
                    if type(code) is not int or not 0 <= code <= 255:
                        raise CallFailed("scratch pod returned an invalid exit code")
                    return code
            if status.get("phase") in ("Failed", "Succeeded"):
                raise CallFailed("scratch pod ended without an exit code: " + json.dumps(status)[:1000])
            self.sleep(min(0.2, max(0, deadline - time.monotonic())))

    def run(self):
        """Returns (exit, log). Cleanup always runs; a cleanup or log failure after exit 0 is exit 2."""
        code, log = 2, []
        try:
            deadline = time.monotonic() + self.timeout
            self.call(["create", "-f", "-"], min(15, self.timeout), stdin=json.dumps(self.spec))
            code = self.wait(deadline)
        except (CallFailed, ValueError) as error:
            log.append(f"scratch pod failed: {error}\n")
            code = 2
        finally:
            try:
                log.append(self.call(["logs", self.name, "--container=ci", "--tail=10", "--limit-bytes=16384"]))
            except (CallFailed, c.MissingBinary) as error:
                log.append(f"scratch log collection failed: {error}\n")
                if code == 0:
                    code = 2
            try:
                self.call(["delete", f"pod/{self.name}", f"configmap/{self.name}", "--ignore-not-found=true", "--wait=false"])
                self.cleaned = True
            except (CallFailed, c.MissingBinary) as error:
                log.append(f"scratch cleanup failed: {error}\n")
                if code == 0:
                    code = 2
        if code == 124:
            log.append("scratch pod deadline exceeded (exit 124)\n")
        return code, "".join(log)
