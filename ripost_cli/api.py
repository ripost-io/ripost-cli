"""Client HTTP de l'API développeur (routes/developer.py du backend)."""
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from ripost_cli import __version__

DEFAULT_API_URL = "https://api.ripost.io"
PREFIX = "/api/v1/developer"


class ApiError(Exception):
    """Réponse d'erreur de l'API (message déjà lisible, en français)"""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def credentials_path() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config")
    return os.path.join(base, "ripost", "credentials.json")


def load_credentials() -> dict:
    """Identifiants du poste ; RIPOST_API_URL et RIPOST_TOKEN priment."""
    data = {}
    try:
        with open(credentials_path(), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        pass
    if os.environ.get("RIPOST_API_URL"):
        data["api_url"] = os.environ["RIPOST_API_URL"]
    if os.environ.get("RIPOST_TOKEN"):
        data["token"] = os.environ["RIPOST_TOKEN"]
    data.setdefault("api_url", DEFAULT_API_URL)
    return data


def save_credentials(data: dict) -> None:
    path = credentials_path()
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    # Créé d'emblée en 0600 : le jeton ne doit jamais être lisible par d'autres
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(path, 0o600)


def clear_credentials() -> None:
    try:
        os.remove(credentials_path())
    except OSError:
        pass


def _error_message(status: int, raw: bytes) -> str:
    try:
        detail = json.loads(raw.decode("utf-8")).get("detail")
    except (ValueError, AttributeError, UnicodeDecodeError):
        detail = None
    if isinstance(detail, dict):
        detail = detail.get("message") or json.dumps(detail, ensure_ascii=False)
    if isinstance(detail, list):  # erreurs de validation FastAPI
        detail = "; ".join(str(d.get("msg", d)) for d in detail)
    if status == 413 and not detail:
        detail = "Envoi trop volumineux pour le serveur."
    return detail or f"Erreur {status} de l'API."


class Api:
    def __init__(self, api_url: str, token: str = None):
        self.api_url = api_url.rstrip("/")
        self.token = token

    def request(self, method: str, path: str, body: dict = None,
                params: dict = None, timeout: int = 120) -> dict:
        url = self.api_url + PREFIX + path
        if params:
            url += "?" + urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None})
        # X-Brand : le backend construit liens et e-mails sous la marque Ripost
        headers = {"User-Agent": f"ripost-cli/{__version__}",
                   "Accept": "application/json", "X-Brand": "ripost"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(url, data=data, headers=headers,
                                         method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8") or "{}")
        except urllib.error.HTTPError as e:
            raise ApiError(e.code, _error_message(e.code, e.read()))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise ApiError(0, f"API injoignable ({self.api_url}) : {reason}")

    def get(self, path: str, **params) -> dict:
        return self.request("GET", path, params=params)

    def post(self, path: str, body: dict = None, timeout: int = 120) -> dict:
        return self.request("POST", path, body=body or {}, timeout=timeout)
