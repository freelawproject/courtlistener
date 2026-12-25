/**
 * Puts a switch back to its saved state when its htmx request fails.
 *
 * Usage, on an element that contains the switches:
 *
 *   {% require_script "js/alpine/composables/switch_revert.js" %}
 *   <div
 *     x-data="switchRevert"
 *     x-on:htmx:response-error="revertSwitch"
 *     x-on:htmx:send-error="revertSwitch"
 *   >
 */
document.addEventListener("alpine:init", () => {
  Alpine.data("switchRevert", () => ({
    revertSwitch(event) {
      const control = event.target;
      if (control.matches('input[role="switch"]')) {
        control.checked = control.defaultChecked;
      }
    },
  }));
});
