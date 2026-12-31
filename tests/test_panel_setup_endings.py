"""Exercise setup with the string coercion used by native DOM mutation methods."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_v066_panel_ui import BROWSER, STATIC


class FirstTaskDispatch(unittest.TestCase):
    def setUp(self):
        from oksoko.adapters.fake import FakeAdapter, FakeScriptStep
        from oksoko.adapters.registry import AdapterRegistry
        from oksoko.config import resolve_paths
        from oksoko.core import OksokoEngine
        from oksoko.web import PanelJobs, Submission

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"OKSOKO_MANAGED": "", "OKSOKO_MANAGED_ROLE": ""}))
        self.path = root / "project"
        self.path.mkdir()
        self.one = FakeAdapter("one", script=[FakeScriptStep(returncode=1, stderr="429 quota exceeded")])
        self.two = FakeAdapter("two")
        self.paths = resolve_paths(root / "state")
        self.registry = AdapterRegistry([self.one, self.two], opt_in_approved=True)
        from oksoko.billing import BillingEvidence
        self.synthetic_billing = BillingEvidence(
            mode="subscription", provenance="synthetic verified account",
            account="a" * 64, account_evidence="b" * 64,
        )
        self.enterContext(patch.object(self.registry, "billing_evidence", return_value=self.synthetic_billing))
        self.jobs = object.__new__(PanelJobs)
        self.jobs.engine = self.engine = OksokoEngine(paths=self.paths, registry=self.registry)
        project = self.engine.init_project(self.path, allowed_providers=["one", "two"],
                                           auto_failover=False, auto_resume=True)
        self.registration = self.engine.registration_binding("one")
        self.account_binding = self.synthetic_billing.verified_account_binding(self.registry.get_profile("one"))
        self.assertIsNotNone(self.account_binding)
        self.job = Submission("first", project.project_id, "inspect", "one", first_task=True,
                              first_registration=self.registration, first_account_binding=self.account_binding)

    def test_policy_changes_after_panel_check(self):
        from unittest.mock import patch
        original = self.engine.run_managed_task

        def changed(**kwargs):
            self.engine.update_project_config(self.path, auto_failover=True)
            return original(**kwargs)

        with patch.object(self.engine, "run_managed_task", changed):
            self.assertIsNone(self.jobs._dispatch(self.job))
        self.assertEqual(len(self.one.calls), 1)
        self.assertFalse(self.two.calls)

    def test_paused_first_task_cannot_switch_after_restart(self):
        from oksoko.core import OksokoEngine
        from oksoko.models import TaskStatus
        self.assertIsNone(self.jobs._dispatch(self.job))
        task = self.engine.store.find_task_by_idempotency_key(self.job.project_id, "first")
        self.assertEqual(task.status, TaskStatus.PAUSED_QUOTA)
        engine = OksokoEngine(paths=self.paths, registry=self.registry)
        engine.update_project_config(self.path, auto_failover=True)
        from oksoko.billing import BillingEvidence
        other_account = BillingEvidence(
            mode="subscription", provenance="synthetic verified account",
            account="synthetic-account-two", account_evidence="synthetic-account-two-evidence",
        )
        self.registry.billing_evidence.return_value = other_account
        engine.recover_quota("one", confirmed=True)
        engine.resume_project(self.path, triggered_by_auto=True, force=True)
        self.assertEqual(len(self.one.calls), 1, "a different verified account must not resume the queued first task")
        engine.resume_project(self.path, preferred_provider="two", force=True)
        engine.resume_project(self.path, triggered_by_auto=True, force=True)
        self.assertFalse(self.two.calls)

    def test_direct_first_command_probes_and_resumes_only_selected_profile(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch
        from oksoko.cli import main
        from oksoko.core import OksokoEngine, PolicyViolationError
        from oksoko.models import PermissionScope, TaskStatus

        self.engine.update_project_config(self.path, auto_failover=True)
        args = ["--project", str(self.path), "--json", "run", "--mode", "solo", "--scope", "read_only",
                "--agent", "one", "--first-task", "--idempotency-key", "direct",
                "--first-registration", self.engine.registration_binding("one"),
                "--first-account-binding", self.account_binding, "inspect"]
        with (patch.object(self.two, "discover", wraps=self.two.discover) as discover,
              patch.object(self.two, "probe_quota", wraps=self.two.probe_quota) as probe,
              redirect_stdout(StringIO())):
            main(args, engine=self.engine)
            task = self.engine.store.find_task_by_idempotency_key(self.job.project_id, "direct")
            self.assertEqual(task.status, TaskStatus.PAUSED_QUOTA)
            engine = OksokoEngine(paths=self.paths, registry=self.registry)
            engine.recover_quota("one", confirmed=True)
            with patch.object(engine, "registration_binding", return_value="changed"):
                self.assertEqual(engine.resume_project(self.path, force=True), [])
            with self.assertRaises(PolicyViolationError):
                engine.run_managed_task(project_path=self.path, director_provider="two",
                                        prompt="inspect", idempotency_key="direct", mode=task.mode)
            outcome, = engine.resume_project(self.path, triggered_by_auto=True, force=True)
            self.assertEqual(outcome.task.status, TaskStatus.SUCCEEDED)
            self.assertEqual(main(args, engine=engine), 0)
            discover.assert_not_called()
            probe.assert_not_called()
        self.assertFalse(self.two.calls)
        self.assertEqual([call.permission_scope for call in self.one.calls], [PermissionScope.READ_ONLY] * 2)

    def test_first_task_cannot_request_write_access_or_reuse_a_stale_registration(self):
        from oksoko.core import PolicyViolationError
        from oksoko.models import Mode, PermissionScope

        registration = self.engine.registration_binding("one")
        for scope, binding in [(PermissionScope.WORKSPACE_WRITE, registration),
                               (PermissionScope.READ_ONLY, "stale")]:
            with self.subTest(scope=scope), self.assertRaises(PolicyViolationError):
                self.engine.run_managed_task(project_path=self.path, director_provider="one",
                                             prompt="inspect", mode=Mode.SOLO, permission_scope=scope,
                                             first_registration=binding, first_account_binding=self.account_binding,
                                             idempotency_key="first")
        with self.assertRaisesRegex(PolicyViolationError, "verified account binding"):
            self.engine.run_managed_task(project_path=self.path, director_provider="one", prompt="inspect",
                                         mode=Mode.SOLO, permission_scope=PermissionScope.READ_ONLY,
                                         first_registration=registration, idempotency_key="missing-account")
        self.assertFalse(self.one.calls or self.two.calls)

    def test_profile_only_and_absent_account_evidence_are_ineligible_for_first_task(self):
        from datetime import datetime, timezone
        from oksoko.billing import BillingEvidence
        from oksoko.config import update_global_config
        from oksoko.core import OksokoEngine, WorkerUnavailable
        from oksoko.models import Mode, PermissionScope, TaskStatus
        from oksoko.onboarding import OnboardingService, Verification
        from oksoko.web import Submission
        import time

        profile = self.registry.get_profile("one")
        agy_like = BillingEvidence(
            mode="unknown",
            summary="Antigravity reports a positive credit balance; profile acknowledgement required",
            provenance="agy /usage and /credits",
            account=None,
            account_evidence="c" * 64,
            profile_only=True,
        )
        grok_like = BillingEvidence(
            mode="unknown",
            summary="Profile acknowledgement required",
            provenance="Grok Build account probe",
            account="d" * 64,
            account_evidence="e" * 64,
            profile_only=True,
        )
        absent_account = BillingEvidence(
            mode="subscription",
            summary="No account identity",
            provenance="codex login status",
        )
        self.assertIsNotNone(agy_like.binding(profile))
        self.assertIsNone(agy_like.verified_account_binding(profile))
        self.assertIsNotNone(grok_like.binding(profile))
        self.assertIsNone(grok_like.verified_account_binding(profile))
        self.assertIsNone(absent_account.verified_account_binding(profile))

        # Even with a valid billing acknowledgement, profile_only must not yield a verified account binding
        # for first tasks, while normal (non-first) tasks remain usable on the acknowledged profile.
        ack_binding = agy_like.binding(profile)
        update_global_config(
            self.paths,
            lambda cfg: cfg.__class__(
                **{
                    **cfg.__dict__,
                    "billing_acks": {
                        "one": {
                            "binding": ack_binding,
                            "confirmed_at": datetime.now(timezone.utc).isoformat(),
                        }
                    },
                }
            ),
        )
        onboarding = OnboardingService(self.engine, None)
        digest = onboarding._profile_digest(profile)
        onboarding._verified = {
            "one": Verification(
                checked_at=time.monotonic(),
                profile_digest=digest,
                reason=None,
                evidence=agy_like,
                authenticated=True,
                installed=True,
            )
        }
        self.assertIsNone(onboarding.verified_account_binding("one"))
        onboarding._verified = {
            "one": Verification(
                checked_at=time.monotonic(),
                profile_digest=digest,
                reason=None,
                evidence=grok_like,
                authenticated=True,
                installed=True,
            )
        }
        self.assertIsNone(onboarding.verified_account_binding("one"))
        onboarding._verified = {
            "one": Verification(
                checked_at=time.monotonic(),
                profile_digest=digest,
                reason=None,
                evidence=self.synthetic_billing,
                authenticated=True,
                installed=True,
            )
        }
        self.assertEqual(onboarding.verified_account_binding("one"), self.account_binding)
        onboarding._save_verified_cache()
        reloaded = OnboardingService(self.engine, None)
        self.assertEqual(reloaded.verified_account_binding("one"), self.account_binding)

        # Launch refuses profile_only even if first_account_binding matches its opaque billing binding.
        self.registry.billing_evidence.return_value = agy_like
        with self.assertRaises(WorkerUnavailable):
            self.engine.run_managed_task(
                project_path=self.path, director_provider="one", prompt="inspect",
                mode=Mode.SOLO, permission_scope=PermissionScope.READ_ONLY,
                first_registration=self.registration, first_account_binding=ack_binding,
                idempotency_key="profile-only-first",
            )
        self.assertFalse(self.one.calls)

        # Normal non-first usage on the acknowledged profile_only profile remains intact.
        self.one.enqueue(self.one._queue.popleft())
        from oksoko.adapters.fake import FakeScriptStep
        self.one.enqueue(FakeScriptStep(returncode=0, stdout="ok"))
        self.one._queue.rotate(1)
        normal = self.engine.run_managed_task(
            project_path=self.path, director_provider="one", prompt="normal task",
            mode=Mode.SOLO, permission_scope=PermissionScope.READ_ONLY,
            idempotency_key="normal-profile-only",
        )
        self.assertEqual(normal.task.status, TaskStatus.SUCCEEDED)
        self.assertEqual(len(self.one.calls), 1)

        # Resume refuses a paused first task if account evidence downgrades to profile_only or absent.
        self.registry.billing_evidence.return_value = self.synthetic_billing
        self.assertIsNone(self.jobs._dispatch(self.job))
        self.assertEqual(len(self.one.calls), 2)
        engine = OksokoEngine(paths=self.paths, registry=self.registry)
        engine.recover_quota("one", confirmed=True)
        for ineligible in (agy_like, grok_like, absent_account):
            self.registry.billing_evidence.return_value = ineligible
            self.assertEqual(engine.resume_project(self.path, triggered_by_auto=True, force=True), [])
        self.assertEqual(len(self.one.calls), 2)

        # Queued first tasks missing registration are refused rather than recomputed from live state.
        missing_reg = Submission("missing-reg", self.job.project_id, "inspect", "one", first_task=True,
                                 first_account_binding=self.account_binding)
        self.assertEqual(self.jobs._dispatch(missing_reg), "error.project_policy")
        self.assertEqual(len(self.one.calls), 2)


class FirstTaskPolicy(unittest.TestCase):
    def test_rechecks_policy_only_for_setup(self):
        from unittest.mock import Mock
        from oksoko.web import PanelJobs, Submission
        jobs = object.__new__(PanelJobs)
        jobs.engine = Mock()
        project = jobs.engine.store.get_project.return_value
        project.canonical_path = "/project"
        project.allowed_providers = ["one", "two"]
        project.auto_failover = True
        job = Submission("id", "project", "prompt", "one", first_task=True)
        self.assertEqual(jobs._dispatch(job), "error.project_policy")
        jobs.engine.run_managed_task.assert_not_called()
        self.assertIsNone(jobs._dispatch(Submission("normal", "project", "prompt", "one")))
        jobs.engine.run_managed_task.assert_called_once()


@unittest.skipUnless(shutil.which("node"), "Node.js is required for panel tests")
class SetupEndings(unittest.TestCase):
    def browser(self, scenario):
        with tempfile.TemporaryDirectory() as directory:
            shutil.copytree(STATIC / "js", Path(directory) / "js")
            (Path(directory) / "package.json").write_text('{"type":"module"}', encoding="utf-8")
            result = subprocess.run(["node", "--input-type=module"], cwd=directory, text=True,
                                    capture_output=True, input=BROWSER + r"""
const append = Element.prototype.append;
Element.prototype.append = function(...items) {
  append.call(this, ...items.map(item => item instanceof Element ? item : String(item)));
};
const {showSetup} = await import("./js/components/setup-modal.js");
const {applyPreferences} = await import("./js/i18n.js");
const clean = node => assert.doesNotMatch(node.textContent, /false|null|undefined/);
const change = (node, value) => { node.value = value; node.fire("change"); };
applyPreferences({lang: "en"});
""" + scenario)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_both_destinations_and_offline_resume(self):
        self.browser(r"""
const agent = {id: "codex", kind: "codex", detected: true, routable: true};
const calls = [];
globalThis.fetch = async (path, options) => {
  calls.push(options.method);
  if (path === "/api/projects") return json({projects: [{id:"p", name:"P", writable:true, providers:["codex"]}]});
  if (path === "/api/agents/status?project_id=p") return json({agents: [agent]});
  assert.fail(path);
};
for (const lang of ["en", "tr"]) for (const index of [0, 1]) {
  applyPreferences({lang});
  const endings = new Set();
  for (const state of [0, 1, 2, 3]) {
    local.clear();
    const setup = {steps:{system:true, workspace:state === 2}, providers:[{...agent, ready:state > 0}]};
    let dialog = showSetup(context, setup, true);
    clean(dialog);
    const choice = dialog.querySelectorAll("input")[index];
    choice.checked = true;
    choice.fire("change");
    click(dialog, t("continue"));
    clean(dialog);
    click(dialog, state === 3 ? (lang === "en" ? "Stay offline" : "Çevrimdışı kal") : t("continue"));
    await flush();
    clean(dialog);
    endings.add(dialog.querySelector("section").textContent);
    if (state === 3) {
      dialog.close();
      dialog = showSetup(context, setup, true);
      click(dialog, lang === "en" ? "Resume setup" : "Kuruluma devam et");
      assert.equal(dialog.querySelector("select").value, "codex");
    } else if (index === 0) {
      assert.ok(dialog.querySelectorAll("a").some(a => a.href === "#/settings?tab=integrations"));
      assert.equal(dialog.querySelectorAll("textarea").length, 0);
    }
    dialog.close();
  }
  assert.equal(endings.size, 4);
}
assert.deepEqual(calls, Array(8).fill("GET"));
""")

    def test_client_task_requires_selected_access_without_queue(self):
        self.browser(r"""
const account = {id:"codex", ready:true, routable:true, registration:"a".repeat(64), account_binding:"b".repeat(64)};
const setup = {steps:{system:true, workspace:true}, providers:[account]};
local.set("oksoko.setup.choices", JSON.stringify({purposes:["client"], providerId:"codex", step:"summary"}));
for (const mode of ["skill_only","multi_project_readonly","multi_project_workflows"]) {
  for (const queue_running of [false, true]) {
    local.set("oksoko.connection", JSON.stringify({profile:"client", mode}));
    globalThis.fetch = async path => {
      if (path === "/api/projects") return json({projects:[{id:"p", name:"P", writable:true, providers:["codex"]}]});
      if (path === "/api/agents/status?project_id=p") return json({agents:[account]});
      assert.equal(path, "/api/integrations/clients");
      return json({queue_running, profiles:[{profile_id:"client", skills:[{status:"current"}],
        mcp:{status:"current",mode}}]});
    };
    const dialog = showSetup(context, setup, true);
    await flush();
    clean(dialog);
    assert.match(dialog.textContent, /Restart.*unverified/);
    assert.equal(!!dialog.querySelector("textarea"), mode === "skill_only" ||
      mode === "multi_project_workflows");
    const draft = dialog.querySelector("textarea");
    if (draft) {
      assert.match(draft.value, /run --mode solo --scope read_only --agent codex/);
      assert.doesNotMatch(draft.value, /work_submit|work submit|workspace_write/);
    }
    dialog.close();
  }
}
""")

    def test_client_task_pins_named_account_and_refuses_cross_account_failover(self):
        self.browser(r"""
const account = {id:"codex-work", ready:true, routable:true, registration:"a".repeat(64), account_binding:"b".repeat(64)};
const setup = {steps:{system:true, workspace:true}, providers:[account]};
local.set("oksoko.setup.choices", JSON.stringify({purposes:["client","panel"], providerId:account.id, step:"summary"}));
const mode = "multi_project_workflows";
local.set("oksoko.connection", JSON.stringify({profile:"claude", mode}));
for (const auto_failover of [false, true]) {
  globalThis.fetch = async path => {
    if (path === "/api/projects") return json({projects:[{id:"p", name:"P", writable:true, auto_failover,
      providers:["codex",account.id]}]});
    if (path === "/api/agents/status?project_id=p") return json({agents:[account]});
    assert.equal(path, "/api/integrations/clients");
    return json({queue_running:true, profiles:[{profile_id:"claude", skills:[{status:"current"}],
      mcp:{status:"current",mode}}]});
  };
  const dialog = showSetup(context, setup, true);
  await flush();
  const draft = dialog.querySelector("textarea");
  if (auto_failover) {
    assert.equal(!!draft, false);
    assert.doesNotMatch(dialog.textContent, /Run first read-only task/);
    assert.match(dialog.textContent, /Automatic failover/);
  } else {
    assert.match(draft.value, /--project "\$PROJECT" --json run --mode solo --scope read_only --agent codex-work /);
    assert.match(draft.value, /local CLI only/);
    assert.match(draft.value, /--first-task --idempotency-key first-[0-9a-f-]{36} /);
    assert.match(draft.value, /--first-registration a{64} /);
    assert.match(draft.value, /--first-account-binding b{64} /);
    dialog.close();
    const resumed = showSetup(context, setup, true);
    await flush();
    assert.equal(resumed.querySelector("textarea").value, draft.value);
    resumed.close();
    account.registration = "b".repeat(64);
    const replaced = showSetup(context, setup, true);
    await flush();
    const key = text => text.match(/--idempotency-key (\S+)/)[1];
    assert.notEqual(key(replaced.querySelector("textarea").value), key(draft.value));
    replaced.close();
    account.registration = "a".repeat(64);
    account.account_binding = "c".repeat(64);
    const newAccount = showSetup(context, setup, true);
    await flush();
    assert.notEqual(key(newAccount.querySelector("textarea").value), key(draft.value));
    assert.match(newAccount.querySelector("textarea").value, /--first-account-binding c{64} /);
    newAccount.close();
    account.account_binding = "b".repeat(64);
    const reconnected = showSetup(context, setup, true);
    await flush();
    assert.equal(key(reconnected.querySelector("textarea").value), key(draft.value));
    reconnected.close();
    assert.doesNotMatch(draft.value, /work_submit|work submit|workspace_write/);
  }
  dialog.close();
}
""")

    def test_stale_project_and_client_are_not_substituted(self):
        self.browser(r"""
const account = {id:"one", ready:true, routable:true, registration:"a".repeat(64), account_binding:"b".repeat(64)};
const setup = {steps:{system:true, workspace:true}, providers:[account]};
local.set("oksoko.setup.choices", JSON.stringify({purposes:["client","panel"], providerId:"one",
  projectId:"removed", step:"summary"}));
local.set("oksoko.connection", JSON.stringify({profile:"removed", mode:"skill_only"}));
globalThis.fetch = async path => {
  if (path === "/api/projects") return json({projects:[{id:"p", name:"P", writable:true, providers:["one"]}]});
  if (path === "/api/agents/status?project_id=p") return json({agents:[account]});
  assert.equal(path, "/api/integrations/clients");
  return json({profiles:[{profile_id:"new", skills:[{status:"current"}], mcp:{status:"missing"}}]});
};
const dialog = showSetup(context, setup, true);
await flush();
assert.doesNotMatch(dialog.textContent, /Run first read-only task/);
change(dialog.querySelector("select"), "p");
await flush();
assert.match(dialog.textContent, /Run first read-only task/);
assert.equal(!!dialog.querySelector("textarea"), false);
""")

    def test_setup_shows_localized_next_action_when_verified_account_binding_missing(self):
        self.browser(r"""
const account = {id:"agy", kind:"agy", ready:true, routable:true, registration:"a".repeat(64), account_binding:null};
const setup = {steps:{system:true, workspace:true}, providers:[account]};
const posts = [];
globalThis.fetch = async (path, options) => {
  if (options?.method === "POST") posts.push(path);
  if (path === "/api/projects") return json({projects:[{id:"p", name:"P", writable:true, providers:["agy"]}]});
  if (path === "/api/agents/status?project_id=p") return json({agents:[account]});
  assert.fail(path);
};
for (const [lang, expected] of [
  ["en", /verified account identity for a pinned first task/],
  ["tr", /sabitlenmiş ilk görev için doğrulanmış bir hesap kimliği yok/],
]) {
  applyPreferences({lang});
  for (const purposes of [["client"], ["panel"], ["client", "panel"]]) {
    local.clear();
    local.set("oksoko.setup.choices", JSON.stringify({purposes, providerId:"agy", projectId:"p", step:"summary"}));
    local.set("oksoko.connection", JSON.stringify({profile:"claude", mode:"multi_project_workflows"}));
    const dialog = showSetup(context, setup, true);
    await flush();
    clean(dialog);
    assert.match(dialog.textContent, expected);
    assert.doesNotMatch(dialog.textContent, /Run first read-only task|İlk salt okunur görevi çalıştır/);
    assert.equal(!!dialog.querySelector("textarea"), false);
    assert.ok(dialog.querySelectorAll("a").some(a => a.href.startsWith("#/agents")));
    assert.ok(dialog.querySelectorAll("a").some(a => a.href === "#/projects"));
    dialog.close();
  }
}
assert.deepEqual(posts, []);
""")

    def test_explicit_profile_protection_preview_and_rollback(self):
        self.browser(r"""
const {mountSettings} = await import("./js/views/settings.js");
location.hash = "#/settings?tab=integrations";
const requests = [];
globalThis.fetch = async (path, options) => {
  if (path === "/api/projects") return json({projects:[]});
  if (path.endsWith("/status")) return json({clients:{}});
  if (path.endsWith("/clients")) return json({writable:true, profiles:["a","b","c"].map(profile_id => ({
    profile_id, skills:[{status:profile_id === "b" ? "blocked" : "missing"}],
    mcp:profile_id === "c" ? {status:"current",mode:"multi_project_workflows"} : {status:"missing"}
  }))});
  requests.push([path, JSON.parse(options.body)]);
  if (path.endsWith("rollback-preview")) return json(
    JSON.parse(options.body).backup_id === "retained-only"
      ? {changes:[{action:"retain", kind:"owner_key", path:"/private/external-owner.key"}],
         retained_keys:["/private/external-owner.key"], revision:"review-only"}
      : {changes:[{action:"retain", kind:"owner_key", path:"/private/external-owner.key"}, {action:"restore_entry", path:"fixture"}],
         retained_keys:["/private/external-owner.key"], revision:"review"}
  );
  if (path.endsWith("preview")) return json({changes:[{action:"restore_entry", path:"fixture"}],revision:"review"});
  return json({backup_id:"backup",rolled_back:true,retained_keys:["/private/external-owner.key"]});
};
mountSettings(context);
await flush();
const card = stage.querySelector(".client-connections");
const [profile, mode] = card.querySelectorAll("select");
const preview = card.querySelectorAll("button").find(b => b.textContent === t("preview"));
assert.equal(profile.value, "");
assert.equal(local.has("oksoko.connection"), false);
assert.ok(preview.disabled);
change(profile,"b");
assert.ok(preview.disabled);
change(profile,"c");
assert.equal(mode.value, "skill_only");
change(mode,"multi_project_readonly");
assert.ok(preview.disabled);
change(profile,"a");
assert.deepEqual(requests, []);
for (const item of mode.options) {
  change(mode,item.value);
  clean(card);
  click(card,t("preview"));
  await flush();
  assert.deepEqual(requests.at(-1), ["/api/integrations/client-preview",{profile:"a", mode:item.value}]);
  clean(dialogs);
  click(dialogs,t("close"));
}
card.querySelector("input").value = "backup";
click(card,"Preview rollback");
await flush();
assert.deepEqual(requests.at(-1), ["/api/integrations/rollback-preview",{backup_id:"backup"}]);
assert.ok(dialogs.textContent.includes("Retain owner key"));
assert.ok(dialogs.textContent.includes("/private/external-owner.key"));
click(dialogs,"Restore backup");
await flush();
assert.deepEqual(requests.at(-1), ["/api/integrations/rollback",{backup_id:"backup",confirmed:true,revision:"review"}]);
assert.ok(card.textContent.includes("Owner key retained: /private/external-owner.key"));
card.querySelector("input").value = "retained-only";
click(card,"Preview rollback");
await flush();
assert.ok(dialogs.textContent.includes("Retain owner key"));
const restoreBtn = dialogs.querySelectorAll("button").find(b => b.textContent === "Restore backup");
assert.ok(restoreBtn.disabled);
click(dialogs,t("close"));
assert.equal(requests.length,6);
""")
