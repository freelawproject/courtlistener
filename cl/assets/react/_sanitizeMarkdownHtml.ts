// Tags showdown produces from markdown. Any other tag in a description is shown
// as text, so raw HTML can't add forms, styles, frames or scripts to the page.
const ALLOWED_TAGS = new Set([
  'a',
  'blockquote',
  'br',
  'code',
  'del',
  'em',
  'h1',
  'h2',
  'h3',
  'h4',
  'h5',
  'h6',
  'hr',
  'img',
  'li',
  'ol',
  'p',
  'pre',
  'strong',
  'table',
  'tbody',
  'td',
  'th',
  'thead',
  'tr',
  'ul',
]);
const ALLOWED_ATTRIBUTES: Record<string, string[]> = {
  a: ['href', 'title'],
  img: ['src', 'alt', 'title'],
};
const URL_ATTRIBUTES = new Set(['href', 'src']);
const SAFE_URL_SCHEMES = new Set(['http', 'https', 'mailto']);
// Tags without a closing tag.
const VOID_TAGS = new Set([
  'area',
  'base',
  'br',
  'col',
  'embed',
  'hr',
  'img',
  'input',
  'link',
  'meta',
  'source',
  'track',
  'wbr',
]);

/** Escape text so it can be put in HTML content or a quoted attribute. */
const escapeHtml = (text: string): string =>
  text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');

/** Whether a URL is http(s), mailto or relative, so it can't run code. */
function isSafeUrl(url: string): boolean {
  // Browsers ignore whitespace and control characters in a URL's scheme, so
  // "java\tscript:" still runs. Drop them before reading the scheme.
  const scheme = url
    .replace(/[\u0000-\u0020\u007f-\u009f]/g, '')
    .toLowerCase()
    .match(/^([a-z][a-z0-9+.-]*):/);
  return !scheme || SAFE_URL_SCHEMES.has(scheme[1]);
}

/** Whether an element is the disabled checkbox showdown makes for a task list item. */
const isTaskListCheckbox = (element: Element): boolean =>
  element.localName === 'input' &&
  element.getAttribute('type') === 'checkbox' &&
  element.parentElement !== null &&
  element.parentElement.localName === 'li';

/** Write an allowed element back as HTML, keeping only its allowed attributes. */
function serializeAllowedElement(element: Element): string {
  const tag = element.localName;
  const attributes = (ALLOWED_ATTRIBUTES[tag] || [])
    .filter((name) => element.hasAttribute(name))
    .filter((name) => !URL_ATTRIBUTES.has(name) || isSafeUrl(element.getAttribute(name) as string))
    .map((name) => ` ${name}="${escapeHtml(element.getAttribute(name) as string)}"`)
    .join('');
  if (VOID_TAGS.has(tag)) {
    return `<${tag}${attributes}>`;
  }
  return `<${tag}${attributes}>${serializeChildren(element)}</${tag}>`;
}

/** Write any other element out as text, keeping what's inside it. */
function serializeElementAsText(element: Element): string {
  const tag = element.localName;
  const attributes = Array.from(element.attributes)
    .map((attribute) => ` ${attribute.name}="${attribute.value}"`)
    .join('');
  const closingTag = VOID_TAGS.has(tag) ? '' : escapeHtml(`</${tag}>`);
  return escapeHtml(`<${tag}${attributes}>`) + serializeChildren(element) + closingTag;
}

/** Write a node's children back as HTML, comments left out. */
function serializeChildren(node: Node): string {
  return Array.from(node.childNodes)
    .map((child) => {
      if (child.nodeType === Node.TEXT_NODE) {
        return escapeHtml((child as Text).data);
      }
      if (child.nodeType !== Node.ELEMENT_NODE) {
        return '';
      }
      const element = child as Element;
      if (isTaskListCheckbox(element)) {
        return `<input type="checkbox" disabled${element.hasAttribute('checked') ? ' checked' : ''}>`;
      }
      if (ALLOWED_TAGS.has(element.localName)) {
        return serializeAllowedElement(element);
      }
      return serializeElementAsText(element);
    })
    .join('');
}

/**
 * Make the HTML showdown renders from a user's markdown safe to show.
 *
 * Tags markdown produces are kept with only their safe attributes, and links
 * and images only keep http(s), mailto and relative URLs. Any other tag is
 * shown as text, with its content, so the author can see what was written.
 * The text shown is the browser's reading of that HTML, so it may differ a bit
 * from what was typed.
 */
export function sanitizeMarkdownHtml(html: string): string {
  // A template's content is inert: its images don't load and its scripts
  // don't run. It also keeps a leading <style>, <meta> or <title> in place,
  // where parsing a whole document would move them into <head>.
  const template = document.createElement('template');
  template.innerHTML = html;
  return serializeChildren(template.content);
}
