// Tags allowed in tag descriptions. Any other tag is shown as text.
const ALLOWED_TAGS = new Set('a blockquote br del em h1 h2 h3 h4 h5 h6 li ol p strong ul'.split(' '));
const SAFE_PROTOCOLS = new Set(['http:', 'https:', 'mailto:']);

/** Whether a URL is http(s), mailto or relative, so it can't run code. */
function isSafeUrl(url: string): boolean {
  try {
    return SAFE_PROTOCOLS.has(new URL(url, window.location.href).protocol);
  } catch {
    return false;
  }
}

/** Make the HTML showdown renders safe to show, turning unexpected tags into text. */
export function sanitizeMarkdownHtml(html: string): string {
  // A template is inert: its scripts don't run and its images don't load.
  const template = document.createElement('template');
  template.innerHTML = html;
  template.content.querySelectorAll('*').forEach((element) => {
    if (!ALLOWED_TAGS.has(element.localName)) {
      element.replaceWith(element.outerHTML); // A string is inserted as text.
      return;
    }
    Array.from(element.attributes).forEach(({ name, value }) => {
      if (name !== 'href' || !isSafeUrl(value)) {
        element.removeAttribute(name);
      }
    });
  });
  return template.innerHTML;
}
