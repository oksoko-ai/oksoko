import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


@unittest.skipUnless(shutil.which("node"), "Node.js required for panel fixture")
class CouncilPresentationTests(unittest.TestCase):
    def test_council_results_and_decisions(self):
        with tempfile.TemporaryDirectory() as directory:
            scripts = Path(__file__).resolve().parents[1] / "src/oksoko/ui/static/js"
            root = shutil.copytree(scripts, Path(directory) / "js")
            (root / "package.json").write_text('{"type":"module"}')
            with (root / "views/jobs.js").open("a") as jobs:
                jobs.write("\nexport {projectRows};\n")
            subprocess.run(["node", "--input-type=module", "-"], cwd=root, check=True, input=r"""
import assert from "node:assert/strict";
globalThis.location = {hash:""};
Object.defineProperty(globalThis, "navigator", {value:{language:"en"}});
const {projectRows} = await import("./views/jobs.js");
const {councilResult, councilStatus} = await import("./views/councils.js");
const {locale} = await import("./i18n.js");
const finding = {disposition:"unresolved", delivered:true};
const council = {council_id:"c", status:"needs_review", complete:false, synthesis_status:"valid",
  fix:true, audit_status:"unresolved", resolution_revision:0, outcome:{execution_complete:true},
  decisions:{findings:{a:finding}}};
const group = (changes, writable=true) => projectRows({id:"p", writable}, {
  tasks:{writable:true}, councils:{councils:[{...council, ...changes}]}})[0].group;
assert.equal(councilResult(council), "Partial result");
assert.equal(councilStatus(council), "Synthesis · valid · Audit · unresolved");
locale.lang = "tr";
assert.equal(councilStatus(council), "Sentez · geçerli · Denetim · açık");
assert.equal(councilStatus({...council, fix:false, synthesis_status:"pending"}), "Sentez · bekliyor");
assert.equal(councilStatus({...council, fix:false, synthesis_status:"later"}), "Sentez · later");
locale.lang = "en";
assert.equal(group({}), "decision");
assert.equal(group({synthesis_status:"incomplete"}), "decision");
assert.equal(group({status:"running"}), "active");
assert.equal(group({}, false), "done");
for (const changes of [{synthesis_status:"stale"}, {resolution_revision:null}, {outcome:{}},
    {decisions:null, unresolved_count:1}, {decisions:{findings:{a:{...finding, delivered:false}}}},
    {decisions:{findings:{a:{...finding, disposition:"accepted"}}}}]) {
  assert.equal(group(changes), "done");
}
""", text=True)
