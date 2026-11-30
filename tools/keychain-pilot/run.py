"""Verify a persistent native helper against two ad-hoc signed test Gateway builds."""

import argparse
from base64 import b64encode
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4


SOURCE = Path(__file__).resolve().parent
CLIENT_ID = "local.ag-mcp-gateway.keychain-pilot.client"
HELPER_ID = "local.ag-mcp-gateway.keychain-pilot.helper"
EX_NOPERM = 77
EX_UNAVAILABLE = 69
XPC_INTERRUPTED = 4097
XPC_SIGNING_FAILURE = 4102
POLICY_PREFIX = b"ag-mcp-gateway:keychain-pilot:v1\n"
P256_SPKI_PREFIX = bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d030107034200")


def run(*command, expected=0):
    """Run a bounded native command and surface its non-secret diagnostic output."""
    result = subprocess.run(command, capture_output=True, text=True, timeout=25)
    if result.returncode != expected:
        name = Path(command[0]).name
        raise RuntimeError(f"{name} exited {result.returncode} (expected {expected}): {result.stderr.strip()}")
    return result.stdout.strip()


def build(source, binary, identifier, *definitions):
    """Build and sign a native program, returning its actual code-directory hash."""
    run("/usr/bin/xcrun", "clang", "-fobjc-arc", "-O2", "-Wall", "-Wextra", "-Werror",
        "-Wno-deprecated-declarations", "-mmacosx-version-min=13.0",
        *definitions, "-framework", "Foundation", "-framework", "Security",
        SOURCE / source, "-o", binary)
    run("/usr/bin/codesign", "--force", "--sign", "-", "--identifier", identifier, binary)
    run("/usr/bin/codesign", "--verify", "--strict", binary)
    signature = subprocess.run(("/usr/bin/codesign", "-d", "--verbose=4", binary),
                               capture_output=True, text=True, timeout=10, check=True)
    match = re.search(r"^CDHash=([0-9a-f]{40})$", signature.stderr, re.MULTILINE)
    if match is None:
        raise RuntimeError(f"No code-directory hash for {binary.name}")
    return match.group(1)


def probe(client, service, helper_hash, build_number):
    """Require a successful synthetic Keychain read and return the servicing PID."""
    result = run(client, service, helper_hash)
    match = re.fullmatch(rf"build={build_number} helper_pid=(\d+) keychain_status=0", result)
    if match is None:
        raise RuntimeError(f"Unexpected result for Gateway fixture build {build_number}: {result}")
    return int(match.group(1))


def reject_client(client, service, helper_hash):
    """Require a signing failure or an interrupted connection with no secret reply."""
    result = subprocess.run([client, service, helper_hash], capture_output=True, text=True, timeout=10)
    observed = (result.returncode, result.stdout.strip())
    if observed not in ((EX_NOPERM, f"xpc_error={XPC_SIGNING_FAILURE}"),
                        (EX_UNAVAILABLE, f"xpc_error={XPC_INTERRUPTED}")):
        raise RuntimeError(f"Unexpected RPC result for foreign client: {observed}")
    return int(observed[1].partition("=")[2])


def keychain_configuration():
    """Read the default and search list by path, without inspecting their contents."""
    return (
        run("/usr/bin/security", "default-keychain", "-d", "user"),
        run("/usr/bin/security", "list-keychains", "-d", "user"),
    )


def create_authority(workspace):
    """Generate a fixture-only signer and export the standard P-256 public point."""
    private_key = workspace / "test-release-authority.pem"
    private_key.touch(mode=0o600)
    run("/usr/bin/openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout", "-out", private_key)
    public_der = subprocess.check_output(
        ["/usr/bin/openssl", "ec", "-in", private_key, "-pubout", "-outform", "DER"],
        stderr=subprocess.PIPE, timeout=10,
    )
    point = public_der.removeprefix(P256_SPKI_PREFIX)
    if len(point) != 65 or point[0] != 4:
        raise RuntimeError("Unexpected P-256 public key format")
    return private_key, b64encode(point).decode("ascii")


def publish_policy(destination, encoded_policy):
    """Atomically replace the policy so the reader sees one complete envelope."""
    staged = destination.with_suffix(".next")
    staged.write_bytes(encoded_policy)
    os.replace(staged, destination)


def sign_release(workspace, private_key, cdhash):
    """Authorize a client hash without changing the installed helper executable."""
    payload = POLICY_PREFIX + cdhash.encode("ascii") + b"\n"
    payload_file = workspace / "release.payload"
    payload_file.write_bytes(payload)
    signature = subprocess.check_output(
        ["/usr/bin/openssl", "dgst", "-sha256", "-sign", private_key, payload_file], timeout=10,
    )
    return payload + signature


def exercise(workspace):
    """Install a temporary GUI-session job, replace its client, and remove the job and keychain."""
    helper = workspace / "gateway-keychain-helper"
    client = workspace / "gateway-client"
    second = workspace / "gateway-client-next"
    foreign = workspace / "foreign-client"
    keychain = workspace / "gateway-pilot.keychain"
    policy = workspace / "release.policy"
    private_key, public_key = create_authority(workspace)
    helper_hash = build("Helper.m", helper, HELPER_ID, f'-DPILOT_PUBLIC_KEY="{public_key}"')
    first_hash = build("Client.m", client, CLIENT_ID, "-DPILOT_BUILD=1")
    foreign_hash = build("Client.m", foreign, CLIENT_ID, "-DPILOT_BUILD=3")
    helper_digest = sha256(helper.read_bytes()).hexdigest()
    publish_policy(policy, sign_release(workspace, private_key, first_hash))

    service = f"local.ag-mcp-gateway.keychain-pilot.{uuid4().hex}"
    domain = f"gui/{os.getuid()}"
    job = f"{domain}/{service}"
    manifest = workspace / "pilot.plist"
    manifest.write_bytes(plistlib.dumps({
        "Label": service,
        "ProgramArguments": [str(helper), "serve", str(keychain), service, str(policy)],
        "MachServices": {service: True},
    }))
    configuration = keychain_configuration()
    loaded = seeded = False
    try:
        run(helper, "seed", keychain)
        seeded = True
        run("/bin/launchctl", "bootstrap", domain, manifest)
        loaded = True
        original_pid = probe(client, service, helper_hash, 1)

        # The new build is produced after the helper is already running.
        second_hash = build("Client.m", second, CLIENT_ID, "-DPILOT_BUILD=2")
        if len({helper_hash, first_hash, second_hash, foreign_hash}) != 4:
            raise RuntimeError("Pilot binaries must have distinct signing identities")
        os.replace(second, client)
        unapproved_update = reject_client(client, service, helper_hash)
        signed_update = sign_release(workspace, private_key, second_hash)
        publish_policy(policy, signed_update)
        if probe(client, service, helper_hash, 2) != original_pid:
            raise RuntimeError("Replacing the Gateway client unexpectedly restarted its helper")
        if sha256(helper.read_bytes()).hexdigest() != helper_digest:
            raise RuntimeError("The helper binary changed when replacing the Gateway client")

        # Identical signing ID and user are insufficient. The unapproved executable
        # also replaces the exact Gateway path to exercise the peer requirement.
        approved = workspace / "gateway-client-approved"
        client.rename(approved)
        os.replace(foreign, client)
        rejection = reject_client(client, service, helper_hash)
        tampered = signed_update.replace(second_hash.encode("ascii"), foreign_hash.encode("ascii"), 1)
        publish_policy(policy, tampered)
        rejected_tampered_policy = reject_client(client, service, helper_hash)
        direct_rejection = run(client, "--direct", keychain, expected=EX_NOPERM)
        publish_policy(policy, signed_update)
        os.replace(approved, client)
        probe(client, service, helper_hash, 2)

        run("/bin/launchctl", "bootout", job)
        loaded = False
        run("/bin/launchctl", "bootstrap", domain, manifest)
        loaded = True
        restarted_pid = probe(client, service, helper_hash, 2)
        if restarted_pid == original_pid:
            raise RuntimeError("The helper restart was not observed")
        return {
            "gateway_builds": [first_hash, second_hash],
            "helper_sha256": helper_digest,
            "helper_pid_before_and_after_client_replacement": original_pid,
            "helper_pid_after_restart": restarted_pid,
            "update_without_signed_policy_xpc_error": unapproved_update,
            "foreign_client_cdhash": foreign_hash,
            "foreign_client_xpc_error": rejection,
            "tampered_policy_xpc_error": rejected_tampered_policy,
            "foreign_client_direct_keychain": direct_rejection,
            "password_prompt_on_service_reads": "interaction_disabled_and_read_succeeded",
        }
    finally:
        try:
            if loaded:
                run("/bin/launchctl", "bootout", job)
        finally:
            if seeded:
                run("/usr/bin/security", "delete-keychain", keychain)
        if keychain_configuration() != configuration:
            raise RuntimeError("The user's default Keychain or search list changed")


def main():
    """Keep all binaries and test state temporary and optionally save the test result."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="gateway-keychain-pilot-", dir="/private/tmp") as directory:
        result = exercise(Path(directory))
    result["cleanup"] = "job_and_fixture_removed_default_and_search_list_unchanged"
    output = json.dumps(result, indent=2) + "\n"
    if args.report is not None:
        with args.report.open("x") as report:
            report.write(output)
    print(output, end="")


if __name__ == "__main__":
    main()
