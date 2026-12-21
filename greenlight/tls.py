"""Certificate trust for GreenLight's own HTTPS calls (Adaption and GitHub).

Antivirus programs and company proxies may open HTTPS traffic to scan it, and sign
it again with their own certificate. Python does not know that certificate and
refuses the connection. GREENLIGHT_EXTRA_CA_CERTS names a PEM file to trust as well
as the usual public ones. Certificates are always checked.
"""

import os
import ssl

import httpx

HINT = ("the server's certificate is not trusted. Antivirus or proxy HTTPS scanning is a common cause: "
        "set GREENLIGHT_EXTRA_CA_CERTS to its root certificate (a PEM file), or exclude this site from scanning")


def tls_context() -> ssl.SSLContext:
    context = httpx.create_ssl_context()  # the public certificates, checks on
    extra = os.environ.get("GREENLIGHT_EXTRA_CA_CERTS")
    if extra:
        try:
            context.load_verify_locations(cafile=extra)
        except OSError as exc:  # missing file, or not a certificate (ssl.SSLError)
            raise ValueError(f"GREENLIGHT_EXTRA_CA_CERTS: cannot read a certificate from {extra}: {exc}") from exc
    return context


def is_untrusted(exc: Exception) -> bool:
    return "CERTIFICATE_VERIFY_FAILED" in str(exc)
