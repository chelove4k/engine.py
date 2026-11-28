"""Опциональный TLS поверх того же TCP-транспорта.

Модуль использует только стандартный ``ssl``: сертификаты и ключи — обычные
PEM-файлы. Генерация сертификата не входит в runtime; для неё нужен внешний
инструмент (openssl) или пакет ``cryptography`` (в тестах).

Схема включения:

* сервер: ``ssl_context = create_server_context(cert, key)`` и передать его
  в ``GameServer`` / ``TcpListener``;
* клиент: ``ssl_context = create_client_context(ca)`` и передать его в
  ``NetClient``.  По умолчанию проверяется цепочка и имя хоста.
"""

from __future__ import annotations

import ssl


class TlsError(ConnectionError):
    """Ошибка TLS-рукопожатия на стороне клиента."""


def create_server_context(
    certfile: str,
    keyfile: str | None = None,
    *,
    password: str | None = None,
    minimum_version: ssl.TLSVersion = ssl.TLSVersion.TLSv1_2,
) -> ssl.SSLContext:
    """Контекст сервера: ``certfile`` — PEM-сертификат, ``keyfile`` — ключ."""

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = minimum_version
    context.load_cert_chain(certfile, keyfile, password=password)
    return context


def create_client_context(
    cafile: str | None = None,
    *,
    insecure: bool = False,
    minimum_version: ssl.TLSVersion = ssl.TLSVersion.TLSv1_2,
) -> ssl.SSLContext:
    """Контекст клиента.

    ``cafile`` — PEM-файл с доверенным сертификатом/цепочкой.  Если он не
    задан, используется системное хранилище.  ``insecure=True`` отключает
    проверку цепочки и имени — только для локальной отладки.
    """

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = minimum_version
    if insecure:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    if cafile:
        context.load_verify_locations(cafile)
    else:
        context.load_default_certs()
    return context


def generate_self_signed(
    certfile: str,
    keyfile: str,
    *,
    hostnames=("localhost",),
    ips=("127.0.0.1",),
    days: int = 365,
):
    """Создаёт самоподписанный сертификат для локальной отладки.

    Требует пакет ``cryptography`` и никогда не вызывается самим runtime:
    серверу и клиенту нужны уже готовые PEM-файлы.
    """

    import datetime
    import ipaddress
    import os

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(hostnames[0]))])
    now = datetime.datetime.now(datetime.timezone.utc)
    alternatives = [x509.DNSName(str(item)) for item in hostnames]
    alternatives.extend(
        x509.IPAddress(ipaddress.ip_address(str(item))) for item in ips
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(
            x509.SubjectAlternativeName(alternatives), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    for path in (certfile, keyfile):
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, exist_ok=True)
    with open(certfile, "wb") as handle:
        handle.write(certificate.public_bytes(serialization.Encoding.PEM))
    with open(keyfile, "wb") as handle:
        handle.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    return certfile, keyfile


def _main(argv=None) -> int:
    import argparse
    import os

    parser = argparse.ArgumentParser(
        description="Самоподписанный сертификат для локального TLS в pyengine"
    )
    parser.add_argument("--out", default="cert.pem", help="PEM-сертификат")
    parser.add_argument("--key", default="key.pem", help="PEM-ключ")
    parser.add_argument(
        "--host", action="append", default=None,
        help="DNS-имя в SAN (можно несколько); по умолчанию localhost",
    )
    parser.add_argument(
        "--ip", action="append", default=None,
        help="IP-адрес в SAN (можно несколько); по умолчанию 127.0.0.1",
    )
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--force", action="store_true", help="перезаписать файлы")
    args = parser.parse_args(argv)

    for path in (args.out, args.key):
        if os.path.exists(path) and not args.force:
            parser.error(f"файл уже существует: {path} (используйте --force)")
    generate_self_signed(
        args.out,
        args.key,
        hostnames=tuple(args.host or ("localhost",)),
        ips=tuple(args.ip or ("127.0.0.1",)),
        days=max(1, args.days),
    )
    print(f"сертификат: {args.out}")
    print(f"ключ: {args.key}")
    return 0


if __name__ == "__main__":  # pragma: no cover - ручной запуск
    raise SystemExit(_main())
