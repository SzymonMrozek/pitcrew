import { Marked } from '/vendor/marked.mjs';

// Agent text is untrusted: raw HTML is shown as text, images never load, a web one becomes a link, and only web links become anchors.
const escape = (text) => text.replace(/[&<>"']/g, (character) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[character]));
const parser = new Marked({ renderer: {
  html({ text }) { return escape(text); },
  link({ href, tokens }) {
    const label = this.parser.parseInline(tokens);
    if (!/^https?:\/\//i.test(href)) return label;
    return `<a href="${escape(href)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  },
  image({ href, text }) {
    const label = `[Image: ${escape(text)}]`;
    return /^https?:\/\//i.test(href) ? `<a href="${escape(href)}" target="_blank" rel="noopener noreferrer">${label}</a>` : `<span class="muted">${label}</span>`;
  },
} });

export function renderMarkdown(text) {
  return parser.parse(String(text || ''));
}
