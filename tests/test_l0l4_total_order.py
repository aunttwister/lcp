"""The L0–L4 TOTAL-ORDER guarantee — the "no ties, no hidden state" contract.

`tests/test_m4_l0_l4_invariants.py` encodes the five operator invariants. This
module adds the *strictness* proof those invariants rely on but do not state
directly:

  * the L3 sort key (`_l3_sort_key`) is INJECTIVE over the steps a decision
    emits — every emitted row gets a strictly distinct key, so no pair is ever
    decided by Python's stable sort (i.e. by ingress order or dict-iteration
    order);
  * the key is a PURE FUNCTION of declared inputs — a second router with the
    same inputs produces byte-identical keys (no class-level cache, no clock,
    no RNG);
  * the winner is exactly the argmin of the key over the target group;
  * permuting the input pool (with the static chain_index frozen) cannot move
    the winner.

Each test fails on regression: drop the final tiebreak, flip a key sign, or
reintroduce input-order dependence and the corresponding assertion trips.
"""
import os
import tempfile

import pytest

from src.api.models import Base, get_engine
from src.api.router import CapabilityRouter, logical_model_name


@pytest.fixture
def registry_db():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    engine = get_engine(path)
    Base.metadata.create_all(engine)
    engine.dispose()
    from src.api.seed_capabilities import seed_model_registry
    seed_model_registry(path)
    yield path
    for ext in ("", "-wal", "-shm"):
        try:
            os.unlink(path + ext)
        except FileNotFoundError:
            pass


def mk_router(db, monkeypatch, *, qualities=None, drained=(), bias=None):
    """A router with every non-declared input pinned: healthy, funded (except
    `drained`), and a fixed quality per logical model."""
    r = CapabilityRouter(enabled=True, db_path=db)
    monkeypatch.setattr(r, "_provider_health_rank", lambda *a, **k: 0)
    monkeypatch.setattr(r, "_provider_credit_status",
                        lambda p: "drained" if p in drained else "funded")
    if qualities is not None:
        monkeypatch.setattr(
            r, "get_model_score",
            lambda model, task, provider=None: qualities.get(model, 0.5))
    return r


def capture_keys(router):
    """Spy on the instance's `_l3_sort_key`: return a list that the builder
    appends each assigned key to (Python calls a sort key function once per
    element, so the list holds exactly the keys the ranking used)."""
    seen = []
    orig = router._l3_sort_key

    def spy(step, task, pref, profile, config, bias, chain_index):
        key = orig(step, task, pref, profile, config, bias, chain_index)
        seen.append(key)
        return key

    router._l3_sort_key = spy
    return seen


def chain_index_of(chain):
    idx = {}
    for i, s in enumerate(chain):
        idx.setdefault((s.get("provider"), s.get("model")), i)
    return idx


# ── no ties: the key is injective over emitted steps ──────────────────────────

def test_l3_key_is_injective_over_distinct_steps(registry_db, monkeypatch):
    """With everything else tied (equal quality, equal balance, zero cost
    bias), the last tiebreak must keep every emitted row on a distinct key —
    the order is then a genuine total order, not a stable-sort accident."""
    steps = [{"provider": f"prov{i}", "model": f"m{i}"} for i in range(6)]
    r = mk_router(registry_db, monkeypatch, qualities={f"m{i}": 0.5 for i in range(6)})
    seen = capture_keys(r)
    out = r._build_chain_for_model(list(steps), "m3", task="coding",
                                   bias=0.0, chain_index=chain_index_of(steps))
    assert len(out) == len(steps)
    assert len(seen) == len(steps)
    assert len(set(seen)) == len(seen), f"tie in the L3 key: {seen}"


def test_l3_key_is_strictly_total_for_duplicate_steps(registry_db, monkeypatch):
    """A DUPLICATED identical step (same provider+model twice in the chain) must
    still get a distinct key — otherwise its order falls to ingress order. This
    is the case the pre-tiebreak code got wrong (both rows compared equal)."""
    chain = [{"provider": "tgt", "model": "mt"},
             {"provider": "cc", "model": "m2"},
             {"provider": "cc", "model": "m2"},   # duplicate fallback
             {"provider": "dd", "model": "m3"}]
    r = mk_router(registry_db, monkeypatch, qualities={"mt": 0.5})
    seen = capture_keys(r)
    out = r._build_chain_for_model(list(chain), "mt", task="coding",
                                   bias=0.0, chain_index=chain_index_of(chain))
    assert [(s["provider"], s["model"]) for s in out] == \
        [("tgt", "mt"), ("cc", "m2"), ("cc", "m2"), ("dd", "m3")]
    assert len(set(seen)) == len(seen), f"duplicate steps share a key: {seen}"


def test_l3_key_is_a_pure_function_of_declared_inputs(registry_db, monkeypatch):
    """Two independent routers, identical declared inputs -> identical key. Any
    class-level cache / clock / RNG in the ranking would show up here."""
    steps = [{"provider": f"prov{i}", "model": f"m{i}"} for i in range(4)]
    cidx = chain_index_of(steps)
    keys = []
    for _ in range(2):
        r = mk_router(registry_db, monkeypatch,
                      qualities={f"m{i}": 0.5 + 0.01 * i for i in range(4)})
        seen = capture_keys(r)
        r._build_chain_for_model(list(steps), "m2", task="coding",
                                 bias=0.15, chain_index=cidx)
        keys.append(seen)
    assert keys[0] == keys[1]


# ── the winner is the argmin of the key over the target group ─────────────────

def test_winner_is_the_argmin_of_the_key(registry_db, monkeypatch):
    """The head of the built chain is exactly the target-group step with the
    smallest key — the documented key order, applied."""
    pool = [{"provider": f"p{i}", "model": f"mm{i}"} for i in range(4)]
    cidx = chain_index_of(pool)
    r = mk_router(registry_db, monkeypatch,
                  qualities={"mm2": 0.9, "mm0": 0.5, "mm1": 0.5, "mm3": 0.5})
    out = r._build_chain_for_model(list(pool), "mm2", task="coding",
                                   bias=0.0, chain_index=cidx)
    # mm2 has the highest quality -> smallest -(quality) -> it must lead.
    assert out[0] == {"provider": "p2", "model": "mm2"}


def test_permuting_the_pool_never_moves_the_winner(registry_db, monkeypatch):
    """Freeze the static chain_index (as select_step does before filtering),
    then shuffle the pool: the emitted order is byte-identical."""
    pool = [{"provider": f"p{i}", "model": f"mm{i}"} for i in range(5)]
    cidx = chain_index_of(pool)
    rng = __import__("random").Random(4242)
    baseline = None
    for _ in range(8):
        perm = pool[:]
        rng.shuffle(perm)
        r = mk_router(registry_db, monkeypatch,
                      qualities={f"mm{i}": 0.5 for i in range(5)})
        out = r._build_chain_for_model(list(perm), "mm1", task="coding",
                                       bias=0.0, chain_index=cidx)
        got = [(s["provider"], s["model"]) for s in out]
        baseline = baseline or got
        assert got == baseline, "input order moved the winner"


# ── the documented key order, component by component ──────────────────────────

def test_documented_key_order_and_balance_sign(registry_db, monkeypatch):
    """The key is (role_rank, -quality, -headroom, bias*cost, chain_index) and
    the balance term is NEGATED (funded outranks drained). The negative control
    at the bottom proves the sign is load-bearing (invariant 5)."""
    steps = [{"provider": "drained_p", "model": "md"},
             {"provider": "funded_p", "model": "md"}]
    cidx = chain_index_of(steps)
    r = mk_router(registry_db, monkeypatch, drained={"drained_p"},
                  qualities={"md": 0.5})
    keys = {}
    for s in steps:
        keys[s["provider"]] = r._l3_sort_key(s, "coding", None, None, None, 0.0,
                                             cidx[(s["provider"], s["model"])])
    for k in keys.values():
        assert len(k) == 5 and isinstance(k[0], tuple) and len(k[0]) == 3
    # funded has headroom 1 -> -1 ; drained has headroom 0 -> 0 ; funded < drained
    assert keys["funded_p"] < keys["drained_p"]
    # negative control: neutralize the balance term -> chain order alone decides
    monkeypatch.setattr(r, "_balance_headroom", lambda p: 1)
    k_funded = r._l3_sort_key(steps[1], "coding", None, None, None, 0.0, cidx[("funded_p", "md")])
    k_drained = r._l3_sort_key(steps[0], "coding", None, None, None, 0.0, cidx[("drained_p", "md")])
    assert k_drained < k_funded, "balance term is decorative — sign not load-bearing"
