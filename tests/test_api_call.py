import dataclasses
import os
import time
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import requests
import requests_mock

from codecarbon.core.api_client import ApiClient, _attach_local_timezone
from codecarbon.core.schemas import ExperimentCreate, OrganizationCreate, ProjectCreate
from codecarbon.output import EmissionsData

conf = {
    "os": "macOS-10.15.7-x86_64-i386-64bit",
    "python_version": "3.8.0",
    "codecarbon_version": "2.1.3",
    "cpu_count": 12,
    "cpu_model": "Intel(R) Core(TM) i7-8850H CPU @ 2.60GHz",
    "gpu_count": 4,
    "gpu_model": "NVIDIA",
    "longitude": -7.6174,
    "latitude": 33.5822,
    "region": "EUROPE",
    "provider": "GCP",
    "ram_total_size": 83948.22,
    "tracking_mode": "Machine",
}


class TestApi(unittest.TestCase):
    def test_get_headers_prefers_api_key_over_access_token(self):
        api = ApiClient(
            endpoint_url="http://test.com",
            api_key="api-key",
            access_token="access-token",
            create_run_automatically=False,
        )

        headers = api._get_headers()

        self.assertEqual(headers["x-api-token"], "api-key")
        self.assertNotIn("Authorization", headers)

    def test_set_access_token_updates_client(self):
        api = ApiClient(endpoint_url="http://test.com", create_run_automatically=False)

        api.set_access_token("updated-token")

        self.assertEqual(api.access_token, "updated-token")

    def test_api_read_only(self):
        api = ApiClient(
            endpoint_url="http://test.com",
            api_key="Toto",
            conf=None,
            create_run_automatically=False,
        )
        self.assertIsNone(api.experiment_id)
        self.assertEqual(api.api_key, "Toto")
        self.assertEqual(api.url, "http://test.com")
        self.assertIsNone(api.run_id)

    def test_call_api(self):
        with requests_mock.Mocker() as m:
            m.post(
                "http://test.com/runs",
                json={
                    "id": "82ba0923-0713-4da1-9e57-cea70b460ee9",
                    "timestamp": "2021-04-04T08:43:00+02:00",
                    "experiment_id": "8edb03e1-9a28-452a-9c93-a3b6560136d7",
                    "os": "macOS-10.15.7-x86_64-i386-64bit",
                    "python_version": "3.8.0",
                    "codecarbon_version": "2.1.3",
                    "cpu_count": 12,
                    "cpu_model": "Intel(R) Core(TM) i7-8850H CPU @ 2.60GHz",
                    "gpu_count": 4,
                    "gpu_model": "NVIDIA",
                    "longitude": -7.6174,
                    "latitude": 33.5822,
                    "region": "EUROPE",
                    "provider": "AWS",
                    "ram_total_size": 83948.22,
                    "tracking_mode": "Machine",
                },
                status_code=201,
            )
            api = ApiClient(
                experiment_id="experiment_id",
                endpoint_url="http://test.com",
                api_key="Toto",
                conf=conf,
            )
            assert api.run_id == "82ba0923-0713-4da1-9e57-cea70b460ee9"

        with requests_mock.Mocker() as m:
            m.post("http://test.com/emissions", status_code=201)
            carbon_emission = EmissionsData(
                timestamp="222",
                project_name="",
                run_id=uuid4(),
                experiment_id="test",
                duration=1.5,
                emissions=2.0,
                emissions_rate=2.0,
                cpu_energy=2,
                gpu_energy=0,
                ram_energy=1,
                cpu_power=3.0,
                gpu_power=0,
                ram_power=0.15,
                energy_consumed=3.0,
                water_consumed=0.0,
                country_name="Groland",
                country_iso_code="GRD",
                region="EU",
                on_cloud="N",
                cloud_provider="",
                cloud_region="",
                os="Linux",
                python_version="3.8.0",
                codecarbon_version="2.1.3",
                gpu_count=4,
                gpu_model="NVIDIA",
                cpu_count=12,
                cpu_model="Intel",
                longitude=-7.6174,
                latitude=33.5822,
                ram_total_size=83948.22,
                tracking_mode="Machine",
                cpu_utilization_percent=12.5,
                gpu_utilization_percent=34.5,
                ram_utilization_percent=56.5,
                wue=0.8,
            )
            assert api.add_emission(dataclasses.asdict(carbon_emission))
            payload = m.last_request.json()
            assert payload["cpu_utilization_percent"] == 12.5
            assert payload["gpu_utilization_percent"] == 34.5
            assert payload["ram_utilization_percent"] == 56.5
            assert payload["wue"] == 0.8

    def test_add_emission_retries_rounded_duration_on_old_server(self):
        emission = {
            "duration": 15.0023,
            "emissions": 2.0,
            "emissions_rate": 2.0,
            "cpu_power": 3.0,
            "gpu_power": 0,
            "ram_power": 0.15,
            "cpu_energy": 2,
            "gpu_energy": 0,
            "ram_energy": 1,
            "energy_consumed": 3.0,
        }
        with requests_mock.Mocker() as m:
            m.post(
                "http://test.com/emissions",
                [{"status_code": 422}, {"status_code": 201}],
            )
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                create_run_automatically=False,
            )
            api.run_id = "run-1"

            self.assertTrue(api.add_emission(emission))

            self.assertEqual(m.call_count, 2)
            self.assertEqual(m.request_history[0].json()["duration"], 15.0023)
            retried = m.request_history[1].json()["duration"]
            self.assertIsInstance(retried, int)
            self.assertEqual(retried, 15)

    def test_add_emission_drops_subsecond_duration_on_old_server(self):
        """An old server 422s on a fractional duration; below 1s we must drop
        the emission (matching the old client, which never sent it), not
        inflate it to 1s."""
        emission = {
            "duration": 0.004,
            "emissions": 2.0,
            "emissions_rate": 2.0,
            "cpu_power": 3.0,
            "gpu_power": 0,
            "ram_power": 0.15,
            "cpu_energy": 2,
            "gpu_energy": 0,
            "ram_energy": 1,
            "energy_consumed": 3.0,
        }
        with requests_mock.Mocker() as m:
            m.post("http://test.com/emissions", status_code=422)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                create_run_automatically=False,
            )
            api.run_id = "run-1"

            self.assertFalse(api.add_emission(emission))

            self.assertEqual(m.call_count, 1)

    def test_create_run_rounds_coordinates(self):
        with requests_mock.Mocker() as m:
            m.post("http://test.com/runs", json={"id": "run-1"}, status_code=201)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                conf=conf,
                create_run_automatically=False,
            )

            api._create_run("exp-1")

            payload = m.last_request.json()
            self.assertEqual(payload["longitude"], -7.6)
            self.assertEqual(payload["latitude"], 33.6)

    def test_create_run_keeps_unknown_coordinates_null(self):
        offline_conf = dict(conf, longitude=None, latitude=None)
        with requests_mock.Mocker() as m:
            m.post("http://test.com/runs", json={"id": "run-1"}, status_code=201)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                conf=offline_conf,
                create_run_automatically=False,
            )

            self.assertEqual(api._create_run("exp-1"), "run-1")

            payload = m.last_request.json()
            self.assertIsNone(payload["longitude"])
            self.assertIsNone(payload["latitude"])

    def test_check_auth_raises_on_error(self):
        with requests_mock.Mocker() as m:
            m.get("http://test.com/auth/check", text="bad", status_code=401)
            api = ApiClient(
                endpoint_url="http://test.com",
                access_token="token",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.check_auth()

    def test_check_organization_exists_raises_when_list_fails(self):
        with requests_mock.Mocker() as m:
            m.get("http://test.com/organizations", text="bad", status_code=500)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.check_organization_exists("missing")

    def test_create_organization_skips_when_name_exists(self):
        organization = OrganizationCreate(name="existing", description="desc")
        existing_org = {"id": "org-1", "name": "existing"}

        with requests_mock.Mocker() as m:
            m.get("http://test.com/organizations", json=[existing_org], status_code=200)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            self.assertEqual(api.create_organization(organization), existing_org)
            self.assertEqual(m.call_count, 1)

    def test_add_emission_returns_false_when_run_creation_fails(self):
        api = ApiClient(
            endpoint_url="http://test.com",
            experiment_id="exp-1",
            conf=conf,
            create_run_automatically=False,
        )

        api._create_run = lambda experiment_id: None

        self.assertFalse(
            api.add_emission(
                {
                    "duration": 2,
                    "emissions": 1.0,
                    "emissions_rate": 1.0,
                    "cpu_power": 1.0,
                    "gpu_power": 0.0,
                    "ram_power": 0.5,
                    "cpu_energy": 0.1,
                    "gpu_energy": 0.0,
                    "ram_energy": 0.1,
                    "energy_consumed": 0.2,
                }
            )
        )

    def test_add_emission_sends_millisecond_duration_unchanged(self):
        """A sub-second duration is sent as is, not rounded."""
        with requests_mock.Mocker() as m:
            m.post("http://test.com/emissions", json={"id": "em-1"}, status_code=201)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                conf=conf,
                create_run_automatically=False,
            )
            api.run_id = "run-1"

            self.assertTrue(
                api.add_emission(
                    {
                        "duration": 0.0042,
                        "emissions": 1.0,
                        "emissions_rate": 1.0,
                        "cpu_power": 1.0,
                        "gpu_power": 0.0,
                        "ram_power": 0.5,
                        "cpu_energy": 0.1,
                        "gpu_energy": 0.0,
                        "ram_energy": 0.1,
                        "energy_consumed": 0.2,
                    }
                )
            )
            self.assertEqual(m.last_request.json()["duration"], 0.0042)

    def test_add_emission_skips_zero_duration(self):
        """A zero-length flush would be a 422: the server requires duration > 0."""
        with requests_mock.Mocker() as m:
            m.post("http://test.com/emissions", json={"id": "em-1"}, status_code=201)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                conf=conf,
                create_run_automatically=False,
            )
            api.run_id = "run-1"

            self.assertFalse(
                api.add_emission(
                    {
                        "duration": 0.0,
                        "emissions": 0.0,
                        "emissions_rate": 0.0,
                        "cpu_power": 1.0,
                        "gpu_power": 0.0,
                        "ram_power": 0.5,
                        "cpu_energy": 0.0,
                        "gpu_energy": 0.0,
                        "ram_energy": 0.0,
                        "energy_consumed": 0.0,
                    }
                )
            )
            self.assertFalse(m.called)

    def test_add_emission_raises_on_unsuccessful_post(self):
        with requests_mock.Mocker() as m:
            m.post("http://test.com/emissions", text="bad", status_code=500)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                conf=conf,
                create_run_automatically=False,
            )
            api.run_id = "run-1"

            with self.assertRaises(requests.exceptions.HTTPError):
                api.add_emission(
                    {
                        "duration": 2,
                        "emissions": 1.0,
                        "emissions_rate": 1.0,
                        "cpu_power": 1.0,
                        "gpu_power": 0.0,
                        "ram_power": 0.5,
                        "cpu_energy": 0.1,
                        "gpu_energy": 0.0,
                        "ram_energy": 0.1,
                        "energy_consumed": 0.2,
                    }
                )

    def test_create_run_raises_on_unsuccessful_status(self):
        with requests_mock.Mocker() as m:
            m.post("http://test.com/runs", text="bad", status_code=400)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="experiment_id",
                api_key="Toto",
                conf=conf,
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api._create_run("experiment_id")
            self.assertIsNone(api.run_id)

    def test_create_run_raises_on_unexpected_2xx_status(self):
        with requests_mock.Mocker() as m:
            m.post("http://test.com/runs", json={}, status_code=200)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="experiment_id",
                api_key="Toto",
                conf=conf,
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError) as ctx:
                api._create_run("experiment_id")
            self.assertIn("Unexpected status 200", str(ctx.exception))
            self.assertIsNone(api.run_id)

    def test_add_emission_raises_on_unexpected_2xx_status(self):
        with requests_mock.Mocker() as m:
            m.post("http://test.com/emissions", json={}, status_code=200)
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                conf=conf,
                create_run_automatically=False,
            )
            api.run_id = "run-1"

            with self.assertRaises(requests.exceptions.HTTPError) as ctx:
                api.add_emission(
                    {
                        "duration": 2,
                        "emissions": 1.0,
                        "emissions_rate": 1.0,
                        "cpu_power": 1.0,
                        "gpu_power": 0.0,
                        "ram_power": 0.5,
                        "cpu_energy": 0.1,
                        "gpu_energy": 0.0,
                        "ram_energy": 0.1,
                        "energy_consumed": 0.2,
                    }
                )
            self.assertIn("Unexpected status 200", str(ctx.exception))

    def test_list_experiments_from_project_raises_on_error(self):
        with requests_mock.Mocker() as m:
            m.get(
                "http://test.com/projects/proj-1/experiments",
                text="bad",
                status_code=500,
            )
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.list_experiments_from_project("proj-1")

    def test_set_experiment_updates_value(self):
        api = ApiClient(endpoint_url="http://test.com", create_run_automatically=False)

        api.set_experiment("exp-2")

        self.assertEqual(api.experiment_id, "exp-2")

    def test_add_experiment_raises_on_error(self):
        experiment = ExperimentCreate(
            timestamp="2024-01-01T00:00:00+00:00",
            name="exp",
            description="desc",
            on_cloud=False,
            project_id="proj-1",
        )
        with requests_mock.Mocker() as m:
            m.post("http://test.com/experiments", text="bad", status_code=500)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.add_experiment(experiment)

    def test_get_experiment_raises_on_error(self):
        with requests_mock.Mocker() as m:
            m.get("http://test.com/experiments/exp-1", text="bad", status_code=404)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.get_experiment("exp-1")

    def test_create_run_raises_on_connection_error(self):
        with requests_mock.Mocker() as m:
            m.post(
                "http://test.com/runs",
                exc=requests.exceptions.ConnectionError("API unreachable"),
            )
            with self.assertRaises(requests.exceptions.ConnectionError):
                ApiClient(
                    experiment_id="experiment_id",
                    endpoint_url="http://test.com",
                    api_key="Toto",
                    conf=conf,
                )

    def test_create_run_raises_on_unexpected_error(self):
        """A non HTTP, non connection error is logged then re-raised as is."""
        with requests_mock.Mocker() as m:
            m.post("http://test.com/runs", exc=requests.exceptions.Timeout("too slow"))
            with self.assertRaises(requests.exceptions.Timeout):
                ApiClient(
                    experiment_id="experiment_id",
                    endpoint_url="http://test.com",
                    api_key="Toto",
                    conf=conf,
                )

    def test_add_emission_raises_on_unexpected_error(self):
        """A non HTTP error raised while posting an emission is re-raised as is."""
        with requests_mock.Mocker() as m:
            m.post(
                "http://test.com/emissions", exc=requests.exceptions.Timeout("too slow")
            )
            api = ApiClient(
                endpoint_url="http://test.com",
                experiment_id="exp-1",
                conf=conf,
                create_run_automatically=False,
            )
            api.run_id = "run-1"

            with self.assertRaises(requests.exceptions.Timeout):
                api.add_emission(
                    {
                        "duration": 2,
                        "emissions": 1.0,
                        "emissions_rate": 1.0,
                        "cpu_power": 1.0,
                        "gpu_power": 0.0,
                        "ram_power": 0.5,
                        "cpu_energy": 0.1,
                        "gpu_energy": 0.0,
                        "ram_energy": 0.1,
                        "energy_consumed": 0.2,
                    }
                )

    def test_create_organization_raises_on_error(self):
        organization = OrganizationCreate(name="new-org", description="desc")

        with requests_mock.Mocker() as m:
            # No organization with that name yet, so the creation is attempted.
            m.get("http://test.com/organizations", json=[], status_code=200)
            m.post("http://test.com/organizations", text="bad", status_code=500)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.create_organization(organization)

    def test_get_organization_raises_on_error(self):
        with requests_mock.Mocker() as m:
            m.get("http://test.com/organizations/org-1", text="bad", status_code=404)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.get_organization("org-1")

    def test_update_organization_raises_on_error(self):
        organization = OrganizationCreate(name="org", description="desc")
        organization.id = "org-1"

        with requests_mock.Mocker() as m:
            m.patch("http://test.com/organizations/org-1", text="bad", status_code=500)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.update_organization(organization)

    def test_list_projects_from_organization_raises_on_error(self):
        with requests_mock.Mocker() as m:
            m.get(
                "http://test.com/organizations/org-1/projects",
                text="bad",
                status_code=500,
            )
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.list_projects_from_organization("org-1")

    def test_create_project_raises_on_error(self):
        project = ProjectCreate(
            name="project", description="desc", organization_id="org-1"
        )

        with requests_mock.Mocker() as m:
            m.post("http://test.com/projects", text="bad", status_code=500)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.create_project(project)

    def test_get_project_raises_on_error(self):
        with requests_mock.Mocker() as m:
            m.get("http://test.com/projects/proj-1", text="bad", status_code=404)
            api = ApiClient(
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )

            with self.assertRaises(requests.exceptions.HTTPError):
                api.get_project("proj-1")

    def _make_emission_payload(self, timestamp):
        return dataclasses.asdict(
            EmissionsData(
                timestamp=timestamp,
                project_name="",
                run_id=uuid4(),
                experiment_id="test",
                duration=1.5,
                emissions=2.0,
                emissions_rate=2.0,
                cpu_energy=2,
                gpu_energy=0,
                ram_energy=1,
                cpu_power=3.0,
                gpu_power=0,
                ram_power=0.15,
                energy_consumed=3.0,
                water_consumed=0.0,
                country_name="Groland",
                country_iso_code="GRD",
                region="EU",
                on_cloud="N",
                cloud_provider="",
                cloud_region="",
                os="Linux",
                python_version="3.8.0",
                codecarbon_version="2.1.3",
                gpu_count=4,
                gpu_model="NVIDIA",
                cpu_count=12,
                cpu_model="Intel",
                longitude=-7.6174,
                latitude=33.5822,
                ram_total_size=83948.22,
                tracking_mode="Machine",
                cpu_utilization_percent=12.5,
                gpu_utilization_percent=34.5,
                ram_utilization_percent=56.5,
                wue=0.8,
            )
        )

    @contextmanager
    def _local_timezone(self, name):
        if not hasattr(time, "tzset"):
            self.skipTest("time.tzset() is not available on this platform")
        try:
            with patch.dict(os.environ, {"TZ": name}):
                time.tzset()
                yield
        finally:
            time.tzset()

    def _sent_emission_timestamp(self, timestamp):
        with requests_mock.Mocker() as m:
            adapter = m.post("http://test.com/emissions", status_code=201)
            api = ApiClient(
                experiment_id="experiment_id",
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )
            api.run_id = "run-1"
            assert api.add_emission(self._make_emission_payload(timestamp))
            return adapter.last_request.json()["timestamp"]

    def test_add_emission_sends_naive_timestamp_with_local_offset(self):
        with self._local_timezone("Europe/Paris"):
            for naive, expected in (
                ("2024-01-15T10:00:00", "2024-01-15T10:00:00+01:00"),
                ("2024-07-15T10:00:00", "2024-07-15T10:00:00+02:00"),
                # Repeated hour, long past: the second occurrence
                ("2025-10-26T02:30:00", "2025-10-26T02:30:00+01:00"),
            ):
                with self.subTest(naive=naive):
                    assert self._sent_emission_timestamp(naive) == expected

    def test_repeated_hour_is_never_dated_in_the_future(self):
        naive = datetime(2025, 10, 26, 2, 30)
        with self._local_timezone("Europe/Paris"):
            for now_utc, expected in (
                ((0, 31), "2025-10-26T02:30:00+02:00"),
                ((1, 31), "2025-10-26T02:30:00+01:00"),
            ):
                with self.subTest(now_utc=now_utc):
                    now = datetime(2025, 10, 26, *now_utc, tzinfo=timezone.utc)
                    sent = _attach_local_timezone(naive, now=now)
                    assert sent.isoformat() == expected

    def test_add_emission_preserves_timezone_aware_timestamp(self):
        with requests_mock.Mocker() as m:
            adapter = m.post("http://test.com/emissions", status_code=201)
            api = ApiClient(
                experiment_id="experiment_id",
                endpoint_url="http://test.com",
                create_run_automatically=False,
            )
            api.run_id = "run-1"

            assert api.add_emission(
                self._make_emission_payload("2024-01-15T10:00:00+02:00")
            )
            assert adapter.last_request.json()["timestamp"] == (
                "2024-01-15T10:00:00+02:00"
            )

    def test_add_emission_warns_and_uses_now_without_a_valid_timestamp(self):
        now = "2024-01-15T11:00:00+00:00"
        for bad_ts, reason in (
            (None, "missing timestamp"),
            ("", "missing timestamp"),
            ("not-a-timestamp", "invalid timestamp"),
        ):
            with (
                self.subTest(timestamp=bad_ts),
                patch(
                    "codecarbon.core.api_client.get_datetime_with_timezone",
                    return_value=now,
                ),
                patch("codecarbon.core.api_client.logger.warning") as mock_warning,
            ):
                assert self._sent_emission_timestamp(bad_ts) == now
                mock_warning.assert_called_once()
                assert reason in mock_warning.call_args.args[0]

    def test_create_run_is_dated_at_first_attempt_and_keeps_it_on_retry(self):
        # The tracker builds the client in __init__ but only creates the run in
        # start(), which can come much later.
        built_at = "2024-01-15T09:00:00+00:00"
        started_at = "2024-01-15T11:00:00+00:00"
        retried_at = "2024-01-15T11:30:00+00:00"
        with (
            requests_mock.Mocker() as m,
            patch(
                "codecarbon.core.api_client.get_datetime_with_timezone",
                return_value=built_at,
            ) as mock_now,
        ):
            adapter = m.post(
                "http://test.com/runs",
                [
                    {"status_code": 500, "text": "down"},
                    {"status_code": 201, "json": {"id": "run-retry-1"}},
                ],
            )
            api = ApiClient(
                experiment_id="experiment_id",
                endpoint_url="http://test.com",
                conf=conf,
                create_run_automatically=False,
            )

            mock_now.return_value = started_at
            with self.assertRaises(requests.exceptions.HTTPError):
                api._create_run("experiment_id")

            mock_now.return_value = retried_at
            assert api._create_run("experiment_id") == "run-retry-1"

            sent = [r.json()["timestamp"] for r in adapter.request_history]
            assert sent == [started_at, started_at]
