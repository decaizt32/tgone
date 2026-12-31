"""Account-wide Telethon RPC pacing, including raw calls and async iterators.

The sender adapter runs after entity resolution, so nested resolution RPCs never
hold the outer request's lock. Only the failed RPC is retried (also for batches).
"""
import asyncio
from contextvars import ContextVar
import errno
import json
import os
from pathlib import Path
from weakref import WeakKeyDictionary

if os.name == 'nt':
    import msvcrt
else:
    import fcntl

from telethon import TelegramClient
from telethon import utils as telethon_utils

from media_request_queue import MediaJobStore, TelethonRequestGate

RPC_CONTEXT = ContextVar('account_rpc_context', default={})
_gates = WeakKeyDictionary()


def _try_lock_account(handle):
    """Try once to lock the account until the caller closes the file."""
    try:
        if os.name == 'nt':
            # Every process locks the same byte, even when the file is empty.
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN):
            return False
        raise
    return True


class AccountRequestGate(TelethonRequestGate):
    def __init__(self, path, **kwargs):
        super().__init__(MediaJobStore(path), **kwargs)
        self.path = Path(path)
        self.process_lock = asyncio.Lock()

    async def call(self, method, *args, **kwargs):
        # Never block the event loop while another process holds the account.
        async with self.process_lock:
            with self.path.with_suffix('.lock').open('a+b') as handle:
                while not _try_lock_account(handle):
                    await asyncio.sleep(0.2)
                try:
                    self.cooldown_until = max(
                        self.cooldown_until, self.store.get_setting('cooldown_until'))
                    self.store.set_setting('cooldown_until', self.cooldown_until)
                    self.interval = max(self.interval, self.store.get_setting('interval'))
                    self.store.set_setting('interval', self.interval)
                    self.next_request = max(
                        self.next_request, self.store.get_setting('next_request'))
                    return await super().call(method, *args, **kwargs)
                finally:
                    self.store.set_setting('next_request', self.next_request)


class _GatedSender:
    def __init__(self, sender, gate):
        self.sender = sender
        self.gate = gate
        self.tasks = []

    def send(self, request, ordered=False):
        if telethon_utils.is_list_like(request):
            # Preserve Telethon's list-of-futures contract and input order.
            return [self.send(item, ordered=ordered) for item in request]

        async def dispatch():
            return await self.sender.send(request, ordered=ordered)

        dispatch.__name__ = type(request).__name__
        context = RPC_CONTEXT.get()
        target = getattr(request, 'peer', getattr(request, 'channel', None))
        task = asyncio.create_task(self.gate.call(
            dispatch, _media_target=target if target is not None else context.get('target'),
            _media_purpose=context.get('purpose', type(request).__name__),
            _media_pending_count=context.get('pending_count'),
        ))
        self.tasks.append(task)
        return task


class AccountTelegramClient(TelegramClient):
    """Keep the original client API; gate each resolved application RPC."""
    account_rpc_gate_enabled = True

    def __init__(self, *args, account_gate_config=None, **kwargs):
        super().__init__(*args, **kwargs)
        try:
            configured = json.loads(os.getenv('CONFIGURATION', '') or '{}')
        except (TypeError, ValueError):
            configured = {}
        self.account_gate_config = dict(configured) if isinstance(configured, dict) else {}
        self.account_gate_config.update(account_gate_config or {})
        self.account_gate_notifier = None

    def _account_gate(self):
        # Authentication is allowed to establish the identity first. Subsequent
        # requests (including other clients with this ID) share the account gate.
        account_id = self._self_id
        if not account_id:
            return None
        config = self.account_gate_config
        directory = config.get('account_gate_dir') or os.getenv('ACCOUNT_GATE_DIR')
        directory = Path(directory) if directory else Path(__file__).resolve().parent / 'cache' / 'account_gates'
        path = (directory / f'{int(account_id)}.sqlite3').resolve()
        gates = _gates.setdefault(asyncio.get_running_loop(), {})
        interval = float(config.get('media_request_interval', os.getenv('MEDIA_REQUEST_INTERVAL', 7)))
        gate = gates.get(path)
        if gate is None:
            gate = gates[path] = AccountRequestGate(path, interval=interval)
        # Sharing clients must never weaken a stricter in-process setting.
        gate.interval = max(gate.interval, interval)
        gate.cooldown_until = max(gate.cooldown_until,
                                  getattr(self, 'account_gate_legacy_deadline', 0))
        if self.account_gate_notifier is not None:
            gate.notifier = self.account_gate_notifier
        return gate

    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        gate = self._account_gate()
        if gate is None:
            return await super()._call(sender, request, ordered=ordered,
                                       flood_sleep_threshold=flood_sleep_threshold)
        # Gate catches server FloodWait before Telethon can sleep or replay a batch.
        # Its durable deadline therefore applies to every RPC type and client.
        gated_sender = _GatedSender(sender, gate)
        try:
            return await super()._call(gated_sender, request,
                                       ordered=ordered, flood_sleep_threshold=0)
        finally:
            # Cancel the remaining batch members if their caller was cancelled.
            for task in gated_sender.tasks:
                if not task.done():
                    task.cancel()
            if gated_sender.tasks:
                await asyncio.gather(*gated_sender.tasks, return_exceptions=True)
