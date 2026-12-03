"""Asynchronous pacing shared by the local HTTP table and LAN rooms."""
import asyncio
import logging

from .controllers import CONTROLLERS, Decision

LOG = logging.getLogger(__name__)


def decide(ticket):
    return CONTROLLERS[ticket.mode].choose(ticket.view, int(ticket.seat), quad_pairs=ticket.quad_pairs)


class AutoRunner:
    def __init__(self, table, lock, publish=None, delay=0.24, can_run=None, decision_timeout=2.0):
        self.table = table
        self.lock = lock
        self.publish = publish
        self.delay = delay
        if not 0 < decision_timeout <= 2:
            raise ValueError("decision timeout must be in (0, 2] seconds")
        self.decision_timeout = decision_timeout
        self.task = None
        self.can_run = can_run or (lambda: True)

    def kick(self):
        if self.task is None and self.can_run():
            self.task = asyncio.create_task(self._run())

    async def _run(self):
        try:
            while True:
                async with self.lock:
                    if not self.can_run():
                        return
                    ting = self.table.ting_ticket()
                    ticket = None
                    if ting is None:
                        revision = self.table.engine.state.revision
                        ticket = self.table.ai_ticket()
                        # ai_ticket may reconcile an AI's pickup intent. That can
                        # resolve a response window and advance the turn without
                        # producing another AI action, so publish that mutation.
                        if self.table.engine.state.revision != revision and self.publish:
                            await self.publish()
                    if ting is None and ticket is None:
                        self.task = None
                        return
                await asyncio.sleep(0.4 if ting is not None else self.delay)
                decision = None
                if ting is None:
                    try:
                        decision = await asyncio.wait_for(asyncio.to_thread(decide, ticket), timeout=self.decision_timeout)
                    except Exception as exc:
                        # Never include policy inputs in logs. A timed-out worker cannot apply moves.
                        LOG.warning("Mahjong policy fallback: %s", type(exc).__name__)
                        actions = ticket.view['legal_actions']
                        priority = {'HU': 0, 'ROLL_DICE': 1, 'DECLARE_TING': 2,
                                    'SHELVE_GOLD': 3, 'PASS': 4, 'DISCARD': 5}
                        action = min(actions, key=lambda a: priority.get(a['type'], 6))
                        decision = Decision(action, '计算超时或失败，使用合法降级操作')
                async with self.lock:
                    if not self.can_run():
                        return
                    applied = self.table.apply_ting(ting) if ting is not None else self.table.apply_ai(ticket, decision)
                    if applied and self.publish:
                        await self.publish()
        except asyncio.CancelledError:
            raise
        except Exception:
            # Avoid publishing private policy inputs or tracebacks.
            LOG.error("Mahjong controller stopped after an unexpected execution error")
        finally:
            if self.task is asyncio.current_task():
                self.task = None

    async def close(self):
        task = self.task
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
