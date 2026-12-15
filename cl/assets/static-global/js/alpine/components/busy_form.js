/**
 * Form that marks itself busy once it is submitted.
 *
 * Bind a busy-capable `<c-button>` to it with `x-bind:aria-busy="busy"`: the
 * button then cancels further presses, so the form can't be sent twice while
 * the next page loads.
 */
document.addEventListener('alpine:init', () => {
  Alpine.data('busyForm', () => ({
    busy: false,

    submit() {
      this.busy = true;
    },
  }));
});
