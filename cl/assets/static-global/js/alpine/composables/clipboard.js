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
<c-toast title="Text copied" x-on:copy-success="open">
  <c-slot name="trigger">
    <button
      x-data="copy"
      x-on:click="copyToClipboard"
      data-text-to-copy="This text will be copied when this button is pressed"
    >
      Copy text
    </button>
  </c-slot>
</c-toast>
```

`copied` is true for 2 seconds after a successful copy and stays false
when the browser blocks it. The button also dispatches `copy-success` or
`copy-error`, which bubble, so a `c-toast` around it can announce the
result with `x-on:copy-success="open"`.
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
        this.$dispatch('copy-error');
        return;
      }
      this.copied = true;
      this.$dispatch('copy-success');
      clearTimeout(this.resetTimer);
      this.resetTimer = setTimeout(() => {
        this.copied = false;
      }, 2000);
    },
  }));
});
