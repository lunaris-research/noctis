"""
test_alpaca_client.py
Unit tests for alpaca_client.py: each client gets the call limit it's given, and api_usage reads it
"""

#Third Party Libraries
import pytest

#Local Imports
from alpaca_client import api_usage, create_alpaca_shd_client, create_alpaca_trading_client
from execution.rate_limiter import ApiUsage

@pytest.mark.parametrize("build", [lambda: create_alpaca_trading_client("key", "secret", max_calls=160),
                                   lambda: create_alpaca_shd_client("key", "secret", max_calls=180)])
def test_api_usage_reads_new_client_as_unused(build):
    """Report no calls and no remaining count for a client that hasn't called Alpaca"""
    client = build()

    usage = api_usage(client)

    assert usage == ApiUsage(calls_in_window=0, last_remaining=None, total_calls=0)

def test_api_usage_counts_calls_through_client_limiter():
    """Count a call made through the client's own limiter"""
    client = create_alpaca_trading_client("key", "secret", max_calls=160)
    client._session.limiter.wait()

    usage = api_usage(client)

    assert usage.calls_in_window == 1
    assert usage.total_calls == 1

def test_api_usage_refuses_client_without_limiter():
    """Raise for a client that wasn't built through alpaca_client, since its calls aren't counted"""
    class BareClient:
        _session = object()

    with pytest.raises(TypeError, match="rate limiter"):
        api_usage(BareClient())

def test_data_client_limiter_takes_the_plans_limit():
    """Build the data client's limiter with the market data plan's call limit"""
    client = create_alpaca_shd_client("key", "secret", max_calls=150)

    assert client._session.limiter.max_calls == 150

def test_trading_client_limiter_takes_the_processs_limit():
    """Build the trading client's limiter with the process's share of the account's trading-call limit"""
    client = create_alpaca_trading_client("key", "secret", max_calls=20)

    assert client._session.limiter.max_calls == 20

@pytest.mark.parametrize("build", [create_alpaca_trading_client, create_alpaca_shd_client])
def test_a_client_cant_be_built_without_a_call_limit(build):
    """Refuse a client with no call limit, so none runs on a hidden default"""

    with pytest.raises(TypeError, match="max_calls"):
        build("key", "secret")
