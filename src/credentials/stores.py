"""
stores.py
Where secrets are kept: one store per SECRETS_SOURCE, each read one secret at a time by name
"""

#Standard Library
import os
import re

#Third Party Libraries
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import ManagedIdentityCredential
from azure.keyvault.secrets import SecretClient
import keyring

#Local Imports
from config.constants import VAULT_CONNECT_SECONDS, VAULT_READ_SECONDS, VAULT_RETRIES

SERVICE_PREFIX = "noctis-"
READER_SERVICE = "noctis-reader"
KEY_VAULT_SOURCE = "keyvault"
VAULT_URL_SETTING = "KEY_VAULT_URL"
VAULT_URL_PATTERN = re.compile(r"https://[A-Za-z0-9-]{3,24}\.vault\.azure\.net/?")

def service_name(environment: str) -> str:
    """Return the keyring service an environment's secrets live under

    Parameters:
        environment (str): "dev", "test" or "prod"

    Returns:
        The service name, e.g. "noctis-dev"
    """
    return f"{SERVICE_PREFIX}{environment}"

class KeyringStore:
    """Secrets in the operating system's credential store, one entry per secret under the secret's name

    read and write raise keyring.errors.KeyringError when the store can't be used.
    """

    def __init__(self, service: str, backend=keyring):
        self.service = service
        self.backend = backend

    @property
    def where(self) -> str:
        """Say where the secrets are, for log lines and alerts (never a value)"""
        return f"the keyring (service {self.service!r})"

    def read(self, name: str) -> str | None:
        """Return the stored value, or None when there's no entry

        Parameters:
            name (str): The secret's name

        Returns:
            The value, or None
        """
        return self.backend.get_password(self.service, name)

    def write(self, name: str, value: str):
        """Store value under name, replacing what was there

        Parameters:
            name (str): The secret's name
            value (str): The secret
        """
        self.backend.set_password(self.service, name, value)

def vault_name(name: str) -> str:
    """Return how a secret is named in Key Vault, which allows only letters, digits and dashes

    Parameters:
        name (str): The secret's name, e.g. "DB_PASSWORD"

    Returns:
        The vault's name for it, e.g. "DB-PASSWORD"
    """
    return name.replace("_", "-")

def connect_vault(url: str) -> SecretClient:
    """Return a client for the vault at url that signs in as the machine's managed identity (no network yet)

    Parameters:
        url (str): KEY_VAULT_URL from the settings file

    Returns:
        The vault client
    """
    short = {"retry_total": VAULT_RETRIES, "connection_timeout": VAULT_CONNECT_SECONDS,
             "read_timeout": VAULT_READ_SECONDS}
    return SecretClient(vault_url=url, credential=ManagedIdentityCredential(**short), **short)

class KeyVaultStore:
    """Secrets in Azure Key Vault, read with the VM's managed identity; prod only, so service isn't used

    The client is built on the first read, from KEY_VAULT_URL as the settings file set it. read raises ValueError for
    an address that isn't a Key Vault's (nothing is contacted) and any vault error other than "not found" (no
    access, vault down); the seam counts either as missing.
    """

    def __init__(self, service: str, environ=os.environ, connect=connect_vault):
        self.service = service
        self.environ = environ
        self.connect = connect
        self.client = None

    @property
    def where(self) -> str:
        """Say where the secrets are, for log lines and alerts, without the vault's address

        An Azure error's own text, logged and alerted by the seam, may still name it.
        """
        return f"Key Vault ({VAULT_URL_SETTING})"

    def read(self, name: str) -> str | None:
        """Return the stored value, or None when the vault has no such secret

        Parameters:
            name (str): The secret's name

        Returns:
            The value, or None
        """
        if self.client is None:
            url = self.environ.get(VAULT_URL_SETTING, "")
            if not VAULT_URL_PATTERN.fullmatch(url):
                raise ValueError(f"{VAULT_URL_SETTING} isn't a Key Vault address (https://<name>.vault.azure.net/)")
            self.client = self.connect(url)
        try:
            return self.client.get_secret(vault_name(name)).value
        except ResourceNotFoundError:
            return None

STORES = {"keyring": KeyringStore, KEY_VAULT_SOURCE: KeyVaultStore}
