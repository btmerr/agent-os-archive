import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { repositoryChoices } from "../agentos/web/work-repositories.js";

assert.ok(process.env.REPOSITORY_PICKER_ROWS, "run through python3 -m unittest tests.test_repositories");
const registryRows = JSON.parse(readFileSync(process.env.REPOSITORY_PICKER_ROWS, "utf8"));
const rows = [...registryRows,
  { root: "/repos/case-one", slug: " Acme/CasePair \n", aliases: ["/repos/alias", "", "/repos/case-one"] },
  { root: "/repos/case-two", slug: "acme/casepair", aliases: ["/repos/alias", "/repos/second-alias"] },
];

test("registry checkouts 0 through 7 use slugs, scratch uses its name, and off-host rows are skipped", () => {
  const before = JSON.stringify(rows);
  const choices = repositoryChoices(rows);
  assert.equal(choices.length, 10);
  for (let index = 0; index < 8; index++) {
    const choice = choices.find((choice) => choice.root === `/data/agentos/repositories/${index}`);
    assert.equal(choice.label, `acme/project-${index}`);
    assert.deepEqual(choice.roots, [choice.root]);
    assert.notEqual(choice.label, String(index));
  }
  assert.equal(choices.find((choice) => choice.root === "/repos/scratch").label, "scratch");
  assert.ok(!choices.some((choice) => choice.roots.includes("/other-host/offline")));
  assert.deepEqual(choices.filter((choice) => choice.label.toLowerCase() === "acme/casepair"), [{
    label: "Acme/CasePair", root: "/repos/case-one",
    roots: ["/repos/case-one", "/repos/alias", "/repos/case-two", "/repos/second-alias"],
  }]);
  assert.equal(JSON.stringify(rows), before);
});

test("only explicit false excludes a valid row; slugless rows stand alone", () => {
  assert.deepEqual(repositoryChoices([
    null, {}, { root: "" }, { root: 12 },
    { root: "/elsewhere", slug: "acme/widget", on_this_host: false },
    { root: "/repos/local", slug: "acme/widget", on_this_host: true, aliases: ["/elsewhere"] },
    { root: "/repos/scratch/", slug: " \n", aliases: [null, 12, "", "/repos/alias"] },
    { root: "/repos/scratch/", slug: null },
  ]), [
    { label: "acme/widget", root: "/repos/local", roots: ["/repos/local", "/elsewhere"] },
    { label: "scratch", root: "/repos/scratch/", roots: ["/repos/scratch/", "/repos/alias"] },
    { label: "scratch", root: "/repos/scratch/", roots: ["/repos/scratch/"] },
  ]);
});

// Exercise the actual home renderer without a browser or listening socket.
const controller = readFileSync(new URL("../agentos/web/work.js", import.meta.url), "utf8");
const homeFunctions = controller.slice(controller.indexOf("function autopilotFor("), controller.indexOf("function bindHome("));
function homeView(sourceRows, repositoryState = "ready") {
  return new Function("repositoryChoices", "homeRepositories", "repositoryState", `
    const homeVisibleCount = 3, homeNextCursor = null, olderWorkState = "ready";
    const homeComposerOpen = true, homeAutopilot = null;
    const selectedRepositoryRoot = "/data/agentos/repositories/3";
    const escapeHTML = String;
    ${homeFunctions}
    return { html: homeMarkup([]), label: repositoryLabel };
  `)(repositoryChoices, repositoryChoices(sourceRows), repositoryState);
}

test("Work options and repositoryLabel render the shared choices and alias labels", () => {
  const view = homeView(rows);
  const select = view.html.match(/<select[^>]*id="home-repository"[^>]*>(.*?)<\/select>/s)[0];
  const options = [...select.matchAll(/<option value="([^"]*)"( selected)?>([^<]*)<\/option>/g)];
  assert.equal(options.length, 10);
  for (let index = 0; index < 8; index++) {
    const option = options.find((match) => match[1] === `/data/agentos/repositories/${index}`);
    assert.equal(option[3], `acme/project-${index}`);
    assert.equal(Boolean(option[2]), index === 3);
  }
  assert.ok(!select.includes("offline"));
  assert.equal(view.label("/repos/case-two"), "Acme/CasePair");
  assert.equal(view.label("/repos/second-alias"), "Acme/CasePair");
  assert.equal(view.label("/unknown/fallback"), "fallback");
});

test("an off-host-only response leaves a disabled picker with the existing empty and error states", () => {
  const offHost = registryRows.filter((row) => row.on_this_host === false);
  assert.equal(offHost.length, 1);
  const empty = homeView(offHost, "empty").html;
  assert.match(empty, /id="home-repository"[^>]* disabled><option value="">No repository linked/);
  assert.match(empty, /No repository linked\. <a href="\/operator">Open Operator/);
  const error = homeView([], "error").html;
  assert.match(error, /Repositories unavailable/);
  assert.match(error, /role="alert">Repositories could not be loaded/);
  assert.match(error, /id="retry-repositories">Try again/);
});
