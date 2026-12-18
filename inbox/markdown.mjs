import { Marked } from '/vendor/marked.mjs';

// Agent text is untrusted: raw HTML is shown as text, images never load and only web links become anchors.
const escape = (text) => text.replace(/[&<>"']/g, (character) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[character]));
const parser = new Marked({ renderer: {
  html({ text }) { return escape(text); },
  link({ href, tokens }) {
    const label = this.parser.parseInline(tokens);
    if (!/^https?:\/\//i.test(href)) return label;
    return `<a href="${escape(href)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
  },
  image({ text }) { return `<span class="muted">[Image: ${escape(text)}]</span>`; },
} });

export function renderMarkdown(text) {
  return parser.parse(String(text || ''));
}
