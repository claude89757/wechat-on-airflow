"""Offline Apple App Store JWS (`x5c` certificate chain) verifier pinned to Apple Root CA - G3."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
from cryptography.x509.oid import ExtensionOID, ObjectIdentifier

from .jwt_crypto import JwtError, decode_unverified_jwt

# Official Apple Root CA - G3 SHA-256 DER fingerprint (EC P-384, valid through 2039-04-30).
APPLE_ROOT_CA_G3_SHA256: Final = "63343abfb89a6a03ebb57e9b3f5fa7be7c4f5c756f3017b3a8c488c3653e9179"
# Official Apple Root CA - G2 SHA-256 DER fingerprint (fallback root in Apple PKI).
APPLE_ROOT_CA_G2_SHA256: Final = "c2b9b042dd57830e7d117dac55ac8ae19407d38e41d88f3215bc3a890444a050"
DEFAULT_APPLE_ROOT_FINGERPRINTS: Final[frozenset[str]] = frozenset(
    {APPLE_ROOT_CA_G3_SHA256, APPLE_ROOT_CA_G2_SHA256}
)
# Official Apple App Store signing certificate extension OIDs (per Apple App Store Server Library).
APPLE_APP_STORE_LEAF_OID: Final = ObjectIdentifier("1.2.840.113635.100.6.11.1")
APPLE_WWDR_INTERMEDIATE_OID: Final = ObjectIdentifier("1.2.840.113635.100.6.2.1")
_MAX_FUTURE_SIGNED_DATE_SKEW: Final = timedelta(minutes=5)


def _has_extension_oid(cert: x509.Certificate, oid: ObjectIdentifier) -> bool:
    try:
        cert.extensions.get_extension_for_oid(oid)
        return True
    except x509.ExtensionNotFound:
        return False


def _verify_ca_constraints(cert: x509.Certificate, *, expect_ca: bool) -> None:
    try:
        bc = cert.extensions.get_extension_for_oid(ExtensionOID.BASIC_CONSTRAINTS).value
    except x509.ExtensionNotFound as exc:
        if expect_ca:
            raise JwtError("x5c CA certificate missing BasicConstraints extension") from exc
        return
    if not isinstance(bc, x509.BasicConstraints):
        raise JwtError("x5c certificate BasicConstraints invalid")
    if expect_ca and not bc.ca:
        raise JwtError("x5c intermediate/root certificate is not a CA")
    if not expect_ca and bc.ca:
        raise JwtError("x5c leaf certificate must not be a CA")
    if expect_ca:
        try:
            ku = cert.extensions.get_extension_for_oid(ExtensionOID.KEY_USAGE).value
        except x509.ExtensionNotFound:
            return
        if isinstance(ku, x509.KeyUsage) and not ku.key_cert_sign:
            raise JwtError("x5c CA certificate missing keyCertSign usage")


def _effective_cert_check_time(payload: dict[str, Any], *, now: datetime) -> datetime:
    raw_signed = payload.get("signedDate")
    if raw_signed is None:
        return now
    if isinstance(raw_signed, bool):
        raise JwtError("invalid signedDate in App Store JWS payload")
    try:
        signed_ms = int(raw_signed)
    except (TypeError, ValueError, OverflowError) as exc:
        raise JwtError("invalid signedDate in App Store JWS payload") from exc
    if signed_ms <= 0:
        raise JwtError("invalid signedDate in App Store JWS payload")
    try:
        signed_dt = datetime.fromtimestamp(signed_ms / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError) as exc:
        raise JwtError("invalid signedDate in App Store JWS payload") from exc
    if signed_dt > now + _MAX_FUTURE_SIGNED_DATE_SKEW:
        raise JwtError("App Store JWS signedDate is in the future")
    return signed_dt


def _verify_cert_signed_by(child: x509.Certificate, issuer: x509.Certificate) -> None:
    if child.issuer != issuer.subject:
        raise JwtError("certificate chain issuer/subject mismatch")
    pub = issuer.public_key()
    sig_hash = child.signature_hash_algorithm
    if sig_hash is None:
        raise JwtError("certificate missing signature hash algorithm")
    try:
        if isinstance(pub, ec.EllipticCurvePublicKey):
            pub.verify(child.signature, child.tbs_certificate_bytes, ec.ECDSA(sig_hash))
        elif isinstance(pub, rsa.RSAPublicKey):
            pub.verify(
                child.signature,
                child.tbs_certificate_bytes,
                padding.PKCS1v15(),
                sig_hash,
            )
        else:
            raise JwtError("unsupported issuer public key type in x5c chain")
    except InvalidSignature as exc:
        raise JwtError("certificate chain signature verification failed") from exc


def verify_apple_x5c_jws(
    jws_token: str,
    *,
    now: datetime,
    trusted_root_fingerprints: Iterable[str] = DEFAULT_APPLE_ROOT_FINGERPRINTS,
    enforce_cert_validity: bool = True,
    enforce_apple_oids: bool = True,
) -> dict[str, Any]:
    """Verify an App Store StoreKit 2 / Server Notifications V2 JWS using its x5c chain."""
    header, payload, signature, signing_input = decode_unverified_jwt(jws_token)
    if header.get("alg") != "ES256" or len(signature) != 64:
        raise JwtError("App Store JWS must use ES256")

    raw_chain = header.get("x5c")
    if not isinstance(raw_chain, list) or len(raw_chain) != 3:
        raise JwtError("App Store JWS must contain a 3-certificate x5c chain")

    certs: list[x509.Certificate] = []
    for entry in raw_chain:
        if not isinstance(entry, str) or not entry.strip():
            raise JwtError("invalid x5c certificate entry")
        try:
            der = base64.b64decode(entry.strip())
            certs.append(x509.load_der_x509_certificate(der))
        except Exception as exc:
            raise JwtError("unable to parse x5c DER certificate") from exc

    leaf_cert, intermediate_cert, root_cert = certs
    _verify_ca_constraints(leaf_cert, expect_ca=False)
    _verify_ca_constraints(intermediate_cert, expect_ca=True)
    _verify_ca_constraints(root_cert, expect_ca=True)

    if enforce_apple_oids:
        if not _has_extension_oid(leaf_cert, APPLE_APP_STORE_LEAF_OID):
            raise JwtError("x5c leaf certificate missing Apple App Store OID")
        if not _has_extension_oid(intermediate_cert, APPLE_WWDR_INTERMEDIATE_OID):
            raise JwtError("x5c intermediate certificate missing Apple WWDR OID")

    effective_time = _effective_cert_check_time(payload, now=now)

    # Verify chain validity & signature links from leaf up to pinned root CA.
    for index, cert in enumerate(certs):
        if enforce_cert_validity:
            if (
                cert.not_valid_before_utc > effective_time
                or cert.not_valid_after_utc < effective_time
            ):
                raise JwtError("x5c certificate is outside its validity window")
        if index + 1 < len(certs):
            _verify_cert_signed_by(cert, certs[index + 1])

    _verify_cert_signed_by(root_cert, root_cert)
    root_fp = root_cert.fingerprint(hashes.SHA256()).hex().lower()
    pinned = {fp.lower().replace(":", "") for fp in trusted_root_fingerprints}
    if root_fp not in pinned:
        raise JwtError("x5c root certificate does not match pinned Apple Root CA")

    leaf_pub = leaf_cert.public_key()
    if not isinstance(leaf_pub, ec.EllipticCurvePublicKey):
        raise JwtError("x5c leaf certificate does not contain an EC public key")

    r_val = int.from_bytes(signature[:32], "big")
    s_val = int.from_bytes(signature[32:], "big")
    der_sig = utils.encode_dss_signature(r_val, s_val)
    try:
        leaf_pub.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
    except InvalidSignature as exc:
        raise JwtError("invalid App Store JWS signature") from exc

    return payload


def jws_sha256(jws_token: str) -> str:
    return hashlib.sha256(jws_token.strip().encode("utf-8")).hexdigest()
