"""The extra certificate setting. No network."""
import ssl

import httpx
import pytest

from greenlight.llm import AdaptionTransport, ModelError, TransientModelError
from greenlight.tls import tls_context

# Made for this test only; its private key was never kept.
ROOT = """-----BEGIN CERTIFICATE-----
MIIBpTCCAUugAwIBAgIUW0o7CjNbpqny/orhwogCWzuENz8wCgYIKoZIzj0EAwIw
HzEdMBsGA1UEAwwUR3JlZW5MaWdodCB0ZXN0IHJvb3QwIBcNMjYxMjIwMDcxOTUw
WhgPMjEyNjExMjYwNzE5NTBaMB8xHTAbBgNVBAMMFEdyZWVuTGlnaHQgdGVzdCBy
b290MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEiLwc9IsTSNFPQSh3dY0sft+U
7vBZTeEwUpmEtXeCMdt8HT5OU3HgPVRRHZakmYfj/ktyIpoADQ1aS0ntOM+gQ6Nj
MGEwHQYDVR0OBBYEFM1JRwRTNRTwjZaf4XjlD6qiNKqLMB8GA1UdIwQYMBaAFM1J
RwRTNRTwjZaf4XjlD6qiNKqLMA8GA1UdEwEB/wQFMAMBAf8wDgYDVR0PAQH/BAQD
AgEGMAoGCCqGSM49BAMCA0gAMEUCIFEX9wZFbHzaLe0dL5RDKU9n1ow83QJAvWDA
93CGsXsUAiEAoDgbJgx6ggrdUws5sAM8zkg0+GIACfpQUOQYgtl54j0=
-----END CERTIFICATE-----
"""


def names(context):
    return {value for cert in context.get_ca_certs() for part in cert["subject"] for _, value in part}


def test_the_extra_certificate_is_added_and_checks_stay_on(monkeypatch, tmp_path):
    monkeypatch.delenv("GREENLIGHT_EXTRA_CA_CERTS", raising=False)
    usual = names(tls_context())
    assert "GreenLight test root" not in usual

    file = tmp_path / "root.pem"
    file.write_text(ROOT)
    monkeypatch.setenv("GREENLIGHT_EXTRA_CA_CERTS", str(file))
    context = tls_context()
    assert names(context) == usual | {"GreenLight test root"}
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname


@pytest.mark.parametrize("content", [None, "not a certificate"])
def test_a_bad_file_is_named_in_the_error(monkeypatch, tmp_path, content):
    file = tmp_path / "root.pem"
    if content:
        file.write_text(content)
    monkeypatch.setenv("GREENLIGHT_EXTRA_CA_CERTS", str(file))
    with pytest.raises(ValueError, match="GREENLIGHT_EXTRA_CA_CERTS"):
        tls_context()


def test_an_untrusted_certificate_is_explained_and_not_retried(monkeypatch):
    monkeypatch.setenv("ADAPTION_API_KEY", "test-key")

    def refuse(request):
        raise httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate")
    transport = AdaptionTransport("glm-5.2", client=httpx.Client(transport=httpx.MockTransport(refuse)))
    with pytest.raises(ModelError, match="GREENLIGHT_EXTRA_CA_CERTS") as info:
        transport("s", [], {})
    assert not isinstance(info.value, TransientModelError)
