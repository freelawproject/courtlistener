/*
API for interacting with clipboard in Alpine's CSP-friendly build,
which doesn't support inline JavaScript.

Usage:

```
{% load component_tags %}
{% require_script "js/alpine/composables/clipboard.js" %}
```

Example:
```
<button
  x-data="copy"
  x-on:click="copyToClipboard"
  data-text-to-copy="This text will be copied when this button is pressed"
>
  Copy text
  <span aria-live="polite"><span x-show="copied" x-cloak>Copied</span></span>
</button>
```

`copied` is true for 2 seconds after a successful copy and stays false
when the browser blocks it.
*/

document.addEventListener('alpine:init', () => {
  Alpine.data('copy', () => ({
    copied: false,
    resetTimer: null,

    async copyToClipboard() {
      const raw = JSON.parse(`"${this.$el.dataset?.textToCopy}"`);
      const textToCopy = document.createElement('textarea');
      textToCopy.innerHTML = raw;
      try {
        await navigator.clipboard.writeText(textToCopy.value.trim());
      } catch {
        return;
      }
      this.copied = true;
      clearTimeout(this.resetTimer);
      this.resetTimer = setTimeout(() => {
        this.copied = false;
      }, 2000);
    },
  }));
});
