"""
strategies
Trading strategies: closed candles in, a buy or sell signal out, checked and loaded at startup
"""

#Local Imports
from strategies.base import Strategy
from strategies.exerciser import Exerciser
from strategies.momentum import Momentum
from strategies.registry import check_classes, check_strategies, load_strategies, save_loaded, skip_alert
from strategies.signals import Signal

ALL = [Momentum, Exerciser]
