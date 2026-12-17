import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.serialization import pkcs12

from app.config.settings import settings
from app.modules.fiscal.exceptions import FiscalValidationError


@dataclass(frozen=True)
class CertificateMetadata:
    subject: str
    expires_at: datetime
    is_expired: bool


def _get_fernet() -> Fernet:
    raw_key = (settings.FISCAL_ENCRYPTION_KEY or "").strip()
    if raw_key:
        try:
            return Fernet(raw_key.encode("utf-8"))
        except Exception as exc:
            raise ValueError(
                "FISCAL_ENCRYPTION_KEY inválida. Gere uma chave Fernet base64 de 32 bytes."
            ) from exc

    # Fallback determinístico derivado do JWT_SECRET_KEY apenas se FISCAL_ENCRYPTION_KEY não estiver definida
    digest = hashlib.sha256(f"datapet-fiscal:{settings.JWT_SECRET_KEY}".encode("utf-8")).digest()
    derived_key = base64.urlsafe_b64encode(digest)
    return Fernet(derived_key)


def encrypt_secret(plaintext: str | None) -> str | None:
    if not plaintext:
        return None
    token = _get_fernet().encrypt(plaintext.encode("utf-8"))
    return token.decode("utf-8")


def decrypt_secret(ciphertext: str | None) -> str | None:
    if not ciphertext:
        return None
    try:
        plain = _get_fernet().decrypt(ciphertext.encode("utf-8"))
        return plain.decode("utf-8")
    except InvalidToken:
        return None


def mask_secret(secret: str | None, visible_tail: int = 4) -> str | None:
    if not secret:
        return None
    if len(secret) <= visible_tail:
        return "*" * len(secret)
    return f"{'*' * (len(secret) - visible_tail)}{secret[-visible_tail:]}"


def inspect_pfx_certificate(pfx_bytes: bytes, password: str) -> CertificateMetadata:
    """
    Valida a senha do arquivo PKCS#12 (.pfx/.p12) e extrai titular + data de expiração.
    Não armazena o arquivo nem a senha.
    """
    if not pfx_bytes:
        raise FiscalValidationError("Arquivo de certificado digital (.pfx) vazio.")

    try:
        _private_key, certificate, _additional = pkcs12.load_key_and_certificates(
            pfx_bytes,
            password.encode("utf-8") if password is not None else None,
        )
    except ValueError as exc:
        raise FiscalValidationError(
            "Não foi possível abrir o certificado digital. Verifique se o arquivo é um .pfx/.p12 válido e se a senha está correta.",
            error_code="INVALID_CERTIFICATE_PASSWORD",
        ) from exc
    except Exception as exc:
        raise FiscalValidationError(
            "Arquivo de certificado digital corrompido ou formato não suportado.",
            error_code="INVALID_CERTIFICATE_FILE",
        ) from exc

    if certificate is None:
        raise FiscalValidationError(
            "O arquivo enviado não contém um certificado digital válido.",
            error_code="MISSING_CERTIFICATE",
        )

    expires_at = getattr(certificate, "not_valid_after_utc", None)
    if expires_at is None:
        expires_at = certificate.not_valid_after.replace(tzinfo=timezone.utc)

    subject_parts = [attr.value for attr in certificate.subject if attr.oid._name == "commonName"]
    subject = subject_parts[0] if subject_parts else certificate.subject.rfc4514_string()
    now_utc = datetime.now(timezone.utc)

    return CertificateMetadata(
        subject=str(subject)[:255],
        expires_at=expires_at,
        is_expired=expires_at <= now_utc,
    )
