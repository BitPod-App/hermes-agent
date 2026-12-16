"""A passing fault while one input is received must not lose it.

A serial reader saves its cursor past an input it has handed over, so one whose handling raises before
its admission commits is never fetched again. Trying it again here is bounded on purpose: the cursor
waits for the tries (``session_ingress_burst.start_held``), so a restart between two of them fetches the
input again, but one message that always fails must not hold it and replay everything behind it.
"""
import asyncio
import logging

from persistence.core.errors import AuthorityRefusal

logger = logging.getLogger(__name__)

RETRY_DELAYS = (0.5, 2.0, 5.0)
REPLAY_DELAYS = (0.5, 2.0)
REPLAY_WINDOW = 4.0  # seconds one boot may spend on retries: the startup gate stays closed meanwhile


class RetryBudget:
    """The waits one input has left, and the loop time no further wait may pass."""

    def __init__(self, delays=None, until=None):
        self._delays, self._until = iter(RETRY_DELAYS if delays is None else delays), until

    def next_delay(self):
        delay = next(self._delays, None)
        late = delay is not None and self._until is not None and (
            asyncio.get_running_loop().time() + delay > self._until)
        return None if late else delay


async def retry_ingress(attempt, what, budget):
    """Await ``attempt()`` until it returns or *budget* is spent. A refusal is a decision, not a fault,
    and an error this already gave up on (an inner step's) is not tried again."""
    while True:
        try:
            return await attempt()
        except AuthorityRefusal:
            raise
        except Exception as exc:
            delay = None if vars(exc).get('_ingress_gave_up') else budget.next_delay()
            if delay is None:
                vars(exc)['_ingress_gave_up'] = True
                raise
            logger.warning('%s failed; trying again in %.1fs', what, delay, exc_info=True)
        await asyncio.sleep(delay)
