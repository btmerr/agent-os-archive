from pathlib import Path
import json
import re
import subprocess
import unittest

JS = (Path(__file__).resolve().parents[1] / "agentos/web/app.js").read_text()


class PanelParityTest(unittest.TestCase):
    def test_every_legacy_panel_has_exactly_one_movable_node(self):
        ids = ["idea-panel", "backlog-panel", "jobs-panel", "planning-panel",
               "decisions-panel", "missions-panel", "workbench", "activity-panel",
               "conversation-panel", "history-detail", "lineage-panel", "graph-panel",
               "scoreboard-panel", "history-browser-panel", "system-panel"]
        panel_list = JS.split("const PANEL_IDS = [", 1)[1].split("];", 1)[0]
        for panel_id in ids:
            self.assertIn(f'"{panel_id}"', panel_list)
        self.assertIn("appendChild", JS)
        self.assertNotIn("#view-work > .panel", JS)
        self.assertIn('window.addEventListener("resize", placePanels', JS)

    def test_one_page_reassigns_every_panel_1440_to_800_to_1440(self):
        constants = re.search(
            r'const PANEL_IDS = .*?;\nlet compactView = "inbox";\n'
            r'const COMPACT_SURFACE_PANELS = .*?;\n'
            r'let brainBranchOrigin = null;\n', JS, re.S).group()
        placement = re.search(r"function placePanels\(\) \{.*?\n\}", JS, re.S).group()
        harness = r'''
class Classes { constructor(){this.values=new Set()} add(v){this.values.add(v)}
 remove(v){this.values.delete(v)} toggle(v,on){on?this.add(v):this.remove(v)} }
class Node { constructor(id){this.id=id;this.parentNode=null;this.children=[];
 this.classList=new Classes();this.dataset={}} appendChild(node){if(node.parentNode)
 node.parentNode.children=node.parentNode.children.filter((item)=>item!==node);
 this.children.push(node);node.parentNode=this}
 querySelector(){return this.selected||(this.selected={textContent:""})} }
const nodes={}; for(const id of [...PANEL_IDS,"inbox-home","surface-home","command-center",
 "surface-context","idea-dialog","inbox-spine"])
 nodes[id]=new Node(id); const $=(id)=>nodes[id]; const MOBILE={matches:false};
const closeOverlays=()=>{}; const requestAnimationFrame=(fn)=>fn();
function snapshot(width, view){MOBILE.matches=width<1000;compactView=view;placePanels();
 const owned=PANEL_IDS.map(id=>({id,parent:nodes[id].parentNode?.id,
 inactive:nodes[id].classList.values.has("compact-panel-inactive")}));
 if(owned.some(row=>!row.parent)) throw Error("orphan "+JSON.stringify(owned));
 if(new Set(owned.map(row=>row.id)).size!==PANEL_IDS.length) throw Error("duplicate");
 return {width,view,owned,
 spine:nodes["inbox-spine"].querySelector().textContent};}
const result=[snapshot(1440,"inbox"),snapshot(800,"system"),
 snapshot(800,"missions"),snapshot(1440,"missions")];
process.stdout.write(JSON.stringify(result));
'''
        result = subprocess.run(
            ["node", "-e", constants + placement + harness], check=True,
            text=True, capture_output=True)
        states = json.loads(result.stdout)
        self.assertEqual([state["width"] for state in states], [1440, 800, 800, 1440])
        system = states[1]["owned"]
        missions = states[2]["owned"]
        self.assertFalse(next(row for row in system if row["id"] == "graph-panel")["inactive"])
        self.assertTrue(next(row for row in missions if row["id"] == "graph-panel")["inactive"])
        self.assertEqual(next(row for row in missions if row["id"] == "missions-panel")["parent"],
                         "surface-home")
        self.assertTrue(all(not row["inactive"] for row in states[-1]["owned"]))
        # The spine heading names the compact surface it actually is.
        self.assertEqual([state["spine"] for state in states],
                         ["DIRECTOR", "BRAIN", "BRAIN", "DIRECTOR"])
