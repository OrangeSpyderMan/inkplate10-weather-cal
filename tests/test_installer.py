import importlib.util
import io
import json
import pathlib
import subprocess
import tempfile
import unittest
from contextlib import ExitStack
from unittest import mock


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
INSTALLER_PATH = REPO_ROOT / "bin" / "install_server.py"
SPEC = importlib.util.spec_from_file_location("install_server", INSTALLER_PATH)
install_server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(install_server)


class ProxyHealthTests(unittest.TestCase):
    def test_only_local_urls_are_eligible(self):
        for url in ("http://[::1]:8090", "http://127.0.0.1:8090", "https://localhost/weather"):
            config = {"weather.service": "weatherproxy", "weather.url": url + "/"}
            with self.subTest(url=url):
                self.assertEqual(install_server.local_proxy_url(config), url)

    @mock.patch("http.client.HTTPConnection")
    def test_health_checks_the_configured_endpoint_without_following_redirects(self, connection):
        client = connection.return_value
        response = client.getresponse.return_value
        for code, body, expected in (
            (200, b'{"status":"ok"}', True),
            (200, b'{"status":"degraded"}', False),
            (200, b'invalid', False),
            (302, b'{"status":"ok"}', False),
            (503, b'{"status":"ok"}', False),
        ):
            with self.subTest(code=code, body=body):
                response.status = code
                response.read.return_value = body
                self.assertEqual(install_server.proxy_healthy("http://[::1]:9001/proxy"), expected)
                connection.assert_called_with("::1", 9001, timeout=2)
                client.request.assert_called_with("GET", "/proxy/api/v1/health")
                client.close.assert_called()
        client.request.side_effect = TimeoutError()
        self.assertFalse(install_server.proxy_healthy("http://localhost:8090"))


class NativeProxyUpdateTests(unittest.TestCase):
    url = "http://127.0.0.1:8090"
    directory = pathlib.Path("/srv/weatherproxy")

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = pathlib.Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.output = stack.enter_context(mock.patch("sys.stdout", new_callable=io.StringIO))
        self.config = self.root / install_server.SERVER_CONFIG
        self.config.parent.mkdir(parents=True)
        self.config.write_text(
            f'weather:\n  service: weatherproxy\n  url: "{self.url}"\n  token: private-value\n'
        )
        self.answers = {"existing_action": "update", "start_now": False}
        for name, value in (
            ("INSTALL_DIR", self.root),
            ("INSTALLER_ANSWERS", self.answers),
            ("NON_INTERACTIVE", False),
            ("PRIVILEGE_PREFIX", ["sudo"]),
        ):
            stack.enter_context(mock.patch.object(install_server, name, value))
        stack.enter_context(mock.patch.object(install_server, "protect_native_directories"))
        self.steps = mock.Mock()
        for name in (
            "validate_native_platform", "install_native_prerequisites", "ensure_system_user",
            "copy_repo", "ensure_venv", "refresh_dependencies", "prepare_native_roles", "run",
        ):
            stub = stack.enter_context(mock.patch.object(install_server, name))
            self.steps.attach_mock(stub, name)
        self.systemctl = stack.enter_context(mock.patch("subprocess.run", return_value=self.unit()))
        self.health = stack.enter_context(mock.patch.object(install_server, "proxy_healthy", return_value=True))
        self.steps.attach_mock(self.health, "health")
        self.input = stack.enter_context(mock.patch("builtins.input", return_value=""))

    def unit(self, state="running", directory="/srv/weatherproxy"):
        return subprocess.CompletedProcess([], 0, stdout=(
            f"WorkingDirectory={directory}\nUser=weatherproxy\nActiveState=active\nSubState={state}\n"
        ))

    def install(self, dry_run=False):
        install_server.install_systemd(REPO_ROOT, dry_run)
        self.assertNotIn("private-value", self.output.getvalue())

    def test_enter_updates_proxy_and_checks_health_before_calendar_changes(self):
        self.install()
        self.input.assert_called_once_with("Choose [both]: ")
        self.assertEqual(self.steps.mock_calls[:5], [
            mock.call.validate_native_platform(False),
            mock.call.health(self.url),
            mock.call.run([
                "python3", str(REPO_ROOT / "bin/install_weather_proxy.py"), "--mode", "systemd",
                "--install-dir", str(self.directory), "--config", str(self.directory / "weather-proxy.yaml"),
                "--start",
            ], sudo=True, dry_run=False),
            mock.call.health(self.url),
            mock.call.install_native_prerequisites(False),
        ])
        self.steps.copy_repo.assert_called_once()
        self.assertEqual([call.args[0][2] for call in self.systemctl.call_args_list],
                         ["weather-proxy-web", "weather-proxy-worker"] * 2)

    def test_calendar_only_skips_proxy_update(self):
        self.input.return_value = "2"
        self.install()
        self.health.assert_called_once()
        self.steps.copy_repo.assert_called_once()
        self.assertTrue(all(call.args[0][0] in ("ln", "mv", "bin/install_service") for call in self.steps.run.call_args_list))

    def test_proxy_only_never_touches_calendar(self):
        self.input.return_value = "3"
        self.answers["existing_action"] = "update_reconfigure"
        with mock.patch.object(install_server, "collect_answers") as collect:
            self.install()
        collect.assert_not_called()
        self.steps.install_native_prerequisites.assert_not_called()
        self.steps.run.assert_called_once()
        self.assertIn("--start", self.steps.run.call_args.args[0])

    def test_remote_or_direct_provider_never_probed(self):
        for url in ("http://remote:8090", "http://192.0.2.1:8090", "http://[2001:db8::1]:8090",
                    "http://localhost:bad", "http://user:pass@localhost:8090"):
            with self.subTest(url=url):
                self.config.write_text(f"weather:\n  service: weatherproxy\n  url: {url}\n")
                self.install()
        self.config.write_text(f"weather:\n  service: openweathermapv4\n  url: {self.url}\n")
        with mock.patch.object(install_server, "setup_proxy") as migrate:
            self.install()
            migrate.assert_called_once()
        self.input.assert_not_called()
        self.systemctl.assert_not_called()
        self.health.assert_not_called()

    def test_inactive_missing_or_mismatched_services_skip_menu(self):
        for results in (
            [self.unit("dead")], [self.unit(), self.unit("failed")],
            [self.unit(), self.unit(directory="/other")],
            [subprocess.CompletedProcess([], 1)], [FileNotFoundError()],
        ):
            with self.subTest(results=results):
                self.systemctl.side_effect = results
                self.install()
        self.input.assert_not_called()
        self.health.assert_not_called()

    def test_unhealthy_proxy_skips_menu_and_explicit_request_fails_closed(self):
        self.health.return_value = False
        self.install()
        self.input.assert_not_called()
        self.answers["update_components"] = "both"
        with self.assertRaisesRegex(SystemExit, "no running local"):
            self.install()
        self.steps.copy_repo.assert_called_once()

    def test_restart_timeout_blocks_calendar_update(self):
        self.health.side_effect = [True, False]
        with mock.patch("time.monotonic", side_effect=[0, 1, 61]), mock.patch("time.sleep"):
            with self.assertRaisesRegex(SystemExit, "Calendar unchanged"):
                self.install()
        self.steps.install_native_prerequisites.assert_not_called()

    def test_proxy_upgrade_failure_blocks_calendar_update(self):
        self.steps.run.side_effect = subprocess.CalledProcessError(1, ["python3"])
        with self.assertRaisesRegex(SystemExit, "Calendar unchanged"):
            self.install()
        self.steps.install_native_prerequisites.assert_not_called()

    def test_unattended_updates_require_explicit_proxy_choice(self):
        with mock.patch.object(install_server, "NON_INTERACTIVE", True):
            self.install()
            self.systemctl.assert_not_called()
            self.answers["update_components"] = "weather-proxy"
            self.install()
        self.input.assert_not_called()
        self.assertEqual(self.health.call_count, 2)
        self.steps.copy_repo.assert_called_once()

    def test_preview_discovers_proxy_but_never_installs_or_restarts(self):
        self.input.return_value = "weather-proxy"
        self.install(dry_run=True)
        self.assertTrue(self.steps.run.call_args.kwargs["dry_run"])
        self.assertIn("Would verify", self.output.getvalue())
        self.health.assert_called_once()

    def test_private_calendar_config_read_as_service_user(self):
        with mock.patch.object(install_server, "read_simple_yaml", side_effect=PermissionError):
            self.systemctl.return_value = subprocess.CompletedProcess([], 0, stdout=self.config.read_text())
            self.assertEqual(install_server.read_native_config()["weather.url"], self.url)
        command = self.systemctl.call_args.args[0]
        self.assertEqual(command, ["sudo", "runuser", "-u", "inkplate", "--", "cat", str(self.config)])
        self.assertNotIn("private-value", self.output.getvalue())


class InstallerCopyTests(unittest.TestCase):
    def write_version_manifest(self, root):
        (root / ".version.json").write_text(
            json.dumps(
                {
                    "version": "v3.2.0+gabc1234",
                    "revision": "abc1234",
                    "build_date": "2026-06-19T12:00:00+00:00",
                }
            ),
            encoding="utf-8",
        )

    def test_gitignore_covers_installer_secret_backups(self):
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")

        self.assertIn("/.env.bak.*", gitignore.splitlines())
        self.assertIn(
            "/server/config/config.yaml.bak.*",
            gitignore.splitlines(),
        )

    def test_keyboard_interrupt_exits_cleanly(self):
        stderr = io.StringIO()

        with mock.patch("sys.stderr", stderr):
            result = install_server.run_cli(
                mock.Mock(side_effect=KeyboardInterrupt)
            )

        self.assertEqual(result, 130)
        self.assertEqual(stderr.getvalue(), "\nInstaller cancelled.\n")

    def test_container_host_aliases_match_runtime(self):
        self.assertEqual(
            install_server.container_host_alias("docker"),
            "host.docker.internal",
        )
        self.assertEqual(
            install_server.container_host_alias("podman"),
            "host.containers.internal",
        )
        self.assertEqual(
            install_server.container_host_alias("systemd"),
            "localhost",
        )

    @mock.patch.object(install_server.shutil, "which")
    @mock.patch.object(install_server.subprocess, "run")
    def test_podman_compose_prefers_native_provider(self, run, which):
        which.return_value = "/usr/bin/podman"
        run.side_effect = [
            mock.Mock(returncode=0, stderr=""),
            mock.Mock(returncode=0),
        ]

        command = install_server.check_podman_compose(dry_run=False)

        self.assertEqual(command, ["podman", "compose"])

    @mock.patch.object(install_server.shutil, "which")
    @mock.patch.object(install_server.subprocess, "run")
    def test_podman_compose_falls_back_to_external_provider(self, run, which):
        which.side_effect = lambda command: {
            "podman": "/usr/bin/podman",
            "podman-compose": "/usr/bin/podman-compose",
        }.get(command)
        run.side_effect = [
            mock.Mock(returncode=0, stderr=""),
            mock.Mock(returncode=1),
            mock.Mock(returncode=0),
        ]

        command = install_server.check_podman_compose(dry_run=False)

        self.assertEqual(command, ["podman-compose"])

    @mock.patch.object(install_server.shutil, "which", return_value="/usr/bin/docker")
    @mock.patch.object(install_server.subprocess, "run")
    def test_docker_check_requires_compose_and_daemon_access(self, run, which):
        run.side_effect = [
            mock.Mock(returncode=0),
            mock.Mock(returncode=0, stderr=""),
        ]

        command = install_server.check_compose_runtime(
            "docker",
            dry_run=False,
        )

        self.assertEqual(command, ["docker", "compose"])
        self.assertEqual(
            run.call_args_list[0].args[0],
            ["docker", "compose", "version"],
        )
        self.assertEqual(
            run.call_args_list[1].args[0],
            ["docker", "info"],
        )

    @mock.patch.object(install_server.shutil, "which", return_value="/usr/bin/docker")
    @mock.patch.object(install_server.subprocess, "run")
    def test_docker_check_rejects_unavailable_daemon(self, run, which):
        run.side_effect = [
            mock.Mock(returncode=0),
            mock.Mock(returncode=1, stderr="permission denied"),
        ]

        with self.assertRaisesRegex(SystemExit, "cannot talk to the Docker daemon"):
            install_server.check_compose_runtime("docker", dry_run=False)

    def test_compose_runtime_is_checked_before_any_questions(self):
        for mode in ("docker", "podman"):
            with self.subTest(mode=mode):
                with mock.patch.object(
                    install_server,
                    "check_compose_runtime",
                    side_effect=SystemExit("ERROR: runtime unavailable"),
                ) as check_runtime:
                    with mock.patch.object(
                        install_server,
                        "choose_existing_action",
                    ) as choose_existing_action:
                        with mock.patch.object(
                            install_server,
                            "collect_answers",
                        ) as collect_answers:
                            with tempfile.TemporaryDirectory() as temporary_dir:
                                with self.assertRaisesRegex(
                                    SystemExit,
                                    "runtime unavailable",
                                ):
                                    install_server.install_compose(
                                        pathlib.Path(temporary_dir),
                                        dry_run=False,
                                        mode=mode,
                                    )

                check_runtime.assert_called_once_with(mode, False)
                choose_existing_action.assert_not_called()
                collect_answers.assert_not_called()

    def test_compose_update_makes_existing_config_container_readable(self):
        for mode, command in (
            ("docker", ["docker", "compose"]),
            ("podman", ["podman", "compose"]),
        ):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as temporary_dir:
                    root = pathlib.Path(temporary_dir)
                    config_path = root / "server" / "config" / "config.yaml"
                    config_path.parent.mkdir(parents=True)
                    self.write_version_manifest(root)
                    config_path.write_text(
                        "server:\n  port: 8080\n",
                        encoding="utf-8",
                    )
                    config_path.chmod(0o600)

                    with mock.patch.object(
                        install_server,
                        "check_compose_runtime",
                        return_value=command,
                    ):
                        with mock.patch.object(
                            install_server,
                            "choose_existing_action",
                            return_value="update",
                        ):
                            with mock.patch.object(
                                install_server,
                                "prompt_yes_no",
                                return_value=False,
                            ):
                                install_server.install_compose(
                                    root,
                                    dry_run=False,
                                    mode=mode,
                                )

                    self.assertEqual(
                        config_path.stat().st_mode & 0o777,
                        0o644,
                    )

    def test_compose_config_and_env_use_separate_permissions(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = pathlib.Path(temporary_dir)
            self.write_version_manifest(root)
            config_path = root / "server" / "config" / "config.yaml"
            env_path = root / ".env"
            config_path.parent.mkdir(parents=True)

            install_server.write_text_atomic(
                config_path,
                "server:\n",
                dry_run=False,
                mode=0o644,
            )
            install_server.write_text_atomic(
                env_path,
                "SECRET=value\n",
                dry_run=False,
                mode=0o600,
            )

            self.assertEqual(config_path.stat().st_mode & 0o777, 0o644)
            self.assertEqual(env_path.stat().st_mode & 0o777, 0o600)

    def test_sensitive_write_omits_entire_preview_regardless_of_filename(self):
        secret = 'first-fragment\ncontinuation\r\n# comment-fragment\rleft-fragment=right-fragment"\\'
        answers = {
            key: secret
            for key in (
                "weather_api_key", "google_api_key", "google_staticmaps_mapid",
                "netatmo_client_id", "netatmo_client_secret", "netatmo_refresh_token",
                "netatmo_device_id", "netatmo_module_id", "netatmo_wind_module_id",
                "netatmo_rain_module_id",
            )
        }
        text = install_server.render_env(answers, include_optional=True)
        with tempfile.TemporaryDirectory() as temporary_dir:
            for filename in (".env", "weather.env", "custom-secrets.conf"):
                for options in ({}, {"sensitive": True}):
                    with self.subTest(filename=filename, options=options):
                        path = pathlib.Path(temporary_dir) / filename
                        stdout, stderr = io.StringIO(), io.StringIO()
                        with mock.patch("sys.stdout", stdout), mock.patch("sys.stderr", stderr):
                            install_server.write_text_atomic(
                                path, text, dry_run=True, mode=0o600, **options,
                            )
                        self.assertEqual(
                            stdout.getvalue(),
                            f"Would write {path} with mode 0o600\n"
                            "  Contents omitted: may contain secret values.\n",
                        )
                        self.assertEqual(stderr.getvalue(), "")
                        self.assertFalse(path.exists())

    def test_public_config_preview_remains_visible(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = pathlib.Path(temporary_dir) / "config.yaml"
            stdout = io.StringIO()
            with mock.patch("sys.stdout", stdout):
                install_server.write_text_atomic(
                    path, "server:\n  port: 8080\n", dry_run=True,
                    mode=0o644, sensitive=False,
                )
            self.assertIn("  server:\n    port: 8080\n", stdout.getvalue())
            self.assertFalse(path.exists())

    def test_sensitive_write_preserves_contents_and_permissions(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = pathlib.Path(temporary_dir) / "custom-secrets.conf"
            text = 'TOKEN="synthetic-first\nsynthetic-second"\n'
            stdout = io.StringIO()
            with mock.patch("sys.stdout", stdout):
                install_server.write_text_atomic(
                    path, text, dry_run=False, mode=0o600, sensitive=True,
                )
            self.assertEqual(path.read_text(encoding="utf-8"), text)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(stdout.getvalue(), "")

    def test_compose_update_dry_run_omits_preserved_environment(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = pathlib.Path(temporary_dir) / ".env"
            text = 'TOKEN="first\ncontinuation\n# secret-comment\nsecret-left=right"\n'
            path.write_text(text, encoding="utf-8")
            stdout = io.StringIO()
            with mock.patch("sys.stdout", stdout):
                install_server.update_compose_build_env(path, dry_run=True)
            self.assertEqual(
                stdout.getvalue(),
                f"Would write {path} with mode 0o600\n"
                "  Contents omitted: may contain secret values.\n",
            )
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_installation_modes_omit_secret_previews(self):
        answers = json.loads(
            (REPO_ROOT / "bin/install_server.answers.example.json").read_text()
        )
        answers["weather_api_key"] = "synthetic-first\nsynthetic-continuation"
        for mode in ("docker", "podman", "systemd"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as temporary_dir:
                root = pathlib.Path(temporary_dir)
                stdout = io.StringIO()
                with ExitStack() as stack:
                    stack.enter_context(mock.patch("sys.stdout", stdout))
                    for name, value in (
                        ("INSTALLER_ANSWERS", answers),
                        ("NON_INTERACTIVE", True),
                        ("PRIVILEGE_PREFIX", ["sudo"]),
                        ("INSTALL_DIR", root),
                        ("NATIVE_ENV_FILE", root / "weather.env"),
                    ):
                        stack.enter_context(mock.patch.object(install_server, name, value))
                    stack.enter_context(mock.patch.object(
                        install_server, "choose_existing_action", return_value="reconfigure",
                    ))
                    stack.enter_context(mock.patch.object(
                        install_server, "prepare_version_manifest", return_value={},
                    ))
                    if mode == "systemd":
                        stack.enter_context(mock.patch.object(
                            install_server, "validate_native_platform",
                        ))
                        install_server.install_systemd(root, dry_run=True)
                    else:
                        install_server.install_compose(root, dry_run=True, mode=mode)
                output = stdout.getvalue()
                for secret in (
                    "synthetic-first", "synthetic-continuation",
                    answers["google_api_key"], answers["google_staticmaps_mapid"],
                ):
                    self.assertNotIn(secret, output)
                self.assertIn("Contents omitted: may contain secret values.", output)
                self.assertIn("Preview for", output)
                self.assertIn("  server:", output)
                self.assertEqual(list(root.iterdir()), [])

    def test_podman_override_relabels_each_config_mount(self):
        override = (
            REPO_ROOT / "docker-compose.podman.yml"
        ).read_text(encoding="utf-8")

        self.assertEqual(
            override.count(
                "./server/config/config.yaml:/srv/inkplate/server/config/config.yaml:ro,z"
            ),
            3,
        )

    @mock.patch.object(install_server, "run")
    @mock.patch.object(install_server, "check_compose_host_port")
    @mock.patch.object(install_server, "prompt_yes_no", return_value=True)
    @mock.patch.object(
        install_server,
        "choose_existing_action",
        return_value="update",
    )
    @mock.patch.object(
        install_server,
        "check_compose_runtime",
        return_value=["podman-compose"],
    )
    def test_podman_uses_logging_override(
        self,
        check_compose_runtime,
        choose_existing_action,
        prompt_yes_no,
        check_compose_host_port,
        run,
    ):
        with tempfile.TemporaryDirectory() as temporary_dir:
            self.write_version_manifest(pathlib.Path(temporary_dir))
            install_server.install_compose(
                pathlib.Path(temporary_dir),
                dry_run=False,
                mode="podman",
            )

        self.assertEqual(
            run.call_args_list,
            [
                mock.call(
                    [
                        "podman-compose",
                        "-f",
                        "docker-compose.yml",
                        "-f",
                        "docker-compose.podman.yml",
                        "build",
                        "inkplate",
                    ],
                    dry_run=False,
                ),
                mock.call(
                    [
                        "podman-compose",
                        "-f",
                        "docker-compose.yml",
                        "-f",
                        "docker-compose.podman.yml",
                        "up",
                        "--no-build",
                        "-d",
                    ],
                    dry_run=False,
                ),
            ],
        )
        check_compose_host_port.assert_called_once_with(
            [
                "podman-compose",
                "-f",
                "docker-compose.yml",
                "-f",
                "docker-compose.podman.yml",
            ],
            8080,
            dry_run=False,
        )

    @mock.patch.object(
        install_server,
        "run",
        side_effect=subprocess.CalledProcessError(125, ["podman", "compose"]),
    )
    @mock.patch.object(install_server, "check_compose_host_port")
    @mock.patch.object(install_server, "prompt_yes_no", return_value=True)
    @mock.patch.object(
        install_server,
        "choose_existing_action",
        return_value="update",
    )
    @mock.patch.object(
        install_server,
        "check_compose_runtime",
        return_value=["podman", "compose"],
    )
    def test_compose_failure_exits_without_python_traceback(
        self,
        check_compose_runtime,
        choose_existing_action,
        prompt_yes_no,
        check_compose_host_port,
        run,
    ):
        with tempfile.TemporaryDirectory() as temporary_dir:
            self.write_version_manifest(pathlib.Path(temporary_dir))
            with self.assertRaisesRegex(
                SystemExit,
                "Podman Compose failed with exit status 125",
            ):
                install_server.install_compose(
                    pathlib.Path(temporary_dir),
                    dry_run=False,
                    mode="podman",
                )

    @mock.patch.object(install_server, "compose_service_is_running")
    @mock.patch.object(install_server, "tcp_port_is_available")
    def test_compose_port_check_rejects_collision_for_docker_and_podman(
        self,
        tcp_port_is_available,
        compose_service_is_running,
    ):
        compose_service_is_running.return_value = False
        tcp_port_is_available.return_value = False

        for command in (
            ["docker", "compose"],
            [
                "podman",
                "compose",
                "-f",
                "docker-compose.yml",
                "-f",
                "docker-compose.podman.yml",
            ],
        ):
            with self.subTest(command=command):
                with self.assertRaisesRegex(
                    SystemExit,
                    "host TCP port 8080 is already in use",
                ):
                    install_server.check_compose_host_port(
                        command,
                        8080,
                        dry_run=False,
                    )

    @mock.patch.object(
        install_server,
        "compose_service_is_running",
        return_value=True,
    )
    @mock.patch.object(install_server, "tcp_port_is_available")
    def test_compose_port_check_allows_own_running_service(
        self,
        tcp_port_is_available,
        compose_service_is_running,
    ):
        install_server.check_compose_host_port(
            ["docker", "compose"],
            8080,
            dry_run=False,
        )

        tcp_port_is_available.assert_not_called()

    def test_compose_env_uses_selected_server_port(self):
        env = install_server.render_env(
            {
                "weather_api_key": "weather",
                "google_api_key": "google",
                "google_staticmaps_mapid": "map",
                "port": 9090,
            },
            include_optional=False,
            compose=True,
            build_metadata={
                "build_date": "2026-06-22T18:00:00+00:00",
                "revision": "abc1234",
                "version": "v4.0.0+gabc1234",
            },
        )

        self.assertIn("INKPLATE_SERVER_PORT=9090", env)
        self.assertIn(
            "INKPLATE_IMAGE=inkplate10-weather-cal:local",
            env,
        )
        self.assertIn(
            "INKPLATE_BUILD_DATE=2026-06-22T18:00:00+00:00",
            env,
        )
        self.assertIn("INKPLATE_VCS_REF=abc1234", env)
        self.assertIn("INKPLATE_VERSION=v4.0.0+gabc1234", env)

    def test_compose_update_preserves_secrets_and_removes_old_flavour(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            env_path = pathlib.Path(temporary_dir) / ".env"
            env_path.write_text(
                "WEATHER_API_KEY=secret\nINKPLATE_BUILD_TARGET=full\n",
                encoding="utf-8",
            )

            install_server.update_compose_build_env(
                env_path,
                build_metadata={
                    "build_date": "2026-06-22T18:00:00+00:00",
                    "revision": "abc1234",
                    "version": "v4.0.0+gabc1234",
                },
                dry_run=False,
            )

            updated = env_path.read_text(encoding="utf-8")
            self.assertIn("WEATHER_API_KEY=secret", updated)
            self.assertNotIn("INKPLATE_BUILD_TARGET", updated)
            self.assertIn(
                "INKPLATE_IMAGE=inkplate10-weather-cal:local",
                updated,
            )
            self.assertIn("INKPLATE_VCS_REF=abc1234", updated)
            self.assertIn("INKPLATE_VERSION=v4.0.0+gabc1234", updated)

    def test_compose_uses_selected_port_for_mapping_and_healthcheck(self):
        compose = (REPO_ROOT / "docker-compose.yml").read_text(
            encoding="utf-8"
        )

        self.assertIn(
            '"${INKPLATE_SERVER_PORT:-8080}:${INKPLATE_SERVER_PORT:-8080}"',
            compose,
        )
        self.assertIn(
            "127.0.0.1:${INKPLATE_SERVER_PORT:-8080}/api/v1/ready",
            compose,
        )
        self.assertNotIn("target:", compose)
        self.assertIn(
            "image: ${INKPLATE_IMAGE:-inkplate10-weather-cal:local}",
            compose,
        )
        self.assertIn(
            "BUILD_DATE: ${INKPLATE_BUILD_DATE:-unknown}",
            compose,
        )
        self.assertIn(
            "VCS_REF: ${INKPLATE_VCS_REF:-unknown}",
            compose,
        )
        self.assertIn(
            "VERSION: ${INKPLATE_VERSION:-local}",
            compose,
        )

    def test_disabled_mqtt_features_skip_connection_questions(self):
        answers = {
            "host": "0.0.0.0",
            "port": 8080,
            "refresh_minutes": 180,
            "location": "Landry, FR",
            "weather_service": "openweathermapv3",
            "weather_api_key": "weather-key",
            "google_api_key": "google-key",
            "google_staticmaps_mapid": "map-id",
            "num_hourly_forecasts": 6,
            "forecast_slice_hours": 3,
            "forecast_lead_minutes": 15,
            "metric": True,
            "netatmo_enabled": False,
            "mqtt_weather_enabled": False,
            "mqtt_diagnostics_enabled": False,
        }
        previous_answers = install_server.INSTALLER_ANSWERS
        previous_non_interactive = install_server.NON_INTERACTIVE
        install_server.INSTALLER_ANSWERS = answers
        install_server.NON_INTERACTIVE = True
        try:
            result = install_server.collect_answers({}, {}, mode="podman")
        finally:
            install_server.INSTALLER_ANSWERS = previous_answers
            install_server.NON_INTERACTIVE = previous_non_interactive

        self.assertEqual(
            result["mqtt_weather_broker"],
            "host.containers.internal",
        )
        self.assertEqual(result["mqtt_weather_port"], 1883)
        self.assertEqual(
            result["mqtt_diagnostics_broker"],
            "host.containers.internal",
        )
        self.assertEqual(result["mqtt_diagnostics_port"], 1883)

    def test_weather_choices_match_registered_forecast_providers(self):
        choices = install_server.weather_provider_choices()

        self.assertEqual(
            {name for name, _ in choices},
            set(install_server.FORECAST_PROVIDERS),
        )

    def test_rendered_config_uses_runtime_output_defaults(self):
        answers = {
            "port": 8080,
            "refresh_minutes": 180,
            "weather_service": "openweathermapv3",
            "num_hourly_forecasts": 6,
            "metric": True,
            "netatmo_enabled": False,
            "location": "Landry, FR",
            "mqtt_weather_enabled": False,
            "mqtt_weather_broker": "",
            "mqtt_weather_port": 1883,
            "mqtt_weather_base_topic": "",
            "mqtt_diagnostics_enabled": False,
            "mqtt_diagnostics_broker": "",
            "mqtt_diagnostics_port": 1883,
            "mqtt_diagnostics_topic": "",
        }

        config = install_server.render_config(answers, mode="docker")

        self.assertIn('  host: "0.0.0.0"', config)
        self.assertIn(
            f"  default: {install_server.DEFAULT_OUTPUT_PROFILE}",
            config,
        )
        self.assertIn(
            f"      renderer: {install_server.DEFAULT_RENDERER}",
            config,
        )
        self.assertIn(
            f"      width: {install_server.DEFAULT_IMAGE_WIDTH}",
            config,
        )
        self.assertIn(
            f"      height: {install_server.DEFAULT_IMAGE_HEIGHT}",
            config,
        )
        self.assertIn(
            f"  forecastslicehours: {install_server.DEFAULT_FORECAST_SLICE_HOURS}",
            config,
        )
        self.assertIn(
            f"  forecastleadminutes: {install_server.DEFAULT_FORECAST_LEAD_MINUTES}",
            config,
        )

    def test_rendered_config_always_uses_pillow_renderer(self):
        answers = {
            "port": 8080,
            "refresh_minutes": 180,
            "weather_service": "openweathermapv3",
            "num_hourly_forecasts": 6,
            "metric": True,
            "netatmo_enabled": False,
            "location": "Landry, FR",
            "mqtt_weather_enabled": False,
            "mqtt_weather_broker": "",
            "mqtt_weather_port": 1883,
            "mqtt_weather_base_topic": "",
            "mqtt_diagnostics_enabled": False,
            "mqtt_diagnostics_broker": "",
            "mqtt_diagnostics_port": 1883,
            "mqtt_diagnostics_topic": "",
        }

        config = install_server.render_config(answers, mode="docker")

        self.assertIn("      renderer: pillow", config)

    def test_update_requires_reconfigure_for_removed_firefox_renderer(self):
        config = {
            "outputs.default": "portrait",
            "outputs.profiles.portrait.renderer": "pillow",
            "outputs.profiles.landscape.renderer": "firefox",
        }

        with self.assertRaisesRegex(SystemExit, "removed in v4"):
            install_server.require_renderer_migration(config, "update")

    def test_reconfigure_migrates_removed_firefox_renderer(self):
        config = {
            "outputs.default": "portrait",
            "outputs.profiles.portrait.renderer": "firefox",
        }

        install_server.require_renderer_migration(config, "update_reconfigure")

    @mock.patch.object(install_server, "run")
    def test_native_prerequisites_exclude_browser_packages(self, run):
        install_server.install_native_prerequisites(False)
        packages = run.call_args_list[1].args[0]
        self.assertNotIn("firefox-esr", packages)
        self.assertNotIn("firefox", packages)
        self.assertNotIn("curl", packages)

    @mock.patch.object(install_server, "run")
    def test_native_dependencies_remove_browser_packages(self, run):
        install_server.refresh_dependencies(False)
        self.assertTrue(
            any(
                value.endswith("requirements.txt")
                for value in run.call_args_list[0].args[0]
            ),
        )
        run.assert_called_once()
        self.assertTrue(run.call_args.args[0][0].startswith("/opt/inkplate/releases/"))

    def test_rendered_config_uses_refresh_minutes(self):
        answers = {
            "host": "192.0.2.10",
            "port": 8080,
            "refresh_minutes": 15,
            "weather_service": "openweathermapv3",
            "num_hourly_forecasts": 6,
            "metric": True,
            "netatmo_enabled": False,
            "location": "Landry, FR",
            "mqtt_weather_enabled": False,
            "mqtt_weather_broker": "",
            "mqtt_weather_port": 1883,
            "mqtt_weather_base_topic": "",
            "mqtt_diagnostics_enabled": False,
            "mqtt_diagnostics_broker": "",
            "mqtt_diagnostics_port": 1883,
            "mqtt_diagnostics_topic": "",
        }

        config = install_server.render_config(answers, mode="systemd")

        self.assertIn('  host: "192.0.2.10"', config)
        self.assertIn("  refreshminutes: 15", config)

    def test_rendered_config_quotes_ipv6_bind_address(self):
        answers = {
            "host": "::",
            "port": 8080,
            "refresh_minutes": 15,
            "weather_service": "openweathermapv3",
            "num_hourly_forecasts": 6,
            "metric": True,
            "netatmo_enabled": False,
            "location": "Landry, FR",
            "mqtt_weather_enabled": False,
            "mqtt_weather_broker": "",
            "mqtt_weather_port": 1883,
            "mqtt_weather_base_topic": "",
            "mqtt_diagnostics_enabled": False,
            "mqtt_diagnostics_broker": "",
            "mqtt_diagnostics_port": 1883,
            "mqtt_diagnostics_topic": "",
        }

        config = install_server.render_config(answers, mode="systemd")

        self.assertIn('  host: "::"', config)

    def test_podman_config_uses_container_data_path(self):
        answers = {
            "port": 8080,
            "refresh_minutes": 15,
            "weather_service": "openweathermapv3",
            "num_hourly_forecasts": 6,
            "metric": True,
            "netatmo_enabled": False,
            "location": "Landry, FR",
            "mqtt_weather_enabled": False,
            "mqtt_weather_broker": "",
            "mqtt_weather_port": 1883,
            "mqtt_weather_base_topic": "",
            "mqtt_diagnostics_enabled": False,
            "mqtt_diagnostics_broker": "",
            "mqtt_diagnostics_port": 1883,
            "mqtt_diagnostics_topic": "",
        }

        config = install_server.render_config(answers, mode="podman")

        self.assertNotIn("netatmo", config)
        self.assertIn("http://weather-proxy:8090", config)
        self.assertIn("    broker: host.containers.internal", config)

    def test_legacy_refresh_hours_are_converted_for_reconfiguration(self):
        self.assertEqual(
            install_server.configured_refresh_minutes(
                {"server.refreshhours": "0.3"}
            ),
            18,
        )

    def test_refresh_minutes_take_precedence_during_reconfiguration(self):
        self.assertEqual(
            install_server.configured_refresh_minutes(
                {
                    "server.refreshminutes": "15",
                    "server.refreshhours": "3",
                }
            ),
            15,
        )

    def test_legacy_non_interactive_refresh_hours_are_converted(self):
        self.assertEqual(
            install_server.configured_refresh_minutes(
                {},
                {"refresh_hours": 0.25},
            ),
            15,
        )

    def test_runtime_manifest_excludes_secrets_and_provider_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "bin").mkdir()
            manifest = (REPO_ROOT / "bin/calendar-runtime.txt").read_text()
            (root / "bin/calendar-runtime.txt").write_text(manifest)
            allowed = set(manifest.splitlines())
            private = {"server/config/weather.env", "server/config/config.yaml", ".env.bak.1",
                       ".remote/answers.json", "server/views/html/map.png", "firmware-config.yaml",
                       "server/data/netatmo-token.json", "server/weather/netatmo/netatmo.py"}
            for entry in allowed | private:
                (root / entry).parent.mkdir(parents=True, exist_ok=True)
                (root / entry).write_text("private" if entry in private else "asset")
            staged = root / "release"
            install_server.stage_calendar(root, staged)
            self.assertTrue((staged / "server/views/html/icon/cloudy.png").exists())
            self.assertFalse(any((staged / entry).exists() for entry in private))
            self.assertFalse(any(path.startswith("server/weather_proxy/") for path in allowed))
            context = (REPO_ROOT / ".dockerignore").read_text().splitlines()
            for item in allowed:
                self.assertIn("!" + item, context)
                if item != ".version.json":
                    self.assertTrue((REPO_ROOT / item).is_file())

    @mock.patch.object(install_server, "generate_version_manifest")
    def test_generates_version_manifest_for_checkout(
        self,
        generate_version_manifest,
    ):
        generate_version_manifest.return_value = {
            "version": "v3.2.0+gabc1234.dirty",
            "revision": "abc1234",
            "build_date": "2026-06-19T12:00:00+00:00",
        }
        with tempfile.TemporaryDirectory() as source_dir:
            source = pathlib.Path(source_dir)
            (source / ".git").mkdir()

            manifest = install_server.prepare_version_manifest(
                source,
                dry_run=False,
            )

        self.assertEqual(manifest["version"], "v3.2.0+gabc1234.dirty")
        generate_version_manifest.assert_called_once_with(source)

    @mock.patch.object(install_server, "generate_version_manifest")
    def test_preserves_version_manifest_supplied_by_remote_bundle(
        self,
        generate_version_manifest,
    ):
        manifest = {
            "version": "v3.2.0+gabc1234",
            "revision": "abc1234",
            "build_date": "2026-06-19T12:00:00+00:00",
        }
        with tempfile.TemporaryDirectory() as source_dir:
            source = pathlib.Path(source_dir)
            (source / ".version.json").write_text(
                json.dumps(manifest),
                encoding="utf-8",
            )

            result = install_server.prepare_version_manifest(
                source,
                dry_run=False,
            )

        self.assertEqual(result, manifest)
        generate_version_manifest.assert_not_called()

    def test_verifies_installed_runtime_files(self):
        with tempfile.TemporaryDirectory() as source_dir:
            with tempfile.TemporaryDirectory() as install_dir:
                source = pathlib.Path(source_dir)
                installed = pathlib.Path(install_dir)
                for relative in (
                    pathlib.Path(".version.json"),
                    pathlib.Path("server/server.py"),
                    pathlib.Path("server/producer_config.py"),
                    pathlib.Path("server/web.py"),
                ):
                    (source / relative).parent.mkdir(parents=True, exist_ok=True)
                    (installed / relative).parent.mkdir(
                        parents=True,
                        exist_ok=True,
                    )
                    (source / relative).write_text("same", encoding="utf-8")
                    (installed / relative).write_text("same", encoding="utf-8")

                install_server.verify_installed_runtime(source, installed)

    def test_rejects_stale_installed_runtime_files(self):
        with tempfile.TemporaryDirectory() as source_dir:
            with tempfile.TemporaryDirectory() as install_dir:
                source = pathlib.Path(source_dir)
                installed = pathlib.Path(install_dir)
                for relative in (
                    pathlib.Path(".version.json"),
                    pathlib.Path("server/server.py"),
                    pathlib.Path("server/producer_config.py"),
                    pathlib.Path("server/web.py"),
                ):
                    (source / relative).parent.mkdir(parents=True, exist_ok=True)
                    (installed / relative).parent.mkdir(
                        parents=True,
                        exist_ok=True,
                    )
                    (source / relative).write_text("new", encoding="utf-8")
                    (installed / relative).write_text("new", encoding="utf-8")
                (installed / "server/server.py").write_text(
                    "old",
                    encoding="utf-8",
                )

                with self.assertRaisesRegex(
                    SystemExit,
                    "server/server.py",
                ):
                    install_server.verify_installed_runtime(source, installed)

    def test_rejects_deployment_tree_without_git_or_version_manifest(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = pathlib.Path(temporary_dir)

            with self.assertRaisesRegex(
                SystemExit,
                "application version metadata is unavailable",
            ):
                install_server.prepare_version_manifest(
                    root,
                    dry_run=False,
                )

    @mock.patch.object(install_server, "run")
    def test_removes_only_legacy_application_logs(self, run):
        install_server.remove_legacy_application_logs(dry_run=False)

        run.assert_called_once_with(
            [
                "find",
                "/srv/inkplate",
                "-maxdepth",
                "1",
                "-type",
                "f",
                "-name",
                "eink-cal-server.log*",
                "-delete",
            ],
            sudo=True,
            dry_run=False,
        )
