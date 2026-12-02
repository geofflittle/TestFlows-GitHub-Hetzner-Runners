"""Tests that a runner server mounts its volumes from the user data it is created or rebuilt with."""

import os
import subprocess
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from testflows.github.hetzner.runners import scale_up

DEVICE = "/dev/disk/by-id/scsi-0HC_Volume_101"


def volume():
    """Return an available cache volume in hel1 for an x86 Ubuntu 24.04 image."""
    return SimpleNamespace(
        id=101,
        name="cache-x86-ubuntu-24.04-1700000000000000",
        size=10,
        linux_device=DEVICE,
        server=None,
        status="available",
        STATUS_AVAILABLE="available",
        location=SimpleNamespace(name="hel1"),
        labels={
            "github-hetzner-runner-arch": "x86",
            "github-hetzner-runner-os": "ubuntu",
            "github-hetzner-runner-os-version": "24.04",
        },
    )


class Client:
    """Hetzner client that records the server it is asked to create or rebuild."""

    def __init__(self, server=None):
        self.created = None
        self.rebuilt = None
        client = self

        class Servers:
            def create(self, **kwargs):
                client.created = kwargs
                return SimpleNamespace(server=SimpleNamespace(name=kwargs["name"]))

            def get_by_name(self, name):
                return server

        self.servers = Servers()

        if server is not None:

            def rebuild(image, user_data):
                client.rebuilt = user_data
                return SimpleNamespace(
                    action=SimpleNamespace(wait_until_finished=lambda **kwargs: None)
                )

            server.rebuild = rebuild
            server.update = lambda name, labels: server


def jit_request(url, **kwargs):
    """Answer the just in time runner request with a runner id and a stand in config."""
    return {"runner": {"id": 7}, "encoded_jit_config": "stand-in-jit-config"}, None


class RunnerVolumes(unittest.TestCase):
    def setUp(self):
        self.scripts = tempfile.TemporaryDirectory()
        self.addCleanup(self.scripts.cleanup)
        self.setup_script = os.path.join(self.scripts.name, "setup.sh")
        self.startup_script = os.path.join(self.scripts.name, "startup-x64.sh")
        for path in (self.setup_script, self.startup_script):
            with open(path, "w") as file:
                file.write("true\n")
        patcher = mock.patch.object(scale_up, "request", jit_request)
        patcher.start()
        self.addCleanup(patcher.stop)

    def image(self):
        return SimpleNamespace(
            architecture="x86", os_flavor="ubuntu", os_version="24.04"
        )

    def create(self, server_volumes, volumes):
        client = Client()
        with mock.patch.object(scale_up, "Client", lambda **kwargs: client):
            scale_up.create_server(
                hetzner_token="stand-in",
                setup_worker_pool=None,
                labels=["self-hosted", "type-cpx32"],
                name="github-hetzner-runner-1-2",
                server_type=SimpleNamespace(name="cpx32"),
                server_location=SimpleNamespace(name="hel1"),
                server_volumes=server_volumes,
                server_image=self.image(),
                server_net_config=None,
                startup_script=self.startup_script,
                setup_script=self.setup_script,
                github_token="stand-in",
                github_repository="owner/repository",
                ssh_keys=[SimpleNamespace(name="key")],
                volumes=volumes,
                canceled=threading.Event(),
            )
        return client

    def rebuild(self, attached):
        server = SimpleNamespace(
            name="github-hetzner-runner-recycle-1",
            labels={},
            server_type=SimpleNamespace(name="cpx32"),
            location=SimpleNamespace(name="hel1"),
            volumes=attached,
        )
        client = Client(server)
        with mock.patch.object(scale_up, "Client", lambda **kwargs: client):
            scale_up.recycle_server(
                server_name=server.name,
                server_volumes=[scale_up.Volume(name="cache", size=10)],
                hetzner_token="stand-in",
                setup_worker_pool=None,
                labels=["self-hosted", "type-cpx32"],
                name="github-hetzner-runner-3-4",
                server_image=self.image(),
                startup_script=self.startup_script,
                setup_script=self.setup_script,
                github_token="stand-in",
                github_repository="owner/repository",
                ssh_key=SimpleNamespace(name="key"),
            )
        return client.rebuilt

    def render(self, name, user_data):
        """Write the user data to the directory RENDER_DIR names, for a run on a real machine."""
        if os.getenv("RENDER_DIR"):
            with open(os.path.join(os.environ["RENDER_DIR"], name), "w") as file:
                file.write(user_data)

    def assert_mounts_before_setup(self, user_data):
        subprocess.run(["bash", "-n"], input=user_data, text=True, check=True)
        lines = user_data.splitlines()
        mount = f"mount -o discard,defaults {DEVICE} /mnt/cache"
        mounts = [i for i, line in enumerate(lines) if mount in line]
        setups = [
            i
            for i, line in enumerate(lines)
            if '"$work/setup.sh"' in line and "bash -s" in line
        ]
        self.assertEqual(
            len(mounts),
            1,
            f"user data mounts {DEVICE} at /mnt/cache {len(mounts)} times",
        )
        self.assertEqual(
            len(setups), 1, f"user data runs the setup script {len(setups)} times"
        )
        self.assertLess(
            mounts[0], setups[0], "the volume is mounted after the setup script runs"
        )
        self.assertEqual(
            sum("chown ubuntu:ubuntu /mnt/cache" in line for line in lines),
            1,
            "the mounted volume is not given to the runner user once",
        )

    def test_create_with_no_volume_mounts_nothing(self):
        client = self.create(server_volumes=[], volumes=[])
        self.assertEqual(client.created["volumes"], [])
        user_data = client.created["user_data"]
        self.render("create-without-volume", user_data)
        subprocess.run(["bash", "-n"], input=user_data, text=True, check=True)
        self.assertNotIn("mount ", user_data)
        self.assertNotIn("/etc/hetzner-volumes", user_data)

    def test_create_attaches_and_mounts_the_volume(self):
        cache = volume()
        client = self.create(
            server_volumes=[scale_up.Volume(name="cache", size=10)], volumes=[cache]
        )
        self.assertEqual(client.created["volumes"], [cache])
        self.render("create", client.created["user_data"])
        self.assert_mounts_before_setup(client.created["user_data"])

    def test_rebuild_mounts_the_attached_volume(self):
        user_data = self.rebuild(attached=[volume()])
        self.render("rebuild", user_data)
        self.assert_mounts_before_setup(user_data)

    def test_rebuild_with_no_volume_mounts_nothing(self):
        user_data = self.rebuild(attached=[])
        subprocess.run(["bash", "-n"], input=user_data, text=True, check=True)
        self.assertNotIn("mount ", user_data)
        self.assertNotIn("/etc/hetzner-volumes", user_data)


if __name__ == "__main__":
    unittest.main()
