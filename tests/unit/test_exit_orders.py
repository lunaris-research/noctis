"""
test_exit_orders.py
Unit tests for which saved order is the sell of a close the bot started
"""

#Third Party Libraries
import pytest

#Local Imports
from storage.exits import is_close_sell

@pytest.mark.parametrize("order, closes", [
    ({"side": "sell", "parent_order_id": None, "exit_reason": "signal"}, True),
    ({"side": "sell", "parent_order_id": None, "exit_reason": "end_of_day"}, True),
    ({"side": "sell", "parent_order_id": 5, "exit_reason": "stop_loss"}, False),
    ({"side": "sell", "parent_order_id": None, "exit_reason": "manual"}, False),
    ({"side": "sell", "parent_order_id": None, "exit_reason": None}, False),
    ({"side": "buy", "parent_order_id": None, "exit_reason": None}, False)])
def test_only_the_bots_own_sell_outside_a_bracket_is_a_close_sell(order, closes):
    """Count a sell the bot sent to close a position, never a bracket leg, a manual sell or a buy"""
    assert is_close_sell(order) is closes
