# Testing Twyn

What is tested, where, and what is known to be broken. Written before the cluster work
(steps 1 to 7 of the platform track) so those changes start from a tested base.

## The suites

| Suite | Run | Covers |
|---|---|---|
| API and services | `cd apps/api && pytest` | Every route's access rule, the decision gate's full truth table, the Promotion Service, stores, live feed, workers |
| Twin | same command, `tests/test_kube_*.py` | The four fix actions, dry-runs, health, fidelity inputs, resync and the cluster reader, on an in-memory Kubernetes API built on the real client's models (`tests/kube_fakes.py`) |
| Infrastructure | `pytest infra/tests` from the root | Labels, ports and limits in the manifests, what the isolation policies allow, and the scripts run against stub commands |
| Dashboard logic | `cd apps/web && npm test` | Pipeline states, live-feed text, cluster console, API client |
| Dashboard in a browser | `cd apps/web && npm run e2e` | Every page for every role, a phone screen, sessions, approvals, rollback, policy, audit |
| Real clusters | `twin-e2e` job in CI | Isolation, what each Twyn account may do, a real dry-run, a verified fix that repairs production, and a bad fix that is rolled back automatically, on two kind clusters |

Six test files guard the interfaces the next steps build on:

- `tests/test_kube_actions.py` covers `apply_action()`, which the twin and production share.
- `tests/test_production_applier.py` covers what the production applier does, undoes and refuses.
- `tests/test_least_privilege.py` runs the real code against fakes that enforce `infra/k8s/rbac`.
  A new Kubernetes call fails here until its account is granted it, and an unused grant fails too.
- `tests/test_promotion_watch.py` covers what happens after a fix: recovered, or rolled back. It
  runs two-minute watches on a simulated clock.
- `tests/test_agent_bom.py` covers the signed Agent-BOM, the hash chain and `twyn-verify`.
- `tests/trials/test_tamper_trials.py` measures how often `twyn-verify` notices each of 8 kinds of
  tampering. The recorded run is [`docs/evidence/tamper-trials.json`](../evidence/tamper-trials.json);
  the test file says how to repeat it.
- `tests/test_gate_to_production.py` covers what a `ProductionApplier` can rely on: it is called
  once, after the audit entry is written and while the deployment is locked, and a failure
  leaves the right records behind.

A new endpoint fails `tests/test_access_matrix.py` until its access rule is added there.

## Known gaps

None on record. The nine found in review are fixed; `tests/test_closed_gaps.py` and the pipeline
tests in `apps/web/tests/logic.test.ts` guard them.

To record a new one, write a test of the behaviour you want and mark it
`@pytest.mark.xfail(strict=True)` (`it.fails` in Vitest). The fix then turns the suite red until
the marker is removed.

## Secrets

GitGuardian scans **every commit** of a pull request, not just the final code. Removing a flagged
string in a later commit therefore does not turn the check green, so it pays to catch it before
committing.

**In tests**, never write something that looks like a password next to a password function. Make
it up at run time: `uuid.uuid4().hex` in Python, `crypto.randomUUID()` in TypeScript.

**Before committing**, run the same scan locally. Once per clone (needs a free GitGuardian account):

```bash
pip install pre-commit ggshield
ggshield auth login
pre-commit install
```

**When the check fails:**

| It found | Do this |
|---|---|
| A real secret | Revoke it at the provider first; this repository is public, so treat it as leaked. Then remove it from the code |
| A made-up value | On the pull request open the GitGuardian check and choose "Skip: test credential" or "Skip: false positive". That also marks the incident on the dashboard |

Don't rewrite history or turn the check off to get past a made-up value.

## Not covered

- `oom` and `cpu` faults on real clusters (step 4 of the platform plan).
- A twin whose Prometheus is down looks the same as one with no errors, because the error-rate
  query returns nothing in both cases. Dry-runs then judge health from the pods alone.
- The `standard` and `stress` load profiles run only against a deployed environment; CI runs
  the `smoke` profile on two local replicas (see docs/ops/control-plane.md#load-testing).
