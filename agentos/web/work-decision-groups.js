// Grouped review keeps each member's choices, digest and refusals separate.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const PATH = "/api/v1/decision-groups";
const offeredOptions = (member) => (member.options || []).filter((option) => option !== "revise");

function memberMarkup(member, groupIndex, memberIndex, choices, refused) {
  const id = `group-${groupIndex}-member-${memberIndex}`;
  const reasons = refused.filter((row) => row.decision_id === member.decision_id).flatMap((row) => row.reasons);
  return `<li class="notify-tier" data-decision-id="${esc(member.decision_id)}">
    <h3 id="${id}-title">${esc(member.title || member.decision_id)}</h3>
    <p id="${id}-question">${esc(member.question)}</p>
    <fieldset aria-labelledby="${id}-title" aria-describedby="${id}-question">
      <legend>Choose an answer</legend>
      ${offeredOptions(member).map((option) => `<p><label><input type="radio" name="${id}" data-decision-id="${esc(member.decision_id)}" value="${esc(option)}"${choices[member.decision_id] === option ? " checked" : ""}> ${esc(option)}</label></p>`).join("")}
    </fieldset>
    ${reasons.map((reason) => `<p class="notify-refusal" role="alert">${esc(reason)}</p>`).join("")}
  </li>`;
}

export function decisionGroupsMarkup(groups, { choices = {}, notes = {} } = {}) {
  const list = groups.length ? groups.map((group, index) => {
    const note = notes[group.group_id] || {};
    return `<form class="notify-tier" data-group-index="${index}" aria-labelledby="group-${index}-title">
      <h2 class="notify-heading" id="group-${index}-title">${esc(group.kind)}: ${esc(group.key)}</h2>
      <p class="notify-tier-name"><span class="notify-mode">${esc(group.consequence)}</span></p>
      <ul class="notify-tiers">${group.members.map((member, memberIndex) => memberMarkup(member, index, memberIndex, choices, note.refused || [])).join("")}</ul>
      <div class="notify-actions"><button class="primary" type="submit">Send group answers</button></div>
      ${note.refusal ? `<p class="notify-refusal" role="alert">${esc(note.refusal)}</p>` : ""}
    </form>`;
  }).join("") : '<p class="work-state" role="status">No open decisions to review together.</p>';
  return `<section class="notify-shell" aria-labelledby="decision-groups-title">
    <h1 class="page-title" id="decision-groups-title">Review together</h1>
    <p class="section-intro">Open decisions grouped by Program, goal or repository. Choose an answer for every member, then send the group.</p>
    ${list}
  </section>`;
}

// Local validation refuses incomplete groups before any request is sent.
export async function answerDecisionGroup(group, choices, csrf, fetcher = fetch) {
  const refused = group.members.filter((member) => !offeredOptions(member).includes(choices[member.decision_id]))
    .map((member) => ({ decision_id: member.decision_id, reasons: [`Choose an answer for ${member.title || member.decision_id}.`] }));
  if (refused.length) return { refusal: "Choose an answer for every member before sending.", refused };
  try {
    const response = await fetcher(`${PATH}/answer`, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-Agentos-Csrf": csrf },
      body: JSON.stringify({ group_id: group.group_id, answers: group.members.map((member) => ({
        decision_id: member.decision_id, choice: choices[member.decision_id], decision_digest: member.decision_digest,
      })) }),
    });
    const payload = await response.json();
    if (!response.ok) return {
      refusal: `Group answers were not completed: ${payload.error || `status ${response.status}`}.`,
      refused: payload.refused || [],
    };
    return { result: payload };
  } catch (_error) {
    return { refusal: "Group answers could not be confirmed. Agent OS could not be reached. Reload before trying again." };
  }
}

export async function loadDecisionGroups(main, isCurrent, { csrf = () => "", announce = () => {} } = {}) {
  const reload = () => loadDecisionGroups(main, isCurrent, { csrf, announce });
  main.innerHTML = '<section class="notify-shell"><p class="work-state" role="status">Loading decisions to review together…</p></section>';
  let groups;
  try {
    const response = await fetch(PATH, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(`decision groups ${response.status}`);
    groups = await response.json();
    if (!Array.isArray(groups)) throw new Error("Invalid decision groups listing");
  } catch (_error) {
    if (!isCurrent()) return;
    main.innerHTML = '<section class="notify-shell"><p class="work-state work-state-error" role="alert">Decisions could not be loaded. <button type="button" id="retry-decision-groups">Try again</button></p></section>';
    main.querySelector("#retry-decision-groups").addEventListener("click", reload);
    return;
  }
  if (!isCurrent()) return;
  const choices = Object.create(null), notes = Object.create(null);
  const draw = () => {
    main.innerHTML = decisionGroupsMarkup(groups, { choices, notes });
    main.querySelectorAll("[data-group-index]").forEach((form) => {
      form.addEventListener("change", (event) => {
        const input = event.target;
        if (input.type === "radio") choices[input.dataset.decisionId] = input.value;
      });
      form.addEventListener("submit", submit);
    });
  };
  const pending = new Set();
  async function submit(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const group = groups[Number(form.dataset.groupIndex)];
    if (pending.has(group.group_id)) return;
    pending.add(group.group_id);
    form.querySelectorAll("button, input").forEach((control) => { control.disabled = true; });
    const outcome = await answerDecisionGroup(group, choices, csrf());
    pending.delete(group.group_id);
    if (!isCurrent()) return;
    if (outcome.refusal) {
      notes[group.group_id] = outcome;
      draw();
      announce([outcome.refusal, ...(outcome.refused || []).flatMap((row) => row.reasons)].join(" "));
      return;
    }
    announce("Group answers sent.");
    await reload();
  }
  draw();
}
