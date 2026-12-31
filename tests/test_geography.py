import unittest
from unittest import mock

import pytest
import responses

from codecarbon.external.geography import CloudMetadata, GeoMetadata
from tests.testdata import (
    CLOUD_METADATA_AWS,
    CLOUD_METADATA_AZURE,
    CLOUD_METADATA_GCP,
    CLOUD_METADATA_GCP_EMPTY,
    GEO_METADATA_CANADA,
    GEO_METADATA_USA,
    GEO_METADATA_USA_BACKUP,
)


@pytest.mark.parametrize(
    "region", ["europe-west12", "europe-west10", "us-central1", "asia-northeast3"]
)
@pytest.mark.parametrize("prefix", ["", "projects/123/zones/"])
def test_cloud_metadata_gcp_region_number(region, prefix):
    metadata = {"provider": "gcp", "metadata": {"zone": f"{prefix}{region}-a"}}
    with mock.patch(
        "codecarbon.external.geography.get_env_cloud_details", return_value=metadata
    ):
        cloud = CloudMetadata.from_utils()
    assert cloud.provider == "gcp"
    assert cloud.region == region


class TestCloudMetadata(unittest.TestCase):
    @mock.patch(
        "codecarbon.external.geography.get_env_cloud_details",
        return_value=CLOUD_METADATA_AWS,
    )
    def test_cloud_metadata_AWS(self, mock_get_env_cloud_details):
        # WHEN
        cloud = CloudMetadata.from_utils()

        # THEN
        # AWS in not considered a cloud provider for CodeCarbon as it does not provide carbon intensity
        # self.assertEqual("aws", cloud.provider)
        # self.assertEqual("us-east-1", cloud.region)
        self.assertEqual(None, cloud.provider)
        self.assertEqual(None, cloud.region)

    @mock.patch(
        "codecarbon.external.geography.get_env_cloud_details",
        return_value=CLOUD_METADATA_AZURE,
    )
    def test_cloud_metadata_AZURE(self, mock_get_env_cloud_details):
        # WHEN
        cloud = CloudMetadata.from_utils()

        # THEN
        # Azure in not considered a cloud provider for CodeCarbon as it does not provide carbon intensity
        # self.assertEqual("azure", cloud.provider)
        # self.assertEqual("eastus", cloud.region)
        self.assertEqual(None, cloud.provider)
        self.assertEqual(None, cloud.region)

    @mock.patch(
        "codecarbon.external.geography.get_env_cloud_details",
        return_value=CLOUD_METADATA_GCP,
    )
    def test_cloud_metadata_GCP(self, mock_get_env_cloud_details):
        # WHEN
        cloud = CloudMetadata.from_utils()

        # THEN
        self.assertEqual("gcp", cloud.provider)
        self.assertEqual("us-central1", cloud.region)

    @mock.patch(
        "codecarbon.external.geography.get_env_cloud_details",
        return_value=CLOUD_METADATA_GCP_EMPTY,
    )
    def test_cloud_metadata_GCP_empty(self, mock_get_env_cloud_details):
        # WHEN
        cloud = CloudMetadata.from_utils()

        # THEN
        self.assertIsNone(cloud.provider)
        self.assertIsNone(cloud.region)

    @mock.patch(
        "codecarbon.external.geography.get_env_cloud_details",
        return_value={"provider": "GCP", "metadata": {"id": "123"}},
    )
    def test_cloud_metadata_GCP_missing_zone(self, mock_get_env_cloud_details):
        cloud = CloudMetadata.from_utils()

        self.assertEqual("gcp", cloud.provider)
        self.assertIsNone(cloud.region)

    @mock.patch(
        "codecarbon.external.geography.get_env_cloud_details",
        return_value={"provider": "GCP", "metadata": {"zone": "invalid-zone"}},
    )
    def test_cloud_metadata_GCP_unparseable_zone(self, mock_get_env_cloud_details):
        cloud = CloudMetadata.from_utils()

        self.assertEqual("gcp", cloud.provider)
        self.assertIsNone(cloud.region)

    @mock.patch(
        "codecarbon.external.geography.get_env_cloud_details",
        return_value={"provider": "Azure", "metadata": {"network": {}}},
    )
    def test_cloud_metadata_Azure_missing_compute(self, mock_get_env_cloud_details):
        cloud = CloudMetadata.from_utils()

        self.assertIsNone(cloud.provider)
        self.assertIsNone(cloud.region)

    @mock.patch(
        "codecarbon.external.geography.get_env_cloud_details",
        return_value={"provider": "unknown", "metadata": {"region": "x"}},
    )
    def test_cloud_metadata_unknown_provider(self, mock_get_env_cloud_details):
        cloud = CloudMetadata.from_utils()

        self.assertEqual("unknown", cloud.provider)
        self.assertIsNone(cloud.region)


class TestGeoMetadata(unittest.TestCase):
    def setUp(self) -> None:
        self.geo_js_url = "https://get.geojs.io/v1/ip/geo.json"

    @responses.activate
    def test_geo_metadata_USA(self):
        responses.add(responses.GET, self.geo_js_url, json=GEO_METADATA_USA, status=200)
        geo = GeoMetadata.from_geo_js(self.geo_js_url)
        self.assertEqual("USA", geo.country_iso_code)
        self.assertEqual("United States", geo.country_name)
        self.assertEqual("illinois", geo.region)

    @responses.activate
    def test_geo_metadata_USA_backup(self):
        responses.add(
            responses.GET, self.geo_js_url, json={"error": "not found"}, status=404
        )
        responses.add(
            responses.GET,
            "https://ipinfo.io/json",
            json=GEO_METADATA_USA_BACKUP,
            status=200,
        )
        geo = GeoMetadata.from_geo_js(self.geo_js_url)
        self.assertEqual("USA", geo.country_iso_code)
        self.assertEqual("United States", geo.country_name)
        self.assertEqual("illinois", geo.region)

    @responses.activate
    def test_geo_metadata_empty_region_fallback(self):
        empty_region_response = GEO_METADATA_USA.copy()
        empty_region_response["region"] = ""

        responses.add(
            responses.GET, self.geo_js_url, json=empty_region_response, status=200
        )
        responses.add(
            responses.GET,
            "https://ipinfo.io/json",
            json=GEO_METADATA_USA_BACKUP,
            status=200,
        )
        geo = GeoMetadata.from_geo_js(self.geo_js_url)
        self.assertEqual("USA", geo.country_iso_code)
        self.assertEqual("United States", geo.country_name)
        self.assertEqual("illinois", geo.region)

    @responses.activate
    def test_geo_metadata_CANADA(self):
        responses.add(
            responses.GET, self.geo_js_url, json=GEO_METADATA_CANADA, status=200
        )
        geo = GeoMetadata.from_geo_js(self.geo_js_url)
        self.assertEqual("CAN", geo.country_iso_code)
        self.assertEqual("Canada", geo.country_name)
        self.assertEqual("ontario", geo.region)
        self.assertFalse(geo.is_default)

    @responses.activate
    def test_geo_metadata_marks_the_fallback_as_default(self):
        responses.add(responses.GET, self.geo_js_url, body=ConnectionError("down"))
        responses.add(
            responses.GET, "https://ipinfo.io/json", body=ConnectionError("down")
        )
        geo = GeoMetadata.from_geo_js(self.geo_js_url)
        self.assertEqual("Canada", geo.country_name)
        self.assertTrue(geo.is_default)
