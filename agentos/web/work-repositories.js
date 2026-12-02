// Match Format.repositoryChoices: preserve the first root and all members
// of each case-insensitive slug, while offering only serving-host rows.
export function repositoryChoices(rows) {
  const choices = [];
  const bySlug = new Map();
  for (const row of rows) {
    if (row?.on_this_host === false || typeof row?.root !== "string" || !row.root) continue;
    const slug = typeof row.slug === "string" ? row.slug.trim() : "";
    const members = [row.root, ...(Array.isArray(row.aliases) ? row.aliases : [])]
      .filter((root) => typeof root === "string" && root.length > 0);
    const current = slug ? bySlug.get(slug.toLowerCase()) : null;
    if (current) {
      current.roots = [...new Set([...current.roots, ...members])];
      continue;
    }
    const choice = {
      label: slug || row.root.split("/").filter(Boolean).pop() || row.root,
      root: row.root,
      roots: [...new Set(members)],
    };
    choices.push(choice);
    if (slug) bySlug.set(slug.toLowerCase(), choice);
  }
  return choices;
}
