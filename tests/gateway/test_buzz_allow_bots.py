"""Buzz ``allow_bots`` (Slack / Discord parity).

A Buzz thread reply points its NIP-10 ``e`` tag at the thread root, so the agent that opened a
thread was handed every post in it, including other agents' status notices (memory-review lines,
heartbeats). An agent's post is one that carries a NIP-OA ``auth`` owner-attestation tag, or comes
from a ``bot_users`` entry. ``allow_bots`` decides which such posts start a turn: ``all`` (default,
upstream behaviour), ``mentions`` (only posts that address this agent themselves; a reply to our own
message is not a mention, as on Slack), or ``none``. Human posts are unaffected.

The agent-author test is used only for that drop. It is not passed on as ``SessionSource.is_bot``:
the gateway's loop guard keys its hop chain per channel and resets it only on a human post, so in a
channel where agents hop to each other it would stop addressed hops from waking their target.
"""

from unittest.mock import AsyncMock

import pytest

from gateway.bot_loop_guard import BotLoopGuard, BotLoopGuardSettings
from tests.gateway.test_buzz_adapter import (
    AGENT_PUBKEY,
    CHANNEL,
    OTHER_PUBKEY,
    SELF_PUBKEY,
    _ScriptedCli,
    _make_adapter,
)

OWNER_PUBKEY = "d" * 64


@pytest.fixture(autouse=True)
def _no_allow_bots_env(monkeypatch):
    monkeypatch.delenv("BUZZ_ALLOW_BOTS", raising=False)


def _ev(event_id, *, content, pubkey=OTHER_PUBKEY, created_at=100, root=None, p=(), agent=False):
    tags = [["h", CHANNEL]]
    if root:
        tags += [["e", root, "", "root"], ["e", root, "", "reply"]]
    tags += [["p", x] for x in p]
    if agent:
        tags.append(["auth", OWNER_PUBKEY, "", "f" * 128])
    return {"id": event_id, "pubkey": pubkey, "content": content, "created_at": created_at, "kind": 9, "tags": tags}


OWN_ROOT = _ev("own-root", content="QA REQUEST for my PR", pubkey=SELF_PUBKEY, created_at=10)
NOTICE = dict(content="💾 Self-improvement review: Skill 'x' patched", pubkey=AGENT_PUBKEY, root="own-root",
              agent=True, created_at=11)


def _capturing(extra=None):
    a = _make_adapter(extra)
    a._dispatched = []

    async def capture(**kwargs):
        a._dispatched.append(kwargs)

    a._dispatch_message = capture
    a._message_handler = AsyncMock()
    a._channel_state[CHANNEL] = a._new_channel_state("group")
    return a


async def _poll(adapter, *events):
    cli = _ScriptedCli()
    cli.script("messages", "get", [OWN_ROOT, *events])
    adapter._run_cli = cli
    await adapter._poll_channel(CHANNEL)
    return {d["message_id"] for d in adapter._dispatched}


class TestAgentAuthor:
    def test_owner_attested_post_is_an_agent(self):
        assert _make_adapter()._is_bot_author(AGENT_PUBKEY, _ev("n", **NOTICE)) is True

    def test_human_post_is_not_an_agent(self):
        assert _make_adapter()._is_bot_author(OTHER_PUBKEY, _ev("h", content="hi", root="own-root")) is False

    def test_bot_users_entry_is_an_agent_without_an_auth_tag(self):
        a = _make_adapter({"bot_users": [AGENT_PUBKEY]})
        assert a._is_bot_author(AGENT_PUBKEY, _ev("b", content="status", pubkey=AGENT_PUBKEY)) is True


@pytest.mark.asyncio
class TestAllowBots:
    async def test_default_all_keeps_upstream_behaviour(self):
        got = await _poll(_capturing(), _ev("n", **NOTICE))
        assert got == {"n"}

    async def test_mentions_drops_an_unmentioned_agent_reply_in_our_own_thread(self):
        got = await _poll(_capturing({"allow_bots": "mentions"}), _ev("n", **NOTICE))
        assert got == set()

    async def test_mentions_admits_an_agent_post_p_tagged_to_us(self):
        a = _capturing({"allow_bots": "mentions"})
        hop = _ev("hop", content="QA PASSED", pubkey=AGENT_PUBKEY, root="own-root", p=[SELF_PUBKEY], agent=True,
                  created_at=11)
        assert await _poll(a, hop) == {"hop"}

    async def test_mentions_admits_an_agent_post_naming_us(self):
        a = _capturing({"allow_bots": "mentions"})
        hop = _ev("hop", content="@Chip please re-run", pubkey=AGENT_PUBKEY, root="own-root", agent=True,
                  created_at=11)
        assert await _poll(a, hop) == {"hop"}

    async def test_mentions_leaves_human_replies_alone(self):
        a = _capturing({"allow_bots": "mentions"})
        got = await _poll(a, _ev("h", content="any update?", root="own-root", created_at=11))
        assert got == {"h"}

    async def test_none_drops_even_a_mentioning_agent_post(self):
        a = _capturing({"allow_bots": "none"})
        hop = _ev("hop", content="QA PASSED", pubkey=AGENT_PUBKEY, root="own-root", p=[SELF_PUBKEY], agent=True,
                  created_at=11)
        assert await _poll(a, hop) == set()

    async def test_env_var_is_read(self, monkeypatch):
        monkeypatch.setenv("BUZZ_ALLOW_BOTS", "mentions")
        assert _make_adapter()._allow_bots == "mentions"

    async def test_unknown_value_keeps_upstream_behaviour(self):
        assert _make_adapter({"allow_bots": "sometimes"})._allow_bots == "all"


@pytest.mark.asyncio
async def test_a_dropped_agent_post_never_reaches_a_busy_session():
    """The drop happens before ``handle_message``, so the base adapter's busy-session queue never sees it."""
    a = _make_adapter({"allow_bots": "mentions"})
    a._channel_state[CHANNEL] = a._new_channel_state("group")
    a.handle_message = AsyncMock()
    a._message_handler = AsyncMock()
    cli = _ScriptedCli()
    cli.script("messages", "get", [OWN_ROOT, _ev("n", **NOTICE)])
    a._run_cli = cli
    await a._poll_channel(CHANNEL)
    a.handle_message.assert_not_called()


@pytest.mark.asyncio
async def test_addressed_agent_hops_keep_waking_past_the_loop_guard_hop_cap():
    """Six p-tagged hops from one agent in one channel, with no human post in between, all reach
    handle_message as non-bot sources. The real chain rules under default settings then admit every
    one; had they been marked is_bot, the default max_hops=4 would have stopped the fifth."""
    a = _make_adapter({"allow_bots": "mentions"})
    a._channel_state[CHANNEL] = a._new_channel_state("group")
    a.handle_message = AsyncMock()
    a._message_handler = AsyncMock()
    a._localize_inbound_media = AsyncMock(side_effect=lambda text, *_a, **_k: (text, [], [], None))
    a.send_reaction = AsyncMock()
    hops = [_ev(f"hop{i}", content=f"hop {i}: please look", pubkey=AGENT_PUBKEY, root="own-root",
                p=[SELF_PUBKEY], agent=True, created_at=11 + i) for i in range(6)]
    cli = _ScriptedCli()
    cli.script("messages", "get", [OWN_ROOT, *hops])
    a._run_cli = cli
    await a._poll_channel(CHANNEL)
    sources = [call.args[0].source for call in a.handle_message.call_args_list]
    assert len(sources) == 6
    assert not any(src.is_bot for src in sources)

    defaults = BotLoopGuardSettings()
    guard = BotLoopGuard(settings=lambda: defaults, clock=lambda: 1000.0)
    conv = ("profile", "buzz", CHANNEL)
    assert all(guard.chain_admit(conv, s.user_id, f"hop {i}", is_bot=s.is_bot)[0] for i, s in enumerate(sources))
    marked = BotLoopGuard(settings=lambda: defaults, clock=lambda: 1000.0)
    verdicts = [marked.chain_admit(conv, AGENT_PUBKEY, f"hop {i}", is_bot=True) for i in range(6)]
    assert verdicts[4] == (False, "max_hops")
