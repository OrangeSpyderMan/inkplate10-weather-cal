import json
import hashlib
import os
import stat
import tempfile
import time
from pathlib import Path

DEFAULT_TEMPORARY_FILE_MAX_AGE_SECONDS = 24 * 60 * 60


class ArtifactStore:
    def __init__(self, root, *, read_only=False):
        self.read_only = read_only
        self.root = Path(root)

    @property
    def snapshot_path(self):
        return self.root / "weather.json"

    @property
    def ready_path(self):
        return self.root / "ready.json"

    @property
    def status_path(self):
        return self.root / "server-status.json"

    @property
    def diagnostic_path(self):
        return self.root / "inkplate-diagnostic.json"

    def output_path(self, profile, filename):
        return self.root / "outputs" / profile / filename

    def share_existing_outputs(self, profiles):
        """Upgrade old 0700/0600 artifacts as their unprivileged producer.

        Never grant group access to token files, private settings or unrelated data.
        """
        for directory in [self.root / "outputs", *(self.root / "outputs" / name for name in profiles)]:
            if directory.is_symlink():
                raise ValueError("Unexpected symbolic link in output directory")
            if directory.is_dir():
                directory.chmod(0o750)
        paths = [self.snapshot_path, self.status_path, self.ready_path]
        paths.extend(self.output_path(name, profile.filename) for name, profile in profiles.items())
        for path in paths:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.geteuid():
                path.chmod(0o640, follow_symlinks=False)

    def write_snapshot(self, snapshot):
        self.write_json(self.snapshot_path, snapshot.to_payload())

    def write_ready(self, snapshot, profiles):
        outputs = {}
        for profile in profiles.values():
            output_path = self.output_path(profile.name, profile.filename)
            outputs[profile.name] = {
                "path": str(output_path.relative_to(self.root)),
                "signature": self.file_signature(output_path),
                "sha256": self.file_sha256(output_path),
                "renderer": profile.renderer,
            }

        self.write_json(
            self.ready_path,
            {
                "generated_at": snapshot.generated_at.isoformat(),
                "snapshot": {
                    "path": self.snapshot_path.name,
                    "signature": self.file_signature(self.snapshot_path),
                    "sha256": self.file_sha256(self.snapshot_path),
                },
                "outputs": outputs,
            },
        )

    def write_status(self, status):
        self.write_json(self.status_path, status)

    def read_status(self):
        with self.status_path.open(encoding="utf-8") as status_file:
            return json.load(status_file)

    def write_diagnostic(self, diagnostic):
        self.write_json(self.diagnostic_path, diagnostic)

    def read_diagnostic(self):
        with self.diagnostic_path.open(encoding="utf-8") as diagnostic_file:
            return json.load(diagnostic_file)

    def append_diagnostic(self, diagnostic, limit=10):
        try:
            existing = self.read_diagnostic()
        except (OSError, TypeError, json.JSONDecodeError):
            existing = {}

        diagnostics = existing.get("diagnostics", [])
        if not isinstance(diagnostics, list):
            diagnostics = []
        if not diagnostics and isinstance(existing.get("message"), str):
            diagnostics = [existing]
        diagnostics.append(diagnostic)
        self.write_diagnostic(
            {
                "schema_version": "1.0",
                "diagnostics": diagnostics[-limit:],
            }
        )

    def output_status(self, profiles):
        status = {name: False for name in profiles}
        try:
            with self.ready_path.open(encoding="utf-8") as ready_file:
                ready = json.load(ready_file)
            snapshot = ready["snapshot"]
            snapshot_path = self.root / snapshot["path"]
            snapshot_signature = self.file_signature(snapshot_path)
            snapshot_matches = (
                snapshot["signature"]
                == snapshot_signature
            )
            upgraded = False
            if snapshot_matches:
                snapshot_sha256 = self.file_sha256(snapshot_path)
                if "sha256" not in snapshot:
                    snapshot["sha256"] = snapshot_sha256
                    upgraded = True
                snapshot_matches = snapshot["sha256"] == snapshot_sha256
            for name, profile in profiles.items():
                output = ready["outputs"][name]
                expected_path = self.output_path(name, profile.filename)
                output_signature = self.file_signature(expected_path)
                output_matches = (
                    self.root / output["path"] == expected_path
                    and output["signature"] == output_signature
                )
                output_sha256 = None
                if output_matches and "sha256" not in output:
                    output_sha256 = self.file_sha256(expected_path)
                    output["sha256"] = output_sha256
                    upgraded = True
                if snapshot_matches and output_matches:
                    if output_sha256 is None:
                        output_sha256 = self.file_sha256(expected_path)
                    output_matches = output["sha256"] == output_sha256
                status[name] = snapshot_matches and output_matches
            if upgraded and not self.read_only:
                try:
                    self.write_json(self.ready_path, ready)
                except OSError:
                    pass
        except (KeyError, OSError, TypeError, json.JSONDecodeError):
            pass
        return status

    def producer_cycle_complete(self, profiles):
        return all(self.output_status(profiles).values())

    def cleanup_stale_temporary_files(
        self,
        max_age_seconds=DEFAULT_TEMPORARY_FILE_MAX_AGE_SECONDS,
        now=None,
    ):
        if max_age_seconds < 0:
            raise ValueError("max_age_seconds must be non-negative")
        if not self.root.exists():
            return []

        cutoff = (time.time() if now is None else now) - max_age_seconds
        removed = []
        for path in self.root.rglob(".*"):
            if (
                path.is_file()
                and _is_temporary_artifact(path)
                and path.stat().st_mtime < cutoff
            ):
                path.unlink()
                removed.append(path)
        return removed

    @staticmethod
    def write_json(path, value):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_path = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                if os.environ.get("INKPLATE_GROUP_READ") == "1":
                    os.fchmod(fd, 0o640)
                json.dump(value, output)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary_path, path)
        except Exception:
            try:
                os.unlink(temporary_path)
            except FileNotFoundError:
                pass
            raise

    @staticmethod
    def file_signature(path):
        stat = Path(path).stat()
        return {
            "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size,
        }

    @staticmethod
    def file_sha256(path):
        digest = hashlib.sha256()
        with Path(path).open("rb") as artifact:
            for block in iter(lambda: artifact.read(64 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()


def _is_temporary_artifact(path):
    return ".tmp" in path.name
