(() => {
    const escapeHtml = value => String(value ?? "").replace(/[&<>"']/g, char =>
        ({"&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;"})[char]);
    const direction = profile => ["rtl", "ltr"].includes(profile?.base_direction)
        ? profile.base_direction : "auto";
    const isolated = value => '<bdi dir="auto">' + escapeHtml(value) + '</bdi>';

    function renderTextBlocks(blocks, numbered = false, helpers = {}) {
        const label = helpers.languageLabel || (() => "");
        const order = helpers.blockOrder || (block => block.reading_order || block.i + 1);
        return '<div class="textview">' + (blocks || []).map(block => {
            const dir = direction(block.language);
            let details = "";
            const tag = /^h[1-6]$/.test(block.tag) ? block.tag : "div";
            const content = block.text || block.caption || block.alt || "";
            if (block.tag !== "table") {
                details = '<' + tag + ' class="preview-text" dir="' + dir + '">' +
                    (content ? isolated(content) : (block.children?.length || block.cells?.length
                        ? "" : '<i style="color:var(--mute)">(no text)</i>')) + '</' + tag + '>';
            }
            if (block.children?.length) {
                const listTag = block.tag === "ol" ? "ol" : "ul";
                details += '<' + listTag + ' dir="' + dir + '">' + block.children.map(child =>
                    '<li dir="' + direction(child.language) + '">' + isolated(child.text) + '</li>').join("") +
                    '</' + listTag + '>';
            }
            if (block.cells?.length) {
                if (block.caption) details += '<div class="table-caption" dir="' + dir + '">' + isolated(block.caption) + '</div>';
                const rows = new Map();
                const rtl = dir === "rtl";
                const cells = rtl && block.source === "native"
                    ? [...block.cells].sort((a, b) => a.row - b.row || b.col - a.col)
                    : [...block.cells].sort((a, b) => a.row - b.row || a.col - b.col);
                for (const cell of cells) {
                    if (!rows.has(cell.row)) rows.set(cell.row, []);
                    const cellTag = cell.header ? "th" : "td";
                    rows.get(cell.row).push('<' + cellTag + ' dir="' + direction(cell.language) +
                        '" rowspan="' + Math.max(1, Number(cell.rowspan) || 1) +
                        '" colspan="' + Math.max(1, Number(cell.colspan) || 1) + '">' +
                        isolated(cell.text) + '</' + cellTag + '>');
                }
                details += '<table dir="' + dir + '">' + [...rows.entries()].sort((a, b) => a[0] - b[0])
                    .map(([, row]) => '<tr>' + row.join("") + '</tr>').join("") + '</table>';
            }
            return '<article class="tb"><small>' + (numbered ? escapeHtml(order(block)) + ". " : "") +
                escapeHtml([block.kind || block.tag, label(block.language)].filter(Boolean).join(" · ")) +
                '</small>' + details + '</article>';
        }).join("") + '</div>';
    }

    window.DocuSyncBidi = Object.freeze({renderTextBlocks});
})();
