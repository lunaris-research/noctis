"""
test_credentials_keyvault.py
Unit tests for the Key Vault store: how a secret's name is spelled there, when it connects, and what a missing secret
or a failing vault reads as
"""

#Standard Library
import re

#Third Party Libraries
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError, ServiceRequestError
import pytest

#Local Imports
import credentials
from config.constants import VAULT_CONNECT_SECONDS, VAULT_READ_SECONDS, VAULT_RETRIES
from credentials import SECRET_NAMES, stores
from credentials.stores import KEY_VAULT_SOURCE, STORES, VAULT_URL_SETTING, KeyVaultStore, vault_name

VAULT_URL = "https://noctis-example.vault.azure.net/"

class FakeSecretClient:
    """Stands in for azure.keyvault.secrets.SecretClient: answers get_secret from {vault name: value}"""

    def __init__(self, values=None, errors=()):
        self.values = dict(values or {})
        self.errors = list(errors)
        self.reads = []

    def get_secret(self, name):
        self.reads.append(name)
        if self.errors:
            raise self.errors.pop(0)
        if name not in self.values:
            raise ResourceNotFoundError(f"A secret with (name/id) {name} was not found in this key vault.")
        return type("KeyVaultSecret", (), {"value": self.values[name]})()

class Connect:
    """Stands in for the store's connect: keeps each URL it was given and returns one fake client"""

    def __init__(self, client):
        self.client = client
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return self.client

def vault_store(values=None, errors=(), environ=None):
    """Return (store, connect, client) for a store on a fake vault holding {vault name: value}"""
    client = FakeSecretClient(values, errors)
    connect = Connect(client)
    store = KeyVaultStore("noctis-prod", environ={VAULT_URL_SETTING: VAULT_URL} if environ is None else environ,
                          connect=connect)
    return store, connect, client

@pytest.mark.parametrize("name, expected", [("DB_PASSWORD", "DB-PASSWORD"),
                                            ("ALPACA_API_KEY_PAPER", "ALPACA-API-KEY-PAPER"),
                                            ("GITHUB_TOKEN", "GITHUB-TOKEN")])
def test_vault_name_swaps_underscores_for_dashes(name, expected):
    """Spell a secret's name the way Key Vault allows it: letters, digits and dashes"""
    assert vault_name(name) == expected

def test_secret_is_read_under_its_vault_name():
    """Read DB_PASSWORD from the vault's DB-PASSWORD"""
    store, _, client = vault_store({"DB-PASSWORD": "fake-db-password"})

    assert (store.read("DB_PASSWORD"), client.reads) == ("fake-db-password", ["DB-PASSWORD"])

def test_secret_the_vault_does_not_hold_reads_as_none():
    """Return None for a secret the vault doesn't have, as the keyring does for no entry"""
    store, _, _ = vault_store({})

    assert store.read("FMP_API_KEY") is None

def test_vault_error_is_raised_for_the_seam_to_handle():
    """Raise any other vault error (no access, vault down), which the seam counts as missing and logs"""
    store, _, _ = vault_store({}, errors=[HttpResponseError("Forbidden")])

    with pytest.raises(HttpResponseError):
        store.read("FMP_API_KEY")

def test_nothing_connects_until_the_first_read():
    """Build the vault client on the first read only, from KEY_VAULT_URL, and keep it for later reads"""
    store, connect, _ = vault_store({"FMP-API-KEY": "fake-fmp-key", "GITHUB-TOKEN": "fake-github-token"})
    before = list(connect.urls)

    store.read("FMP_API_KEY")
    store.read("GITHUB_TOKEN")

    assert (before, connect.urls) == ([], [VAULT_URL])

def test_url_is_read_when_the_store_first_connects():
    """Take KEY_VAULT_URL as the settings file set it after the store was made"""
    environ = {}
    store, connect, _ = vault_store({"FMP-API-KEY": "fake-fmp-key"}, environ=environ)
    environ[VAULT_URL_SETTING] = VAULT_URL

    store.read("FMP_API_KEY")

    assert connect.urls == [VAULT_URL]

def test_where_names_key_vault_without_its_address():
    """Say Key Vault in log lines and alerts, never the vault's address"""
    store, _, _ = vault_store()

    assert "Key Vault" in store.where
    assert VAULT_URL not in store.where

def test_every_secret_name_is_a_legal_and_unique_vault_name():
    """Spell every secret as letters, digits and dashes, with no two secrets on the same vault name"""
    names = [vault_name(name) for name in SECRET_NAMES]

    assert all(re.fullmatch(r"[A-Za-z0-9-]{1,127}", name) for name in names)
    assert len(set(names)) == len(names)

@pytest.mark.parametrize("url", ["", "https://example.com/", "http://noctis-example.vault.azure.net/"])
def test_bad_url_is_refused_before_connecting(url):
    """Raise a clear error naming KEY_VAULT_URL, and never contact an address that isn't a Key Vault"""
    store, connect, _ = vault_store(environ={VAULT_URL_SETTING: url})

    with pytest.raises(ValueError, match="KEY_VAULT_URL isn't a Key Vault address"):
        store.read("FMP_API_KEY")
    assert connect.urls == []

def test_failed_connect_is_tried_again_on_the_next_read():
    """Keep no client after a failed connect, so the next read connects again and finds the value"""
    client = FakeSecretClient({"FMP-API-KEY": "fake-fmp-key"})
    attempts = []

    def connect(url):
        attempts.append(url)
        if len(attempts) == 1:
            raise ServiceRequestError("no route to the vault")
        return client

    store = KeyVaultStore("noctis-prod", environ={VAULT_URL_SETTING: VAULT_URL}, connect=connect)

    with pytest.raises(ServiceRequestError):
        store.read("FMP_API_KEY")
    assert (store.read("FMP_API_KEY"), len(attempts)) == ("fake-fmp-key", 2)

def test_default_connect_uses_only_the_managed_identity_with_short_retries(monkeypatch):
    """Sign in only as the managed identity, and give up fast on both the sign-in and the vault"""
    built = []
    monkeypatch.setattr(stores, "ManagedIdentityCredential", lambda **options: ("managed-identity", options))
    monkeypatch.setattr(stores, "SecretClient", lambda vault_url, credential, **options: built.append(
        (vault_url, credential, options)))
    short = {"retry_total": VAULT_RETRIES, "connection_timeout": VAULT_CONNECT_SECONDS,
             "read_timeout": VAULT_READ_SECONDS}

    stores.connect_vault(VAULT_URL)

    assert built == [(VAULT_URL, ("managed-identity", short), short)]

def test_key_vault_is_a_secrets_source():
    """Accept SECRETS_SOURCE=keyvault"""
    assert STORES[KEY_VAULT_SOURCE] is KeyVaultStore

def test_seam_reads_key_vault_and_counts_a_vault_error_as_missing(monkeypatch, caplog):
    """Return None and log once when the vault refuses, then the value once it answers"""
    client = FakeSecretClient({"FMP-API-KEY": "fake-fmp-key"}, errors=[HttpResponseError("Forbidden")])
    monkeypatch.setitem(STORES, KEY_VAULT_SOURCE,
                        lambda service: KeyVaultStore(service, environ={VAULT_URL_SETTING: VAULT_URL},
                                                      connect=Connect(client)))
    credentials.configure("prod", KEY_VAULT_SOURCE)

    values = (credentials.get("FMP_API_KEY"), credentials.get("FMP_API_KEY"))

    assert values == (None, "fake-fmp-key")
    assert "HttpResponseError" in caplog.text
