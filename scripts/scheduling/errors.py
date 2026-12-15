"""
errors.py
Why a day can't run, shared by every part of the scheduler
"""

class NothingRuns(Exception):
    """No job runs, or no more of them, today: why, as the alert says it, and the exit code (0 when nothing is wrong,
    like a market holiday)"""

    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code
