"""Update the production image and smoke-test its public endpoints."""

import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API_VERSION = "2025-01-01"


def arm(app_id, method="get", template=None):
    command = [
        "az", "rest", "--only-show-errors", "--method", method,
        "--url", f"https://management.azure.com{app_id}?api-version={API_VERSION}",
    ]
    if template is None:
        return json.loads(subprocess.check_output(command, text=True))["properties"]
    with tempfile.NamedTemporaryFile(mode="w") as body:
        json.dump({"properties": {"template": template}}, body)
        body.flush()
        subprocess.run([*command, "--body", "@" + body.name, "-o", "none"], check=True)


def smoke_test(host):
    origin = f"https://{host}"
    with urlopen(origin + "/", timeout=35) as response:
        if b"DebateMoi" not in response.read():
            raise RuntimeError("The Azure homepage did not contain DebateMoi.")
    with urlopen(origin + "/api/allowance", timeout=35) as response:
        if json.load(response).get("custom_available") is not True:
            raise RuntimeError("Azure did not advertise Custom mode. Check the Cosmos storage configuration.")
    # A fresh random recovery code returns 404 only after backend initialization.
    request = Request(
        origin + "/api/read", data=json.dumps({"code": secrets.token_urlsafe(32)}).encode(),
        headers={"Content-Type": "application/json", "X-DebateMoi": "1", "Origin": origin},
    )
    try:
        with urlopen(request, timeout=35):
            raise RuntimeError("An unknown recovery code was accepted.")
    except HTTPError as exc:
        with exc:
            if exc.code != 404 or "Debate unavailable" not in json.load(exc).get("detail", ""):
                raise


def main():
    app_id = os.environ["AZURE_CONTAINER_APP_ID"]
    image = os.environ["DEPLOY_IMAGE"]
    commit = os.environ["GITHUB_SHA"]
    if not re.fullmatch(
        r"/subscriptions/[\da-f-]{36}/resourceGroups/debatemoi-rg/providers/Microsoft.App/containerApps/debatemoi",
        app_id, flags=re.IGNORECASE,
    ):
        raise ValueError("Expected the DebateMoi production Container App resource ID.")
    match = re.fullmatch(r"ghcr\.io/kpkanth7/debatemoi@sha256:([a-f0-9]{64})", image)
    if match is None or not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise ValueError("Expected the GitHub commit and an immutable DebateMoi image digest.")

    live = arm(app_id)
    template = live["template"]
    containers = template["containers"]
    if len(containers) != 1 or containers[0]["name"] != "debatemoi":
        raise RuntimeError("Unexpected production container configuration.")
    hostname = live["configuration"]["ingress"]["fqdn"]
    if not re.fullmatch(r"debatemoi\.[a-z0-9.-]+\.azurecontainerapps\.io", hostname):
        raise RuntimeError("Unexpected production hostname.")
    target = live["latestRevisionName"]
    if containers[0]["image"] != image:
        suffix = f"git-{commit[:8]}-{match[1][:8]}"
        target = f"debatemoi--{suffix}"
        containers[0]["image"] = image
        template["revisionSuffix"] = suffix
        arm(app_id, method="patch", template=template)

    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        properties = arm(app_id)
        if properties["latestReadyRevisionName"] == target:
            try:
                smoke_test(hostname)
            except (URLError, TimeoutError):
                time.sleep(5)
                continue
            print(f"{target} is ready. HTTPS, Custom availability and Cosmos recovery checks passed.")
            return
        if properties.get("provisioningState") == "Failed":
            raise RuntimeError(f"Azure could not provision {target}.")
        time.sleep(5)
    raise TimeoutError(f"Azure verification timed out for {target}.")


if __name__ == "__main__":
    main()
