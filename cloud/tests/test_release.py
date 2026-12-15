import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from deploy.v040.release import validate_archive


class ReleaseArchiveTests(unittest.TestCase):
    def test_archive_cannot_import_unrelated_images(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "image.tar.gz"
            for tag, allowed in (("w2f-v040-cloud:" + "a" * 40, True), ("postgres:16-alpine", False)):
                body = json.dumps([{"RepoTags": [tag], "Config": "config.json"}]).encode()
                config = json.dumps({"os": "linux", "architecture": "amd64",
                                     "config": {"Labels": {"org.opencontainers.image.revision": "a" * 40}}}).encode()
                with tarfile.open(path, "w:gz") as archive:
                    member = tarfile.TarInfo("manifest.json")
                    member.size = len(body)
                    archive.addfile(member, io.BytesIO(body))
                    member = tarfile.TarInfo("config.json")
                    member.size = len(config)
                    archive.addfile(member, io.BytesIO(config))
                if allowed:
                    validate_archive(path, "w2f-v040-cloud:" + "a" * 40)
                else:
                    with self.assertRaises(ValueError):
                        validate_archive(path, "w2f-v040-cloud:" + "a" * 40)


class ContainerdArchiveTests(unittest.TestCase):
    def archive(self, directory, case=None):
        import hashlib

        image = "w2f-v040-cloud:" + "a" * 40
        path = Path(directory) / "image.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            def write(name, value):
                data = json.dumps(value).encode()
                digest = hashlib.sha256(data).hexdigest()
                member = tarfile.TarInfo(name or "blobs/sha256/" + digest)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
                return {"digest": "sha256:" + digest, "size": len(data)}

            config = write(None, {"os": "linux", "architecture": "amd64",
                                  "config": {"Labels": {"org.opencontainers.image.revision": "a" * 40}}})
            write("manifest.json", [{"RepoTags": [image], "Config": "blobs/" + config["digest"].replace(":", "/")}])
            manifest = write(None, {"schemaVersion": 2, "config": dict(config, digest="sha256:" + "0" * 64)
                                    if case == "wrong_config" else config})
            attestation = write(None, {"schemaVersion": 2, "layers": [{"mediaType": "application/vnd.in-toto+json"}]})
            attestation["platform"] = {"os": "unknown", "architecture": "unknown"}
            if case == "wrong_platform":
                attestation["platform"]["os"] = "linux"
            attestation["annotations"] = {"vnd.docker.reference.type": "attestation-manifest",
                                           "vnd.docker.reference.digest": manifest["digest"]}
            if case == "wrong_reference":
                attestation["annotations"]["vnd.docker.reference.digest"] = config["digest"]
            if case == "corrupt":
                attestation.update(manifest)
            index = write(None, {"schemaVersion": 2, "manifests": [manifest, attestation]})
            index["annotations"] = {"io.containerd.image.name": "docker.io/library/" + image}
            if case == "duplicate":
                write("manifest.json", [])
            if case == "wrong_name":
                index["annotations"]["org.opencontainers.image.ref.name"] = "unexpected"
            if case == "tamper":
                index["digest"] = "sha256:" + "1" * 64
            write("index.json", {"schemaVersion": 2, "manifests": [index, manifest] if case == "unrelated" else [index]})
        return path, image, config["digest"], index["digest"]

    def test_exact_index_and_config_identities(self):
        with tempfile.TemporaryDirectory() as directory:
            path, image, config, index = self.archive(directory)
            self.assertEqual(validate_archive(path, image), {config, index})

    def test_reject_inconsistent_or_extra_index_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            for case in ("tamper", "unrelated", "wrong_config", "wrong_name", "wrong_platform",
                         "wrong_reference", "corrupt", "duplicate"):
                with self.subTest(case=case):
                    path, image, _, _ = self.archive(directory, case)
                    with self.assertRaises(ValueError):
                        validate_archive(path, image)
