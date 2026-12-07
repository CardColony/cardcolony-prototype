import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.api.wb_exec import bridge, cc_client, config, quota_policy, quota_slots, quota_state, registry
from src.api.wb_exec.config import Candidate, Executor, WbExecConfig


@pytest.fixture
def keys(monkeypatch):
    for alias in ("FAKE_A", "FAKE_B", "FAKE_C", "FAKE_D"):
        monkeypatch.setenv(alias, f"fixture-{alias}")
    return ("FAKE_A", "FAKE_B", "FAKE_C", "FAKE_D")


def test_recovery_request_is_exclusive_across_runner_connections(monkeypatch, keys):
    now = 10_000.0
    monkeypatch.setattr(quota_slots, "time", SimpleNamespace(time=lambda: now))
    available = quota_slots.credentials(keys[:1])
    lease, _ = quota_slots.claim("cc", available, "model", set())
    quota_slots.report(lease, "rate_limit", now + 20)
    quota_slots._set_lease(lease, 0)
    assert quota_slots.availability("cc", available, "model") == "waiting"
    now += 21
    with ThreadPoolExecutor(max_workers=4) as callers:
        results = list(callers.map(
            lambda _: quota_slots.claim("cc", available, "model", set()), range(4)))
    winners = [result for result, _ in results if result is not None]
    assert len(winners) == 1
    quota_slots.confirm(winners[0])
    quota_slots._set_lease(winners[0], 0)
    assert quota_slots.availability("cc", available, "model") == "ready"


def test_shared_account_limits_are_shared_but_credentials_have_separate_auth(keys):
    available = quota_slots.credentials(keys[:2], dict.fromkeys(keys[:2], "shared"))
    lease, _ = quota_slots.claim("cc", available, "one", set())
    assert quota_slots.claim("cc", available, "two", set()) == (None, True)
    quota_slots.report(lease, "auth")
    quota_slots._set_lease(lease, 0)
    other, _ = quota_slots.claim("cc", available, "two", set())
    assert other.credential.alias == keys[1]
    quota_slots.report(other, "quota", account_wide=True)
    quota_slots._set_lease(other, 0)
    assert quota_slots.availability("cc", available, "three") == "cooldown"


def test_reported_charge_blocks_the_involved_key_and_model(keys):
    available = quota_slots.credentials(keys[:2])
    lease, _ = quota_slots.claim("cc", available, "free", set())
    quota_slots.report(lease, "unexpected_charge")
    quota_slots._set_lease(lease, 0)
    assert quota_slots.availability("cc", available[:1], "free") == "unavailable"
    assert quota_slots.availability("cc", available, "free") == "ready"
    assert quota_slots.availability("cc", available[:1], "other") == "ready"
    assert quota_policy.billing_usage({"providerData": {"rawUsage": {"credit": 0.15}}}) == {"credit": 0.15}


@pytest.mark.asyncio
@pytest.mark.parametrize("with_tools", [False, True])
async def test_serial_command_code_keeps_account_after_quota_refusal(keys, monkeypatch, with_tools):
    cand = Candidate("wb-cc", "free-model", 0)
    executor = Executor("wb-cc", "CC", "", "", "", cc_cli_entry="fake")
    cfg = WbExecConfig(quota_routing=True, candidates=(cand,), executors=(executor,))
    quota_state.write_state({}, extra={"free_models": {"wb-cc": [cand.model]}})
    available = quota_slots.credentials(keys[:2])
    attempted = []
    sem = asyncio.Semaphore(1)

    async def call(*_, credential_alias, **__):
        attempted.append(credential_alias)
        if credential_alias == keys[0]:
            return {"ok": False, "kind": "insufficient_credits", "rc": 10,
                    "tools": [{"id": "existing"}] if with_tools else [], "usage": {}}
        return {"ok": True, "text": "ok", "usage": {"credit": 0}}

    reg = SimpleNamespace(credentials_for=lambda _: available,
                          cc_runner=lambda _: SimpleNamespace(run=call), cc_sem=lambda _: sem)
    state = SimpleNamespace(work_id="work_001", card_id="card_001", rounds=1)
    ex = bridge._Exec(state, cfg, None)

    async def task(*_):
        return "isolated"

    monkeypatch.setattr(bridge, "get_registry", lambda: reg)
    monkeypatch.setattr(bridge, "_build_task_text", task)
    monkeypatch.setattr(bridge, "_emit", lambda *_: None)
    expected = "核对原会话" if with_tools else "额度不足"
    with pytest.raises(bridge._RouteStopped, match=expected):
        await bridge._run_selected(state, cfg, ex, cand, ".")
    assert attempted == [keys[0]]
    assert not quota_state.is_exhausted(cand.executor, cand.model)


@pytest.mark.asyncio
async def test_eight_key_slots_can_run_and_ninth_waits(keys, monkeypatch):
    cc = Candidate("cc", "cc-free", 0)
    oc = Candidate("oc", "oc-free", 0)
    paid = Candidate("paid", "paid", 0)
    cfg = WbExecConfig(quota_routing=True, candidates=(cc, oc, paid), paid_fallbacks=("paid:paid",))
    quota_state.write_state({}, extra={"free_models": {"cc": [cc.model], "oc": [oc.model]}})
    available = quota_slots.credentials(keys)
    reg = SimpleNamespace(credentials_for=lambda executor: available if executor != "paid" else None,
                          model_unavailable=lambda *_: False)
    all_started = asyncio.Event()
    release = asyncio.Event()
    queued = asyncio.Event()
    started = set()
    reservations = []

    async def run(_, cfg, ex, cand, cwd, reg):
        await bridge._authorize_send(ex, cand)
        started.add((cand.executor, ex.credential_alias))
        if len(started) == 8:
            all_started.set()
        await release.wait()

    async def reserve(executor, *_):
        reservations.append(executor)
        return True

    def emit(_, kind, data):
        if kind == "wb_exec_queued":
            queued.set()

    reg.try_reserve = reserve
    monkeypatch.setattr(bridge, "get_registry", lambda: reg)
    monkeypatch.setattr(bridge, "_emit", emit)
    state = SimpleNamespace(work_id="work_001", card_id="card_001")
    tasks = [asyncio.create_task(bridge._run_keyed(
        run, state, cfg, bridge._Exec(state, cfg, None), cand, ".", reg))
        for cand in (cc, oc) for _ in keys]
    ninth = None
    try:
        await asyncio.wait_for(all_started.wait(), 4)
        ninth = asyncio.create_task(bridge._select_candidate(cfg, state, "."))
        await asyncio.wait_for(queued.wait(), 2)
        assert not ninth.done() and reservations == []
        assert started == {(cand.executor, key) for cand in (cc, oc) for key in keys}
        release.set()
        await asyncio.gather(*tasks)
        selected, _ = await asyncio.wait_for(ninth, 3)
        assert selected == cc and reservations == ["cc"]
    finally:
        release.set()
        if ninth and not ninth.done():
            ninth.cancel()
            await asyncio.gather(ninth, return_exceptions=True)
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_command_code_child_uses_canonical_env_for_selected_key(keys, monkeypatch, tmp_path):
    captured = []

    async def spawn(*args, env, **kwargs):
        captured.append(env["COMMAND_CODE_API_KEY"])
        raise RuntimeError("isolated child interception")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    runner = cc_client.CcRunner("fake", api_key_envs=keys)
    for alias in keys:
        await runner.run("isolated", str(tmp_path), credential_alias=alias)
    assert captured == [f"fixture-{key}" for key in keys]


@pytest.mark.asyncio
async def test_free_busy_waits_before_any_paid_reservation(monkeypatch):
    metered = Candidate("cn", "paid", 0, priority=1)
    zero = Candidate("oc", "free", 0, priority=2)
    cfg = WbExecConfig(quota_routing=True, candidates=(metered, zero), paid_fallbacks=("cn:paid",))
    quota_state.write_state({}, extra={"free_models": {"oc": ["free"]}})
    reservations = []
    events = []
    idle = False

    async def reserve(executor, model, *_):
        reservations.append((executor, model))
        return executor == "cn" or idle

    async def wait(_):
        nonlocal idle
        idle = True

    reg = SimpleNamespace(model_unavailable=lambda *_: False, credentials_for=lambda _: None,
                          try_reserve=reserve)
    monkeypatch.setattr(bridge, "get_registry", lambda: reg)
    monkeypatch.setattr(bridge, "_emit", lambda _, kind, data: events.append((kind, data)))
    monkeypatch.setattr(bridge.asyncio, "sleep", wait)
    state = SimpleNamespace(work_id="work_001", card_id="card_001")
    selected, _ = await bridge._select_candidate(cfg, state, ".")
    assert selected == zero and reservations == [("oc", "free"), ("oc", "free")]
    assert events[0][0] == "wb_exec_queued"


@pytest.mark.asyncio
async def test_paid_dispatch_rechecks_recovered_free_model_and_enforces_once(monkeypatch):
    zero = Candidate("oc", "free", 0)
    metered = Candidate("cn", "paid", 0)
    cfg = WbExecConfig(quota_routing=True, candidates=(zero, metered), paid_fallbacks=("cn:paid",))
    quota_state.write_state({}, extra={"free_models": {"oc": ["free"]}})
    unavailable = False
    reg = SimpleNamespace(model_unavailable=lambda *_: unavailable, credentials_for=lambda _: None)
    monkeypatch.setattr(bridge, "get_registry", lambda: reg)
    monkeypatch.setattr(bridge, "_emit", lambda *_: None)
    state = SimpleNamespace(work_id="work_001", card_id="card_001")
    ex = bridge._Exec(state, cfg, None)
    with pytest.raises(bridge._RouteChanged, match="免费档"):
        await bridge._authorize_send(ex, metered)
    assert ex.paid_attempts == 0
    unavailable = True
    await bridge._authorize_send(ex, metered)
    assert ex.paid_attempts == 1
    with pytest.raises(bridge._RouteStopped, match="付费发起额度"):
        await bridge._authorize_send(ex, metered)


def test_expired_promotion_requires_renewal_from_same_transport():
    cand = Candidate("wb-intl", "promo", 0)
    cfg = WbExecConfig(quota_routing=True, candidates=(cand,))
    now = datetime.now(timezone.utc)
    report = {"source": "wsl_acp_new_account",
              "free_promotions": [{"modelIds": ["promo"], "validFrom": (now - timedelta(days=1)).isoformat(),
                                   "validUntil": (now + timedelta(seconds=30)).isoformat()}]}
    extra = {"free_models": {"wb-intl": ["promo"]}, "reports": {"wb-intl": report}}
    quota_state.write_state({}, extra=extra)
    assert quota_policy.price(cfg, cand) == "free"
    report["free_promotions"][0]["validUntil"] = (now - timedelta(seconds=1)).isoformat()
    quota_state.write_state({}, extra=extra)
    assert quota_policy.price(cfg, cand) == "unknown"


def test_managed_quota_check_keeps_key_pool_evidence_without_trial_calls(monkeypatch):
    from scripts import check_exec_quota as check

    known = {"wb-oc": ["zen-free"], "wb-cc": ["cc-free"]}
    reports = {
        "wb-oc": {"models": {"zen-free": {"kind": "ok"}}},
        "wb-intl": {"source": "wsl_acp_new_account", "free_models": ["intl-free"]},
    }
    hold = {"kind": "free_tier_limit", "manual": True, "reason": "operator"}
    quota_state.write_state({"wb-oc:zen-free": hold}, extra={"reports": reports, "free_models": known})
    monkeypatch.setattr(check, "probe_workbuddy", lambda *_: {"free_models": ["desktop"]})
    monkeypatch.setattr(check, "probe_spend", lambda *_: {})
    monkeypatch.setattr(config, "load", lambda: WbExecConfig(quota_routing=True))

    def unexpected_trial():
        pytest.fail("managed quota check started an external model trial")

    for probe in ("probe_opencode", "probe_command_code", "probe_devin"):
        monkeypatch.setattr(check, probe, unexpected_trial)

    assert check.main() == 0
    snapshot = quota_state.load()
    assert {tag: snapshot["free_models"][tag] for tag in known} == known
    assert snapshot["free_models"]["wb-intl"] == ["intl-free"]
    assert snapshot["exhausted"]["wb-oc:zen-free"] == hold
    quota_state.mark_exhausted("wb-oc", "zen-free", "later automatic check")
    assert quota_state.exhausted_map()["wb-oc:zen-free"] == hold


def test_empty_free_snapshot_is_not_cost_evidence():
    quota_state.write_state({}, extra={"free_models": {"wb-cn": [], "wb-cc": []}})
    assert not quota_policy.has_cost_evidence()


@pytest.mark.asyncio
async def test_opencode_reserves_before_open_and_refills_missing_key(keys, monkeypatch):
    ex = Executor("oc", "OC", "", "", "", oc_serve_exe="fake", oc_pool_size=2,
                  oc_use_builtin_provider=True, oc_api_key_envs=keys[:2])
    cfg = WbExecConfig(executors=(ex,))
    monkeypatch.setattr(registry, "load_config", lambda: cfg)
    reg = registry.ExecutorRegistry()
    servers = []
    opened = []
    both = asyncio.Event()

    async def spawn(*_, env_extra, **__):
        server = SimpleNamespace(
            live=True, busy_session="", base_url=f"fake-{len(servers)}",
            key=env_extra["OPENCODE_API_KEY"])
        server.alive = lambda: server.live
        servers.append(server)
        return server

    class Client:
        def __init__(self, url):
            self.url = url

        async def create_session(self, *_args, **_kwargs):
            opened.append(self.url)
            if len(opened) == 2:
                both.set()
            await both.wait()
            return self.url

    monkeypatch.setattr(registry.oc_pool, "start_oc_server", spawn)
    monkeypatch.setattr(registry.oc_client, "OcClient", Client)
    result = await asyncio.wait_for(asyncio.gather(reg._acquire_oc("oc", "."),
                                                    reg._acquire_oc("oc", ".")), 2)
    assert len({g.base_url for g in result}) == 2
    servers[0].live = False
    pool = await reg._oc_servers(ex, ".")
    assert [s.key for s in pool] == [f"fixture-{keys[1]}", f"fixture-{keys[0]}"]
