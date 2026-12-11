/**
 * Tag list for `cotton/tag_list/index.html`.
 */
document.addEventListener("alpine:init", () => {
  Alpine.data("tagList", () => ({
    /** Puts a switch whose request failed back to its saved state. */
    revertSwitch(event) {
      const control = event.target;
      if (control.matches('input[role="switch"]')) {
        control.checked = control.defaultChecked;
      }
    },
  }));
});
