"""ASC processing and distribution use deterministic fakes, never the network."""

import io
import json
import urllib.error
from pathlib import Path

import pytest
from ios.testflight_api import (
    Client,
    GetOnlyClient,
    InventoryFailure,
    Rejected,
    candidate_build_availability,
    distribute,
    inventory,
    prerelease_access_probe,
    public_version_readback,
    token,
)

INFO = {
    "CFBundleIdentifier": "com.arnab.drover",
    "CFBundleShortVersionString": "0.1.0",
    "CFBundleVersion": "3",
    "ITSAppUsesNonExemptEncryption": False,
}


class Clock:
    value = 0

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class Fake:
    def __init__(self):
        self.calls = []
        self.polls = 0
        self.encryption = None
        self.assigned = False
        self.state = "VALID"
        self.upload_state = "COMPLETE"
        self.group = True
        self.beta_state = "READY_FOR_BETA_TESTING"

    def collection(self, path, *, params=None, deadline):
        self.calls.append(("GET", path, params))
        if path == "/v1/apps":
            assert params == {"filter[bundleId]": INFO["CFBundleIdentifier"]}
            return [{"id": "app"}]
        if path.endswith("buildUploads"):
            assert params == {
                "filter[cfBundleShortVersionString]": "0.1.0",
                "filter[cfBundleVersion]": "3",
                "filter[platform]": "IOS",
            }
            return [{"attributes": {"state": {"state": self.upload_state}}}]
        if path == "/v1/builds":
            assert params["filter[app]"] == "app"
            assert params["filter[version]"] == "3"
            assert params["filter[preReleaseVersion.version]"] == "0.1.0"
            assert params["filter[preReleaseVersion.platform]"] == "IOS"
            self.polls += 1
            if self.polls == 1:
                return []
            return [
                {
                    "id": "build",
                    "attributes": {
                        "processingState": self.state,
                        "usesNonExemptEncryption": self.encryption,
                    },
                }
            ]
        if path == "/v1/betaGroups":
            if "filter[builds]" in params:
                return [{"id": "group"}] if self.assigned else []
            assert params["filter[name]"] == "Drover Internal"
            return (
                [
                    {
                        "id": "group",
                        "attributes": {
                            "name": "Drover Internal",
                            "isInternalGroup": True,
                        },
                    }
                ]
                if self.group
                else []
            )
        raise AssertionError(path)

    def request(self, method, path, *, body=None, deadline):
        self.calls.append((method, path, body))
        if method == "GET":
            assert path == "/v1/builds/build/buildBetaDetail"
            return {"data": {"attributes": {"internalBuildState": self.beta_state}}}
        if method == "PATCH":
            assert body == {
                "data": {
                    "type": "builds",
                    "id": "build",
                    "attributes": {"usesNonExemptEncryption": False},
                }
            }
            self.encryption = False
        elif method == "POST":
            assert path == "/v1/betaGroups/group/relationships/builds"
            assert body == {"data": [{"type": "builds", "id": "build"}]}
            self.assigned = True


def run(fake, info=INFO, **kwargs):
    clock = Clock()
    return distribute(
        fake,
        info,
        "0.1.0",
        "3",
        clock=clock.now,
        sleep=clock.sleep,
        interval=1,
        timeout=10,
        **kwargs,
    )


def test_waits_for_exact_build_sets_compliance_and_confirms_assignment():
    fake = Fake()
    result = run(fake)
    assert result["internal_group_assigned"] is True
    assert fake.polls == 4
    assert [c[0] for c in fake.calls if c[0] != "GET"] == ["PATCH", "POST"]


def test_existing_assignment_is_idempotent():
    fake = Fake()
    fake.encryption, fake.assigned = False, True
    run(fake)
    assert not any(c[0] != "GET" for c in fake.calls)


@pytest.mark.parametrize("state", ["INVALID", "FAILED"])
def test_invalid_build_fails_without_assignment(state):
    fake = Fake()
    fake.state = state
    with pytest.raises(Rejected, match="FAILED/INVALID"):
        run(fake)
    assert not fake.assigned


def test_failed_upload_is_detected_before_build_visible():
    fake = Fake()
    fake.upload_state = "FAILED"
    with pytest.raises(Rejected, match="upload FAILED/INVALID"):
        run(fake)
    assert fake.polls == 0


def test_missing_internal_group_fails_clearly():
    fake = Fake()
    fake.group = False
    with pytest.raises(Rejected, match="internal beta group does not exist"):
        run(fake)


@pytest.mark.parametrize("declaration", [None, True, "NO", 0])
def test_never_guesses_export_compliance(declaration):
    fake = Fake()
    with pytest.raises(Rejected, match="missing export compliance"):
        run(fake, INFO | {"ITSAppUsesNonExemptEncryption": declaration})
    assert not fake.assigned


def test_processing_timeout_does_not_assign():
    fake = Fake()
    fake.state = "PROCESSING"
    with pytest.raises(
        Rejected, match="timed out.*processing pending.*do not re-upload"
    ):
        run(fake)
    assert not fake.assigned


def test_version_mismatch_fails_before_requests():
    fake = Fake()
    with pytest.raises(Rejected, match="does not match"):
        run(fake, INFO | {"CFBundleVersion": "4"})
    assert not fake.calls


@pytest.fixture
def key(tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    private = ec.generate_private_key(ec.SECP256R1())
    path = tmp_path / "key.p8"
    path.write_bytes(
        private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path, private


def test_jwt_es256_signature_and_expiry(key):
    import base64

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

    value = token(key[1], "EXAMPLE123", "issuer", 1000)
    header, claims, signature = value.split(".")
    decode = lambda v: base64.urlsafe_b64decode(v + "=" * (-len(v) % 4))
    assert json.loads(decode(claims)) == {
        "iss": "issuer",
        "iat": 1000,
        "exp": 1600,
        "aud": "appstoreconnect-v1",
    }
    sig = decode(signature)
    key[1].public_key().verify(
        encode_dss_signature(
            int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
        ),
        f"{header}.{claims}".encode(),
        ec.ECDSA(hashes.SHA256()),
    )


def test_client_pagination_and_timeout_with_fake_opener(key):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, limit):
            return json.dumps(pages.pop(0)).encode()

    class Opener:
        def open(self, request, timeout):
            assert request.full_url.startswith(
                "https://api.appstoreconnect.apple.com/v1/"
            )
            assert timeout == 5
            return Response()

    pages = [
        {
            "data": [{"id": "one"}],
            "links": {
                "next": "https://api.appstoreconnect.apple.com/v1/apps?cursor=two"
            },
        },
        {"data": [{"id": "two"}]},
    ]
    client = Client(key[0], "KEY", "issuer", opener=Opener(), clock=lambda: 0)
    assert client.collection("/v1/apps", deadline=5) == [{"id": "one"}, {"id": "two"}]
    with pytest.raises(Rejected, match="unsafe pagination"):
        client.request("GET", "https://evil.example/v1/apps", deadline=5)


def test_client_collection_rejects_a_next_page_beyond_the_bound(key):
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, limit):
            return json.dumps(
                {
                    "data": [{"id": "one"}],
                    "links": {
                        "next": "https://api.appstoreconnect.apple.com/v1/apps?cursor=two"
                    },
                }
            ).encode()

    class Opener:
        def open(self, request, timeout):
            return Response()

    client = Client(key[0], "KEY", "issuer", opener=Opener(), clock=lambda: 0)
    with pytest.raises(Rejected, match="page limit"):
        client.collection("/v1/apps", deadline=5, max_pages=1)


class InventoryClient:
    def __init__(self):
        self.calls = []

    def collection(self, path, *, params=None, deadline, max_pages=None):
        self.calls.append((path, params, deadline, max_pages))
        if path == "/v1/apps":
            return [{"id": "private-app-id"}]
        if path == "/v1/preReleaseVersions":
            return [
                {"id": "version-2", "attributes": {"version": "2.0"}},
                {"id": "version-1", "attributes": {"version": "1.9"}},
            ]
        if path == "/v1/preReleaseVersions/version-2/builds":
            return [
                {
                    "id": "private-build-id",
                    "attributes": {"version": "42", "processingState": "VALID"},
                }
            ]
        if path == "/v1/preReleaseVersions/version-1/builds":
            return [
                {
                    "id": "another-private-build-id",
                    "attributes": {"version": "41", "processingState": "PROCESSING"},
                }
            ]
        if path == "/v1/betaGroups":
            return [
                {
                    "id": "private-group-id",
                    "attributes": {"name": "Drover Internal", "isInternalGroup": True},
                }
            ]
        if path == "/v1/apps/private-app-id/buildUploads":
            return []
        raise AssertionError(path)


def test_inventory_is_get_only_paginated_bounded_and_allowlisted():
    client = InventoryClient()

    result = inventory(
        client,
        "com.arnab.drover",
        timeout=60,
        max_pages=2,
        max_versions=2,
        max_builds_per_version=2,
        clock=lambda: 0,
    )

    assert result == {
        "versions": [{"version": "1.9"}, {"version": "2.0"}],
        "builds": [
            {"version": "1.9", "build": "41", "processing_state": "PROCESSING"},
            {"version": "2.0", "build": "42", "processing_state": "VALID"},
        ],
        "build_uploads": [],
        "internal_groups": [{"name": "Drover Internal"}],
    }
    assert all(call[3] == 2 for call in client.calls)
    assert client.calls[0][1] == {"filter[bundleId]": "com.arnab.drover", "limit": 2}
    assert "private-" not in json.dumps(result)
    assert {call[0] for call in client.calls} == {
        "/v1/apps",
        "/v1/preReleaseVersions",
        "/v1/preReleaseVersions/version-2/builds",
        "/v1/preReleaseVersions/version-1/builds",
        "/v1/apps/private-app-id/buildUploads",
        "/v1/betaGroups",
    }


class PublicReadbackTransport:
    def __init__(self, *, versions=True, screenshot_status=None):
        self.calls, self.versions, self.screenshot_status = (
            [],
            versions,
            screenshot_status,
        )

    def collection(self, path, *, params=None, deadline, max_pages=None):
        self.calls.append(("collection", path, params, max_pages))
        responses = {
            "/v1/apps": [{"id": "private-app-id"}],
            "/v1/apps/private-app-id/appStoreVersions": (
                [
                    {
                        "id": "private-version-id",
                        "attributes": {
                            "versionString": "1.2.3",
                            "appStoreState": "READY_FOR_SALE",
                            "releaseType": "MANUAL",
                        },
                    }
                ]
                if self.versions
                else []
            ),
            "/v1/appStoreVersions/private-version-id/appStoreVersionLocalizations": [
                {
                    "id": "private-localization-id",
                    "attributes": {
                        "locale": "en-US",
                        "description": "Public description\nwith a second line",
                        "keywords": "public,keywords",
                        "marketingUrl": "https://example.com/marketing",
                        "supportUrl": "https://example.com/support",
                        "whatsNew": "Public what's new\nwith details",
                    },
                }
            ],
            "/v1/appScreenshotSets/private-set-id/appScreenshots": [
                {
                    "id": "private-shot-id",
                    "attributes": {
                        "fileName": "private/screenshot.png",
                        "imageAsset": {
                            "width": 1290,
                            "height": 2796,
                            "templateUrl": "https://private.example/signed",
                        },
                        "assetDeliveryState": {"state": "COMPLETE"},
                        "assetToken": "PRIVATE_KEY_TOKEN",
                    },
                }
            ],
            "/v1/apps/private-app-id/appInfos": [
                {
                    "id": "private-info-id",
                    "attributes": {
                        "appStoreState": "READY_FOR_SALE",
                        "state": "PUBLISHED",
                    },
                }
            ],
            "/v1/appInfos/private-info-id/appInfoLocalizations": [
                {
                    "attributes": {
                        "locale": "en-US",
                        "name": "Drover",
                        "subtitle": "Public app subtitle",
                        "privacyPolicyUrl": "https://example.com/privacy",
                    }
                }
            ],
        }
        if (
            path
            == "/v1/appStoreVersionLocalizations/private-localization-id/appScreenshotSets"
        ):
            if self.screenshot_status:
                raise Rejected(
                    "private screenshot response",
                    diagnostic_category="http",
                    http_status=self.screenshot_status,
                )
            return [
                {
                    "id": "private-set-id",
                    "attributes": {"screenshotDisplayType": "APP_IPHONE_67"},
                }
            ]
        return responses[path]

    def request(self, method, path, *, deadline):
        self.calls.append((method, path, None, None))
        responses = {
            "/v1/appStoreVersions/private-version-id/build": {
                "data": {"attributes": {"version": "42"}}
            },
            "/v1/appStoreVersions/private-version-id/appStoreReviewDetail": {
                "data": {
                    "attributes": {
                        "notes": "PRIVATE_REVIEW_TOKEN https://private.example/login password=PRIVATE_NOTE_PASSWORD",
                        "contactEmail": "PRIVATE_CONTACT",
                        "demoAccountPassword": "PRIVATE_PASSWORD",
                        "demoAccountRequired": True,
                        "attachmentFile": "https://private.example/attachment",
                    }
                }
            },
            "/v1/appInfos/private-info-id/ageRatingDeclaration": {
                "data": {"attributes": {"private": "not exported"}}
            },
        }
        return responses[path]


def test_public_readback_is_get_only_bounded_and_redacts_private_fields(tmp_path):
    transport = PublicReadbackTransport()
    result = public_version_readback(
        GetOnlyClient(transport), "com.arnab.drover", clock=lambda: 0
    )

    assert result["versions"][0]["build"] == {"status": "available", "version": "42"}
    assert result["versions"][0]["review"] == {
        "status": "available",
        "notes_present": True,
        "notes_length": 81,
        "notes_sha256": "81f446fb9d03a5294173a63ede65f7507a01e0b5cefc70097c7e83f38ac3ffaa",
        "contact_first_name_present": False,
        "contact_last_name_present": False,
        "contact_phone_present": False,
        "contact_email_present": True,
        "contact_details_complete": False,
        "demo_account_required": True,
        "demo_credentials_complete": False,
    }
    image = result["versions"][0]["localizations"][0]["screenshots"]["sets"][0][
        "images"
    ][0]
    assert image == {
        "filename_present": True,
        "width": 1290,
        "height": 2796,
        "upload_state": "COMPLETE",
    }
    assert (
        result["versions"][0]["localizations"][0]["description"]
        == "Public description\nwith a second line"
    )
    assert result["app_info"]["records"][0]["localizations"][0]["name"] == "Drover"
    assert result["app_info"]["records"][0]["age_rating"] == {
        "status": "available",
        "present": True,
        "selections_inventoried": False,
    }
    assert all(call[0] in {"GET", "collection"} for call in transport.calls)
    assert all(call[3] in {None, 1, 2} for call in transport.calls)
    rendered = json.dumps(result)
    for secret in (
        "PRIVATE_CONTACT",
        "PRIVATE_PASSWORD",
        "private.example",
        "PRIVATE_KEY_TOKEN",
        "private-app-id",
        "PRIVATE_REVIEW_TOKEN",
        "PRIVATE_NOTE_PASSWORD",
    ):
        assert secret not in rendered
    from ios import testflight_inventory as command

    artifact = tmp_path / "public-readback.json"
    command.write_public_readback(artifact, result)
    assert json.loads(artifact.read_text()) == result
    assert "PRIVATE_REVIEW_TOKEN" not in artifact.read_text()
    assert "PRIVATE_NOTE_PASSWORD" not in artifact.read_text()
    with pytest.raises(command.Rejected):
        command.allowlisted_public_readback(result | {"private_key": "PRIVATE_KEY"})


def test_public_readback_handles_empty_versions_optional_denial_and_exact_app():
    empty = PublicReadbackTransport(versions=False)
    assert (
        public_version_readback(
            GetOnlyClient(empty), "com.arnab.drover", clock=lambda: 0
        )["versions"]
        == []
    )
    denied = PublicReadbackTransport(screenshot_status=403)
    result = public_version_readback(
        GetOnlyClient(denied), "com.arnab.drover", clock=lambda: 0
    )
    assert result["versions"][0]["localizations"][0]["screenshots"] == {
        "status": "denied",
        "sets": [],
    }

    class Ambiguous(PublicReadbackTransport):
        def collection(self, path, **kwargs):
            if path == "/v1/apps":
                return [{"id": "one"}, {"id": "two"}]
            return super().collection(path, **kwargs)

    with pytest.raises(Rejected, match="public app record"):
        public_version_readback(
            GetOnlyClient(Ambiguous()), "com.arnab.drover", clock=lambda: 0
        )


def test_public_readback_preserves_optional_denial_and_multiple_app_infos():
    class OptionalAndMultiple(PublicReadbackTransport):
        def request(self, method, path, *, deadline):
            if path.endswith("/build"):
                raise Rejected(
                    "private response", diagnostic_category="http", http_status=403
                )
            if path.endswith("/appStoreReviewDetail"):
                raise Rejected(
                    "private response", diagnostic_category="http", http_status=404
                )
            if path.endswith("/ageRatingDeclaration"):
                return {"data": None}
            return super().request(method, path, deadline=deadline)

        def collection(self, path, **kwargs):
            if path == "/v1/apps/private-app-id/appInfos":
                return [
                    {"id": "one", "attributes": {"state": "PUBLISHED"}},
                    {"id": "two", "attributes": {"state": "PREPARE_FOR_SUBMISSION"}},
                ]
            if path in {
                "/v1/appInfos/one/appInfoLocalizations",
                "/v1/appInfos/two/appInfoLocalizations",
            }:
                return []
            return super().collection(path, **kwargs)

    result = public_version_readback(
        GetOnlyClient(OptionalAndMultiple()), "com.arnab.drover", clock=lambda: 0
    )
    assert result["versions"][0]["build"] == {"status": "denied"}
    assert result["versions"][0]["review"] == {"status": "not-exposed"}
    assert [row["state"] for row in result["app_info"]["records"]] == [
        "PUBLISHED",
        "PREPARE_FOR_SUBMISSION",
    ]


def test_public_readback_rejects_malformed_optional_data_and_boolean_dimensions():
    class MalformedBuild(PublicReadbackTransport):
        def request(self, method, path, *, deadline):
            if path.endswith("/build"):
                return {"private": "unexpected wrapper"}
            return super().request(method, path, deadline=deadline)

    with pytest.raises(Rejected, match="build response is malformed"):
        public_version_readback(
            GetOnlyClient(MalformedBuild()), "com.arnab.drover", clock=lambda: 0
        )

    class BooleanDimension(PublicReadbackTransport):
        def collection(self, path, **kwargs):
            result = super().collection(path, **kwargs)
            if path.endswith("/appScreenshots"):
                result[0]["attributes"]["imageAsset"]["width"] = True
            return result

    with pytest.raises(Rejected, match="screenshot dimensions"):
        public_version_readback(
            GetOnlyClient(BooleanDimension()), "com.arnab.drover", clock=lambda: 0
        )


def test_public_readback_requires_data_wrappers_and_accepts_explicit_null():
    class Wrapper(PublicReadbackTransport):
        def __init__(self, wrapper):
            super().__init__()
            self.wrapper = wrapper

        def request(self, method, path, *, deadline):
            if path.endswith("/build") or path.endswith("/appStoreReviewDetail"):
                return self.wrapper
            return super().request(method, path, deadline=deadline)

    for wrapper in ({}, {"links": {}}):
        with pytest.raises(Rejected, match="response is malformed"):
            public_version_readback(
                GetOnlyClient(Wrapper(wrapper)), "com.arnab.drover", clock=lambda: 0
            )

    result = public_version_readback(
        GetOnlyClient(Wrapper({"data": None})),
        "com.arnab.drover",
        clock=lambda: 0,
    )
    assert result["versions"][0]["build"] == {"status": "missing"}
    assert result["versions"][0]["review"] == {"status": "missing"}

    class BadAge(Wrapper):
        def request(self, method, path, *, deadline):
            if path.endswith("/ageRatingDeclaration"):
                return {}
            return super().request(method, path, deadline=deadline)

    with pytest.raises(Rejected, match="age rating response is malformed"):
        public_version_readback(
            GetOnlyClient(BadAge({"data": None})),
            "com.arnab.drover",
            clock=lambda: 0,
        )


@pytest.mark.parametrize(
    "response",
    [[], [{"id": "app"}, {"id": "other"}], [{"attributes": {}}]],
)
def test_inventory_rejects_missing_or_ambiguous_app_metadata(response):
    class BadClient(InventoryClient):
        def collection(self, path, **kwargs):
            if path == "/v1/apps":
                return response
            return super().collection(path, **kwargs)

    with pytest.raises(Rejected, match="app record"):
        inventory(BadClient(), "com.arnab.drover", clock=lambda: 0)


def test_inventory_fails_closed_on_collection_failure_without_exposing_error():
    from ios.testflight_api import Retryable

    class FailingClient(InventoryClient):
        def collection(self, path, **kwargs):
            raise Retryable("private API body")

    with pytest.raises(Rejected, match="temporarily unavailable") as error:
        inventory(FailingClient(), "com.arnab.drover", clock=lambda: 0)
    assert "private API body" not in str(error.value)


def test_inventory_preserves_only_safe_stage_category_and_http_status():
    class FailingClient(InventoryClient):
        def collection(self, path, **kwargs):
            assert path == "/v1/apps"
            raise Rejected(
                "private bearer token https://private.example/response",
                diagnostic_category="http",
                http_status=403,
            )

    with pytest.raises(InventoryFailure) as error:
        inventory(FailingClient(), "com.arnab.drover", clock=lambda: 0)

    failure = error.value
    assert failure.inventory_stage == "apps"
    assert failure.diagnostic_category == "http"
    assert failure.http_status == 403
    assert "private" not in str(failure)


class UploadInventoryClient(InventoryClient):
    def __init__(self, uploads):
        super().__init__()
        self.uploads = uploads

    def collection(self, path, **kwargs):
        if path == "/v1/apps/private-app-id/buildUploads":
            self.calls.append(
                (
                    path,
                    kwargs.get("params"),
                    kwargs.get("deadline"),
                    kwargs.get("max_pages"),
                )
            )
            return self.uploads
        return super().collection(path, **kwargs)


def test_inventory_collects_all_upload_states_without_a_state_filter():
    client = UploadInventoryClient(
        [
            {
                "id": "private-upload-awaiting",
                "attributes": {
                    "cfBundleShortVersionString": "2.0",
                    "cfBundleVersion": "30",
                    "platform": "IOS",
                    "state": {
                        "state": "AWAITING_UPLOAD",
                        "infos": ["private upload diagnostic"],
                    },
                },
            },
            {
                "id": "private-upload-processing",
                "attributes": {
                    "cfBundleShortVersionString": "2.0",
                    "cfBundleVersion": "31",
                    "platform": "IOS",
                    "state": {"state": "PROCESSING", "errors": ["private"]},
                },
            },
            {
                "id": "private-upload-failed",
                "attributes": {
                    "cfBundleShortVersionString": "2.0",
                    "cfBundleVersion": "32",
                    "platform": "IOS",
                    "state": {"state": "FAILED", "warnings": ["private"]},
                },
            },
            {
                "id": "private-upload-complete",
                "attributes": {
                    "cfBundleShortVersionString": "2.0",
                    "cfBundleVersion": "34",
                    "platform": "IOS",
                    "state": {"state": "COMPLETE"},
                },
            },
        ]
    )

    result = inventory(client, "com.arnab.drover", clock=lambda: 0)

    assert result["build_uploads"] == [
        {
            "version": "2.0",
            "build": "30",
            "platform": "IOS",
            "state": "AWAITING_UPLOAD",
        },
        {"version": "2.0", "build": "31", "platform": "IOS", "state": "PROCESSING"},
        {"version": "2.0", "build": "32", "platform": "IOS", "state": "FAILED"},
        {"version": "2.0", "build": "34", "platform": "IOS", "state": "COMPLETE"},
    ]
    assert not any(row["build"] == "33" for row in result["build_uploads"])
    upload_call = next(
        call
        for call in client.calls
        if call[0] == "/v1/apps/private-app-id/buildUploads"
    )
    assert upload_call[1] == {
        "fields[buildUploads]": "cfBundleShortVersionString,cfBundleVersion,platform,state"
    }
    assert all(call[3] == 2 for call in client.calls)
    assert "private-" not in json.dumps(result)
    assert "private upload diagnostic" not in json.dumps(result)


@pytest.mark.parametrize(
    "state",
    [None, {}, {"state": "INVALID"}, {"state": "private"}],
)
def test_inventory_rejects_missing_or_unknown_build_upload_state(state):
    client = UploadInventoryClient(
        [
            {
                "attributes": {
                    "cfBundleShortVersionString": "2.0",
                    "cfBundleVersion": "33",
                    "platform": "IOS",
                    "state": state,
                }
            }
        ]
    )

    with pytest.raises(Rejected, match="build upload state"):
        inventory(client, "com.arnab.drover", clock=lambda: 0)


@pytest.mark.parametrize(
    "attributes",
    [
        {
            "cfBundleVersion": "33",
            "platform": "IOS",
            "state": {"state": "COMPLETE"},
        },
        {
            "cfBundleShortVersionString": "2.0",
            "platform": "IOS",
            "state": {"state": "COMPLETE"},
        },
        {
            "cfBundleShortVersionString": "2.0",
            "cfBundleVersion": "33",
            "state": {"state": "COMPLETE"},
        },
    ],
)
def test_inventory_rejects_incomplete_build_upload_metadata(attributes):
    with pytest.raises(Rejected, match="build upload"):
        inventory(
            UploadInventoryClient([{"attributes": attributes}]),
            "com.arnab.drover",
            clock=lambda: 0,
        )


def test_inventory_fails_closed_when_build_upload_collection_is_incomplete():
    class IncompleteUploadClient(UploadInventoryClient):
        def collection(self, path, **kwargs):
            if path == "/v1/apps/private-app-id/buildUploads":
                assert kwargs["max_pages"] == 2
                raise Rejected("ASC collection exceeded page limit")
            return super().collection(path, **kwargs)

    with pytest.raises(InventoryFailure, match="ASC inventory request failed") as error:
        inventory(IncompleteUploadClient([]), "com.arnab.drover", clock=lambda: 0)

    assert error.value.inventory_stage == "build-uploads"
    assert "page limit" not in str(error.value)


def test_inventory_fails_closed_when_build_uploads_exceed_record_limit():
    uploads = [
        {
            "attributes": {
                "cfBundleShortVersionString": "2.0",
                "cfBundleVersion": str(number),
                "platform": "IOS",
                "state": {"state": "COMPLETE"},
            }
        }
        for number in range(51)
    ]

    with pytest.raises(Rejected, match="build upload limit"):
        inventory(UploadInventoryClient(uploads), "com.arnab.drover", clock=lambda: 0)


class AvailabilityClient:
    def __init__(
        self,
        *,
        processing_state="VALID",
        expired=False,
        internal_state="IN_BETA_TESTING",
        assigned=True,
        testers=2,
        candidate=True,
    ):
        self.calls = []
        self.processing_state = processing_state
        self.expired = expired
        self.internal_state = internal_state
        self.assigned = assigned
        self.testers = testers
        self.candidate = candidate

    def collection(self, path, *, params=None, deadline, max_pages=None):
        self.calls.append(("GET", path, params, max_pages))
        if path == "/v1/apps":
            return [{"id": "private-app"}]
        if path == "/v1/builds":
            return (
                [
                    {
                        "id": "private-build",
                        "attributes": {
                            "processingState": self.processing_state,
                            "expired": self.expired,
                        },
                    }
                ]
                if self.candidate
                else []
            )
        if path == "/v1/betaGroups":
            if "filter[builds]" in params:
                return [{"id": "private-group"}] if self.assigned else []
            return [
                {
                    "id": "private-group",
                    "attributes": {
                        "name": "Drover Internal",
                        "isInternalGroup": True,
                    },
                }
            ]
        if path == "/v1/betaGroups/private-group/relationships/betaTesters":
            return [
                {"id": f"private-tester-{index}", "type": "betaTesters"}
                for index in range(self.testers)
            ]
        raise AssertionError(path)

    def request(self, method, path, *, deadline, **kwargs):
        self.calls.append((method, path, kwargs, None))
        assert method == "GET"
        assert path == "/v1/builds/private-build/buildBetaDetail"
        return {"data": {"attributes": {"internalBuildState": self.internal_state}}}


def test_candidate_build_availability_reports_only_readiness_status_and_count():
    client = AvailabilityClient()

    result = candidate_build_availability(
        client,
        "com.arnab.drover",
        "0.2.0",
        "26",
        "Drover Internal",
        clock=lambda: 0,
    )

    assert result == {
        "build": "26",
        "expired": False,
        "group_assignment": "assigned",
        "internal_build_state": "IN_BETA_TESTING",
        "processing_state": "VALID",
        "ready_for_internal_testing": True,
        "tester_count": 2,
        "version": "0.2.0",
    }
    assert all(call[0] == "GET" for call in client.calls)
    assert "private-" not in json.dumps(result)
    assert next(call for call in client.calls if call[1] == "/v1/builds")[2] == {
        "filter[app]": "private-app",
        "filter[version]": "26",
        "filter[preReleaseVersion.version]": "0.2.0",
        "filter[preReleaseVersion.platform]": "IOS",
        "limit": 2,
    }


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({"internal_state": "READY_FOR_BETA_TESTING"}, False),
        ({"assigned": False}, False),
        ({"testers": 0}, False),
        ({"expired": True}, False),
    ],
)
def test_candidate_build_availability_distinguishes_ready_assignment_and_testers(
    kwargs, expected
):
    result = candidate_build_availability(
        AvailabilityClient(**kwargs),
        "com.arnab.drover",
        "0.2.0",
        "26",
        "Drover Internal",
        clock=lambda: 0,
    )

    assert result["ready_for_internal_testing"] is expected


def test_candidate_build_availability_rejects_missing_or_ambiguous_candidate():
    with pytest.raises(Rejected, match="candidate build"):
        candidate_build_availability(
            AvailabilityClient(candidate=False),
            "com.arnab.drover",
            "0.2.0",
            "26",
            "Drover Internal",
            clock=lambda: 0,
        )


def test_candidate_build_availability_rejects_an_unbounded_tester_relationship():
    with pytest.raises(Rejected, match="tester relationship"):
        candidate_build_availability(
            AvailabilityClient(testers=201),
            "com.arnab.drover",
            "0.2.0",
            "26",
            "Drover Internal",
            clock=lambda: 0,
        )


def test_candidate_availability_output_and_errors_are_strictly_allowlisted():
    from ios import testflight_inventory as command

    record = {
        "version": "0.2.0",
        "build": "26",
        "processing_state": "VALID",
        "expired": False,
        "internal_build_state": "IN_BETA_TESTING",
        "group_assignment": "assigned",
        "tester_count": 2,
        "ready_for_internal_testing": True,
    }
    assert command.allowlisted_candidate_availability(record) == record
    with pytest.raises(command.Rejected):
        command.allowlisted_candidate_availability(record | {"private": "secret"})
    assert command.safe_diagnostic(
        InventoryFailure(
            "candidate-build",
            Rejected("private body", diagnostic_category="http", http_status=403),
        ),
        "inventory",
    ) == {"stage": "candidate-build", "error_category": "http", "http_status": 403}


def test_prerelease_probe_compares_only_the_two_same_app_contracts():
    class ProbeClient:
        def __init__(self):
            self.calls = []

        def request(self, method, path, *, params=None, deadline, **kwargs):
            self.calls.append((method, path, params, deadline, kwargs))
            if path == "/v1/apps":
                return {"data": [{"id": "private-app-id"}]}
            if path == "/v1/preReleaseVersions":
                raise Rejected(
                    "private response body",
                    diagnostic_category="http",
                    http_status=403,
                    apple_error_category="forbidden",
                )
            if path == "/v1/apps/private-app-id/preReleaseVersions":
                return {"data": []}
            raise AssertionError(path)

    client = ProbeClient()
    result = prerelease_access_probe(
        client,
        "com.arnab.drover",
        configured_key_id="CONFIGURED123",
        expected_key_id="CONFIGURED123",
        clock=lambda: 0,
    )

    assert result == {
        "configured_key_identity": "matches",
        "probe": "pre-release-access",
        "contracts": [
            {
                "contract": "global-filtered",
                "error_category": "http",
                "http_status": 403,
                "apple_error_category": "forbidden",
                "result": "rejected",
            },
            {"contract": "app-scoped", "result": "ok"},
        ],
    }
    assert {call[1] for call in client.calls} == {
        "/v1/apps",
        "/v1/preReleaseVersions",
        "/v1/apps/private-app-id/preReleaseVersions",
    }
    assert all(call[0] == "GET" for call in client.calls)
    assert all(call[2].get("limit") == 1 for call in client.calls)
    assert client.calls[-1][2] == {"limit": 1}
    assert "private" not in json.dumps(result)


def test_prerelease_probe_classifies_an_allowlisted_apple_error_without_body(key):
    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                request.full_url,
                403,
                "PRIVATE REASON",
                {},
                io.BytesIO(
                    b'{"errors":[{"code":"FORBIDDEN.REQUIRED_AGREEMENTS",'
                    b'"detail":"private bearer token"}]}'
                ),
            )

    client = Client(key[0], "KEY", "issuer", opener=Opener(), clock=lambda: 0)
    with pytest.raises(Rejected) as error:
        client.request(
            "GET", "/v1/preReleaseVersions", deadline=5, diagnostic_error=True
        )

    assert error.value.diagnostic_category == "http"
    assert error.value.http_status == 403
    assert error.value.apple_error_category == "forbidden"
    assert error.value.apple_error_reason == "agreement-required"
    assert "PRIVATE" not in str(error.value)
    assert "token" not in str(error.value)


def test_prerelease_probe_uses_three_bounded_gets_and_ignores_next_page(key):
    class ProbeClock:
        value = 0

        def now(self):
            return self.value

    class Response:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self, limit):
            assert limit == 64 * 1024 + 1
            return json.dumps(self.payload).encode()

    class Opener:
        def __init__(self, clock):
            self.clock = clock
            self.urls = []
            self.timeouts = []
            self.responses = iter(
                [
                    {"data": [{"id": "private-app-id"}]},
                    {
                        "data": [{"id": "private-version-id"}],
                        "links": {
                            "next": "https://api.appstoreconnect.apple.com/v1/preReleaseVersions?cursor=private"
                        },
                    },
                    {"data": []},
                ]
            )

        def open(self, request, timeout):
            self.urls.append(request.full_url)
            self.timeouts.append(timeout)
            self.clock.value = 44
            return Response(next(self.responses))

    clock = ProbeClock()
    opener = Opener(clock)
    client = Client(key[0], "KEY", "issuer", opener=opener, clock=clock.now)

    result = prerelease_access_probe(
        client,
        "com.arnab.drover",
        configured_key_id="CONFIGURED123",
        clock=clock.now,
    )

    assert result["contracts"] == [
        {"contract": "global-filtered", "result": "ok"},
        {"contract": "app-scoped", "result": "ok"},
    ]
    assert len(opener.urls) == 3
    assert opener.timeouts == [30, 1, 1]
    assert all("cursor=private" not in url for url in opener.urls)
    assert "filter%5Bplatform%5D=IOS" in opener.urls[1]
    assert "filter%5Bplatform%5D" not in opener.urls[2]


def test_apple_error_reason_requires_an_exact_allowlisted_code(key):
    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                request.full_url,
                403,
                "PRIVATE REASON",
                {},
                io.BytesIO(
                    b'{"errors":[{"code":"FORBIDDEN.REQUIRED_AGREEMENTS.EVIL",'
                    b'"detail":"private bearer token"}]}'
                ),
            )

    client = Client(key[0], "KEY", "issuer", opener=Opener(), clock=lambda: 0)
    with pytest.raises(Rejected) as error:
        client.request(
            "GET", "/v1/preReleaseVersions", deadline=5, diagnostic_error=True
        )

    assert error.value.apple_error_category == "forbidden"
    assert error.value.apple_error_reason == "unknown"
    assert "EVIL" not in str(error.value)


def test_inventory_command_writes_only_allowlisted_record(tmp_path, monkeypatch):
    from ios import testflight_inventory as command

    key = tmp_path / "AuthKey_EXAMPLE123.p8"
    key.write_text("synthetic private key")
    key.chmod(0o600)
    output = tmp_path / "inventory.json"
    monkeypatch.setattr(command, "Client", lambda *args: object())
    monkeypatch.setattr(
        command,
        "inventory",
        lambda *args, **kwargs: {
            "versions": [{"version": "2.0"}],
            "builds": [{"version": "2.0", "build": "42", "processing_state": "VALID"}],
            "build_uploads": [
                {
                    "version": "2.0",
                    "build": "42",
                    "platform": "IOS",
                    "state": "COMPLETE",
                }
            ],
            "internal_groups": [{"name": "Drover Internal"}],
        },
    )

    command.main(
        [
            "--bundle-id",
            "com.arnab.drover",
            "--api-key-id",
            "EXAMPLE123",
            "--api-issuer",
            "11111111-2222-3333-4444-555555555555",
            "--private-key",
            str(key),
            "--output",
            str(output),
        ]
    )

    assert json.loads(output.read_text()) == {
        "versions": [{"version": "2.0"}],
        "builds": [{"version": "2.0", "build": "42", "processing_state": "VALID"}],
        "build_uploads": [
            {
                "version": "2.0",
                "build": "42",
                "platform": "IOS",
                "state": "COMPLETE",
            }
        ],
        "internal_groups": [{"name": "Drover Internal"}],
    }


def test_inventory_command_rejects_an_unallowlisted_artifact_field(
    tmp_path, monkeypatch
):
    from ios import testflight_inventory as command

    key = tmp_path / "AuthKey_EXAMPLE123.p8"
    key.write_text("synthetic private key")
    key.chmod(0o600)
    output = tmp_path / "inventory.json"
    monkeypatch.setattr(command, "Client", lambda *args: object())
    monkeypatch.setattr(
        command,
        "inventory",
        lambda *args, **kwargs: {
            "versions": [],
            "builds": [],
            "build_uploads": [],
            "internal_groups": [],
            "private_api_detail": "must not be written",
        },
    )

    with pytest.raises(SystemExit, match="private diagnostics discarded"):
        command.main(
            [
                "--bundle-id",
                "com.arnab.drover",
                "--api-key-id",
                "EXAMPLE123",
                "--api-issuer",
                "11111111-2222-3333-4444-555555555555",
                "--private-key",
                str(key),
                "--output",
                str(output),
            ]
        )
    assert not output.exists()


def test_inventory_command_writes_only_allowlisted_failure_diagnostic(
    tmp_path, monkeypatch
):
    from ios import testflight_inventory as command

    key = tmp_path / "AuthKey_EXAMPLE123.p8"
    key.write_text("synthetic private key")
    key.chmod(0o600)
    output = tmp_path / "inventory.json"
    diagnostic = tmp_path / "inventory-diagnostic.json"
    monkeypatch.setattr(command, "Client", lambda *args: object())
    monkeypatch.setattr(
        command,
        "inventory",
        lambda *args: (_ for _ in ()).throw(
            InventoryFailure(
                "apps",
                Rejected(
                    "private bearer token https://private.example/response",
                    diagnostic_category="http",
                    http_status=403,
                ),
            )
        ),
    )

    with pytest.raises(
        SystemExit, match=r"stage=apps error_category=http http_status=403"
    ) as error:
        command.main(
            [
                "--bundle-id",
                "com.arnab.drover",
                "--api-key-id",
                "EXAMPLE123",
                "--api-issuer",
                "11111111-2222-3333-4444-555555555555",
                "--private-key",
                str(key),
                "--output",
                str(output),
                "--diagnostic-output",
                str(diagnostic),
            ]
        )

    assert "private.example" not in str(error.value)
    assert "token=secret" not in str(error.value)
    assert not output.exists()
    assert json.loads(diagnostic.read_text()) == {
        "error_category": "http",
        "http_status": 403,
        "stage": "apps",
    }


def test_inventory_command_rejects_adversarial_diagnostic_attributes(
    tmp_path, monkeypatch
):
    from ios import testflight_inventory as command

    class AdversarialError(Exception):
        inventory_stage = "https://private.example/?token=secret"
        diagnostic_category = "Bearer secret"
        http_status = 999

        def __str__(self):
            return "private response body with token=secret"

    key = tmp_path / "AuthKey_EXAMPLE123.p8"
    key.write_text("synthetic private key")
    key.chmod(0o600)
    diagnostic = tmp_path / "inventory-diagnostic.json"
    monkeypatch.setattr(command, "Client", lambda *args: object())
    monkeypatch.setattr(
        command,
        "inventory",
        lambda *args: (_ for _ in ()).throw(AdversarialError()),
    )

    with pytest.raises(
        SystemExit, match=r"stage=inventory error_category=unknown"
    ) as error:
        command.main(
            [
                "--bundle-id",
                "com.arnab.drover",
                "--api-key-id",
                "EXAMPLE123",
                "--api-issuer",
                "11111111-2222-3333-4444-555555555555",
                "--private-key",
                str(key),
                "--output",
                str(tmp_path / "inventory.json"),
                "--diagnostic-output",
                str(diagnostic),
            ]
        )

    assert "private.example" not in str(error.value)
    assert "secret" not in str(error.value)
    assert json.loads(diagnostic.read_text()) == {
        "error_category": "unknown",
        "stage": "inventory",
    }


def test_inventory_command_writes_fixed_prerelease_probe_without_inventory(
    tmp_path, monkeypatch
):
    from ios import testflight_inventory as command

    key = tmp_path / "AuthKey_EXAMPLE123.p8"
    key.write_text("synthetic private key")
    key.chmod(0o600)
    output = tmp_path / "inventory.json"
    diagnostic = tmp_path / "inventory-diagnostic.json"
    monkeypatch.setattr(command, "Client", lambda *args: object())
    monkeypatch.setattr(
        command,
        "inventory",
        lambda *args: pytest.fail("normal inventory must not run in probe mode"),
    )
    received = {}

    def probe(*args, **kwargs):
        received.update(kwargs)
        return {
            "probe": "pre-release-access",
            "configured_key_identity": "matches",
            "contracts": [
                {
                    "contract": "global-filtered",
                    "result": "rejected",
                    "error_category": "http",
                    "http_status": 403,
                    "apple_error_category": "forbidden",
                },
                {"contract": "app-scoped", "result": "ok"},
            ],
        }

    monkeypatch.setattr(command, "prerelease_access_probe", probe)
    monkeypatch.setenv("EXPECTED_KEY_ID", "EXAMPLE123")

    command.main(
        [
            "--bundle-id",
            "com.arnab.drover",
            "--api-key-id",
            "EXAMPLE123",
            "--api-issuer",
            "11111111-2222-3333-4444-555555555555",
            "--private-key",
            str(key),
            "--output",
            str(output),
            "--diagnostic-output",
            str(diagnostic),
            "--prerelease-access-probe",
            "--expected-key-id-env",
        ]
    )

    assert not output.exists()
    assert received["expected_key_id"] == "EXAMPLE123"
    assert json.loads(diagnostic.read_text()) == {
        "contracts": [
            {
                "apple_error_category": "forbidden",
                "contract": "global-filtered",
                "error_category": "http",
                "http_status": 403,
                "result": "rejected",
            },
            {"contract": "app-scoped", "result": "ok"},
        ],
        "configured_key_identity": "matches",
        "probe": "pre-release-access",
    }


def test_http_errors_never_expose_key_or_body(key):
    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(
                request.full_url, 403, "PRIVATE KEY MATERIAL", {}, None
            )

    client = Client(key[0], "KEY", "issuer", opener=Opener(), clock=lambda: 0)
    with pytest.raises(Rejected, match="HTTP 403") as error:
        client.request("GET", "/v1/apps", deadline=5)
    assert "PRIVATE" not in str(error.value)
    assert error.value.diagnostic_category == "http"
    assert error.value.http_status == 403


def test_transient_errors_are_bounded():
    from ios.testflight_api import Retryable

    class Unavailable(Fake):
        def collection(self, *args, **kwargs):
            raise Retryable()

    with pytest.raises(Rejected, match="timed out.*temporarily unavailable"):
        run(Unavailable())


def test_production_workflow_passes_distribution_arguments():
    import yaml

    workflow = yaml.safe_load(
        (
            Path(__file__).parents[1]
            / ".github/workflows/ios-testflight-production.yml"
        ).read_text()
    )
    job = workflow["jobs"]["archive-upload"]
    step = next(
        s
        for s in job["steps"]
        if s.get("name", "").startswith("Validate, upload, wait")
    )
    for argument in [
        "--validate",
        "--internal-group",
        "--version",
        "--build",
        "--info-plist",
    ]:
        assert argument in step["run"]
    assert (
        "vars.DROVER_TESTFLIGHT_INTERNAL_GROUP"
        in job["env"]["TESTFLIGHT_INTERNAL_GROUP"]
    )
    assert "Drover Internal" in job["env"]["TESTFLIGHT_INTERNAL_GROUP"]
    assert any(
        s.get("if") == "always()" and s.get("name") == "Remove temporary credentials"
        for s in job["steps"]
    )


def test_inventory_workflow_candidate_availability_is_main_only_and_get_only():
    import yaml

    workflow = yaml.safe_load(
        (
            Path(__file__).parents[1] / ".github/workflows/ios-app-store-inventory.yml"
        ).read_text()
    )
    job = workflow["jobs"]["inventory"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    checkout = next(
        step for step in job["steps"] if step.get("uses") == "actions/checkout@v4"
    )
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    step = next(
        step
        for step in job["steps"]
        if step.get("name")
        == "Verify existing internal TestFlight candidate availability"
    )
    assert (
        step["if"]
        == "${{ inputs.candidate_build_availability && !inputs.prerelease_access_probe && !inputs.public_version_readback }}"
    )
    assert "--candidate-build-availability" in step["run"]
    assert "--candidate-version" in step["run"]
    assert "--candidate-build" in step["run"]
    assert "--internal-group" in step["run"]
    assert "upload_testflight.sh" not in step["run"]
    assert "upload-app" not in step["run"]
    assert "inputs.candidate_" not in step["run"]
    assert step["env"] == {
        "DROVER_APPSTORE_API_KEY_ID": "${{ secrets.DROVER_APPSTORE_API_KEY_ID }}",
        "DROVER_APPSTORE_API_ISSUER_ID": "${{ secrets.DROVER_APPSTORE_API_ISSUER_ID }}",
        "CANDIDATE_VERSION": "${{ inputs.candidate_version }}",
        "CANDIDATE_BUILD": "${{ inputs.candidate_build }}",
        "CANDIDATE_INTERNAL_GROUP": "${{ inputs.candidate_internal_group }}",
    }
    for variable in (
        "$CANDIDATE_VERSION",
        "$CANDIDATE_BUILD",
        "$CANDIDATE_INTERNAL_GROUP",
    ):
        assert variable in step["run"]


@pytest.mark.parametrize("fails", [False, True])
def test_upload_wrapper_preserves_acknowledgement_during_distribution(
    tmp_path, monkeypatch, capsys, fails
):
    import plistlib
    import subprocess
    import sys

    import ios.testflight_api as api

    # Execute the wrapper's Python with fake altool and ASC boundaries.
    monkeypatch.setitem(sys.modules, "testflight_api", api)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    (private / "AuthKey_EXAMPLE123.p8").write_text("PRIVATE_SENTINEL")
    (private / "AuthKey_EXAMPLE123.p8").chmod(0o600)
    ipa = tmp_path / "Drover.ipa"
    ipa.write_bytes(b"IPA")
    info = tmp_path / "Info.plist"
    info.write_bytes(plistlib.dumps(INFO))
    record = tmp_path / "receipt.json"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "-",
            str(Path(__file__).parents[1] / "scripts/ios"),
            "--ipa",
            str(ipa),
            "--api-key-id",
            "EXAMPLE123",
            "--api-issuer",
            "11111111-2222-3333-4444-555555555555",
            "--private-keys-dir",
            str(private),
            "--record",
            str(record),
            "--version",
            "0.1.0",
            "--build",
            "3",
            "--info-plist",
            str(info),
            "--internal-group",
            "Drover Internal",
        ],
    )

    def upload(*args, **kwargs):
        kwargs["stdout"].write(
            json.dumps({"success-message": "No errors uploading archive."}).encode()
        )
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", upload)
    monkeypatch.setattr(api, "Client", lambda *args: Fake())

    def complete(*args):
        if fails:
            raise Rejected("configured internal beta group does not exist")
        return {"processing_state": "VALID", "internal_group_assigned": True}

    monkeypatch.setattr(api, "distribute", complete)
    source = (
        (Path(__file__).parents[1] / "scripts/ios/upload_testflight.sh")
        .read_text()
        .split("<<'PY'\n", 1)[1]
        .rsplit("\nPY", 1)[0]
    )
    if fails:
        with pytest.raises(SystemExit) as error:
            exec(compile(source, "upload_testflight.sh", "exec"), {})
        assert error.value.code == 1
    else:
        exec(compile(source, "upload_testflight.sh", "exec"), {})
    receipt = json.loads(record.read_text())
    assert receipt["upload_confirmed"] is True
    assert ("distribution_failure" in receipt) is fails
    captured = capsys.readouterr()
    assert "PRIVATE_SENTINEL" not in captured.out + captured.err + record.read_text()


def test_missing_encryption_declaration_with_known_encryption_fails_clearly():
    fake = Fake()
    fake.encryption = True
    fake.beta_state = "MISSING_EXPORT_COMPLIANCE"
    with pytest.raises(Rejected, match="missing export compliance"):
        run(fake, INFO | {"ITSAppUsesNonExemptEncryption": True})
    assert not fake.assigned


def test_compliance_propagation_timeout_is_clear():
    fake = Fake()
    fake.beta_state = "MISSING_EXPORT_COMPLIANCE"
    with pytest.raises(Rejected, match="timed out.*export compliance"):
        run(fake)
    assert not fake.assigned


@pytest.mark.parametrize("status", [429, 500, 503])
def test_client_transient_http_errors_retry_without_body(key, status):
    from ios.testflight_api import Retryable

    class Opener:
        def open(self, request, timeout):
            raise urllib.error.HTTPError(request.full_url, status, "PRIVATE", {}, None)

    client = Client(key[0], "KEY", "issuer", opener=Opener(), clock=lambda: 0)
    with pytest.raises(Retryable):
        client.request("GET", "/v1/apps", deadline=5)


def test_assignment_must_be_visible_before_success():
    class Delayed(Fake):
        def request(self, method, path, *, body=None, deadline):
            if method == "POST":
                return {}  # Acknowledged write never becomes visible.
            return super().request(method, path, body=body, deadline=deadline)

    fake = Delayed()
    with pytest.raises(Rejected, match="timed out.*group assignment"):
        run(fake)


def test_missing_build_timeout_is_clear():
    class Missing(Fake):
        def collection(self, path, **kwargs):
            if path == "/v1/builds":
                return []
            return super().collection(path, **kwargs)

    with pytest.raises(Rejected, match="timed out.*build not yet visible"):
        run(Missing())
