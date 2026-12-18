from cryptography.fernet import Fernet, InvalidToken

from rikz import config

_f: Fernet | None = None


def _fernet() -> Fernet:
    global _f
    if _f is None:
        if not config.ENCRYPTION_KEY:
            raise RuntimeError(
                "ENCRYPTION_KEY не задан. Сгенерируйте: "
                "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
            )
        _f = Fernet(config.ENCRYPTION_KEY.encode())
    return _f


def encrypt(text: str) -> str:
    return _fernet().encrypt(text.encode()).decode()


def decrypt(token: str) -> str | None:
    try:
        return _fernet().decrypt(token.encode()).decode()
    except InvalidToken:
        return None
