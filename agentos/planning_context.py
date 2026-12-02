"""Named planning sections; only a repository document excerpt is optional."""

from __future__ import annotations

import json
from fnmatch import fnmatchcase

from .context_assembly import Section, assemble
from . import policy


def build(*, preamble, repository, digest, role, memory, prior_art,
          verification, envelope, impact, obligations, dry_run,
          failure, competing, idea):
    base = str(repository.get("base_commit") or "unknown")
    source = f"repository@{base}"
    optional_documents = policy.get_globs("context.optional_repository_documents")
    sections = [
        Section("instructions", f"{preamble}\n", "oracle.preamble",
                "required planning instructions"),
        Section("repository", "Repository (observed by Agent OS, authoritative): "
                f"{json.dumps(repository)}\n", source, "observed repository identity", category="repository"),
    ]
    # The metadata, tree, and verification clues remain required. A README
    # excerpt can be fetched with the existing read_file sense when omitted.
    if digest:
        readme = digest.get("readme")
        rendered = "Repository digest (pre-observed at the base commit; plan from "
        rendered += f"this): {json.dumps(digest)}\n"
        if isinstance(readme, dict):
            excerpt = json.dumps(readme)
            prefix, _, suffix = rendered.partition('"readme": ' + excerpt)
            sections.append(Section("repository_digest", prefix + '"readme": ',
                source, "source-bound repository map", category="repository"))
            path = str(readme.get("path") or "README.md")
            optional = any(fnmatchcase(path, pattern) for pattern in optional_documents)
            sections.append(Section("repository_document", excerpt,
                f"git_show {base}:{path}", "explicit optional background" if optional else
                "required repository document; not classified as optional",
                required=not optional, category="repository_document", fallback=json.dumps({
                    "path": path, "source_commit": base, "context_omitted": True})))
            sections.append(Section("repository_digest_tail", suffix, source,
                "source-bound repository map", category="repository"))
        else:
            sections.append(Section("repository_digest", rendered, source,
                "source-bound repository map", category="repository"))
    sections.append(Section("role", "Selected execution role (authoritative): "
        f"{json.dumps(role)}\n", str(role.get("digest") or "execution-role"),
        "selected role instructions"))
    for name, selection, key in (("memory", memory, "memory_ids"),
                                 ("prior_art", prior_art, "mission_ids")):
        if selection["text"]:
            sections.append(Section(name, f"\n{selection['text']}\n",
                json.dumps(selection[key]), str(selection["method"]), category=name))
    for name, text in (("verification_rules", verification), ("envelope_rules", envelope)):
        if text:
            sections.append(Section(name, f"\n{text}\n", source,
                                    "required repository rules"))
    sections.extend([
        Section("impact", f"\n{impact}\n\n", source, "required impact evidence", category="repository"),
        Section("gate_obligations", f"{obligations}\n", source, "required gate obligations"),
        Section("verification_dry_run", f"\n{dry_run}\n", source, "observed verification availability"),
        Section("planning_failure", failure, "planning-failure", "preserve recovery evidence", category="failure"),
        Section("competing_work", f"\n{competing}\n", "active-work", "avoid conflicting or duplicate work"),
        Section("request", f"\nBrian's rough idea:\n{idea}\n", "owner-request",
                "preserve the complete request", category="task"),
    ])
    prompt, manifest = assemble(sections, phase="planning")
    manifest["optional_repository_documents"] = optional_documents
    return prompt, manifest
